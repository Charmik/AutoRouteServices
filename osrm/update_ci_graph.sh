usage() {
    echo "Usage: $0 [road] [gravel] [walk] [match]"
    echo "  Copies the named merged graphs built by build_merged_graph.sh from ~/disk/share/osrm/osrm_merged_<profile>"
    echo "  to ~/data/osrm_merged_<profile>. No profile = all four."
    echo "Examples:"
    echo "  $0             # all graphs"
    echo "  $0 match       # only the match graph"
    echo "  $0 road walk   # road and walk"
    echo "  -h, --h, --help - show this help"
}

PROFILES=""
for arg in "$@"; do
    case "$arg" in
        road|gravel|walk|match) PROFILES="$PROFILES $arg" ;;
        -h|--h|--help) usage; exit 0 ;;
        *) echo "Error: unknown argument: $arg"; usage; exit 1 ;;
    esac
done
PROFILES="${PROFILES:-road gravel walk match}"
echo "Updating: $PROFILES"

set -x

# Copy the profile graphs built by build_merged_graph.sh (osrm_merged_road / _gravel / _walk / _match);
for PROFILE in $PROFILES; do
    BUILD_DIR="osrm_merged_${PROFILE}"
    rm -rf ~/data/osrm_merged_${PROFILE}
    cp -r ~/disk/share/osrm/${BUILD_DIR} ~/data/osrm_merged_${PROFILE}
done

#cd ~/data/osrm_merged_gravel
#~/disk/osrm-backend/build/osrm-routed --algorithm ch --mmap on merged.osrm -p 8006 &

#cd ~/data/osrm_merged_road
#~/disk/osrm-backend/build/osrm-routed --algorithm ch --mmap on merged.osrm -p 8005
