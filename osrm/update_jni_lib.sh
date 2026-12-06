set -ex

cd ~/disk/AutoRoute
rm -rf target
./build_osrm_jni.sh
rm -rf ~/data/AutoRoute/target_old
# A host that never had the library installed has no target yet.
if [ -d ~/data/AutoRoute/target ]; then
  mv ~/data/AutoRoute/target ~/data/AutoRoute/target_old
fi
mkdir -p ~/data/AutoRoute/target/lib
cp target/lib/libosrmjni.so ~/data/AutoRoute/target/lib
