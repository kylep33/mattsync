#!/usr/bin/env python3
"""mattsync: nightly copy of mattbot to geebot. Media is mirrored with rsync and nothing is ever deleted on geebot by the
nightly run; files that are only on geebot show up on the out of sync page to delete there or copy back by hand.
Everything else goes to a versioned, encrypted restic repo on geebot.
First time: docker compose build && docker compose run --rm mattsync setup  (ssh key, restic repo; rerun after adding the key)
Then: docker compose up -d  (serves on :7778). Skip list, backup paths and the nightly time are edited on the settings page.
"""
import html, json, os, re, secrets, shlex, subprocess, sys, threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlsplit

PORT = 7778
REGISTRY_PORT = 7777
HOST = "/host"  # host / mounted read-only, media and restore mounted writable on top
STATE = "/app/state"
CFG_PATH = os.path.join(STATE, "config.json")
RUNS_PATH = os.path.join(STATE, "runs.json")
OOS_PATH = os.path.join(STATE, "outofsync.json")
SSH_DIR = "/root/.ssh"
RESTORE_DIR = "/srv/data/restore"  # restores land here, never on top of live files
RUNS_KEPT = 30
LOG_TAIL_LINES = 40
SCHED_POLL_S = 20  # under 60 so no minute is missed
RESTIC_READ_TIMEOUT_S = 120
ACCENT, ACCENT_HOVER = "#8b6cc4", "#6c4fa3"  # lilac

LOCK = threading.Lock()  # one job at a time: rsync and restic would fight over the link and the drives
RUNNING = {"job": "", "since": 0.0}
BUSY_REFRESH_S = 10  # status page reloads itself while a job runs
e = html.escape


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def cfg():
    with open(CFG_PATH) as f:
        return json.load(f)


def when(ts):
    return datetime.fromtimestamp(ts).strftime("%b %d %H:%M")


# ---- jobs

def run(job, log, cmds):
    """Runs (cmd, why it failed) pairs in order into state/<log>.log, stops at the first failure, records the result."""
    start = datetime.now().timestamp()
    ok, msg = True, "ok"
    with open(os.path.join(STATE, log + ".log"), "w") as f:
        for cmd, why in cmds:
            f.write(f"$ {shlex.join(cmd)}\n")
            f.flush()
            code = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, cwd=HOST).returncode
            if code:
                ok, msg = False, why or f"{cmd[0]} exited {code}, see the {log} log"
                break
    runs = load_json(RUNS_PATH, [])
    runs.insert(0, {"job": job, "start": start, "end": datetime.now().timestamp(), "ok": ok, "msg": msg})
    save_json(RUNS_PATH, runs[:RUNS_KEPT])
    return ok


def mounted(where):
    # without the drive the copy would quietly fill geebot's OS drive
    return ["ssh", "geebot", "mountpoint", "-q", where], f"{where} is not mounted on geebot. mount it (check fstab) and run again"


def rsync_mirror(c, *extra):
    m = c["mirror"]
    skip = [f"--exclude=/{s}" for s in m["skip"]]
    return ["rsync", "-aH", "--mkpath", *extra, *skip, f'{HOST}{m["src"]}/', f'geebot:{m["dest"]}/']


def mirror_job():
    c = cfg()
    if run("mirror", "mirror", [mounted(c["mirror"]["dest_mount"]), (rsync_mirror(c, "--partial", "--info=stats2"), "")]):
        scan()


def backup_job():
    c = cfg()
    b = c["backup"]
    excludes = [f"--exclude={HOST + x if x.startswith('/') else x}" for x in b["exclude"]]
    run("backup", "backup", [mounted(b["dest_mount"]),
                             (["restic", "backup", *excludes, *[HOST + p for p in b["paths"]]], ""),
                             (["restic", "forget", "--prune", *b["keep"]], "")])


def nightly_job():
    mirror_job()
    backup_job()


def scan():
    """Dry run with --delete: what it would delete is what's only on geebot. Skipped dirs are protected, so never listed."""
    out = subprocess.run(rsync_mirror(cfg(), "--dry-run", "--delete", "--itemize-changes"), capture_output=True, text=True)
    if out.returncode:
        return save_json(OOS_PATH, {"at": datetime.now().timestamp(), "paths": [], "pending": 0,
                                    "error": f"rsync exited {out.returncode}: {out.stderr.strip()[-500:]}"})
    lines = out.stdout.splitlines()
    gone = [l[12:] for l in lines if l.startswith("*deleting ")]  # itemize code is 11 chars plus a space
    dirs = [g for g in gone if g.endswith("/")]
    top = sorted(g for g in gone if not any(g != d and g.startswith(d) for d in dirs))  # a deleted dir lists every file in it
    pending = sum(l.startswith("<f") for l in lines)
    save_json(OOS_PATH, {"at": datetime.now().timestamp(), "paths": top, "pending": pending, "error": ""})


def fix(path, action):
    m = cfg()["mirror"]
    remote = f'{m["dest"]}/{path.rstrip("/")}'
    if action == "delete":
        cmd = ["ssh", "geebot", "rm -rf -- " + shlex.quote(remote)]  # ssh joins args into a remote shell line
    else:
        local_parent = os.path.dirname(f'{HOST}{m["src"]}/{path.rstrip("/")}')
        cmd = ["rsync", "-aH", "--mkpath", f"geebot:{remote}", local_parent + "/"]
    if run(f"{action} {path}", "action", [(cmd, "")]):
        oos = load_json(OOS_PATH, {})
        oos["paths"] = [p for p in oos.get("paths", []) if p != path]
        save_json(OOS_PATH, oos)


def restore(snap, path):
    run(f"restore {path}", "action", [(["restic", "restore", snap, "--include", path, "--target",
                                        f"{HOST}{RESTORE_DIR}/{snap}"], "")])


def start(name, fn, wait=False):
    if not LOCK.acquire(blocking=wait):
        return f"{RUNNING['job']} is already running, this one wasn't started"
    RUNNING["job"], RUNNING["since"] = name, datetime.now().timestamp()

    def go():
        try:
            fn()
        finally:
            RUNNING["job"] = ""
            LOCK.release()
    threading.Thread(target=go, daemon=True).start()
    return ""


def nightly():
    fired = None
    while True:
        now = datetime.now()
        if now.strftime("%H:%M") == cfg()["run_at"] and fired != now.date():
            fired = now.date()
            start("nightly", nightly_job, wait=True)
        threading.Event().wait(SCHED_POLL_S)


def restic_json(*args):
    out = subprocess.run(["restic", *args, "--json"], capture_output=True, text=True, timeout=RESTIC_READ_TIMEOUT_S)
    if out.returncode:
        raise RuntimeError(f"restic {args[0]} failed: {out.stderr.strip()[-500:]}")
    return out.stdout


# ---- pages

CSS = """
:root{--line:#b8b8b8;--alt:#f7f7f7;--label:#efefef;--text:#0b0b0b;--soft:#4e4e4e;--up:#16a34a;--down:#dc2626}
*{box-sizing:border-box;border-radius:0}
body{margin:0;min-height:100vh;padding:24px;background:#fff;color:var(--text);font:12px/1.35 Verdana,Geneva,sans-serif;letter-spacing:-0.1px;
  display:grid;grid-template-columns:128px minmax(0,1fr);column-gap:48px;align-items:start}
a,a:visited{color:var(--accent);text-underline-offset:1px}a:hover{color:var(--accent-hover)}
nav{position:sticky;top:24px;display:flex;flex-direction:column;border:1px solid var(--line);text-transform:lowercase;letter-spacing:0}
nav a,nav a:visited{display:flex;align-items:center;min-height:27px;padding:4px;border-bottom:1px solid var(--line);color:var(--text);text-decoration:none}
nav a:last-child{border-bottom:0}nav a:hover{background:var(--alt);color:var(--text)}nav a.active{background:var(--accent);color:#fff}
main{max-width:720px;padding-bottom:80px}
p{margin:0 0 32px;color:var(--soft)}p b{color:var(--text)}
h2{font-size:12px;font-weight:400;margin:0 0 8px;color:var(--soft)}
.tbl{margin-bottom:56px}
table{width:100%;border-collapse:collapse;border:1px solid var(--line);background:#fff}
th,td{text-align:left;padding:4px;height:27px;border:1px solid var(--line);vertical-align:top;font-weight:400;overflow-wrap:anywhere}
th{background:var(--label);color:#303030}tr:hover td{background:#fbfbfb}td small{color:var(--soft)}
.dot{display:inline-block;width:7px;height:7px;margin-right:6px;vertical-align:middle}.up{background:var(--up)}.down{background:var(--down)}
form{display:inline;margin:0}
button{font:inherit;padding:2px 8px;border:1px solid var(--line);background:var(--label);color:var(--text);cursor:pointer}
button:hover:enabled{background:var(--accent);border-color:var(--accent);color:#fff}button:disabled{opacity:.45;cursor:default}
.note{border:1px solid var(--accent);background:#f3eefa;color:var(--text);padding:6px 8px;margin:0 0 32px}
textarea,input[type=text]{width:100%;font:11px/1.4 monospace;border:1px solid var(--line);padding:4px;margin-bottom:32px}
input[type=text]{width:80px}td.sub{padding-left:24px}
pre{border:1px solid var(--line);background:var(--alt);padding:4px;margin:0 0 32px;font-size:11px;white-space:pre-wrap;overflow-wrap:anywhere}
@media (max-width:700px){body{grid-template-columns:1fr;row-gap:32px}
  nav{position:static;display:grid;grid-template-columns:repeat(auto-fit,minmax(84px,1fr));gap:6px;border:0}nav a{border:1px solid var(--line)}nav a:last-child{border-bottom:1px solid var(--line)}}
"""

NAV = [("/", "mattsync"), ("/outofsync", "Out of sync"), ("/snapshots", "Snapshots"), ("/settings", "Settings")]


def button(action, label, confirm="", **fields):
    hidden = "".join(f'<input type="hidden" name="{k}" value="{e(v)}">' for k, v in fields.items())
    ask = f' onsubmit="return confirm(\'{e(confirm)}\')"' if confirm else ""
    return f'<form method="post" action="{action}"{ask}>{hidden}<button{" disabled" if RUNNING["job"] else ""}>{e(label)}</button></form>'


def tail(log):
    try:
        with open(os.path.join(STATE, log + ".log")) as f:
            return "".join(f.readlines()[-LOG_TAIL_LINES:])
    except FileNotFoundError:
        return ""


def status_page():
    runs = load_json(RUNS_PATH, [])
    rows = "".join(f'<tr><td><span class="dot {"up" if r["ok"] else "down"}"></span>{e(r["job"])}</td><td>{when(r["start"])}</td>'
                   f'<td>{(r["end"] - r["start"]) / 60:.0f} min</td><td><small>{e(r["msg"])}</small></td></tr>' for r in runs)
    last = {j: next((r for r in runs if r["job"] == j), None) for j in ("mirror", "backup")}
    summary = "<br>".join(f'{j}: {"never run" if not r else ("ok" if r["ok"] else "FAILED") + " · " + when(r["end"])}'
                          for j, r in last.items())
    logs = "".join(f"<h2>Last {k} log</h2><pre>{e(t)}</pre>" for k in ("mirror", "backup", "action") if (t := tail(k)))
    return (f'<p><b>mattbot → geebot</b> · nightly at {e(cfg()["run_at"])} · '
            f'{"busy" if RUNNING["job"] else "idle"}</p>'
            f'<p>{summary}</p>'
            f'<p>{button("/run", "run mirror", job="mirror")} {button("/run", "run backup", job="backup")} '
            f'{button("/run", "run both", job="both")}</p>'
            f'<h2>Runs</h2><div class="tbl"><table><tr><th>Job</th><th>Started</th><th>Took</th><th>Result</th></tr>{rows}</table></div>'
            f'{logs}')


def oos_page():
    oos = load_json(OOS_PATH, None)
    head = f'<p>Files in the geebot mirror that are gone from mattbot, from a delete or a rename here. The nightly run never ' \
           f'deletes on geebot, so they stay until you pick. {button("/rescan", "rescan")}</p>'
    if not oos:
        return head + "<p>Not scanned yet. It runs after every mirror, or press rescan.</p>"
    info = f'<p>Last scan {when(oos["at"])} · {oos["pending"]} files waiting for the next mirror run</p>'
    if oos["error"]:
        return head + info + f'<p><b>Scan failed:</b> {e(oos["error"])}</p>'
    if not oos["paths"]:
        return head + info + "<p><b>In sync.</b></p>"
    rows = "".join(f'<tr><td>{e(p)}</td><td>{button("/fix", "copy back to mattbot", path=p, action="copy back")} '
                   f'{button("/fix", "delete on geebot", f"delete {p} on geebot? no undo", path=p, action="delete")}</td></tr>'
                   for p in oos["paths"])
    return head + info + f'<div class="tbl"><table><tr><th>Only on geebot</th><th>Do</th></tr>{rows}</table></div>'


def snapshots_page():
    try:
        snaps = json.loads(restic_json("snapshots"))
    except (RuntimeError, subprocess.TimeoutExpired) as err:
        return f"<p><b>Can't list snapshots:</b> {e(str(err))}</p>"
    rows = "".join(
        f'<tr><td><a href="/browse?id={s["short_id"]}&path=/">{s["short_id"]}</a></td><td>{e(s["time"][:16].replace("T", " "))}</td>'
        f'<td>{s.get("summary", {}).get("total_bytes_processed", 0) / 1e9:.1f} GB</td>'
        f'<td><small>{e(", ".join(p.removeprefix(HOST) for p in s["paths"]))}</small></td></tr>' for s in reversed(snaps))
    return (f'<p>Versioned backups on geebot. Open one to browse it and restore. Restores go to {RESTORE_DIR}/&lt;snapshot&gt; '
            'on mattbot, never on top of live files.</p>'
            f'<h2>Snapshots</h2><div class="tbl"><table><tr><th>Id</th><th>Time (UTC)</th><th>Size</th><th>Paths</th></tr>{rows}</table></div>')


def browse_page(snap, path):
    if not re.fullmatch(r"[0-9a-f]{8,64}", snap):
        return "<p>Bad snapshot id.</p>"
    try:
        nodes = [json.loads(l) for l in restic_json("ls", snap, path).splitlines()[1:]]  # first line is the snapshot
    except (RuntimeError, subprocess.TimeoutExpired, ValueError) as err:
        return f"<p><b>Can't list {e(path)}:</b> {e(str(err))}</p>"
    rows = "".join(
        f'<tr><td>{f"<a href=/browse?id={snap}&path={quote(n["path"])}>{e(n["name"])}/</a>" if n["type"] == "dir" else e(n["name"])}</td>'
        f'<td>{"" if n["type"] == "dir" else f"{n.get("size", 0) / 1e6:.1f} MB"}</td>'
        f'<td>{button("/restore", "restore", id=snap, path=n["path"])}</td></tr>' for n in nodes if n["path"] != path)
    up = os.path.dirname(path.rstrip("/")) or "/"
    return (f'<p><b>{snap}</b> · {e(path)} · <a href="/browse?id={snap}&path={quote(up)}">up</a> · '
            f'{button("/restore", "restore all of this", id=snap, path=path)}</p>'
            f'<div class="tbl"><table><tr><th>Name</th><th>Size</th><th></th></tr>{rows}</table></div>')


def media_entries(src):
    """Top level dirs and one level under them, as paths relative to src."""
    out = []
    for top in sorted(os.scandir(src), key=lambda d: d.name.lower()):
        if top.is_dir():
            out.append((top.name, False))
            out += [(f"{top.name}/{d.name}", True) for d in sorted(os.scandir(top.path), key=lambda d: d.name.lower())]
    return out


def settings_page():
    c = cfg()
    m, b = c["mirror"], c["backup"]
    entries = media_entries(HOST + m["src"])
    listed = {p for p, _ in entries}
    entries += [(s, False) for s in m["skip"] if s not in listed]  # gone from mattbot but kept so the copy on geebot stays protected
    rows = "".join(f'<tr><td{" class=sub" if sub else ""}><label><input type="checkbox" name="skip" value="{e(p)}"'
                   f'{" checked" if p in m["skip"] else ""}> {e(p.rsplit("/", 1)[-1] if sub else p)}</label></td></tr>'
                   for p, sub in entries)
    return (f'<form method="post" action="/settings">'
            f'<h2>Mirror: what to skip</h2><p>{e(m["src"])} → geebot:{e(m["dest"])}. Checked is not copied. '
            'Skipping something that is already on geebot leaves that copy alone.</p>'
            f'<div class="tbl"><table>{rows}</table></div>'
            f'<h2>Backup paths</h2><p>Absolute paths on mattbot, one per line. Versioned in geebot:{e(b["repo"])}</p>'
            f'<textarea name="paths" rows="12">{e(chr(10).join(b["paths"]))}</textarea>'
            '<h2>Backup excludes</h2><p>restic patterns, one per line. Starting with / means a path on mattbot, '
            'otherwise it matches a name anywhere.</p>'
            f'<textarea name="exclude" rows="8">{e(chr(10).join(b["exclude"]))}</textarea>'
            f'<h2>Nightly run time (HH:MM, 24h)</h2><input type="text" name="run_at" value="{e(c["run_at"])}">'
            '<p><button>save</button></p></form>')


def save_settings(f):
    lines = lambda k: [l.strip() for l in f.get(k, "").splitlines() if l.strip()]
    skip, paths, exclude, run_at = f.get("skip", []), lines("paths"), lines("exclude"), f.get("run_at", "").strip()
    if any(s.startswith("/") or ".." in s.split("/") for s in skip):
        return "skip entries must be relative paths inside the media dir"
    if not paths or any(not p.startswith("/") or ".." in p.split("/") for p in paths):
        return "backup paths must be absolute, like /home/kile/dev, with no .."
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", run_at):
        return "run time must be HH:MM in 24h, like 03:00"
    c = cfg()
    c["mirror"]["skip"], c["backup"]["paths"], c["backup"]["exclude"], c["run_at"] = skip, paths, exclude, run_at
    save_json(CFG_PATH, c)
    return ""


def post(path, f):
    if path == "/settings":
        return save_settings(f)
    if path == "/run":
        fn = {"mirror": mirror_job, "backup": backup_job, "both": nightly_job}.get(f.get("job"))
        return start(f["job"], fn) if fn else "unknown job"
    if path == "/rescan":
        return start("scan", scan)
    if path == "/fix":
        p, action = f.get("path", ""), f.get("action")
        # only paths the last scan found, so a forged form can't point rm at anything else
        if p not in load_json(OOS_PATH, {}).get("paths", []) or action not in ("delete", "copy back"):
            return "that path is not in the out of sync list anymore, rescan"
        return start(f"{action} {p}", lambda: fix(p, action))
    if path == "/restore":
        snap, p = f.get("id", ""), f.get("path", "")
        if not re.fullmatch(r"[0-9a-f]{8,64}", snap) or not p.startswith("/"):
            return "bad snapshot id or path"
        return start(f"restore {p}", lambda: restore(snap, p))
    return "unknown action"


def page(path, body, host, msg=""):
    notes = f'<p class="note">{e(msg)}</p>' if msg else ""
    if RUNNING["job"]:
        notes += (f'<p class="note">Running <b>{e(RUNNING["job"])}</b> since {when(RUNNING["since"])}. '
                  'Buttons come back when it finishes. Log is on the <a href="/">status page</a>.</p>')
    refresh = f'<meta http-equiv="refresh" content="{BUSY_REFRESH_S}">' if RUNNING["job"] and path == "/" else ""
    nav = "".join(f'<a href="{h}"{" class=active" if h == path else ""}>{e(t)}</a>' for h, t in NAV)
    nav += f'<a href="http://{e(host)}:{REGISTRY_PORT}">registry ↗</a>'
    icon = ("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Crect width='16' height='16' "
            f"fill='{ACCENT.replace('#', '%23')}'/%3E%3Ctext x='8' y='12.5' font-family='Verdana' font-size='12' fill='white' "
            "text-anchor='middle'%3Es%3C/text%3E%3C/svg%3E")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>mattsync</title><link rel="icon" href="{icon}">{refresh}
<style>:root{{--accent:{ACCENT};--accent-hover:{ACCENT_HOVER}}}{CSS}</style></head>
<body><nav>{nav}</nav><main>{notes}{body}</main></body></html>"""


PAGES = {"/": status_page, "/outofsync": oos_page, "/snapshots": snapshots_page, "/settings": settings_page}


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        msg = q.get("msg", "")
        if u.path == "/browse":
            return self.send_html(page(u.path, browse_page(q.get("id", ""), q.get("path", "/")), self.host(), msg))
        if u.path not in PAGES:
            return self.send_error(404)
        self.send_html(page(u.path, PAGES[u.path](), self.host(), msg))

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        f = {k: v if k == "skip" else v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}
        path = urlsplit(self.path).path
        err = post(path, f)
        msg = err or ("Saved. The next run uses it." if path == "/settings" else "")
        # back to the page the button was on, path only so a forged Referer can't redirect off this box
        ref = urlsplit(self.headers.get("Referer") or "/")
        q = [(k, v) for k, v in parse_qs(ref.query).items() if k != "msg"] + ([("msg", [msg])] if msg else [])
        self.send_response(303)
        self.send_header("Location", (ref.path or "/") + ("?" + urlencode(q, doseq=True) if q else ""))
        self.end_headers()

    def host(self):
        return (self.headers.get("Host") or "localhost").rsplit(":", 1)[0]

    def send_html(self, text, code=200):
        data = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def setup():
    """Idempotent: makes what's missing, stops with the next step when geebot doesn't take the key yet."""
    c = cfg()
    key = os.path.join(SSH_DIR, "id_ed25519")
    if not os.path.exists(key):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "mattsync@mattbot", "-f", key], check=True)
    with open(os.path.join(SSH_DIR, "config"), "w") as f:
        # accept-new: first connect is over tailscale, which already authenticates the peer
        f.write(f'Host geebot\n  HostName {c["geebot"]}\n  User {c["user"]}\n  IdentityFile {key}\n'
                '  StrictHostKeyChecking accept-new\n  ServerAliveInterval 30\n')
    pw = os.environ["RESTIC_PASSWORD_FILE"]
    if not os.path.exists(pw):
        with open(os.open(pw, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            f.write(secrets.token_urlsafe(32))
    if subprocess.run(["ssh", "-o", "BatchMode=yes", "geebot", "true"]).returncode:
        with open(key + ".pub") as f:
            sys.exit(f"geebot doesn't take the key yet. on geebot add this line to ~/.ssh/authorized_keys, then rerun setup:\n{f.read()}")
    if subprocess.run(["restic", "cat", "config"], capture_output=True).returncode:
        subprocess.run(["restic", "init"], check=True)
    print("ready. copy state/restic-pass somewhere off mattbot: without it the backups can't be read")


os.environ["RESTIC_REPOSITORY"] = f'sftp:geebot:{cfg()["backup"]["repo"]}'

if __name__ == "__main__" and sys.argv[1:] == ["setup"]:
    setup()
elif __name__ == "__main__":
    threading.Thread(target=nightly, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
