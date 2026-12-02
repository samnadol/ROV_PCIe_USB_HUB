#!/usr/bin/env python3
"""Recover the hub's uPD720201 if Linux declares it dead.

When PCIe errors stall the controller, the kernel logs "HC died" and drops
every hub and camera behind it, while the chip stays on PCIe. A PCI remove
+ rescan brings it all back in about a second, with no power cycle. This
watches the kernel log for that and does it automatically, then restarts
the rov-stream service (if running) so cameras are re-opened under their
new /dev/video nodes. Each recovery is also logged to the kernel log, where
rov-check.py counts it.

    python3 rov-usb-watchdog.py              watch (normally the OpenRC service)
    python3 rov-usb-watchdog.py --recover    recover every uPD720201 now
"""
import argparse
import glob
import os
import re
import subprocess
import sys
import time

RENESAS = {("0x1912", "0x0014"), ("0x1912", "0x0015")}
DEAD = re.compile(r"^xhci[-\w]* ([0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]): "
                  r"(HC died|xHCI host controller not responding, assume dead)")
HOLDOFF = 30  # s: one event logs several lines; also stops a tight loop


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)
    try:
        with open("/dev/kmsg", "w") as fh:
            fh.write(f"<5>rov-usb-watchdog: {msg}\n")
    except OSError:
        pass


def sysread(path):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def syswrite(path, val):
    with open(path, "w") as fh:
        fh.write(val)


def controllers():
    return [os.path.basename(d) for d in sorted(glob.glob("/sys/bus/pci/devices/*"))
            if (sysread(f"{d}/vendor"), sysread(f"{d}/device")) in RENESAS]


def usb_devices(addr):
    """Devices (hubs, cameras) enumerated behind this controller's root hubs."""
    return sum(1 for _, dirs, _ in os.walk(f"/sys/bus/pci/devices/{addr}")
               for d in dirs if re.fullmatch(r"\d+-[\d.]+", d))


def recover(addr):
    dev = f"/sys/bus/pci/devices/{addr}"
    log(f"recovering {addr}: PCI remove + rescan")
    try:
        if os.path.exists(dev):
            syswrite(f"{dev}/remove", "1")
            time.sleep(1)
        syswrite("/sys/bus/pci/rescan", "1")
    except OSError as e:
        log(f"recovery of {addr} failed: {e}")
        return False
    for _ in range(20):  # driver bound and root hubs registered
        if os.path.exists(f"{dev}/driver") and glob.glob(f"{dev}/usb*"):
            break
        time.sleep(0.5)
    else:
        log(f"recovery of {addr} failed: controller did not come back (power cycle needed?)")
        return False
    time.sleep(5)  # hubs and cameras enumerate
    log(f"recovered {addr}: {usb_devices(addr)} USB devices behind it")
    if subprocess.run(["rc-service", "-q", "rov-stream", "status"],
                      capture_output=True).returncode == 0:
        subprocess.run(["rc-service", "rov-stream", "restart"], capture_output=True)
        log("restarted rov-stream")
    return True


def watch():
    fd = os.open("/dev/kmsg", os.O_RDONLY)
    os.lseek(fd, 0, os.SEEK_END)  # only new messages
    log("watching for uPD720201 failures on " + (", ".join(controllers()) or "no controller yet"))
    last = {}
    while True:
        try:
            rec = os.read(fd, 8192).decode(errors="replace")
        except BrokenPipeError:  # we fell behind and records were overwritten
            continue
        hdr, _, msg = rec.partition(";")
        try:
            if int(hdr.split(",")[0]) >> 3 != 0:  # kernel facility only
                continue
        except ValueError:
            continue
        m = DEAD.match(msg.split("\n")[0])
        if not m:
            continue
        addr = m.group(1)
        if time.monotonic() - last.get(addr, -HOLDOFF) < HOLDOFF:
            continue
        last[addr] = time.monotonic()
        log(f"{addr}: {m.group(2)}")
        time.sleep(2)  # let the xHCI driver finish cleaning up
        recover(addr)
        last[addr] = time.monotonic()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--recover", action="store_true", help="recover every uPD720201 now, then exit")
    a = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit("run as root")
    if a.recover:
        found = controllers()
        if not found:
            sys.exit("no uPD720201 on PCIe (try: echo 1 > /sys/bus/pci/rescan)")
        return 0 if all([recover(addr) for addr in found]) else 1
    watch()


if __name__ == "__main__":
    sys.exit(main())
