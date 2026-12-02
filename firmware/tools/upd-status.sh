#!/bin/sh
# Read-only status report for the uPD720201 USB host controller (1912:0014).
# Works on Alpine and Ubuntu; needs pciutils (lspci/setpci) and usbutils
# (lsusb). Run as root so the vendor config registers can be read.
#
#   sh upd-status.sh
#
# Nothing here writes to the chip.

[ "$(id -u)" -eq 0 ] || echo "warning: not root; register reads will be wrong"

for t in lspci setpci lsusb; do
	v=$("$t" --version 2>&1)
	case $v in *BusyBox*) v= ;; esac
	case $v in *version*|*usbutils*) ;; *) false ;; esac || {
		echo "$t from pciutils/usbutils is missing (BusyBox's version is not enough)."
		echo "Alpine: sh install-alpine.sh   Ubuntu: apt install pciutils usbutils"
		exit 1
	}
done

DEVS=$(lspci -D -n -d 1912:0014 | cut -d' ' -f1)
DEVS="$DEVS $(lspci -D -n -d 1912:0015 | cut -d' ' -f1)"
set -- $DEVS
if [ $# -eq 0 ]; then
	echo "No uPD720201/202 found on PCIe."
	echo "- Raspberry Pi 5: is 'dtparam=pciex1' in config.txt / usercfg.txt?"
	echo "- Check FFC seating/orientation, the 3.3 V / 1.05 V rails and PERST#."
	echo "- dmesg | grep -i pci  for link-training errors."
	exit 1
fi

bit() { echo $(( ($1 >> $2) & 1 )); }
result() {
	case $(( ($1 >> 4) & 7 )) in
	0) echo "000b (none/idle)";;
	1) echo "001b (SUCCESS)";;
	2) echo "010b (ERROR)";;
	*) echo "$(( ($1 >> 4) & 7 )) (reserved)";;
	esac
}

for D in "$@"; do
	echo "==================== $D ===================="
	lspci -nn -s "$D"
	lspci -vv -s "$D" | grep -E "LnkCap:|LnkSta:|Kernel driver|Kernel modules"

	FW=0x$(setpci -s "$D" 6c.l)
	ROMINFO=0x$(setpci -s "$D" ec.l)
	ROMCFG=0x$(setpci -s "$D" f0.l)
	FWCS=0x$(setpci -s "$D" f4.w)
	ROMCS=0x$(setpci -s "$D" f6.w)

	echo
	printf "FW version   (0x6C) = %08x  -> running fw %x (2026 = v2.0.2.6, 0 = none)\n" \
		$FW $(( (FW >> 8) & 0xffff ))
	case $ROMINFO in
	0x00bf0048) part="SST25VF512A";;
	0x00c22010) part="MX25V5126F / MX25L512E";;
	0x00000000) part="NO FLASH SEEN";;
	*) part="other (see manual Table 6-1)";;
	esac
	printf "ROM info     (0xEC) = %08x  -> %s\n" $ROMINFO "$part"
	printf "ROM param    (0xF0) = %08x  (volatile; loader sets 00010791 SST / 00000700 MX25V)\n" $ROMCFG
	printf "FW download  (0xF4) = %04x      enable=%s lock=%s result=%s\n" \
		$FWCS $(bit $FWCS 0) $(bit $FWCS 1) "$(result $FWCS)"
	printf "Ext ROM      (0xF6) = %04x      rom-present=%s access=%s result=%s\n" \
		$ROMCS $(bit $ROMCS 15) $(bit $ROMCS 0) "$(result $ROMCS)"

	echo
	# 0xF6 result = last external-ROM operation (boot-time load, or a write
	# done since power-on); 0xF4 result = host download since power-on.
	if [ $(( (ROMCS >> 4) & 7 )) -eq 1 ] && [ $(( (FWCS >> 4) & 7 )) -eq 1 ]; then
		echo "=> Host upload AND a ROM operation succeeded this power cycle"
		echo "   (e.g. just flashed). Full power cycle to test autonomous boot."
	elif [ $(( (ROMCS >> 15) & 1 )) -eq 1 ] && [ $(( (ROMCS >> 4) & 7 )) -eq 1 ]; then
		echo "=> Firmware was loaded from the SPI flash (autonomous boot)."
	elif [ $(( (FWCS >> 4) & 7 )) -eq 1 ]; then
		echo "=> Firmware was uploaded by the host (RAM, volatile)."
	elif [ $(( (ROMCS >> 4) & 7 )) -eq 2 ]; then
		echo "=> External ROM reported an ERROR (blank/corrupt image or failed write)."
	elif [ $(( (FW >> 8) & 0xffff )) -eq 0 ]; then
		echo "=> No firmware running: chip is waiting in download mode."
	else
		echo "=> Firmware running, source unclear from status bits."
	fi

	echo
	for u in /sys/bus/pci/devices/"$D"/usb*; do
		[ -e "$u/busnum" ] || continue
		n=$(cat "$u/busnum")
		echo "--- USB bus $n (root hub $(cat "$u/version" | tr -d ' ')) ---"
		lsusb -s "$n:"
	done
done

echo
echo "--- lsusb -t ---"
lsusb -t
echo
echo "--- dmesg (renesas/xhci) ---"
dmesg | grep -iE "renesas|xhci|1912:001[45]" | tail -n 25
