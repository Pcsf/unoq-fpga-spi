#!/usr/bin/env bash
# install.sh - run ON the Arduino UNO Q, from the unzipped folder.
# Installs the app, makes it start at every power-up, starts it now and
# checks that it is streaming.
#   --with-ap  also enable the ssh server and a fallback Wi-Fi access point
#              (unoq-setup), so the board stays reachable where it knows no
#              network. Asks for the arduino password once.
set -euo pipefail
export TMPDIR=/tmp  # adb shells set an Android TMPDIR that does not exist on Debian

NAME=unoq-fpga-spi
SRC="$(cd "$(dirname "$0")" && pwd)/app"
DEST="$HOME/ArduinoApps/$NAME"
TESTED_CLI=0.6.6
START_LOG=/tmp/$NAME-start.log
AP_NAME="${AP_NAME:-unoq-setup}"

say() { printf 'install: %s\n' "$*"; }
die() { printf 'install: ERROR: %s\n' "$*" >&2; exit 1; }

with_ap=0
for arg in "$@"; do
  case "$arg" in
    --with-ap) with_ap=1 ;;
    *) die "unknown option '$arg' (the only option is --with-ap)" ;;
  esac
done

# A Wi-Fi network of the board's own, started by NetworkManager only when none
# of the saved networks is in range (priority -100, below every client
# network). The laptop joins it and reaches the board at 10.42.0.1 by ssh.
setup_access_point() {
  if ! systemctl is-active --quiet ssh; then
    # The image ships sshd disabled and without host keys.
    say "enabling the ssh server (asks for the arduino password)"
    sudo sh -c 'ssh-keygen -A >/dev/null && systemctl enable --now ssh >/dev/null 2>&1' ||
      die "could not enable the ssh server; the app itself is installed and running"
  fi
  if nmcli -t -f NAME con show | grep -qx "$AP_NAME"; then
    say "access point $AP_NAME is already configured; kept as it is"
    return
  fi
  local psk
  psk=$(tr -dc 'a-km-np-zA-HJ-NP-Z2-9' </dev/urandom | head -c 16 || true)  # tr ends on SIGPIPE
  nmcli con add type wifi ifname wlan0 con-name "$AP_NAME" ssid "$AP_NAME" \
    autoconnect yes connection.autoconnect-priority -100 \
    802-11-wireless.mode ap 802-11-wireless.band bg \
    ipv4.method shared ipv6.method disabled \
    wifi-sec.key-mgmt wpa-psk wifi-sec.proto rsn wifi-sec.pairwise ccmp wifi-sec.group ccmp \
    wifi-sec.psk "$psk" >/dev/null ||
    die "could not create the access point; the app itself is installed and running"
  say "created the fallback access point: network $AP_NAME, password $psk"
  say "(note it now; later: nmcli -s -g 802-11-wireless-security.psk con show $AP_NAME)"
}

command -v arduino-app-cli >/dev/null ||
  die "arduino-app-cli not found. Run this on the UNO Q itself (adb shell, ssh or the App Lab terminal)."
[ -f "$SRC/app.yaml" ] ||
  die "no app/app.yaml next to this script. Unzip the whole folder and run it from there."

cli=$(arduino-app-cli version 2>/dev/null | grep -o '[0-9][0-9.]*' | head -1 || true)
[ "$cli" = "$TESTED_CLI" ] ||
  say "note: this board has arduino-app-cli ${cli:-unknown}; the app was tested with $TESTED_CLI."

# The first build would download the libraries pinned in sketch.yaml. Copies
# of them (from downloads.arduino.cc, checksums as in Arduino's library index)
# ship in offline/arduino15, laid out as under ~/.arduino15: restore any that
# are missing, so the board needs no internet. Existing files are kept.
BUNDLE="$(cd "$(dirname "$0")" && pwd)/offline/arduino15"
if [ -d "$BUNDLE" ]; then
  restored=0
  for item in "$BUNDLE"/internal/* "$BUNDLE"/staging/libraries/*; do
    [ -e "$item" ] || continue
    rel=${item#"$BUNDLE"/}
    if [ ! -e "$HOME/.arduino15/$rel" ]; then
      mkdir -p "$(dirname "$HOME/.arduino15/$rel")"
      cp -r "$item" "$HOME/.arduino15/$rel"
      restored=$((restored + 1))
    fi
  done
  [ "$restored" = 0 ] || say "restored $restored bundled Arduino library item(s) for an offline build"
fi

# Without those libraries and without internet, the build fails half-way
# with a missing-header error, so refuse up front.
missing=0
while read -r lib ver; do
  ls -d "$HOME/.arduino15/internal/${lib}_${ver}_"* >/dev/null 2>&1 || missing=1
done < <(sed -n 's/^ *- \([A-Za-z0-9_]*\) (\([0-9.]*\))$/\1 \2/p' "$SRC/sketch/sketch.yaml")
if [ "$missing" = 1 ] && ! getent hosts downloads.arduino.cc >/dev/null; then
  die "the first build needs internet to download Arduino libraries, and the board has none.
  Connect it to Wi-Fi first:  nmcli --ask dev wifi connect \"<network name>\""
fi

# Only one app can drive the MCU: stop whatever is running.
running=$(arduino-app-cli app list --format json | python3 -c '
import base64, json, sys
for a in json.load(sys.stdin)["apps"]:
    if a.get("status") == "running":
        i = a["id"]
        print(base64.urlsafe_b64decode(i + "=" * (-len(i) % 4)).decode())')
while read -r app; do
  [ -n "$app" ] || continue
  say "stopping the running app $app"
  arduino-app-cli app stop "$app" >/dev/null
done <<<"$running"

if [ -e "$DEST" ]; then
  grep -q "^name: $NAME$" "$DEST/app.yaml" 2>/dev/null ||
    die "$DEST exists and is not this app; move it away and run again."
  rm -rf "$DEST"
fi
mkdir -p "$(dirname "$DEST")"
cp -r "$SRC" "$DEST"
rm -rf "$DEST/.cache" "$DEST/python/__pycache__"
say "installed to $DEST"

arduino-app-cli properties set default "$DEST" >/dev/null
say "set as the default app: it starts at every power-up"

# Logs survive restarts, so wait for a report newer than the ones already there.
reports() { arduino-app-cli app logs "$DEST" --all 2>/dev/null | grep -E 'Streaming:|ERROR' || true; }
before=$(reports | wc -l)

say "building, flashing the MCU and starting (about a minute)..."
arduino-app-cli app start "$DEST" >"$START_LOG" 2>&1 ||
  die "the app did not start; the full log is in $START_LOG"

line=""
for _ in $(seq 1 60); do
  if [ "$(reports | wc -l)" -gt "$before" ]; then line=$(reports | tail -1); break; fi
  sleep 1
done
case "$line" in
  *Streaming:*) say "OK: ${line#*] }"
                say "the green LED blinks while it runs; logs: arduino-app-cli app logs $DEST --follow" ;;
  *ERROR*)      die "${line#*] }" ;;
  *)            die "no stream report after 60 s; see: arduino-app-cli app logs $DEST" ;;
esac

[ "$with_ap" = 0 ] || setup_access_point
