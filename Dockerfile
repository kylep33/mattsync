FROM python:3.12-alpine
# stdlib python; rsync, restic and ssh do the copying
RUN apk add --no-cache rsync restic openssh-client
WORKDIR /app
COPY mattsync.py .
EXPOSE 7778
HEALTHCHECK --interval=30s --timeout=3s CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:7778/', timeout=2)"
ENTRYPOINT ["python3", "-u", "mattsync.py"]
