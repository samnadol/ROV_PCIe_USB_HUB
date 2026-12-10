#!/bin/sh
# Build a flashable SD-card image: stock Alpine for Raspberry Pi (aarch64)
# + the offline rov-usb kit + usercfg.txt (Pi 5 PCIe on, USB current, CAN) + pcie_aspm=off in
# cmdline.txt, on a 2 GB FAT32
# boot partition. Flash it with Raspberry Pi Imager ("Use custom") or
# balenaEtcher; the rest of the card is left free for setup-data.sh.
#
# The card sets itself up on its first boot (FIRSTBOOT=1, the default): a
# starter overlay (rov.apkovl.tar.gz: DHCP, sshd, the rov-firstboot service)
# runs setup-rov.sh unattended with the values in rov.conf, which can be
# edited on any computer after flashing, then saves with lbu commit.
#
#   ./build-sdcard-image.sh <out-dir> [alpine-version] [boot-MiB]
#       defaults: 3.24.4, 2048
#   SSH_KEYS=~/.ssh/id_ed25519.pub ./build-sdcard-image.sh ...
#       bakes those public keys into the card for root's SSH login
#   ROOT_PASSWORD=... (hashed at build time) or ROOT_PASSWORD_HASH='$6$...'
#       root password, written as a hash to rov.conf for the first boot
#   SSH_ROOT_PASSWORD=0 ./build-sdcard-image.sh ...
#       root SSH login by key only (default 1: root's password also works)
#   ROV_HOSTNAME (rov), ROV_IP (dhcp, or ADDR/PREFIX), ROV_GATEWAY,
#   ROV_STREAM_ARGS (e.g. "--h264"), ROV_SKIP (setup-rov.sh steps)
#       first-boot defaults written to rov.conf
#   FIRSTBOOT=0
#       no starter overlay or rov.conf: set up by hand with setup-rov.sh
#   UVC_BWCAP=0
#       skip building uvcvideo with the bandwidth-cap patch (tools/uvc-bwcap;
#       first build ~10 min, cached in the Docker volume rov-kbuild)
#
# Needs Docker and internet on the build machine. Output:
#   <out-dir>/rov-alpine-rpi-<ver>.img.xz  (+ .sha256)
set -eu

OUT=${1:?usage: $0 <out-dir> [alpine-version] [boot-MiB]}
VER=${2:-3.24.4}
BOOT_MIB=${3:-2048}
HERE=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd)

FIRSTBOOT=${FIRSTBOOT:-1}
ROV_HOSTNAME=${ROV_HOSTNAME:-rov}
ROV_IP=${ROV_IP:-dhcp}
ROV_GATEWAY=${ROV_GATEWAY:-}
ROV_STREAM_ARGS=${ROV_STREAM_ARGS:-}
ROV_SKIP=${ROV_SKIP:-}
ROOT_PASSWORD=${ROOT_PASSWORD:-}
ROOT_PASSWORD_HASH=${ROOT_PASSWORD_HASH:-}
case $FIRSTBOOT in 0|1) ;; *) echo "FIRSTBOOT must be 0 or 1"; exit 1;; esac
echo "$ROV_HOSTNAME" | grep -qE '^[A-Za-z0-9][A-Za-z0-9-]{0,62}$' || { echo "bad ROV_HOSTNAME"; exit 1; }
[ "$ROV_IP" = dhcp ] || echo "$ROV_IP" | grep -qE '^([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}$' ||
	{ echo "ROV_IP must be dhcp or ADDR/PREFIX"; exit 1; }
[ -z "$ROV_GATEWAY" ] || echo "$ROV_GATEWAY" | grep -qE '^([0-9]{1,3}\.){3}[0-9]{1,3}$' ||
	{ echo "bad ROV_GATEWAY"; exit 1; }
case $ROV_STREAM_ARGS$ROV_SKIP in *\'*) echo "no single quotes in ROV_STREAM_ARGS/ROV_SKIP"; exit 1;; esac
case $ROOT_PASSWORD_HASH in ""|'$'*'$'*) ;; *) echo "ROOT_PASSWORD_HASH must be a crypt hash (\$6\$...)"; exit 1;; esac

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
# Powered through the GPIO header 5 V pins, not USB-C: without this the
# firmware limits the USB ports to 600 mA.
usb_max_current_enable=1
[all]
# Pi Shield MCP2518FD CAN controller on SPI1 (CE0 GPIO18, MISO 19, MOSI 20,
# SCLK 21), INT on GPIO25, 40 MHz oscillator. spi1-1cs sets up the SPI1 pins
# and chip select; mcp251xfd then replaces its spidev with the CAN chip.
# Without the Shield the driver just fails to probe (no can0).
dtoverlay=spi1-1cs
dtoverlay=mcp251xfd,spi1-0,oscillator=40000000,interrupt=25
EOF
# PCIe ASPM off: guards against the known Pi 5 + uPD720201 hang on
# low-power (L1/CLKREQ#) transitions. cmdline.txt is a single line, and
# like config.txt it is replaced by Alpine boot-file upgrades: re-add it.
if ! grep -q pcie_aspm= "$STAGE/cmdline.txt"; then
	printf '%s pcie_aspm=off\n' "$(cat "$STAGE/cmdline.txt")" > "$STAGE/cmdline.txt.new"
	mv "$STAGE/cmdline.txt.new" "$STAGE/cmdline.txt"
fi
cat "$STAGE/cmdline.txt"

# uvcvideo with the bandwidth-cap patch, for exactly this image's kernel
if [ "${UVC_BWCAP:-1}" = 1 ]; then
	"$HERE/uvc-bwcap/build.sh" "$STAGE" "$STAGE/rov-usb/kmod"
	(cd "$STAGE/rov-usb" && for f in kmod/*/uvcvideo.ko; do sha "$f"; done >> SHA256SUMS)
fi

# --- 2b. first boot: rov.conf + starter overlay ----------------------------
if [ "$FIRSTBOOT" = 1 ]; then
	if [ -n "$ROOT_PASSWORD" ]; then
		# hashed in a container (stock macOS openssl is LibreSSL, which may
		# lack -6); the password goes in through the environment, not argv
		ROOT_PASSWORD_HASH=$(ROOT_PASSWORD=$ROOT_PASSWORD docker run --rm -e ROOT_PASSWORD alpine:3.24 sh -ec '
			apk add -q openssl >/dev/null; printf %s "$ROOT_PASSWORD" | openssl passwd -6 -stdin')
	fi
	cat > "$STAGE/rov.conf" <<EOF
# ROV first-boot settings. Edit them on any computer after flashing (this is
# the card's PIBOOT partition), before the Pi's first boot. They are applied
# once, by rov-usb/rov-firstboot.sh, which logs to rov-firstboot.log here.
# To apply edits on a card that has already booted, run on the Pi:
#   sh /media/mmcblk0p1/rov-usb/rov-firstboot.sh
# Keep the single quotes.

# Hostname (sent with DHCP requests; also names the saved overlay file)
ROV_HOSTNAME='$ROV_HOSTNAME'

# eth0: dhcp, or a static ADDR/PREFIX such as 192.168.2.2/24 (ROV convention)
ROV_IP='$ROV_IP'
# Gateway for a static address (usually the topside, e.g. 192.168.2.1);
# empty for none
ROV_GATEWAY='$ROV_GATEWAY'

# rov-stream.py options, e.g. '--h264' (H.264 from every camera; MJPEG
# cameras are transcoded on the CPU) or '--size 1920x1080 --fps 30'
ROV_STREAM_ARGS='$ROV_STREAM_ARGS'

# Root password as a SHA-512 crypt hash, used for the console and SSH.
# Make one with:  openssl passwd -6      (OpenSSL 3: Linux, Homebrew)
#   or:  docker run --rm -it alpine sh -c 'apk add -q openssl; openssl passwd -6'
# Empty: no password (console login without one; SSH by key only).
ROV_ROOT_PASSWORD_HASH='$ROOT_PASSWORD_HASH'

# setup-rov.sh steps to skip, e.g. 'data' (see setup-rov.sh --list)
ROV_SKIP='$ROV_SKIP'
EOF

	# Alpine loads <name>.apkovl.tar.gz from the card instead of its stock
	# first boot. etc/.default_boot_services makes it add the stock boot
	# services anyway (devfs, mdev, modules, hostname, syslog, ...).
	OVL=$OUT/ovl; rm -rf "$OVL"; mkdir -p "$OVL"
	cp "$HERE/rov-firstboot.initd" "$OVL/rov-firstboot"
	cp "$STAGE"/rov-usb/keys/*.rsa.pub "$OVL/"
	[ ! -d "$STAGE/rov-usb/sshd_config.d" ] || cp "$STAGE"/rov-usb/sshd_config.d/*.conf "$OVL/"
	[ ! -s "$STAGE/rov-usb/authorized_keys" ] || cp "$STAGE/rov-usb/authorized_keys" "$OVL/authorized_keys"
	docker run --rm -v "$OVL:/in:ro" -v "$STAGE:/stage" alpine:3.24 sh -ec "
		R=/tmp/r; mkdir -p \$R; cd \$R
		mkdir -p etc/runlevels/boot etc/runlevels/default etc/init.d etc/network \
			etc/apk/keys etc/apk/protected_paths.d etc/ssh/sshd_config.d
		: > etc/.default_boot_services
		echo '$ROV_HOSTNAME' > etc/hostname
		# byte-identical to setup-rov.sh's DHCP config
		printf 'auto lo\niface lo inet loopback\n\nauto eth0\niface eth0 inet dhcp\n' > etc/network/interfaces
		ln -s /etc/init.d/networking etc/runlevels/boot/networking
		ln -s /etc/init.d/sshd etc/runlevels/default/sshd
		ln -s /etc/init.d/rov-firstboot etc/runlevels/default/rov-firstboot
		install -m 755 /in/rov-firstboot etc/init.d/rov-firstboot
		printf 'alpine-base\nopenssh\n' > etc/apk/world
		printf '/media/mmcblk0p1/apks\n/media/mmcblk0p1/rov-usb/apks\n' > etc/apk/repositories
		cp /in/*.rsa.pub etc/apk/keys/
		for f in /in/*.conf; do [ -f \"\$f\" ] && cp \"\$f\" etc/ssh/sshd_config.d/; done
		if [ -f /in/authorized_keys ]; then
			install -d -m 700 root/.ssh
			install -m 600 /in/authorized_keys root/.ssh/authorized_keys
			echo +root/.ssh > etc/apk/protected_paths.d/lbu.list
		fi
		rmdir etc/ssh/sshd_config.d 2>/dev/null || true
		tar -czf /stage/$ROV_HOSTNAME.apkovl.tar.gz --numeric-owner etc \$(ls -d root 2>/dev/null)
		tar -tvzf /stage/$ROV_HOSTNAME.apkovl.tar.gz
	"
	rm -rf "$OVL"
	if [ ! -s "$STAGE/rov-usb/authorized_keys" ] && [ -z "$ROOT_PASSWORD_HASH" ]; then
		echo "WARNING: no SSH_KEYS and no root password: SSH login is impossible until"
		echo "         ROV_ROOT_PASSWORD_HASH is set in rov.conf (or a console is used)"
	elif [ -n "$ROOT_PASSWORD_HASH" ] && [ "${SSH_ROOT_PASSWORD:-1}" = 0 ]; then
		echo "note: root password set, but SSH_ROOT_PASSWORD=0 keeps SSH key-only"
	fi
fi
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
