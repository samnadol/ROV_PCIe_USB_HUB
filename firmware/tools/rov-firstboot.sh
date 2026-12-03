#!/bin/sh
# Unattended setup of a freshly flashed ROV card, started once by the
# rov-firstboot service from the image's starter overlay:
#
#   1. reads rov.conf from the card's boot partition (editable on any
#      computer after flashing),
#   2. sets root's password from its hash,
#   3. runs setup-rov.sh --yes with those values (packages, SSH, watchdog,
#      hostname, network, /data, camera server, ...),
#   4. on success removes the rov-firstboot service and saves everything
#      with lbu commit. On failure it saves nothing, so the next boot tries
#      again from the starter overlay.
#
# The log goes to /var/log/rov-firstboot.log and is copied to the card as
# rov-firstboot.log, so it can be read on another computer.
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
CARD=$(dirname "$HERE")
CONF=$CARD/rov.conf
LOG=/var/log/rov-firstboot.log

say() {
	echo "rov-firstboot: $*"
	echo "<5>rov-firstboot: $*" 2>/dev/null >/dev/kmsg
}
save_log() {
	mount -o remount,rw "$CARD" 2>/dev/null &&
		cp "$LOG" "$CARD/rov-firstboot.log" 2>/dev/null
	sync; mount -o remount,ro "$CARD" 2>/dev/null
}
finish() {   # finish <exit code> <message>
	say "$2"
	save_log
	exit "$1"
}

echo "=== $(date) ==="
say "started (settings: $CONF)"

ROV_HOSTNAME=rov ROV_IP=dhcp ROV_GATEWAY="" ROV_STREAM_ARGS="" ROV_ROOT_PASSWORD_HASH="" ROV_SKIP=""
if [ -f "$CONF" ]; then
	# a file edited on Windows has CRLF line ends
	tr -d '\r' < "$CONF" > /tmp/rov.conf
	sh -n /tmp/rov.conf 2>/tmp/rov.conf.err ||
		finish 1 "FAILED: rov.conf has a syntax error ($(cat /tmp/rov.conf.err)); nothing applied, fix it and reboot"
	. /tmp/rov.conf
else
	say "no rov.conf: using defaults (hostname rov, DHCP)"
fi

if [ -n "$ROV_ROOT_PASSWORD_HASH" ]; then
	case $ROV_ROOT_PASSWORD_HASH in
	'$'*'$'*) echo "root:$ROV_ROOT_PASSWORD_HASH" | chpasswd -e && say "root password set from rov.conf" ;;
	*) finish 1 "FAILED: ROV_ROOT_PASSWORD_HASH in rov.conf is not a crypt hash (\$6\$...); nothing applied, fix it and reboot" ;;
	esac
fi

# setup-rov.sh's --skip takes a comma list
SKIP=commit
for s in $(echo "$ROV_SKIP" | tr , ' '); do SKIP="$SKIP,$s"; done

say "running setup-rov.sh (hostname $ROV_HOSTNAME, eth0 $ROV_IP${ROV_GATEWAY:+ via $ROV_GATEWAY}, skip $SKIP)"
if ! sh "$HERE/setup-rov.sh" --yes --hostname "$ROV_HOSTNAME" --ip "$ROV_IP" \
		--gateway "$ROV_GATEWAY" --stream-args "$ROV_STREAM_ARGS" --skip "$SKIP"; then
	finish 1 "FAILED: see $LOG (or rov-firstboot.log on the card); nothing saved, so it runs again on the next boot"
fi

# done: this service isn't wanted any more, and lbu never saves its script
rc-update del rov-firstboot default >/dev/null 2>&1
if ! sh "$HERE/setup-rov.sh" --yes --only commit; then
	rc-update add rov-firstboot default >/dev/null 2>&1
	finish 1 "FAILED: lbu commit; settings are applied but not saved, so it runs again on the next boot"
fi
finish 0 "done: settings saved to the card; later changes: setup-rov.sh"
