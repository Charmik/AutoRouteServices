#!/usr/bin/env bash
# Shares hz2:/home/charm/disk/share with hz3 over NFS so ./update_testing_graph.sh on hz3 can copy the graphs.
# Run from your Mac: ./setup_share_nfs.sh  (asks for the sudo password on hz2, then on hz3).
#
# Security:
#   - export to hz3 only, read-write as charm (uid 1000 on both), root squashed
#   - NFSv4 only (port 2049, no rpcbind/mountd needed by the client)
#   - hz2 firewall: 2049 and 111 accept only hz3, drop everyone else (IPv4 + IPv6),
#     applied by nfs-firewall.service before nfs-server starts, so it survives reboots
# Safe to re-run.
set -euo pipefail

HZ2=88.99.161.250
HZ3=138.201.60.221
SHARE=/home/charm/disk/share

run_remote() { # host, script text -> runs it as root with a tty for the sudo prompt
    local host=$1 script=$2
    ssh -t "charm@$host" "echo $(printf '%s' "$script" | base64 | tr -d '\n') | base64 -d > /tmp/setup_share_nfs.sh && sudo bash /tmp/setup_share_nfs.sh; rc=\$?; rm -f /tmp/setup_share_nfs.sh; exit \$rc"
}

HZ2_SCRIPT=$(cat <<EOF
set -euo pipefail
echo "== hz2: firewall"
cat > /usr/local/sbin/nfs-firewall.sh <<'FW'
#!/bin/sh
for p in 2049 111; do for proto in tcp udp; do
  while iptables  -D INPUT -p \$proto --dport \$p -s $HZ3 -j ACCEPT 2>/dev/null; do :; done
  while iptables  -D INPUT -p \$proto --dport \$p -j DROP 2>/dev/null; do :; done
  while ip6tables -D INPUT -p \$proto --dport \$p -j DROP 2>/dev/null; do :; done
  while iptables  -D INPUT ! -i lo -p \$proto --dport \$p -j DROP 2>/dev/null; do :; done
  while ip6tables -D INPUT ! -i lo -p \$proto --dport \$p -j DROP 2>/dev/null; do :; done
  # loopback stays open: rpc.mountd talks to localhost:111 at start and hangs if that is dropped
  iptables  -I INPUT ! -i lo -p \$proto --dport \$p -j DROP
  iptables  -I INPUT -p \$proto --dport \$p -s $HZ3 -j ACCEPT
  ip6tables -I INPUT ! -i lo -p \$proto --dport \$p -j DROP
done; done
FW
chmod 755 /usr/local/sbin/nfs-firewall.sh
cat > /etc/systemd/system/nfs-firewall.service <<'UNIT'
[Unit]
Description=Allow NFS only from hz3
Before=nfs-server.service rpcbind.service rpcbind.socket
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/nfs-firewall.sh
RemainAfterExit=yes
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable nfs-firewall.service
systemctl restart nfs-firewall.service

echo "== hz2: exports (hz3 only, read-write)"
[ -f /etc/exports.bak ] || cp /etc/exports /etc/exports.bak
sed -i '\|^$SHARE |d' /etc/exports
echo '$SHARE $HZ3(rw,sync,no_subtree_check,root_squash)' >> /etc/exports

echo "== hz2: NFSv4 only"
mkdir -p /etc/nfs.conf.d
printf '[nfsd]\nvers3=n\n' > /etc/nfs.conf.d/routecycle-v4only.conf

systemctl enable nfs-server
systemctl reset-failed nfs-mountd nfs-server 2>/dev/null || true
systemctl restart nfs-server
exportfs -ra
exportfs -v
iptables -S INPUT | grep -E 'dport (2049|111)'
EOF
)

HZ3_SCRIPT=$(cat <<EOF
set -euo pipefail
echo "== hz3: fstab"
[ -f /etc/fstab.bak ] || cp /etc/fstab /etc/fstab.bak
mountpoint -q /mnt/hz2-disk && umount /mnt/hz2-disk || true
sed -i '/hz2-disk/d' /etc/fstab
sed -i '\|^$HZ2:$SHARE |d' /etc/fstab
echo '$HZ2:$SHARE $SHARE nfs4 rw,nofail,_netdev,x-systemd.mount-timeout=30 0 0' >> /etc/fstab
systemctl daemon-reload
mkdir -p $SHARE
# remount in place when already mounted: works even while a shell sits in the share (umount says busy)
if mountpoint -q $SHARE; then mount -o remount,rw $SHARE; else mount $SHARE; fi
echo "== hz3: mounted"
findmnt $SHARE
findmnt -no OPTIONS $SHARE | grep -q '^rw' || { echo "FAIL: $SHARE is not mounted read-write" >&2; exit 1; }
sudo -u charm touch $SHARE/.nfs_write_test && sudo -u charm rm $SHARE/.nfs_write_test && echo "write test OK"
ls -la $SHARE
EOF
)

run_remote "$HZ2" "$HZ2_SCRIPT"
run_remote "$HZ3" "$HZ3_SCRIPT"

echo "== check: port 2049 on hz2 must be closed from this machine"
if nc -z -w 5 "$HZ2" 2049 2>/dev/null; then
    echo "FAIL: 2049 on hz2 is reachable from here" >&2
    exit 1
fi
echo "OK: 2049 on hz2 is not reachable from here; hz3 has $SHARE mounted read-write"
