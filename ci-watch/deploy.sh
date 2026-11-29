#!/usr/bin/env bash
# Deploys the nightly master-CI check to hz2 and schedules it at 03:00 (hz2 time, Europe/Berlin).
#   ./deploy.sh                 rsync code to hz2:~/data/AutoRouteServices/ci-watch, install gh, write telegram.env, cron
#   ./deploy.sh --github-token  same, and read a GitHub token from stdin into hz2:~/disk/ci-watch/data/github.env
#                               (fine-grained PAT on Charmik/AutoRoute: Actions = read+write, Contents + Metadata = read-only)
# Reports go to the Telegram group "CI fails" via @messageConsoleSenderBot (token from ~/.routecycle-qa/telegram.env).
set -euo pipefail
HOST="charm@88.99.161.250"
CODE="data/AutoRouteServices/ci-watch"
STATE="disk/ci-watch"
CHAT_ID="-4993584090"   # Telegram group "CI fails"
GH_VERSION="2.105.0"
cd "$(dirname "$0")"

ssh "$HOST" "mkdir -p $CODE $STATE/data $STATE/bin $STATE/logs && chmod 700 $STATE/data"
rsync -a --delete --exclude '__pycache__' ./ "$HOST:$CODE/"

BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$HOME/.routecycle-qa/telegram.env" | cut -d= -f2-)
printf 'TELEGRAM_BOT_TOKEN=%s\nTELEGRAM_CHAT_ID=%s\n' "$BOT_TOKEN" "$CHAT_ID" \
  | ssh "$HOST" "umask 077 && cat > $STATE/data/telegram.env"

if [ "${1:-}" = "--github-token" ]; then
  read -r -s -p "GitHub token: " TOKEN; echo
  printf 'GH_TOKEN=%s\n' "$TOKEN" | ssh "$HOST" "umask 077 && cat > $STATE/data/github.env"
fi

ssh "$HOST" "set -e; cd $STATE
  if ! bin/gh --version 2>/dev/null | grep -q $GH_VERSION; then
    curl -sfL https://github.com/cli/cli/releases/download/v$GH_VERSION/gh_${GH_VERSION}_linux_amd64.tar.gz \
      | tar -xz -O gh_${GH_VERSION}_linux_amd64/bin/gh > bin/gh && chmod +x bin/gh
  fi
  bin/gh --version | head -1
  test -f data/github.env || echo 'WARNING: no data/github.env yet, run ./deploy.sh --github-token'
  chmod +x \$HOME/$CODE/run.sh
  (crontab -l 2>/dev/null | grep -v '$CODE/run.sh'; echo '0 3 * * * \$HOME/$CODE/run.sh >> \$HOME/$STATE/logs/cron.log 2>&1') | crontab -
  crontab -l | grep '$CODE/run.sh'"
