set -x

# Record start time
START_TIME=$(date +%s)

# Install osmium-tool if not present (requires sudo)
if ! command -v osmium &> /dev/null; then
    echo "osmium-tool not found. Please install it with: sudo apt install osmium-tool"
    exit 1
fi

HOSTNAME=$(hostname)

# Parse args: `skip|merge|full` (required) is the pbf preparation; `--profile road|gravel|walk|match` (required)
# selects the profile; `path=<dir>` (optional) is where pbfs are downloaded/kept and the graph is built (default ~/disk;
# tools stay in ~/disk: osrm-backend, AutoRoute, traffic_dumps, and the publish dir ~/disk/share/osrm). Any order.
usage() {
    echo "Usage: $0 <skip|merge|full> --profile <road|gravel|walk|match> [path=<dir>]"
    echo "  skip|merge|full - pbf preparation (required):"
    echo "    skip  - use the merged pbf already in path=<dir> (merged.osm.pbf, walk: merged-walk.osm.pbf)"
    echo "    merge - merge the geofabrik extracts already in path=<dir> + ModifyOsmWays, no download"
    echo "    full  - download the extracts into path=<dir>, then as merge"
    echo "  --profile road|gravel|walk|match - profile to build (required)"
    echo "  path=<dir> - where to download/keep pbfs and build the graph (optional, default ~/disk)"
    echo "  -h, --help - show this help"
    echo "Examples:"
    echo "  $0 full --profile walk                        # download cyprus+england+NW russia+hessen, build walk in ~/disk"
    echo "  $0 merge --profile road                       # re-merge the extracts already in ~/disk, build road"
    echo "  $0 skip --profile road path=/mnt/big/osrm     # rebuild road from /mnt/big/osrm/merged.osm.pbf"
}

PROFILE=""
MODE=""
DATA_DIR=""
while [ $# -gt 0 ]; do
    case "$1" in
        --profile) PROFILE="$2"; shift; shift ;; # two shifts, not `shift 2`: a bare trailing --profile would loop forever
        skip|merge|full) MODE="$1"; shift ;;
        path=*) DATA_DIR="${1#path=}"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown argument: $1 (a directory goes as path=<dir>)"; usage; exit 1 ;;
    esac
done

if [ -z "$MODE" ]; then
    echo "Error: skip, merge or full is required"
    usage
    exit 1
fi
if [ "$PROFILE" != "road" ] && [ "$PROFILE" != "gravel" ] && [ "$PROFILE" != "walk" ] && [ "$PROFILE" != "match" ]; then
    usage
    exit 1
fi
# Absolute: ModifyOsmWays runs from ~/disk/AutoRoute.
DATA_DIR="${DATA_DIR:-$HOME/disk}"
mkdir -p "$DATA_DIR" && DATA_DIR=$(cd "$DATA_DIR" && pwd) || { echo "path=$DATA_DIR: cannot create"; exit 1; }

# Profile-specific inputs/outputs. Road uses the asphalt-popularity traffic CSV and bicycle.lua;
# gravel uses the surface-aware CSV and gravel.lua; walk uses foot.lua and the walk preference CSV.
# Separate output dirs so the graphs can coexist.
if [ "$PROFILE" = "match" ]; then
    # The Strava matcher's graph (match.lua, routing.service.match): one flat speed, no traffic CSV, MLD. It reuses the
    # merged pbf of the other profiles (~/disk/merged.osm.pbf, ModifyOsmWays' surface tags included: match.lua reads
    # none of them), so build it after one of them, or with `full`.
    LUA_FILE="match.lua"
    BUILD_DIR="osrm_merged_match"
    TRAFFIC_CSV=""
    ROUTED_PORT=8010
elif [ "$PROFILE" = "walk" ]; then
    LUA_FILE="foot.lua"
    BUILD_DIR="osrm_merged_walk"
    TRAFFIC_CSV="$HOME/disk/traffic_dumps/traffic_final_walk.csv"
    ROUTED_PORT=8008
elif [ "$PROFILE" = "gravel" ]; then
    LUA_FILE="gravel.lua"
    BUILD_DIR="osrm_merged_gravel"
    TRAFFIC_CSV="$HOME/disk/traffic_dumps/traffic_final_gravel.csv"
    ROUTED_PORT=8006
else
    LUA_FILE="bicycle.lua"
    BUILD_DIR="osrm_merged_road"
    TRAFFIC_CSV="$HOME/disk/traffic_dumps/traffic_final_road.csv"
    ROUTED_PORT=8005
fi
echo "Building merged graph: profile=$PROFILE build_dir=$BUILD_DIR lua=$LUA_FILE port=$ROUTED_PORT"

# Check that AutoRoute compiles before wiping the build dir and downloading large files (ModifyOsmWays runs from it in
# merge/full, for every profile)
if [ "$MODE" = "full" ] || [ "$MODE" = "merge" ]; then
    echo "Checking AutoRoute compilation..."
    cd ~/disk/AutoRoute || exit 1
    if ! mvn compile; then
        telegram-send "AutoRoute compilation failed $(hostname)"
        exit 1
    fi
    echo "AutoRoute compilation successful"
fi

mkdir -p "$DATA_DIR/${BUILD_DIR}"
cd "$DATA_DIR/${BUILD_DIR}" || exit 1
rm -rf "$DATA_DIR/${BUILD_DIR}"/*
cp ~/data/AutoRouteServices/osrm/${LUA_FILE} .

# Walk merges only the 4 extracts its tests walk in, into its own ~/disk/merged-walk.osm.pbf: ~/disk/merged.osm.pbf (all
# regions) stays the input of road / gravel / match.
if [ "$PROFILE" = "walk" ]; then
    MERGED_PBF="merged-walk.osm.pbf"
    # Walk tests (Area 9 in AutoRoute/build_and_test_areas.sh + WalkRouteDiversityTest) walk only in Cyprus, London
    # (england), St Petersburg / Sosnovy Bor (northwestern-fed-district) and Dietzenbach (hessen,
    # DietzenbachWalkDarkWaysTest). Walk on hz2 elsewhere finds no route.
    REGIONS=(
        europe/cyprus-latest.osm.pbf
        europe/united-kingdom/england-latest.osm.pbf
        russia/northwestern-fed-district-latest.osm.pbf
        europe/germany/hessen-latest.osm.pbf
    )
else
    MERGED_PBF="merged.osm.pbf"
    REGIONS=(
        europe/cyprus-latest.osm.pbf
        russia/northwestern-fed-district-latest.osm.pbf
        # Sarov (prod route 10507387, RussiaGravelTest) sits in the VOLGA Fed District: only a box round it is merged
        # (see SAROV_SOURCE below).
        russia/volga-fed-district-latest.osm.pbf
        #UK parts
        europe/united-kingdom/england-latest.osm.pbf
        europe/united-kingdom/scotland-latest.osm.pbf
        europe/austria-latest.osm.pbf
        europe/estonia-latest.osm.pbf
        europe/serbia-latest.osm.pbf
        #Spain
        europe/spain/cataluna-latest.osm.pbf
        ##Germany
        europe/germany/berlin-latest.osm.pbf #Berlin
        europe/germany/brandenburg-latest.osm.pbf #around Berlin
        europe/germany/mecklenburg-vorpommern-latest.osm.pbf
        europe/germany/bayern-latest.osm.pbf #Munich
        europe/germany/sachsen-latest.osm.pbf #Leipzig1
        europe/germany/sachsen-anhalt-latest.osm.pbf #Leipzig2
        europe/germany/thueringen-latest.osm.pbf #Leipzig3
        europe/germany/hessen-latest.osm.pbf
        europe/germany/rheinland-pfalz-latest.osm.pbf
        #Czech
#        europe/czech-republic-latest.osm.pbf
        ##North Americas
#        north-america/us-northeast-latest.osm.pbf
#        north-america/canada/ontario-latest.osm.pbf
    )
fi
SAROV_SOURCE="volga-fed-district-latest.osm.pbf"

# Surfaces predicted from aerial images, US and Cyprus ways: ModifyOsmWays gets them when a US extract is merged.
AERIAL_SURFACES=""
if [ "$MODE" != "skip" ] && [[ " ${REGIONS[*]} " == *" north-america/us"* || " ${REGIONS[*]} " == *" north-america-latest"* ]]; then
    AERIAL_SURFACES="/home/$USER/data/AutoRouteServices/surface_ML/surface_all.csv.gz"
    if [ ! -s "$AERIAL_SURFACES" ]; then
        echo "ERROR: aerial surfaces not found: $AERIAL_SURFACES"
        exit 1
    fi
fi

# Downloads https://download.geofabrik.de/<region> to $DATA_DIR/<basename>, kept there for later `merge` runs.
# Resumes partial downloads (-C -) into <basename>.part and renames it only when complete, so a failed download never
# replaces the extract an earlier run left.
download_with_retry() {
    local url="https://download.geofabrik.de/$1"
    local max_retries=5
    local retry_count=0
    local filename=$(basename "$url")
    local part="$DATA_DIR/$filename.part"

    while [ $retry_count -lt $max_retries ]; do
        echo "Downloading $url (attempt $((retry_count + 1))/$max_retries)..."
        # Use -C - to resume partial downloads, increase timeout for large files
        if curl -C - -L --fail --retry 5 --retry-delay 10 --connect-timeout 30 --max-time 3600 -o "$part" "$url"; then
            if [ -s "$part" ]; then
                mv "$part" "$DATA_DIR/$filename"
                echo "Successfully downloaded $filename"
                return 0
            else
                echo "Downloaded file $filename is empty, retrying..."
                rm -f "$part"
            fi
        else
            echo "Download failed for $url"
        fi
        retry_count=$((retry_count + 1))
        if [ $retry_count -lt $max_retries ]; then
            echo "Waiting 30 seconds before retry..."
            sleep 30
        fi
    done

    echo "WARNING: Failed to download $url after $max_retries attempts - skipping this file"
    rm -f "$part"  # Remove any partial download
    return 1
}

if [ "$MODE" = "full" ] || [ "$MODE" = "merge" ]; then
    # Files to merge, absolute paths. full: only the regions downloaded now (a failed download is skipped, as before);
    # merge: every region must already be in $DATA_DIR.
    MERGE_FILES=()
    for region in "${REGIONS[@]}"; do
        filename=$(basename "$region")
        if [ "$MODE" = "full" ]; then
            download_with_retry "$region" || continue
        elif [ ! -s "$DATA_DIR/$filename" ]; then
            echo "ERROR: $DATA_DIR/$filename not found (merge mode does not download; use full)"
            exit 1
        fi
        if [ "$filename" = "$SAROV_SOURCE" ]; then
            # The merged graph only needs the ground the request rides, so cut a complete-ways box ~130 km round Sarov
            # (54.93426, 43.34712) and merge THAT instead of the whole 840 MB district.
            # complete_ways, not simple: osrm-extract aborts with osmium::not_found if a way is missing any node.
            osmium extract -b 42.3,54.2,44.4,55.7 --strategy=complete_ways --overwrite \
                -o sarov-region.osm.pbf "$DATA_DIR/$filename" || { echo "osmium extract sarov failed"; exit 1; }
            MERGE_FILES+=("$DATA_DIR/${BUILD_DIR}/sarov-region.osm.pbf")
        else
            MERGE_FILES+=("$DATA_DIR/$filename")
        fi
    done

    # Check if we have any files to merge
    if [ ${#MERGE_FILES[@]} -eq 0 ]; then
        echo "ERROR: No files were successfully downloaded!"
        exit 1
    fi

    echo "Merging ${#MERGE_FILES[@]} files: ${MERGE_FILES[*]}"
    osmium merge "${MERGE_FILES[@]}" -o merged.osm.pbf

    if [ ! -s merged.osm.pbf ]; then
        echo "ERROR: Merge failed or produced empty file!"
        exit 1
    fi

    ls -la merged.osm.pbf

    cd ~/disk/AutoRoute
    MAVEN_OPTS="-XX:+UseParallelGC -XX:MaxRAMPercentage=90" mvn exec:java -Dexec.mainClass="com.autoroute.osm.ModifyOsmWays" -Dexec.args="$DATA_DIR/${BUILD_DIR}/merged.osm.pbf /home/$USER/data/AutoRouteServices/heigit/heygit_ids.txt $AERIAL_SURFACES" || { echo "ModifyOsmWays failed"; telegram-send "ModifyOsmWays merged $PROFILE failed $(hostname)"; exit 1; }
    cd "$DATA_DIR/${BUILD_DIR}"

    rm merged.osm.pbf
    mv merged-modified.osm.pbf merged.osm.pbf
    cp merged.osm.pbf "$DATA_DIR/${MERGED_PBF}"
else
    echo "Copying ${MERGED_PBF} from $DATA_DIR..."
    cp "$DATA_DIR/${MERGED_PBF}" merged.osm.pbf
    if [ ! -s merged.osm.pbf ]; then
        echo "ERROR: ${MERGED_PBF} not found in $DATA_DIR or is empty! (run once with merge or full)"
        exit 1
    fi
fi

cp -r ~/disk/osrm-backend/profiles/lib/ .
# bicycle.lua/gravel.lua are thin shims that require('lib/bike_common'); stock OSRM lib lacks it.
cp ~/data/AutoRouteServices/osrm/lib/bike_common.lua lib/
cp ~/disk/osrm-backend/data/driving_side.geojson .


# --spatial-node-ids (both branches): needs osrm-extract from the Charmik/osrm-backend fork with spatial_node_order.cpp;
# extract fails loud, so an older binary never publishes a half-built graph to ~/disk/share/osrm.
if [ "$PROFILE" = "match" ]; then
    # MLD without a speed file; fails loud (a half-built match graph must not be published to ~/disk/share/osrm).
    ~/disk/osrm-backend/build/osrm-extract -t $(nproc) --spatial-node-ids -p ${LUA_FILE} merged.osm.pbf || { echo "osrm-extract failed"; exit 1; }
    ~/disk/osrm-backend/build/osrm-partition -t $(nproc) merged.osrm || { echo "osrm-partition failed"; exit 1; }
    ~/disk/osrm-backend/build/osrm-customize -t $(nproc) merged.osrm || { echo "osrm-customize failed"; exit 1; }
else
~/disk/osrm-backend/build/osrm-extract --spatial-node-ids --location-dependent-data driving_side.geojson -p ${LUA_FILE} merged.osm.pbf || { echo "osrm-extract failed"; exit 1; }
if [ ! -f "$TRAFFIC_CSV" ]; then echo "ERROR: traffic CSV not found: $TRAFFIC_CSV"; exit 1; fi
# The traffic CSV covers the planet, the merged graph a few regions: keep only the lines whose two nodes are in the
# graph (osrm-filter-traffic, same fork), so contract does not hold the whole planet's speeds in RAM. Same file name in a
# subdir: the graph stores it (.osrm.datasource_names).
MERGED_TRAFFIC="$PWD/traffic/$(basename "$TRAFFIC_CSV")"
mkdir -p traffic
~/disk/osrm-backend/build/osrm-filter-traffic -t $(nproc) "$TRAFFIC_CSV" merged.osrm "$MERGED_TRAFFIC" || { echo "osrm-filter-traffic failed"; exit 1; }

# MLD (partition + customize) - replaced by CH below: CH routes ~1.6-1.8x faster per JNI call
# (reports/osrm-jni-ffm/README.md). OsrmLib auto-detects the algorithm from the graph files.
#~/disk/osrm-backend/build/osrm-partition merged.osrm || echo "osrm-partition failed"
#CUSTOMIZE_ARGS="--segment-speed-file $TRAFFIC_CSV"
##if [ -f ~/disk/traffic_dumps/traffic_final_turns.csv ]; then
##    CUSTOMIZE_ARGS="$CUSTOMIZE_ARGS --turn-penalty-file $HOME/disk/traffic_dumps/traffic_final_turns.csv"
##fi
#~/disk/osrm-backend/build/osrm-customize merged.osrm $CUSTOMIZE_ARGS || echo "osrm-customize failed"

# CH: the traffic CSV is applied at contract time.
~/disk/osrm-backend/build/osrm-contract -t $(nproc) merged.osrm --segment-speed-file "$MERGED_TRAFFIC" || echo "osrm-contract failed"
rm -rf traffic
fi

rm *.pbf
rm *.osrm.ebg *.osrm.cnbg *.osrm.cnbg_to_ebg *.osrm.enw *.osrm.turn_penalties_index *.osrm.restrictions

END_TIME=$(date +%s)
ELAPSED_TIME=$((END_TIME - START_TIME))
HOURS=$((ELAPSED_TIME / 3600))
MINUTES=$(((ELAPSED_TIME % 3600) / 60))
SECONDS=$((ELAPSED_TIME % 60))
echo "==========================================="
echo "Total script execution time: ${HOURS}h ${MINUTES}m ${SECONDS}s"
echo "==========================================="
telegram-send "merged $PROFILE graph is ready $(hostname)"

mkdir -p ~/disk/share/osrm
rm -rf ~/disk/share/osrm/${BUILD_DIR}
cp -r "$DATA_DIR/${BUILD_DIR}" ~/disk/share/osrm/${BUILD_DIR}
cd ~/disk/share/osrm/${BUILD_DIR}

#~/disk/osrm-backend/build/osrm-routed --algorithm ch --mmap on merged.osrm -p 8005
#~/disk/osrm-backend/build/osrm-routed --algorithm mld --mmap on merged.osrm -p ${ROUTED_PORT}

echo 123