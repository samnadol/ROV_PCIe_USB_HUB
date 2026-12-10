#!/usr/bin/env python3
"""Low-latency camera server for the ROV Pi: RTSP + web browser.

Serves every UVC camera at
    rtsp://<pi>:8554/camN      VLC, ffplay, GStreamer, QGroundControl
    http://<pi>:1984/          any web browser (via go2rtc: WebRTC/MSE for
                               H.264, MJPEG for MJPEG cameras)
    http://<pi>:8080/          hub/link/USB/camera health page (rov-check.py)
    http://<pi>:8080/multiview every camera in one grid
Viewers connect whenever they like; each camera is opened once and shared
by all viewers.

One stream per physical camera, numbered in USB port order (cam0 is the
camera on the lowest hub port). A camera with several video nodes (e.g. the
exploreHD: MJPEG/YUYV on one, H.264 on another) gets its best one. Streams
follow the camera's USB port, not its /dev/videoN: if it drops off the bus
and comes back under a new node, the next viewer gets it again.

    python3 rov-stream.py                       # all UVC cameras, 1280x720@30
    python3 rov-stream.py --size 1920x1080 --fps 30
    python3 rov-stream.py --h264                # H.264 from every camera (MJPEG ones transcoded)
    python3 rov-stream.py bow=usb:5-1.1 aft=usb:5-2.1:640x480@30:mjpeg
    python3 rov-stream.py cam0=/dev/video0      # a node; still followed by USB port

Camera spec: NAME=DEVICE[:WxH[@FPS]][:MODE], DEVICE = usb:PORT (see
cameras listed at startup) or /dev/videoN, MODE = auto|h264|mjpeg|transcode|encode.
auto picks, in order of preference:
  h264      camera outputs H.264  -> passed through (no CPU, lowest bandwidth)
  mjpeg     camera outputs MJPEG  -> passed through (lowest latency)
  encode    raw-only camera       -> x264 ultrafast/zerolatency on the CPU
                                     (the Pi 5 has no hardware H.264 encoder)
With --h264, auto delivers H.264 from every camera instead: H.264 cameras
are still passed through, MJPEG cameras are decoded and re-encoded with x264
(transcode), raw cameras are encoded. Transcoding costs CPU (JPEG decode +
x264 for every frame): check the load with top before adding cameras.
"""
import argparse
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstRtspServer", "1.0")
from gi.repository import GLib, Gst, GstRtspServer  # noqa: E402


def v4l2(dev, *args):
    try:
        return subprocess.run(["v4l2-ctl", "-d", dev, *args], capture_output=True,
                              text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


CAMERAS_JSON = "/tmp/rov-stream-cameras.json"
COMPRESSED = {"H264", "HEVC", "MJPG", "JPEG", "MPEG", "MPG4"}
WANT = {"h264": "H264", "mjpeg": "MJPG", "transcode": "MJPG", "encode": "raw"}


def has_fmt(fmts, want):
    return bool(fmts - COMPRESSED) if want == "raw" else want in fmts


def usb_port(dev):
    """USB port path of a video node's camera, e.g. '5-1.1', or None."""
    iface = os.path.realpath(f"/sys/class/video4linux/{os.path.basename(dev)}/device")
    port = os.path.basename(os.path.dirname(iface))
    return port if re.fullmatch(r"\d+-[\d.]+", port) else None


def port_key(port):
    return [int(x) for x in re.findall(r"\d+", port)]


def uvc_nodes():
    """UVC capture nodes as (dev, usb port, formats, card name). Skips UVC
    metadata nodes and the Pi 5's own camera/ISP nodes (rp1-cfe, pispbe)."""
    nodes = []
    for dev in sorted(glob.glob("/dev/video*"), key=lambda d: int(re.sub(r"\D", "", d) or 0)):
        info = v4l2(dev, "--info")
        if "uvcvideo" not in info:
            continue
        fmts = set(re.findall(r"'(\w+)'", v4l2(dev, "--list-formats")))
        if not fmts:
            continue  # metadata node
        card = re.search(r"Card type\s*:\s*(.+)", info)
        nodes.append((dev, usb_port(dev), fmts, card.group(1).strip() if card else "?"))
    return nodes


def cameras():
    """Physical cameras as (usb port, card name, formats of all its nodes),
    in USB port order."""
    cams = {}
    for dev, port, fmts, card in uvc_nodes():
        if port:
            cams.setdefault(port, [card, set()])[1].update(fmts)
    return [(port, card, fmts) for port, (card, fmts) in sorted(cams.items(), key=lambda c: port_key(c[0]))]


def find_node(port, want):
    """Current /dev/videoN of the camera on this USB port that offers want."""
    for dev, p, fmts, _ in uvc_nodes():
        if p == port and has_fmt(fmts, want):
            return dev
    return None


def pick_mode(fmts, prefer_h264=False):
    if "H264" in fmts:
        return "h264"
    if "MJPG" in fmts:
        return "transcode" if prefer_h264 else "mjpeg"
    return "encode"


def x264(fps, kbps):
    # baseline profile (browsers, QGC) is 4:2:0 only: convert to I420
    # explicitly rather than relying on caps negotiation to find it
    return (f"videoconvert ! video/x-raw,format=I420 "
            f"! x264enc tune=zerolatency speed-preset=ultrafast bitrate={kbps} key-int-max={fps} "
            f"! video/x-h264,profile=baseline ! rtph264pay name=pay0 pt=96 config-interval=-1")


def pipeline(dev, w, h, fps, mode, kbps):
    caps = f"width={w},height={h},framerate={fps}/1"
    src = f"v4l2src device={dev} do-timestamp=true"
    # A queue right after v4l2src, so its thread only collects frames. Without
    # one it also does all the work downstream and misses camera frames: the
    # exploreHD's H.264 dropped from 30 to 18.6 fps, and every missing H.264
    # frame breaks decoding until the next keyframe. H.264 must not drop, so
    # that queue isn't leaky; the others drop the oldest frame instead of
    # adding delay when the consumer (or the CPU encoder) falls behind.
    lossless = "queue"
    leaky = "queue leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0"
    if mode == "h264":
        # "headers": CameraFactory strips repeated SPS/PPS here (see strip_repeated_headers)
        return (f"{src} ! video/x-h264,{caps} ! {lossless} ! h264parse name=headers config-interval=-1 "
                f"! video/x-h264,stream-format=byte-stream,alignment=au "
                f"! rtph264pay name=pay0 pt=96 config-interval=-1")
    if mode == "mjpeg":
        # RTP/JPEG carries 4:2:0/4:2:2 only; UVC MJPEG is 4:2:2
        return f"{src} ! image/jpeg,{caps} ! {leaky} ! rtpjpegpay name=pay0 pt=26"
    if mode == "transcode":
        return f"{src} ! image/jpeg,{caps} ! {leaky} ! jpegdec ! {x264(fps, kbps)}"
    if mode == "encode":
        return f"{src} ! video/x-raw,{caps} ! {leaky} ! {x264(fps, kbps)}"
    raise SystemExit(f"unknown mode {mode}")


def nal_units(data):
    """(offset of start code, NAL type) for each Annex B NAL unit in data."""
    i = data.find(b"\x00\x00\x01")
    while 0 <= i < len(data) - 3:
        yield i, data[i + 3] & 0x1F
        i = data.find(b"\x00\x00\x01", i + 3)


def strip_repeated_headers(pad, info):
    """Pad probe: drop the SPS/PPS that some cameras (the exploreHD) repeat in
    front of every frame, keeping them only on keyframes. Browsers' WebRTC
    H.264 decoders (seen with Firefox) restart on each SPS and then show
    nothing until the next keyframe: about 1 fps. MSE and RTSP players don't
    care. Non-keyframes are passed on from their first slice (a sub-buffer,
    no copy); everything else unchanged."""
    buf = info.get_buffer()
    if not buf.has_flags(Gst.BufferFlags.DELTA_UNIT):
        return Gst.PadProbeReturn.OK
    head = buf.extract_dup(0, min(buf.get_size(), 512))
    cut, headers = None, False
    for off, typ in nal_units(head):
        if typ in (7, 8):
            headers = True
        elif typ in (1, 5):
            cut = off
            break
    peer = pad.get_peer()
    if not headers or not cut or peer is None:
        return Gst.PadProbeReturn.OK
    copy = (Gst.BufferCopyFlags.FLAGS | Gst.BufferCopyFlags.TIMESTAMPS
            | Gst.BufferCopyFlags.META | Gst.BufferCopyFlags.MEMORY)  # GST_BUFFER_COPY_ALL
    out = buf.copy_region(copy, cut, buf.get_size() - cut)
    # copy_region keeps PTS/DTS only for regions starting at offset 0
    out.pts, out.dts, out.duration = buf.pts, buf.dts, buf.duration
    peer.chain(out)
    return Gst.PadProbeReturn.DROP


class CameraFactory(GstRtspServer.RTSPMediaFactory):
    """Builds the camera pipeline when the first viewer connects, using the
    camera's current /dev/videoN for its USB port (nodes change when a camera
    re-enumerates). No camera there: the viewer gets 503, and the next one
    tries again."""

    def __init__(self, name, port, want, w, h, fps, mode, kbps, dev=None):
        super().__init__()
        self.name, self.port, self.want, self.dev = name, port, want, dev
        self.args = (w, h, fps, mode, kbps)
        self.element = None
        self.set_shared(True)  # one camera pipeline shared by all viewers

    def do_create_element(self, url):
        dev = find_node(self.port, self.want) if self.port else self.dev
        if not dev:
            print(f"{self.name}: no camera with {self.want} on USB port {self.port} right now", flush=True)
            return None
        if dev != self.dev:
            print(f"{self.name}: USB {self.port} is now {dev}", flush=True)
            self.dev = dev
        try:
            # Keep our own reference while handing it to the server: a Python
            # vfunc returning an object nothing else holds makes PyGObject add
            # a reference that is never dropped (one leaked pipeline per
            # session). Replaced, and so released, at the next session.
            self.element = Gst.parse_launch(f"( {pipeline(dev, *self.args)} )")
            parse = self.element.get_by_name("headers")
            if parse:
                parse.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, strip_repeated_headers)
            return self.element
        except GLib.Error as e:
            print(f"{self.name}: pipeline error: {e.message}", flush=True)
            return None


def parse_spec(spec, size, fps):
    m = re.fullmatch(r"([\w-]+)=(usb:[\d.-]+|[^:]+)(?::(\d+)x(\d+)(?:@(\d+))?)?(?::(\w+))?", spec)
    if not m:
        raise SystemExit(f"bad camera spec {spec!r} (NAME=DEVICE[:WxH[@FPS]][:MODE])")
    name, dev, w, h, f, mode = m.groups()
    dw, dh = size
    return name, dev, int(w or dw), int(h or dh), int(f or fps), mode or "auto"


def local_ips():
    out = subprocess.run(["ip", "-4", "-o", "addr"], capture_output=True, text=True).stdout
    ips = [ip for ip in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out) if not ip.startswith("127.")]
    return ips or ["<pi-ip>"]


def start_web(port, rtsp_port, names, override):
    """go2rtc pulls each RTSP mount on demand and serves it to browsers.
    The generated config is rebuilt on every start; put your own settings
    (WebRTC candidates, auth, extra streams) in the override file, which
    go2rtc merges on top."""
    exe = shutil.which("go2rtc")
    if not exe:
        print("go2rtc not installed: browser viewing disabled", flush=True)
        return None
    cfg = "/tmp/rov-stream-go2rtc.yaml"
    with open(cfg, "w") as fh:
        fh.write("log:\n  level: warn\n")
        fh.write(f'api:\n  listen: ":{port}"\n')
        fh.write('rtsp:\n  listen: ""\n')          # ours already owns RTSP
        fh.write('webrtc:\n  listen: ":8555"\n')
        fh.write("streams:\n")
        for n in names:
            fh.write(f"  {n}: rtsp://127.0.0.1:{rtsp_port}/{n}\n")
    cmd = [exe, "-config", cfg]
    if override and os.path.exists(override):
        cmd += ["-config", override]
        print(f"go2rtc overrides: {override}", flush=True)
    return subprocess.Popen(cmd)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cams", nargs="*", help="NAME=DEVICE[:WxH[@FPS]][:MODE]; default: every UVC camera")
    ap.add_argument("--port", type=int, default=8554)
    ap.add_argument("--size", default="1280x720", help="default WxH (default 1280x720)")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--kbps", type=int, default=4000, help="H.264 bitrate for encode/transcode modes")
    ap.add_argument("--h264", action="store_true",
                    help="H.264 from every camera: transcode MJPEG cameras on the CPU (auto mode)")
    ap.add_argument("--wait", type=int, default=30, help="seconds to wait for cameras at startup")
    ap.add_argument("--web", type=int, default=1984, help="browser viewer port (go2rtc); 0 = off")
    ap.add_argument("--status", type=int, default=8080, help="health status page port (rov-check.py); 0 = off")
    ap.add_argument("--web-config", default="/etc/rov-stream/go2rtc.yaml",
                    help="extra go2rtc config merged on top, if it exists")
    a = ap.parse_args()
    size = tuple(int(x) for x in a.size.split("x"))

    found = []
    for _ in range(max(a.wait, 1)):
        found = cameras()
        if found or a.cams:
            break
        time.sleep(1)
    by_port = {port: (card, fmts) for port, card, fmts in found}
    if a.cams:
        specs = [parse_spec(s, size, a.fps) for s in a.cams]
    else:
        specs = [(f"cam{i}", f"usb:{port}", size[0], size[1], a.fps, "auto") for i, (port, _, _) in enumerate(found)]
        if not found:
            print("no UVC cameras found: nothing to serve until a restart with cameras attached", flush=True)

    Gst.init(None)
    server = GstRtspServer.RTSPServer()
    server.set_address("0.0.0.0")
    server.set_service(str(a.port))
    mounts = server.get_mount_points()
    ips = local_ips()
    names, published = [], []
    for name, dev, w, h, fps, mode in specs:
        port, fixed = (dev[4:], None) if dev.startswith("usb:") else (usb_port(dev), dev)
        if port:
            card, fmts = by_port.get(port, ("?", set()))
            if fixed:  # a /dev/videoN spec: that node's formats decide auto
                fmts = next((f for d, _, f, _ in uvc_nodes() if d == fixed), fmts)
            if mode == "auto":
                mode = pick_mode(fmts, a.h264)
            want = WANT.get(mode)
            if want is None:
                raise SystemExit(f"unknown mode {mode}")
            where = f"usb {port} ({card}), now {find_node(port, want) or 'not present'}"
        else:  # not a USB camera: fixed node
            if mode == "auto":
                mode = pick_mode(set(re.findall(r"'(\w+)'", v4l2(dev, "--list-formats"))), a.h264)
            want, where = WANT.get(mode), dev
        mounts.add_factory(f"/{name}", CameraFactory(name, port, want, w, h, fps, mode, a.kbps, fixed))
        names.append(name)
        published.append({"name": name, "usb_port": port, "mode": mode,
                          "codec": "MJPEG" if mode == "mjpeg" else "H264", "size": f"{w}x{h}@{fps}"})
        print(f"rtsp://{ips[0]}:{a.port}/{name:10} {where}  {w}x{h}@{fps}  {mode}", flush=True)

    # what each stream carries, for the status page's /multiview (rov-check.py)
    try:
        with open(CAMERAS_JSON + ".new", "w") as fh:
            json.dump(published, fh)
        os.replace(CAMERAS_JSON + ".new", CAMERAS_JSON)
    except OSError as e:
        print(f"cannot write {CAMERAS_JSON}: {e}", flush=True)

    if server.attach(None) == 0:
        raise SystemExit(f"cannot listen on port {a.port}")
    web = start_web(a.web, a.port, names, a.web_config) if a.web else None
    if web:
        print(f"browser: http://{ips[0]}:{a.web}/", flush=True)
    status = None
    check = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rov-check.py")
    if a.status and os.path.exists(check):
        status = subprocess.Popen([sys.executable, check, "--serve", str(a.status), "--web-port", str(a.web)])
        print(f"status:  http://{ips[0]}:{a.status}/", flush=True)
        if a.web:
            print(f"all cameras: http://{ips[0]}:{a.status}/multiview", flush=True)
    loop = GLib.MainLoop()
    try:  # GLib >= 2.84
        gi.require_version("GLibUnix", "2.0")
        from gi.repository import GLibUnix
        add_signal = GLibUnix.signal_add
    except (ValueError, ImportError):
        add_signal = GLib.unix_signal_add
    for sig in (signal.SIGINT, signal.SIGTERM):
        add_signal(GLib.PRIORITY_DEFAULT, sig, loop.quit)
    print(f"serving RTSP on port {a.port} (Ctrl-C to stop)", flush=True)
    try:
        loop.run()
    finally:
        for p in (web, status):
            if p:
                p.terminate()


if __name__ == "__main__":
    sys.exit(main())
