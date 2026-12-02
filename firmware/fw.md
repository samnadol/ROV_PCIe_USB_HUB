# µPD720201 Firmware Provisioning Guide

How to bring up the µPD720201 USB host controller from a factory-blank SPI
flash to a self-booting board. Covers both boards in this repo:

| Board | Folder | Host controller | SPI flash |
|---|---|---|---|
| **X19 USB Hub Board** (production) | [`board/`](../board) (subtree of purduerov/X19-USB-Hub-Board) | U2, µPD720201K8-701-BAC-A | U1, MX25V5126F |
| **Dev board** (USB2514) | [`dev_board/usb2514_hub`](../dev_board/usb2514_hub) | U1, µPD720201K8-701-BAC-A | U2, SST25VF512A |

The PCIe x1 → FFC adapter for a PC is in
[`dev_board/pc_adapter`](../dev_board/pc_adapter).

Everything after provisioning is in [sw.md](sw.md): building and flashing the
SD-card image, networking (DHCP), the data partition, camera streaming and
link-stability testing.

Works from either host, with the same commands on both:

| Host | OS | Connection | Network needed? |
|---|---|---|---|
| Raspberry Pi 5 | **Alpine** (the `PIBOOT` card, see [sw.md](sw.md#1-sd-card-image)) | Pi 5 PCIe FFC | No, everything is on the card |
| Raspberry Pi 5 | **Ubuntu** 24.04+ (arm64) | Pi 5 PCIe FFC | No (stock image + `rov-usb` folder) |
| x86 PC | **Ubuntu** 24.04+ (amd64) | PCIe x1 → FFC test adapter | No (stock image + `rov-usb` folder) |

> **What ends up where.** The firmware is burned into the **board's own
> SPI flash** in Step 4. That is the only step that writes the board. The
> `rov-usb` kit and `install-alpine.sh` only put tools on the *host*, in RAM
> on Alpine, and change nothing on the board. Once Step 5 passes, the hub
> works on a completely fresh, stock OS install (Alpine, Ubuntu, Raspberry
> Pi OS…) with no kit, no firmware file and no driver setup. The only host
> requirement is that the Pi 5 has PCIe enabled (`dtparam=pciex1`).
>
> Steps 1–3 are checks, and Step 2's upload is RAM-only and gone at
> power-off. If you're confident in the board you can go Setup → Step 3 →
> Step 4 → power cycle → Step 5.

## Expected values by flash part

Two boards, two flash parts. Everything else in this guide is identical.

| | Dev board (USB2514) | X19 board |
|---|---|---|
| Flash part / refdes | SST25VF512A (U2, SOIC-8) | MX25V5126F (U1, USON-8) |
| Size | 512 Kbit = 64 KB (loader default `-s 10000`) | 512 Kbit = 64 KB (same) |
| JEDEC RDID (9Fh) | `BF 48` (SST legacy ID) | `C2 20 10` (datasheet Table 4) |
| `setpci -s $DEV ec.l` (ROM Information) | `00bf0048` | `00c22010` |
| Renesas Table 6-1 entry | SST25VF512A | MX25L512E (same ID; the MX25V5126F isn't listed by name) |
| Loader prints `setting rom_config:` | `10791` | `700` |
| `setpci -s $DEV f0.l` after a loader run | `00010791` | `00000700` |
| `f0.l` after a cold boot | `00000000` (volatile, normal) | `00000000` |
| Blank-flash dump (`hexdump -C`) | all `ff` | all `ff` |
| Hubs behind the controller (`lsusb -t`) | one USB2514, `0424:2514`, 4 ports | four USB2422, `0424:2422`, 2 ports each (one per controller port) |
| Step 5 `upd-status.sh` | `rom-present=1 … result=001b (SUCCESS)`, `running fw 2026` | same |

Every other `upd-status.sh` line is the same for both. `ec.l` = `00000000`
on either board means the chip saw no flash: check soldering and the SPI
straps.

<details>
<summary><b>Background: how the chip boots, and why a blank flash is safe</b></summary>

The µPD720201 has **no internal firmware ROM**. At every power-on it either:

1. **Loads firmware from the external SPI flash.** This is fully
   autonomous, works on any host, and needs no driver cooperation. This is
   the end state we want.
2. **Waits for a register-based firmware upload** from the host (BIOS or
   OS driver). Linux ≥ 5.9 does this automatically via `xhci-pci-renesas`
   if `renesas_usb_fw.mem` is present in `/lib/firmware`.

A blank or corrupt flash behaves like an absent flash, so the chip falls
back to mode 2. You cannot brick the board with a bad flash write. Worst
case, you erase and try again.

<details>
<summary>How flash-type detection works (no persistent config on the chip)</summary>

The chip auto-detects the flash type at power-on (JEDEC ID → PCI config
register `0xEC`). Nothing about the flash is stored on the chip itself.
Write and erase operations need a per-vendor "ROM Parameter" written to config
register `0xF0` by the flashing tool for each session (volatile). For our
SST25VF512A: ROM Information = `00BF_0048`, ROM Parameter = `0001_0791`
(already in the loader's table).

The X19 board uses a Macronix **MX25V5126F** instead. It should
read ROM Information `00C2_2010`, which the loader maps to ROM Parameter
`0x700`. The procedure is otherwise identical.

Reference: Renesas user's manual ISG-NK1-110027 (µPD720201/202), sections
5.5 (ROM connection), 6 (external ROM access), 7 (FW download interface).

</details>
</details>

## The offline kit (`rov-usb/`)

The `PIBOOT` SD card (Alpine 3.24, Raspberry Pi, diskless; built and flashed
per [sw.md](sw.md#1-sd-card-image)) carries everything in `/rov-usb` on its
FAT partition. On the running Pi that is `/media/mmcblk0p1/rov-usb`. The
provisioning parts are:

| Path | What |
|---|---|
| `K2026090.mem` | Firmware v2.0.2.6, SHA256 `177560c224c73d040836b17082348036430ecf59e8a32d7736ce2b80b2634f97` |
| `bin/aarch64/upd72020x-load` | Loader, static binary for Pi 5 (Alpine **and** Ubuntu arm64) |
| `bin/x86_64/upd72020x-load` | Loader, static binary for an x86 PC (Ubuntu amd64) |
| `apks/aarch64/` + `keys/` | Signed local Alpine repo: `pciutils` (full `lspci`/`setpci`) and `usbutils` (full `lsusb`), plus the software in sw.md |
| `install-alpine.sh` | Offline installer for the above (Alpine only) |
| `upd-status.sh` | Read-only status report: link, firmware version, flash detect, boot source, USB tree |
| `src/` | Loader source + `upd72020x-load-pci-domain.patch` |
| `SHA256SUMS` | `cd rov-usb && sha256sum -c SHA256SUMS` |

The card's `usercfg.txt` also has `dtparam=pciex1` (Pi 5 only), which turns
on the external PCIe connector.

<details>
<summary>Why a patched loader?</summary>

Upstream [markusj/upd72020x-load](https://github.com/markusj/upd72020x-load)
hard-codes PCI domain `0000`. On a Pi 5 the FFC connector is domain
`0001` (`0001:01:00.0`), so the stock tool can't open the device there. The
patch adds `-D <domain>` (hex, default 0) and changes nothing else. Built
from upstream `08c72d3` as static musl binaries, so one file runs on Alpine
and Ubuntu.

</details>

## Setup (pick your host)

Every command after this section runs **as root**, with `K` pointing at the kit.

### Alpine on the Pi 5 (no network)

Boot the `PIBOOT` card with the board on the Pi 5's PCIe FFC and log in as
`root` (no password on a fresh image). Then:

```sh
K=/media/mmcblk0p1/rov-usb
sh $K/install-alpine.sh
```

This installs the tools from the card and loads `xhci-pci-renesas`.
Alpine runs from RAM, so re-run it after every reboot, and anything saved
under `~` is lost at power-off. That's fine for provisioning; to make things
stick, see [sw.md](sw.md#2-alpine-basics-persistence).

### Ubuntu on the Pi 5 or an x86 PC (no network)

Stock Ubuntu Desktop/Server images already include `lspci`, `setpci` and
`lsusb`. Copy the `rov-usb` folder from the card (or a USB stick) to the
machine, then:

```sh
sudo -i
K=/media/$SUDO_USER/PIBOOT/rov-usb     # card in a reader on desktop Ubuntu; adjust as needed
cd $K && sha256sum -c SHA256SUMS
```

**Pi 5 only:** add `dtparam=pciex1` to `/boot/firmware/config.txt` and
reboot, or the FFC connector stays off.

<details>
<summary>If <code>lspci</code>/<code>lsusb</code> are missing, or you'd rather build the loader from source (needs network)</summary>

```sh
apt install pciutils usbutils build-essential git
git clone https://github.com/markusj/upd72020x-load && cd upd72020x-load
git checkout 08c72d3 && patch -p1 < $K/src/upd72020x-load-pci-domain.patch && make
```

Then `install -D -m 755 upd72020x-load /usr/local/sbin/upd72020x-load` and skip the
`install` line below.

</details>

### Both: find the chip and set up the loader command

```sh
DEV=$(lspci -D -d 1912:0014 | cut -d' ' -f1); echo $DEV
# 0001:01:00.0 on a Pi 5, e.g. 0000:03:00.0 on a PC
install -D -m 755 $K/bin/$(uname -m)/upd72020x-load /usr/local/sbin/upd72020x-load  # FAT mounts may be non-exec
hash -r; which upd72020x-load      # must be /usr/local/sbin/upd72020x-load
upd72020x-load | grep -- -D        # must print "options: -D dom ..." (patched build)
LOAD="upd72020x-load $(echo $DEV | awk -F'[:.]' '{print "-D 0x"$1" -b 0x"$2" -d 0x"$3" -f 0x"$4}')"
echo $LOAD
```

If `DEV` is empty, go to Step 1's troubleshooting.

## Step 1: Verify enumeration

<details>
<summary><b>Expand</b></summary>

With the board connected (power off when plugging), boot, then:

```sh
lspci -nn -d 1912:0014
sh $K/upd-status.sh
```

Expected: one line,
`USB controller [0c03]: Renesas Electronics Corp. uPD720201 USB 3.0 Host Controller [1912:0014] (rev 03)`.
`upd-status.sh` should show the link at `Speed 5GT/s, Width x1` and
`=> No firmware running: chip is waiting in download mode` (or an external
ROM `ERROR` result, which is also expected for a blank flash).

`dmesg | grep -iE 'xhci|renesas'` complaining that `renesas_usb_fw.mem` is
missing is **normal and correct** at this stage. It means the chip
enumerated and is waiting in download mode.

<details>
<summary>Troubleshooting: chip not listed</summary>

- Pi 5: confirm `dtparam=pciex1` is set (Alpine card: `usercfg.txt`;
  Ubuntu: `/boot/firmware/config.txt`). `dmesg | grep -i pcie` should show
  the link coming up on `1000110000.pcie`.
- X19 board DET_WAKE check (from `ROV_PCBs/FIRMWARE.md`): X19 can turn on
  the Pi 5's PCIe through its PCIE_DET_WAKE divider (10k ‖ 10k / 10k)
  without `dtparam=pciex1`. The SD image always sets that line, so to test
  the divider, comment it out in `usercfg.txt` once
  (`mount -o remount,rw /media/mmcblk0p1`), cold boot, and confirm the
  controller still enumerates.
- Check adapter seating, FFC orientation/seating, PERST wiring, and that
  both bucks came up (test points: 3.3 V, 1.05 V, 3V3_PG/1V05_PG).
- Intermittent PCIe errors in `dmesg` usually mean a badly seated or kinked
  ribbon.

</details>
</details>

## Step 2: Prove the silicon with a RAM upload (non-persistent)

<details>
<summary><b>Expand</b></summary>

This validates the whole board without touching the flash. Detach whatever
driver holds the chip, upload, then let the kernel re-probe:

```sh
[ -e /sys/bus/pci/devices/$DEV/driver ] && echo $DEV > /sys/bus/pci/devices/$DEV/driver/unbind
$LOAD -u -i $K/K2026090.mem          # ends with "======> PASSED"
echo $DEV > /sys/bus/pci/drivers_probe
sh $K/upd-status.sh
```

Expected: `running fw 2026`, `=> Firmware was uploaded by the host`, and
two new root hubs (USB 2.0 + 3.0) listed under the controller. Plug a device
into any board port. It should show up in `lsusb -t` behind the board's
hub chip(s): the USB2514 (`0424:2514`) on the dev board, the USB2422s
(`0424:2422`) on X19. Camera checks are in [sw.md](sw.md#5-cameras). This
state is volatile and lasts until power-off.

> Since kernel 6.5 the chip is driven by its own `xhci-pci-renesas` PCI
> driver, not `xhci_hcd`. The older `…/drivers/xhci_hcd/unbind` recipe
> silently does nothing on Ubuntu 24.04 (6.8) or Alpine 3.24 (6.18). The
> `…/devices/$DEV/driver/unbind` form above works on every kernel.

<details>
<summary>Alternate route: zero-tool check via the kernel loader</summary>

```sh
cp $K/K2026090.mem /lib/firmware/renesas_usb_fw.mem
echo $DEV > /sys/bus/pci/drivers_probe     # xhci-pci-renesas uploads it at probe
```

Works on both distros (on diskless Alpine `/lib/firmware` is in RAM).
**Remove it again before Step 5**
(`rm /lib/firmware/renesas_usb_fw.mem`), otherwise you can't tell where the
firmware came from.

</details>
</details>

## Step 3: Confirm the chip sees the flash

<details>
<summary><b>Expand</b></summary>

```sh
setpci -s $DEV ec.l
```

Expected: `00bf0048` (SST25VF512A, dev board) or `00c22010` (MX25V5126F,
X19 board). See [Expected values by flash part](#expected-values-by-flash-part).
`00000000` means the chip found no ROM. Check the flash's soldering and the
SPI pull-up straps (the 10k on SPISO is mandatory).

Optionally dump the (blank) flash. This also confirms the tool knows the
part's ROM Parameter. It prints `EEPROM installed`, then
`setting rom_config: 10791` (SST) or `setting rom_config: 700` (MX25V),
and ends with `======> PASSED`:

```sh
$LOAD -r -o ~/blank_dump.bin
hexdump -C ~/blank_dump.bin | head     # blank = all ff, collapsed to a few lines
```

</details>

## Step 4: Write the flash

<details>
<summary><b>Expand</b></summary>

> The `-w` path is marked untested by the tool's author and writes the
> file verbatim (no knowledge of the chip's two-image-block flash layout).
> The chip itself CRC-checks every boot and falls back gracefully, so the
> risk is a non-booting flash, not a brick.

This is the step that makes the board self-booting. It writes
`K2026090.mem` into the board's SPI flash (dev board U2 / X19 U1), not into the
host OS.

```sh
$LOAD -w -i $K/K2026090.mem
# expect: setting rom_config: 10791 (SST) / 700 (MX25V), then
#   STATUS: enabling EEPROM write … performing … finishing … confirming
#   ======> PASSED
$LOAD -r -o ~/verify_dump.bin
cmp -n $(wc -c < $K/K2026090.mem) $K/K2026090.mem ~/verify_dump.bin && echo MATCH
```

`MATCH` means the first 13012 bytes read back identical. Step 5's status
bits are still the real test, because they show the chip accepted the image.

<details>
<summary>What the write sequence does under the hood</summary>

Per the manual: the tool sets ROM Parameter (0xF0), writes magic
`53524F4D` ("SROM") to DATA0, sets External ROM Access Enable, streams
32-bit words through DATA0/DATA1 with handshake bits, clears Enable, then
the chip runs its own CRC16 check and posts Result Code `001b` on
success.

</details>

<details>
<summary>Alternate route: Renesas Windows updater (reference implementation)</summary>

If the Linux tool misbehaves, boot Windows once on the PC adapter and run
the vendor updater (`k2026fwup1.exe`, SHA1
`44184f1379c061067ac23ac30055a2b04ddf3940`, or the `W201FW21.EXE` package
circulating via StarTech/station-drivers/Win-Raid). It handles the flash
layout and blank-ROM cases authoritatively. Note it refuses to run if it
detects more than one µPD72020x in the system.
`W201FW21.EXE /srom 0 /erase` performs a full ROM erase if a botched
write needs a clean slate.

</details>
</details>

## Step 5: Prove autonomous boot

<details>
<summary><b>Expand</b></summary>

1. **Full power cycle**: pull power, not just `reboot`. The ROM load happens
   after PONRSTB/PERSTB deassert on a cold start.
2. Make sure no host firmware file is present
   (`ls /lib/firmware/renesas_usb_fw.mem` → not found; on Alpine it never
   survives a reboot anyway). On Alpine, re-run `sh $K/install-alpine.sh`.
3. Check:

   ```sh
   sh $K/upd-status.sh
   ```

   Expected:
   - `running fw 2026`
   - `Ext ROM (0xF6) … rom-present=1 … result=001b (SUCCESS)`
   - `FW download (0xF4) … result=000b`
   - `=> Firmware was loaded from the SPI flash (autonomous boot).`
   - Root hubs present, and devices behind the hub chips enumerate (`lsusb -t`).

   The chip read the flash itself: second image block first,
   CRC16-verified, first block as fallback.

   On the Alpine card, `python3 $K/rov-check.py` runs the same firmware
   check plus the PCIe link and error counters, the USB tree and Pi power,
   in one report ([sw.md §7](sw.md#7-health-check-and-monitoring)).

The board is now host-independent. The real end-to-end proof is to boot
the Pi 5 from a **fresh stock image** (only `dtparam=pciex1` added) and
check that `lsusb -t` shows the controller's root hubs and the hub chips behind
them, without running anything from this guide.

</details>

## Maintenance notes

<details>
<summary><b>Expand</b></summary>

- **Field update:** rerun Step 4 from any host in the table above. It's pure
  PCI config-space access and works anywhere the chip enumerates. The
  chip's "Reload" bit permits a reload without power-cycling, but only
  with the xHC halted. A power cycle is simpler.
- **Recovery:** if the flash image is ever corrupt, the chip silently
  falls back to download mode. Copy `K2026090.mem` to
  `/lib/firmware/renesas_usb_fw.mem` on any host and the board works
  while you re-flash.
- **Do not** use firmware for other family members (µPD720200/200A use
  different firmware; 2.0.2.6 covers µPD720201 rev 03 silicon, and
  `lspci -nn` shows the revision).
- **Lost the firmware file?** It circulates as `renesas_usb_fw.mem` /
  `K2026.mem` via distro packages and the chunkeey/renesas-fw and
  denisandroid/uPD72020x-Firmware GitHub mirrors. Renesas does not host a
  public download. Always check the SHA256.

<details>
<summary>Out-of-circuit provisioning option</summary>

The flash can also be programmed with a CH341A + SOIC-8 clip using a
full-image dump from a working board/card. This is useful for provisioning
bare flash chips before assembly on future builds. (The X19 board's
MX25V5126F is a USON-8 package, so it needs a USON socket/probe rather than a
SOIC clip.)

</details>
</details>
