set -x

# Record start time
START_TIME=$(date +%s)

# Install osmium-tool if not present (requires sudo)
if ! command -v osmium &> /dev/null; then
    echo "osmium-tool not found. Please install it with: sudo apt install osmium-tool"
    exit 1
fi

HOSTNAME=$(hostname)

# Parse args: `full` (optional) triggers download+merge; `--profile road|gravel|walk|match` (required)
# selects the profile; `path=<dir>` (optional) is where pbfs are downloaded/kept and the graph is built (default ~/disk;
# tools stay in ~/disk: osrm-backend, AutoRoute, traffic_dumps, and the publish dir ~/disk/share/osrm). Any order.
usage() {
    echo "Usage: $0 [full] --profile <road|gravel|walk|match> [path=<dir>]"
    echo "  full - download regions and merge them (optional)"
    echo "  --profile road|gravel|walk|match - profile to build (required)"
    echo "  path=<dir> - where to download/keep pbfs and build the graph (optional, default ~/disk)"
    echo "  -h, --help - show this help"
    echo "Examples:"
    echo "  $0 full --profile walk                        # download cyprus+england+NW russia, build walk in ~/disk"
    echo "  $0 --profile road path=/mnt/big/osrm          # rebuild road from /mnt/big/osrm/merged.osm.pbf"
}

PROFILE=""
MODE=""
DATA_DIR=""
while [ $# -gt 0 ]; do
    case "$1" in
        --profile) PROFILE="$2"; shift; shift ;; # two shifts, not `shift 2`: a bare trailing --profile would loop forever
        full) MODE="full"; shift ;;
        path=*) DATA_DIR="${1#path=}"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown argument: $1 (a directory goes as path=<dir>)"; usage; exit 1 ;;
    esac
done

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

mkdir -p "$DATA_DIR/${BUILD_DIR}"
cd "$DATA_DIR/${BUILD_DIR}" || exit 1
rm -rf "$DATA_DIR/${BUILD_DIR}"/*
cp ~/data/AutoRouteServices/osrm/${LUA_FILE} .

# Track downloaded files
DOWNLOADED_FILES=()

# Function to download with retries (supports resume with -C -)
download_with_retry() {
    local url=$1
    local max_retries=5
    local retry_count=0
    local filename=$(basename "$url")

    while [ $retry_count -lt $max_retries ]; do
        echo "Downloading $url (attempt $((retry_count + 1))/$max_retries)..."
        # Use -C - to resume partial downloads, increase timeout for large files
        if curl -C - -OL --fail --retry 5 --retry-delay 10 --connect-timeout 30 --max-time 3600 "$url"; then
            if [ -s "$filename" ]; then
                echo "Successfully downloaded $filename"
                DOWNLOADED_FILES+=("$filename")
                return 0
            else
                echo "Downloaded file $filename is empty, retrying..."
                rm -f "$filename"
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
    rm -f "$filename"  # Remove any partial download
    return 1
}

# Walk merges only the 3 extracts its tests walk in, into its own ~/disk/merged-walk.osm.pbf: ~/disk/merged.osm.pbf (all
# regions) stays the input of road / gravel / match.
if [ "$PROFILE" = "walk" ]; then
    MERGED_PBF="merged-walk.osm.pbf"
else
    MERGED_PBF="merged.osm.pbf"
fi

if [ "$MODE" == "full" ] && [ "$PROFILE" = "walk" ]; then
    # Walk tests (Area 9 in AutoRoute/build_and_test_areas.sh + WalkRouteDiversityTest) walk only in Cyprus, London
    # (england) and St Petersburg / Sosnovy Bor (northwestern-fed-district). Walk on hz2 elsewhere finds no route.
    echo "Running walk download and merge (cyprus, england, northwestern-fed-district)..."
    download_with_retry https://download.geofabrik.de/europe/cyprus-latest.osm.pbf
    download_with_retry https://download.geofabrik.de/europe/united-kingdom/england-latest.osm.pbf
    download_with_retry https://download.geofabrik.de/russia/northwestern-fed-district-latest.osm.pbf
elif [ "$MODE" == "full" ]; then
    echo "Running full download and merge..."
    download_with_retry https://download.geofabrik.de/europe/cyprus-latest.osm.pbf
    download_with_retry https://download.geofabrik.de/russia/northwestern-fed-district-latest.osm.pbf
    # Sarov (prod route 10507387, RussiaGravelTest) sits in the VOLGA Fed District, not the NORTHWESTERN
    # one above. The merged graph only needs the ground the request rides, so cut a complete-ways box
    # ~130 km round Sarov (54.93426, 43.34712) and merge THAT instead of the whole 840 MB district.
    # complete_ways, not simple: osrm-extract aborts with osmium::not_found if a way is missing any node.
    if download_with_retry https://download.geofabrik.de/russia/volga-fed-district-latest.osm.pbf; then
        osmium extract -b 42.3,54.2,44.4,55.7 --strategy=complete_ways --overwrite \
            -o sarov-region.osm.pbf volga-fed-district-latest.osm.pbf
        # Merge the box, not the district it came from.
        DOWNLOADED_FILES=("${DOWNLOADED_FILES[@]/volga-fed-district-latest.osm.pbf/sarov-region.osm.pbf}")
    fi
    #UK parts
    download_with_retry https://download.geofabrik.de/europe/united-kingdom/england-latest.osm.pbf
    download_with_retry https://download.geofabrik.de/europe/united-kingdom/scotland-latest.osm.pbf
    download_with_retry https://download.geofabrik.de/europe/austria-latest.osm.pbf
    download_with_retry https://download.geofabrik.de/europe/estonia-latest.osm.pbf
    download_with_retry https://download.geofabrik.de/europe/serbia-latest.osm.pbf

    #Spain
    download_with_retry https://download.geofabrik.de/europe/spain/cataluna-latest.osm.pbf
    ##Germany
    download_with_retry https://download.geofabrik.de/europe/germany/berlin-latest.osm.pbf #Berlin
    download_with_retry https://download.geofabrik.de/europe/germany/brandenburg-latest.osm.pbf #around Berlin
    download_with_retry https://download.geofabrik.de/europe/germany/mecklenburg-vorpommern-latest.osm.pbf
    download_with_retry https://download.geofabrik.de/europe/germany/bayern-latest.osm.pbf #Munich
    download_with_retry https://download.geofabrik.de/europe/germany/sachsen-latest.osm.pbf #Leipzig1
    download_with_retry https://download.geofabrik.de/europe/germany/sachsen-anhalt-latest.osm.pbf #Leipzig2
    download_with_retry https://download.geofabrik.de/europe/germany/thueringen-latest.osm.pbf #Leipzig3
    download_with_retry https://download.geofabrik.de/europe/germany/hessen-latest.osm.pbf
    download_with_retry https://download.geofabrik.de/europe/germany/rheinland-pfalz-latest.osm.pbf
    #Czech
#    download_with_retry https://download.geofabrik.de/europe/czech-republic-latest.osm.pbf
    ##North Americas
#    download_with_retry https://download.geofabrik.de/north-america/us-northeast-latest.osm.pbf
#    download_with_retry https://download.geofabrik.de/north-america/canada/ontario-latest.osm.pbf
fi

if [ "$MODE" == "full" ]; then
    # Check if we have any files to merge
    if [ ${#DOWNLOADED_FILES[@]} -eq 0 ]; then
        echo "ERROR: No files were successfully downloaded!"
        exit 1
    fi

    echo "Merging ${#DOWNLOADED_FILES[@]} files: ${DOWNLOADED_FILES[*]}"
    osmium merge "${DOWNLOADED_FILES[@]}" -o merged.osm.pbf

    if [ ! -s merged.osm.pbf ]; then
        echo "ERROR: Merge failed or produced empty file!"
        exit 1
    fi

    ls -la merged.osm.pbf

    cd ~/disk/AutoRoute
    mvn compile && MAVEN_OPTS="-XX:+UseParallelGC -XX:MaxRAMPercentage=90" mvn exec:java -Dexec.mainClass="com.autoroute.osm.ModifyOsmWays" -Dexec.args="$DATA_DIR/${BUILD_DIR}/merged.osm.pbf /home/$USER/data/AutoRouteServices/heigit/heygit_ids.txt"
    cd "$DATA_DIR/${BUILD_DIR}"

    rm merged.osm.pbf
    mv merged-modified.osm.pbf merged.osm.pbf
    cp merged.osm.pbf "$DATA_DIR/${MERGED_PBF}"
else
    echo "Copying ${MERGED_PBF} from $DATA_DIR..."
    cp "$DATA_DIR/${MERGED_PBF}" merged.osm.pbf
    if [ ! -s merged.osm.pbf ]; then
        echo "ERROR: ${MERGED_PBF} not found in $DATA_DIR or is empty! (walk: run once with full)"
        exit 1
    fi
fi

cp -r ~/disk/osrm-backend/profiles/lib/ .
# bicycle.lua/gravel.lua are thin shims that require('lib/bike_common'); stock OSRM lib lacks it.
cp ~/data/AutoRouteServices/osrm/lib/bike_common.lua lib/
cp ~/disk/osrm-backend/data/driving_side.geojson .


if [ "$PROFILE" = "match" ]; then
    # MLD without a speed file; fails loud (a half-built match graph must not be published to ~/disk/share/osrm).
    ~/disk/osrm-backend/build/osrm-extract -t $(nproc) -p ${LUA_FILE} merged.osm.pbf || { echo "osrm-extract failed"; exit 1; }
    ~/disk/osrm-backend/build/osrm-partition -t $(nproc) merged.osrm || { echo "osrm-partition failed"; exit 1; }
    ~/disk/osrm-backend/build/osrm-customize -t $(nproc) merged.osrm || { echo "osrm-customize failed"; exit 1; }
else
~/disk/osrm-backend/build/osrm-extract --location-dependent-data driving_side.geojson -p ${LUA_FILE} merged.osm.pbf || echo "osrm-extract failed"
if [ ! -f "$TRAFFIC_CSV" ]; then echo "ERROR: traffic CSV not found: $TRAFFIC_CSV"; exit 1; fi

# MLD (partition + customize) - replaced by CH below: CH routes ~1.6-1.8x faster per JNI call
# (reports/osrm-jni-ffm/README.md). OsrmLib auto-detects the algorithm from the graph files.
#~/disk/osrm-backend/build/osrm-partition merged.osrm || echo "osrm-partition failed"
#CUSTOMIZE_ARGS="--segment-speed-file $TRAFFIC_CSV"
##if [ -f ~/disk/traffic_dumps/traffic_final_turns.csv ]; then
##    CUSTOMIZE_ARGS="$CUSTOMIZE_ARGS --turn-penalty-file $HOME/disk/traffic_dumps/traffic_final_turns.csv"
##fi
#~/disk/osrm-backend/build/osrm-customize merged.osrm $CUSTOMIZE_ARGS || echo "osrm-customize failed"

# CH: the traffic CSV is applied at contract time.
~/disk/osrm-backend/build/osrm-contract -t $(nproc) merged.osrm --segment-speed-file "$TRAFFIC_CSV" || echo "osrm-contract failed"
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