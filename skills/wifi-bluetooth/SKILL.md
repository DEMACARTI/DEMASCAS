---
name: wifi-bluetooth
description: Wi-Fi and Bluetooth on this Ubuntu laptop — list networks or devices, scan, connect, disconnect, pair
  (nmcli and bluetoothctl through run_command).
allowed-tools: run_command whats_connected
triggers: [wifi, wi-fi, bluetooth, hotspot, network, pair, airpods, headset]
license: DEMASCAS
---
# Wi-Fi (NetworkManager — `nmcli`)

- See networks: `nmcli -t -f IN-USE,SSID,SIGNAL,SECURITY device wifi list` (read-only, runs at once). Names are
  case-sensitive — use the exact SSID from this list ("Admission", not "admission").
- Current connection: `nmcli -t -f NAME,TYPE,DEVICE connection show --active`.
- Connect to a known network: `nmcli connection up id "<SSID>"`.
- Connect to a NEW secured network (SECURITY shows WPA…): it needs the password — ASK the user for it first; never
  pass an empty one. Then `nmcli device wifi connect "<SSID>" password "<password>"`. 802.1X/enterprise networks
  (SECURITY "WPA2 802.1X") need a username too — say so and offer to open Settings → Wi-Fi instead.
- Wi-Fi off/on: `nmcli radio wifi off|on` (asks first).

# Bluetooth (`bluetoothctl`)

- Scan for nearby devices: `bluetoothctl --timeout 10 scan on`, THEN `bluetoothctl devices` (the scan alone prints
  nothing useful). Paired ones: `bluetoothctl devices Paired`.
- Connect: `bluetoothctl connect <MAC>` (the MAC from `devices`). New device: `bluetoothctl pair <MAC>` then
  `trust <MAC>`, then `connect`. The device must be in pairing mode — tell the user.
- An iPhone/phone shows up only while its Bluetooth settings page is open.
- Say the actual names you found; if a command fails, read its error and the manual excerpt that comes back.
