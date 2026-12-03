#!/bin/sh
# Offline install of the uPD720201 bring-up/diagnostic tools on a stock
# Alpine (diskless, Raspberry Pi) image. Run as root from the rov-usb folder
# on the boot card, normally:
#
#   sh /media/mmcblk0p1/rov-usb/install-alpine.sh
#
# Adds the card's signed local package repo (rov-usb/apks) + its public key,
# installs the packages in packages.txt (pciutils, usbutils, hwdata,
# v4l-utils, GStreamer, openssh) without touching the network, enables and
# starts sshd (root login with keys from rov-usb/authorized_keys and, if the
# kit was built with SSH_ROOT_PASSWORD=1, root's password), installs and
# starts the rov-usb-watchdog service (recovers a crashed uPD720201),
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
# /usr/lib is outside /etc, so tell lbu to save it (~0.5 MB in the apkovl).
if [ ! -s /etc/udev/hwdb.bin ] && [ -f "$HERE/hwdb/usb-hwdb.bin.gz" ]; then
	mkdir -p /usr/lib/udev
	gunzip -c "$HERE/hwdb/usb-hwdb.bin.gz" > /usr/lib/udev/hwdb.bin
	lbu include /usr/lib/udev/hwdb.bin
fi

# SSH server. OpenSSH's default lets root in by key only; the kit's
# sshd_config.d/root-password.conf (SSH_ROOT_PASSWORD=1) allows its password.
# Host keys are generated in /etc/ssh on first start, so lbu saves them.
if [ -s "$HERE/authorized_keys" ]; then
	mkdir -p /root/.ssh
	chmod 700 /root/.ssh
	touch /root/.ssh/authorized_keys
	cat /root/.ssh/authorized_keys "$HERE/authorized_keys" |
		awk 'NF && !seen[$0]++' > /root/.ssh/authorized_keys.new
	mv /root/.ssh/authorized_keys.new /root/.ssh/authorized_keys
	chmod 600 /root/.ssh/authorized_keys
	lbu include /root/.ssh
fi
if command -v sshd >/dev/null; then
	if [ -d "$HERE/sshd_config.d" ]; then
		mkdir -p /etc/ssh/sshd_config.d
		cp "$HERE"/sshd_config.d/*.conf /etc/ssh/sshd_config.d/
	fi
	rc-update add sshd default >/dev/null
	rc-service sshd restart   # (re)start so the settings above apply
fi

# Controller watchdog: PCI remove + rescan if the kernel declares the
# uPD720201 dead (PCIe errors), then restarts rov-stream. lbu saves only
# symlinks in /etc/init.d (apk's "@etc/init.d"), so include the script itself.
install -m 755 "$HERE/rov-usb-watchdog.initd" /etc/init.d/rov-usb-watchdog
lbu include /etc/init.d/rov-usb-watchdog
[ "$HERE" = /media/mmcblk0p1/rov-usb ] ||
	echo "ROV_USB_DIR=$HERE" > /etc/conf.d/rov-usb-watchdog
rc-update add rov-usb-watchdog default >/dev/null
rc-service rov-usb-watchdog restart

modprobe xhci-pci-renesas 2>/dev/null || true

echo
echo "Installed: $PKGS"
echo "Loader:    $HERE/bin/$(uname -m)/upd72020x-load"
echo "Status:    sh $HERE/upd-status.sh"
echo "Watchdog:  rov-usb-watchdog service (log /var/log/rov-usb-watchdog.log)"
NKEYS=$(grep -c . /root/.ssh/authorized_keys 2>/dev/null || true)
if [ -f /etc/ssh/sshd_config.d/root-password.conf ]; then
	ROOTPW=$(awk -F: '$1 == "root" { print $2 }' /etc/shadow)
	case $ROOTPW in
	""|"*"|"!"*) PW="no root password yet: run passwd" ;;
	*) PW="root password" ;;
	esac
	echo "SSH:       sshd running; root login with ${NKEYS:-0} key(s) or $PW"
elif [ "${NKEYS:-0}" -gt 0 ]; then
	echo "SSH:       sshd running; root login with $NKEYS key(s)"
else
	echo "SSH:       sshd running, but no keys in /root/.ssh/authorized_keys yet"
fi
echo "(Diskless Alpine runs from RAM: 'lbu commit mmcblk0p1' saves all of"
echo " this to the card, including the lsusb name database.)"
