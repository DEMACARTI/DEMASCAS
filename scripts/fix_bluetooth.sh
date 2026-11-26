#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# DEMASCAS — recover a hung Realtek Bluetooth controller (run with sudo)
#
#   sudo ./scripts/fix_bluetooth.sh
#
# Symptom: `bluetoothctl show` says "No default controller available" and the
# kernel log repeats "hci0: command 0xfc61 tx timeout … Resetting usb device".
# The Wi-Fi/Bluetooth combo chip's Bluetooth half stopped answering (seen when a
# headset's hands-free/mic link closed). With no Bluetooth there is no headset mic,
# and DEMASCAS can't hear you.
#
# What it does:
#   1. turns off USB autosuspend for btusb (a known cause of these hangs), permanently
#   2. unloads btusb, power-cycles the chip's USB connection, loads btusb again
#   3. waits for the adapter to come back
# If it doesn't come back, the chip needs a full power-off (not a restart).
# ═══════════════════════════════════════════════════════════════════
set -uo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Run it with sudo:  sudo $0"
    exit 1
fi

CONF=/etc/modprobe.d/demascas-btusb.conf
if ! grep -qs "enable_autosuspend=n" "$CONF"; then
    echo "options btusb enable_autosuspend=n" > "$CONF"
    echo "[✓] USB autosuspend for Bluetooth turned off (in $CONF)"
fi

# The USB device btusb drives (e.g. 5-1.1), found before the driver is unloaded
DEV=""
for intf in /sys/bus/usb/drivers/btusb/*:*; do
    [ -e "$intf" ] || continue
    DEV=$(basename "$intf"); DEV=${DEV%%:*}
    break
done
if [ -z "$DEV" ]; then  # driver not bound: find the Realtek Bluetooth radio by its class
    for d in /sys/bus/usb/devices/*; do
        if [ -f "$d/idVendor" ] && [ "$(cat "$d/idVendor")" = "0bda" ] && \
           grep -qs "^e0" "$d"/*/bInterfaceClass 2>/dev/null; then
            DEV=$(basename "$d"); break
        fi
    done
fi
echo "[*] Bluetooth USB device: ${DEV:-not found}"

echo "[*] Reloading the Bluetooth driver..."
modprobe -r btusb 2>/dev/null
if [ -n "$DEV" ] && [ -w "/sys/bus/usb/devices/$DEV/authorized" ]; then
    echo 0 > "/sys/bus/usb/devices/$DEV/authorized"
    sleep 3
    echo 1 > "/sys/bus/usb/devices/$DEV/authorized"
fi
sleep 1
modprobe btusb enable_autosuspend=n
systemctl restart bluetooth

echo "[*] Waiting for the adapter..."
for _ in $(seq 1 20); do
    if bluetoothctl show 2>/dev/null | grep -q "Powered: yes"; then
        echo "[✓] Bluetooth is back. Turn your headset on — DEMASCAS needs its hands-free"
        echo "    (headset) profile for the microphone: Settings → Sound → Input, or"
        echo "    wpctl status → set the headset card to its 'Headset Head Unit' profile."
        exit 0
    fi
    bluetoothctl power on >/dev/null 2>&1
    sleep 1
done

echo "[!] The adapter didn't come back — the chip is still hung."
echo "    Shut the laptop down completely (not Restart), wait 30 seconds, then turn it on."
echo "    Recent kernel messages:"
journalctl -k -n 5 --no-pager | grep -i -E "bluetooth|hci" || true
exit 1
