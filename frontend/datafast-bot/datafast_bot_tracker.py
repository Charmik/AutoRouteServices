#!/usr/bin/env python3
"""DataFast bot traffic tracking for routecycle.com (https://datafa.st/docs/bot-traffic-tracking).

routecycle.com is a static Vue build served by nginx on the DigitalOcean box, so DataFast's Node
middleware does not fit. This daemon follows the nginx access log (default "combined" format) and
POSTs each crawler page request to https://datafa.st/api/ai-crawls. DataFast classifies the
user agent and verifies the IP itself; the local user-agent check is only a pre-filter.

Runs as the systemd unit datafast-bot.service on the box. Standard library only.
  --dry-run          print the events instead of sending them
  --from-start       read the log from the beginning (default: only new lines)
"""
import argparse
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.request

WEBSITE_ID = "dfid_HNl9qg7xrH7hJ492GRaF3"  # public tracking id, same one as the browser script
DOMAIN = "routecycle.com"
ENDPOINT = "https://datafa.st/api/ai-crawls"
LOG_PATH = "/var/log/nginx/access.log"
AUTH_TOKEN = os.environ.get("DATAFAST_BOT_TOKEN")  # optional dfbot_... token

COMBINED = re.compile(
    r'^(?P<ip>\S+) \S+ \S+ \[[^\]]+\] "(?P<method>[A-Z]+) (?P<target>\S+) [^"]*" '
    r'(?P<status>\d{3}) \S+ "[^"]*" "(?P<ua>[^"]*)"'
)
CRAWLER_HINTS = ("bot", "crawler", "spider", "chatgpt", "gptbot", "claude", "perplexity",
                 "bing", "google", "applebot", "bytespider", "ccbot")
SKIP_PREFIXES = ("/api/", "/api?", "/reverse", "/assets/")
STATIC_EXT = re.compile(r"\.(js|mjs|css|map|png|jpe?g|gif|svg|ico|webp|avif|woff2?|ttf|json|webmanifest|gpx)$",
                        re.IGNORECASE)
QUEUE_MAX = 2000

events = queue.Queue(maxsize=QUEUE_MAX)


def to_event(line):
    """Returns the DataFast payload for a crawler page request, or None."""
    m = COMBINED.match(line)
    if not m or m["method"] not in ("GET", "HEAD"):
        return None
    ua = m["ua"]
    if not any(h in ua.lower() for h in CRAWLER_HINTS):
        return None
    status = int(m["status"])
    if 300 <= status < 400:  # http->https / www->apex redirects; the follow-up request is tracked
        return None
    path = m["target"].split("?", 1)[0].split("#", 1)[0]  # query strings deliberately dropped
    if not path.startswith("/") or path.startswith(SKIP_PREFIXES) or STATIC_EXT.search(path):
        return None
    return {
        "websiteId": WEBSITE_ID,
        "domain": DOMAIN,
        "href": f"https://{DOMAIN}{path}",
        "ai": {"userAgent": ua, "ip": m["ip"], "statusCode": status, "source": "server_middleware"},
    }


def send(event):
    headers = {"Content-Type": "application/json"}
    if AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {AUTH_TOKEN}"
    req = urllib.request.Request(ENDPOINT, data=json.dumps(event).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:  # network trouble: best effort, never stop following the log
        print(f"send failed: {e}", file=sys.stderr, flush=True)
        return None


def sender():
    sent = failed = 0
    last_report = time.monotonic()
    while True:
        event = events.get()
        status = send(event)
        if status == 429:
            time.sleep(5)
        if status == 200:
            sent += 1
        else:
            failed += 1
            if status is not None:
                print(f"datafast answered {status} for {event['href']}", file=sys.stderr, flush=True)
        if time.monotonic() - last_report > 3600:
            print(f"last hour: sent={sent} failed={failed} queued={events.qsize()}", flush=True)
            sent = failed = 0
            last_report = time.monotonic()


def follow(path, from_start):
    """Yields lines appended to path, reopening it after logrotate."""
    f = open(path, "r", errors="replace")
    if not from_start:
        f.seek(0, os.SEEK_END)
    inode = os.fstat(f.fileno()).st_ino
    buf = ""
    while True:
        chunk = f.readline()
        if chunk:
            buf += chunk
            if buf.endswith("\n"):
                yield buf
                buf = ""
            continue
        time.sleep(1)
        try:
            st = os.stat(path)
        except FileNotFoundError:
            continue
        if st.st_ino != inode or st.st_size < f.tell():  # rotated or truncated
            f.close()
            f = open(path, "r", errors="replace")
            inode = os.fstat(f.fileno()).st_ino
            buf = ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default=LOG_PATH)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--from-start", action="store_true")
    args = ap.parse_args()

    if not args.dry_run:
        threading.Thread(target=sender, daemon=True).start()
    print(f"following {args.log} (dry_run={args.dry_run})", flush=True)
    for line in follow(args.log, args.from_start):
        event = to_event(line)
        if event is None:
            continue
        if args.dry_run:
            print(json.dumps(event), flush=True)
            continue
        try:
            events.put_nowait(event)
        except queue.Full:
            pass  # DataFast slow or down: drop rather than grow memory on a 1 GB box


if __name__ == "__main__":
    main()
