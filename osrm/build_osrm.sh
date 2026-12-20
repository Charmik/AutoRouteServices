set -x
PROFILE="road"
if [ "$1" = "--profile" ]; then PROFILE="$2"; fi
if [ "$PROFILE" != "road" ] && [ "$PROFILE" != "gravel" ] && [ "$PROFILE" != "walk" ] && [ "$PROFILE" != "match" ]; then
  echo "ERROR: unknown profile '$PROFILE' (road|gravel|walk|match)"
  exit 1
fi
if [ "$PROFILE" = "match" ]; then
  # The Strava matcher's graph (match.lua: every highway at one flat speed, routing.service.match). Built straight from
  # an original extract, named after it, into $OSRM_MATCH_DATA_DIR (default ~/data/osrm_match):
  #   build_osrm.sh --profile match ~/data/geofabric/osm/cyprus.osm.pbf   ->  ~/data/osrm_match/cyprus.osrm*
  # No traffic CSV (one speed for every way), no ModifyOsmWays (it only adds surface tags, match.lua reads none), no
  # driving_side data, MLD (partition + customize). Fails loud: a half-built graph must not look like a graph.
  PBF="$3"
  if [ -z "$PBF" ] || [ ! -f "$PBF" ]; then echo "ERROR: usage: $0 --profile match <file.osm.pbf> (got '$PBF')"; exit 1; fi
  if [ -z "$OSRM_SOURCES" ] || [ -z "$AUTOROUTE_SERVICES_DIR" ]; then echo "ERROR: OSRM_SOURCES / AUTOROUTE_SERVICES_DIR not set"; exit 1; fi
  NAME="$(basename "$PBF" .osm.pbf)"
  OUT_DIR="${OSRM_MATCH_DATA_DIR:-$HOME/data/osrm_match}"
  THREADS="$(getconf _NPROCESSORS_ONLN)"
  mkdir -p "$OUT_DIR" && cd "$OUT_DIR" || exit 1
  rm -f "$OUT_DIR/$NAME".osrm* "$OUT_DIR/match.lua"
  cp "$AUTOROUTE_SERVICES_DIR/osrm/match.lua" . || exit 1
  COPIED_PBF=false
  if [ "$(cd "$(dirname "$PBF")" && pwd)/$(basename "$PBF")" != "$OUT_DIR/$NAME.osm.pbf" ]; then
    cp "$PBF" "$NAME.osm.pbf" || exit 1
    COPIED_PBF=true
  fi
  "$OSRM_SOURCES/build/osrm-extract" -t "$THREADS" -p match.lua "$NAME.osm.pbf" || { echo "osrm-extract failed"; exit 1; }
  # the copy is only extract's input
  if [ "$COPIED_PBF" = true ]; then rm -f "$NAME.osm.pbf"; fi
  "$OSRM_SOURCES/build/osrm-partition" -t "$THREADS" "$NAME.osrm" || { echo "osrm-partition failed"; exit 1; }
  "$OSRM_SOURCES/build/osrm-customize" -t "$THREADS" "$NAME.osrm" || { echo "osrm-customize failed"; exit 1; }
  exit 0
fi
if [ "$PROFILE" = "walk" ]; then
  LUA_FILE="foot.lua"
  OUT_DIR="${OSRM_WALK_DATA_DIR:-$HOME/data/osrm_walk}"
  # Walk preferences (foot heatmap, parks, water, big roads) come as *x / /x multipliers in traffic_dump_walk.csv
  # from the same TrafficDumpCsvTask run (-> traffic_final_walk.csv); dark ground in a walked quarter as an absolute
  # crawl (WalkCsvRates.DARK_WALKED_SPEED), so foot.lua's hiking-route boost cannot lift it.
elif [ "$PROFILE" = "gravel" ]; then
  LUA_FILE="gravel.lua"
  OUT_DIR="${OSRM_GRAVEL_DATA_DIR:-$HOME/data/osrm_gravel}"
  # Gravel uses the surface-aware traffic CSV (no asphalt popularity boost). Produced by the same
  # TrafficDumpCsvTask run as the road CSV (traffic_dump_gravel.csv -> traffic_final_gravel.csv).
else
  LUA_FILE="bicycle.lua"
  if [ -z "$OSRM_DATA_DIR" ]; then
      echo "ERROR: OSRM_DATA_DIR is not set"
      exit 1
  fi
  OUT_DIR="$OSRM_DATA_DIR"
fi
# Leave half the cores free while World of Warcraft is running, so the game stays playable.
NPROC="$(getconf _NPROCESSORS_ONLN)"
THREADS="$NPROC"
if pgrep -f "World of Warcraft" >/dev/null 2>&1; then
  THREADS=$(( NPROC / 2 ))
  [ "$THREADS" -lt 1 ] && THREADS=1
  echo "World of Warcraft is running - limiting OSRM to $THREADS of $NPROC threads"
fi

# Every traffic CSV is profile-suffixed: traffic_final_road.csv / traffic_final_gravel.csv / traffic_final_walk.csv.
TRAFFIC_CSV_NAME="traffic_final_${PROFILE}.csv"
TRAFFIC_CSV="$GEOFABRIC_DIR/traffic_dumps/$TRAFFIC_CSV_NAME"
# Where merged.osm.pbf lives (written by `mm`). An AutoRoute worktree points this at its own dir so its
# merge never clobbers the main tree's; everywhere else it is $GEOFABRIC_DIR, as before.
MERGE_DIR="${OSRM_MERGE_DIR:-$GEOFABRIC_DIR}"
mkdir -p "$OUT_DIR"
cd "$OUT_DIR" || exit
rm -rf "$OUT_DIR"/*
cp "$AUTOROUTE_SERVICES_DIR/osrm/$LUA_FILE" "$MERGE_DIR"

#cp "$GEOFABRIC_DIR/$LUA_FILE" "$GEOFABRIC_DIR/merged.osm.pbf" "$GEOFABRIC_DIR/traffic_dumps/traffic_final_turns.csv" .
cp "$MERGE_DIR/$LUA_FILE" "$MERGE_DIR/merged.osm.pbf" .

# Stage the profile's traffic CSV under its own name, so the build dir shows which profile it came from.
if [ ! -f "$TRAFFIC_CSV" ]; then echo "ERROR: traffic CSV not found: $TRAFFIC_CSV"; exit 1; fi
cp "$TRAFFIC_CSV" .
#if [ -f "$GEOFABRIC_DIR/traffic_dumps/traffic_final_turns.csv" ]; then
#    cp "$GEOFABRIC_DIR/traffic_dumps/traffic_final_turns.csv" .
#fi
cp -r "$OSRM_SOURCES/profiles/lib" .
cp "$AUTOROUTE_SERVICES_DIR/osrm/lib/bike_common.lua" lib/
cp "$OSRM_SOURCES/data/driving_side.geojson" .

"$OSRM_SOURCES/build/osrm-extract" -t "$THREADS" --location-dependent-data driving_side.geojson -p "$LUA_FILE" merged.osm.pbf || echo "osrm-extract failed"
"$OSRM_SOURCES/build/osrm-partition" -t "$THREADS" merged.osrm || echo "osrm-partition failed"
CUSTOMIZE_ARGS="--segment-speed-file $TRAFFIC_CSV_NAME"
#if [ -f traffic_final_turns.csv ]; then
#    CUSTOMIZE_ARGS="$CUSTOMIZE_ARGS --turn-penalty-file traffic_final_turns.csv"
#fi
"$OSRM_SOURCES/build/osrm-customize" -t "$THREADS" merged.osrm --segment-speed-file "$TRAFFIC_CSV_NAME" || echo "osrm-customize failed"
#"$OSRM_SOURCES/build/osrm-customize" merged.osrm --segment-speed-file "$TRAFFIC_CSV_NAME" --turn-penalty-file traffic_final_turns.csv || echo "osrm-customize failed"
