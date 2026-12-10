#!/bin/sh
# Build the offline "rov-usb" bundle that goes on the Alpine Pi boot card.
# Needs Docker (with linux/arm64 + linux/amd64 support) and network access
# on the build machine; the result needs no network on the target.
#
#   ./build-sdcard-bundle.sh <out-dir> [<card-root>]
#
#   <out-dir>    created/overwritten; copy it to the card as /rov-usb
#   <card-root>  optional mounted boot card (e.g. /Volumes/PIBOOT) or an
#                extracted alpine-rpi tarball. Its Alpine version is used, and
#                packages it already ships in apks/<arch> are not duplicated.
#
#   PKGS=...     env override of the Alpine package list. The default includes
#                GStreamer (~140 MB), which needs the 2 GB boot partition made
#                by build-sdcard-image.sh. For a stock 128 MB card use
#                PKGS='pciutils usbutils hwdata-pci hwdata-usb v4l-utils openssh'
#   SSH_KEYS=... optional authorized_keys file (public keys) to put in the
#                bundle; install-alpine.sh installs it for root's SSH login.
#   SSH_ROOT_PASSWORD=1 (default) lets root log in over SSH with its password
#                (once one is set with passwd); 0 keeps OpenSSH's key-only
#                default for root.
#
# Contents of the bundle:
#   K2026090.mem                 firmware v2.0.2.6
#   bin/{aarch64,x86_64}/upd72020x-load   static (musl) loader, runs on Alpine
#                                and Ubuntu; patched for PCI domains (-D)
#   src/                         patched loader source + patch
#   apks/aarch64/                signed local Alpine repo: pciutils, usbutils,
#                                hwdata-pci/usb, v4l-utils, GStreamer, RTSP server
#                                (gst-rtsp-server + Python bindings), go2rtc
#                                (browser viewer), cyme, vcgencmd, iperf3, fio,
#                                htop/btop, stress-ng, openssh, dmesg, curl
#                                (util-linux: -w/--follow, -T) + deps
#                                (packages the card already has, e.g. openssh,
#                                are dropped and come from its boot repo)
#   packages.txt                 what install-alpine.sh installs
#   keys/*.rsa.pub               public key for that repo
#   hwdb/usb-hwdb.bin.gz         udev USB name database (lsusb names on Alpine)
#   install-alpine.sh, upd-status.sh, rov-check.py, rov-stream.py (+ .initd),
#   rov-usb-watchdog.py (+ .initd), setup-data.sh, setup-rov.sh (runs all setup steps),
#   rov-firstboot.sh (+ .initd)  unattended first boot from rov.conf
#   bigclock.py                  large date/time clock for the terminal (bigclock)
#   rov-uvc.initd                loads kmod/<kernel>/uvcvideo.ko (bandwidth-cap
#                                patch, built by build-sdcard-image.sh)
#   rov-can.initd                brings up can0 (Pi Shield CAN) at 500 kbit/s
#   authorized_keys              only if SSH_KEYS was given
#   sshd_config.d/*.conf         sshd settings install-alpine.sh copies to
#                                /etc/ssh/sshd_config.d (SSH_ROOT_PASSWORD)
#   SHA256SUMS
set -eu

OUT=${1:?usage: $0 <out-dir> [<card-root>]}
CARD=${2:-}
SSH_KEYS=${SSH_KEYS:-}
[ -z "$SSH_KEYS" ] || [ -s "$SSH_KEYS" ] || { echo "SSH_KEYS: $SSH_KEYS is empty or missing"; exit 1; }
SSH_ROOT_PASSWORD=${SSH_ROOT_PASSWORD:-1}
case $SSH_ROOT_PASSWORD in 0|1) ;; *) echo "SSH_ROOT_PASSWORD must be 0 or 1"; exit 1;; esac
HERE=$(cd "$(dirname "$0")" && pwd)
FW="$HERE/../K2026090.mem"
FW_SHA=177560c224c73d040836b17082348036430ecf59e8a32d7736ce2b80b2634f97
LOADER_REPO=https://github.com/markusj/upd72020x-load
LOADER_REV=08c72d3   # "Add undocumented MX25L3233F" (SST25VF512A already in table)
PKGS=${PKGS:-"pciutils usbutils hwdata-pci hwdata-usb v4l-utils
	gstreamer-tools gst-plugins-base gst-plugins-good gst-plugins-bad gst-plugins-ugly
	gst-rtsp-server python3 py3-gobject3 py3-gst go2rtc
	cyme raspberrypi-utils-vcgencmd iperf3 fio htop btop stress-ng openssh dmesg curl
	iproute2 can-utils raspberrypi-utils-pinctrl"}
PKGS=$(echo $PKGS)   # flatten newlines

ALPINE=3.24
if [ -n "$CARD" ] && [ -f "$CARD/.alpine-release" ]; then
	ALPINE=$(sed -E 's/^alpine-[a-z0-9]+-([0-9]+\.[0-9]+).*/\1/' "$CARD/.alpine-release")
fi
echo "Alpine $ALPINE"

sha() { shasum -a 256 "$1" 2>/dev/null || sha256sum "$1"; }
[ "$(sha "$FW" | cut -d' ' -f1)" = "$FW_SHA" ] || { echo "firmware hash mismatch"; exit 1; }

rm -rf "$OUT"
mkdir -p "$OUT"/bin "$OUT"/src "$OUT"/apks/aarch64 "$OUT"/keys
OUT=$(cd "$OUT" && pwd)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

# --- loader: fetch, patch, build static for both arches -------------------
git clone -q "$LOADER_REPO" "$WORK/upd72020x-load"
git -C "$WORK/upd72020x-load" checkout -q "$LOADER_REV"
patch -s -d "$WORK/upd72020x-load" -p1 < "$HERE/upd72020x-load-pci-domain.patch"
cp "$WORK/upd72020x-load/upd72020x-load.c" "$HERE/upd72020x-load-pci-domain.patch" "$OUT/src/"

for A in aarch64:linux/arm64 x86_64:linux/amd64; do
	arch=${A%%:*}; plat=${A#*:}
	mkdir -p "$OUT/bin/$arch"
	docker run --rm --platform "$plat" -v "$WORK/upd72020x-load:/s:ro" -v "$OUT/bin/$arch:/o" \
		"alpine:$ALPINE" sh -ec '
		apk add -q build-base >/dev/null
		gcc -O2 -static -s -o /o/upd72020x-load /s/upd72020x-load.c
		/o/upd72020x-load 2>&1 | head -n 2'
done

# --- Alpine packages: fetch, drop ones the card already has, index, sign --
if [ -n "$CARD" ] && [ -d "$CARD/apks/aarch64" ]; then
	ls "$CARD/apks/aarch64" > "$WORK/card-apks.txt"
else
	: > "$WORK/card-apks.txt"
fi
docker run --rm --platform linux/arm64 -v "$OUT:/o" -v "$WORK:/w" "alpine:$ALPINE" sh -ec "
	apk add -q abuild >/dev/null
	cd /o/apks/aarch64
	apk fetch -q --recursive $PKGS
	for f in *.apk; do
		if grep -qxF \"\$f\" /w/card-apks.txt; then rm \"\$f\"; fi
	done
	export PACKAGER='rov-usb <rov-usb@localhost>'
	abuild-keygen -a -n -q >/dev/null 2>&1 || abuild-keygen -a -n
	key=\$(ls ~/.abuild/*.rsa | head -n 1)
	# noarch packages (hwdata-*) must be indexed as aarch64, else apk looks
	# for them in apks/noarch/. musl/libusb come from the card's boot repo.
	apk index -q --no-warnings --rewrite-arch aarch64 -o APKINDEX.tar.gz *.apk
	abuild-sign -q -k \"\$key\" APKINDEX.tar.gz
	cp \"\$key.pub\" /o/keys/

	# USB-only udev hwdb so lsusb shows vendor/product names. Alpine uses
	# mdev, so there is no hwdb.bin; this one is ~6 MB raw, ~0.4 MB gzipped.
	apk add -q eudev eudev-hwids >/dev/null
	mkdir -p /tmp/r/etc/udev/hwdb.d /o/hwdb
	cp /usr/lib/udev/hwdb.d/20-usb-vendor-model.hwdb \
	   /usr/lib/udev/hwdb.d/20-usb-classes.hwdb /tmp/r/etc/udev/hwdb.d/
	udevadm hwdb --update --root /tmp/r
	gzip -9c /tmp/r/etc/udev/hwdb.bin > /o/hwdb/usb-hwdb.bin.gz

	chown -R $(id -u):$(id -g) /o
"

# --- docs, scripts, firmware ---------------------------------------------
cp "$FW" "$OUT/"
cp "$HERE/install-alpine.sh" "$HERE/upd-status.sh" "$HERE/rov-check.py" \
   "$HERE/rov-stream.py" "$HERE/rov-stream.initd" \
   "$HERE/rov-usb-watchdog.py" "$HERE/rov-usb-watchdog.initd" \
   "$HERE/setup-data.sh" "$HERE/setup-rov.sh" \
   "$HERE/rov-firstboot.sh" "$HERE/rov-firstboot.initd" "$HERE/rov-uvc.initd" \
   "$HERE/rov-can.initd" \
   "$HERE/bigclock.py" "$OUT/"
[ -z "$SSH_KEYS" ] || cp "$SSH_KEYS" "$OUT/authorized_keys"
if [ "$SSH_ROOT_PASSWORD" = 1 ]; then
	mkdir -p "$OUT/sshd_config.d"
	cat > "$OUT/sshd_config.d/root-password.conf" <<'EOF'
# ROV: root may log in over SSH with its password (set it with passwd;
# an empty password is still refused). Keys keep working too.
# Built with SSH_ROOT_PASSWORD=1; delete this file for key-only root login.
PermitRootLogin yes
EOF
fi
echo "$PKGS" > "$OUT/packages.txt"
cat > "$OUT/README.txt" <<EOF
Offline bring-up kit for the ROV PCIe USB hub (uPD720201 + SPI flash).
Procedures: firmware/fw.md (provisioning) and firmware/sw.md (software) in the
ROV_PCIe_USB_HUB repo.

First boot (image):           sets itself up from ../rov.conf (rov-firstboot.sh);
                              log in ../rov-firstboot.log
Alpine, everything (as root): sh /media/mmcblk0p1/rov-usb/setup-rov.sh
                              (asks before each step; --list, --yes, --only, --skip)
Alpine, packages only:        sh /media/mmcblk0p1/rov-usb/install-alpine.sh
Ubuntu (sudo -i first):       copy this folder over, then use
                              bin/\$(uname -m)/upd72020x-load
Status/verify (both):         sh upd-status.sh   (controller only)
Health check (Alpine):        python3 rov-check.py [--watch] [--serve 8080]
Camera server (Alpine):       python3 rov-stream.py  -> http://<pi>:1984/ (browser),
                              rtsp://<pi>:8554/cam0  (see sw.md)
Data partition (Alpine):      sh setup-data.sh                  (see sw.md)
Controller watchdog (Alpine): rov-usb-watchdog service, enabled by install-alpine.sh;
                              python3 rov-usb-watchdog.py --recover  (manual)
SSH (Alpine):                 sshd is enabled by install-alpine.sh; root logs in
                              with keys from rov-usb/authorized_keys$( [ "$SSH_ROOT_PASSWORD" = 1 ] && printf '%s' ' or its password' )
                              (see sw.md)

Firmware K2026090.mem v2.0.2.6
  SHA256 $FW_SHA
Loader: $LOADER_REPO @ $LOADER_REV + src/upd72020x-load-pci-domain.patch
Alpine packages: $PKGS (Alpine $ALPINE aarch64)
EOF
(cd "$OUT" && find . -type f ! -name SHA256SUMS | sort | sed 's#^\./##' |
	while read -r f; do sha "$f"; done > SHA256SUMS)

du -sh "$OUT"
