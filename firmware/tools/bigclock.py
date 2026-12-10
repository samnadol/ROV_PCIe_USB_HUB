#!/usr/bin/env python3
"""Large clock in the centre of the terminal: the time (HH:MM:SS) in big,
smooth, filled digits, the date (YYYY-MM-DD) below it, and the weekday and
timezone. Everything scales to the terminal size. Ctrl-C quits.

    bigclock              local time (the Pi's timezone: /etc/localtime)
    bigclock --utc        UTC
    bigclock --no-date    time only (larger)
    bigclock --ascii      '#' blocks, for terminals without Unicode

The digits are drawn as strokes (lines and elliptical arcs) and rasterized
at the terminal's resolution with half-block characters, so the larger the
terminal, the smoother the curves.
"""
import argparse
import math
import os
import signal
import sys
import time

# ---------------------------------------------------------------- font ----
# Glyphs in a box 1.0 tall; x right, y down. Each glyph is a width plus
# strokes: polylines (lists of points) and dots ((x, y, radius)).
STROKE = 0.13            # stroke width, fraction of the glyph height
W = 0.56                 # digit width
X0, X1 = STROKE / 2, W - STROKE / 2
Y0, Y1 = STROKE / 2, 1 - STROKE / 2
CX, YM = W / 2, 0.5
RX = (X1 - X0) / 2


def arc(cx, cy, rx, ry, a0, a1, step=6):
    """Points along an ellipse from angle a0 to a1 (degrees, clockwise on
    screen: 0 = right, 90 = down, 270 = up)."""
    n = max(2, int(abs(a1 - a0) / step) + 1)
    return [(cx + rx * math.cos(math.radians(a0 + (a1 - a0) * i / (n - 1))),
             cy + ry * math.sin(math.radians(a0 + (a1 - a0) * i / (n - 1)))) for i in range(n)]


def rot180(strokes):
    return [[(W - x, 1 - y) for x, y in s] for s in strokes]


UP_C, UP_R = (Y0 + YM) / 2, (YM - Y0) / 2           # upper bowl
LO_C, LO_R = (YM + Y1) / 2, (Y1 - YM) / 2           # lower bowl
SIX = [arc(CX, LO_C, RX, LO_R, 0, 360),                                  # bowl
       arc(CX, LO_C, RX, LO_C - Y0, 285, 180)]                           # stem
FONT = {
    "0": (W, [arc(CX, Y0 + RX, RX, RX, 180, 360) + arc(CX, Y1 - RX, RX, RX, 0, 180) + [(X0, Y0 + RX)]]),
    "1": (W, [[(CX + 0.03, Y0), (CX + 0.03, Y1)], [(CX + 0.03, Y0), (X0 + 0.04, Y0 + 0.17)],
              [(X0 + 0.06, Y1), (X1 - 0.02, Y1)]]),
    "2": (W, [arc(CX, Y0 + RX + 0.02, RX, RX + 0.02, 190, 395) + [(X0, Y1), (X1, Y1)]]),
    "3": (W, [arc(CX, UP_C, RX * 0.9, UP_R, 200, 450), arc(CX, LO_C, RX, LO_R, 270, 520)]),
    "4": (W, [[(X1 - 0.08, Y1), (X1 - 0.08, Y0), (X0, 0.68), (X1, 0.68)]]),
    "5": (W, [[(X1, Y0), (X0 + 0.02, Y0), (X0, 0.47)], arc(CX, LO_C + 0.02, RX, LO_R - 0.02, 215, 520)]),
    "6": (W, SIX),
    "7": (W, [[(X0, Y0), (X1, Y0), (CX - 0.04, Y1)]]),
    "8": (W, [arc(CX, UP_C, RX * 0.85, UP_R, 0, 360), arc(CX, LO_C, RX, LO_R, 0, 360)]),
    "9": (W, rot180(SIX)),
    ":": (0.24, [(0.12, 0.33, STROKE * 0.7), (0.12, 0.75, STROKE * 0.7)]),
    "-": (0.40, [[(0.06, YM), (0.34, YM)]]),
    " ": (0.30, []),
}
SPACING = 0.12           # between glyphs, fraction of the glyph height


def seg_dist2(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    qx, qy = ax + t * dx - px, ay + t * dy - py
    return qx * qx + qy * qy


_cache = {}


def glyph(ch, h):
    """Bitmap (rows of bools) of a glyph h pixels tall; pixels are square."""
    key = (ch, h)
    if key not in _cache:
        width, strokes = FONT[ch]
        w = max(1, round(width * h))
        r2 = (STROKE / 2) ** 2
        segs = [(s[i][0], s[i][1], s[i + 1][0], s[i + 1][1])
                for s in strokes if isinstance(s, list) for i in range(len(s) - 1)]
        dots = [s for s in strokes if isinstance(s, tuple)]
        rows = []
        for py in range(h):
            v = (py + 0.5) / h
            row = []
            for px in range(w):
                u = (px + 0.5) / h
                on = any((u - x) ** 2 + (v - y) ** 2 <= rad * rad for x, y, rad in dots) or \
                    any(seg_dist2(u, v, *sg) <= r2 for sg in segs
                        if min(sg[0], sg[2]) - STROKE <= u <= max(sg[0], sg[2]) + STROKE)
                row.append(on)
            rows.append(row)
        _cache[key] = rows
    return _cache[key]


def text_bitmap(text, h):
    gap = [False] * max(1, round(SPACING * h))
    rows = [[] for _ in range(h)]
    for i, ch in enumerate(text):
        g = glyph(ch, h)
        for r in range(h):
            rows[r] += (gap if i else []) + g[r]
    return rows


def units(text):
    return sum(FONT[c][0] for c in text) + SPACING * (len(text) - 1)


# -------------------------------------------------------------- layout ----
def to_rows(bmp, ascii_):
    """Pixel rows (half a terminal row each) to terminal lines."""
    if len(bmp) % 2:
        bmp = bmp + [[False] * len(bmp[0])]
    out = []
    for top, bot in zip(bmp[0::2], bmp[1::2]):
        if ascii_:
            out.append("".join("#" if (t or b) else " " for t, b in zip(top, bot)))
        else:
            out.append("".join("█" if t and b else "▀" if t else "▄" if b else " " for t, b in zip(top, bot)))
    return out


BRIGHT, DIM, RESET = "\033[1m", "\033[2m", "\033[0m"
DATE_SCALE = 0.5         # date height relative to the time
DATE_GAP = 0.35          # gap between time and date, relative to the time height


def render(clock, date, info, cols, rows, ascii_):
    """Frame for a cols x rows terminal, or None if it's too small."""
    # time height h in pixels (2 per terminal row): fit 92% of the width and
    # the rows left after the info line
    need_w = max(units(clock), units(date) * DATE_SCALE if date else 0)
    rows_per_h = (1 + (DATE_GAP + DATE_SCALE if date else 0)) / 2
    h = int(min(cols * 0.92 / need_w, (rows - 3) / rows_per_h))
    if h < 6:
        return None
    blocks = [(BRIGHT, to_rows(text_bitmap(clock, h), ascii_))]
    if date:
        blocks.append(("", [""] * max(1, round(DATE_GAP * h / 2))))
        blocks.append(("", to_rows(text_bitmap(date, max(4, round(h * DATE_SCALE))), ascii_)))
    lines = []
    for style, rws in blocks:
        for r in rws:
            lines.append(style + r.center(cols).rstrip() + RESET)
    if info:
        lines += ["", DIM + info.center(cols).rstrip() + RESET]
    top = max(0, (rows - len(lines)) // 2)
    return "\n" * top + "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--utc", action="store_true", help="show UTC instead of local time")
    ap.add_argument("--no-date", action="store_true", help="time only")
    ap.add_argument("--ascii", action="store_true", help="draw with '#' instead of block characters")
    a = ap.parse_args()
    if not sys.stdout.isatty():
        sys.exit("bigclock needs a terminal")
    ascii_ = a.ascii or (sys.stdout.encoding or "").lower().replace("-", "") != "utf8"

    out = sys.stdout
    out.write("\033[?1049h\033[?25l")              # alternate screen, hide cursor
    resized = [True]
    signal.signal(signal.SIGWINCH, lambda *_: resized.__setitem__(0, True))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        last = None
        while True:
            now = time.gmtime() if a.utc else time.localtime()
            clock = time.strftime("%H:%M:%S", now)
            date = "" if a.no_date else time.strftime("%Y-%m-%d", now)
            info = time.strftime("%A", now) + " · " + ("UTC" if a.utc else time.strftime("%Z", now))
            cols, rows = os.get_terminal_size()
            if (clock, date) != last or resized[0]:
                frame = render(clock, date, info, cols, rows, ascii_)
                if frame is None:                      # terminal too small: plain text
                    frame = "\n" * (rows // 2) + f"{clock}  {date}".strip().center(cols)
                out.write("\033[H\033[2J" + frame)
                out.flush()
                last, resized[0] = (clock, date), False
            time.sleep(1.0 - time.time() % 1.0 + 0.005)   # wake just after each second
    except KeyboardInterrupt:
        pass
    finally:
        out.write(RESET + "\033[?25h\033[?1049l")   # show cursor, back to the normal screen
        out.flush()


if __name__ == "__main__":
    main()
