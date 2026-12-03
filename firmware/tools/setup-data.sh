#!/bin/sh
# Turn the SD card's unused space into an ext4 data partition mounted at
# /data (Alpine on the Pi, as root). Safe to re-run: it only creates the
# partition/filesystem if they don't exist yet, never touches partition 1.
#
#   sh setup-data.sh [disk]        (default /dev/mmcblk0)
set -eu

DISK=${1:-/dev/mmcblk0}
PART=${DISK}p2
LABEL=ROVDATA
MNT=/data

[ "$(id -u)" -eq 0 ] || { echo "run as root"; exit 1; }
[ -b "$DISK" ] || { echo "$DISK not found"; exit 1; }

# sfdisk, partx, mkfs.ext4 are on the stock card's boot repo
apk add --no-network -q sfdisk partx e2fsprogs

if [ ! -b "$PART" ]; then
	if sfdisk -d "$DISK" | grep -q "^${PART} "; then
		echo "$PART is in the partition table but has no device node"
	else
		echo "Creating $PART in the free space after partition 1 ..."
		# p1 is mounted, so don't ask the kernel to re-read the whole table;
		# add just the new partition with partx instead.
		echo ',,83' | sfdisk --append --no-reread "$DISK"
	fi
	partx -a "$DISK" 2>/dev/null || partx -u "$DISK"
	mdev -s 2>/dev/null || true
	i=0; while [ ! -b "$PART" ] && [ $i -lt 10 ]; do sleep 1; i=$((i+1)); done
	[ -b "$PART" ] || { echo "$PART did not appear; reboot and re-run"; exit 1; }
fi

if ! blkid "$PART" | grep -q 'TYPE="ext4"'; then
	echo "Formatting $PART as ext4 (label $LABEL) ..."
	mkfs.ext4 -q -L "$LABEL" "$PART"
fi

mkdir -p "$MNT"
grep -q "^LABEL=$LABEL " /etc/fstab ||
	echo "LABEL=$LABEL $MNT ext4 noatime,nofail 0 2" >> /etc/fstab
mountpoint -q "$MNT" || mount "$MNT"
# Diskless Alpine boots into a fresh RAM root with no $MNT directory, so
# the fstab mount would silently fail (nofail). Saving a file inside it in
# the apkovl recreates the directory before filesystems are mounted.
touch "$MNT/.keep"
lbu include "$MNT/.keep"
df -h "$MNT"
echo
echo "Mounted at $MNT. To mount it on every boot: lbu commit mmcblk0p1"
