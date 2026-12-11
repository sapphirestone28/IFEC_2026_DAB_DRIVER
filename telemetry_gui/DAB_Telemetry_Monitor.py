#!/usr/bin/env python3
"""
DAB Telemetry Monitor  --  GUI version of the serial logger (Windows + Linux).

Requires:  pip install pyserial matplotlib
  Windows: tkinter ships with the standard python.org installer.
  Ubuntu:  sudo apt install python3-tk python3-venv
           python3 -m venv ~/venvs/dab && source ~/venvs/dab/bin/activate
           pip install pyserial matplotlib
           (user must be in the 'dialout' group to open /dev/ttyACM*/ttyUSB*)

Packet format (unchanged from the CLI script):
    0xAA 0x55 | '<HHhhfffffh' (30 bytes)
    vbus_raw, vbat_raw, ibus_raw, ibat_raw,
    mcu_vbus_V, mcu_vbat_V, mcu_ibus_A, mcu_ibat_A, mcu_phase_pu, mode
    (Also auto-recovers 31-byte frames when RS-485 DE clips the trailing byte.)

Pick port "DEMO" in the port box to run with simulated data (no hardware).
"""
import bisect
import csv
import math
import os
import queue
import struct
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from collections import deque
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk

import serial
import serial.tools.list_ports
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure

try:
    from PIL import Image, ImageDraw, ImageTk
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

# ------------------------------------------------------------- PLATFORM ----
IS_WINDOWS = sys.platform == "win32"

SANS_FALLBACK, MONO_FALLBACK = (
    ("Segoe UI", "Consolas") if IS_WINDOWS else ("DejaVu Sans", "DejaVu Sans Mono")
)

# USB-RS485 adapter (QinHeng). Same VID:PID on both OSes, so detection by
# VID:PID needs no per-OS port names.
RS485_VID_PID = (0x1A86, 0x55D3)
FALLBACK_PORT = "COM9" if IS_WINDOWS else "/dev/ttyACM0"
PORT_SEP = "  |  "             # separates device from description in the dropdown


def find_default_port():
    try:
        for p in serial.tools.list_ports.comports():
            if (p.vid, p.pid) == RS485_VID_PID:
                return p.device
    except Exception:
        pass
    return FALLBACK_PORT


def port_label(p):
    vidpid = f"{p.vid:04X}:{p.pid:04X}" if p.vid is not None else "----:----"
    return f"{p.device}{PORT_SEP}{p.description} [{vidpid}]"


def _resolve_fonts(root):
    """Select the sharpest available UI sans and monospace families."""
    try:
        avail = set(tkfont.families(root))
    except Exception:
        return SANS_FALLBACK, MONO_FALLBACK
    sans = next(
        (f for f in ("Inter", "Segoe UI", "Ubuntu", "Noto Sans", "Liberation Sans", "DejaVu Sans")
         if f in avail),
        SANS_FALLBACK,
    )
    mono = next(
        (f for f in ("JetBrains Mono", "Cascadia Mono", "Consolas", "Ubuntu Mono",
                     "Liberation Mono", "DejaVu Sans Mono")
         if f in avail),
        MONO_FALLBACK,
    )
    return sans, mono


# ----------------------------------------------------------------- CONFIG --
DEFAULT_PORT = find_default_port()
DEFAULT_BAUD = 115200          # MUST match SysConfig SCI baud. Verify, don't assume.
HEADER = b"\xAA\x55"
PAYLOAD_FMT = "<HHhhfffffh"
PAYLOAD_FMT_CLIPPED = "<HHhhfffffb"
PAYLOAD_SIZE = struct.calcsize(PAYLOAD_FMT)            # 30
CLIPPED_PAYLOAD_SIZE = struct.calcsize(PAYLOAD_FMT_CLIPPED)  # 29
FRAME_LEN = len(HEADER) + PAYLOAD_SIZE                 # 32
CLIPPED_FRAME_LEN = len(HEADER) + CLIPPED_PAYLOAD_SIZE # 31
PARTIAL_TIMEOUT = 0.25         # s: header seen but payload never completed -> drop
CLIPPED_WAIT_TIMEOUT = 0.05    # s: wait briefly if 0xAA sits on a USB read boundary
VALID_MODES = (-1, 0, 1)

HISTORY = 20000                # samples kept in memory for plots
PLOT_INTERVAL = 0.10           # s between plot redraws (10 Hz is plenty)
TERM_MAX_LINES = 1000          # terminal scrollback
TERM_BATCH = 120               # max lines inserted per GUI tick (CSV always gets all)

LOG_DIR = Path(__file__).resolve().parent / "logs"   # same place regardless of launch dir

CSV_HEADER = [
    "Time_s", "Mode",
    "Vbus_RAW", "Vbat_RAW", "Ibus_RAW", "Ibat_RAW",
    "MCU_Vbus_V", "MCU_Vbat_V", "MCU_Ibus_A", "MCU_Ibat_A", "MCU_Phase_deg",
]

# ---------------------------------------------------- DESIGN SYSTEM THEME --
# Precision Dark Telemetry Studio (WCAG AA contrast >= 4.5:1 for primary text)
BG_APP = "#0B0F17"
BG_HEADER = "#0F1522"
BG_SURFACE = "#131B29"
BG_SURFACE_ALT = "#1B263B"
BG_TERMINAL = "#080C12"

BORDER_SUBTLE = "#1E293B"
BORDER_STRONG = "#334155"
GRID_LINE = "#1C2636"

FG_PRIMARY = "#F1F5F9"
FG_SECONDARY = "#CBD5E1"
FG_MUTED = "#8B9BB4"

C_VBUS = "#38BDF8"             # Sky Cyan
C_VBAT = "#FBBF24"             # Warm Amber
C_IBUS = "#34D399"             # Emerald
C_IBAT = "#FB7185"             # Coral Rose
C_PHASE = "#C084FC"            # Violet
C_MODE = "#A3E635"             # Lime
C_POWER = "#2DD4BF"            # Teal

STATUS_LIVE = "#22C55E"
STATUS_LIVE_BG = "#0F291E"
STATUS_WARN = "#F59E0B"
STATUS_WARN_BG = "#2B1F0B"
STATUS_ERR = "#EF4444"
STATUS_ERR_BG = "#2D1215"
STATUS_INFO = "#38BDF8"
STATUS_INFO_BG = "#0F2436"
STATUS_IDLE_BG = "#161E2E"

BTN_PRIMARY = "#15803D"
BTN_PRIMARY_HOVER = "#16A34A"
BTN_DANGER = "#B91C1C"
BTN_DANGER_HOVER = "#DC2626"

KEYS = ["t", "vbus", "vbat", "ibus", "ibat", "phase",
        "r_vbus", "r_vbat", "r_ibus", "r_ibat"]

MODE_META = {
    1: ("CHARGING", STATUS_LIVE, STATUS_LIVE_BG),
    0: ("IDLE", FG_MUTED, STATUS_IDLE_BG),
    -1: ("DISCHARGING", C_VBAT, STATUS_WARN_BG),
}


def mode_info(mode):
    """Return (label, fg_color, bg_color) for a converter mode integer."""
    if mode in MODE_META:
        return MODE_META[mode]
    return (f"MODE {mode}", C_MODE, STATUS_IDLE_BG)


def compute_power_metrics(vbus, vbat, ibus, ibat):
    """Compute (p_bus_w, p_bat_w, loss_w, eff_pct_or_None) from telemetry."""
    p_bus = vbus * ibus
    p_bat = vbat * ibat
    loss = abs(p_bus - p_bat)
    p_max = max(abs(p_bus), abs(p_bat))
    p_min = min(abs(p_bus), abs(p_bat))
    eff = (p_min / p_max) * 100.0 if p_max >= 5.0 else None
    return p_bus, p_bat, loss, eff


def format_power_w(watts):
    """Format power cleanly in W or kW."""
    if abs(watts) >= 1000.0:
        return f"{watts / 1000.0:+.3f} kW"
    return f"{watts:+.1f} W"


def fmt_line(r):
    """Plain-text line representation for clipboard export and fallback."""
    (n, t, mode, vr, br, ir, ibr, vb, vbt, ib, ibt, _pu, deg) = r
    mlabel, _, _ = mode_info(mode)
    return (f"[{n:6d}] {t:9.3f}s {mlabel:<11s} ({mode:2d}) | "
            f"Vbus:{vb:6.1f}V Vbat:{vbt:6.1f}V "
            f"Ibus:{ib:6.2f}A Ibat:{ibt:6.2f}A Phase:{deg:7.2f}deg | "
            f"RAW({vr:5d}, {br:5d}, {ir:6d}, {ibr:6d})\n")


def open_serial(port, baud):
    # Linux lets several processes open the same tty and they would split the
    # byte stream (looks like firmware drops). Windows is exclusive already;
    # 'exclusive' is a POSIX-only option in pyserial.
    extra = {"exclusive": True} if os.name == "posix" else {}
    return serial.Serial(port, baud, timeout=0.05, **extra)


# ----------------------------------------------------------- ICON FACTORY --
class IconFactory:
    """Renders crisp supersampled vector UI icons (zero raw emoji icons)."""

    def __init__(self, master):
        self.master = master
        self._cache = {}

    def get(self, name, color=FG_SECONDARY, size=15):
        key = (name, color, size)
        if key in self._cache:
            return self._cache[key]
        if not HAS_PIL:
            return None
        try:
            scale = 4
            s = size * scale
            img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            w = max(2, int(round(1.6 * scale)))
            self._draw_icon(d, name, s, color, w)
            img = img.resize((size, size), Image.Resampling.LANCZOS)
            photo = ImageTk.PhotoImage(img, master=self.master)
            self._cache[key] = photo
            return photo
        except Exception:
            return None

    @staticmethod
    def _draw_icon(d, name, s, c, w):
        p = s * 0.18
        q = s * 0.82
        mid = s * 0.5
        if name == "dot":
            r = s * 0.28
            d.ellipse((mid - r, mid - r, mid + r, mid + r), fill=c)
        elif name == "play":
            d.polygon([(s * 0.26, s * 0.18), (s * 0.82, mid), (s * 0.26, s * 0.82)], fill=c)
        elif name == "stop":
            d.rounded_rectangle((s * 0.22, s * 0.22, s * 0.78, s * 0.78), radius=s * 0.1, fill=c)
        elif name == "refresh":
            d.arc((p, p, q, q), start=35, end=315, fill=c, width=w)
            ax, ay = s * 0.76, s * 0.30
            d.polygon([(ax + w * 1.1, ay + w * 0.9), (ax + w * 0.9, ay - w * 1.4), (ax - w * 1.5, ay + w * 0.3)], fill=c)
        elif name == "bolt":
            d.polygon([
                (s * 0.56, s * 0.12), (s * 0.24, s * 0.54), (s * 0.48, s * 0.54),
                (s * 0.42, s * 0.88), (s * 0.76, s * 0.44), (s * 0.52, s * 0.44),
            ], fill=c)
        elif name == "folder":
            d.polygon([
                (s * 0.14, s * 0.24), (s * 0.42, s * 0.24),
                (s * 0.50, s * 0.34), (s * 0.86, s * 0.34),
                (s * 0.86, s * 0.78), (s * 0.14, s * 0.78),
            ], outline=c, width=w)
        elif name == "pause":
            d.rectangle((s * 0.26, s * 0.20, s * 0.42, s * 0.80), fill=c)
            d.rectangle((s * 0.58, s * 0.20, s * 0.74, s * 0.80), fill=c)
        elif name == "clear":
            d.line([(s * 0.24, s * 0.24), (s * 0.76, s * 0.76)], fill=c, width=w)
            d.line([(s * 0.76, s * 0.24), (s * 0.24, s * 0.76)], fill=c, width=w)
        elif name == "copy":
            d.rectangle((s * 0.34, s * 0.18, s * 0.82, s * 0.66), outline=c, width=w)
            d.rectangle((s * 0.18, s * 0.34, s * 0.66, s * 0.82), fill=BG_SURFACE, outline=c, width=w)
        elif name == "zoom":
            d.ellipse((s * 0.18, s * 0.18, s * 0.68, s * 0.68), outline=c, width=w)
            d.line([(s * 0.62, s * 0.62), (s * 0.84, s * 0.84)], fill=c, width=w)
        elif name == "pan":
            d.line([(mid, s * 0.14), (mid, s * 0.86)], fill=c, width=w)
            d.line([(s * 0.14, mid), (s * 0.86, mid)], fill=c, width=w)
        elif name == "home":
            d.polygon([(mid, s * 0.16), (s * 0.16, s * 0.48), (s * 0.84, s * 0.48)], outline=c, width=w)
            d.rectangle((s * 0.26, s * 0.48, s * 0.74, s * 0.82), outline=c, width=w)
        elif name == "search":
            d.ellipse((s * 0.18, s * 0.18, s * 0.66, s * 0.66), outline=c, width=w)
            d.line([(s * 0.60, s * 0.60), (s * 0.82, s * 0.82)], fill=c, width=w)


# ---------------------------------------------------------- DEMO SOURCE ----
class DemoSerial:
    """Minimal fake serial port: emits valid packets (plus a little garbage)."""
    name = "DEMO"

    def __init__(self, rate=50):
        self.rate, self._t0, self._sent = rate, time.time(), 0
        self._pending = bytearray()

    def _gen(self):
        due = int((time.time() - self._t0) * self.rate)
        mode_cycle = (1, 0, -1)
        while self._sent < due:
            t = self._sent / self.rate
            mode = mode_cycle[int(t // 8) % len(mode_cycle)]
            vbus = 400.0 + 4.5 * math.sin(2 * math.pi * 0.5 * t)
            vbat = 48.0 + 1.2 * math.sin(2 * math.pi * 0.2 * t)
            if mode == 1:
                ibus = 2.2 + 0.35 * math.sin(2 * math.pi * 1.0 * t)
                ibat = 17.5 + 2.5 * math.sin(2 * math.pi * 0.3 * t)
                pu = 0.08 + 0.03 * math.sin(2 * math.pi * 0.15 * t)
            elif mode == -1:
                ibus = -(2.0 + 0.35 * math.sin(2 * math.pi * 1.0 * t))
                ibat = -(16.0 + 2.5 * math.sin(2 * math.pi * 0.3 * t))
                pu = -(0.07 + 0.03 * math.sin(2 * math.pi * 0.15 * t))
            else:
                ibus = 0.02 * math.sin(2 * math.pi * 1.0 * t)
                ibat = 0.10 * math.sin(2 * math.pi * 0.3 * t)
                pu = 0.0

            if self._sent % 400 == 399:
                self._pending += b"\x13\x37\xAA"            # junk to exercise resync
            self._pending += HEADER + struct.pack(
                PAYLOAD_FMT, int(vbus * 100), int(vbat * 100),
                int(ibus * 1000), int(ibat * 1000),
                vbus, vbat, ibus, ibat, pu, mode)
            self._sent += 1

    @property
    def in_waiting(self):
        self._gen()
        return len(self._pending)

    def read(self, n=1):
        self._gen()
        if not self._pending:
            time.sleep(0.02)
            self._gen()
        out = bytes(self._pending[:n])
        del self._pending[:n]
        return out

    def close(self):
        pass


# ---------------------------------------------------------- SERIAL THREAD --
class SerialReader(threading.Thread):
    """
    Reads bytes, resyncs on 0xAA 0x55, parses packets, writes the CSV,
    and hands parsed packets to the GUI through a queue.

    Handles both standard 32-byte frames and 31-byte clipped frames caused when
    RS-485 DE drops slightly early at the end of transmission (which otherwise
    causes the next packet's 0xAA header byte to be read as the mode MSB, e.g.
    0xAA01 = -22015).
    """

    def __init__(self, ser, csv_file, out_q):
        super().__init__(daemon=True)
        self.ser, self.q = ser, out_q
        self.writer = csv.writer(csv_file) if csv_file else None
        self.csv_file = csv_file
        self._stop_evt = threading.Event()
        self.packet_count = 0
        self.drop_count = 0
        self.skipped_bytes = 0
        self.clipped_count = 0
        self._clipped_warned = False

    def stop(self):
        self._stop_evt.set()

    def _emit_packet(self, unpacked, t_now):
        (vbus_raw, vbat_raw, ibus_raw, ibat_raw,
         vbus, vbat, ibus, ibat, phase_pu, mode) = unpacked
        phase_deg = 360.0 * phase_pu
        self.packet_count += 1

        if self.writer:
            self.writer.writerow([
                f"{t_now:.4f}", mode,
                vbus_raw, vbat_raw, ibus_raw, ibat_raw,
                f"{vbus:.4f}", f"{vbat:.4f}",
                f"{ibus:.4f}", f"{ibat:.4f}", f"{phase_deg:.4f}"])
            if self.packet_count % 20 == 0:
                self.csv_file.flush()

        self.q.put(("pkt", (self.packet_count, t_now, mode,
                            vbus_raw, vbat_raw, ibus_raw, ibat_raw,
                            vbus, vbat, ibus, ibat, phase_pu, phase_deg)))

    def _process_buffer(self, buf, partial_since, t0):
        """Parse as many complete packets as possible from buf; return new partial_since."""
        while True:
            idx = buf.find(HEADER)
            if idx < 0:                       # no header: keep last byte (might be 0xAA)
                if len(buf) > 1:
                    self.skipped_bytes += len(buf) - 1
                    del buf[:-1]
                return None
            if idx > 0:                       # garbage before header -> resync
                self.skipped_bytes += idx
                del buf[:idx]

            if len(buf) < CLIPPED_FRAME_LEN:
                now = time.time()
                if partial_since is None:
                    return now
                if now - partial_since > PARTIAL_TIMEOUT:
                    self.drop_count += 1
                    self.q.put(("msg",
                                f"Packet dropped (got {len(buf) - 2}/{PAYLOAD_SIZE} bytes). "
                                f"Total drops: {self.drop_count}"))
                    del buf[:1]
                    partial_since = None
                    continue
                return partial_since

            # Case A: Next frame's 0xAA 0x55 header starts right at byte 31 ->
            # trailing byte of mode was clipped on the wire (31-byte frame).
            if (len(buf) >= CLIPPED_FRAME_LEN + 2
                    and buf[CLIPPED_FRAME_LEN:CLIPPED_FRAME_LEN + 2] == HEADER):
                partial_since = None
                payload = bytes(buf[2:CLIPPED_FRAME_LEN])
                del buf[:CLIPPED_FRAME_LEN]
                self.clipped_count += 1
                if not self._clipped_warned:
                    self._clipped_warned = True
                    self.q.put(("msg",
                                "Detected RS-485 clipped trailing byte (0xAA MSB); "
                                "auto-recovering mode as int8 and preserving frame sync."))
                self._emit_packet(struct.unpack(PAYLOAD_FMT_CLIPPED, payload), time.time() - t0)
                continue

            # Case B: Only 31 bytes buffered, or 32 bytes where byte 31 is 0xAA and
            # int16 mode is out-of-range (e.g. -22015). Wait briefly for the next
            # byte(s) to see if 0xAA 0x55 follows on a USB chunk boundary.
            if len(buf) < FRAME_LEN:
                now = time.time()
                if partial_since is None:
                    return now
                cand_i8 = struct.unpack_from("b", buf, CLIPPED_FRAME_LEN - 1)[0]
                timeout = CLIPPED_WAIT_TIMEOUT if cand_i8 in VALID_MODES else PARTIAL_TIMEOUT
                if now - partial_since > timeout:
                    if cand_i8 in VALID_MODES:
                        payload = bytes(buf[2:CLIPPED_FRAME_LEN])
                        del buf[:CLIPPED_FRAME_LEN]
                        self.clipped_count += 1
                        partial_since = None
                        self._emit_packet(struct.unpack(PAYLOAD_FMT_CLIPPED, payload), time.time() - t0)
                    else:
                        self.drop_count += 1
                        self.q.put(("msg",
                                    f"Packet dropped (got {len(buf) - 2}/{PAYLOAD_SIZE} bytes). "
                                    f"Total drops: {self.drop_count}"))
                        del buf[:1]
                        partial_since = None
                    continue
                return partial_since

            if len(buf) == FRAME_LEN and buf[FRAME_LEN - 1] == HEADER[0]:
                candidate_mode = struct.unpack_from("<h", buf, FRAME_LEN - 2)[0]
                if candidate_mode not in VALID_MODES:
                    now = time.time()
                    if partial_since is None:
                        return now
                    if now - partial_since <= CLIPPED_WAIT_TIMEOUT:
                        return partial_since

            partial_since = None
            payload = bytes(buf[2:FRAME_LEN])
            del buf[:FRAME_LEN]
            self._emit_packet(struct.unpack(PAYLOAD_FMT, payload), time.time() - t0)

    def run(self):
        buf = bytearray()
        partial_since = None
        t0 = time.time()
        while not self._stop_evt.is_set():
            try:
                chunk = self.ser.read(max(1, self.ser.in_waiting))
            except (serial.SerialException, OSError) as e:
                self.q.put(("error", f"Serial error: {e}"))
                return
            if chunk:
                buf.extend(chunk)
            partial_since = self._process_buffer(buf, partial_since, t0)


# ------------------------------------------------------------- WIDGETS -----
class ValueCard(tk.Frame):
    """Elevated KPI telemetry card with top accent stripe, raw readout, and min/max."""

    def __init__(self, parent, title, unit, color, font_sans, font_mono):
        super().__init__(
            parent, bg=BG_SURFACE,
            highlightbackground=BORDER_SUBTLE, highlightthickness=1,
        )
        self._accent = color
        self._min = None
        self._max = None

        tk.Frame(self, bg=color, height=3).pack(fill="x")

        head = tk.Frame(self, bg=BG_SURFACE)
        head.pack(fill="x", padx=12, pady=(8, 2))
        tk.Label(
            head, text=title.upper(), bg=BG_SURFACE, fg=FG_MUTED,
            font=(font_sans, 9, "bold"),
        ).pack(side="left")
        if unit:
            tk.Label(
                head, text=unit, bg=BG_SURFACE_ALT, fg=FG_SECONDARY,
                font=(font_mono, 8, "bold"), padx=6, pady=1,
            ).pack(side="right")

        self.val = tk.Label(
            self, text="--", bg=BG_SURFACE, fg=color,
            font=(font_mono, 25, "bold"), anchor="w",
        )
        self.val.pack(fill="x", padx=12, pady=(2, 0))

        self.raw = tk.Label(
            self, text="RAW --", bg=BG_SURFACE, fg=FG_SECONDARY,
            font=(font_mono, 9), anchor="w",
        )
        self.raw.pack(fill="x", padx=12, pady=(2, 0))

        self.minmax = tk.Label(
            self, text="min --  ·  max --", bg=BG_SURFACE, fg=FG_MUTED,
            font=(font_mono, 8), anchor="w",
        )
        self.minmax.pack(fill="x", padx=12, pady=(2, 9))

        for w in (self, head, self.val, self.raw, self.minmax):
            w.bind("<Enter>", lambda _e: self.config(highlightbackground=BORDER_STRONG))
            w.bind("<Leave>", lambda _e: self.config(highlightbackground=BORDER_SUBTLE))

    def set(self, num_val, value_text, raw_text, fmt_spec=".1f"):
        self.val.config(text=value_text)
        self.raw.config(text=raw_text)
        if self._min is None or num_val < self._min:
            self._min = num_val
        if self._max is None or num_val > self._max:
            self._max = num_val
        self.minmax.config(
            text=f"min {self._min:{fmt_spec}}  ·  max {self._max:{fmt_spec}}"
        )

    def reset(self):
        self._min = None
        self._max = None
        self.val.config(text="--")
        self.raw.config(text="RAW --")
        self.minmax.config(text="min --  ·  max --")


class ModeCard(tk.Frame):
    """Specialized KPI card displaying semantic converter mode and session timer."""

    def __init__(self, parent, font_sans, font_mono):
        super().__init__(
            parent, bg=BG_SURFACE,
            highlightbackground=BORDER_SUBTLE, highlightthickness=1,
        )
        self.accent_bar = tk.Frame(self, bg=C_MODE, height=3)
        self.accent_bar.pack(fill="x")

        head = tk.Frame(self, bg=BG_SURFACE)
        head.pack(fill="x", padx=12, pady=(8, 2))
        tk.Label(
            head, text="MODE", bg=BG_SURFACE, fg=FG_MUTED,
            font=(font_sans, 9, "bold"),
        ).pack(side="left")
        tk.Label(
            head, text="STATE", bg=BG_SURFACE_ALT, fg=FG_SECONDARY,
            font=(font_mono, 8, "bold"), padx=6, pady=1,
        ).pack(side="right")

        badge_wrap = tk.Frame(self, bg=BG_SURFACE)
        badge_wrap.pack(fill="x", padx=12, pady=(6, 4))
        self.badge = tk.Label(
            badge_wrap, text="OFFLINE", bg=STATUS_IDLE_BG, fg=FG_MUTED,
            font=(font_sans, 14, "bold"), padx=10, pady=5, anchor="w",
            highlightbackground=BORDER_STRONG, highlightthickness=1,
        )
        self.badge.pack(fill="x")

        self.code_lbl = tk.Label(
            self, text="code --", bg=BG_SURFACE, fg=FG_SECONDARY,
            font=(font_mono, 9), anchor="w",
        )
        self.code_lbl.pack(fill="x", padx=12, pady=(2, 0))

        self.timer_lbl = tk.Label(
            self, text="session 00:00:00", bg=BG_SURFACE, fg=FG_MUTED,
            font=(font_mono, 8), anchor="w",
        )
        self.timer_lbl.pack(fill="x", padx=12, pady=(2, 9))

        for w in (self, head, badge_wrap, self.badge, self.code_lbl, self.timer_lbl):
            w.bind("<Enter>", lambda _e: self.config(highlightbackground=BORDER_STRONG))
            w.bind("<Leave>", lambda _e: self.config(highlightbackground=BORDER_SUBTLE))

    def set_mode(self, mode):
        label, fg, bg = mode_info(mode)
        self.accent_bar.config(bg=fg)
        self.badge.config(text=label, fg=fg, bg=bg, highlightbackground=fg)
        self.code_lbl.config(text=f"code {mode:+d}" if mode != 0 else "code  0")

    def set_timer(self, elapsed_s):
        secs = max(0, int(elapsed_s))
        h, rem = divmod(secs, 3600)
        m, s = divmod(rem, 60)
        self.timer_lbl.config(text=f"session {h:02d}:{m:02d}:{s:02d}")

    def reset(self):
        self.accent_bar.config(bg=C_MODE)
        self.badge.config(
            text="OFFLINE", fg=FG_MUTED, bg=STATUS_IDLE_BG,
            highlightbackground=BORDER_STRONG,
        )
        self.code_lbl.config(text="code --")
        self.timer_lbl.config(text="session 00:00:00")


# ----------------------------------------------------------------- APP -----
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("DAB Telemetry Monitor")
        self.geometry("1540x980")
        self.minsize(1120, 720)
        self.configure(bg=BG_APP)

        self.font_sans, self.font_mono = _resolve_fonts(self)
        self.icons = IconFactory(self)

        self.q = queue.Queue()
        self.ser = self.reader = self.csv_file = None
        self.csv_path = None
        self.d = {k: deque(maxlen=HISTORY) for k in KEYS}
        self.term_pending = []
        self.term_history = deque(maxlen=TERM_MAX_LINES)
        self.latest = None
        self.final_stats = (0, 0, 0, 0)
        self._dirty = False
        self._last_plot = 0.0
        self._plot_interval = PLOT_INTERVAL
        self._rate_t, self._rate_n, self.rate = time.time(), 0, 0.0
        self._last_pkt_time = None
        self._session_t0 = None
        self._manual_view = False
        self._fills = {}
        self._visible = {k: True for k in ("vbus", "vbat", "ibus", "ibat", "phase")}
        self._series_btns = {}

        self._style()
        self._build_topbar()
        self._build_cards()
        self._build_power_strip()
        self._build_main()
        self._build_statusbar()
        self.refresh_ports()

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(50, self._tick)

    # ---------------------------------------------------------- build ------
    def _style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(
            ".",
            background=BG_APP, foreground=FG_PRIMARY,
            fieldbackground=BG_SURFACE, bordercolor=BORDER_SUBTLE,
            font=(self.font_sans, 9),
        )
        s.configure("Header.TFrame", background=BG_HEADER)
        s.configure("Surface.TFrame", background=BG_SURFACE)
        s.configure("TPanedwindow", background=BG_APP)
        s.configure("Sash", sashthickness=6, sashrelief="flat", background=BORDER_SUBTLE)

        s.configure(
            "Tool.TButton",
            background=BG_SURFACE_ALT, foreground=FG_PRIMARY,
            bordercolor=BORDER_STRONG, lightcolor=BG_SURFACE_ALT,
            darkcolor=BG_SURFACE_ALT, relief="flat", padding=(8, 5),
            font=(self.font_sans, 9),
        )
        s.map(
            "Tool.TButton",
            background=[("active", BORDER_STRONG), ("pressed", BORDER_SUBTLE)],
            foreground=[("disabled", FG_MUTED)],
        )

        s.configure(
            "Primary.TButton",
            background=BTN_PRIMARY, foreground="#FFFFFF",
            bordercolor=BTN_PRIMARY, relief="flat", padding=(12, 6),
            font=(self.font_sans, 9, "bold"),
        )
        s.map("Primary.TButton", background=[("active", BTN_PRIMARY_HOVER)])

        s.configure(
            "Danger.TButton",
            background=BTN_DANGER, foreground="#FFFFFF",
            bordercolor=BTN_DANGER, relief="flat", padding=(12, 6),
            font=(self.font_sans, 9, "bold"),
        )
        s.map("Danger.TButton", background=[("active", BTN_DANGER_HOVER)])

        s.configure(
            "Dark.TCheckbutton",
            background=BG_HEADER, foreground=FG_SECONDARY,
            indicatorcolor=BG_SURFACE, indicatorrelief="flat",
            font=(self.font_sans, 9),
        )
        s.map(
            "Dark.TCheckbutton",
            background=[("active", BG_HEADER)],
            indicatorcolor=[("selected", C_VBUS), ("!selected", BG_SURFACE_ALT)],
        )

        s.configure(
            "Surf.TCheckbutton",
            background=BG_SURFACE, foreground=FG_SECONDARY,
            indicatorcolor=BG_TERMINAL, indicatorrelief="flat",
            font=(self.font_sans, 9),
        )
        s.map(
            "Surf.TCheckbutton",
            background=[("active", BG_SURFACE)],
            indicatorcolor=[("selected", C_VBUS), ("!selected", BG_SURFACE_ALT)],
        )

        s.configure(
            "Dark.TCombobox",
            fieldbackground=BG_SURFACE, background=BG_SURFACE_ALT,
            foreground=FG_PRIMARY, arrowcolor=FG_SECONDARY,
            bordercolor=BORDER_STRONG, lightcolor=BG_SURFACE,
            darkcolor=BG_SURFACE, padding=(6, 4),
            font=(self.font_mono, 9),
        )
        s.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", BG_SURFACE), ("disabled", BG_HEADER)],
            foreground=[("readonly", FG_PRIMARY), ("disabled", FG_MUTED)],
            background=[("active", BORDER_STRONG)],
        )

        for orient in ("Vertical", "Horizontal"):
            s.configure(
                f"Dark.{orient}.TScrollbar",
                background=BG_SURFACE_ALT, troughcolor=BG_TERMINAL,
                bordercolor=BG_TERMINAL, arrowcolor=FG_MUTED,
                lightcolor=BG_SURFACE_ALT, darkcolor=BG_SURFACE_ALT,
                relief="flat", gripcount=0, width=10,
            )
            s.map(
                f"Dark.{orient}.TScrollbar",
                background=[("active", BORDER_STRONG), ("pressed", FG_MUTED)],
            )

        self.option_add("*TCombobox*Listbox.background", BG_SURFACE)
        self.option_add("*TCombobox*Listbox.foreground", FG_PRIMARY)
        self.option_add("*TCombobox*Listbox.selectBackground", BG_SURFACE_ALT)
        self.option_add("*TCombobox*Listbox.selectForeground", C_VBUS)
        self.option_add("*TCombobox*Listbox.font", (self.font_mono, 9))

    def _mk_btn(self, parent, text, cmd, icon=None, color=FG_PRIMARY, style="Tool.TButton", width=None):
        ic = self.icons.get(icon, color=color) if icon else None
        kw = {"style": style, "command": cmd}
        if width is not None:
            kw["width"] = width
        if ic is not None:
            kw.update({"image": ic, "compound": "left" if text else "none", "text": f" {text}" if text else ""})
        else:
            kw["text"] = text
        return ttk.Button(parent, **kw)

    def _build_topbar(self):
        wrap = tk.Frame(self, bg=BG_HEADER)
        wrap.pack(fill="x")
        bar = tk.Frame(wrap, bg=BG_HEADER)
        bar.pack(fill="x", padx=14, pady=9)

        # Brand identity
        brand = tk.Frame(bar, bg=BG_HEADER)
        brand.pack(side="left", padx=(0, 16))
        tk.Frame(brand, bg=C_VBUS, width=3, height=30).pack(side="left", fill="y", padx=(0, 9))
        titles = tk.Frame(brand, bg=BG_HEADER)
        titles.pack(side="left")
        tk.Label(
            titles, text="DAB TELEMETRY", bg=BG_HEADER, fg=FG_PRIMARY,
            font=(self.font_sans, 11, "bold"),
        ).pack(anchor="w")
        tk.Label(
            titles, text="Dual Active Bridge Studio", bg=BG_HEADER, fg=FG_MUTED,
            font=(self.font_sans, 8),
        ).pack(anchor="w")

        # Connection controls
        ctrl = tk.Frame(bar, bg=BG_HEADER)
        ctrl.pack(side="left", fill="x", expand=True)

        tk.Label(ctrl, text="Port", bg=BG_HEADER, fg=FG_MUTED, font=(self.font_sans, 9)).pack(side="left")
        self.port_var = tk.StringVar(value=DEFAULT_PORT)
        self.port_cb = ttk.Combobox(ctrl, textvariable=self.port_var, width=38, style="Dark.TCombobox")
        self.port_cb.pack(side="left", padx=(6, 4))

        self.refresh_btn = self._mk_btn(ctrl, "", self.refresh_ports, icon="refresh", width=3)
        self.refresh_btn.pack(side="left", padx=(0, 4))

        self.demo_btn = self._mk_btn(ctrl, "DEMO", self.select_demo_port, icon="bolt", color=C_VBAT)
        self.demo_btn.pack(side="left", padx=(0, 12))

        tk.Label(ctrl, text="Baud", bg=BG_HEADER, fg=FG_MUTED, font=(self.font_sans, 9)).pack(side="left")
        self.baud_var = tk.StringVar(value=str(DEFAULT_BAUD))
        self.baud_cb = ttk.Combobox(
            ctrl, textvariable=self.baud_var, width=8, style="Dark.TCombobox",
            values=["9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600"],
        )
        self.baud_cb.pack(side="left", padx=(6, 12))

        self.log_var = tk.BooleanVar(value=True)
        self.log_chk = ttk.Checkbutton(
            ctrl, text="Log CSV", variable=self.log_var, style="Dark.TCheckbutton",
        )
        self.log_chk.pack(side="left", padx=(0, 12))

        self.conn_btn = self._mk_btn(
            ctrl, "Connect", self.toggle_connection,
            icon="play", color="#FFFFFF", style="Primary.TButton",
        )
        self.conn_btn.pack(side="left", padx=(0, 6))

        self._mk_btn(ctrl, "Logs", self.open_logs_folder, icon="folder", color=FG_SECONDARY).pack(
            side="left", padx=(0, 6),
        )

        # Live status pill
        self.status_pill = tk.Frame(
            bar, bg=STATUS_IDLE_BG, highlightbackground=BORDER_STRONG, highlightthickness=1,
        )
        self.status_pill.pack(side="right", padx=(8, 0))
        dot_ic = self.icons.get("dot", color=FG_MUTED, size=10)
        self.status_dot = tk.Label(
            self.status_pill, bg=STATUS_IDLE_BG,
            image=dot_ic if dot_ic else "", text="" if dot_ic else "o",
            fg=FG_MUTED, font=(self.font_mono, 9),
        )
        self.status_dot.pack(side="left", padx=(10, 4), pady=5)
        self.status_lbl = tk.Label(
            self.status_pill, text="DISCONNECTED", bg=STATUS_IDLE_BG, fg=FG_MUTED,
            font=(self.font_mono, 9, "bold"),
        )
        self.status_lbl.pack(side="left", padx=(0, 10), pady=5)

        tk.Frame(wrap, bg=BORDER_SUBTLE, height=1).pack(fill="x")

    def _build_cards(self):
        row = tk.Frame(self, bg=BG_APP)
        row.pack(fill="x", padx=12, pady=(10, 6))
        specs = [
            ("vbus", "Vbus", "V", C_VBUS),
            ("vbat", "Vbat", "V", C_VBAT),
            ("ibus", "Ibus", "A", C_IBUS),
            ("ibat", "Ibat", "A", C_IBAT),
            ("phase", "Phase", "deg", C_PHASE),
        ]
        self.cards = {}
        for i, (key, title, unit, color) in enumerate(specs):
            c = ValueCard(row, title, unit, color, self.font_sans, self.font_mono)
            c.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 5, 5))
            row.columnconfigure(i, weight=1, uniform="cards")
            self.cards[key] = c

        mc = ModeCard(row, self.font_sans, self.font_mono)
        mc.grid(row=0, column=5, sticky="nsew", padx=(5, 0))
        row.columnconfigure(5, weight=1, uniform="cards")
        self.mode_card = mc

    def _build_power_strip(self):
        strip = tk.Frame(
            self, bg=BG_SURFACE,
            highlightbackground=BORDER_SUBTLE, highlightthickness=1,
        )
        strip.pack(fill="x", padx=12, pady=(0, 8))

        tk.Label(
            strip, text="DERIVED POWER", bg=BG_SURFACE_ALT, fg=C_POWER,
            font=(self.font_sans, 8, "bold"), padx=8, pady=4,
        ).pack(side="left", padx=(6, 12), pady=4)

        self.pwr_labels = {}
        items = [
            ("pbus", "P_bus (Vbus × Ibus)", C_VBUS),
            ("pbat", "P_bat (Vbat × Ibat)", C_VBAT),
            ("loss", "ΔP Loss", C_IBAT),
            ("eff", "Efficiency η (bidir)", C_POWER),
        ]
        for key, caption, color in items:
            cell = tk.Frame(strip, bg=BG_SURFACE)
            cell.pack(side="left", padx=(0, 20), pady=4)
            tk.Label(
                cell, text=caption, bg=BG_SURFACE, fg=FG_MUTED,
                font=(self.font_sans, 8),
            ).pack(side="left", padx=(0, 6))
            val = tk.Label(
                cell, text="--", bg=BG_SURFACE, fg=color,
                font=(self.font_mono, 10, "bold"),
            )
            val.pack(side="left")
            self.pwr_labels[key] = val

        self.cursor_lbl = tk.Label(
            strip, text="Hover a plot to inspect exact sample",
            bg=BG_SURFACE, fg=FG_MUTED, font=(self.font_mono, 8),
        )
        self.cursor_lbl.pack(side="right", padx=12)

    def _build_main(self):
        pw = ttk.PanedWindow(self, orient="vertical")
        pw.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        plot_frame = tk.Frame(pw, bg=BG_SURFACE, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
        term_frame = tk.Frame(pw, bg=BG_SURFACE, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
        pw.add(plot_frame, weight=3)
        pw.add(term_frame, weight=1)

        # --- plot toolbar
        tb = tk.Frame(plot_frame, bg=BG_SURFACE)
        tb.pack(fill="x", padx=10, pady=(6, 4))

        tk.Label(
            tb, text="WAVEFORMS", bg=BG_SURFACE_ALT, fg=FG_SECONDARY,
            font=(self.font_sans, 8, "bold"), padx=7, pady=3,
        ).pack(side="left", padx=(0, 10))

        tk.Label(tb, text="Window", bg=BG_SURFACE, fg=FG_MUTED, font=(self.font_sans, 9)).pack(side="left")
        self.win_var = tk.StringVar(value="1000")
        win_cb = ttk.Combobox(
            tb, textvariable=self.win_var, width=7, state="readonly", style="Dark.TCombobox",
            values=["200", "500", "1000", "2000", "5000", "10000", "20000"],
        )
        win_cb.pack(side="left", padx=(5, 10))
        win_cb.bind("<<ComboboxSelected>>", lambda _e: self._request_redraw())

        self.pause_plot_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            tb, text="Pause", variable=self.pause_plot_var, style="Surf.TCheckbutton",
        ).pack(side="left", padx=(0, 8))

        self._mk_btn(tb, "Clear", self.clear_plots, icon="clear", color=FG_SECONDARY).pack(
            side="left", padx=(0, 12),
        )

        # Channel visibility pill toggles
        tk.Label(tb, text="Traces", bg=BG_SURFACE, fg=FG_MUTED, font=(self.font_sans, 9)).pack(
            side="left", padx=(0, 6),
        )
        for key, label, color in (
            ("vbus", "Vbus", C_VBUS),
            ("vbat", "Vbat", C_VBAT),
            ("ibus", "Ibus", C_IBUS),
            ("ibat", "Ibat", C_IBAT),
            ("phase", "Phase", C_PHASE),
        ):
            btn = tk.Button(
                tb, text=label, bg=BG_SURFACE_ALT, fg=color,
                activebackground=BORDER_STRONG, activeforeground=color,
                relief="flat", bd=0, padx=8, pady=2,
                highlightbackground=color, highlightthickness=1,
                font=(self.font_mono, 8, "bold"), cursor="hand2",
                command=lambda k=key: self._toggle_series(k),
            )
            btn.pack(side="left", padx=2)
            self._series_btns[key] = (btn, color)

        # Navigation buttons backed by hidden NavigationToolbar2Tk
        nav_box = tk.Frame(tb, bg=BG_SURFACE)
        nav_box.pack(side="right")
        self.pan_btn = self._mk_btn(nav_box, "Pan", self._toggle_pan, icon="pan", color=FG_SECONDARY)
        self.pan_btn.pack(side="left", padx=2)
        self.zoom_btn = self._mk_btn(nav_box, "Zoom", self._toggle_zoom, icon="zoom", color=FG_SECONDARY)
        self.zoom_btn.pack(side="left", padx=2)
        self._mk_btn(nav_box, "Auto-Fit", self._reset_view, icon="home", color=FG_SECONDARY).pack(
            side="left", padx=(2, 0),
        )

        tk.Frame(plot_frame, bg=BORDER_SUBTLE, height=1).pack(fill="x")

        # --- figure
        self.fig = Figure(figsize=(10, 5.6), facecolor=BG_APP, layout="constrained")
        axs = self.fig.subplots(2, 2).flatten()
        self.axes = list(axs)
        titles = ["Voltages (V)", "Currents (A)", "Phase Shift (deg)", "Raw ADC Counts"]
        for idx, (ax, title) in enumerate(zip(self.axes, titles)):
            ax.set_facecolor(BG_SURFACE)
            ax.tick_params(colors=FG_MUTED, labelsize=8)
            ax.spines["top"].set_visible(False)
            ax.spines["right"].set_visible(False)
            ax.spines["left"].set_color(BORDER_SUBTLE)
            ax.spines["bottom"].set_color(BORDER_SUBTLE)
            ax.grid(True, color=GRID_LINE, lw=0.7, ls="--", alpha=0.85)
            ax.set_title(title, color=FG_PRIMARY, fontsize=9.5, fontweight="bold", loc="left", pad=6)
            ax.set_xlabel("Time (s)", color=FG_MUTED, fontsize=8)
            if idx in (1, 2):
                ax.axhline(0.0, color=BORDER_STRONG, lw=0.8, ls=":", zorder=1)

        def mk(ax, label, color, lw=1.8):
            return ax.plot([], [], color=color, lw=lw, label=label, antialiased=True, zorder=3)[0]

        a_v, a_i, a_p, a_r = self.axes
        self.lines = {
            "vbus": mk(a_v, "Vbus", C_VBUS), "vbat": mk(a_v, "Vbat", C_VBAT),
            "ibus": mk(a_i, "Ibus", C_IBUS), "ibat": mk(a_i, "Ibat", C_IBAT),
            "phase": mk(a_p, "Phase", C_PHASE),
            "r_vbus": mk(a_r, "Vbus", C_VBUS, lw=1.3), "r_vbat": mk(a_r, "Vbat", C_VBAT, lw=1.3),
            "r_ibus": mk(a_r, "Ibus", C_IBUS, lw=1.3), "r_ibat": mk(a_r, "Ibat", C_IBAT, lw=1.3),
        }
        self._line_colors = {
            "vbus": C_VBUS, "vbat": C_VBAT, "ibus": C_IBUS, "ibat": C_IBAT, "phase": C_PHASE,
        }
        self._line_axes = {
            "vbus": a_v, "vbat": a_v, "ibus": a_i, "ibat": a_i, "phase": a_p,
        }
        for ax in (a_v, a_i, a_p, a_r):
            leg = ax.legend(
                loc="upper left", fontsize=8, frameon=True,
                facecolor=BG_HEADER, edgecolor=BORDER_SUBTLE, labelcolor=FG_SECONDARY,
            )
            leg.get_frame().set_alpha(0.85)

        self._crosshairs = [
            ax.axvline(0.0, color=FG_MUTED, lw=0.9, ls="--", visible=False, zorder=4)
            for ax in self.axes
        ]

        self.canvas = FigureCanvasTkAgg(self.fig, master=plot_frame)
        self.canvas.get_tk_widget().configure(bg=BG_APP, highlightthickness=0)
        self.canvas.get_tk_widget().pack(fill="both", expand=True, padx=4, pady=4)

        # Hidden NavigationToolbar2Tk provides pan/zoom backend without grey UI
        self._mpl_toolbar = NavigationToolbar2Tk(self.canvas, plot_frame, pack_toolbar=False)
        self._mpl_toolbar.update()

        self.canvas.mpl_connect("motion_notify_event", self._on_plot_hover)
        self.canvas.mpl_connect("axes_leave_event", self._on_plot_leave)
        self.canvas.mpl_connect("button_release_event", self._on_plot_release)

        # --- terminal / diagnostics packet log
        tb2 = tk.Frame(term_frame, bg=BG_SURFACE)
        tb2.pack(fill="x", padx=10, pady=(6, 4))

        tk.Label(
            tb2, text="PACKET LOG", bg=BG_SURFACE_ALT, fg=FG_SECONDARY,
            font=(self.font_sans, 8, "bold"), padx=7, pady=3,
        ).pack(side="left", padx=(0, 10))

        tk.Label(tb2, text="Level", bg=BG_SURFACE, fg=FG_MUTED, font=(self.font_sans, 8)).pack(side="left")
        self.log_level_var = tk.StringVar(value="All")
        lvl_cb = ttk.Combobox(
            tb2, textvariable=self.log_level_var, width=16, state="readonly",
            style="Dark.TCombobox", values=["All", "Warnings & Errors"],
        )
        lvl_cb.pack(side="left", padx=(4, 10))
        lvl_cb.bind("<<ComboboxSelected>>", lambda _e: self._rebuild_terminal())

        tk.Label(tb2, text="Filter", bg=BG_SURFACE, fg=FG_MUTED, font=(self.font_sans, 8)).pack(side="left")
        self.filter_var = tk.StringVar(value="")
        filter_entry = tk.Entry(
            tb2, textvariable=self.filter_var, width=22,
            bg=BG_TERMINAL, fg=FG_PRIMARY, insertbackground=C_VBUS,
            relief="flat", highlightbackground=BORDER_STRONG, highlightthickness=1,
            font=(self.font_mono, 9),
        )
        filter_entry.pack(side="left", padx=(4, 4), ipady=2)
        self.filter_var.trace_add("write", lambda *_a: self._rebuild_terminal())

        self.freeze_var = tk.BooleanVar(value=False)
        self.autoscroll_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(tb2, text="Freeze", variable=self.freeze_var, style="Surf.TCheckbutton").pack(
            side="left", padx=(10, 6),
        )
        ttk.Checkbutton(tb2, text="Autoscroll", variable=self.autoscroll_var, style="Surf.TCheckbutton").pack(
            side="left", padx=(0, 10),
        )

        self._mk_btn(tb2, "Copy", self.copy_terminal, icon="copy", color=FG_SECONDARY).pack(side="right", padx=(4, 0))
        self._mk_btn(tb2, "Clear", self.clear_terminal, icon="clear", color=FG_SECONDARY).pack(side="right")

        tk.Frame(term_frame, bg=BORDER_SUBTLE, height=1).pack(fill="x")

        inner = tk.Frame(term_frame, bg=BG_TERMINAL)
        inner.pack(fill="both", expand=True, padx=6, pady=6)
        self.term = tk.Text(
            inner, height=9, wrap="none", bg=BG_TERMINAL, fg=FG_SECONDARY,
            font=(self.font_mono, 9), state="disabled", relief="flat",
            insertbackground=C_VBUS, selectbackground=BG_SURFACE_ALT,
            padx=8, pady=6,
        )
        ys = ttk.Scrollbar(inner, orient="vertical", command=self.term.yview, style="Dark.Vertical.TScrollbar")
        xs = ttk.Scrollbar(inner, orient="horizontal", command=self.term.xview, style="Dark.Horizontal.TScrollbar")
        self.term.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.term.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        inner.rowconfigure(0, weight=1)
        inner.columnconfigure(0, weight=1)

        self.term.tag_configure("meta", foreground=FG_MUTED)
        self.term.tag_configure("raw", foreground="#6E809B")
        self.term.tag_configure("vbus", foreground=C_VBUS)
        self.term.tag_configure("vbat", foreground=C_VBAT)
        self.term.tag_configure("ibus", foreground=C_IBUS)
        self.term.tag_configure("ibat", foreground=C_IBAT)
        self.term.tag_configure("phase", foreground=C_PHASE)
        self.term.tag_configure("mode_chg", foreground=STATUS_LIVE, font=(self.font_mono, 9, "bold"))
        self.term.tag_configure("mode_idle", foreground=FG_MUTED, font=(self.font_mono, 9, "bold"))
        self.term.tag_configure("mode_dis", foreground=C_VBAT, font=(self.font_mono, 9, "bold"))
        self.term.tag_configure("mode_other", foreground=C_MODE, font=(self.font_mono, 9, "bold"))
        self.term.tag_configure("warn", foreground=STATUS_WARN)
        self.term.tag_configure("err", foreground=STATUS_ERR)
        self.term.tag_configure("info", foreground=STATUS_INFO)

    def _build_statusbar(self):
        wrap = tk.Frame(self, bg=BG_HEADER)
        wrap.pack(fill="x")
        tk.Frame(wrap, bg=BORDER_SUBTLE, height=1).pack(fill="x")

        bar = tk.Frame(wrap, bg=BG_HEADER)
        bar.pack(fill="x", padx=12, pady=6)

        def mk_pill(title, fg=FG_SECONDARY, bg=BG_SURFACE):
            box = tk.Frame(bar, bg=bg, highlightbackground=BORDER_SUBTLE, highlightthickness=1)
            box.pack(side="left", padx=(0, 8))
            tk.Label(box, text=title, bg=bg, fg=FG_MUTED, font=(self.font_sans, 8)).pack(
                side="left", padx=(8, 4), pady=3,
            )
            lbl = tk.Label(box, text="0", bg=bg, fg=fg, font=(self.font_mono, 9, "bold"))
            lbl.pack(side="left", padx=(0, 8), pady=3)
            return box, lbl

        _, self.st_pkts = mk_pill("Packets")
        self.st_drops_box, self.st_drops = mk_pill("Drops")
        _, self.st_skip = mk_pill("Resync skipped")
        _, self.st_rate = mk_pill("Rate", fg=C_VBUS)
        self.st_rate.config(text="0.0 pkt/s")

        # CSV path chip (clickable to open logs dir)
        csv_box = tk.Frame(
            bar, bg=BG_SURFACE, highlightbackground=BORDER_SUBTLE, highlightthickness=1, cursor="hand2",
        )
        csv_box.pack(side="right")
        tk.Label(csv_box, text="CSV", bg=BG_SURFACE, fg=FG_MUTED, font=(self.font_sans, 8)).pack(
            side="left", padx=(8, 4), pady=3,
        )
        self.st_csv = tk.Label(
            csv_box, text="OFF", bg=BG_SURFACE, fg=FG_SECONDARY,
            font=(self.font_mono, 8), cursor="hand2",
        )
        self.st_csv.pack(side="left", padx=(0, 8), pady=3)
        for w in (csv_box, self.st_csv):
            w.bind("<Button-1>", lambda _e: self.open_logs_folder())

    # ------------------------------------------------------- actions -------
    def refresh_ports(self):
        try:
            ports = sorted(serial.tools.list_ports.comports(), key=lambda p: p.device)
        except Exception:
            ports = []
        self.port_cb["values"] = [port_label(p) for p in ports] + ["DEMO"]

    def select_demo_port(self):
        if not self.reader:
            self.port_var.set("DEMO")

    def open_logs_folder(self):
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            if IS_WINDOWS:
                os.startfile(str(LOG_DIR))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(LOG_DIR)])
            else:
                subprocess.Popen(["xdg-open", str(LOG_DIR)])
        except Exception as e:
            messagebox.showinfo("Logs folder", f"Logs directory:\n{LOG_DIR}\n\n({e})")

    def toggle_connection(self):
        if self.reader:
            self.disconnect()
        else:
            self.connect()

    def connect(self):
        # Dropdown entries look like "/dev/ttyACM0  |  USB Single Serial [1A86:55D3]";
        # a typed-in bare name ("COM9", "/dev/ttyUSB1") works too.
        port = self.port_var.get().split(PORT_SEP)[0].strip()
        try:
            baud = int(self.baud_var.get())
        except ValueError:
            messagebox.showerror("Baud rate", "Baud rate must be an integer.")
            return
        try:
            ser = DemoSerial() if port.upper() == "DEMO" else open_serial(port, baud)
        except Exception as e:
            hint = ""
            if os.name == "posix" and "ermission" in str(e):
                hint = "\n\nAdd yourself to the 'dialout' group, then log out and back in."
            messagebox.showerror("Error opening serial port", f"{e}{hint}")
            return

        self.csv_file, self.csv_path = None, None
        if self.log_var.get():
            try:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                self.csv_path = str(LOG_DIR / datetime.now().strftime("DAB_TestLog_%Y%m%d_%H%M%S.csv"))
                self.csv_file = open(self.csv_path, "w", newline="", encoding="utf-8")
                csv.writer(self.csv_file).writerow(CSV_HEADER)
                self.csv_file.flush()
            except OSError as e:
                ser.close()
                messagebox.showerror("Cannot create CSV log", str(e))
                return

        while not self.q.empty():          # drop stale packets from a previous session
            self.q.get_nowait()
        self.clear_plots()
        for card in self.cards.values():
            card.reset()
        self.mode_card.reset()
        self._reset_power_strip()

        self.latest = None
        self._last_pkt_time = None
        self._session_t0 = time.time()
        self._rate_t, self._rate_n, self.rate = time.time(), 0, 0.0

        self.ser = ser
        self.reader = SerialReader(ser, self.csv_file, self.q)
        self.reader.start()

        stop_ic = self.icons.get("stop", color="#FFFFFF")
        self.conn_btn.config(
            text=" Disconnect" if stop_ic else "Disconnect",
            image=stop_ic if stop_ic else "",
            style="Danger.TButton",
        )
        for w in (self.port_cb, self.baud_cb, self.log_chk, self.refresh_btn, self.demo_btn):
            w.config(state="disabled")
        self._term_add(
            f"--- Connected to {getattr(ser, 'name', port)} @ {baud} baud | "
            f"logging to: {self.csv_path or 'OFF'} | payload {PAYLOAD_SIZE} bytes ---\n",
            "info",
        )

    def disconnect(self):
        if not self.reader:
            return
        self.reader.stop()
        self.reader.join(timeout=1.5)
        self._drain()                                   # show whatever was still queued
        r = self.reader
        self.final_stats = (r.packet_count, r.drop_count, r.skipped_bytes, r.clipped_count)
        try:
            self.ser.close()
        except Exception:
            pass
        if self.csv_file:
            self.csv_file.close()
        self._term_add(
            f"--- Disconnected. Logged {r.packet_count} packets, "
            f"{r.drop_count} dropped, {r.clipped_count} clipped-tail recovered. ---\n",
            "info",
        )
        self.reader = self.ser = self.csv_file = None
        self._session_t0 = None

        play_ic = self.icons.get("play", color="#FFFFFF")
        self.conn_btn.config(
            text=" Connect" if play_ic else "Connect",
            image=play_ic if play_ic else "",
            style="Primary.TButton",
        )
        for w in (self.port_cb, self.baud_cb, self.log_chk, self.refresh_btn, self.demo_btn):
            w.config(state="normal")

    def clear_plots(self):
        for dq in self.d.values():
            dq.clear()
        for ln in self.lines.values():
            ln.set_data([], [])
        self._clear_fills()
        for card in self.cards.values():
            card.reset()
        self._manual_view = False
        self.canvas.draw_idle()

    def clear_terminal(self):
        self.term_pending.clear()
        self.term_history.clear()
        self.term.configure(state="normal")
        self.term.delete("1.0", "end")
        self.term.configure(state="disabled")

    def copy_terminal(self):
        text = self.term.get("1.0", "end-1c")
        if not text:
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self._term_add("--- Copied visible packet log to clipboard. ---\n", "info")

    def on_close(self):
        self.disconnect()
        self.destroy()

    # ------------------------------------------------------ plot helpers ---
    def _toggle_series(self, key):
        vis = not self._visible[key]
        self._visible[key] = vis
        btn, color = self._series_btns[key]
        if vis:
            btn.config(bg=BG_SURFACE_ALT, fg=color, highlightbackground=color)
        else:
            btn.config(bg=BG_SURFACE, fg=FG_MUTED, highlightbackground=BORDER_SUBTLE)
        self.lines[key].set_visible(vis)
        raw_key = f"r_{key}"
        if raw_key in self.lines:
            self.lines[raw_key].set_visible(vis)
        self._request_redraw()

    def _toggle_pan(self):
        self._mpl_toolbar.pan()
        self._sync_nav_buttons()

    def _toggle_zoom(self):
        self._mpl_toolbar.zoom()
        self._sync_nav_buttons()

    def _reset_view(self):
        if self._mpl_toolbar.mode:
            if "pan" in str(self._mpl_toolbar.mode).lower():
                self._mpl_toolbar.pan()
            elif "zoom" in str(self._mpl_toolbar.mode).lower():
                self._mpl_toolbar.zoom()
        self._manual_view = False
        self._sync_nav_buttons()
        self._request_redraw()

    def _sync_nav_buttons(self):
        mode = str(getattr(self._mpl_toolbar, "mode", "")).lower()
        self.pan_btn.config(state="normal")
        self.zoom_btn.config(state="normal")
        if "pan" in mode:
            self._manual_view = True
            self.pan_btn.config(style="Primary.TButton")
            self.zoom_btn.config(style="Tool.TButton")
        elif "zoom" in mode:
            self._manual_view = True
            self.zoom_btn.config(style="Primary.TButton")
            self.pan_btn.config(style="Tool.TButton")
        else:
            self.pan_btn.config(style="Tool.TButton")
            self.zoom_btn.config(style="Tool.TButton")

    def _on_plot_release(self, event):
        if event.inaxes in self.axes and getattr(self._mpl_toolbar, "mode", ""):
            self._manual_view = True

    def _on_plot_hover(self, event):
        if event.inaxes not in self.axes or event.xdata is None:
            self._on_plot_leave(event)
            return
        n = int(self.win_var.get())
        t_slice = list(self.d["t"])[-n:]
        if len(t_slice) < 2:
            return
        idx = bisect.bisect_left(t_slice, event.xdata)
        if idx >= len(t_slice):
            idx = len(t_slice) - 1
        elif idx > 0 and abs(t_slice[idx - 1] - event.xdata) < abs(t_slice[idx] - event.xdata):
            idx = idx - 1
        t_val = t_slice[idx]
        for ch in self._crosshairs:
            ch.set_xdata([t_val, t_val])
            ch.set_visible(True)

        def val_at(k):
            arr = list(self.d[k])[-n:]
            return arr[idx] if idx < len(arr) else 0.0

        self.cursor_lbl.config(
            text=f"t={t_val:.3f}s | Vbus={val_at('vbus'):.1f}V  Vbat={val_at('vbat'):.1f}V  "
                 f"Ibus={val_at('ibus'):.2f}A  Ibat={val_at('ibat'):.2f}A  Phase={val_at('phase'):.2f}deg",
            fg=FG_SECONDARY,
        )
        self.canvas.draw_idle()

    def _on_plot_leave(self, _event):
        changed = False
        for ch in self._crosshairs:
            if ch.get_visible():
                ch.set_visible(False)
                changed = True
        self.cursor_lbl.config(text="Hover a plot to inspect exact sample", fg=FG_MUTED)
        if changed:
            self.canvas.draw_idle()

    def _request_redraw(self):
        self._dirty = True
        self._last_plot = 0.0

    def _clear_fills(self):
        for poly in self._fills.values():
            try:
                poly.remove()
            except Exception:
                pass
        self._fills.clear()

    # --------------------------------------------------------- loop ---------
    def _term_add(self, text, tag=None):
        rec = ("msg", text, tag)
        self.term_pending.append(rec)

    def _drain(self):
        """Move everything queued by the reader thread into GUI-side buffers."""
        err = None
        n_new = 0
        d = self.d
        try:
            while True:
                kind, p = self.q.get_nowait()
                if kind == "pkt":
                    n_new += 1
                    self.latest = p
                    (_n, t, _mode, vr, br, ir, ibr, vb, vbt, ib, ibt, _pu, deg) = p
                    d["t"].append(t)
                    d["vbus"].append(vb); d["vbat"].append(vbt)
                    d["ibus"].append(ib); d["ibat"].append(ibt)
                    d["phase"].append(deg)
                    d["r_vbus"].append(vr); d["r_vbat"].append(br)
                    d["r_ibus"].append(ir); d["r_ibat"].append(ibr)
                    self.term_pending.append(("pkt", p, None))
                elif kind == "msg":
                    self.term_pending.append(("msg", p + "\n", "warn"))
                elif kind == "error":
                    err = p
        except queue.Empty:
            pass
        if n_new:
            self._dirty = True
            self._last_pkt_time = time.time()
        if len(self.term_pending) > 5000:
            del self.term_pending[:-5000]
        return err

    def _reset_power_strip(self):
        for lbl in self.pwr_labels.values():
            lbl.config(text="--")

    def _update_cards(self):
        if self._session_t0 is not None and self.reader:
            self.mode_card.set_timer(time.time() - self._session_t0)
        if not self.latest:
            return
        (_n, _t, mode, vr, br, ir, ibr, vb, vbt, ib, ibt, pu, deg) = self.latest
        c = self.cards
        c["vbus"].set(vb, f"{vb:.1f}", f"RAW {vr}", ".1f")
        c["vbat"].set(vbt, f"{vbt:.1f}", f"RAW {br}", ".1f")
        c["ibus"].set(ib, f"{ib:+.2f}", f"RAW {ir}", ".2f")
        c["ibat"].set(ibt, f"{ibt:+.2f}", f"RAW {ibr}", ".2f")
        c["phase"].set(deg, f"{deg:+.2f}", f"pu {pu:+.4f}", ".2f")
        self.mode_card.set_mode(mode)

        p_bus, p_bat, loss, eff = compute_power_metrics(vb, vbt, ib, ibt)
        self.pwr_labels["pbus"].config(text=format_power_w(p_bus))
        self.pwr_labels["pbat"].config(text=format_power_w(p_bat))
        self.pwr_labels["loss"].config(text=f"{loss:.1f} W")
        self.pwr_labels["eff"].config(text=f"{eff:.1f} %" if eff is not None else "-- %")

    def _redraw_plots(self):
        n = int(self.win_var.get())
        t = list(self.d["t"])[-n:]
        if len(t) < 2 or t[-1] <= t[0]:
            return

        series_cache = {}
        for key, ln in self.lines.items():
            vals = list(self.d[key])[-n:]
            series_cache[key] = vals
            ln.set_data(t, vals)

        self._clear_fills()

        if not self._manual_view:
            # Compute padded y-limits per subplot and clean area baselines
            ax_groups = [
                (self.axes[0], ["vbus", "vbat"], False),
                (self.axes[1], ["ibus", "ibat"], True),
                (self.axes[2], ["phase"], True),
                (self.axes[3], ["r_vbus", "r_vbat", "r_ibus", "r_ibat"], False),
            ]
            for ax, keys, zero_ref in ax_groups:
                ax.set_xlim(t[0], t[-1])
                ys = []
                for k in keys:
                    vis_key = k[2:] if k.startswith("r_") else k
                    if self._visible.get(vis_key, True):
                        ys.extend(series_cache[k])
                if ys:
                    y_min, y_max = min(ys), max(ys)
                    span = y_max - y_min
                    pad = max(span * 0.10, max(abs(y_max), abs(y_min), 1.0) * 0.01)
                    ax.set_ylim(y_min - pad, y_max + pad)
                    y_base = 0.0 if zero_ref else (y_min - pad)
                    for k in keys:
                        if not k.startswith("r_") and self._visible.get(k, True):
                            self._fills[k] = ax.fill_between(
                                t, series_cache[k], y_base,
                                color=self._line_colors[k], alpha=0.075, zorder=2,
                            )

        t0 = time.time()
        self.canvas.draw()                      # synchronous so we can time it
        # back off automatically if drawing is slow (big window / slow PC)
        self._plot_interval = max(PLOT_INTERVAL, 3 * (time.time() - t0))

    def _matches_filter(self, rec):
        kind, payload, tag = rec
        if self.log_level_var.get() == "Warnings & Errors" and kind == "pkt":
            return False
        q = self.filter_var.get().strip().lower()
        if not q:
            return True
        text = fmt_line(payload) if kind == "pkt" else payload
        return q in text.lower()

    def _insert_record(self, rec):
        kind, payload, tag = rec
        t = self.term
        if kind == "msg":
            t.insert("end", payload, (tag,) if tag else ())
            return
        (n, ts, mode, vr, br, ir, ibr, vb, vbt, ib, ibt, _pu, deg) = payload
        mlabel, _, _ = mode_info(mode)
        mtag = {1: "mode_chg", 0: "mode_idle", -1: "mode_dis"}.get(mode, "mode_other")
        t.insert("end", f"[{n:6d}] {ts:9.3f}s ", ("meta",))
        t.insert("end", f"{mlabel:<11s}", (mtag,))
        t.insert("end", f" ({mode:2d}) | ", ("meta",))
        t.insert("end", f"Vbus:{vb:6.1f}V ", ("vbus",))
        t.insert("end", f"Vbat:{vbt:6.1f}V ", ("vbat",))
        t.insert("end", f"Ibus:{ib:+6.2f}A ", ("ibus",))
        t.insert("end", f"Ibat:{ibt:+6.2f}A ", ("ibat",))
        t.insert("end", f"Phase:{deg:+7.2f}deg ", ("phase",))
        t.insert("end", f"| RAW({vr:5d}, {br:5d}, {ir:6d}, {ibr:6d})\n", ("raw",))

    def _rebuild_terminal(self):
        self.term.configure(state="normal")
        self.term.delete("1.0", "end")
        for rec in self.term_history:
            if self._matches_filter(rec):
                self._insert_record(rec)
        if self.autoscroll_var.get():
            self.term.see("end")
        self.term.configure(state="disabled")

    def _flush_terminal(self):
        if self.freeze_var.get() or not self.term_pending:
            return
        items = self.term_pending[-TERM_BATCH:]
        self.term_pending.clear()
        self.term.configure(state="normal")
        inserted = False
        for rec in items:
            self.term_history.append(rec)
            if self._matches_filter(rec):
                self._insert_record(rec)
                inserted = True
        if inserted:
            lines = int(self.term.index("end-1c").split(".")[0])
            if lines > TERM_MAX_LINES:
                self.term.delete("1.0", f"{lines - TERM_MAX_LINES + 1}.0")
            if self.autoscroll_var.get():
                self.term.see("end")
        self.term.configure(state="disabled")

    def _set_status_pill(self, text, fg, bg):
        self.status_pill.config(bg=bg, highlightbackground=fg)
        dot_ic = self.icons.get("dot", color=fg, size=10)
        if dot_ic:
            self.status_dot.config(bg=bg, image=dot_ic, text="")
        else:
            self.status_dot.config(bg=bg, fg=fg, text="o")
        self.status_lbl.config(text=text, fg=fg, bg=bg)

    def _tick(self):
        err = self._drain()
        if err:
            self._term_add(err + "\n", "err")
            self.disconnect()
            messagebox.showerror("Serial error", err)

        now = time.time()
        self._update_cards()
        self._flush_terminal()

        if self._dirty and not self.pause_plot_var.get() and now - self._last_plot >= self._plot_interval:
            self._redraw_plots()
            self._last_plot, self._dirty = now, False

        # connection status
        if self.reader:
            pk = self.reader.packet_count
            dr = self.reader.drop_count
            sk = self.reader.skipped_bytes
            if now - self._rate_t >= 1.0:
                self.rate = (pk - self._rate_n) / (now - self._rate_t)
                self._rate_t, self._rate_n = now, pk
            if self._last_pkt_time is None or now - self._last_pkt_time > 1.5:
                self._set_status_pill("CONNECTED · NO DATA", STATUS_WARN, STATUS_WARN_BG)
            else:
                self._set_status_pill(f"LIVE · {self.rate:4.1f} Hz", STATUS_LIVE, STATUS_LIVE_BG)
        else:
            pk, dr, sk, _cl = self.final_stats
            self.rate = 0.0
            self._set_status_pill("DISCONNECTED", FG_MUTED, STATUS_IDLE_BG)

        self.st_pkts.config(text=f"{pk:,}")
        self.st_drops.config(text=f"{dr:,}")
        if dr > 0:
            self.st_drops_box.config(bg=STATUS_ERR_BG, highlightbackground=STATUS_ERR)
            self.st_drops.config(bg=STATUS_ERR_BG, fg=STATUS_ERR)
        else:
            self.st_drops_box.config(bg=BG_SURFACE, highlightbackground=BORDER_SUBTLE)
            self.st_drops.config(bg=BG_SURFACE, fg=FG_SECONDARY)
        self.st_skip.config(text=f"{sk:,} B")
        self.st_rate.config(text=f"{self.rate:5.1f} pkt/s")

        if self.csv_path:
            csv_name = Path(self.csv_path).name
            self.st_csv.config(text=f"logs/{csv_name}", fg=C_POWER)
        else:
            self.st_csv.config(
                text="OFF" if not self.reader else "NO LOGGING",
                fg=FG_MUTED,
            )

        self.after(50, self._tick)


if __name__ == "__main__":
    App().mainloop()
