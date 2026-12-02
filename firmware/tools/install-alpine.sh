#!/bin/sh
# Offline install of the uPD720201 bring-up/diagnostic tools on a stock
# Alpine (diskless, Raspberry Pi) image. Run as root from the rov-usb folder
# on the boot card, normally:
#
#   sh /media/mmcblk0p1/rov-usb/install-alpine.sh
#
# Adds the card's signed local package repo (rov-usb/apks) + its public key,
# installs the packages in packages.txt (pciutils, usbutils, hwdata,
# v4l-utils, GStreamer) without touching the network,
# and loads the Renesas xHCI driver module.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
ARCH=$(apk --print-arch)
PKGS=$(cat "$HERE/packages.txt" 2>/dev/null || echo pciutils usbutils hwdata-pci hwdata-usb v4l-utils)

[ "$(id -u)" -eq 0 ] || { echo "run as root"; exit 1; }
[ -f "$HERE/apks/$ARCH/APKINDEX.tar.gz" ] || {
	echo "no offline packages for $ARCH in $HERE/apks"; exit 1; }

for k in "$HERE"/keys/*.rsa.pub; do
	cp "$k" /etc/apk/keys/
done

grep -qxF "$HERE/apks" /etc/apk/repositories 2>/dev/null ||
	echo "$HERE/apks" >> /etc/apk/repositories

apk add --no-network $PKGS

# Vendor/product names for lsusb (Alpine's mdev setup has no udev hwdb).
# /usr/lib is not saved by lbu, so this stays out of the apkovl.
if [ ! -s /etc/udev/hwdb.bin ] && [ -f "$HERE/hwdb/usb-hwdb.bin.gz" ]; then
	mkdir -p /usr/lib/udev
	gunzip -c "$HERE/hwdb/usb-hwdb.bin.gz" > /usr/lib/udev/hwdb.bin
fi

modprobe xhci-pci-renesas 2>/dev/null || true

echo
echo "Installed: $PKGS"
echo "Loader:    $HERE/bin/$(uname -m)/upd72020x-load"
echo "Status:    sh $HERE/upd-status.sh"
echo "(Diskless Alpine runs from RAM: re-run this after a reboot, or"
echo " 'lbu commit mmcblk0p1' to persist the repo/key/package list.)"
