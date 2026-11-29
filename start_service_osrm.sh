#!/bin/bash
set -e

PORT=8003
# Inside an AutoRoute worktree with its own graphs (worktree.env exports AUTOROUTE_WORKTREE_OSRM=1) serve those;
# otherwise the fixed main graph, exactly as before.
if [ "$AUTOROUTE_WORKTREE_OSRM" = "1" ]; then
  OSRM_DATA_DIR="${OSRM_DATA_DIR:?OSRM_DATA_DIR must be set for a worktree with its own graphs}"
else
  OSRM_DATA_DIR="$HOME/data/osrm_road"
fi
OSRM_BINARY="$HOME/data/osrm-backend/build/osrm-routed"
LOG_FILE="$OSRM_DATA_DIR/osrm.log"

# Kill existing process on port
EXISTING_PID=$(lsof -ti tcp:$PORT 2>/dev/null || true)
if [ -n "$EXISTING_PID" ]; then
  echo "Killing existing process on port $PORT (PID: $EXISTING_PID)"
  kill $EXISTING_PID 2>/dev/null || true
  sleep 1
  if kill -0 $EXISTING_PID 2>/dev/null; then
    kill -9 $EXISTING_PID 2>/dev/null || true
  fi
fi

# Also stop Docker osrm-backend if running
if docker ps -q -f name=osrm-backend 2>/dev/null | grep -q .; then
  echo "Stopping Docker osrm-backend container"
  docker stop osrm-backend 2>/dev/null || true
fi

echo "Starting OSRM on port $PORT (log: $LOG_FILE)"
nohup "$OSRM_BINARY" --algorithm mld --mmap on "$OSRM_DATA_DIR/merged.osrm" -p $PORT > "$LOG_FILE" 2>&1 &
NEW_PID=$!

# Wait for ready
for i in $(seq 1 10); do
  if curl -s "http://localhost:$PORT/route/v1/bicycle/33.0,34.7;33.1,34.7" > /dev/null 2>&1; then
    echo "OSRM ready on port $PORT (PID: $NEW_PID)"
    exit 0
  fi
  sleep 1
done

echo "WARNING: OSRM may not be ready yet, check $LOG_FILE"
