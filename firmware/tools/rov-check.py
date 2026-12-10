#!/usr/bin/env python3
"""ROV hub health check: PCIe link, controller firmware, USB tree, cameras,
kernel errors and Pi power, as PASS/WARN/FAIL. Run as root.

    python3 rov-check.py               one-shot report (exit 0 ok, 1 warn, 2 fail)
    python3 rov-check.py --watch [S]   live: print changes every S s (default 2)
    python3 rov-check.py --watch --log /data/soak.log
    python3 rov-check.py --json        machine-readable report
    python3 rov-check.py --serve 8080  status web page (+ /api/status JSON)

Works with the X19 board (4x USB2422) and the dev board (USB2514). Only
reads: nothing here writes to the chip, the kernel or the card.
"""
import argparse
import glob
import json
import os
import re
import socketserver
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SYS = "/sys"
OK, INFO, SKIP, WARN, FAIL = "OK", "INFO", "SKIP", "WARN", "FAIL"
RANK = {OK: 0, INFO: 0, SKIP: 0, WARN: 1, FAIL: 2}
CONTROLLERS = {("0x1912", "0x0014"): "uPD720201", ("0x1912", "0x0015"): "uPD720202"}
HUBS = {"0424:2422": "USB2422", "0424:2514": "USB2514"}
ROM_PARTS = {0x00BF0048: "SST25VF512A", 0x00C22010: "MX25V5126F/MX25L512E"}

# kernel-log patterns: (severity if seen, label, regex)
KLOG = [
    (FAIL, "xHCI controller died", r"xhci.*(HC died|not responding|assume dead)"),
    (FAIL, "PCIe uncorrectable error", r"AER:.*(Uncorrect|Fatal)|PCIe Bus Error: severity=(Uncorrect|Fatal)"),
    (WARN, "PCIe corrected error", r"AER:.*Corrected|PCIe Bus Error: severity=Correct"),
    (WARN, "PCIe link down", r"[Ll]ink (is )?down|link training fail"),
    (FAIL, "Pi under-voltage", r"[Uu]nder-?voltage"),
    (WARN, "USB over-current", r"over-?current"),
    (WARN, "USB enumeration error", r"device descriptor read.*error|not accepting address|unable to enumerate"),
    (WARN, "USB device reset", r"reset [\w-]+ USB device"),
    # Not "..., fallback to ROM": with a flashed ROM the driver always looks
    # for renesas_usb_fw.mem first, then runs the ROM firmware (expected).
    (WARN, "Renesas FW load failed", r"failed to load firmware renesas\S*: |firmware failed to download"),
    (INFO, "USB disconnect", r"USB disconnect"),
    (INFO, "Controller auto-recovered", r"rov-usb-watchdog: recovered "),
]


def rd(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def run(*cmd, timeout=5):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def speed(s):
    m = re.match(r"([\d.]+)", s or "")
    return float(m.group(1)) if m else 0.0


def fmt_dur(sec):
    sec = int(sec)
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m, sec = divmod(sec, 60)
    if d:
        return f"{d}d {h}h {m:02d}m"
    return f"{h}h {m:02d}m" if h else f"{m}m {sec:02d}s"


def server_process():
    """(pid, seconds running) of the rov-stream.py camera server, or None.
    Matches the python process itself, not supervise-daemon (which has the
    script in its arguments too but outlives restarts); oldest if several."""
    try:
        up, hz = float(rd("/proc/uptime", "0").split()[0]), os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError):
        return None
    found = []
    for d in glob.glob("/proc/[0-9]*"):
        try:
            with open(d + "/cmdline", "rb") as f:
                args = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
            started = int(rd(d + "/stat").rsplit(")", 1)[1].split()[19]) / hz
        except (OSError, IndexError, ValueError):
            continue
        if (args and os.path.basename(args[0]).startswith("python")
                and any(a.endswith("rov-stream.py") for a in args[1:])):
            found.append((up - started, int(d[6:])))
    if not found:
        return None
    secs, pid = max(found)
    return pid, secs


def uptimes():
    try:
        pi = float(rd("/proc/uptime", "0").split()[0])
    except ValueError:
        pi = 0.0
    srv = server_process()
    return {"pi_s": int(pi), "pi": fmt_dur(pi),
            "server_s": int(srv[1]) if srv else None,
            "server": fmt_dur(srv[1]) if srv else "not running",
            "server_pid": srv[0] if srv else None}


class Report:
    def __init__(self):
        self.time = time.strftime("%Y-%m-%d %H:%M:%S")
        self.checks, self.tree, self.events, self.devices = [], [], [], set()
        self.uptime = uptimes()

    def add(self, group, name, status, detail):
        self.checks.append({"group": group, "name": name, "status": status, "detail": detail})

    @property
    def overall(self):
        return max((c["status"] for c in self.checks), key=RANK.get, default=OK)

    def as_dict(self):
        return {"time": self.time, "overall": self.overall, "checks": self.checks,
                "usb_tree": self.tree, "events": self.events, "uptime": self.uptime}


# ---------------------------------------------------------------- PCIe ----
def find_controllers():
    out = []
    for d in sorted(glob.glob(SYS + "/bus/pci/devices/*")):
        key = (rd(d + "/vendor"), rd(d + "/device"))
        if key in CONTROLLERS:
            out.append((d, CONTROLLERS[key]))
    return out


# AER status register bits (PCIe base spec, AER capability +0x04 / +0x10)
AER_UNCOR = {4: "DataLinkProtocol", 5: "SurpriseDown", 12: "PoisonedTLP", 13: "FlowControlProtocol",
             14: "CompletionTimeout", 15: "CompleterAbort", 16: "UnexpectedCompletion",
             17: "ReceiverOverflow", 18: "MalformedTLP", 19: "ECRC", 20: "UnsupportedRequest",
             21: "ACSViolation", 22: "UncorrInternal"}
AER_COR = {0: "ReceiverError", 6: "BadTLP", 7: "BadDLLP", 8: "ReplayRollover", 12: "ReplayTimeout",
           13: "AdvisoryNonFatal", 14: "CorrInternal", 15: "HeaderLogOverflow"}


def aer_status(path):
    """Error bits latched in the AER capability since boot (or since something
    cleared them), unmasked only. These catch errors the kernel never logged:
    all of them while the Pi 5 port's error reporting is off (rov-usb-watchdog
    turns it on; then the kernel clears the bits as it logs them). None if
    config space isn't readable."""
    try:
        with open(path + "/config", "rb") as f:
            cfg = f.read(4096)
    except OSError:
        return None
    if len(cfg) < 4096:  # extended config space needs root
        return None
    off, seen = 0x100, set()
    while 0x100 <= off < 4096 and off not in seen:
        seen.add(off)
        hdr = struct.unpack_from("<I", cfg, off)[0]
        if hdr & 0xFFFF == 0x0001:  # AER
            u32 = lambda o: struct.unpack_from("<I", cfg, off + o)[0]
            unc, cor = u32(0x04) & ~u32(0x08), u32(0x10) & ~u32(0x14)
            return ([n for b, n in AER_UNCOR.items() if unc >> b & 1],
                    [n for b, n in AER_COR.items() if cor >> b & 1])
        off = hdr >> 20
    return None


def aer_counts(path):
    """Kernel AER counts: {kind: (total, {type: count})}, nonzero types only."""
    res = {}
    for kind in ("correctable", "nonfatal", "fatal"):
        txt = rd(f"{path}/aer_dev_{kind}", None)
        if txt is None:
            continue
        pairs = re.findall(r"(\w+) (\d+)", txt)
        total = sum(int(v) for k, v in pairs if k.startswith("TOTAL_"))
        res[kind] = (total, {k: int(v) for k, v in pairs if not k.startswith("TOTAL_") and int(v)})
    return res


def error_reporting(path):
    """Device Control error-reporting bits (Cor/NonFatal/Fatal/UR) all on?
    None if unreadable. Off on the Pi 5's root port unless rov-usb-watchdog
    turned it on; then the kernel never hears about link errors."""
    cfg = rd_bytes(path + "/config", 256)
    if len(cfg) < 256:
        return None
    off, seen = cfg[0x34] & 0xFC, set()
    while off and off not in seen:
        seen.add(off)
        if cfg[off] == 0x10:
            return struct.unpack_from("<H", cfg, off + 8)[0] & 0xF == 0xF
        off = cfg[off + 1] & 0xFC
    return None


def rd_bytes(path, n):
    try:
        with open(path, "rb") as f:
            return f.read(n)
    except OSError:
        return b""


def check_pcie(r, dev, chip):
    addr = os.path.basename(dev)
    drv = os.path.basename(os.path.realpath(dev + "/driver")) if os.path.exists(dev + "/driver") else ""
    rev = rd(dev + "/revision")
    r.add("PCIe", "controller", OK if drv else FAIL,
          f"{chip} rev {rev or '?'} at {addr}, driver " + (drv or "NONE (no firmware running?)"))

    port = os.path.dirname(os.path.realpath(dev))
    port = port if os.path.exists(port + "/vendor") else None
    cur, mx = speed(rd(dev + "/current_link_speed")), speed(rd(dev + "/max_link_speed"))
    if port:
        mx = min(mx, speed(rd(port + "/max_link_speed")) or mx)
    w, mw = rd(dev + "/current_link_width"), rd(dev + "/max_link_width")
    if not cur:
        r.add("PCIe", "link", FAIL, "link down / unknown")
    else:
        st = OK if cur >= mx and w == mw else WARN
        r.add("PCIe", "link", st, f"{cur:g} GT/s x{w} (max {mx:g} GT/s x{mw})"
              + ("" if st == OK else "  DOWNGRADED: check FFC, seating"))

    if port:
        on = error_reporting(port)
        if on is not None:
            r.add("PCIe", "error reporting", OK if on else WARN,
                  "on: link errors are logged by the kernel (dmesg | grep AER)" if on else
                  "off on the Pi port: link errors never reach dmesg (rov-usb-watchdog turns it on)")

    for label, path in (("errors (hub)", dev), ("errors (Pi port)", port)):
        if not path:
            continue
        c, bits = aer_counts(path), aer_status(path)
        if not c and bits is None:
            r.add("PCIe", label, SKIP, "no AER (run as root to read the registers)")
            continue
        unc, cor = bits or ([], [])
        n = {k: v[0] for k, v in c.items()}
        st = (FAIL if unc or n.get("fatal") or n.get("nonfatal")
              else WARN if cor or n.get("correctable") else OK)
        parts = []
        # with reporting on, the kernel clears the latched bits as it logs them
        for kind, (total, types) in c.items():
            if total:
                parts.append(f"kernel: {kind} {total} (" + ", ".join(f"{k} {v}" for k, v in types.items()) + ")")
        if unc or cor:
            parts.append("unlogged: " + ("uncorrectable " + ",".join(unc) + " " if unc else "")
                         + ("correctable " + ",".join(cor) if cor else ""))
        r.add("PCIe", label, st, "; ".join(p.strip() for p in parts) or "none")


# ----------------------------------------------------------- firmware ----
def check_firmware(r, dev):
    try:
        with open(dev + "/config", "rb") as f:
            cfg = f.read(256)
    except OSError:
        cfg = b""
    if len(cfg) < 256:
        r.add("Firmware", "registers", SKIP, "need root to read config space")
        return
    u32 = lambda o: struct.unpack_from("<I", cfg, o)[0]
    u16 = lambda o: struct.unpack_from("<H", cfg, o)[0]
    fw = (u32(0x6C) >> 8) & 0xFFFF
    rom, f4, f6 = u32(0xEC), u16(0xF4), u16(0xF6)
    fw_ok, rom_ok = (f4 >> 4) & 7 == 1, (f6 >> 4) & 7 == 1
    ver = ".".join(f"{fw:04x}") if fw else "none"
    part = ROM_PARTS.get(rom, "no flash seen" if rom == 0 else f"unknown {rom:08x}")
    r.add("Firmware", "SPI flash", WARN if rom == 0 else OK, f"{part} (ROM info {rom:08x})")
    if not fw:
        r.add("Firmware", "firmware", FAIL, "none running: chip waiting in download mode (see fw.md)")
    elif rom_ok and fw_ok:
        r.add("Firmware", "firmware", WARN, f"v{ver}: host upload + ROM write this power cycle; power-cycle to verify flash boot")
    elif rom_ok and (f6 >> 15) & 1:
        r.add("Firmware", "firmware", OK, f"v{ver} loaded from SPI flash")
    elif fw_ok:
        r.add("Firmware", "firmware", WARN, f"v{ver} uploaded by host (RAM only); flash not used")
    else:
        r.add("Firmware", "firmware", INFO, f"v{ver} running, source unclear (F4={f4:04x} F6={f6:04x})")


# ----------------------------------------------------------------- USB ----
def usb_info(p):
    g = lambda f: rd(os.path.join(p, f))
    drivers = sorted({os.path.basename(os.path.realpath(x)) for x in glob.glob(p + "/*:*/driver")})
    return {"port": os.path.basename(p), "id": f"{g('idVendor')}:{g('idProduct')}",
            "name": " ".join(x for x in (g("manufacturer"), g("product")) if x)
                    or HUBS.get(f"{g('idVendor')}:{g('idProduct')}", ""),
            "speed": g("speed"), "usb": g("version"), "power": g("bMaxPower"),
            "class": g("bDeviceClass"), "drivers": drivers}


def usb_children(p):
    out = []
    for c in os.listdir(p):
        cp = os.path.join(p, c)
        if re.fullmatch(r"\d+-[\d.]+", c) and os.path.exists(cp + "/idVendor"):
            out.append(cp)
    return sorted(out, key=lambda x: [int(n) for n in re.split(r"[-.]", os.path.basename(x))])


def check_usb(r, dev):
    roots = sorted(glob.glob(dev + "/usb*"))
    if not roots:
        r.add("USB", "root hubs", FAIL, "none: xHCI not running")
        return []
    devices = []

    def walk(p, depth):
        for c in usb_children(p):
            d = usb_info(c)
            d["depth"], d["path"] = depth, c
            devices.append(d)
            walk(c, depth + 1)

    for root in roots:
        info = usb_info(root)
        r.tree.append(f"{os.path.basename(root)}  USB {info['usb']} root hub  {info['speed']}M")
        start = len(devices)
        walk(root, 1)
        for d in devices[start:]:
            drv = ",".join(d["drivers"]) or "-"
            r.tree.append(f"{'  ' * d['depth']}{d['port']:<10} {d['id']}  {d['name'] or '?':<34.34} "
                          f"{d['speed']:>5}M  {d['power']:>6}  [{drv}]")
    r.add("USB", "root hubs", OK, ", ".join(f"{os.path.basename(x)} (USB {usb_info(x)['usb']})" for x in roots))

    hubs = [d for d in devices if d["class"] == "09"]
    names = {}
    for h in hubs:
        names[HUBS.get(h["id"], h["id"])] = names.get(HUBS.get(h["id"], h["id"]), 0) + 1
    r.add("USB", "hub chips", OK if hubs else WARN,
          ", ".join(f"{n}x {k}" for k, n in names.items()) if hubs else "none found behind the controller")
    slow = [d for d in devices if (d["class"] == "09" or "uvcvideo" in d["drivers"]) and d["speed"] in ("12", "1.5")]
    others = [d for d in devices if d["class"] != "09"]
    r.add("USB", "devices", WARN if slow else OK,
          f"{len(others)} attached" + (f"; SLOW (full-speed): {', '.join(d['port'] for d in slow)}" if slow else ""))
    r.devices = {f"{d['port']} {d['id']} {d['name']}" for d in devices}
    return devices


# ------------------------------------------------------------- cameras ----
def best_formats(dev):
    """{fourcc: (key, 'WxH@fps')}: each format's largest size at its best fps.
    None if v4l2-ctl isn't available."""
    out = run("v4l2-ctl", "-d", dev, "--list-formats-ext")
    if not out:
        return None
    best, fmt, size = {}, None, None
    for line in out.splitlines():
        m = re.search(r"'(\w+)'", line)
        if m and "[" in line:
            fmt = m.group(1)
            continue
        m = re.search(r"Size: \w+ (\d+)x(\d+)", line)
        if m:
            size = (int(m.group(1)), int(m.group(2)))
            continue
        m = re.search(r"\(([\d.]+) fps\)", line)
        if m and fmt and size:
            key = (size[0] * size[1], float(m.group(1)))
            if fmt not in best or key > best[fmt][0]:
                best[fmt] = (key, f"{size[0]}x{size[1]}@{float(m.group(1)):g}")
    return best


FMT_ORDER = {"H264": 0, "HEVC": 1, "MJPG": 2}


def check_cameras(r, devices):
    """One row per USB camera, numbered in USB port order like rov-stream.py's
    cam0, cam1, ... Formats come from all of its capture nodes: some cameras
    (e.g. the exploreHD) put H.264 on a second node."""
    by_path = {os.path.realpath(d["path"]): d for d in devices}
    cams = {}
    for v in sorted(glob.glob(SYS + "/class/video4linux/video*"), key=lambda x: int(re.sub(r"\D", "", x))):
        iface = os.path.realpath(v + "/device")
        if os.path.basename(os.path.realpath(iface + "/driver")) != "uvcvideo":
            continue
        cams.setdefault(os.path.dirname(iface), []).append(v)
    if not cams:
        r.add("Cameras", "cameras", INFO, "no UVC cameras attached")
    port_key = lambda p: [int(x) for x in re.findall(r"\d+", os.path.basename(p))]
    for i, path in enumerate(sorted(cams, key=port_key)):
        usb, nodes, fmts, unknown = by_path.get(path), [], {}, False
        for v in cams[path]:
            best = best_formats("/dev/" + os.path.basename(v))
            if best is None:
                unknown = True
            elif best:  # capture node (metadata nodes have no formats)
                nodes.append("/dev/" + os.path.basename(v))
                for f, val in best.items():
                    fmts.setdefault(f, val)
        where = f"port {usb['port']} {usb['speed']}M" if usb else "not behind this hub"
        st = WARN if usb and usb["speed"] in ("12", "1.5") else OK
        summary = ", ".join(f"{f} {v[1]}" for f, v in sorted(fmts.items(), key=lambda x: FMT_ORDER.get(x[0], 9)))
        if not summary:
            summary = "formats unknown (v4l2-ctl missing?)" if unknown else "no capture formats"
        name = rd(cams[path][0] + "/name")
        r.add("Cameras", f"cam{i}", st, f"{name} | {where} | {summary} | {' '.join(nodes) or '-'}")


# ---------------------------------------------------------- kernel log ----
def kernel_lines():
    out = run("dmesg")
    return out.splitlines() if out else None


def check_klog(r, lines):
    if lines is None:
        r.add("Kernel log", "dmesg", SKIP, "cannot read (need root)")
        return
    for sev, label, rx in KLOG:
        hits = [l for l in lines if re.search(rx, l)]
        r.add("Kernel log", label, sev if hits else OK, f"{len(hits)} since boot")
        r.events += hits[-5:]
    r.events = r.events[-20:]


# ------------------------------------------------------------ Pi power ----
def check_power(r):
    th = run("vcgencmd", "get_throttled")
    m = re.search(r"0x([0-9a-fA-F]+)", th or "")
    if not m:
        r.add("Pi power", "throttling", SKIP, "vcgencmd unavailable")
    else:
        t = int(m.group(1), 16)
        now = [n for b, n in ((0, "UNDER-VOLTAGE"), (1, "freq capped"), (2, "throttled"), (3, "temp limit")) if t >> b & 1]
        past = [n for b, n in ((16, "under-voltage"), (17, "freq capped"), (18, "throttled"), (19, "temp limit")) if t >> b & 1]
        st = FAIL if t & 1 else WARN if t else OK
        r.add("Pi power", "throttling", st, (f"NOW: {', '.join(now)}; " if now else "")
              + (f"since boot: {', '.join(past)}" if past else "none") + f" (0x{t:x})")
    adc = run("vcgencmd", "pmic_read_adc", "EXT5V_V")
    m = re.search(r"EXT5V_V\S*=([\d.]+)V", adc or "")
    if m:
        v = float(m.group(1))
        r.add("Pi power", "5V input", FAIL if v < 4.75 else WARN if v < 4.9 else OK, f"{v:.2f} V (EXT5V)")
    temp = rd(SYS + "/class/thermal/thermal_zone0/temp")
    if temp.isdigit():
        c = int(temp) / 1000
        r.add("Pi power", "SoC temperature", FAIL if c >= 85 else WARN if c >= 75 else OK, f"{c:.1f} °C")


# ------------------------------------------------------------- services ----
def listening_ports():
    ports = set()
    for f in ("/proc/net/tcp", "/proc/net/tcp6"):
        for line in rd(f).splitlines()[1:]:
            parts = line.split()
            if len(parts) > 3 and parts[3] == "0A":
                ports.add(int(parts[1].rsplit(":", 1)[1], 16))
    return ports


def check_uvc_cap(r):
    p = "/sys/module/uvcvideo/parameters/"
    if not os.path.exists(p + "trace"):
        return  # uvcvideo not loaded
    if not os.path.exists(p + "bandwidth_cap_h264"):
        r.add("Cameras", "bandwidth cap", INFO,
              "stock uvcvideo: cameras reserve what they ask for (rov-uvc service not active)")
        return
    h264, other = rd(p + "bandwidth_cap_h264"), rd(p + "bandwidth_cap")
    fmt = lambda v: f"{v} B" if v not in ("", "0") else "off"
    r.add("Cameras", "bandwidth cap", OK, f"patched uvcvideo: H.264 {fmt(h264)}, other formats {fmt(other)} "
          "per microframe (/etc/conf.d/rov-uvc)")


def check_services(r):
    ports = listening_ports()
    for port, what in ((8554, "RTSP video"), (1984, "browser video"), (8080, "status page")):
        r.add("Services", what, INFO, f":{port} " + ("listening" if port in ports else "not running"))
    out = run("ip", "-4", "-o", "addr") or ""
    ips = [ip for ip in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out) if not ip.startswith("127.")]
    r.add("Services", "IP address", INFO if ips else WARN, ", ".join(ips) or "none (see sw.md §3)")


# --------------------------------------------------------------- report ----
def build_report():
    r = Report()
    ctrls = find_controllers()
    if not ctrls:
        r.add("PCIe", "controller", FAIL, "uPD720201 not on PCIe (dtparam=pciex1? FFC? power?)")
    devices = []
    for dev, chip in ctrls:
        check_pcie(r, dev, chip)
        check_firmware(r, dev)
        devices += check_usb(r, dev)
    check_cameras(r, devices)
    check_uvc_cap(r)
    check_klog(r, kernel_lines())
    check_power(r)
    check_services(r)
    return r


COLOR = {OK: "\033[32m", WARN: "\033[33m", FAIL: "\033[31m", INFO: "\033[36m", SKIP: "\033[90m"}


def fmt_check(c, color):
    tag = f"[{c['status']:^4}]"
    if color:
        tag = COLOR[c["status"]] + tag + "\033[0m"
    return f"  {tag} {c['name']:<24} {c['detail']}"


def print_report(r, color):
    hdr = f"ROV hub check  {r.time}  overall: {r.overall}"
    print(COLOR[r.overall] + hdr + "\033[0m" if color else hdr)
    print(f"Pi up {r.uptime['pi']}, camera server " +
          (f"up {r.uptime['server']} (pid {r.uptime['server_pid']})" if r.uptime["server_pid"] else "not running"))
    group = None
    for c in r.checks:
        if c["group"] != group:
            group = c["group"]
            print(group)
        print(fmt_check(c, color))
        if c["group"] == "USB" and c["name"] == "devices" and r.tree:
            print("  USB tree:")
            for line in r.tree:
                print("    " + line)
    if r.events:
        print("Recent kernel events:")
        for e in r.events[-10:]:
            print("    " + e)


def watch(interval, log, color):
    out = open(log, "a", buffering=1) if log else None

    def emit(msg):
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        print(line, flush=True)
        if out:
            out.write(line + "\n")

    r = build_report()
    print_report(r, color)
    emit(f"watching every {interval}s (Ctrl-C to stop)" + (f", logging to {log}" if log else ""))
    prev = {(c["group"], c["name"]): c for c in r.checks}
    prev_devs, prev_lines = r.devices, kernel_lines() or []
    prev_pid = r.uptime["server_pid"]
    while True:
        time.sleep(interval)
        r = build_report()
        pid = r.uptime["server_pid"]
        if pid != prev_pid:
            emit("camera server " + ("stopped" if not pid else
                                     f"started (pid {pid})" if not prev_pid else f"restarted (pid {prev_pid} -> {pid})"))
            prev_pid = pid
        for c in r.checks:
            k = (c["group"], c["name"])
            if k not in prev or (prev[k]["status"], prev[k]["detail"]) != (c["status"], c["detail"]):
                emit(f"{c['group']}: " + fmt_check(c, color).strip())
        for k in prev.keys() - {(c["group"], c["name"]) for c in r.checks}:
            emit(f"{k[0]}: {k[1]} gone")
        for d in sorted(r.devices - prev_devs):
            emit(f"USB connect:    {d}")
        for d in sorted(prev_devs - r.devices):
            emit(f"USB disconnect: {d}")
        lines = kernel_lines() or []
        new = lines[len(prev_lines):] if lines[:len(prev_lines)] == prev_lines else lines[-50:]
        for l in new:
            if any(re.search(rx, l) for _, _, rx in KLOG):
                emit("kernel: " + l)
        prev = {(c["group"], c["name"]): c for c in r.checks}
        prev_devs, prev_lines = r.devices, lines


# ----------------------------------------------------------- web page ----
PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>ROV hub status</title>
<style>
:root{color-scheme:light dark;--ok:#2e9d4f;--warn:#c98a00;--fail:#d93a3a;--info:#2f7fc1;--skip:#888}
body{font:14px/1.4 system-ui,sans-serif;margin:16px;font-variant-numeric:tabular-nums}
h1{font-size:18px;margin:0 0 4px} .sub{opacity:.7;margin-bottom:12px} a{color:var(--info)}
table{border-collapse:collapse;width:100%;margin-bottom:14px;table-layout:fixed}
td{padding:3px 8px;vertical-align:top;border-bottom:1px solid #8883;overflow-wrap:anywhere}
col.g{width:90px} col.s{width:62px} col.n{width:200px}
td.g{font-weight:600;white-space:nowrap} .b{display:inline-block;min-width:42px;text-align:center;border-radius:4px;color:#fff;font-weight:600;font-size:12px}
.OK{background:var(--ok)}.WARN{background:var(--warn)}.FAIL{background:var(--fail)}.INFO{background:var(--info)}.SKIP{background:var(--skip)}
pre{background:#8881;padding:8px;overflow:auto;font-size:12px} #overall{font-size:15px;padding:2px 8px}
#piup,#srvup{display:inline-block;min-width:12ch}
</style></head><body>
<h1>ROV hub status <span id="overall" class="b">…</span></h1>
<div class="sub"><span id="time"></span> · Pi up <b id="piup">…</b> · camera server <b id="srvup">…</b> · refreshes every 2 s ·
<a href="/multiview">all cameras</a> · <a id="video" href="#">video (browser)</a> · RTSP <code id="rtsp"></code></div>
<table><colgroup><col class="g"><col class="s"><col class="n"><col></colgroup><tbody id="checks"></tbody></table>
<h3>USB tree</h3><pre id="tree"></pre>
<h3>Recent kernel events</h3><pre id="events"></pre>
<script>
const h=location.hostname, e=s=>s.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
document.getElementById('video').href=`http://${h}:1984/`;
document.getElementById('rtsp').textContent=`rtsp://${h}:8554/cam0`;
async function tick(){
 try{const r=await (await fetch('/api/status')).json();
  overall.textContent=r.overall; overall.className='b '+r.overall; time.textContent=r.time;
  piup.textContent=r.uptime.pi; srvup.textContent=r.uptime.server_pid?'up '+r.uptime.server:'not running';
  srvup.style.color=r.uptime.server_pid?'':'var(--fail)';
  let g='',rows='';
  for(const c of r.checks){rows+=`<tr><td class="g">${c.group!==g?e(g=c.group):''}</td><td><span class="b ${c.status}">${c.status}</span></td><td>${e(c.name)}</td><td>${e(c.detail)}</td></tr>`;}
  checks.innerHTML=rows; tree.textContent=r.usb_tree.join('\\n')||'(none)';
  events.textContent=r.events.join('\\n')||'(none)';
 }catch(err){overall.textContent='OFFLINE';overall.className='b FAIL';}
}
tick(); setInterval(tick,2000);
</script></body></html>"""


MULTIVIEW = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>ROV cameras</title>
<style>
html,body{margin:0;height:100%;background:#000;color:#ccc;font:13px/1.4 system-ui,sans-serif;overflow:hidden}
#bar{position:fixed;top:0;left:0;right:0;height:28px;display:flex;align-items:center;gap:14px;padding:0 10px;background:#151515;z-index:3}
#bar a{color:#6ab0e0}#bar .h{opacity:.6}
#grid{position:absolute;top:28px;left:0;right:0;bottom:0;display:grid;gap:2px;background:#222}
.tile{position:relative;background:#000;min-width:0;min-height:0;cursor:zoom-in;overflow:hidden}
.tile iframe{position:absolute;inset:0;width:100%;height:100%;border:0;pointer-events:none}
.label{position:absolute;left:6px;top:6px;z-index:2;background:#000b;padding:2px 8px;border-radius:4px;pointer-events:none;white-space:nowrap}
.label b{color:#fff}
.rl{position:absolute;right:6px;top:6px;z-index:2;background:#000b;color:#fff;border:0;border-radius:4px;
padding:1px 8px;font-size:15px;cursor:pointer}.rl:hover{background:#444}
#bar button{background:none;border:0;color:#6ab0e0;cursor:pointer;font:inherit;padding:0}
.ex{position:absolute;right:40px;top:6px;z-index:2;background:#000b;color:#fff;border:0;border-radius:4px;
padding:2px 8px;font-size:12px;cursor:pointer}.ex:hover{background:#444}.ex.on{background:#b07a00}
#grid.focus .tile{display:none}#grid.focus .tile.sel{display:block;grid-column:1/-1;grid-row:1/-1;cursor:zoom-out}
#msg{padding:24px}
</style></head><body>
<div id="bar"><b>ROV cameras</b><span class="h">click or 1&ndash;9: enlarge &middot; Esc: grid &middot;
&#8635; or Shift+1&ndash;9: reload one &middot; F: fullscreen</span>
<span style="flex:1"></span><button id="expall">33 ms exposure (all)</button><button id="autoall">auto exposure (all)</button>
<button id="reloadall">reload all</button><a href="/">status page</a></div>
<div id="grid"></div>
<script>
const grid = document.getElementById('grid');
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let names = [], sel = null;
const force = new URLSearchParams(location.search).get('mode');
const STAGGER_MS = 1000;   // between starting one tile's player and the next
let timers = [];
function layout() {   // columns that give the largest 16:9 tiles
  const n = Math.max(names.length, 1), w = innerWidth, h = innerHeight - 28;
  let best = 1, area = 0;
  for (let c = 1; c <= n; c++) {
    const r = Math.ceil(n / c), tw = w / c, th = h / r;
    const a = Math.min(tw, th * 16 / 9) * Math.min(th, tw * 9 / 16);
    if (a > area) { area = a; best = c; }
  }
  grid.style.gridTemplateColumns = `repeat(${best},1fr)`;
  grid.style.gridTemplateRows = `repeat(${Math.ceil(n / best)},1fr)`;
}
function reload(tile) {   // restart one tile's player (new WebRTC/MSE session)
  const f = tile && tile.querySelector('iframe');
  if (!f || !f.dataset.url) return;
  f.src = 'about:blank';
  setTimeout(() => { f.src = f.dataset.url; }, 300);
}
document.getElementById('reloadall').onclick = () =>
  [...grid.querySelectorAll('.tile')].forEach((t, i) => setTimeout(() => reload(t), i * STAGGER_MS));
function setFocus(name) {
  sel = name;
  grid.classList.toggle('focus', !!name);
  for (const t of grid.children) t.classList.toggle('sel', t.dataset.name === name);
}
function build(r) {
  names = r.cameras.map(c => c.name);
  timers.forEach(clearTimeout); timers = [];
  grid.innerHTML = '';
  if (!r.web_port) { grid.innerHTML = '<p id="msg">Browser video is off (rov-stream --web 0).</p>'; return; }
  if (!names.length) { grid.innerHTML = '<p id="msg">No cameras: is rov-stream running? (retrying)</p>'; return; }
  r.cameras.forEach((c, i) => {
    const t = document.createElement('div');
    t.className = 'tile'; t.dataset.name = c.name;
    const f = document.createElement('iframe');
    // Start the players one after another: go2rtc's player opens MSE and
    // WebRTC in parallel and switches to WebRTC once it delivers video. With
    // every tile connecting at once, one tile sometimes stayed on the
    // buffered MSE stream (extra latency). ?mode=webrtc (or mse, mjpeg) on
    // this page pins one mode for every tile instead.
    const url = `http://${location.hostname}:${r.web_port}/stream.html?src=${encodeURIComponent(c.name)}`
              + (force ? `&mode=${encodeURIComponent(force)}` : '');
    f.dataset.url = url;
    timers.push(setTimeout(() => { f.src = url; }, i * STAGGER_MS));
    const b = document.createElement('button');
    b.className = 'rl'; b.title = `reload ${c.name}`; b.innerHTML = '&#8635;';
    b.onclick = e => { e.stopPropagation(); reload(t); };
    f.allow = 'autoplay; fullscreen';
    const l = document.createElement('div');
    l.className = 'label';
    l.innerHTML = `<b>${i < 9 ? i + 1 + ' &middot; ' : ''}${esc(c.name)}</b> ${esc(c.info || '')}`
                + (c.codec ? ` <span style="opacity:.6">${esc(c.codec)}</span>` : '');
    const x = document.createElement('button');
    x.className = 'ex'; x.dataset.cam = c.name;
    x.onclick = e => { e.stopPropagation(); exposure(c.name, x.classList.contains('on') ? 'auto' : 'manual'); };
    t.append(f, l, b, x);
    t.onclick = () => setFocus(sel === c.name ? null : c.name);
    grid.append(t);
  });
  setFocus(names.includes(sel) ? sel : null);
  layout();
  showExposure(r);
}
function showExposure(r) {   // per-tile exposure button: current mode, click toggles
  for (const c of r.cameras) {
    const x = grid.querySelector(`.ex[data-cam="${c.name}"]`);
    if (!x) continue;
    const e = c.exposure;
    x.style.display = e ? '' : 'none';
    if (!e) continue;
    x.classList.toggle('on', e.manual);
    x.textContent = e.manual ? `${e.ms} ms` : 'auto';
    x.title = e.manual ? 'manual exposure: click for auto' : `auto exposure: click for ${r.exposure_ms} ms`;
  }
}
async function exposure(cam, mode) {
  try {
    await fetch(`/api/exposure?cam=${encodeURIComponent(cam)}&mode=${mode}`, {method: 'POST'});
    showExposure(await (await fetch('/api/cameras')).json());   // buttons only: streams keep running
  } catch (e) {}
}
document.getElementById('expall').onclick = () => exposure('all', 'manual');
document.getElementById('autoall').onclick = () => exposure('all', 'auto');
let last = '';
async function refresh() {
  try {
    const r = await (await fetch('/api/cameras')).json();
    const key = JSON.stringify([r.web_port, r.cameras.map(c => c.name)]);
    if (key !== last) { last = key; build(r); } else showExposure(r);
  } catch (e) { /* status server restarting: keep what is shown */ }
}
addEventListener('resize', layout);
addEventListener('keydown', e => {
  const digit = /^Digit([1-9])$/.exec(e.code);
  if (digit && e.shiftKey) { reload(grid.querySelectorAll('.tile')[digit[1] - 1]); return; }
  if (e.key === 'Escape') setFocus(null);
  else if (e.key === 'f' || e.key === 'F') {
    document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen();
  } else if (/^[1-9]$/.test(e.key) && names[e.key - 1]) setFocus(names[e.key - 1]);
});
refresh(); setInterval(refresh, 10000);
</script></body></html>"""


# Manual exposure for the multiview's exposure buttons: 33 ms, the longest
# that keeps 30 fps (exposure_time_absolute is in 100 us units). It brightened
# the exploreHD from an average of 38/255 to 112 under ceiling lights, where
# auto exposure metered for the lights. Auto = the camera's default mode (3).
EXPOSURE_MANUAL = 330
EXPOSURE_AUTO_MODE = 3


def camera_node(usb_port):
    """A capture node of the camera on this USB port (any one: exposure is a
    camera control, shared by all its nodes)."""
    for v in sorted(glob.glob(SYS + "/class/video4linux/video*"), key=lambda x: int(re.sub(r"\D", "", x))):
        if os.path.basename(os.path.dirname(os.path.realpath(v + "/device"))) == usb_port:
            dev = "/dev/" + os.path.basename(v)
            if re.search(r"'\w+'", run("v4l2-ctl", "-d", dev, "--list-formats") or ""):
                return dev
    return None


def exposure_state(dev):
    out = run("v4l2-ctl", "-d", dev, "-C", "auto_exposure,exposure_time_absolute") or ""
    mode = re.search(r"auto_exposure: (\d+)", out)
    t = re.search(r"exposure_time_absolute: (\d+)", out)
    if not mode:
        return None
    return {"manual": mode.group(1) == "1", "ms": int(t.group(1)) / 10 if t else None}


def set_exposure(dev, manual):
    ctrl = (f"auto_exposure=1,exposure_time_absolute={EXPOSURE_MANUAL}" if manual
            else f"auto_exposure={EXPOSURE_AUTO_MODE}")
    return run("v4l2-ctl", "-d", dev, "-c", ctrl) is not None


def published_cameras():
    try:
        with open("/tmp/rov-stream-cameras.json") as fh:   # written by rov-stream.py
            return {c["name"]: c for c in json.load(fh)}
    except (OSError, ValueError):
        return {}


def camera_list(web_port):
    """Streams go2rtc serves (named by rov-stream.py), with a short label
    from the camera check (model and USB port) and the codec rov-stream.py
    publishes for each."""
    info = {}
    for c in build_report().checks:
        if c["group"] == "Cameras" and re.fullmatch(r"cam\d+", c["name"]):
            parts = [p.strip() for p in c["detail"].split("|")]
            model = parts[0].split(":")[0]
            port = re.search(r"port (\S+)", c["detail"])
            info[c["name"]] = model + (f" (USB {port.group(1)})" if port else "")
    names = []
    if web_port:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{web_port}/api/streams", timeout=2) as r:
                names = sorted(json.load(r), key=lambda n: [int(x) if x.isdigit() else x
                                                          for x in re.split(r"(\d+)", n)])
        except (OSError, ValueError):
            names = sorted(info)
    pub = published_cameras()
    cams = []
    for n in names:
        p = pub.get(n, {})
        dev = camera_node(p["usb_port"]) if p.get("usb_port") else None
        cams.append({"name": n, "info": info.get(n, ""), "codec": p.get("codec", ""),
                     "exposure": exposure_state(dev) if dev else None})
    return {"web_port": web_port, "exposure_ms": EXPOSURE_MANUAL / 10, "cameras": cams}


def exposure_request(query):
    """POST /api/exposure?cam=cam0|all&mode=manual|auto"""
    q = urllib.parse.parse_qs(query)
    cam, mode = q.get("cam", [""])[0], q.get("mode", [""])[0]
    if mode not in ("manual", "auto"):
        return 400, {"error": "mode must be manual or auto"}
    pub = published_cameras()
    names = sorted(pub) if cam == "all" else [cam]
    done = {}
    for n in names:
        dev = camera_node(pub[n]["usb_port"]) if pub.get(n, {}).get("usb_port") else None
        done[n] = bool(dev) and set_exposure(dev, mode == "manual")
    return (200 if done and all(done.values()) else 404 if not done or not any(done.values()) else 207), {"set": done}


def serve(port, web_port=1984):
    lock, cache = threading.Lock(), {"t": 0, "body": b""}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            path, _, query = self.path.partition("?")
            if path != "/api/exposure":
                self.send_error(404)
                return
            code, res = exposure_request(query)
            self.reply(code, json.dumps(res).encode(), "application/json")

        def do_GET(self):
            if self.path.startswith("/api/status"):
                with lock:
                    if time.time() - cache["t"] > 1.5:
                        cache["body"] = json.dumps(build_report().as_dict()).encode()
                        cache["t"] = time.time()
                    body, ctype = cache["body"], "application/json"
            elif self.path in ("/", "/index.html"):
                body, ctype = PAGE.encode(), "text/html; charset=utf-8"
            elif self.path.split("?")[0] in ("/multiview", "/multiview/"):
                body, ctype = MULTIVIEW.encode(), "text/html; charset=utf-8"
            elif self.path.startswith("/api/cameras"):
                body, ctype = json.dumps(camera_list(web_port)).encode(), "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def server_bind(self):
            # HTTPServer.server_bind does a reverse-DNS lookup of the bind
            # address, which hangs for many seconds on an offline ROV.
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = "rov", self.server_address[1]

    srv = Server(("0.0.0.0", port), H)
    print(f"status page on :{port}", flush=True)
    srv.serve_forever()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--watch", nargs="?", type=float, const=2.0, metavar="SEC")
    ap.add_argument("--log", help="with --watch: also append changes to this file")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--serve", type=int, metavar="PORT")
    ap.add_argument("--web-port", type=int, default=1984,
                    help="with --serve: go2rtc port for the /multiview camera grid (0 = none)")
    ap.add_argument("--no-color", action="store_true")
    a = ap.parse_args()
    color = sys.stdout.isatty() and not a.no_color
    if os.geteuid() != 0:
        print("warning: not root; register and kernel-log checks will be skipped", file=sys.stderr)
    if a.serve:
        serve(a.serve, a.web_port)
    elif a.watch:
        try:
            watch(a.watch, a.log, color)
        except KeyboardInterrupt:
            pass
    elif a.json:
        r = build_report()
        print(json.dumps(r.as_dict(), indent=2))
        return RANK[r.overall]
    else:
        r = build_report()
        print_report(r, color)
        return RANK[r.overall]
    return 0


if __name__ == "__main__":
    sys.exit(main())
