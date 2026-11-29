#!/usr/bin/env bash
# HZ1 (gravel server): osrm-routed instances that hz4/hz5 call for Strava ride map matching
# (visited nodes + new kilometres). One per gravel part, on the graphs the HZ1 backend already uses
# (see AutoRoute app-prod-hz1.properties):
#   part1 (europe_asia)        -> :5001, shared memory dataset "part1" (load it first: create_shared_mem.sh)
#   part2 (north_america)      -> :5002, shared memory dataset "part2"
#   part3 (africa_sa_oceania)  -> :5003, mmap from disk
# The AutoRoute side is strava.match.* in app-prod.properties.
#
# osrm-routed has NO authentication: firewall 5001-5003 so only hz4 (65.21.136.166) and
# hz5 (176.9.23.116) can reach them, e.g.
#   ufw allow from 65.21.136.166 to any port 5001:5003 proto tcp
#   ufw allow from 176.9.23.116  to any port 5001:5003 proto tcp
#   ufw deny 5001:5003/tcp
#
# --max-matching-size must be >= strava.match.max.points.per.request (500): osrm-routed's default (100)
# answers TooBig to bigger requests, which the client treats as "could not match".
set -euo pipefail

OSRM_BUILD=${OSRM_BUILD:-~/disk/osrm-backend/build}
ALGORITHM=${ALGORITHM:-mld}
LOG_DIR=${LOG_DIR:-~/logs/osrm-match}
PART3=/home/charm/data/osrm/part3/planet-part3-modified.osrm

mkdir -p "$LOG_DIR"

if pgrep -f "osrm-routed.*-p 500[123]" >/dev/null; then
  echo "match osrm-routed already running, stop it first:"; pgrep -af "osrm-routed.*-p 500[123]"; exit 1
fi

start() {
  local name=$1 port=$2; shift 2
  nohup "$OSRM_BUILD/osrm-routed" --algorithm "$ALGORITHM" --max-matching-size 500 "$@" -p "$port" >"$LOG_DIR/$name.log" 2>&1 &
  echo "started $name on :$port (pid $!, log $LOG_DIR/$name.log)"
}

start part1 5001 --shared-memory on --dataset-name part1
start part2 5002 --shared-memory on --dataset-name part2
start part3 5003 --mmap on "$PART3"

sleep 5
# A full-size request (500 points, as the client sends), so a too-small --max-matching-size or HTTP
# header limit fails here, not silently in prod. A NoSegment answer still proves it is up and matching.
COORDS=$(awk 'BEGIN { for (i = 0; i < 500; i++) printf "%s%.6f,%.6f", (i ? ";" : ""), i * 0.0001, 0 }')
RADIUSES=$(awk 'BEGIN { for (i = 0; i < 500; i++) printf "%s15", (i ? ";" : "") }')
for port in 5001 5002 5003; do
  curl -s --max-time 30 "http://localhost:$port/match/v1/bicycle/$COORDS?radiuses=$RADIUSES" \
    | grep -q '"code":"\(Ok\|NoSegment\|NoMatch\)"' \
    && echo ":$port OK" || { echo ":$port NOT answering a 500-point match"; exit 1; }
done
