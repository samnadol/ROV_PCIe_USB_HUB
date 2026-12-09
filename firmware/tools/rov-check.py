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
<a id="video" href="#">video (browser)</a> · RTSP <code id="rtsp"></code></div>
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


def serve(port):
    lock, cache = threading.Lock(), {"t": 0, "body": b""}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.startswith("/api/status"):
                with lock:
                    if time.time() - cache["t"] > 1.5:
                        cache["body"] = json.dumps(build_report().as_dict()).encode()
                        cache["t"] = time.time()
                    body, ctype = cache["body"], "application/json"
            elif self.path in ("/", "/index.html"):
                body, ctype = PAGE.encode(), "text/html; charset=utf-8"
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
    ap.add_argument("--no-color", action="store_true")
    a = ap.parse_args()
    color = sys.stdout.isatty() and not a.no_color
    if os.geteuid() != 0:
        print("warning: not root; register and kernel-log checks will be skipped", file=sys.stderr)
    if a.serve:
        serve(a.serve)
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
