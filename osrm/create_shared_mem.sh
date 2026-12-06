#!/usr/bin/env bash
# Loads part1/part2 into OSRM shared memory (hz4 road and hz1 gravel alike). part3 is NOT loaded on
# purpose: the backend opens it with mmap (routing.service.osrm.<profile>.use.mmap.<region>=true).
# Old segments are removed first and the load is refused if they are not really gone:
# ipcrm/--spring-clean only MARK a segment, its RAM stays until the last process detaches,
# and osrm-datastore allocates the new region before freeing the old one -> two copies -> OOM.
set -euo pipefail

OSRM_BUILD=~/disk/osrm-backend/build
NEED_GB=${NEED_GB:-220}   # road part1 ~150GiB + part2 ~64GiB (measured 213GiB, when road part1 still had africa) + margin

# The split's parts sit in osrm/<profile>/: osrm/road/ on hz4 (next to osrm/walk/, mmap only), osrm/gravel/ on hz1.
# A host still on the old layout (parts directly in osrm/) loads those.
GRAPH_DIR=/home/charm/data/osrm
if [ -d "$GRAPH_DIR/road/part1" ] && [ -d "$GRAPH_DIR/gravel/part1" ]; then
  echo "Both $GRAPH_DIR/road and $GRAPH_DIR/gravel exist: only one split goes into shared memory"; exit 1
elif [ -d "$GRAPH_DIR/road/part1" ]; then
  GRAPH_DIR=$GRAPH_DIR/road
elif [ -d "$GRAPH_DIR/gravel/part1" ]; then
  GRAPH_DIR=$GRAPH_DIR/gravel
fi

cd "$OSRM_BUILD"

if pgrep -x osrm-datastore >/dev/null || pgrep -x osrm-routed >/dev/null; then
  echo "osrm-datastore/osrm-routed is running, stop it first:"; pgrep -a 'osrm-(datastore|routed)'; exit 1
fi

# Remove every segment of this user directly (--spring-clean silently aborts unless you type 'Y')
for id in $(ipcs -m | awk -v u="$USER" '$3==u {print $2}'); do ipcrm -m "$id"; done
./osrm-datastore --remove-locks

if [ -n "$(ipcs -m | awk -v u="$USER" '$3==u')" ]; then
  echo "Old shared memory is still held (status 'dest' = attached by the process in lpid/cpid):"
  ipcs -m; ipcs -m -p; exit 1
fi

avail_gb=$(awk '/MemAvailable/ {print int($2/1048576)}' /proc/meminfo)
if [ "$avail_gb" -lt "$NEED_GB" ]; then
  echo "Only ${avail_gb}GiB available, need ${NEED_GB}GiB (override with NEED_GB=...)"; free -h; exit 1
fi

echo "Loading the parts of $GRAPH_DIR"
./osrm-datastore --dataset-name=part1 "$GRAPH_DIR/part1/planet-part1-modified"
./osrm-datastore --dataset-name=part2 "$GRAPH_DIR/part2/planet-part2-modified"
./osrm-datastore --list
ipcs -m
free -h

# Debug only (never used by the app):
#./osrm-routed --algorithm ch --shared-memory on --dataset-name part1
#./osrm-routed --algorithm ch --shared-memory on --dataset-name part2


# check shared-memory files
#JAVA_PID=$(pgrep -f "AutoRoute.jar" | head -1)
#cat /proc/$JAVA_PID/maps | grep -i "shmem\|osrm"
