set -x

# build_merged_graph.sh --profile road|gravel|walk publishes to ~/disk/share/osrm_merged_<profile> (hz2's disk; hz3 mounts
# it over NFS). Both read their graphs from ~/data/osrm_merged_<profile>/merged:
#   hz2 - app-testing.properties (testing server)
#   hz3 - src/test/resources/app.properties (CI) and the use-hz3 skill
# Run it on each host after a rebuild.

HOST=$(hostname)
PROFILES="osrm_merged_road osrm_merged_gravel osrm_merged_walk"

if [ "$HOST" != "hz3" ]; then
    apt install osmium-tool
fi

# Copy next to the live graph first, then swap by rename: the live dir is never missing or half-copied, and a process that
# already mmapped the old files (a CI run, the testing service) keeps reading them until it exits.
for BUILD_DIR in $PROFILES; do
    rm -rf ~/data/${BUILD_DIR}.new
    cp -r ~/disk/share/${BUILD_DIR} ~/data/${BUILD_DIR}.new || { echo "copy of ${BUILD_DIR} failed, live graph untouched"; exit 1; }
done

if [ "$HOST" = "hz3" ]; then
    # Don't change CI's graphs under a running job: a test class that opens the graph after the swap would route on the
    # new graph while earlier classes of the same run used the old one.
    while pgrep -f 'bin/Runner.Worker' > /dev/null; do
        echo "CI job running on hz3, waiting to swap graphs..."
        sleep 30
    done
fi

for BUILD_DIR in $PROFILES; do
    rm -rf ~/data/${BUILD_DIR}.old
    if [ -d ~/data/${BUILD_DIR} ]; then
        mv ~/data/${BUILD_DIR} ~/data/${BUILD_DIR}.old
    fi
    mv ~/data/${BUILD_DIR}.new ~/data/${BUILD_DIR}
    rm -rf ~/data/${BUILD_DIR}.old
done

if [ "$HOST" = "hz3" ]; then
    # no OSRM/AutoRoute service reads these graphs here (hz3's autoroute.service is the heavy-task worker, routing=STUB)
    exit 0
fi

cd ~/data/osrm_merged_road

sudo systemctl restart osrm.service
sudo systemctl restart autoroute.service
#~/disk/osrm-backend/build/osrm-routed --algorithm ch --mmap on merged.osrm -p 8005
~/disk/osrm-backend/build/osrm-routed --algorithm mld --mmap on merged.osrm -p 8005
