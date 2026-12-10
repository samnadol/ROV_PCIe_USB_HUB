#!/bin/sh
# One-shot ROV Pi setup on the Alpine card: runs every step from sw.md
# (sections 1-6) in order, asking before each one. Run as root from the kit:
#
#   sh /media/mmcblk0p1/rov-usb/setup-rov.sh               ask before each step
#   sh setup-rov.sh --yes                                  every default step, no questions
#   sh setup-rov.sh --only network,stream                  just these steps (asks for values)
#   sh setup-rov.sh --yes --skip data --ip 192.168.2.2/24 --gateway 192.168.2.1
#   sh setup-rov.sh --list                                 list the steps
#
# Values (otherwise asked for, or the default in --yes mode):
#   --hostname NAME          default: current hostname ("rov" if it is localhost)
#   --ip dhcp|ADDR/PREFIX    eth0 address; default: the current setting (dhcp if none)
#   --gateway ADDR           with a static --ip; optional
#   --stream-args "ARGS"     rov-stream.py options, e.g. "--size 1920x1080"
#   --password PW            root password without a prompt (visible in ps and
#                            shell history: prefer the prompt). In --yes mode the
#                            password step only runs with --password.
#
# Every step is safe to re-run. The scripts it calls (install-alpine.sh,
# setup-data.sh) still work on their own.
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
CARD=$(dirname "$HERE")                 # boot media, e.g. /media/mmcblk0p1
MEDIA=$(basename "$CARD")               # lbu media name, e.g. mmcblk0p1

ALL="packages password hostname network aspm data stream go2rtc uvcquirk commit"
desc() {
	case $1 in
	packages) echo "Install offline packages, SSH server, controller watchdog (install-alpine.sh)" ;;
	password) echo "Set the root password (needed for SSH password login)" ;;
	hostname) echo "Set the hostname (sent with DHCP requests)" ;;
	network)  echo "Configure eth0: DHCP or a static address (applied at the end)" ;;
	aspm)     echo "PCIe ASPM off in the card's cmdline.txt (next boot)" ;;
	data)     echo "Create and mount /data in the card's free space (setup-data.sh)" ;;
	stream)   echo "Install and start the rov-stream camera server on boot" ;;
	go2rtc)   echo "Write /etc/rov-stream/go2rtc.yaml (WebRTC address, no STUN)" ;;
	uvcquirk) echo "uvcvideo bandwidth quirk (only for raw/YUYV cameras)" ;;
	commit)   echo "Save everything to the card (lbu commit, incl. files outside /etc)" ;;
	esac
}
root_pw_unset() { case $(awk -F: '$1 == "root" { print $2 }' /etc/shadow) in ""|"*"|"!"*) return 0 ;; esac; return 1; }
# default answer per step
default_on() {
	case $1 in
	uvcquirk) return 1 ;;
	go2rtc) [ "${IP:-$CUR_IP}" != dhcp ] ;;   # useful with a static address
	password) if [ $YES -eq 1 ]; then [ -n "$PW" ]; else [ -n "$PW" ] || root_pw_unset; fi ;;
	*) return 0 ;;
	esac
}

usage() { awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; exit "${1:-0}"; }

# current eth0 setting from /etc/network/interfaces: "dhcp" or "ADDR/PREFIX GW"
current_net() {
	awk '
	function prefix(m,   n, i, o) { n = split(m, o, "."); p = 0
		for (i = 1; i <= n; i++) while (o[i] > 0) { p += o[i] % 2; o[i] = int(o[i] / 2) }
		return p }
	/^iface eth0 inet/ { mode = $4; f = 1; next }
	/^(auto|iface|allow-)/ { f = 0 }
	f && $1 == "address" { a = $2 }
	f && $1 == "netmask" { nm = $2 }
	f && $1 == "gateway" { g = $2 }
	END {
		if (mode != "static" || a == "") { print "dhcp"; exit }
		if (a !~ /\// && nm != "") a = a "/" prefix(nm)
		print a, g
	}' /etc/network/interfaces 2>/dev/null || echo dhcp
}

YES=0 ONLY="" SKIP="" HOSTNAME_SET="" IP="" GW="" GW_SET=0 STREAM_ARGS="" STREAM_SET=0 PW=""
while [ $# -gt 0 ]; do
	case $1 in
	-y|--yes) YES=1 ;;
	--only) ONLY=$(echo "$2" | tr , ' '); shift ;;
	--skip) SKIP=$(echo "$2" | tr , ' '); shift ;;
	--hostname) HOSTNAME_SET=$2; shift ;;
	--ip) IP=$2; shift ;;
	--gateway) GW=$2; GW_SET=1; shift ;;
	--stream-args) STREAM_ARGS=$2; STREAM_SET=1; shift ;;
	--password) PW=$2; shift ;;
	--list) for s in $ALL; do printf '  %-9s %s\n' "$s" "$(desc "$s")"; done; exit 0 ;;
	-h|--help) usage ;;
	*) echo "unknown option: $1"; usage 1 ;;
	esac
	shift
done
for s in $ONLY $SKIP; do
	case " $ALL " in *" $s "*) ;; *) echo "unknown step: $s (see --list)"; exit 1 ;; esac
done

[ "$(id -u)" -eq 0 ] || { echo "run as root"; exit 1; }
[ -f "$HERE/install-alpine.sh" ] || { echo "run from the rov-usb kit folder"; exit 1; }
if [ $YES -eq 0 ] && [ ! -t 0 ]; then
	echo "no terminal to ask on: use --yes (with --only/--skip and value options)"; exit 1
fi

is_ipcidr() { echo "$1" | grep -qE '^([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}$'; }
is_ip() { echo "$1" | grep -qE '^([0-9]{1,3}\.){3}[0-9]{1,3}$'; }
if [ -n "$IP" ] && [ "$IP" != dhcp ] && ! is_ipcidr "$IP"; then
	echo "--ip must be dhcp or ADDR/PREFIX, e.g. 192.168.2.2/24"; exit 1
fi
if [ -n "$GW" ] && ! is_ip "$GW"; then echo "--gateway must be an address"; exit 1; fi
set -- $(current_net)
CUR_IP=${1:-dhcp} CUR_GW=${2:-}

# ask "question" default(y|n) -> 0 for yes; q quits
ask() {
	if [ $YES -eq 1 ]; then
		if [ "$2" = y ]; then echo "$1 yes"; return 0; fi
		echo "$1 skipped"; return 1
	fi
	while :; do
		if [ "$2" = y ]; then printf '%s [Y/n/q] ' "$1"; else printf '%s [y/N/q] ' "$1"; fi
		read -r a || exit 1
		case ${a:-$2} in
		y|Y|yes) return 0 ;;
		n|N|no) return 1 ;;
		q|Q) echo "stopped (nothing saved unless the commit step ran)"; exit 1 ;;
		esac
	done
}
# value "prompt" default -> prints answer (default in --yes mode)
value() {
	[ $YES -eq 1 ] && { echo "$2"; return; }
	printf '%s [%s] ' "$1" "$2" >&2
	read -r v || exit 1
	echo "${v:-$2}"
}

# ------------------------------------------------------------------ steps
step_packages() {
	sh "$HERE/install-alpine.sh"
}

step_password() {
	if [ -n "$PW" ]; then
		echo "root:$PW" | chpasswd
	else
		passwd root
	fi
}

step_hostname() {
	cur=$(hostname)
	[ "$cur" = localhost ] && cur=rov
	name=${HOSTNAME_SET:-$(value "Hostname:" "$cur")}
	echo "$name" | grep -qE '^[A-Za-z0-9][A-Za-z0-9-]{0,62}$' || { echo "bad hostname: $name"; return 1; }
	setup-hostname "$name" && hostname -F /etc/hostname && echo "hostname: $name"
}

NET_RESTART=0
step_network() {
	echo "current: $CUR_IP${CUR_GW:+ via $CUR_GW}"
	if [ -z "$IP" ]; then
		IP=$(value "eth0 address: dhcp, or static ADDR/PREFIX (ROV convention 192.168.2.2/24):" "$CUR_IP")
		[ "$IP" = dhcp ] || is_ipcidr "$IP" || { echo "bad address: $IP"; return 1; }
	fi
	if [ "$IP" != dhcp ] && [ $GW_SET -eq 0 ]; then
		if [ "$IP" = "$CUR_IP" ]; then g=${CUR_GW:--}; else g=${IP%.*}.1; fi
		GW=$(value "Gateway (topside; '-' for none):" "$g")
		[ "$GW" = - ] && GW=""
		[ -z "$GW" ] || is_ip "$GW" || { echo "bad gateway: $GW"; return 1; }
	fi
	[ "$IP" = dhcp ] && GW=""
	new=/etc/network/interfaces.new
	{
		printf 'auto lo\niface lo inet loopback\n\nauto eth0\n'
		if [ "$IP" = dhcp ]; then
			printf 'iface eth0 inet dhcp\n'
		else
			printf 'iface eth0 inet static\n\taddress %s\n' "$IP"
			[ -n "$GW" ] && printf '\tgateway %s\n' "$GW"
		fi
	} > $new
	rc-update add networking boot >/dev/null
	if cmp -s $new /etc/network/interfaces; then
		rm $new; echo "eth0: $IP${GW:+ via $GW} (unchanged)"; return 0
	fi
	[ -f /etc/network/interfaces ] && [ ! -f /etc/network/interfaces.bak ] &&
		cp /etc/network/interfaces /etc/network/interfaces.bak
	mv $new /etc/network/interfaces
	NET_RESTART=1
	echo "eth0: $IP${GW:+ via $GW} (applied after the last step)"
}

step_aspm() {
	f=$CARD/cmdline.txt
	[ -f "$f" ] || { echo "$f not found"; return 1; }
	if grep -q 'pcie_aspm=' "$f"; then echo "already set: $(cat "$f")"; return 0; fi
	mount -o remount,rw "$CARD" || return 1
	cp "$f" "$f.bak" && printf '%s pcie_aspm=off\n' "$(cat "$f.bak")" > "$f"
	rc=$?
	sync; mount -o remount,ro "$CARD"
	[ $rc -eq 0 ] && echo "$(cat "$f")  (takes effect next boot)"
	return $rc
}

step_data() {
	sh "$HERE/setup-data.sh"
}

step_stream() {
	if [ $STREAM_SET -eq 0 ]; then
		cur=$(sed -n 's/^ROV_STREAM_ARGS="\(.*\)"$/\1/p' /etc/conf.d/rov-stream 2>/dev/null)
		STREAM_ARGS=$(value "rov-stream options (e.g. --size 1920x1080; '-' for defaults):" "${cur:--}")
		[ "$STREAM_ARGS" = - ] && STREAM_ARGS=""
	fi
	install -m 755 "$HERE/rov-stream.initd" /etc/init.d/rov-stream || return 1
	lbu include /etc/init.d/rov-stream   # lbu saves only symlinks in /etc/init.d
	if [ -n "$STREAM_ARGS" ]; then
		echo "ROV_STREAM_ARGS=\"$STREAM_ARGS\"" > /etc/conf.d/rov-stream
	else
		rm -f /etc/conf.d/rov-stream
	fi
	[ "$HERE" = /media/mmcblk0p1/rov-usb ] || echo "ROV_STREAM_DIR=$HERE" >> /etc/conf.d/rov-stream
	rc-update add rov-stream default >/dev/null
	rc-service rov-stream restart
}

step_go2rtc() {
	f=/etc/rov-stream/go2rtc.yaml
	if [ -f "$f" ]; then echo "$f exists, left as is"; return 0; fi
	mkdir -p /etc/rov-stream
	{
		echo "# go2rtc overrides for rov-stream.py (see sw.md: Configuring go2rtc)"
		ip=${IP:-$CUR_IP}
		if [ "$ip" != dhcp ]; then
			printf 'webrtc:\n  candidates:\n    - %s:8555\n  ice_servers: []\n' "${ip%/*}"
		else
			printf 'webrtc:\n  ice_servers: []\n'
		fi
	} > "$f"
	echo "wrote $f:"; sed 's/^/  /' "$f"
	rc-service -q rov-stream status 2>/dev/null && rc-service rov-stream restart
	return 0
}

step_uvcquirk() {
	echo 'options uvcvideo quirks=128' > /etc/modprobe.d/uvcvideo.conf
	running=0
	rc-service -q rov-stream status 2>/dev/null && { running=1; rc-service rov-stream stop; }
	modprobe -r uvcvideo && modprobe uvcvideo
	rc=$?
	[ $running -eq 1 ] && rc-service rov-stream start
	return $rc
}

# Everything the steps set up outside /etc (lbu only saves /etc by default).
# Idempotent; also fixes cards set up with older scripts.
persist_paths() {
	# our OpenRC scripts: lbu saves only symlinks in /etc/init.d ("@etc/init.d")
	for f in /etc/init.d/rov-stream /etc/init.d/rov-usb-watchdog /etc/init.d/rov-uvc /etc/init.d/rov-can; do
		[ -f "$f" ] && [ ! -L "$f" ] && lbu include "$f"
	done
	[ -s /usr/lib/udev/hwdb.bin ] && lbu include /usr/lib/udev/hwdb.bin
	[ -f /usr/local/bin/bigclock ] && lbu include /usr/local/bin/bigclock
	[ -d /root/.ssh ] && lbu include /root/.ssh
	if grep -q '^LABEL=ROVDATA ' /etc/fstab 2>/dev/null; then
		mkdir -p /data && touch /data/.keep && lbu include /data/.keep
	fi
	echo "saved outside /etc: $(lbu include -l 2>/dev/null | tr '\n' ' ')"
}

step_commit() {
	persist_paths
	lbu commit "$MEDIA" || return 1
	# lbu names the overlay after the hostname: after a rename, keep only the
	# new one (Alpine may load the wrong one if there are two)
	new="$CARD/$(hostname).apkovl.tar.gz"
	for f in "$CARD"/*.apkovl.tar.gz; do
		[ -f "$f" ] && [ "$f" != "$new" ] || continue
		mount -o remount,rw "$CARD" && mv "$f" "$f.old" && echo "old overlay renamed: $(basename "$f").old"
		sync; mount -o remount,ro "$CARD"
	done
	ls -l "$new"
}

# ------------------------------------------------------------------- run
selected() {
	case " $SKIP " in *" $1 "*) return 1 ;; esac
	[ -z "$ONLY" ] && return 0
	case " $ONLY " in *" $1 "*) return 0 ;; esac
	return 1
}

DONE="" SKIPPED="" FAILED=""
for s in $ALL; do
	selected "$s" || continue
	if [ -n "$ONLY" ]; then d=y; elif default_on "$s"; then d=y; else d=n; fi
	echo
	if ! ask "== $s: $(desc "$s")?" $d; then SKIPPED="$SKIPPED $s"; continue; fi
	if "step_$s"; then DONE="$DONE $s"; else FAILED="$FAILED $s"; echo "!! step $s failed"; fi
done

echo
echo "done:   ${DONE:- none}"
echo "skipped:${SKIPPED:- none}"
[ -n "$FAILED" ] && echo "FAILED: $FAILED"
case " $DONE " in *" commit "*) ;; *)
	echo "Not saved to the card yet: run 'lbu commit $MEDIA' (or this script with --only commit)." ;;
esac

if [ $NET_RESTART -eq 1 ]; then
	echo
	echo "Applying the network settings now."
	[ -n "${SSH_CONNECTION:-}" ] && echo "(If the address changes this SSH session drops; reconnect to ${IP%/*}.)"
	trap '' HUP
	rc-service networking restart
	ip -4 -o addr show eth0 | awk '{print "eth0:", $4}'
fi
[ -z "$FAILED" ]
