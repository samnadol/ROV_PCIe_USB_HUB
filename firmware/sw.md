# ROV Pi Software Guide

Everything on the Raspberry Pi 5 side once the hub's firmware is in its
flash ([fw.md](fw.md)): the SD-card image, Alpine basics, DHCP networking,
the data partition, cameras, a low-latency video stream, and PCIe link
testing.

All of it works **offline**: every package is on the card. Commands run as
`root` on the Pi, with `K` set to the kit:

```sh
K=/media/mmcblk0p1/rov-usb
```

## 1. SD-card image

### Build it (any Mac/Linux machine with Docker and internet)

```sh
cd firmware                                # at the repo root
tools/build-sdcard-image.sh build          # optional args: alpine-version (3.24.4), boot MiB (2048)
```

This downloads the official `alpine-rpi-<ver>-aarch64.tar.gz` and checks its
SHA256. It then builds the `rov-usb` kit (`tools/build-sdcard-bundle.sh`)
and writes everything into `build/rov-alpine-rpi-<ver>.img.xz`. That image
has a 2 GB FAT32 boot partition named `PIBOOT`, and the rest of the card is
left unallocated for the [data partition](#4-data-partition). It reads the
whole image back and diffs it against the staged files before compressing.

What's on the boot partition:

| Path | What |
|---|---|
| Alpine 3.24 for Pi (stock, untouched) | kernel, initramfs, modloop, boot repo in `apks/` |
| `usercfg.txt` | `dtparam=pciex1` under `[pi5]`, which enables the PCIe FFC connector |
| `rov-usb/` | Firmware + loader ([fw.md](fw.md#the-offline-kit-rov-usb)), plus: |
| `rov-usb/apks/aarch64/` | Signed offline repo: `pciutils`, `usbutils`, `hwdata`, `v4l-utils`, GStreamer (base/good/bad/ugly + `gst-launch-1.0`) |
| `rov-usb/install-alpine.sh` | Installs everything in `packages.txt` from the card, with no network |
| `rov-usb/rov-stream.sh` | Low-latency camera → RTP/UDP streamer ([§6](#6-low-latency-camera-stream)) |
| `rov-usb/setup-data.sh` | Creates/mounts the ext4 data partition ([§4](#4-data-partition)) |
| `rov-usb/upd-status.sh` | Hub controller status ([fw.md](fw.md)) |

To change the package list, set `PKGS="..."` when running the build script
(see the header of `tools/build-sdcard-bundle.sh`).

### Flash it

> Flashing **erases the whole card**. If you ever ran `lbu commit` on the
> old card, copy its `*.apkovl.tar.gz` off first.

1. Open Raspberry Pi Imager and choose **Raspberry Pi 5**, then **Choose OS →
   Use custom**, and select `build/rov-alpine-rpi-3.24.4.img.xz`.
2. Choose the SD card and click **Next**. When asked *"apply OS customisation
   settings?"*, answer **No**. Those settings are for Raspberry Pi OS and
   don't apply to Alpine.
3. Let it write and verify.

From a terminal instead (macOS; check the disk number with
`diskutil list` first, because this overwrites that disk):

```sh
diskutil unmountDisk /dev/diskN
xz -dc build/rov-alpine-rpi-3.24.4.img.xz | sudo dd of=/dev/rdiskN bs=4m
diskutil eject /dev/diskN
```

### First boot

Insert the card, connect HDMI + keyboard (or a serial console), and power
on. Log in as `root`; there's no password on a fresh image. Then:

```sh
K=/media/mmcblk0p1/rov-usb
sh $K/install-alpine.sh
passwd                  # set a root password before putting it on a network
```

## 2. Alpine basics: persistence

The image runs Alpine in **diskless mode**. The OS lives in RAM, the card
is mounted read-only at `/media/mmcblk0p1`, and **every change is lost at
power-off** unless you save it. `lbu` saves `/etc` (config, the package
list, the offline repo + key) into a small `*.apkovl.tar.gz` on the card.
At boot, Alpine restores it and reinstalls the listed packages from the
card.

```sh
lbu commit mmcblk0p1    # save now (re-run after every config change)
lbu status              # what changed since the last commit
lbu include /root/.ssh  # also save paths outside /etc
```

After a reboot with a committed config, the packages come back by
themselves. Re-run `install-alpine.sh` only if you want `lsusb` vendor
names again, because that name database lives outside `/etc`.

Writing to the card by hand:
`mount -o remount,rw /media/mmcblk0p1`, then copy, then
`mount -o remount,ro /media/mmcblk0p1`. Bulk data (recordings, logs) belongs
on [`/data`](#4-data-partition) instead.

## 3. Network (DHCP)

Ethernet `eth0` as a DHCP client (busybox `udhcpc`, nothing to install):

```sh
cat > /etc/network/interfaces <<'EOF'
auto lo
iface lo inet loopback

auto eth0
iface eth0 inet dhcp
EOF
rc-update add networking boot
rc-service networking restart
ip -4 addr show eth0          # shows the leased address
lbu commit mmcblk0p1          # keep it across reboots
```

Something on the tether has to hand out addresses: the topside laptop
(internet-connection sharing works), a router or a switch. If nothing does,
`eth0` gets no IPv4 address. In that case use a static address: replace the
`eth0` stanza with

```sh
auto eth0
iface eth0 inet static
	address 192.168.2.2/24
	gateway 192.168.2.1
```

and give the topside `192.168.2.1/24` (the usual ROV convention). Then
`rc-service networking restart`.

Optional extras (both offline, from the card's boot repo):

```sh
setup-hostname rov && hostname -F /etc/hostname    # name sent with DHCP requests
setup-sshd -c openssh                              # SSH server
mkdir -p ~/.ssh && vi ~/.ssh/authorized_keys       # paste your public key
lbu include /root/.ssh && lbu commit mmcblk0p1
```

On **Ubuntu** stock images, Ethernet already uses DHCP by default
(netplan), so there's nothing to do.

## 4. Data partition

The image only uses 2 GB of the card. To turn the rest (~60 GB on a 64 GB
card) into an ext4 partition mounted at `/data`:

```sh
sh $K/setup-data.sh
lbu commit mmcblk0p1          # mount it on every boot
```

It appends partition 2 after the boot partition (partition 1 is never
touched), formats it `ext4` with label `ROVDATA`, and adds it to
`/etc/fstab` with `nofail`, so a missing or damaged data partition never
stops the boot. It's safe to re-run. Formatting 60 GB takes a minute or two.

## 5. Cameras

```sh
lsusb -t                                  # cameras hang off the board's hub chips (X19: USB2422 x4, dev: USB2514)
v4l2-ctl --list-devices                   # each UVC camera = /dev/videoN (+ a metadata node)
v4l2-ctl -d /dev/video0 --list-formats-ext   # formats / sizes / frame rates
```

What the formats mean for streaming:

| Camera offers | Stream mode | Notes |
|---|---|---|
| `H264` | `h264` passthrough | Best overall: lowest bandwidth on the tether and the USB bus, no CPU, works with QGroundControl |
| `MJPG` | `mjpeg` passthrough | Lowest latency (no inter-frame compression), but ~5–10× H.264's bandwidth |
| only `YUYV` (raw) | `encode` (x264 on CPU) | Pi 5 has **no hardware H.264 encoder**; keep it ≤ 720p30. Raw video also uses a lot of USB bandwidth |

**USB bandwidth:** the board's hubs are **USB 2.0**, and UVC cameras
reserve isochronous bandwidth up front. On the **X19 board** each pair of
ports sits behind its own USB2422 and shares one 480 Mbit/s link, so put
the two heaviest cameras on ports of different pairs. On the **dev board**
all four ports share the single USB2514's 480 Mbit/s link. If a second camera fails to start
(`No space left on device` in `dmesg` or from GStreamer), lower the
resolution or frame rate, prefer H.264/MJPEG over raw, or move a camera to
a port behind a different hub. For raw (YUYV) cameras only, `uvcvideo`'s bandwidth quirk
can help:

```sh
echo 'options uvcvideo quirks=128' > /etc/modprobe.d/uvcvideo.conf
modprobe -r uvcvideo && modprobe uvcvideo && lbu commit mmcblk0p1
```

## 6. Low-latency camera stream

Uses GStreamer from the card and sends **RTP over UDP** straight to the
topside: no server, no buffering, and the camera's own H.264/MJPEG is passed
through untouched when it has one.

### On the Pi

```sh
sh $K/rov-stream.sh <topside-ip>                         # /dev/video0, 1280x720@30, auto mode, UDP 5600
sh $K/rov-stream.sh <topside-ip> 5600 /dev/video0 1920x1080 30 h264
sh $K/rov-stream.sh <topside-ip> 5600 test               # test pattern, no camera needed
```

Arguments: `<host> [port] [device] [WxH] [fps] [auto|h264|mjpeg|encode]`.
`KBPS=2000 sh …` sets the bitrate for `encode` mode. The script prints the
matching receive command for the topside before it starts. `<host>` can
also be the subnet broadcast address (e.g. `192.168.2.255`) if the topside's
address changes.

What it runs (for 1280×720@30), if you'd rather type it yourself:

```sh
# H.264 camera
gst-launch-1.0 v4l2src device=/dev/video0 do-timestamp=true ! video/x-h264,width=1280,height=720,framerate=30/1 \
  ! h264parse config-interval=-1 ! rtph264pay pt=96 config-interval=-1 mtu=1400 \
  ! udpsink host=<topside-ip> port=5600 sync=false async=false
# MJPEG camera
gst-launch-1.0 v4l2src device=/dev/video0 do-timestamp=true ! image/jpeg,width=1280,height=720,framerate=30/1 \
  ! rtpjpegpay pt=26 mtu=1400 ! udpsink host=<topside-ip> port=5600 sync=false async=false
```

### On the topside

Install GStreamer (Ubuntu:
`apt install gstreamer1.0-tools gstreamer1.0-plugins-{base,good,bad} gstreamer1.0-libav`;
macOS: `brew install gstreamer`; Windows: the installer from
gstreamer.freedesktop.org), allow UDP 5600 through the firewall, then:

```sh
# H.264 (h264 / encode modes)
gst-launch-1.0 udpsrc port=5600 caps="application/x-rtp,media=video,clock-rate=90000,encoding-name=H264,payload=96" \
  ! rtpjitterbuffer latency=0 drop-on-latency=true ! rtph264depay ! avdec_h264 ! videoconvert ! autovideosink sync=false
# MJPEG (mjpeg mode / test pattern)
gst-launch-1.0 udpsrc port=5600 caps="application/x-rtp,media=video,clock-rate=90000,encoding-name=JPEG,payload=26" \
  ! rtpjitterbuffer latency=0 drop-on-latency=true ! rtpjpegdepay ! jpegdec ! videoconvert ! autovideosink sync=false
```

H.264 streams also work in **QGroundControl**: Application Settings → Video →
*UDP h.264 Video Stream*, port 5600.

### Multiple cameras

Run one streamer per camera on its own port, e.g.
`rov-stream.sh <ip> 5600 /dev/video0` and `rov-stream.sh <ip> 5602 /dev/video2`.
UVC cameras use even-numbered nodes; the odd ones are metadata. Mind the
[USB bandwidth note](#5-cameras).

### Start on boot

```sh
cat > /etc/local.d/rov-stream.start <<'EOF'
#!/bin/sh
# restart the stream if the camera drops out or is unplugged
( while true; do
    sh /media/mmcblk0p1/rov-usb/rov-stream.sh 192.168.2.1 5600 /dev/video0 1280x720 30
    sleep 2
  done ) >> /var/log/rov-stream.log 2>&1 &
EOF
chmod +x /etc/local.d/rov-stream.start
rc-update add local default
lbu commit mmcblk0p1
```

### Keeping latency low

- Pass the camera's compressed format through; only encode on the CPU when
  you must. H.264 cameras give the best latency per bit.
- No queues on the Pi, `sync=false` on both ends and `rtpjitterbuffer
  latency=0` topside. The commands above already do this.
- Use a wired tether at 100 Mbit/s or more. Wi-Fi adds jitter and retries.
- Lower resolution or fps if the topside decoder can't keep up. A
  backlogged decoder is the most common source of "creeping" delay.
- To measure: film a millisecond stopwatch running on the topside screen,
  and photograph the screen showing both the stopwatch and the video. The
  difference is glass-to-glass latency.

## 7. PCIe link stability

Checks the Pi 5 ↔ µPD720201 link at both ends: link state, plus the error
flags, which stay set until cleared.

**Snapshot:**

```sh
DEV=$(lspci -D -d 1912:0014 | cut -d' ' -f1)
RP=$(basename $(dirname $(readlink -f /sys/bus/pci/devices/$DEV)))   # Pi-side root port
pcichk() { for d in $RP $DEV; do echo "== $d"; lspci -vvv -s $d | grep -E 'LnkSta:|DevSta:|UESta:|CESta:'; done; }
pcichk
```

Good: `LnkSta: Speed 5GT/s, Width x1` (no `downgraded`); `DevSta:
CorrErr- NonFatalErr- FatalErr-`; `CESta:` all `-`. A leftover `UnsupReq+`
from boot-time enumeration is harmless.

**Clear, load, recheck:**

```sh
for d in $RP $DEV; do
  setpci -s $d CAP_EXP+0xa.w=0x000f                        # clear DevSta error bits
  setpci -s $d ECAP_AER+0x04.l=0xffffffff ECAP_AER+0x10.l=0xffffffff 2>/dev/null   # clear AER status
done
dmesg -c >/dev/null
```

Then push traffic through the hub for 5–10 minutes on several ports at
once. Use camera streams (§6) and/or bulk reads:
`dd if=/dev/sda of=/dev/null bs=1M count=4000`. Watch from a second
console:

```sh
while sleep 5; do date; pcichk | grep -E '==|LnkSta|CESta'; done
```

Afterwards: `pcichk`, `dmesg | grep -iE 'aer|pcie|xhci|reset|disconnect|error'`.

**Reading the result:**

- **All clean:** the link is stable.
- **`RxErr+`, `BadTLP+`, `BadDLLP+` or `Timeout+`:** errors that
  retransmission corrected. Nothing visibly fails, but the signal margin
  is thin. Suspect the FFC (seating, length, kinks), the reference clock,
  or the layout.
- **Bad:** `NonFatalErr+`/`FatalErr+`, `LnkSta` showing `downgraded` or
  2.5GT/s, `xHCI host controller not responding, assume dead`, or USB
  devices dropping out.

**A/B test at Gen 1:** add `dtparam=pciex1_gen=1` to the card's
`usercfg.txt` (remount rw as in [§2](#2-alpine-basics-persistence)), power
cycle and repeat. If the errors disappear at 2.5 GT/s, it's high-speed
signal margin. Remove the line again afterwards: USB 3 throughput needs
Gen 2, the Pi 5's default.
