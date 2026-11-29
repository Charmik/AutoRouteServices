#!/usr/bin/env bash
# Nightly AutoRoute master CI check (cron on hz2, 03:00 Europe/Berlin). Extra args go to ci_watch.py
# (--dry-run, --no-claude). State, secrets and logs: ~/disk/ci-watch. See deploy.sh.
set -euo pipefail
BASE="$HOME/disk/ci-watch"
DIR="$(cd "$(dirname "$0")" && pwd)"
export PATH="$BASE/bin:/usr/local/bin:/usr/bin:/bin"
mkdir -p "$BASE/logs"
exec 9>"$BASE/run.lock"
flock -n 9 || { echo "already running"; exit 0; }

set -a
. "$BASE/data/telegram.env"
set +a

send_error() {
  curl -s -o /dev/null --max-time 30 "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/sendMessage" \
    --data-urlencode "chat_id=$TELEGRAM_CHAT_ID" \
    --data-urlencode "text=AutoRoute CI watch on hz2 crashed: $1 (see ~/disk/ci-watch/logs/$(date +%F).log)"
}

if [ ! -f "$BASE/data/github.env" ]; then
  send_error "no GitHub token (~/disk/ci-watch/data/github.env); run AutoRouteServices/ci-watch/deploy.sh --github-token"
  exit 1
fi
set -a
. "$BASE/data/github.env"
set +a

LOG="$BASE/logs/$(date +%F).log"
if ! python3 "$DIR/ci_watch.py" "$@" 2>>"$LOG"; then
  case " $* " in *" --dry-run "*) ;; *) send_error "$(tail -1 "$LOG" | cut -c1-300)" ;; esac
  exit 1
fi
find "$BASE/work" -mindepth 1 -maxdepth 1 -mtime +14 -exec rm -rf {} + 2>/dev/null || true
find "$BASE/logs" -name '*.log' -mtime +60 -delete 2>/dev/null || true
