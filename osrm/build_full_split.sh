#!/bin/bash
set -x
#sudo apt-get install -y osmium-tool

# Parse arguments
# $1 (required): one part (part1..part6), a range of parts (part3..6 or part3..part6), or all (all = all parts of the
#                profile; part4-6 exist for walk and match)
# $2 (required): mld or ch - which OSRM algorithm to build (match: mld only)
# $3 (required): skip, merge or full - how the merged part pbfs are made:
#                skip  - use the merged part pbfs already in path=<dir> as they are (no download, no osmium)
#                merge - no download: merge the geofabrik extracts already in path=<dir> + ModifyOsmWays
#                        (e.g. the merged parts there were built for another profile's layout)
#                full  - download the extracts, then as merge (match: no ModifyOsmWays)
# --profile road|gravel|walk|match (required, may appear anywhere): which profile to build
# path=<dir> (optional, may appear anywhere): where pbfs are downloaded and graphs built (default ~/disk). Tools stay in
#   ~/disk: osrm-backend, AutoRoute (ModifyOsmWays), traffic_dumps.
# traffic=<file> (optional, may appear anywhere): the traffic CSV for osrm-contract/osrm-customize (default
#   ~/disk/traffic_dumps/traffic_final_<profile>.csv; match uses none).
#
# Part layout (NOT the same geography per profile - the backend maps points to parts per profile:
# RoadPart / GravelPart / WalkPart / MatchPart in AutoRoute routing/osrm/geo):
#   road  : part1 = europe+asia, part2 = north-america+south-america+australia-oceania, part3 = africa
#   gravel: part1 = europe+asia, part2 = north-america, part3 = africa+south-america+australia-oceania
#   walk and match (one layout): part1 = europe west, part2 = europe east (europe-latest cut in two by AutoRoute's
#           match-split/match-europe-{west,east}.poly), part3 = asia, part4 = north-america, part5 = africa,
#           part6 = south-america+australia-oceania+central-america+antarctica (WalkPart, MatchPart)
# Prod serves road/gravel part1+part2 from shared memory (create_shared_mem.sh) and part3 with --mmap. Walk (template
# app-prod-walk.properties, hz4): all 6 parts with mmap, no shared memory. Match (the Strava matcher's graph, match.lua, one
# flat speed): all 6 parts with mmap on hz5 (app-prod-hz5.properties), no traffic CSV, no ModifyOsmWays.
# Every mmap part is extracted with --spatial-node-ids (needs osrm-backend branch spatial-node-ids in ~/disk/osrm-backend).
# All parts are extracted first, then one osrm-filter-traffic pass (same branch) writes part<N>/traffic/<traffic csv
# name>: the lines of the traffic CSV whose nodes are in part N. Contract/customize read it; deleted when the part is done.
# Disk: every requested part's extract output (incl. .ebg/.cnbg/... intermediates) and all filtered CSVs (together ~ the
# full CSV) now sit on disk at once, until each part's contract/customize finishes.
# Rebuild all parts together ("all"): parts of different layouts don't fit together.

#/home/charm/disk/osrm-backend/build/osrm-contract -t 12 planet-part1-modified.osrm --segment-speed-file /home/charm/disk/traffic_dumps/traffic_final_gravel.csv
#cd ~/data
#sudo swapoff -a
#rm -f swap
#sudo fallocate -l 150G swap # 256RAM + 440 is not enough for extract
#sudo chmod 600 swap
#sudo mkswap swap
#sudo swapon swap
#echo '/home/remote1/disk/swap none swap sw 0 0' | sudo tee -a /etc/fstab
#sudo swapon -p 32767 swap
#sudo swapon -p 1 swap
#sudo systemctl stop systemd-oomd
#sudo systemctl stop systemd-oomd.socket

usage() {
    echo "Usage: $0 <partN|partN..M|all> <mld|ch> <skip|merge|full> --profile <road|gravel|walk|match> [path=<dir>] [traffic=<file>]"
    echo "  partN|partN..M|all - which parts to process (required): one part (part2), a range (part3..6 = parts 3,4,5,6;"
    echo "    part3..part6 also works) or all (every part; part4-6 are walk/match only)"
    echo "  mld|ch - OSRM algorithm: mld (partition+customize) or ch (contract) (required; match: mld)"
    echo "  skip|merge|full - pbf preparation (required):"
    echo "    skip  - use the merged part pbfs already in path=<dir>"
    echo "    merge - merge the geofabrik extracts already in path=<dir> + ModifyOsmWays, no download"
    echo "    full  - download the extracts, then as merge (match: no ModifyOsmWays)"
    echo "  --profile road|gravel|walk|match - profile to build (required)"
    echo "  path=<dir> - where to download pbfs and build graphs (optional, default ~/disk)"
    echo "  traffic=<file> - traffic CSV (optional, default ~/disk/traffic_dumps/traffic_final_<profile>.csv)"
    echo "  -h, --help - show this help"
    echo "Examples:"
    echo "  $0 all ch full --profile road                      # download + build all road parts in ~/disk"
    echo "  $0 all ch merge --profile gravel                   # re-merge gravel parts from extracts already in ~/disk"
    echo "  $0 part2 mld skip --profile walk path=/mnt/big/osrm  # rebuild walk part2 from pbfs already in /mnt/big/osrm"
    echo "  $0 part3..6 mld full --profile match               # download + build match parts 3, 4, 5 and 6"
}

PROFILE=""
POSITIONAL=()
while [ $# -gt 0 ]; do
    case "$1" in
        --profile) PROFILE="$2"; shift; shift ;; # two shifts, not `shift 2`: a bare trailing --profile would loop forever
        path=*) DATA_DIR="${1#path=}"; shift ;;
        traffic=*) TRAFFIC_OVERRIDE="${1#traffic=}"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) POSITIONAL+=("$1"); shift ;;
    esac
done
set -- "${POSITIONAL[@]}"
if [ $# -gt 3 ]; then
    # e.g. a bare dir instead of path=<dir>: fail instead of silently building in ~/disk
    echo "Error: unexpected argument(s): ${*:4} (a directory goes as path=<dir>)"
    usage
    exit 1
fi
# Absolute: ModifyOsmWays runs from ~/disk/AutoRoute and the osmium cut config is read from another dir.
DATA_DIR="${DATA_DIR:-$HOME/disk}"
mkdir -p "$DATA_DIR" && DATA_DIR=$(cd "$DATA_DIR" && pwd) || { echo "path=$DATA_DIR: cannot create"; exit 1; }

if [ -z "$1" ] || [ -z "$2" ] || [ -z "$3" ] || [ -z "$PROFILE" ]; then
    usage
    exit 1
fi

PART="$1"
ALGORITHM="$2"
FULL_MODE="$3"

if [ "$ALGORITHM" != "mld" ] && [ "$ALGORITHM" != "ch" ]; then
    echo "Error: second argument must be 'mld' or 'ch'"
    exit 1
fi

if [ "$FULL_MODE" != "skip" ] && [ "$FULL_MODE" != "merge" ] && [ "$FULL_MODE" != "full" ]; then
    echo "Error: third argument must be 'skip', 'merge' or 'full'"
    exit 1
fi

if [ "$PROFILE" != "road" ] && [ "$PROFILE" != "gravel" ] && [ "$PROFILE" != "walk" ] && [ "$PROFILE" != "match" ]; then
    echo "Error: --profile must be 'road', 'gravel', 'walk' or 'match'"
    exit 1
fi

# match.lua sets one speed for every way and no CSV is applied: there is nothing for CH to gain at build time, and the
# backend's match graph config (MatchPart, hz5) is MLD.
if [ "$PROFILE" = "match" ] && [ "$ALGORITHM" != "mld" ]; then
    echo "Error: --profile match is built with mld only"
    exit 1
fi

# road and gravel split the planet in 3 parts, walk and match in 6 (layouts differ, see PART_REGIONS below).
if [ "$PROFILE" = "match" ] || [ "$PROFILE" = "walk" ]; then
    NUM_PARTS=6
else
    NUM_PARTS=3
fi

# PART_FROM..PART_TO: the parts built now (inclusive).
case "$PART" in
    all) PART_FROM=1; PART_TO=$NUM_PARTS ;;
    part[1-6]) PART_FROM=${PART#part}; PART_TO=$PART_FROM ;;
    part[1-6]..[1-6]|part[1-6]..part[1-6])
        RANGE=${PART#part}
        PART_FROM=${RANGE%%..*}
        PART_TO=${RANGE##*..}
        PART_TO=${PART_TO#part}
        ;;
    *)
        echo "Error: first argument must be 'part1' .. 'part6', a range like 'part3..6', or 'all'"
        exit 1
        ;;
esac
if [ "$PART_FROM" -gt "$PART_TO" ] || [ "$PART_TO" -gt "$NUM_PARTS" ]; then
    echo "Error: $PART: profile $PROFILE has parts 1..$NUM_PARTS (and a range goes low..high)"
    exit 1
fi

# Profile-specific inputs/outputs. Road uses the asphalt-popularity traffic CSV and bicycle.lua;
# gravel uses the surface-aware CSV and gravel.lua. Separate output dirs so both graphs can coexist.
# Per-part arrays are 1-indexed by part number:
#   PART_REGIONS[i]         - geofabrik files merged into part i (space-separated)
#   PART_MIN_GB[i]          - min size of the merged pbf
#   PART_MODIFIED_MIN_GB[i] - min size of the pbf after ModifyOsmWays
#   PART_MEM[i]             - MemoryMax for osrm-routed
# The merged pbf of part i is ${PART_PREFIX}<i>${PBF_SUFFIX}.osm.pbf: "-modified" after ModifyOsmWays, empty for match.
# Match has its own prefix: its single-extract parts are symlinks to the geofabrik extract, and road/gravel/walk
# `osmium merge -o planet-part<i>.osm.pbf` would follow such a link and overwrite europe-latest.osm.pbf.
PART_PREFIX="planet-part"
PBF_SUFFIX="-modified"
if [ "$PROFILE" = "match" ]; then
    PART_PREFIX="part" # graphs are part<N>/part<N>.osrm*, the names app-prod-hz5.properties reads
    LUA_FILE="match.lua"
    # No traffic CSV: match.lua gives every way the same speed, so OSRM Match judges a transition by the GPS alone.
    TRAFFIC_CSV=""
    ROUTED_PORT=8010
    # No ModifyOsmWays: it only adds surface=paved from heygit_ids.txt, and match.lua reads no surface tag.
    PBF_SUFFIX=""
    # One continent extract per part (the smaller ones together), each extracted / partitioned / customized on its
    # own. Europe (33 GB) is cut in two by one `osmium extract` pass (cut_europe below) along the line in AutoRoute's
    # match-split/match-europe-{west,east}.poly, the same polygons the backend classifies points with (MatchPart), so
    # the build box never holds more than ~18 GB of pbf at once. Geofabrik europe/asia hold European/Asian Russia
    # (russia-latest is both halves again: not downloaded). central-america and antarctica are extracts of their own,
    # so unlike the other splits they are downloaded here, into part6.
    PART_REGIONS[1]="europe-latest.osm.pbf"
    PART_REGIONS[2]="europe-latest.osm.pbf"
    PART_REGIONS[3]="asia-latest.osm.pbf"
    PART_REGIONS[4]="north-america-latest.osm.pbf"
    PART_REGIONS[5]="africa-latest.osm.pbf"
    PART_REGIONS[6]="south-america-latest.osm.pbf australia-oceania-latest.osm.pbf central-america-latest.osm.pbf antarctica-latest.osm.pbf"
    # Geofabrik sizes on 30 Nov 2026: europe 33.1 GB (west ~18: France, Germany, UK+Ireland, Benelux, Iberia,
    # Switzerland, Austria, Denmark; east ~17: Italy, the Nordics, Poland, Czechia, the Balkans, Russia, Ukraine,
    # Turkey; summed from the country extracts, the halves are not measured yet), asia 15.4, north-america 18.2,
    # africa 7.4, part6 6.2 (3.9 + 1.5 + 0.76 + 0.03). The minimums are those less ~10-25%; PART_MODIFIED_MIN_GB is
    # unused (no ModifyOsmWays). PART_MEM caps osrm-routed (--mmap, started at the end to check the part loads).
    PART_MIN_GB=(_ 14 13 13 16 6 5)
    PART_MODIFIED_MIN_GB=(_ 14 13 13 16 6 5)
    PART_MEM=(_ 80G 80G 60G 60G 30G 30G)
    # The cut polygons (complementary: they share the dividing line; ContinentClassifierTest checks it). AutoRoute is
    # their one source, so the graph parts and the backend's MatchPart can never disagree about a point.
    EUROPE_CUT_POLY_DIR=~/disk/AutoRoute/src/main/resources/match-split
elif [ "$PROFILE" = "walk" ]; then
    LUA_FILE="foot.lua"
    TRAFFIC_CSV="$HOME/disk/traffic_dumps/traffic_final_walk.csv"
    ROUTED_PORT=8009
    # The match layout (see the match branch above), so the backend's WalkPart is MatchPart part for part: the foot
    # graph keeps every footway/path, so even europe alone is cut in two (cut_europe, the same polygons). Single-extract
    # parts are copied with cp (no symlink: road/gravel merge into the same planet-part<i> names), then
    # ModifyOsmWays. PART_MIN_GB is match's (same extracts); PART_MODIFIED_MIN_GB adds ~35% as ModifyOsmWays did for
    # gravel and the old walk parts. Never built on the planet yet, so the sizes and memory limits are unverified guesses.
    PART_REGIONS[1]="europe-latest.osm.pbf"
    PART_REGIONS[2]="europe-latest.osm.pbf"
    PART_REGIONS[3]="asia-latest.osm.pbf"
    PART_REGIONS[4]="north-america-latest.osm.pbf"
    PART_REGIONS[5]="africa-latest.osm.pbf"
    PART_REGIONS[6]="south-america-latest.osm.pbf australia-oceania-latest.osm.pbf central-america-latest.osm.pbf antarctica-latest.osm.pbf"
    PART_MIN_GB=(_ 14 13 13 16 6 5)
    PART_MODIFIED_MIN_GB=(_ 19 18 18 20 8 7)
    PART_MEM=(_ 80G 80G 60G 60G 30G 30G)
    EUROPE_CUT_POLY_DIR=~/disk/AutoRoute/src/main/resources/match-split
elif [ "$PROFILE" = "gravel" ]; then
    LUA_FILE="gravel.lua"
    TRAFFIC_CSV="$HOME/disk/traffic_dumps/traffic_final_gravel.csv"
    ROUTED_PORT=8004
    # gravel keeps unpaved ways too, so graphs are bigger per region than road: the planet
    # is split in 3 parts instead of 2 so each fits in RAM.
    PART_REGIONS[1]="europe-latest.osm.pbf asia-latest.osm.pbf"
    PART_REGIONS[2]="north-america-latest.osm.pbf"
    PART_REGIONS[3]="africa-latest.osm.pbf south-america-latest.osm.pbf australia-oceania-latest.osm.pbf"
    PART_MIN_GB=(_ 40 12 8)
    PART_MODIFIED_MIN_GB=(_ 55 15 10)
    PART_MEM=(_ 185G 60G 55G)
else
    LUA_FILE="bicycle.lua"
    TRAFFIC_CSV="$HOME/disk/traffic_dumps/traffic_final_road.csv"
    ROUTED_PORT=8003
    # africa is its own part3: few users there, so prod (hz4) serves it with --mmap instead of
    # shared memory and part1+part2 keep the RAM. Note geofabrik africa includes the Canary Islands.
    PART_REGIONS[1]="europe-latest.osm.pbf asia-latest.osm.pbf"
    PART_REGIONS[2]="north-america-latest.osm.pbf south-america-latest.osm.pbf australia-oceania-latest.osm.pbf"
    PART_REGIONS[3]="africa-latest.osm.pbf"
    # part1 is the same merged pbf as gravel part1, so the same thresholds. part3 thresholds are a guess
    # (africa-latest is ~7GB) - not measured yet, adjust after the first build.
    PART_MIN_GB=(_ 40 20 5)
    PART_MODIFIED_MIN_GB=(_ 55 30 6)
    PART_MEM=(_ 160G 70G 40G)
fi
if [ -n "${TRAFFIC_OVERRIDE:-}" ]; then
    if [ "$PROFILE" = "match" ]; then
        echo "Error: traffic=<file> is not used by --profile match (match.lua has one flat speed)"
        exit 1
    fi
    # Absolute: osrm-contract/osrm-customize run from the part dir.
    TRAFFIC_CSV=$(realpath -- "$TRAFFIC_OVERRIDE") || { echo "traffic=$TRAFFIC_OVERRIDE: bad path"; exit 1; }
fi
echo "Building split graph: profile=$PROFILE lua=$LUA_FILE traffic=$TRAFFIC_CSV port=$ROUTED_PORT"

# Checked up front: extract/partition take hours, no point starting without the speed file (match has none).
if [ "$PROFILE" != "match" ] && [ ! -f "$TRAFFIC_CSV" ]; then
    echo "ERROR: traffic CSV not found: $TRAFFIC_CSV"
    exit 1
fi

# Verify a .pbf file exists and is at least the given size in GB
# Usage: check_pbf_size <file> <min_gb>
check_pbf_size() {
    local file=$1
    local min_gb=$2
    if [ ! -f "$file" ]; then
        echo "Error: $file does not exist"
        telegram-send "pbf check failed: $file missing $(hostname)"
        exit 1
    fi
    local size_bytes
    size_bytes=$(stat -L -c%s "$file") # -L: a match part may be a link to its one extract
    local min_bytes=$((min_gb * 1024 * 1024 * 1024))
    if [ "$size_bytes" -lt "$min_bytes" ]; then
        local size_gb=$((size_bytes / 1024 / 1024 / 1024))
        echo "Error: $file is ${size_gb}GB, expected > ${min_gb}GB"
        telegram-send "pbf check failed: $file is ${size_gb}GB, expected > ${min_gb}GB $(hostname)"
        exit 1
    fi
    echo "OK: $file size check passed (> ${min_gb}GB)"
}

# Match and walk: cut $DATA_DIR/europe-latest.osm.pbf into part1 (west) and part2 (east) in one osmium pass.
# complete_ways: a way crossing the line is whole in both halves, so a ride along it matches on either side.
cut_europe() {
    local west="$EUROPE_CUT_POLY_DIR/match-europe-west.poly"
    local east="$EUROPE_CUT_POLY_DIR/match-europe-east.poly"
    if [ ! -f "$west" ] || [ ! -f "$east" ]; then
        echo "ERROR: europe cut polygons not found in $EUROPE_CUT_POLY_DIR (pull AutoRoute on this box)"
        telegram-send "$PROFILE europe cut: polygons missing $(hostname)"
        return 1
    fi
    cp "$west" "$east" "$BASE_DIR/" # for history, next to the scripts
    cat > "$DATA_DIR/match-europe-cut.json" <<JSON
{
  "directory": "$DATA_DIR",
  "extracts": [
    {"output": "${PART_PREFIX}1.osm.pbf", "polygon": {"file_name": "$west", "file_type": "poly"}},
    {"output": "${PART_PREFIX}2.osm.pbf", "polygon": {"file_name": "$east", "file_type": "poly"}}
  ]
}
JSON
    rm -f "$DATA_DIR/${PART_PREFIX}1.osm.pbf" "$DATA_DIR/${PART_PREFIX}2.osm.pbf"
    osmium extract --overwrite -s complete_ways -c "$DATA_DIR/match-europe-cut.json" "$DATA_DIR/europe-latest.osm.pbf" || {
        echo "osmium extract europe west/east failed"; telegram-send "osmium extract europe west/east failed $(hostname)"; return 1; }
}

for i in $(seq 1 $NUM_PARTS); do
    if [ "$i" -ge "$PART_FROM" ] && [ "$i" -le "$PART_TO" ]; then
        DO_PART[i]=true
    else
        DO_PART[i]=false
    fi
done

# Surfaces predicted from aerial images, US and Cyprus ways: ModifyOsmWays gets them for the parts with north america.
# Usage: part_aerial_surfaces <part_number> (prints the file, or nothing when the part has no US roads)
AERIAL_SURFACES="/home/$USER/data/AutoRouteServices/surface_ML/surface_all.csv.gz"
part_aerial_surfaces() {
    if [[ " ${PART_REGIONS[$1]} " == *" north-america-latest.osm.pbf "* ]]; then
        echo "$AERIAL_SURFACES"
    fi
}
# Checked up front, as the traffic CSV: the downloads and merges before ModifyOsmWays take hours.
if [ "$PROFILE" != "match" ] && [ "$FULL_MODE" != "skip" ]; then
    for i in $(seq "$PART_FROM" "$PART_TO"); do
        if [ -n "$(part_aerial_surfaces "$i")" ] && [ ! -s "$AERIAL_SURFACES" ]; then
            echo "ERROR: aerial surfaces for part${i} not found: $AERIAL_SURFACES"
            exit 1
        fi
    done
fi

mkdir -p ~/disk

START_TIME=$(date +%s)
DATE=$(date +%d.%m.%Y)
BASE_DIR=$DATA_DIR/osrm_${DATE}_${ALGORITHM}_${PROFILE}
# Pristine post-extract snapshot, see snapshot_extract() below.
EXTRACT_DIR=${BASE_DIR}_extract
date
telegram-send "Started osrm split build $PART $ALGORITHM $PROFILE $(hostname)"
cd ~/disk

# Build OSRM backend if needed
cd ~/disk
if [ ! -d "osrm-backend/build" ]; then
    rm -rf osrm-backend
    git clone https://github.com/Charmik/osrm-backend.git
    cd ~/disk/osrm-backend
    git checkout master_fresh_with_compact_fix
    mkdir -p build
    cd ~/disk/osrm-backend/build
    cmake .. -DCMAKE_BUILD_TYPE=Release -DCMAKE_C_FLAGS="-Wno-error -w" -DCMAKE_CXX_FLAGS="-Wno-error -w"
    cmake --build . -j$(nproc) && cmake --build . --target install -j$(nproc)
else
    echo "osrm-backend/build directory already exists, skipping build"
fi

# Create working directories based on which parts we're processing
cd "$DATA_DIR"
# Only the parts built now are wiped: another part built earlier today (same BASE_DIR) stays.
mkdir -p "$BASE_DIR"
rm -rf "$BASE_DIR/osrm_scripts" # cp -r into an existing dir would nest it as osrm_scripts/osrm
cp -r ~/data/AutoRouteServices/osrm "$BASE_DIR/osrm_scripts" # for history - to see which scripts we ran

for i in $(seq 1 $NUM_PARTS); do
    if [ "${DO_PART[i]}" = true ]; then
        rm -rf "$BASE_DIR/part${i}"
        mkdir -p "$BASE_DIR/part${i}"
        cp ~/data/AutoRouteServices/osrm/${LUA_FILE} "$BASE_DIR/part${i}/"
    fi
done

# Download (full only) and process PBF files in full/merge mode
if [ "$FULL_MODE" = "full" ] || [ "$FULL_MODE" = "merge" ]; then
    # Check that AutoRoute compiles before downloading large files (ModifyOsmWays runs from it; match does not run it)
    if [ "$PROFILE" != "match" ]; then
        echo "Checking AutoRoute compilation..."
        cd ~/disk/AutoRoute
        if ! mvn compile; then
            telegram-send "AutoRoute compilation failed $(hostname)"
            exit 1
        fi
        echo "AutoRoute compilation successful"
    fi

    cd "$DATA_DIR"

    #mkdir ~/disk/traffic_dumps
    #rsync -r --progress charm@88.99.161.250:/home/charm/disk/traffic_dumps/traffic_final_road.csv ~/disk/traffic_dumps/

    for i in $(seq 1 $NUM_PARTS); do
        if [ "${DO_PART[i]}" != true ]; then
            continue
        fi
        cd "$DATA_DIR"
        # intentionally unquoted: PART_REGIONS[i] is a space-separated list
        REGIONS=(${PART_REGIONS[i]})

        if [ "$FULL_MODE" = "full" ]; then
            echo "Downloading Part ${i} regions: ${REGIONS[*]}"
            for region in "${REGIONS[@]}"; do
                # --no-if-modified-since: -N alone sends If-Modified-Since, and a download cut off earlier keeps the
                # time it stopped (newer than the server's), so the server answers 304 and the truncated file is
                # kept. With a HEAD request instead, wget also compares sizes and fetches the file again.
                wget -N --no-if-modified-since "https://download.geofabrik.de/${region}" || { echo "wget ${region} failed"; telegram-send "wget ${region} failed $(hostname)"; exit 1; }
            done
        else
            # merge: no download, the extracts must already be here
            for region in "${REGIONS[@]}"; do
                if [ ! -f "$DATA_DIR/${region}" ]; then
                    echo "ERROR: $DATA_DIR/${region} not found (merge mode does not download; use full)"
                    telegram-send "merge mode: ${region} missing in $DATA_DIR $(hostname)"
                    exit 1
                fi
            done
        fi

        if { [ "$PROFILE" = "match" ] || [ "$PROFILE" = "walk" ]; } && { [ "$i" -eq 1 ] || [ "$i" -eq 2 ]; }; then
            # europe west / east: one osmium pass writes both halves (part1 and part2), done once per run
            if [ "$EUROPE_CUT_DONE" != true ]; then
                cut_europe || exit 1
                EUROPE_CUT_DONE=true
            fi
        elif [ "$PROFILE" = "match" ] && [ ${#REGIONS[@]} -eq 1 ]; then
            rm -f "$DATA_DIR/${PART_PREFIX}${i}.osm.pbf"
            ln -s "$DATA_DIR/${REGIONS[0]}" "$DATA_DIR/${PART_PREFIX}${i}.osm.pbf"
        elif [ ${#REGIONS[@]} -eq 1 ]; then
            # One extract: nothing to merge, a plain copy is much faster than osmium merge. A copy, not a link: a later
            # road/gravel `osmium merge -o planet-part<i>` would write through a link into the geofabrik extract.
            echo "Copying Part ${i} region ${REGIONS[0]} (one extract, no merge)..."
            rm -f "$DATA_DIR/${PART_PREFIX}${i}.osm.pbf"
            cp "$DATA_DIR/${REGIONS[0]}" "$DATA_DIR/${PART_PREFIX}${i}.osm.pbf" || { echo "cp part${i} failed"; telegram-send "cp part${i} failed $(hostname)"; exit 1; }
        else
            echo "Merging Part ${i} regions..."
            osmium merge --overwrite "${REGIONS[@]}" -o "$DATA_DIR/${PART_PREFIX}${i}.osm.pbf" || { echo "osmium merge part${i} failed"; telegram-send "osmium merge part${i} failed $(hostname)"; exit 1; }
        fi
        check_pbf_size "$DATA_DIR/${PART_PREFIX}${i}.osm.pbf" ${PART_MIN_GB[i]}
        if [ "$PROFILE" = "match" ]; then
            continue
        fi
        cd ~/disk/AutoRoute
        MAVEN_OPTS="-XX:+UseParallelGC -Xmx150g" mvn exec:java -Dexec.mainClass="com.autoroute.osm.ModifyOsmWays" -Dexec.args="$DATA_DIR/planet-part${i}.osm.pbf /home/$USER/data/AutoRouteServices/heigit/heygit_ids.txt $(part_aerial_surfaces "$i")" || { telegram-send "ModifyOsmWays part${i} failed $(hostname)"; exit 1; }
        check_pbf_size "$DATA_DIR/planet-part${i}-modified.osm.pbf" ${PART_MODIFIED_MIN_GB[i]}
    done
else
    echo "Skipping download and osmium merge (skip mode)"
fi

# Save a pristine copy of a part right after extract, before any speed file is applied.
# osrm-contract/osrm-customize run the updater, which rewrites .osrm.geometry in place with the
# traffic CSV applied *before* contraction/customization starts. The `*` and `/` tokens in the CSV
# are relative to the current speed, so re-running on an already-updated graph double-applies them
# (a /10 penalty becomes /100). If contract/customize crashes, restore from here and re-run instead
# of re-extracting:
#   rm -rf $BASE_DIR/partN && cp -a ${EXTRACT_DIR}/partN $BASE_DIR/
# Usage: snapshot_extract <part_number>
snapshot_extract() {
    local part_num=$1
    local part_dir="$BASE_DIR/part${part_num}"
    local dest="$EXTRACT_DIR/part${part_num}"

    echo "Snapshotting post-extract Part ${part_num} to ${dest}..."
    mkdir -p "$EXTRACT_DIR"
    rm -rf "$dest"
    cp -r "$part_dir" "$dest" || { echo "extract snapshot part${part_num} failed"; telegram-send "extract snapshot part${part_num} failed $(hostname)"; exit 1; }
}

# The traffic CSV of one part: the lines of $TRAFFIC_CSV whose two nodes are in the part (filter_traffic below). Same
# file name as the full CSV in a subdir: the graph stores the name (.osrm.datasource_names, debug tiles).
# Usage: part_traffic_csv <part_number>
part_traffic_csv() {
    echo "$BASE_DIR/part$1/traffic/$(basename "$TRAFFIC_CSV")"
}

# Set up and extract a part.
# Usage: extract_part <part_number>
extract_part() {
    local part_num=$1
    local part_dir="$BASE_DIR/part${part_num}"
    local pbf_file=${PART_PREFIX}${part_num}${PBF_SUFFIX}.osm.pbf
    local osrm_file=${PART_PREFIX}${part_num}${PBF_SUFFIX}.osrm

    echo "Setting up Part ${part_num}..."
    cd "$part_dir"
    cp -r ~/disk/osrm-backend/profiles/lib/ .
    # bicycle.lua/gravel.lua are thin shims that require('lib/bike_common'); stock OSRM lib lacks it.
    cp ~/data/AutoRouteServices/osrm/lib/bike_common.lua lib/
    cp ~/disk/osrm-backend/data/driving_side.geojson .
    ln -s "$DATA_DIR/${pbf_file}" ./${pbf_file}

    echo "Extracting Part ${part_num}..."
    # match.lua reads no location-dependent data (no driving side for a flat-speed graph): extract without it.
    local location_data="--location-dependent-data driving_side.geojson"
    if [ "$PROFILE" = "match" ]; then
        location_data=""
    fi
    # Parts prod reads with --mmap (road/gravel part3, all walk and match parts) get spatial node ids, so one area's
    # nodes and geometry sit close together on disk. Parts in shared memory keep OSM-id order.
    local spatial_ids=""
    if [ "$PROFILE" = "walk" ] || [ "$PROFILE" = "match" ] || [ "$part_num" = "3" ]; then
        spatial_ids="--spatial-node-ids"
    fi
    ~/disk/osrm-backend/build/osrm-extract -t $(nproc) ${spatial_ids} ${location_data} -p ${LUA_FILE} ${pbf_file} || { echo "osrm-extract part${part_num} failed"; telegram-send "osrm-extract part${part_num} failed $(hostname)"; exit 1; }
    #telegram-send "Part ${part_num} extract finished $(hostname)"

    #snapshot_extract ${part_num}
}

# The traffic CSV covers the planet (walk 144 GB). The updater of contract/customize holds ~48 bytes per line in RAM and
# parses on one thread, but only uses lines whose two nodes are in its part. One osrm-filter-traffic pass over the CSV
# writes every extracted part's lines to part_traffic_csv (~1.7 GB RAM per part for its node set).
# Usage: filter_traffic <part_number>...
filter_traffic() {
    local args=()
    local i
    for i in "$@"; do
        mkdir -p "$BASE_DIR/part${i}/traffic"
        args+=("$BASE_DIR/part${i}/${PART_PREFIX}${i}${PBF_SUFFIX}.osrm" "$(part_traffic_csv "$i")")
    done
    echo "Filtering $TRAFFIC_CSV for part(s) $*..."
    ~/disk/osrm-backend/build/osrm-filter-traffic -t $(nproc) "$TRAFFIC_CSV" "${args[@]}" || { echo "osrm-filter-traffic failed"; telegram-send "osrm-filter-traffic parts $* failed $(hostname)"; exit 1; }
}

# Partition/contract/customize an extracted part with its traffic CSV.
# Usage: finish_part <part_number>
finish_part() {
    local part_num=$1
    local part_dir="$BASE_DIR/part${part_num}"
    local osrm_file=${PART_PREFIX}${part_num}${PBF_SUFFIX}.osrm
    local part_traffic
    part_traffic=$(part_traffic_csv "$part_num")
    cd "$part_dir"

    if [ "$ALGORITHM" = "mld" ]; then
        ~/disk/osrm-backend/build/osrm-partition -t $(nproc) ${osrm_file} || { echo "osrm-partition part${part_num} failed"; telegram-send "osrm-partition part${part_num} failed $(hostname)"; exit 1; }
        #telegram-send "Part ${part_num} partition finished $(hostname)"
        CUSTOMIZE_ARGS="--segment-speed-file $part_traffic"
        if [ "$PROFILE" = "match" ]; then
            CUSTOMIZE_ARGS="" # no speed file: match.lua's flat speed is the graph's
        fi
#        if [ -f $HOME/disk/traffic_dumps/traffic_final_turns.csv ]; then
#            CUSTOMIZE_ARGS="$CUSTOMIZE_ARGS --turn-penalty-file $HOME/disk/traffic_dumps/traffic_final_turns.csv"
#        fi
        ~/disk/osrm-backend/build/osrm-customize -t $(nproc) ${osrm_file} $CUSTOMIZE_ARGS || { echo "osrm-customize part${part_num} failed - do NOT re-run on this dir, restore first: rm -rf $part_dir && cp -a $EXTRACT_DIR/part${part_num} $BASE_DIR/"; telegram-send "osrm-customize part${part_num} failed $(hostname)"; exit 1; }
    else
        if [ "$PROFILE" = "walk" ]; then
            # Walk is served with mmap from disk (no RAM for shared memory). osrm-partition renumbers the graph by
            # area, so one query reads 2-8x fewer pages of .hsgr/.ebg_nodes from disk; routes keep the same weight
            # (reports/CH graph layout with osrm-partition.md). Must run before osrm-contract (it deletes any .hsgr).
            ~/disk/osrm-backend/build/osrm-partition -t $(nproc) ${osrm_file} || { echo "osrm-partition part${part_num} failed"; telegram-send "osrm-partition part${part_num} failed $(hostname)"; exit 1; }
        fi
        ~/disk/osrm-backend/build/osrm-contract -t $(nproc) ${osrm_file} --segment-speed-file "$part_traffic" || { echo "osrm-contract part${part_num} failed - do NOT re-run on this dir, restore first: rm -rf $part_dir && cp -a $EXTRACT_DIR/part${part_num} $BASE_DIR/"; telegram-send "osrm-contract part${part_num} failed $(hostname)"; exit 1; }
        # MLD-only partition output, unused by CH. OsrmLib.detectAlgorithm picks MLD when a .cells file exists, so
        # leaving it would make the backend load this CH graph as MLD and fail.
        rm -f *.osrm.cells *.osrm.partition
    fi
    rm *.osrm.ebg *.osrm.cnbg *.osrm.cnbg_to_ebg *.osrm.enw *.osrm.turn_penalties_index *.osrm.restrictions
    rm -rf "$part_dir/traffic"
    telegram-send "Part ${part_num} $ALGORITHM $PROFILE finished $(hostname)"
}

# Extract every part first, so one pass over the traffic CSV serves them all.
PARTS_TO_BUILD=()
for i in $(seq 1 $NUM_PARTS); do
    if [ "${DO_PART[i]}" = true ]; then
        PARTS_TO_BUILD+=("$i")
    fi
done
for i in "${PARTS_TO_BUILD[@]}"; do
    extract_part ${i}
done
if [ "$PROFILE" != "match" ]; then
    filter_traffic "${PARTS_TO_BUILD[@]}"
fi
for i in "${PARTS_TO_BUILD[@]}"; do
    finish_part ${i}
done

# Calculate execution time
END_TIME=$(date +%s)
ELAPSED_TIME=$((END_TIME - START_TIME))
HOURS=$((ELAPSED_TIME / 3600))
MINUTES=$(((ELAPSED_TIME % 3600) / 60))
SECONDS=$((ELAPSED_TIME % 60))
echo "==========================================="
echo "Total script execution time: ${HOURS}h ${MINUTES}m ${SECONDS}s"
echo "==========================================="

date
#telegram-send "Finished osrm split build $PART $ALGORITHM $(hostname)"

echo "Output directory: $BASE_DIR"
for i in $(seq 1 $NUM_PARTS); do
    if [ "${DO_PART[i]}" = true ]; then
        echo "  Processed Part ${i}: $BASE_DIR/part${i}"
    fi
done

# Start routing server for a part
# Usage: start_server <part_number> <port> <memory_max>
start_server() {
    local part_num=$1
    local port=$2
    local mem_max=$3
    local part_dir="$BASE_DIR/part${part_num}"
    local osrm_file=${PART_PREFIX}${part_num}${PBF_SUFFIX}.osrm

    cd "$part_dir"
    # Match: --mmap, as hz5 serves it (the build box is low on RAM); run to check by hand that the part loads.
    local mmap=""
    if [ "$PROFILE" = "match" ]; then
        mmap="--mmap=true" # =true: a bare --mmap takes the .osrm file as its value
    fi
    systemd-run --user --scope -p MemoryMax=${mem_max} -p MemorySwapMax=10 ~/disk/osrm-backend/build/osrm-routed --algorithm ${ALGORITHM} ${mmap} ${osrm_file} -p ${port}
    #systemd-run --user --scope -p MemoryMax=160G -p MemorySwapMax=10 ~/disk/osrm-backend/build/osrm-routed --algorithm CH planet-part1-modified.osrm -p 8003
    #systemd-run --user --scope -p MemoryMax=70G -p MemorySwapMax=10 ~/disk/osrm-backend/build/osrm-routed --algorithm CH planet-part2-modified.osrm -p 8003
}

for i in $(seq 1 $NUM_PARTS); do
    if [ "${DO_PART[i]}" = true ]; then
        start_server ${i} ${ROUTED_PORT} ${PART_MEM[i]}
    fi
done