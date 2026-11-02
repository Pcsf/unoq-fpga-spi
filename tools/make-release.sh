#!/usr/bin/env bash
# make-release.sh - zip the committed tree for someone who only has a UNO Q.
# Files marked export-ignore in .gitattributes are left out.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
[ -z "$(git status --porcelain)" ] || { git status --short >&2; echo "make-release: commit first" >&2; exit 1; }

name=unoq-fpga-spi
out="dist/$name-$(git describe --always --dirty).zip"
mkdir -p dist
git archive --format=zip --prefix="$name/" -o "$out" HEAD
echo "make-release: $out"
unzip -l "$out" | tail -n +4 | head -n -2 | awk '{print "  " $4}'
