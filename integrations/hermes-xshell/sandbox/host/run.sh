#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# eldr-sandbox VM launcher (plain QEMU/KVM). Driven by eldr-sandbox.service.
# Usage: run.sh provision|locked   (no argument: read $ELDR_SANDBOX_DIR/mode)
#
# ELDR_SANDBOX_DIR holds the disk, the seed ISO, the mode file and the sockets. It must be
# writable by the user that runs this script. Default: /var/lib/eldr-sandbox.
#
# relay.lerants.com is Eldr's default public relay. To use another relay, change it
# here and in hosts.locked, eldr-hosts and sybild.toml (the same host everywhere).
set -euo pipefail

ELDR_SANDBOX_DIR="${ELDR_SANDBOX_DIR:-/var/lib/eldr-sandbox}"
D="$ELDR_SANDBOX_DIR"
MODE="${1:-}"
if [ -z "$MODE" ]; then
  MODE="$(tr -d '[:space:]' < "$D/mode")"
fi

case "$MODE" in
  provision)
    SMP=8
    MEM=16G
    NET=('user,id=n0,hostfwd=tcp:127.0.0.1:2240-:22')
    ;;
  locked)
    SMP=4
    MEM=4G
    NET=('user,id=n0,restrict=on,hostfwd=tcp:127.0.0.1:2240-:22,guestfwd=tcp:10.0.2.100:8080-cmd:socat - TCP:127.0.0.1:18899,guestfwd=tcp:10.0.2.101:443-cmd:socat - TCP:relay.lerants.com:443')
    ;;
  *)
    echo "usage: $0 provision|locked" >&2
    exit 2
    ;;
esac

echo "run.sh: starting eldr-sandbox in mode=$MODE smp=$SMP mem=$MEM" >&2

exec qemu-system-x86_64 \
  -name eldr-sandbox \
  -enable-kvm \
  -machine q35,accel=kvm \
  -cpu host \
  -smp "$SMP" \
  -m "$MEM" \
  -drive "file=$D/eldr-sandbox.qcow2,if=virtio,format=qcow2" \
  -drive "file=$D/seed.iso,if=virtio,format=raw,readonly=on" \
  -netdev "${NET[@]}" \
  -device virtio-net-pci,netdev=n0 \
  -display none \
  -serial "file:$D/console.log" \
  -monitor "unix:$D/monitor.sock,server,nowait" \
  -pidfile "$D/qemu.pid" \
  -device virtio-rng-pci \
  -chardev "socket,path=$D/qga.sock,server=on,wait=off,id=qga0" \
  -device virtio-serial \
  -device virtserialport,chardev=qga0,name=org.qemu.guest_agent.0
