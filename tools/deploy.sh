#!/usr/bin/env bash
# deploy.sh - build the release zip from the committed tree, copy it to the
# UNO Q and run its install.sh there: the same path a recipient of the zip
# follows. The board runs exactly what is committed.
set -euo pipefail

BOARD_HOST="${BOARD_HOST:-unoq}"          # ssh alias or user@address
STAGE=/tmp/unoq-fpga-spi-deploy           # unpacked on the board, removed afterwards

die() { printf 'deploy: ERROR: %s\n' "$*" >&2; exit 1; }
say() { printf 'deploy: %s\n' "$*"; }

cd "$(git rev-parse --show-toplevel)"

zip=$(tools/make-release.sh | sed -n 's/^make-release: //p')
[ -f "$zip" ] || die "no release zip was built"
name=$(basename "$zip")
say "built $zip"

ssh -o ConnectTimeout=10 "$BOARD_HOST" true ||
  die "cannot reach $BOARD_HOST over ssh. Check: board powered and booted (~30 s),
  USB connected and 'adb forward tcp:2222 tcp:22' done (or the board's address
  in ~/.ssh/config), and that its ssh server is enabled."

say "copying it to $BOARD_HOST"
scp -q "$zip" "$BOARD_HOST:/tmp/$name" || die "copy to the board failed"

say "installing on the board (builds and flashes the MCU; ~1 min)"
ssh "$BOARD_HOST" "rm -rf $STAGE && mkdir -p $STAGE && cd $STAGE && unzip -q /tmp/$name &&
  ./unoq-fpga-spi/install.sh; rc=\$?; rm -rf $STAGE /tmp/$name; exit \$rc" ||
  die "install.sh failed on the board (its message is above)"
