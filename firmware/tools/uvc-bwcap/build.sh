#!/bin/sh
# Build uvcvideo.ko with the ROV bandwidth-cap patch (see patch_uvc.py) for
# the kernel in an Alpine Raspberry Pi boot tree, without a full kernel build.
#
#   tools/uvc-bwcap/build.sh <alpine-rpi tree> <out-dir>
#       <alpine-rpi tree>  extracted alpine-rpi tarball or mounted card (has boot/)
#       output             <out-dir>/<kernel release>/uvcvideo.ko
#
# Needs Docker (linux/arm64). The prepared kernel tree is cached in the Docker
# volume "rov-kbuild" (~1.5 GB per kernel version; first build ~10 min).
# Workaround until the hub board has one USB controller per camera pair: the
# uPD720201 shares one USB 2.0 periodic budget across its four ports.
set -eu
TREE=$(cd "${1:?usage: $0 <alpine-rpi tree> <out-dir>}" && pwd)
OUT=${2:?usage: $0 <alpine-rpi tree> <out-dir>}
HERE=$(cd "$(dirname "$0")" && pwd)
CFG=$(ls "$TREE"/boot/config-*-rpi 2>/dev/null | head -n 1)
[ -n "$CFG" ] || { echo "no boot/config-*-rpi in $TREE"; exit 1; }
KREL=${CFG##*/config-}
ALPINE=3.24
[ -f "$TREE/.alpine-release" ] &&
	ALPINE=$(sed -E 's/^alpine-[a-z0-9]+-([0-9]+\.[0-9]+).*/\1/' "$TREE/.alpine-release")
mkdir -p "$OUT/$KREL"; OUT=$(cd "$OUT/$KREL" && pwd)
echo "uvcvideo bandwidth-cap module for $KREL (Alpine $ALPINE toolchain)"
docker volume create rov-kbuild >/dev/null
docker run --rm --platform linux/arm64 -e KREL="$KREL" \
	-v rov-kbuild:/src -v "$TREE/boot:/boot-tree:ro" -v "$HERE:/tools:ro" -v "$OUT:/out" \
	"alpine:$ALPINE" sh /tools/build-in-container.sh
ls -l "$OUT/uvcvideo.ko"
