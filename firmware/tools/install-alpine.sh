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
# enables time sync (ntpd, needs internet), brings up the Pi Shield's CAN
# bus at boot (rov-can),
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

# Time sync: the Pi has no battery-backed clock, so it boots with the last
# saved time and drifts. busybox ntpd (pool.ntp.org, /etc/conf.d/ntpd) keeps
# it right whenever there is internet; offline it changes nothing.
if [ -x /etc/init.d/ntpd ]; then
	rc-update add ntpd default >/dev/null
	rc-service ntpd start >/dev/null 2>&1 || true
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

# uvcvideo with the bandwidth-cap patch (tools/uvc-bwcap), until the board
# has a USB controller per camera pair. Only if the kit has a module built for
# this kernel; otherwise the stock driver stays. Settings: /etc/conf.d/rov-uvc.
if [ -d "$HERE/kmod" ]; then
	install -m 755 "$HERE/rov-uvc.initd" /etc/init.d/rov-uvc
	lbu include /etc/init.d/rov-uvc
	if [ ! -f /etc/conf.d/rov-uvc ]; then
		cat > /etc/conf.d/rov-uvc <<'CONF'
# uvcvideo bandwidth caps, bytes per 125 us USB microframe (0 = as the camera
# requests). exploreHD H.264 runs a full 30 fps at 800 (it asks for 1600).
UVC_BANDWIDTH_CAP_H264=800
UVC_BANDWIDTH_CAP=0
CONF
		[ "$HERE" = /media/mmcblk0p1/rov-usb ] || echo "ROV_USB_DIR=$HERE" >> /etc/conf.d/rov-uvc
	fi
	rc-update add rov-uvc default >/dev/null
	if [ ! -f "$HERE/kmod/$(uname -r)/uvcvideo.ko" ]; then
		echo "rov-uvc: no patched uvcvideo for kernel $(uname -r) in the kit (stock driver stays)"
	elif rc-service -q rov-stream status 2>/dev/null; then
		echo "rov-uvc: loads at next boot (or: rc-service rov-stream stop; rc-service rov-uvc start; rc-service rov-stream start)"
	else
		rc-service rov-uvc start
	fi
fi

# Pi Shield CAN bus: brings can0 up at 500 kbit/s at boot (rov-can). Without
# the Shield there is no can0 and the service just says so.
if [ -f "$HERE/rov-can.initd" ]; then
	install -m 755 "$HERE/rov-can.initd" /etc/init.d/rov-can
	lbu include /etc/init.d/rov-can
	rc-update add rov-can default >/dev/null
	rc-service rov-can restart || true
fi

modprobe xhci-pci-renesas 2>/dev/null || true

# bigclock: large date and time in the middle of the terminal. /usr/local is
# outside /etc, so lbu needs to be told to save the command.
if [ -f "$HERE/bigclock.py" ]; then
	mkdir -p /usr/local/bin
	printf '#!/bin/sh\nexec python3 %s/bigclock.py "$@"\n' "$HERE" > /usr/local/bin/bigclock
	chmod 755 /usr/local/bin/bigclock
	lbu include /usr/local/bin/bigclock
fi

echo
echo "Installed: $PKGS"
echo "Loader:    $HERE/bin/$(uname -m)/upd72020x-load"
echo "Status:    sh $HERE/upd-status.sh"
echo "Watchdog:  rov-usb-watchdog service (log /var/log/rov-usb-watchdog.log)"
[ -x /etc/init.d/ntpd ] && echo "Time:      ntpd enabled (pool.ntp.org; needs internet)"
[ -d "$HERE/kmod" ] && echo "uvcvideo:  rov-uvc service, bandwidth caps in /etc/conf.d/rov-uvc"
[ -f /etc/init.d/rov-can ] && echo "CAN:       rov-can service brings can0 up at 500 kbit/s (Pi Shield)"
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
