#!/bin/bash
# Turn on the HP OMEN 16's built-in microphone (AMD audio coprocessor, PCI 1022:15e2 revision 0x62).
#
#   sudo ./scripts/fix_omen_mic.sh            install (DKMS, signed for Secure Boot; rebuilt for new kernels)
#   sudo ./scripts/fix_omen_mic.sh --remove   undo everything
#
# Why: these laptops (Dragon/Fire Range) share the desktop "Raphael" audio block, so Linux loads
# snd_rpl_pci_acp6x — power management only, no microphone. scripts/omen_mic/ is the official Linux 7.0
# Yellow Carp driver (sound/soc/amd/yc) with three small changes: accept revision 0x62, list board 8E35 as having
# a digital mic, and trust that list before the ACPI _WOV value (it can read 0 early in boot). Same fix as
# github.com/NevetScar/acp6x-omen-dkms (validated on board 8E35) and the upstream "DMIC support for the AMD RPL
# platform" series; once a kernel ships that, run --remove.
set -euo pipefail
NAME=demascas-acp6x-omen
VER=1.0
SRC=/usr/src/$NAME-$VER
CONF=/etc/modprobe.d/demascas-acp6x-omen.conf
HERE="$(cd "$(dirname "$0")" && pwd)"

[ "$(id -u)" = 0 ] || { echo "Run it with sudo: sudo $0 $*" >&2; exit 1; }

if [ "${1:-}" = "--remove" ]; then
    modprobe -r snd_soc_acp6x_mach snd_pci_acp6x 2>/dev/null || true
    dkms remove -m $NAME -v $VER --all 2>/dev/null || true
    rm -rf "$SRC" "$CONF"
    depmod -a
    modprobe snd_rpl_pci_acp6x 2>/dev/null || true
    echo "[✓] Removed — back to the stock driver (no built-in mic)."
    exit 0
fi

board="$(cat /sys/class/dmi/id/board_name 2>/dev/null)"
rev="$(cat /sys/bus/pci/devices/0000:06:00.5/revision 2>/dev/null || true)"
if [ "$board" != "8E35" ] || [ "$rev" != "0x62" ]; then
    echo "[-] This fix is for HP board 8E35 with audio coprocessor revision 0x62 (found: board '$board', rev '$rev')." >&2
    exit 1
fi
command -v dkms >/dev/null || { echo "[-] dkms isn't installed: sudo apt install dkms" >&2; exit 1; }

echo "[*] Installing the driver source to $SRC"
rm -rf "$SRC"
install -d "$SRC"
install -m 0644 "$HERE"/omen_mic/{Makefile,pci-acp6x.c,acp6x-mach.c,acp6x.h,acp6x_chip_offset_byte.h} "$SRC"/
cat > "$SRC/dkms.conf" <<EOF
PACKAGE_NAME="$NAME"
PACKAGE_VERSION="$VER"
BUILT_MODULE_NAME[0]="snd-pci-acp6x"
DEST_MODULE_LOCATION[0]="/updates/dkms"
BUILT_MODULE_NAME[1]="snd-soc-acp6x-mach"
DEST_MODULE_LOCATION[1]="/updates/dkms"
AUTOINSTALL="yes"
EOF

echo "[*] Building and installing with DKMS (signed with the MOK key Secure Boot trusts)…"
dkms remove -m $NAME -v $VER --all >/dev/null 2>&1 || true
dkms add -m $NAME -v $VER
dkms build -m $NAME -v $VER
dkms install -m $NAME -v $VER --force
# also every other installed kernel (dkms install only builds for the running one)
for k in $(ls /lib/modules); do
    [ "$k" = "$(uname -r)" ] || [ ! -e "/lib/modules/$k/build" ] || dkms install -m $NAME -v $VER -k "$k" --force \
        || echo "[!] $NAME did not build for $k"
done

echo "# DEMASCAS: let the patched Yellow Carp driver take the audio coprocessor (sudo ./scripts/fix_omen_mic.sh --remove undoes it)
blacklist snd_rpl_pci_acp6x" > "$CONF"
depmod -a

echo "[*] Switching drivers now (no reboot needed)…"
DEV=0000:06:00.5
# let go of the chip first, then load the new driver; if it loaded while the chip was still taken,
# Linux doesn't retry by itself — so attach it explicitly
modprobe -r snd_soc_acp6x_mach snd_pci_acp6x 2>/dev/null || true
if [ -e /sys/bus/pci/devices/$DEV/driver ]; then
    echo $DEV > /sys/bus/pci/devices/$DEV/driver/unbind 2>/dev/null || true
fi
modprobe -r snd_rpl_pci_acp6x 2>/dev/null || true
modprobe snd_pci_acp6x
sleep 1
if [ ! -e /sys/bus/pci/devices/$DEV/driver ]; then
    echo $DEV > /sys/bus/pci/drivers/snd_pci_acp6x/bind 2>/dev/null || \
        echo "[!] The driver refused the chip: $(dmesg | grep -i acp | tail -3)"
fi
echo "    now driven by: $(basename "$(readlink /sys/bus/pci/devices/$DEV/driver 2>/dev/null)" 2>/dev/null || echo nothing)"
sleep 2
if arecord -l 2>/dev/null | grep -qi "acp6x"; then
    echo "[✓] The built-in microphone is available:"
    arecord -l | grep -i -A1 "acp6x"
    echo "    In Settings → Sound → Input it shows as the internal / digital microphone."
else
    echo "[!] Installed, but no microphone device appeared yet. Restart the laptop once and check again;"
    echo "    if it's still missing: sudo $0 --remove   (and tell DEMASCAS — it will investigate)."
fi
