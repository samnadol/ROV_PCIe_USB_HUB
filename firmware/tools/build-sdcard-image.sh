#!/bin/sh
# Build a flashable SD-card image: stock Alpine for Raspberry Pi (aarch64)
# + the offline rov-usb kit + usercfg.txt (Pi 5 PCIe on) + pcie_aspm=off in
# cmdline.txt, on a 2 GB FAT32
# boot partition. Flash it with Raspberry Pi Imager ("Use custom") or
# balenaEtcher; the rest of the card is left free for setup-data.sh.
#
#   ./build-sdcard-image.sh <out-dir> [alpine-version] [boot-MiB]
#       defaults: 3.24.4, 2048
#   SSH_KEYS=~/.ssh/id_ed25519.pub ./build-sdcard-image.sh ...
#       bakes those public keys into the card for root's SSH login
#   SSH_ROOT_PASSWORD=0 ./build-sdcard-image.sh ...
#       root SSH login by key only (default 1: root's password also works)
#
# Needs Docker and internet on the build machine. Output:
#   <out-dir>/rov-alpine-rpi-<ver>.img.xz  (+ .sha256)
set -eu

OUT=${1:?usage: $0 <out-dir> [alpine-version] [boot-MiB]}
VER=${2:-3.24.4}
BOOT_MIB=${3:-2048}
HERE=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd)

TAR=alpine-rpi-$VER-aarch64.tar.gz
URL=https://dl-cdn.alpinelinux.org/alpine/v${VER%.*}/releases/aarch64/$TAR
IMG=rov-alpine-rpi-$VER.img
sha() { shasum -a 256 "$1" 2>/dev/null || sha256sum "$1"; }

# --- 1. official Alpine tarball, checksum-verified ------------------------
if [ ! -f "$OUT/$TAR" ]; then
	echo "Downloading $URL"
	curl -fL --progress-bar -o "$OUT/$TAR.part" "$URL"
	mv "$OUT/$TAR.part" "$OUT/$TAR"
fi
WANT=$(curl -fsSL "$URL.sha256" | cut -d' ' -f1)
GOT=$(sha "$OUT/$TAR" | cut -d' ' -f1)
[ -n "$WANT" ] && [ "$WANT" = "$GOT" ] || { echo "SHA256 mismatch for $TAR"; exit 1; }
echo "$TAR sha256 OK"

# --- 2. stage the boot partition contents ---------------------------------
STAGE=$OUT/stage
rm -rf "$STAGE"; mkdir -p "$STAGE"
tar -xzf "$OUT/$TAR" -C "$STAGE"
"$HERE/build-sdcard-bundle.sh" "$STAGE/rov-usb" "$STAGE"
cat > "$STAGE/usercfg.txt" <<'EOF'
# ROV PCIe USB hub: enable the Raspberry Pi 5 external PCIe (FFC) connector.
# (config.txt is overwritten on Alpine upgrades; usercfg.txt is not.)
[pi5]
dtparam=pciex1
[all]
EOF
# PCIe ASPM off: guards against the known Pi 5 + uPD720201 hang on
# low-power (L1/CLKREQ#) transitions. cmdline.txt is a single line, and
# like config.txt it is replaced by Alpine boot-file upgrades: re-add it.
if ! grep -q pcie_aspm= "$STAGE/cmdline.txt"; then
	printf '%s pcie_aspm=off\n' "$(cat "$STAGE/cmdline.txt")" > "$STAGE/cmdline.txt.new"
	mv "$STAGE/cmdline.txt.new" "$STAGE/cmdline.txt"
fi
cat "$STAGE/cmdline.txt"
du -sh "$STAGE"

# --- 3. build the image: MBR, p1 = FAT32 'PIBOOT', no loop devices --------
docker run --rm -v "$OUT:/o" alpine:3.24 sh -ec "
	apk add -q dosfstools mtools sfdisk xz diffutils >/dev/null
	export MTOOLS_SKIP_CHECK=1
	cd /o
	rm -f $IMG $IMG.xz
	truncate -s \$(( ($BOOT_MIB + 1) * 1024 * 1024 )) $IMG
	echo 'start=2048, type=c, bootable' | sfdisk -q $IMG
	mkfs.vfat -F 32 -n PIBOOT --offset 2048 $IMG \$(( $BOOT_MIB * 1024 )) >/dev/null
	cd stage
	mcopy -s -m -i ../$IMG@@1M \$(ls -A) ::/
	cd ..
	# read everything back out of the image and compare with the stage
	rm -rf /tmp/check; mkdir /tmp/check
	mcopy -s -m -n -i $IMG@@1M '::/*' '::/.alpine-release' /tmp/check/
	diff -r stage /tmp/check && echo 'image contents verified'
	sfdisk -l $IMG | tail -2
	xz -T0 -6 -f $IMG
"
(cd "$OUT" && sha "$IMG.xz" > "$IMG.xz.sha256" && cat "$IMG.xz.sha256")
ls -lh "$OUT/$IMG.xz"
