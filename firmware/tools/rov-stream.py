#!/usr/bin/env python3
"""Low-latency camera server for the ROV Pi: RTSP + web browser.

Serves every UVC camera at
    rtsp://<pi>:8554/camN      VLC, ffplay, GStreamer, QGroundControl
    http://<pi>:1984/          any web browser (via go2rtc: WebRTC/MSE for
                               H.264, MJPEG for MJPEG cameras)
    http://<pi>:8080/          hub/link/USB/camera health page (rov-check.py)
plus test patterns /test (MJPEG) and /test-h264. Viewers connect whenever
they like; each camera is opened once and shared by all viewers.

    python3 rov-stream.py                       # all UVC cameras, 1280x720@30
    python3 rov-stream.py --size 1920x1080 --fps 30
    python3 rov-stream.py --h264                # H.264 from every camera (MJPEG ones transcoded)
    python3 rov-stream.py cam0=/dev/video0 bow=/dev/video2:640x480@60:mjpeg

Camera spec: NAME=DEVICE[:WxH[@FPS]][:MODE], MODE = auto|h264|mjpeg|transcode|encode.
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


def uvc_cameras():
    """UVC capture nodes only: skips UVC metadata nodes and the Pi 5's own
    camera/ISP nodes (rp1-cfe, pispbe)."""
    cams = []
    for dev in sorted(glob.glob("/dev/video*"), key=lambda d: int(re.sub(r"\D", "", d) or 0)):
        info = v4l2(dev, "--info")
        if "uvcvideo" not in info:
            continue
        if not re.findall(r"'(\w+)'", v4l2(dev, "--list-formats")):
            continue  # metadata node
        card = re.search(r"Card type\s*:\s*(.+)", info)
        cams.append((dev, card.group(1).strip() if card else "?"))
    return cams


def pick_mode(dev, prefer_h264=False):
    fmts = set(re.findall(r"'(\w+)'", v4l2(dev, "--list-formats")))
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
    if dev == "test":
        src = f"videotestsrc is-live=true pattern=ball ! video/x-raw,format=I420,{caps}"
        if mode == "encode":
            return f"{src} ! {x264(fps, kbps)}"
        return f"{src} ! jpegenc quality=80 ! rtpjpegpay name=pay0 pt=26"
    src = f"v4l2src device={dev} do-timestamp=true"
    if mode == "h264":
        return (f"{src} ! video/x-h264,{caps} ! h264parse config-interval=-1 "
                f"! rtph264pay name=pay0 pt=96 config-interval=-1")
    if mode == "mjpeg":
        # RTP/JPEG carries 4:2:0/4:2:2 only; UVC MJPEG is 4:2:2
        return f"{src} ! image/jpeg,{caps} ! rtpjpegpay name=pay0 pt=26"
    if mode == "transcode":
        return f"{src} ! image/jpeg,{caps} ! jpegdec ! {x264(fps, kbps)}"
    if mode == "encode":
        return f"{src} ! video/x-raw,{caps} ! {x264(fps, kbps)}"
    raise SystemExit(f"unknown mode {mode}")


def parse_spec(spec, size, fps):
    m = re.fullmatch(r"([\w-]+)=([^:]+)(?::(\d+)x(\d+)(?:@(\d+))?)?(?::(\w+))?", spec)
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

    if a.cams:
        specs = [parse_spec(s, size, a.fps) for s in a.cams]
    else:
        found = []
        for _ in range(max(a.wait, 1)):
            found = uvc_cameras()
            if found:
                break
            time.sleep(1)
        specs = [(f"cam{i}", dev, size[0], size[1], a.fps, "auto") for i, (dev, _) in enumerate(found)]
        if not found:
            print("no UVC cameras found; serving /test only", flush=True)

    Gst.init(None)
    server = GstRtspServer.RTSPServer()
    server.set_address("0.0.0.0")
    server.set_service(str(a.port))
    mounts = server.get_mount_points()

    specs.append(("test", "test", size[0], size[1], a.fps, "mjpeg"))
    specs.append(("test-h264", "test", size[0], size[1], a.fps, "encode"))
    ips = local_ips()
    for name, dev, w, h, fps, mode in specs:
        if mode == "auto":
            mode = pick_mode(dev, a.h264)
        f = GstRtspServer.RTSPMediaFactory()
        f.set_launch(f"( {pipeline(dev, w, h, fps, mode, a.kbps)} )")
        f.set_shared(True)  # one camera pipeline shared by all viewers
        mounts.add_factory(f"/{name}", f)
        print(f"rtsp://{ips[0]}:{a.port}/{name:10} {dev}  {w}x{h}@{fps}  {mode}", flush=True)

    if server.attach(None) == 0:
        raise SystemExit(f"cannot listen on port {a.port}")
    web = start_web(a.web, a.port, [s[0] for s in specs], a.web_config) if a.web else None
    if web:
        print(f"browser: http://{ips[0]}:{a.web}/", flush=True)
    status = None
    check = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rov-check.py")
    if a.status and os.path.exists(check):
        status = subprocess.Popen([sys.executable, check, "--serve", str(a.status)])
        print(f"status:  http://{ips[0]}:{a.status}/", flush=True)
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
