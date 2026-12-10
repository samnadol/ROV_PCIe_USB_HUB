# ROV Pi Software Guide

Everything on the Raspberry Pi 5 side once the hub's firmware is in its
flash ([fw.md](fw.md)): the SD-card image, Alpine basics, DHCP networking,
the data partition, cameras, a low-latency video stream, health checks and
monitoring, and PCIe link testing.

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

Options (environment variables for the build script):

- `SSH_KEYS=~/.ssh/id_ed25519.pub` bakes public key(s) into the card for
  root's SSH login (any `authorized_keys`-format file works).
- `ROOT_PASSWORD=...` sets root's password. The build stores only its
  SHA-512 hash, in `rov.conf`. `ROOT_PASSWORD_HASH='$6$...'` passes a ready-made hash instead.
- `SSH_ROOT_PASSWORD=0` makes root's SSH login key-only. The default (`1`)
  also accepts root's password.
- `ROV_HOSTNAME` (default `rov`), `ROV_IP` (`dhcp`, or e.g. `192.168.2.2/24`),
  `ROV_GATEWAY`, `ROV_STREAM_ARGS` (e.g. `--h264`), `ROV_SKIP` (setup
  steps to leave out): defaults for [`rov.conf`](#first-boot). Each can
  also be changed in `rov.conf` after flashing.
- `FIRSTBOOT=0` builds a card that does **not** set itself up (the older
  behaviour: you run `setup-rov.sh` by hand).

```sh
SSH_KEYS=~/.ssh/id_ed25519.pub ROOT_PASSWORD='a strong one' tools/build-sdcard-image.sh build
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
| `rov.conf` | First-boot settings: hostname, network, stream options, root password hash ([First boot](#first-boot)) |
| `rov.apkovl.tar.gz` | Starter config Alpine loads at boot: DHCP, SSH server, your SSH keys, and the one-shot `rov-firstboot` service. The first boot replaces it with the full saved config |
| `rov-firstboot.log` | Appears after the first boot: what the setup did |
| `usercfg.txt` | Under `[pi5]`: `dtparam=pciex1` (enables the PCIe FFC connector) and `usb_max_current_enable=1` (the Pi is powered through the GPIO header, so without it the firmware limits the USB ports to 600 mA). Under `[all]`: `spi1-1cs` + `mcp251xfd` overlays for the Pi Shield's MCP2518FD CAN controller (SPI1, INT on GPIO25, 40 MHz oscillator); without the Shield the driver just fails to probe |
| `cmdline.txt` | Stock line plus `pcie_aspm=off` (PCIe low-power states off; see [§7](#controller-watchdog)). Like `config.txt`, Alpine boot-file upgrades replace it, so re-add it after one |
| `rov-usb/` | Firmware + loader ([fw.md](fw.md#the-offline-kit-rov-usb)), plus: |
| `rov-usb/apks/aarch64/` | Signed offline repo: `pciutils`, `usbutils`, `hwdata`, `v4l-utils`, GStreamer (base/good/bad/ugly, RTSP server, Python bindings), go2rtc, `cyme`, `vcgencmd`, `iperf3`, `fio`, `htop`, `btop`, `stress-ng`, full `dmesg` (`-w` to follow, `-T` for wall-clock times; busybox's has neither), `curl`, full `ip` (`iproute2`; busybox's can't set a CAN bitrate), `can-utils`, `pinctrl` |
| `rov-usb/rov-firstboot.sh` (+ `.initd`) | The unattended first-boot setup ([First boot](#first-boot)) |
| `rov-usb/install-alpine.sh` | Installs everything in `packages.txt` from the card, with no network, and enables the SSH server and the controller watchdog |
| `rov-usb/rov-usb-watchdog.py` (+ `.initd`) | Recovers the uPD720201 automatically if Linux declares it dead ([§7](#controller-watchdog)) |
| `rov-usb/authorized_keys` | Only if built with `SSH_KEYS`: public keys for root's SSH login |
| `rov-usb/sshd_config.d/root-password.conf` | `PermitRootLogin yes`, so root can log in over SSH with its password (left out with `SSH_ROOT_PASSWORD=0`) |
| `rov-usb/rov-stream.py` (+ `.initd`) | Camera server: RTSP + web browser ([§6](#6-low-latency-camera-stream)) |
| `rov-usb/rov-check.py` | Health check, live monitor and status page ([§7](#7-health-check-and-monitoring)) |
| `rov-usb/kmod/<kernel>/uvcvideo.ko` (+ `rov-uvc.initd`) | Camera driver with the USB bandwidth cap, built for the image's kernel ([§5](#usb-bandwidth-cap-until-the-board-respin)) |
| `rov-usb/rov-can.initd` | Brings the Pi Shield's CAN bus (`can0`) up at boot: 500 kbit/s, `restart-ms 100` (same as `x19_can.py setup`). Settings `CAN_BITRATE`, `CAN_RESTART_MS`, `CAN_IFACE` in `/etc/conf.d/rov-can`. Without the Shield it just warns |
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

**The card sets itself up.** Insert it, connect Ethernet, and power on.
Nothing else is needed: no keyboard, monitor or login.

1. Alpine boots with the starter config (`rov.apkovl.tar.gz`): DHCP on
   eth0, hostname `rov`, and the SSH server with your build's keys.
2. The `rov-firstboot` service then runs `setup-rov.sh --yes` in the
   background with the values from `rov.conf`. That installs the packages,
   the SSH settings and the controller watchdog, sets the hostname and
   network, creates `/data` and starts the camera server.
3. When it succeeds, it saves everything with `lbu commit` and removes
   itself. From then on every boot starts the services directly.

It takes about two minutes, most of it formatting `/data`. SSH works during
it. Follow it with `tail -f /var/log/rov-firstboot.log`. Afterwards the log
is also on the card as `rov-firstboot.log`, readable on your computer.

**If it fails**, nothing is saved, so the next boot tries again from the
start. Read `rov-firstboot.log`, fix `rov.conf` (for example
`ROV_SKIP='data'` on a card with no free space), and reboot.

**`rov.conf`** is on the card's `PIBOOT` partition. After flashing, open it
in any text editor on your computer, before the Pi's first boot:

| Setting | Default | Meaning |
|---|---|---|
| `ROV_HOSTNAME` | `rov` | Hostname (sent with DHCP requests) |
| `ROV_IP` | `dhcp` | Or a static address, e.g. `192.168.2.2/24` |
| `ROV_GATEWAY` | empty | For a static address: usually the topside, e.g. `192.168.2.1`. Empty means none |
| `ROV_STREAM_ARGS` | empty | [rov-stream options](#run-it), e.g. `--h264` |
| `ROV_ROOT_PASSWORD_HASH` | from the build | Root's password as a hash: `openssl passwd -6` makes one. Empty means no password |
| `ROV_SKIP` | empty | Setup steps to leave out, e.g. `data` |

Keep the single quotes around each value. An invalid file or hash stops
the setup before it changes anything, and the log says why. `rov.conf` is
read only on the first boot. To apply edits later, on the Pi:
`sh /media/mmcblk0p1/rov-usb/rov-firstboot.sh`.

**Logging in:** `ssh root@rov.local` doesn't work (Alpine has no mDNS).
Find the address in your router's DHCP list under the hostname, or use the
static address. Root logs in with your key, or the password once the setup
has applied it. On the console, root has no password until then.

**By hand instead** (a card built with `FIRSTBOOT=0`, or to change settings
later): `setup-rov.sh` runs every setup step in this guide in order,
asking before each one, then saves with `lbu commit`:

```sh
sh /media/mmcblk0p1/rov-usb/setup-rov.sh
```

| Step | Does | Section |
|---|---|---|
| `packages` | `install-alpine.sh`: offline packages, SSH server, controller watchdog, time sync (`ntpd`) | below |
| `password` | Root password (asked by default only if none is set) | below |
| `hostname` | Hostname sent with DHCP requests | [§3](#3-network-dhcp) |
| `network` | eth0 DHCP or static; defaults to the current setting; applied last | [§3](#3-network-dhcp) |
| `aspm` | `pcie_aspm=off` in the card's `cmdline.txt` (for cards built before it was in the image) | [§7](#controller-watchdog) |
| `data` | `setup-data.sh`: the `/data` partition | [§4](#4-data-partition) |
| `stream` | rov-stream camera server as a boot service, with your options | [§6](#start-on-boot) |
| `go2rtc` | `/etc/rov-stream/go2rtc.yaml` with the WebRTC address (default only with a static IP; never overwrites) | [§6](#configuring-go2rtc) |
| `uvcquirk` | uvcvideo bandwidth quirk, for raw-only cameras (default no) | [§5](#5-cameras) |
| `commit` | `lbu commit`; after a hostname change it also retires the old overlay file | [§2](#2-alpine-basics-persistence) |

Every step is safe to re-run. Without questions:
`setup-rov.sh --yes [--ip 192.168.2.2/24 --gateway 192.168.2.1] [--skip data]`.
Pick steps with `--only network,stream`; `--list` shows them all and
`--help` the options. Over SSH, a changed address is applied after the
commit, so the session can drop safely at the end.

**Step by step**, the same steps one at a time:

```sh
K=/media/mmcblk0p1/rov-usb
sh $K/install-alpine.sh
passwd                  # root password: needed for SSH password login, and before going on a network
lbu commit mmcblk0p1    # keep it all across reboots (§2)
```

`install-alpine.sh` also starts the SSH server (OpenSSH, from the card's
stock boot repo) and enables it at boot. Once the network is up
([§3](#3-network-dhcp)): `ssh root@<pi-address>`. Root can log in with:

- **Its password** (default image). Set it with `passwd` first; an empty
  password is always refused. Anyone on the tether network can try it, so
  use a strong one. This is `rov-usb/sshd_config.d/root-password.conf`, copied to
  `/etc/ssh/sshd_config.d/`. For key-only root login, build with
  `SSH_ROOT_PASSWORD=0`, or on the Pi:
  `rm /etc/ssh/sshd_config.d/root-password.conf && rc-service sshd restart && lbu commit mmcblk0p1`.
- **A key.** Keys come from `rov-usb/authorized_keys` (built in with
  `SSH_KEYS`, or copied onto the `PIBOOT` partition from your Mac after
  flashing). To add one by hand: `vi /root/.ssh/authorized_keys`, then
  `lbu include /root/.ssh && lbu commit mmcblk0p1`.

### Update the kit on an installed card

To pick up a newer kit (new packages, scripts) without reflashing, and
keeping your saved config, replace only the card's `rov-usb/` folder. Every
build signs its repo with a new key, so copy the whole folder, not just the
new `.apk` files. Build first (`tools/build-sdcard-image.sh build`); the
updated kit is `build/stage/rov-usb`.

**Over the network** (the Pi has the network up, and SSH to root works):

```sh
# Pi
mount -o remount,rw /media/mmcblk0p1
# Mac, from firmware/
scp -r build/stage/rov-usb root@<pi-address>:/media/mmcblk0p1/rov-usb.new
# Pi
cd /media/mmcblk0p1/rov-usb.new && sha256sum -c -s SHA256SUMS && echo kit OK
cd /media/mmcblk0p1 && rm -rf rov-usb && mv rov-usb.new rov-usb && cd /
mount -o remount,ro /media/mmcblk0p1
```

**With a card reader:** power the Pi off, put the card in the Mac, and
replace `PIBOOT/rov-usb` with `build/stage/rov-usb`
(`rm -rf /Volumes/PIBOOT/rov-usb && cp -R build/stage/rov-usb /Volumes/PIBOOT/ && dot_clean /Volumes/PIBOOT && diskutil eject /Volumes/PIBOOT`).
Then boot the Pi.

Either way, finish on the Pi:

```sh
sh /media/mmcblk0p1/rov-usb/install-alpine.sh
lbu commit mmcblk0p1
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
themselves. `lbu` only saves `/etc` unless told otherwise, so the setup
scripts `lbu include` the few things they put elsewhere:

| Path | Why |
|---|---|
| `/etc/init.d/rov-stream`, `/etc/init.d/rov-usb-watchdog` | Our service scripts. `apk` marks `/etc/init.d` as "symlinks only" (`@etc/init.d`), so without this `lbu` keeps the runlevel links but not the scripts, and the services don't start after a reboot |
| `/usr/lib/udev/hwdb.bin` | `lsusb` vendor/product names (~0.5 MB in the apkovl) |
| `/root/.ssh` | SSH keys for root |
| `/data/.keep` | Recreates the `/data` mount point at boot: the RAM root starts without it, and the `nofail` mount would otherwise silently fail |

`lbu include -l` lists them. To add them all on a card set up with older
scripts, and save, in one command:

```sh
for f in /etc/init.d/rov-stream /etc/init.d/rov-usb-watchdog; do [ -f $f ] && lbu include $f; done; [ -s /usr/lib/udev/hwdb.bin ] && lbu include /usr/lib/udev/hwdb.bin; [ -d /root/.ssh ] && lbu include /root/.ssh; grep -q '^LABEL=ROVDATA ' /etc/fstab && { mkdir -p /data && touch /data/.keep && lbu include /data/.keep; }; lbu commit mmcblk0p1
```

(`setup-rov.sh --only commit` does the same.)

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

Optional: a hostname, sent with DHCP requests:

```sh
setup-hostname rov && hostname -F /etc/hostname && lbu commit mmcblk0p1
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
stops the boot. It also saves `/data/.keep` with `lbu include`, which
recreates the mount point at boot ([§2](#2-alpine-basics-persistence)).
It's safe to re-run. Formatting 60 GB takes a minute or two.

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

### USB bandwidth cap (until the board respin)

**The limit:** the uPD720201 schedules all four of its USB 2.0 ports against
**one** shared periodic budget: 80% of a single 480 Mbit/s bus. You can see it
in `/sys/kernel/debug/usb/xhci/0001:01:00.0/port_bandwidth/HS_BW` (mount
debugfs first): every USB 2.0 port (xHCI ports 5–8) reports the same free
figure, even with nothing plugged in. UVC cameras reserve their slot when they
start streaming, and they ask for far more than they use. The exploreHD asks
for 1600 B per 125 µs microframe for H.264, which is 12.8 MB/s, but sends
about 1.3 MB/s. The Innomaker asks for 2400 B in every MJPEG mode. With the
stock driver, only two cameras fit, and a third fails with
`Not enough bandwidth for altsetting N`.

**The workaround:** the image ships `uvcvideo` with a small patch
(`tools/uvc-bwcap/patch_uvc.py`). It adds two parameters that cap the slot a
stream may reserve. The driver then picks the smallest altsetting that covers
the cap:

| Parameter (`/etc/conf.d/rov-uvc`) | Default | Applies to |
|---|---|---|
| `UVC_BANDWIDTH_CAP_H264` | 800 | H.264 streams (exploreHD) |
| `UVC_BANDWIDTH_CAP` | 0 (off) | every other format (MJPEG, YUYV) |

exploreHD H.264, both cameras at once:

| Cap | 720p / 1080p @30 |
|---|---|
| 800 B (alt 3) | full 30 fps, no damaged frames from the cap: ~13.4% of the microframe each, including overhead. **5 exploreHDs fit**: with five streaming, 13% is left, just short of a sixth |
| 256 B (alt 2) | about 20–25 fps: the camera skips frames it can't send in time |
| 128 B (alt 1) | about 11 fps |

With the default caps, two exploreHDs plus the Innomaker stream together at
full rate, with 13% of the budget left.

- **Boot:** the `rov-uvc` service loads the patched module before
  `rov-stream` starts, but only if the kit has one built for the running
  kernel (`rov-usb/kmod/$(uname -r)/`). Otherwise the stock driver stays.
- **Status:** `rov-check.py` shows *bandwidth cap* (OK = patched driver active).
- **Changing the caps:** edit `/etc/conf.d/rov-uvc`, then
  `rc-service rov-uvc restart` (the caps are live, with no driver reload) and
  `rc-service rov-stream restart`. Save with `lbu commit mmcblk0p1`.
- **The build:** `tools/build-sdcard-image.sh` builds the module for the
  image's own kernel with `tools/uvc-bwcap/build.sh`. That prepares the
  matching Alpine kernel tree in the Docker volume `rov-kbuild` (about 10 min
  the first time), and checks the result against the stock module's version
  string and symbol checksums. `UVC_BWCAP=0` skips it. An Alpine kernel
  update needs a rebuilt image or kit; until then the stock driver loads.
- **Caution:** a cap below what a camera really sends loses frames. Check
  new camera models first, with `rov-check` and the frame rate.

## 6. Low-latency camera stream

The Pi runs a **camera server**, and viewers connect to it whenever they
like. Nothing on the Pi needs to know the topside's address.

| Viewer | URL |
|---|---|
| Any web browser, all cameras | `http://<pi>:8080/multiview`: every camera in one grid ([Viewing](#viewing)) |
| Any web browser | `http://<pi>:1984/`: lists the cameras; click **stream** |
| VLC, ffplay, GStreamer, QGroundControl | `rtsp://<pi>:8554/cam0`, `cam1`, … |
| Health/status page | `http://<pi>:8080/` ([§7](#7-health-check-and-monitoring)) |

`rov-stream.py` is a GStreamer RTSP server. It opens each camera **once**
and shares it with every viewer. It passes the camera's own H.264 or MJPEG
through untouched and only encodes on the CPU for raw-only cameras. With
`--h264`, every camera comes out as H.264: MJPEG cameras are then
transcoded on the CPU (see [below](#h264-from-every-camera)). Browser
viewing goes through [go2rtc](https://github.com/AlexxIT/go2rtc), which
`rov-stream.py` starts automatically. go2rtc pulls from the RTSP server
only while someone is watching, and plays H.264 over WebRTC/MSE and MJPEG
as MJPEG.

### Run it

```sh
python3 $K/rov-stream.py                             # every UVC camera → cam0, cam1, … at 1280x720@30
python3 $K/rov-stream.py --size 1920x1080 --fps 30
python3 $K/rov-stream.py bow=usb:5-1.1 aft=usb:5-2.1:640x480@30:mjpeg   # named, per-camera settings
python3 $K/rov-stream.py --h264                      # H.264 from every camera (MJPEG ones transcoded)
```

It prints the URLs for each camera, for example:

```
rtsp://192.168.2.2:8554/cam0       usb 5-1.1 (exploreHD USB Camera: exploreHD), now /dev/video3  1280x720@30  h264
rtsp://192.168.2.2:8554/cam1       usb 5-2.1 (Innomaker-U20CAM-1080p-S1: Inno), now /dev/video6  1280x720@30  mjpeg
browser: http://192.168.2.2:1984/
status:  http://192.168.2.2:8080/
```

- **One stream per camera:** `cam0`, `cam1`, … are numbered in USB port
  order (`5-1.1` is the camera on hub 1, port 1), so a camera keeps its
  name as long as it stays on its port. A camera with several video nodes
  gets its best format: the exploreHD has MJPEG/YUYV on one node and H.264
  on another, and streams H.264.
- **Re-plugging:** streams follow the camera's USB port, not its
  `/dev/videoN`. If a camera drops off the bus and comes back under new
  nodes, the next viewer to connect gets it again, with no restart; the log
  says `cam0: USB 5-1.1 is now /dev/video2`. While it's gone, viewers get
  an error. A camera that wasn't there at startup needs a restart
  (`rc-service rov-stream restart`).
- **Camera spec:** `NAME=DEVICE[:WxH[@FPS]][:MODE]`, with `DEVICE` = `usb:PORT`
  (the ports are printed at startup and on the status page) or `/dev/videoN`
  (also followed by its USB port), and `MODE` = `auto` (default), `h264`,
  `mjpeg`, `transcode` or `encode`. The size and fps must be ones the camera offers in
  that format (`v4l2-ctl -d /dev/video0 --list-formats-ext`).
- **Options:**
  - `--port` sets the RTSP port (default 8554).
  - `--status` sets the status page port (default 8080; `0` turns it off).
  - `--web-config` sets the go2rtc override file (default
    `/etc/rov-stream/go2rtc.yaml`; see [Configuring go2rtc](#configuring-go2rtc)).
  - `--web` sets the browser port (default 1984; `0` turns go2rtc off).
  - `--h264` makes `auto` deliver H.264 from every camera (below).
  - `--kbps` sets the H.264 bitrate for `encode` and `transcode` (default 4000).
  - `--wait` is how many seconds to wait for cameras at startup (default 30).
- **Ports:** TCP 1984 (browser), TCP 8555 and UDP 8555 (WebRTC),
  TCP 8554 plus UDP for RTP (RTSP), and TCP 8080 (status page; `--status 0`
  turns it off). Alpine has no firewall by default.

### H.264 from every camera

| Camera outputs | `auto` | `auto` with `--h264` |
|---|---|---|
| H.264 (hardware encoder in the camera) | passed through | passed through |
| MJPEG | passed through | **transcoded**: decoded and re-encoded with x264 on the CPU |
| Raw only (YUYV) | encoded with x264 | encoded with x264 |

H.264 needs about a tenth of MJPEG's bandwidth, and QGroundControl only
plays H.264. The cost is CPU: the Pi 5 has no hardware H.264 encoder
(and no hardware JPEG decoder), so each transcoded camera costs a JPEG decode plus an
x264 encode for every frame, and adds the time those take to the latency. Watch `top` while adding
cameras. Lower `--size`/`--fps`, or mix modes per camera
(`aft=usb:5-2.1:transcode`), if the Pi can't keep up.

The x264 settings are fixed for latency: `ultrafast` preset,
`zerolatency` tune, baseline profile, a keyframe every second.

### Configuring go2rtc

You don't run or configure go2rtc separately. `rov-stream.py` writes its
config at each start (one go2rtc stream per camera, pointing at the RTSP
server; go2rtc's own RTSP server turned off because `rov-stream.py` owns
port 8554) and starts it.

For your own settings, create **`/etc/rov-stream/go2rtc.yaml`**. go2rtc
merges it on top of the generated config, so you only list what you change.
`--web-config PATH` uses a different file. A good starting point on the
ROV:

```yaml
webrtc:
  candidates:
    - 192.168.2.2:8555      # the Pi's tether address (use a static IP, §3)
  ice_servers: []           # no internet on the tether: skip public STUN servers
api:
  username: rov             # optional login for the browser page and API
  password: change-me
streams:                    # optional: extra sources served by go2rtc directly,
  bow-ip: rtsp://192.168.2.50:554/stream1    # e.g. an IP camera
```

```sh
mkdir -p /etc/rov-stream && vi /etc/rov-stream/go2rtc.yaml
rc-service rov-stream restart && lbu commit mmcblk0p1
```

What each part does:
- **`webrtc.candidates`** tells browsers which address to send WebRTC video
  to. Without it, WebRTC may not connect on an isolated tether, and the
  player quietly falls back to MSE, which has slightly more delay. Force a
  mode with `http://<pi>:1984/stream.html?src=cam0&mode=webrtc` (or `mse`
  or `mjpeg`) to compare them.
- **`ice_servers: []`** stops go2rtc trying to reach public STUN servers,
  which can't work without internet.
- **`username`/`password`** protect the page and API from other machines
  on the network. Requests from the Pi itself are always allowed.
- **`streams`** can add sources that go2rtc serves directly, without
  `rov-stream.py`.
- **WebRTC ports:** TCP and UDP 8555 must be reachable from the topside.

### Start on boot

```sh
cp $K/rov-stream.initd /etc/init.d/rov-stream && chmod +x /etc/init.d/rov-stream
lbu include /etc/init.d/rov-stream    # lbu saves only symlinks in /etc/init.d otherwise
echo 'ROV_STREAM_ARGS="--size 1280x720 --fps 30"' > /etc/conf.d/rov-stream   # optional
rc-update add rov-stream default
rc-service rov-stream start
lbu commit mmcblk0p1
```

OpenRC's `supervise-daemon` restarts it if it ever exits. The log is in
`/var/log/rov-stream.log`.

### Viewing

**All cameras at once:** `http://<pi>:8080/multiview` (also linked as *all
cameras* on the status page). It's a grid sized to the number of cameras,
each tile labelled with its name, model and USB port:
- **Enlarge one:** click a tile, or press its number (1–9). Click again or
  press `Esc` for the grid. `F` toggles fullscreen.
- **Players:** each tile is go2rtc's own player (WebRTC for H.264, MJPEG for
  MJPEG cameras), so it behaves like the single-camera page.
- **Staggered start:** the tiles start 1 s apart. The player opens MSE and
  WebRTC in parallel and switches to WebRTC once it delivers video. When
  every tile connected at once, one random tile sometimes stayed on the
  buffered MSE stream, with extra latency. To pin one mode for every tile
  instead, use `multiview?mode=webrtc` (or `mse`, `mjpeg`).
- **Reload:** each tile has a ↻ button (or Shift + its number) that restarts
  just that player, for a stream that didn't load. **reload all** restarts
  them all, staggered.
- **Exposure:** each tile's button shows the camera's mode (*auto*, or
  *33 ms*) and toggles it. The bar has **33 ms exposure (all)** and **auto
  exposure (all)**. 33 ms is manual exposure at the longest time that keeps
  30 fps (`exposure_time_absolute=330`), which brightened the exploreHD from
  38/255 to 112 under ceiling lights. It sets the camera itself, so every
  viewer sees it. It resets to the camera's default when the camera
  re-enumerates (replug, controller recovery) and on reboot. Behind it is
  `POST /api/exposure?cam=cam0|all&mode=manual|auto` (no authentication, like
  the rest of the status page).
- **Updates:** the grid follows the cameras `rov-stream` serves, checking every
  10 s, and needs go2rtc (`--web`, default 1984).
- **Load:** every tile streams all the time, so the grid pulls every camera
  over the network at once (about 10 Mbit/s per exploreHD in H.264; see the
  tether note in `PLANS.md`).

**Browser:** open `http://<pi>:1984/`, then click **stream** next to a
camera. To go straight to one camera, use
`http://<pi>:1984/stream.html?src=cam0`. For a bare MJPEG feed (an `<img>`
tag, or an MJPEG camera), use `http://<pi>:1984/api/stream.mjpeg?src=cam0`.
No internet is needed, because the viewer page is built into go2rtc.

**Lowest latency (RTSP):**

```sh
# GStreamer
gst-launch-1.0 rtspsrc location=rtsp://<pi>:8554/cam0 latency=0 ! decodebin ! videoconvert ! autovideosink sync=false
# ffplay
ffplay -fflags nobuffer -flags low_delay -framedrop -rtsp_transport udp rtsp://<pi>:8554/cam0
```

- **QGroundControl:** Application Settings → Video → *RTSP Video Stream*,
  URL `rtsp://<pi>:8554/cam0`. This works for H.264 cameras.
- **VLC:** Media → Open Network Stream. Set *Network caching* to about
  50 ms under Show more options, because VLC's default adds about 1 s.

### Keeping latency low

- **Passthrough:** use the camera's compressed format and only encode on
  the CPU when you must. H.264 cameras give the best latency per bit.
- **Viewer:** use RTSP with `latency=0` (GStreamer) or `nobuffer`
  (ffplay) for the lowest delay. In a browser, WebRTC is lowest; MSE and
  MJPEG add a little buffering.
- **Tether:** use a wired link at 100 Mbit/s or more. Wi-Fi adds jitter and
  retries.
- **Decoder:** lower the resolution or fps if the viewer's decoder can't
  keep up. A backlogged decoder is the most common source of "creeping"
  delay.
- **Measuring:** film a millisecond stopwatch running on the topside
  screen, and photograph the screen showing both the stopwatch and the
  video. The difference is glass-to-glass latency.

## 7. Health check and monitoring

### One-shot report

```sh
python3 $K/rov-check.py
```

This prints PASS/WARN/FAIL for everything between the Pi and the cameras,
and exits with 0 (all OK), 1 (warnings) or 2 (failures):

| Group | What it checks |
|---|---|
| PCIe | Controller present and driver bound. Link speed and width vs. the maximum, flagging `DOWNGRADED`. PCIe errors at both the hub and the Pi's port: the kernel's AER counts per error type (correctable such as `BadTLP`/`ReplayTimeout` → WARN, uncorrectable such as `CompletionTimeout` → FAIL), plus any error bits still latched in the AER registers that the kernel never logged. *Error reporting* shows whether the Pi's port reports errors to the kernel at all ([Controller watchdog](#controller-watchdog)). Needs root |
| Firmware | SPI flash detected (SST25VF512A / MX25V5126F), firmware version, and whether it **booted from the flash** or was uploaded by the host |
| USB | Root hubs, hub chips found (X19: 4× USB2422; dev: USB2514), every device with port, speed, power and driver. Cameras or hubs stuck at full speed (12M) are flagged |
| Cameras | Each UVC camera (`cam0`, `cam1`, … in USB port order, as `rov-stream.py` numbers them), its port and speed, the best size/fps per format across all its video nodes (H.264 first), and the nodes |
| Kernel log | Counts since boot of: xHCI died, PCIe errors, link down, under-voltage, over-current, enumeration errors, USB resets and disconnects |
| Pi power | Under-voltage, throttling (now and since boot), the 5 V input voltage (Pi 5 PMIC) and SoC temperature |
| Services | Whether the RTSP, browser and status ports are listening, and the Pi's IP |

It only reads; it never writes to the chip. `--json` gives the same report
in machine-readable form.

### Live monitor and soak tests

```sh
python3 $K/rov-check.py --watch                       # print changes every 2 s
python3 $K/rov-check.py --watch 5 --log /data/soak-$(date +%F).log
```

After the first full report, it prints only what changes, with a timestamp:
- PCIe error counters going up, or the link renegotiating
- devices connecting and disconnecting
- cameras appearing and disappearing
- under-voltage and throttling events
- the camera server (`rov-stream.py`) stopping, starting or restarting
- every new matching kernel message

For a soak test, start it with `--log` on `/data`, then load the hub for an
hour or more: all cameras streaming, plus the `fio` and `stress-ng` loads
below. Afterwards, `grep -E 'WARN|FAIL' /data/soak-*.log` shows anything
that went wrong.

### Status page in the browser

`rov-stream.py` also serves the report at **`http://<pi>:8080/`**. It
refreshes every 2 s and links to the video page. The header shows how long
the Pi and the camera server have been up; a short camera-server uptime
means it restarted (see `/var/log/rov-stream.log`). Turn it off with
`--status 0`, or run it on its own with `python3 $K/rov-check.py --serve 8080`.
`http://<pi>:8080/api/status` returns the same data as JSON (uptimes under
`uptime`, in seconds and as text).

### Controller watchdog

If PCIe errors stall the uPD720201, the kernel logs
`xHCI host controller not responding, assume dead` / `HC died` and drops
every hub and camera. The chip stays on PCIe, though, and a PCI remove +
rescan brings everything back in about a second with no power cycle.

The `rov-usb-watchdog` service (installed and enabled by
`install-alpine.sh`) watches the kernel log and does this automatically,
then restarts `rov-stream` so the cameras are opened again. Its log is
`/var/log/rov-usb-watchdog.log`. Each recovery also goes to the kernel log
(`dmesg | grep rov-usb-watchdog`), where `rov-check.py` counts it as
*Controller auto-recovered*. To recover by hand:

```sh
python3 $K/rov-usb-watchdog.py --recover
```

**PCIe errors in the kernel log.** The kernel's AER driver runs on the
Pi 5's PCIe port, but the port's own error reporting (the Device Control
register) is off. So link errors the port detects never reach the driver,
and `dmesg` stays silent. At startup, and after each recovery, the watchdog
turns it on for the port above the uPD720201. It also logs that it did, as
`rov-usb-watchdog: 0001:00:00.0: PCIe error reporting enabled`. Every
corrected error then shows up as:

```
pcieport 0001:00:00.0: AER: Multiple Correctable error message received from 0001:00:00.0
pcieport 0001:00:00.0: PCIe Bus Error: severity=Correctable, type=Data Link Layer, (Receiver ID)
pcieport 0001:00:00.0:    [ 6] BadTLP
xhci-pci-renesas 0001:01:00.0:    [ 8] Rollover
xhci-pci-renesas 0001:01:00.0:    [12] Timeout
```

Follow them with `dmesg -w | grep -A4 AER`. The running totals per error
type are in `/sys/bus/pci/devices/0001:0{0:00,1:00}.0/aer_dev_correctable`,
which `rov-check.py` shows. The kernel logs at most 10 reports per 1.25 s
per device (`aer/correctable_ratelimit_*` in the same directory), so a burst
of errors can't flood the log; the counters still count every error. By
hand, without the watchdog:
`setpci -s 0001:00:00.0 CAP_EXP+0x8.w=000f:000f`. That setting is lost at
reboot.

A recovery is a symptom, not a fix: the video drops out for a few seconds.
Check the PCIe error counters ([§8](#8-pcie-link-stability-manual)) if it
happens. The image also boots with `pcie_aspm=off`, which avoids a known
Pi 5 + uPD720201 hang on PCIe low-power transitions. On the X19 test board
(2026-12-02), ASPM made no difference to its corrected-error rate, but it
is cheap insurance.

### Extra tools (all on the card)

| Tool | Use |
|---|---|
| `cyme --tree` | A clearer `lsusb -t`: shows speed, power and driver for each port. `cyme --tree --verbose` shows more detail |
| `vcgencmd get_throttled`, `vcgencmd pmic_read_adc` | Pi 5 throttling flags, and every PMIC voltage and current, including `EXT5V_V` |
| `iperf3` | Tether bandwidth. Run `iperf3 -s` on the Pi and `iperf3 -c <pi>` (or `-R` for Pi → topside) on the topside. Video needs headroom above the stream bitrates |
| `fio` | USB storage throughput through the hub, e.g. `fio --name=r --filename=/dev/sda --rw=read --bs=1M --size=2G --direct=1 --readonly` (read-only, safe) |
| `htop`, `btop` | CPU load per process. `encode`-mode cameras use the CPU; passthrough ones barely do |
| `stress-ng` | Heat and power load: `stress-ng --cpu 4 --timeout 30m --metrics-brief`. Run it alongside `rov-check --watch` to see whether the 5 V input sags or the Pi throttles under full load |
| `candump`, `cansend` | Pi Shield CAN bus (`can-utils`). `can0` comes up at boot (`rov-can`; `rc-service rov-can restart` to redo it). Watch the bus: `candump -t a can0`; state and error counters: `ip -details -s link show can0`. No `can0` at all: `dmesg \| grep mcp251xfd` |
| `pinctrl` | Read or set GPIO pins, e.g. `pinctrl get 18-21,25` (the Shield's SPI1 and CAN interrupt pins). `x19_can.py monitor` uses it to blink the Shield's LED |
| `bigclock` | A large, smooth clock (time, date, weekday and timezone) centred in the terminal, scaled to its size. `--utc`, `--no-date` (bigger), `--ascii`; Ctrl-C quits. Installed as `/usr/local/bin/bigclock` by `install-alpine.sh` (saved with `lbu`). The Pi's clock comes from the network, since it has no battery-backed RTC by default (`ntpd`, enabled by `install-alpine.sh`; one-off: `ntpd -q -n -p pool.ntp.org`) |

## 8. PCIe link stability (manual)

`rov-check.py` covers this automatically. These are the raw commands
behind it, for when you want to look at the registers yourself. They check
the Pi 5 ↔ µPD720201 link at both ends: link state, plus the error flags,
which stay set until cleared.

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
once. Use camera streams (§6) and/or bulk reads (or run the soak test in §7):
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
