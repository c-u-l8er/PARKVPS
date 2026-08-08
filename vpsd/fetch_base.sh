#!/usr/bin/env bash
# Fetch + verify + expand a FreeBSD VM base image.
# Verification is mandatory: an unverified base image is the one thing every
# instance in the fleet inherits, so a bad byte here is a bad byte everywhere.
set -euo pipefail

REL="${REL:-15.1-RELEASE}"
ARCH="${ARCH:-amd64}"
VARIANT="${VARIANT:-BASIC-CLOUDINIT-zfs}"
IMG="FreeBSD-${REL}-${ARCH}-${VARIANT}.qcow2.xz"
BASE="https://download.freebsd.org/releases/VM-IMAGES/${REL}/${ARCH}/Latest"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="$HERE/var/images"
mkdir -p "$DEST"
cd "$DEST"

echo "== fetching checksum manifest =="
curl -fsSL -o CHECKSUM.SHA512 "$BASE/CHECKSUM.SHA512"

if [ ! -f "$IMG" ]; then
  echo "== downloading $IMG =="
  curl -fL --retry 3 --retry-delay 5 -o "$IMG.part" "$BASE/$IMG"
  mv "$IMG.part" "$IMG"
else
  echo "== $IMG already present, skipping download =="
fi

echo "== verifying SHA512 =="
# CHECKSUM.SHA512 is in BSD tag format: SHA512 (file) = hash
WANT=$(awk -v f="($IMG)" '$2==f {print $4}' CHECKSUM.SHA512)
if [ -z "$WANT" ]; then echo "FATAL: no checksum line for $IMG" >&2; exit 1; fi
GOT=$(sha512sum "$IMG" | awk '{print $1}')
if [ "$WANT" != "$GOT" ]; then
  echo "FATAL: checksum MISMATCH for $IMG" >&2
  echo "  want $WANT" >&2
  echo "  got  $GOT" >&2
  exit 1
fi
echo "OK  sha512 verified: ${GOT:0:32}..."

OUT="${IMG%.xz}"
if [ ! -f "$OUT" ]; then
  echo "== decompressing (this expands to several GB) =="
  xz -T0 -dk "$IMG"
fi

echo "== result =="
qemu-img info "$OUT"
