#!/usr/bin/env python3
"""
DAB Telemetry Monitor  --  GUI version of the serial logger.

Requires:  pip install pyserial matplotlib
(tkinter ships with the standard Windows Python installer.)

Packet format (unchanged from the CLI script):
    0xAA 0x55 | '<HHhhfffffh' (30 bytes)
    vbus_raw, vbat_raw, ibus_raw, ibat_raw,
    mcu_vbus_V, mcu_vbat_V, mcu_ibus_A, mcu_ibat_A, mcu_phase_pu, mode

Pick port "DEMO" in the port box to run with simulated data (no hardware).
"""
import csv
import math
import queue
import struct
import threading
import time
import tkinter as tk
from collections import deque
from datetime import datetime
from tkinter import messagebox, ttk

import serial
import serial.tools.list_ports
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure

# ----------------------------------------------------------------- CONFIG --
DEFAULT_PORT = "COM9"
DEFAULT_BAUD = 115200          # MUST match SysConfig SCI baud. Verify, don't assume.
HEADER = b"\xAA\x55"
PAYLOAD_FMT = "<HHhhfffffh"
PAYLOAD_SIZE = struct.calcsize(PAYLOAD_FMT)      # 30
FRAME_LEN = len(HEADER) + PAYLOAD_SIZE
PARTIAL_TIMEOUT = 0.25         # s: header seen but payload never completed -> drop

HISTORY = 20000                # samples kept in memory for plots
PLOT_INTERVAL = 0.10           # s between plot redraws (10 Hz is plenty)
TERM_MAX_LINES = 1000          # terminal scrollback
TERM_BATCH = 200               # max lines inserted per GUI tick (CSV always gets all)

CSV_HEADER = [
    "Time_s", "Mode",
    "Vbus_RAW", "Vbat_RAW", "Ibus_RAW", "Ibat_RAW",
    "MCU_Vbus_V", "MCU_Vbat_V", "MCU_Ibus_A", "MCU_Ibat_A", "MCU_Phase_deg",
]

# ----------------------------------------------------------------- THEME ---
BG, CARD, GRID = "#14161a", "#1e222a", "#2c313c"
FG, MUTED = "#e6e6e6", "#8a93a2"
C_VBUS, C_VBAT = "#4fc3f7", "#ffb74d"
C_IBUS, C_IBAT = "#81c784", "#ef5350"
C_PHASE, C_MODE = "#ba68c8", "#fff176"

KEYS = ["t", "vbus", "vbat", "ibus", "ibat", "phase",
        "r_vbus", "r_vbat", "r_ibus", "r_ibat"]


def fmt_line(r):
    """Same layout as the original terminal print, plus a timestamp."""
    (n, t, mode, vr, br, ir, ibr, vb, vbt, ib, ibt, _pu, deg) = r
    return (f"[{n:6d}] {t:9.3f}s Mode:{mode:2d} | "
            f"RAW(Vbus={vr:5d} Vbat={br:5d} Ibus={ir:6d} Ibat={ibr:6d}) | "
            f"Vbus:{vb:6.1f}V Vbat:{vbt:6.1f}V "
            f"Ibus:{ib:6.2f}A Ibat:{ibt:6.2f}A | Phase:{deg:7.2f}deg\n")


# ---------------------------------------------------------- DEMO SOURCE ----
class DemoSerial:
    """Minimal fake serial port: emits valid packets (plus a little garbage)."""
    name = "DEMO"

    def __init__(self, rate=50):
        self.rate, self._t0, self._sent = rate, time.time(), 0
        self._pending = bytearray()

    def _gen(self):
        due = int((time.time() - self._t0) * self.rate)
        while self._sent < due:
            t = self._sent / self.rate
            vbus = 400 + 5 * math.sin(2 * math.pi * 0.5 * t)
            vbat = 48 + 1.5 * math.sin(2 * math.pi * 0.2 * t)
            ibus = 2.0 + 0.5 * math.sin(2 * math.pi * 1.0 * t)
            ibat = 20.0 + 3.0 * math.sin(2 * math.pi * 0.3 * t)
            pu = 0.10 + 0.05 * math.sin(2 * math.pi * 0.1 * t)
            mode = 1 + int(t // 10) % 3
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

    def stop(self):
        self._stop_evt.set()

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

            while True:
                idx = buf.find(HEADER)
                if idx < 0:                       # no header: keep last byte (might be 0xAA)
                    if len(buf) > 1:
                        self.skipped_bytes += len(buf) - 1
                        del buf[:-1]
                    break
                if idx > 0:                       # garbage before header -> resync
                    self.skipped_bytes += idx
                    del buf[:idx]

                if len(buf) < FRAME_LEN:          # header found, payload incomplete
                    now = time.time()
                    if partial_since is None:
                        partial_since = now
                    elif now - partial_since > PARTIAL_TIMEOUT:
                        self.drop_count += 1
                        self.q.put(("msg",
                                    f"Packet dropped (got {len(buf) - 2}/{PAYLOAD_SIZE} bytes). "
                                    f"Total drops: {self.drop_count}"))
                        del buf[:1]
                        partial_since = None
                        continue
                    break

                partial_since = None
                payload = bytes(buf[2:FRAME_LEN])
                del buf[:FRAME_LEN]

                (vbus_raw, vbat_raw, ibus_raw, ibat_raw,
                 vbus, vbat, ibus, ibat, phase_pu, mode) = struct.unpack(PAYLOAD_FMT, payload)
                phase_deg = 360 * phase_pu
                t_now = time.time() - t0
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


# ------------------------------------------------------------- WIDGETS -----
class ValueCard(tk.Frame):
    """Big live value + raw value underneath."""

    def __init__(self, parent, title, unit, color):
        super().__init__(parent, bg=CARD, highlightbackground=GRID, highlightthickness=1)
        head = tk.Frame(self, bg=CARD)
        head.pack(fill="x", padx=12, pady=(8, 0))
        tk.Label(head, text=title, bg=CARD, fg=MUTED, font=("Segoe UI", 11, "bold")).pack(side="left")
        tk.Label(head, text=unit, bg=CARD, fg=MUTED, font=("Segoe UI", 11)).pack(side="right")
        self.val = tk.Label(self, text="--", bg=CARD, fg=color, font=("Consolas", 32, "bold"))
        self.val.pack(padx=12)
        self.raw = tk.Label(self, text=" ", bg=CARD, fg=MUTED, font=("Consolas", 11))
        self.raw.pack(padx=12, pady=(0, 8))

    def set(self, value_text, raw_text=" "):
        self.val.config(text=value_text)
        self.raw.config(text=raw_text)


# ----------------------------------------------------------------- APP -----
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("DAB Telemetry Monitor")
        self.geometry("1500x950")
        self.configure(bg=BG)

        self.q = queue.Queue()
        self.ser = self.reader = self.csv_file = None
        self.csv_path = None
        self.d = {k: deque(maxlen=HISTORY) for k in KEYS}
        self.term_pending = []
        self.latest = None
        self.final_stats = (0, 0, 0)
        self._dirty = False
        self._last_plot = 0.0
        self._plot_interval = PLOT_INTERVAL
        self._rate_t, self._rate_n, self.rate = time.time(), 0, 0.0
        self._last_pkt_time = None

        self._style()
        self._build_topbar()
        self._build_cards()
        self._build_main()
        self._build_statusbar()
        self.refresh_ports()

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(50, self._tick)

    # ---------------------------------------------------------- build ------
    def _style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", background=BG, foreground=FG, fieldbackground=CARD, bordercolor=GRID)
        s.configure("TButton", background=CARD, foreground=FG, padding=6)
        s.map("TButton", background=[("active", "#2a2f3a")])
        s.configure("TCheckbutton", background=BG, foreground=FG)
        s.map("TCheckbutton", background=[("active", BG)])
        s.configure("TCombobox", fieldbackground=CARD, background=CARD, foreground=FG, arrowcolor=FG)
        s.map("TCombobox", fieldbackground=[("readonly", CARD)], foreground=[("readonly", FG)])
        s.configure("Accent.TButton", background="#2e7d32", foreground="white", padding=6)
        s.map("Accent.TButton", background=[("active", "#388e3c")])
        s.configure("Stop.TButton", background="#c62828", foreground="white", padding=6)
        s.map("Stop.TButton", background=[("active", "#d32f2f")])
        self.option_add("*TCombobox*Listbox.background", CARD)
        self.option_add("*TCombobox*Listbox.foreground", FG)

    def _build_topbar(self):
        bar = ttk.Frame(self, padding=(10, 8))
        bar.pack(fill="x")
        ttk.Label(bar, text="Port").pack(side="left")
        self.port_var = tk.StringVar(value=DEFAULT_PORT)
        self.port_cb = ttk.Combobox(bar, textvariable=self.port_var, width=12)
        self.port_cb.pack(side="left", padx=(4, 2))
        ttk.Button(bar, text="⟳", width=3, command=self.refresh_ports).pack(side="left")

        ttk.Label(bar, text="Baud").pack(side="left", padx=(12, 0))
        self.baud_var = tk.StringVar(value=str(DEFAULT_BAUD))
        self.baud_cb = ttk.Combobox(
            bar, textvariable=self.baud_var, width=9,
            values=["9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600"])
        self.baud_cb.pack(side="left", padx=4)

        self.log_var = tk.BooleanVar(value=True)
        self.log_chk = ttk.Checkbutton(bar, text="Log to CSV", variable=self.log_var)
        self.log_chk.pack(side="left", padx=12)

        self.conn_btn = ttk.Button(bar, text="Connect", style="Accent.TButton", command=self.toggle_connection)
        self.conn_btn.pack(side="left", padx=4)

        self.status_lbl = tk.Label(bar, text="● DISCONNECTED", bg=BG, fg=MUTED, font=("Segoe UI", 11, "bold"))
        self.status_lbl.pack(side="right", padx=8)

    def _build_cards(self):
        row = tk.Frame(self, bg=BG)
        row.pack(fill="x", padx=10, pady=(0, 6))
        specs = [("vbus", "Vbus", "V", C_VBUS), ("vbat", "Vbat", "V", C_VBAT),
                 ("ibus", "Ibus", "A", C_IBUS), ("ibat", "Ibat", "A", C_IBAT),
                 ("phase", "Phase", "deg", C_PHASE), ("mode", "Mode", "", C_MODE)]
        self.cards = {}
        for i, (key, title, unit, color) in enumerate(specs):
            c = ValueCard(row, title, unit, color)
            c.grid(row=0, column=i, sticky="nsew", padx=4)
            row.columnconfigure(i, weight=1, uniform="cards")
            self.cards[key] = c

    def _build_main(self):
        pw = ttk.PanedWindow(self, orient="vertical")
        pw.pack(fill="both", expand=True, padx=10, pady=(0, 4))
        plot_frame, term_frame = ttk.Frame(pw), ttk.Frame(pw)
        pw.add(plot_frame, weight=3)
        pw.add(term_frame, weight=1)

        # --- plot toolbar
        tb = ttk.Frame(plot_frame)
        tb.pack(fill="x", pady=(0, 2))
        ttk.Label(tb, text="Plot window (samples)").pack(side="left")
        self.win_var = tk.StringVar(value="1000")
        ttk.Combobox(tb, textvariable=self.win_var, width=7, state="readonly",
                     values=["200", "500", "1000", "2000", "5000", "10000", "20000"]
                     ).pack(side="left", padx=6)
        self.pause_plot_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(tb, text="Pause plots", variable=self.pause_plot_var).pack(side="left", padx=10)
        ttk.Button(tb, text="Clear plots", command=self.clear_plots).pack(side="left")

        # --- figure
        self.fig = Figure(figsize=(10, 6), facecolor=BG, layout="constrained")
        axs = self.fig.subplots(2, 2).flatten()
        self.axes = list(axs)
        titles = ["Voltages (V)", "Currents (A)", "Phase (deg)", "Raw ADC counts"]
        for ax, title in zip(self.axes, titles):
            ax.set_facecolor(CARD)
            ax.tick_params(colors=MUTED, labelsize=8)
            for sp in ax.spines.values():
                sp.set_color(GRID)
            ax.grid(True, color=GRID, lw=0.5)
            ax.set_title(title, color=FG, fontsize=10, loc="left")
            ax.set_xlabel("Time (s)", color=MUTED, fontsize=8)

        def mk(ax, label, color):
            return ax.plot([], [], color=color, lw=1.4, label=label)[0]

        a_v, a_i, a_p, a_r = self.axes
        self.lines = {
            "vbus": mk(a_v, "Vbus", C_VBUS), "vbat": mk(a_v, "Vbat", C_VBAT),
            "ibus": mk(a_i, "Ibus", C_IBUS), "ibat": mk(a_i, "Ibat", C_IBAT),
            "phase": mk(a_p, "Phase", C_PHASE),
            "r_vbus": mk(a_r, "Vbus", C_VBUS), "r_vbat": mk(a_r, "Vbat", C_VBAT),
            "r_ibus": mk(a_r, "Ibus", C_IBUS), "r_ibat": mk(a_r, "Ibat", C_IBAT),
        }
        for ax in (a_v, a_i, a_r):
            ax.legend(loc="upper left", fontsize=8, facecolor=CARD, edgecolor=GRID, labelcolor=FG)

        self.canvas = FigureCanvasTkAgg(self.fig, master=plot_frame)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)

        # --- terminal
        tb2 = ttk.Frame(term_frame)
        tb2.pack(fill="x", pady=(4, 2))
        ttk.Label(tb2, text="Packet log").pack(side="left")
        self.freeze_var = tk.BooleanVar(value=False)
        self.autoscroll_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(tb2, text="Freeze", variable=self.freeze_var).pack(side="left", padx=10)
        ttk.Checkbutton(tb2, text="Autoscroll", variable=self.autoscroll_var).pack(side="left")
        ttk.Button(tb2, text="Clear", command=self.clear_terminal).pack(side="left", padx=10)

        inner = ttk.Frame(term_frame)
        inner.pack(fill="both", expand=True)
        self.term = tk.Text(inner, height=10, wrap="none", bg="#0b0d10", fg="#c9d1d9",
                            font=("Consolas", 9), state="disabled", relief="flat")
        ys = ttk.Scrollbar(inner, orient="vertical", command=self.term.yview)
        xs = ttk.Scrollbar(inner, orient="horizontal", command=self.term.xview)
        self.term.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.term.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        inner.rowconfigure(0, weight=1)
        inner.columnconfigure(0, weight=1)
        self.term.tag_configure("warn", foreground="#ffb74d")
        self.term.tag_configure("err", foreground="#ef5350")
        self.term.tag_configure("info", foreground="#4fc3f7")

    def _build_statusbar(self):
        self.stats_lbl = tk.Label(self, text="", bg=BG, fg=MUTED, anchor="w", font=("Consolas", 10))
        self.stats_lbl.pack(fill="x", padx=12, pady=(0, 6))

    # ------------------------------------------------------- actions -------
    def refresh_ports(self):
        ports = [p.device for p in serial.tools.list_ports.comports()]
        self.port_cb["values"] = ports + ["DEMO"]

    def toggle_connection(self):
        if self.reader:
            self.disconnect()
        else:
            self.connect()

    def connect(self):
        port = self.port_var.get().strip()
        try:
            baud = int(self.baud_var.get())
        except ValueError:
            messagebox.showerror("Baud rate", "Baud rate must be an integer.")
            return
        try:
            ser = DemoSerial() if port.upper() == "DEMO" else serial.Serial(port, baud, timeout=0.05)
        except Exception as e:
            messagebox.showerror("Error opening serial port", str(e))
            return

        self.csv_file, self.csv_path = None, None
        if self.log_var.get():
            self.csv_path = datetime.now().strftime("DAB_TestLog_%Y%m%d_%H%M%S.csv")
            self.csv_file = open(self.csv_path, "w", newline="")
            csv.writer(self.csv_file).writerow(CSV_HEADER)
            self.csv_file.flush()

        while not self.q.empty():          # drop stale packets from a previous session
            self.q.get_nowait()
        self.clear_plots()
        self.latest = None
        self._last_pkt_time = None
        self._rate_t, self._rate_n, self.rate = time.time(), 0, 0.0

        self.ser = ser
        self.reader = SerialReader(ser, self.csv_file, self.q)
        self.reader.start()

        self.conn_btn.config(text="Disconnect", style="Stop.TButton")
        for w in (self.port_cb, self.baud_cb, self.log_chk):
            w.config(state="disabled")
        self._term_add(f"--- Connected to {getattr(ser, 'name', port)} @ {baud} baud | "
                       f"logging to: {self.csv_path or 'OFF'} | payload {PAYLOAD_SIZE} bytes ---\n", "info")

    def disconnect(self):
        if not self.reader:
            return
        self.reader.stop()
        self.reader.join(timeout=1.5)
        self._drain()                                   # show whatever was still queued
        r = self.reader
        self.final_stats = (r.packet_count, r.drop_count, r.skipped_bytes)
        try:
            self.ser.close()
        except Exception:
            pass
        if self.csv_file:
            self.csv_file.close()
        self._term_add(f"--- Exiting. Logged {r.packet_count} packets, {r.drop_count} dropped. ---\n", "info")
        self.reader = self.ser = self.csv_file = None

        self.conn_btn.config(text="Connect", style="Accent.TButton")
        self.port_cb.config(state="normal")
        self.baud_cb.config(state="normal")
        self.log_chk.config(state="normal")

    def clear_plots(self):
        for dq in self.d.values():
            dq.clear()
        for ln in self.lines.values():
            ln.set_data([], [])
        self.canvas.draw_idle()

    def clear_terminal(self):
        self.term_pending.clear()
        self.term.configure(state="normal")
        self.term.delete("1.0", "end")
        self.term.configure(state="disabled")

    def on_close(self):
        self.disconnect()
        self.destroy()

    # --------------------------------------------------------- loop ---------
    def _term_add(self, text, tag=None):
        self.term_pending.append((text, tag))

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
                    self.term_pending.append((fmt_line(p), None))
                elif kind == "msg":
                    self.term_pending.append((p + "\n", "warn"))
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

    def _update_cards(self):
        if not self.latest:
            return
        (_n, _t, mode, vr, br, ir, ibr, vb, vbt, ib, ibt, pu, deg) = self.latest
        c = self.cards
        c["vbus"].set(f"{vb:.1f}", f"RAW {vr}")
        c["vbat"].set(f"{vbt:.1f}", f"RAW {br}")
        c["ibus"].set(f"{ib:.2f}", f"RAW {ir}")
        c["ibat"].set(f"{ibt:.2f}", f"RAW {ibr}")
        c["phase"].set(f"{deg:.2f}", f"pu {pu:.4f}")
        c["mode"].set(f"{mode}", " ")

    def _redraw_plots(self):
        n = int(self.win_var.get())
        t = list(self.d["t"])[-n:]
        if len(t) < 2 or t[-1] <= t[0]:
            return
        for key, ln in self.lines.items():
            ln.set_data(t, list(self.d[key])[-n:])
        for ax in self.axes:
            ax.set_xlim(t[0], t[-1])
            ax.relim()
            ax.autoscale_view(scalex=False, scaley=True)
        t0 = time.time()
        self.canvas.draw()                      # synchronous so we can time it
        # back off automatically if drawing is slow (big window / slow PC)
        self._plot_interval = max(PLOT_INTERVAL, 3 * (time.time() - t0))

    def _flush_terminal(self):
        if self.freeze_var.get() or not self.term_pending:
            return
        items = self.term_pending[-TERM_BATCH:]
        self.term_pending.clear()
        self.term.configure(state="normal")
        for text, tag in items:
            self.term.insert("end", text, (tag,) if tag else ())
        lines = int(self.term.index("end-1c").split(".")[0])
        if lines > TERM_MAX_LINES:
            self.term.delete("1.0", f"{lines - TERM_MAX_LINES + 1}.0")
        if self.autoscroll_var.get():
            self.term.see("end")
        self.term.configure(state="disabled")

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
            if self._last_pkt_time is None or now - self._last_pkt_time > 1.5:
                self.status_lbl.config(text="● CONNECTED – NO DATA", fg="#ffb74d")
            else:
                self.status_lbl.config(text="● LIVE", fg="#66bb6a")
            pk, dr, sk = self.reader.packet_count, self.reader.drop_count, self.reader.skipped_bytes
        else:
            self.status_lbl.config(text="● DISCONNECTED", fg=MUTED)
            pk, dr, sk = self.final_stats

        # packet rate, updated once per second
        if now - self._rate_t >= 1.0:
            self.rate = (pk - self._rate_n) / (now - self._rate_t) if self.reader else 0.0
            self._rate_t, self._rate_n = now, pk
        self.stats_lbl.config(
            text=f"Packets: {pk}   Drops: {dr}   Resync bytes skipped: {sk}   "
                 f"Rate: {self.rate:5.1f} pkt/s   CSV: {self.csv_path or ('OFF' if not self.reader else '-')}")

        self.after(50, self._tick)


if __name__ == "__main__":
    App().mainloop()