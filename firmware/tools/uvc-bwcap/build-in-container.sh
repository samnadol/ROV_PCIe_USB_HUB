#!/bin/sh
# Runs in alpine:<ver> (linux/arm64). Env: KREL (e.g. 6.18.60-0-rpi). Mounts:
# /src (cache volume), /boot-tree (the image's boot/), /tools, /out.
set -eu
apk add -q build-base bc flex bison perl openssl-dev elfutils-dev linux-headers xz \
	python3 curl patch squashfs-tools >/dev/null
KVER=${KREL%%-*}                       # 6.18.60
BASE=$(echo "$KVER" | cut -d. -f1-2)   # 6.18
REL=$(echo "$KREL" | cut -d- -f2)      # 0 (Alpine pkgrel)
FLAVOR=${KREL##*-}                     # rpi
CDN=https://cdn.kernel.org/pub/linux/kernel/v${KVER%%.*}.x
S=/src/linux-$KREL

# --- kernel tree exactly as Alpine's linux-rpi APKBUILD prepares it (cached) ---
if [ ! -f "$S/.prepared" ]; then
	cd /src
	[ -f linux-$BASE.tar.xz ] || curl -fsSL -o linux-$BASE.tar.xz $CDN/linux-$BASE.tar.xz
	[ "$KVER" = "$BASE" ] || [ -f patch-$KVER.xz ] || curl -fsSL -o patch-$KVER.xz $CDN/patch-$KVER.xz
	[ -f rpi-$KVER-alpine.patch ] || curl -fsSL -o rpi-$KVER-alpine.patch \
		https://dev.alpinelinux.org/archive/rpi-patches/rpi-$KVER-alpine.patch
	rm -rf "$S"; mkdir -p "$S"; tar -xJf linux-$BASE.tar.xz -C "$S" --strip-components=1
	cd "$S"
	[ "$KVER" = "$BASE" ] || xzcat /src/patch-$KVER.xz | patch -s -p1
	patch -s -p1 < /src/rpi-$KVER-alpine.patch
	rm -f localversion*; echo "-$REL-$FLAVOR" > localversion-alpine
	cp /boot-tree/config-$KREL .config
	make -s olddefconfig
	make -s -j"$(nproc)" modules_prepare
	[ "$(cat include/config/kernel.release)" = "$KREL" ] ||
		{ echo "tree builds $(cat include/config/kernel.release), image has $KREL"; exit 1; }
	touch .prepared
fi

# --- stock module (and its dependencies) from the image's modloop ---
rm -rf /m /work; mkdir -p /work
unsquashfs -q -d /m /boot-tree/modloop-$FLAVOR >/dev/null
MD=$(find /m -type d -path "*/$KREL" | head -1)
STOCK=$(find "$MD" -name 'uvcvideo.ko*' | head -1)
[ -n "$STOCK" ] || { echo "no uvcvideo in the modloop for $KREL"; exit 1; }
python3 /tools/symvers.py "$STOCK" "$MD" /work/Module.symvers

# --- patch and build ---
cp -r "$S/drivers/media/usb/uvc" /work/uvc
python3 /tools/patch_uvc.py /work/uvc
make -s -C "$S" M=/work/uvc KBUILD_EXTRA_SYMBOLS=/work/Module.symvers modules 2>&1 |
	grep -v -e "Module.symvers is missing" -e "Modules may not have" -e "unresolved symbol errors" \
		-e "KBUILD_MODPOST_WARN" -e "if you want to proceed" || true
python3 /tools/symvers.py --check "$STOCK" /work/uvc/uvcvideo.ko
cp /work/uvc/uvcvideo.ko /out/uvcvideo.ko
