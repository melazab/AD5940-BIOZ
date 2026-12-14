#!/usr/bin/env python3
"""Build/flash/run the AD5940-BIOZ example firmwares and plot impedance data.

Talks to the board the same way we've been doing by hand all session:
'make' + copy the .bin to the DAPLink mass-storage mount + an SWD reset
through that same probe (see daplink_reset.py),
then 'zero'/'start' (sweep firmwares), 'start <Hz>'/'stop' (time-series-bioz),
or 'zero <Hz>'/'start <Hz>'/'stop' (time-series-bioz-2wire, whose 'zero <Hz>'
captures an RLIMIT/isolation-cap offset baseline instead of a sweep-point
table) over the UART console, parsing the same lines the firmware prints.
The plot switches between a frequency sweep view and a vs.-sample-number
time-series view automatically based on which line format is actually
coming in.
"""
import bisect
import csv
import json
import math
import os
import queue
import re
import struct
import subprocess
import sys
import threading
import time
import tkinter as tk
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from tkinter import ttk, scrolledtext, filedialog

import serial
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
from serial.tools import list_ports

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Each directory's Makefile TARGET is its own name with '-' -> '_' (confirmed
# against measure-2wire-bioz/measure-4wire-bioz/time-series-bioz/
# time-series-bioz-2wire).
FIRMWARE_DIRS = [
    "measure-2wire-bioz",
    "measure-4wire-bioz",
    "time-series-bioz",
    "time-series-bioz-2wire",
]

# Both print the same "sample=N freq=...Hz Z=(...)..." line format and
# understand the same "start <Hz>"/"stop" UART commands -- see
# time-series-bioz-2wire/README.md for how the 2-wire one differs (CE0/AIN1
# header). The 2-wire one additionally understands "zero <Hz>", to capture
# an RLIMIT/isolation-cap offset baseline at that frequency the way the
# sweep firmwares' bare "zero" does per sweep point -- see zero_ts_btn.
TIME_SERIES_FIRMWARES = {"time-series-bioz", "time-series-bioz-2wire"}
TIME_SERIES_2WIRE_FIRMWARE = "time-series-bioz-2wire"

# Sweep firmwares (measure-*-bioz) print "freq=...Hz Z=(...)..." lines --
# the time-series firmwares send per-sample data as binary frames instead
# (see SAMPLE_FRAME_SYNC/parse_sample_frame below), not as text.
DATA_LINE_RE = re.compile(
    r"freq=([\d.eE+-]+)Hz\s+Z=\(([-\d.eE+]+),([-\d.eE+]+)\)ohm\s+"
    r"\|Z\|=([\d.eE+-]+)ohm\s+phase=([-\d.eE+]+)deg"
)

# Cap how many time-series points are kept in memory for the *live plot* --
# it streams forever (no natural end, unlike a 40-point sweep), so without a
# cap memory would grow without bound on a long run. This is independent of
# CSV recording (see _on_record_toggle), which streams straight to disk and
# isn't bounded by this. 12000 covers a full 60s of scrollback at the
# 2-wire firmware's 200Hz BIOZODR (the fastest of the two time-series
# firmwares) -- the x-axis window control (ts_window_var) then just slices
# into whatever of that is actually buffered, so the 4-wire firmware's much
# slower 5Hz rate ends up with proportionally more (~40 minutes) of
# scrollback for free.
TIME_SERIES_MAXLEN = 12000


@dataclass(frozen=True)
class FlashTarget:
    device: str
    serial: str
    mount: str = ""

    @property
    def label(self):
        return f"{self.device} — {self.serial or 'unknown serial'}"


def normalize_uid(value):
    """DAPLink unique IDs are hex, but sources disagree on case: DETAILS.TXT
    and Linux report lowercase, while pyserial on Windows reports the COM
    port's ID uppercase (from the PnP device ID). Compare them lowercase."""
    return (value or "").strip().lower()


def read_daplink_serial(mount):
    """DAPLink exposes its USB unique ID in DETAILS.TXT."""
    try:
        details = (Path(mount) / "DETAILS.TXT").read_text(errors="replace")
    except OSError:
        return ""
    match = re.search(r"^Unique ID:\s*([0-9a-fA-F]+)\s*$", details, re.MULTILINE)
    return normalize_uid(match.group(1)) if match else ""


def list_flash_targets():
    """Enumerate every DAPLink volume, retaining its probe identity."""
    if sys.platform == "win32":
        import ctypes

        targets = []
        kernel32 = ctypes.windll.kernel32
        bitmask = kernel32.GetLogicalDrives()
        for i in range(26):
            if not (bitmask & (1 << i)):
                continue
            drive = f"{chr(65 + i)}:\\"
            name_buf = ctypes.create_unicode_buffer(261)
            ok = kernel32.GetVolumeInformationW(
                drive, name_buf, len(name_buf), None, None, None, None, 0
            )
            if ok and name_buf.value == "DAPLINK":
                targets.append(FlashTarget(drive, read_daplink_serial(drive), drive))
        return targets

    proc = subprocess.run(
        ["lsblk", "--json", "--paths", "-o", "NAME,LABEL,SERIAL,MOUNTPOINT"],
        capture_output=True, text=True, check=True,
    )
    targets = []

    def visit(devices, parent_serial=""):
        for device in devices:
            serial_number = normalize_uid(device.get("serial") or parent_serial)
            if device.get("label") == "DAPLINK":
                targets.append(FlashTarget(
                    device["name"], serial_number, device.get("mountpoint") or ""
                ))
            visit(device.get("children", []), serial_number)

    visit(json.loads(proc.stdout)["blockdevices"])
    return sorted(targets, key=lambda target: target.device)


def resolve_flash_target(selected):
    """Re-resolve by serial so a reused device path cannot select another board."""
    if not re.fullmatch(r"[0-9a-fA-F]+", selected.serial):
        raise ValueError("Selected board has no valid unique ID; cannot safely flash/reset it.")
    matches = [t for t in list_flash_targets() if t.serial == selected.serial]
    if len(matches) != 1:
        raise ValueError("Selected board is disconnected or its unique ID is ambiguous. Refresh targets.")
    return matches[0]


def flash_board(log, project_dir, bin_path, selected):
    """Copy bin_path to one DAPLink's drive (mounting it first if needed),
    verify the drive is that probe, then reset only that board. Returns
    True once reset; False if the copy worked but the reset didn't. Raises
    on anything that stops the copy."""
    selected = resolve_flash_target(selected)
    if not selected.mount and sys.platform != "win32":
        log(f"Mounting {selected.device} ...")
        r = subprocess.run(
            ["udisksctl", "mount", "-b", selected.device],
            capture_output=True, text=True, check=True,
        )
        log(r.stdout + r.stderr)
        selected = resolve_flash_target(selected)
    mount = selected.mount
    if not mount:
        raise ValueError("Could not determine the selected board's DAPLink mount point.")
    # Confirm the mounted filesystem belongs to the chosen probe before
    # writing, including when USB device paths changed during the build.
    if read_daplink_serial(mount) != selected.serial:
        raise ValueError("Mounted DAPLink unique ID does not match the selected board.")

    dest_path = Path(mount) / bin_path.name
    log(f"Copying {bin_path.name} to {mount} ...")
    # Write + explicit fsync instead of shelling out to cp/sync (the
    # latter doesn't exist on Windows) -- a plain copy can return before
    # the data actually leaves the OS cache over USB, in which case
    # DAPLink never sees a complete file and silently keeps running
    # whatever was flashed before. fsync forces it out for real, on
    # both platforms.
    with open(bin_path, "rb") as fsrc, open(dest_path, "wb") as fdst:
        fdst.write(fsrc.read())
        fdst.flush()
        os.fsync(fdst.fileno())

    log("Resetting target ...")
    ok, output = reset_board(selected.serial, project_dir)
    if output.strip():
        log(output.strip())
    if not ok:
        log("Firmware copied, but reset failed. Press reset on the selected board.")
        return False
    log(f"=== Flash complete: {selected.label} ===")
    return True


# ARM/Mbed's registered USB vendor ID -- what the ADICUP3029's DAPLink CDC
# UART enumerates under, with the probe's unique ID as its USB serial number
# (the same ID DETAILS.TXT/lsblk report for its mass-storage drive).
DAPLINK_USB_VID = 0x0D28

# Board-dropdown entry meaning "every DAPLink board": Connect, Build & Flash
# and the run controls then act on all of them.
ALL_BOARDS = "all-boards"


@dataclass(frozen=True)
class Board:
    """One entry of the Board dropdown: a DAPLink probe (serial = its unique
    ID) with whichever of its serial port and flash drive are present, or a
    plain non-DAPLink serial port (serial == ""), which can only be
    connected to, never flashed or reset."""
    serial: str
    port: str = ""
    flash: "FlashTarget | None" = None

    @property
    def key(self):
        return self.serial or self.port

    @property
    def label(self):
        if not self.serial:
            return f"{self.port} (not a DAPLink board: serial only)"
        port = self.port or "no serial port"
        drive = self.flash.device if self.flash else "no flash drive"
        return f"{port} · {drive} — {self.serial}"


def list_boards():
    """Pair each DAPLink's serial port with its flash drive by unique ID, so
    the GUI can't flash one board while listening to another."""
    flash_by_serial = {}
    for target in list_flash_targets():
        if target.serial:
            flash_by_serial.setdefault(target.serial, target)
    ports_by_serial = {}
    other_ports = []
    for p in list_ports.comports():
        serial_number = normalize_uid(p.serial_number)
        if p.vid == DAPLINK_USB_VID and serial_number:
            ports_by_serial.setdefault(serial_number, p.device)
        elif p.vid is not None or sys.platform == "win32":
            # On Linux, skip the legacy /dev/ttyS* placeholders pyserial
            # lists with no hardware behind them (dozens on some machines);
            # one can still be typed into the Board box by hand.
            other_ports.append(p.device)
    boards = [
        Board(serial, ports_by_serial.get(serial, ""), flash_by_serial.get(serial))
        for serial in sorted(set(flash_by_serial) | set(ports_by_serial))
    ]
    return boards + [Board("", port) for port in sorted(other_ports)]


def reset_board(serial_number, project_dir):
    """Reset only the probe with this unique ID. Returns (ok, log text).

    On Linux this goes straight to the probe over CMSIS-DAP HID (see
    daplink_reset.py for why not OpenOCD 0.12.0: `adapter serial` crashes
    it). Elsewhere it still shells out to OpenOCD."""
    if sys.platform.startswith("linux"):
        import daplink_reset

        # Retry for a few seconds: right after a drag-and-drop flash the
        # probe can briefly drop off USB while DAPLink remounts its drive.
        deadline = time.monotonic() + 5.0
        while True:
            try:
                dpidr = daplink_reset.reset_target(serial_number)
            except (OSError, daplink_reset.DapError) as exc:
                if time.monotonic() >= deadline:
                    return False, f"SWD reset failed: {exc}"
                time.sleep(0.5)
                continue
            return True, f"SWD reset sent (DPIDR 0x{dpidr:08x})."
    # "reset run" already leaves the core running -- a trailing "resume" on
    # top of that isn't a no-op, it errors ("not halted", "context restore
    # failed, aborting resume") because resume expects a halted core.
    # Confirmed on real hardware: with "resume" included, the target came
    # up unresponsive (no UART output at all) after a flash.
    try:
        proc = subprocess.run(
            ["openocd", "-f", "openocd/aducm3029.cfg",
             "-c", f"adapter serial {serial_number}", "-c", "init",
             "-c", "reset run", "-c", "shutdown"],
            cwd=project_dir, capture_output=True, text=True,
        )
    except FileNotFoundError:
        return False, "openocd not found on PATH."
    return proc.returncode == 0, proc.stdout + proc.stderr


# The two time-series firmwares stream per-sample data as fixed-size binary
# frames instead of a printf'd text line -- see time-series-bioz-2wire/
# main.c's SendSampleBinary for the full rationale (printf's float
# formatting mallocs scratch space per call, which fragmented that
# firmware's 4KB heap and hung it after a few tens of thousands of
# samples). Everything else those firmwares print (banner, prompts, "Zero
# calibration captured...", "Stopped.") is still plain newline-terminated
# text, so the two are told apart by SYNC, which never appears in that text
# output -- see SerialReader.run().
SAMPLE_FRAME_SYNC = b"\xaa\x55"
SAMPLE_FRAME_LEN = 16


def parse_sample_frame(frame):
    """Decodes one SAMPLE_FRAME_LEN-byte binary sample frame (layout
    documented in SendSampleBinary). Returns (sample_num, real, imag,
    apply_baseline), or None if the checksum doesn't match."""
    checksum = 0
    for b in frame[:15]:
        checksum ^= b
    if checksum != frame[15]:
        return None
    sample_num = struct.unpack_from("<I", frame, 2)[0]
    apply_baseline = bool(frame[6] & 1)
    real, imag = struct.unpack_from("<ff", frame, 7)
    return sample_num, real, imag, apply_baseline


class SerialReader(threading.Thread):
    """Reads from an open serial port into a queue, as ("line", text) for
    plain newline-terminated text or ("sample", parsed) for a binary sample
    frame (see parse_sample_frame) -- the two are mixed on the same wire for
    the time-series firmwares. The GUI thread drains the queue via Tk's
    .after() polling loop, since Tk isn't thread-safe to touch directly from
    here. Every item is prefixed with `source` (the board's Connection key),
    since several boards' readers share one queue."""

    def __init__(self, ser, out_queue, source=""):
        super().__init__(daemon=True)
        self.ser = ser
        self.out_queue = out_queue
        self.source = source
        self.stop_flag = threading.Event()

    def _put(self, kind, payload):
        self.out_queue.put((self.source, kind, payload))

    def run(self):
        buf = b""
        while not self.stop_flag.is_set():
            try:
                # Deliberately small: a large read() lets many already-
                # buffered sample frames return in one call, which then get
                # timestamped (see parse loop below) within microseconds of
                # each other in a tight loop -- visible on the time-series
                # plot as samples clustering at nearly the same x with a gap
                # before the next cluster, not reflecting when they actually
                # arrived. 16 bytes = exactly one sample frame (confirmed
                # this mattered in practice: an earlier 32-byte version --
                # exactly *two* frames -- still paired up every sample with
                # its neighbor at an identical timestamp in real recorded
                # data). A partial text line is harmless too; partial data
                # just accumulates in buf across calls either way.
                chunk = self.ser.read(16)
            except (serial.SerialException, OSError, TypeError):
                # Closing the port from the main thread while this call is
                # blocked (timeout=0.2 means it can't block for long, but
                # the race is still possible) leaves pyserial's internal fd
                # as None -- os.read(None, ...) raises TypeError, not
                # SerialException. Either way, the port's gone; stop.
                break
            if not chunk:
                continue
            buf += chunk
            while True:
                sync_idx = buf.find(SAMPLE_FRAME_SYNC)
                nl_idx = buf.find(b"\n")
                if sync_idx != -1 and (nl_idx == -1 or sync_idx < nl_idx):
                    if len(buf) < sync_idx + SAMPLE_FRAME_LEN:
                        break  # rest of the frame hasn't arrived yet
                    if sync_idx > 0:
                        # Leftover bytes before the frame with no
                        # terminating newline yet -- firmware only ever
                        # starts a frame right after a complete printf'd
                        # line, so this shouldn't normally happen, but
                        # surface it rather than silently dropping it.
                        leftover = buf[:sync_idx].decode(errors="replace")
                        if leftover:
                            self._put("line", leftover)
                    frame = buf[sync_idx:sync_idx + SAMPLE_FRAME_LEN]
                    buf = buf[sync_idx + SAMPLE_FRAME_LEN:]
                    sample = parse_sample_frame(frame)
                    if sample is not None:
                        # Timestamped here, at actual receipt, rather than
                        # in _poll_queue (a 100ms Tk .after() tick) -- the
                        # latter would batch several frames per tick and
                        # give them near-identical timestamps, making the
                        # time axis bursty instead of reflecting real
                        # arrival spacing.
                        self._put("sample", sample + (time.time(),))
                    continue
                if nl_idx != -1:
                    line, buf = buf[:nl_idx], buf[nl_idx + 1:]
                    self._put("line", line.decode(errors="replace").rstrip("\r"))
                    continue
                break

    def stop(self):
        self.stop_flag.set()


class Connection:
    """One open board: its serial link, reader thread, live-plot buffers,
    plot lines and (while recording) CSV file. The GUI keeps one per
    connected board, so two boards can stream side by side."""

    def __init__(self, key, serial_number, port, ser, out_queue):
        self.key = key
        self.serial = serial_number
        self.port = port
        # Short name for the legend/log/file names: the port's basename
        # (ttyACM0, COM3). The CSV's board column carries the full ID.
        self.tag = Path(port).name or port
        self.ser = ser
        self.reader = SerialReader(ser, out_queue, key)
        self.sweep_freq = []
        self.sweep_mag = []
        self.sweep_phase = []
        self.ts_sample = deque(maxlen=TIME_SERIES_MAXLEN)
        self.ts_time = deque(maxlen=TIME_SERIES_MAXLEN)
        self.ts_mag = deque(maxlen=TIME_SERIES_MAXLEN)
        self.ts_phase = deque(maxlen=TIME_SERIES_MAXLEN)
        self.mag_line = None
        self.phase_line = None
        self.record_file = None
        self.record_writer = None

    def clear_data(self):
        for buf in (self.sweep_freq, self.sweep_mag, self.sweep_phase,
                    self.ts_sample, self.ts_time, self.ts_mag, self.ts_phase):
            buf.clear()

    def close(self):
        self.reader.stop()
        # Wait for the reader's blocked read() (timeout=0.2s) to notice the
        # stop flag and return before closing the port out from under it --
        # closing first raced the thread's next read call.
        self.reader.join(timeout=1.0)
        self.ser.close()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("AD5940-BIOZ")
        self.geometry("1000x720")

        # Open boards, keyed by Connection.key, in connection order. All of
        # them share one queue (items are tagged with the key).
        self.conns = {}
        self.line_queue = queue.Queue()

        # Wall-clock time of the first sample in the current run, from any
        # board -- set the moment the first sample arrives after a command
        # (see _poll_queue), not when 'start' is sent, so the time axis
        # reads 0 at the first real sample instead of including the
        # variable AD5940 init/RTIA-cal latency before it as a misleading
        # offset. Shared by all boards so their traces line up in time.
        self._ts_epoch = None

        # Sample frames don't carry frequency (it's fixed for the whole
        # 'start <Hz>' run) -- set from freq_var whenever a run starts, used
        # to reconstruct a readable log line for each incoming frame.
        self._active_freq = 0.0

        # CSV recording (Connection.record_*) is independent of the
        # (bounded) live-plot buffers -- it writes straight to disk as each
        # row arrives so a multi-hour run doesn't have to sit in Python
        # memory waiting for an "Export" click; see _on_record_toggle.
        self.recording = False

        # Which buffers/axis-scale _redraw() should use; switched
        # automatically the moment a line in the other format arrives (see
        # _poll_queue), not tied to the firmware dropdown -- that only
        # controls which buttons are shown, not what's actually running.
        self.plot_mode = "sweep"

        self._flashing = False
        self._build_widgets()
        self._refresh_boards()
        self._on_firmware_change()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll_queue)

    def _on_close(self):
        self._stop_recording()
        for conn in self.conns.values():
            conn.close()
        self.destroy()

    # ---- UI construction ----
    def _build_widgets(self):
        # One Board dropdown drives both the serial connection and flashing,
        # so they always target the same probe (see list_boards).
        board_row = ttk.Frame(self, padding=6)
        board_row.pack(fill="x")
        ttk.Label(board_row, text="Board:").pack(side="left")
        self.board_var = tk.StringVar()
        self.boards = {}
        # Editable (not "readonly"): a typed port path/COM# that isn't in
        # the list is still used as a plain serial port to connect to.
        # postcommand re-scans right before the dropdown opens, so newly
        # plugged-in boards show up without pressing Refresh.
        self.board_combo = ttk.Combobox(
            board_row, textvariable=self.board_var, width=80,
            postcommand=self._refresh_boards,
        )
        self.board_combo.pack(side="left", padx=(4, 8))
        self.refresh_boards_btn = ttk.Button(
            board_row, text="Refresh", command=self._refresh_boards
        )
        self.refresh_boards_btn.pack(side="left", padx=(0, 8))
        self.connect_btn = ttk.Button(
            board_row, text="Connect", command=self._on_connect_toggle
        )
        self.connect_btn.pack(side="left")

        # Streams every incoming row straight to a CSV file as it arrives
        # (see _on_record_toggle) -- independent of the bounded live-plot
        # buffers, so it's the way to keep a run longer than
        # TIME_SERIES_MAXLEN actually holds.
        self.record_btn = ttk.Button(
            board_row, text="Start Recording", command=self._on_record_toggle,
            state="disabled",
        )
        self.record_btn.pack(side="left", padx=(12, 0))

        firmware_row = ttk.Frame(self, padding=(6, 0, 6, 6))
        firmware_row.pack(fill="x")
        ttk.Label(firmware_row, text="Firmware:").pack(side="left")
        self.firmware_var = tk.StringVar(value=TIME_SERIES_2WIRE_FIRMWARE)
        firmware_combo = ttk.Combobox(
            firmware_row, textvariable=self.firmware_var, values=FIRMWARE_DIRS,
            state="readonly", width=22,
        )
        firmware_combo.pack(side="left", padx=(4, 12))
        firmware_combo.bind("<<ComboboxSelected>>", self._on_firmware_change)

        self.build_btn = ttk.Button(
            firmware_row, text="Build && Flash", command=self._on_build_flash
        )
        self.build_btn.pack(side="left", padx=(0, 20))

        controls = ttk.Frame(self, padding=(6, 0))
        controls.pack(fill="x")
        self.zero_btn = ttk.Button(
            controls, text="Zero (S1 all closed)", command=lambda: self._send("zero"),
            state="disabled",
        )
        self.zero_btn.pack(side="left", padx=(0, 8))
        self.start_btn = ttk.Button(
            controls, text="Start Sweep", command=lambda: self._send("start"),
            state="disabled",
        )
        self.start_btn.pack(side="left")

        # time-series-bioz's controls: only shown/enabled when that
        # firmware is selected (see _on_firmware_change) -- it doesn't
        # understand plain 'start' or 'zero', only 'start <Hz>'/'stop'.
        self.freq_var = tk.StringVar(value="15000")
        self.freq_entry = ttk.Entry(controls, textvariable=self.freq_var, width=10)
        # time-series-bioz-2wire only: sends "zero <Hz>" (not plain "zero",
        # which only the sweep firmwares understand) to capture the
        # RLIMIT/isolation-cap offset baseline at freq_var's frequency --
        # see _on_firmware_change for why this is hidden for the 4-wire
        # time-series-bioz (true Kelvin sensing has no such offset to zero).
        self.zero_ts_btn = ttk.Button(
            controls, text="Zero (short) at freq", command=self._on_zero_continuous,
            state="disabled",
        )
        self.continuous_btn = ttk.Button(
            controls, text="Start Continuous", command=self._on_start_continuous,
            state="disabled",
        )
        self.stop_btn = ttk.Button(
            controls, text="Stop", command=lambda: self._send("stop"),
            state="disabled",
        )

        # Time-series-only: how much scrollback (in seconds, ending at the
        # newest sample) _redraw() actually plots, out of whatever
        # TIME_SERIES_MAXLEN has buffered -- lets you zoom into recent data
        # on a long run without that run's full history being redrawn every
        # tick. The trace redraws immediately on every keystroke/arrow-click
        # rather than waiting for the next sample, since typing a new value
        # otherwise wouldn't visibly do anything until one arrived.
        self.ts_window_var = tk.StringVar(value="10")
        self.ts_window_var.trace_add("write", lambda *_a: self._redraw())
        self.window_label = ttk.Label(controls, text="Window (s):")
        self.window_spin = ttk.Spinbox(
            controls, from_=1, to=60, increment=1, width=6,
            textvariable=self.ts_window_var,
        )

        self.status_var = tk.StringVar(value="Not connected.")
        ttk.Label(controls, textvariable=self.status_var).pack(
            side="left", padx=16
        )

        # Sweep plot: |Z| vs frequency on top, phase vs frequency below.
        fig = Figure(figsize=(8, 4.2), dpi=100)
        self.ax_mag = fig.add_subplot(211)
        self.ax_phase = fig.add_subplot(212, sharex=self.ax_mag)
        self.ax_mag.set_ylabel("|Z| (ohm)")
        self.ax_mag.set_xscale("log")
        self.ax_phase.set_ylabel("phase (deg)")
        self.ax_phase.set_xlabel("frequency (Hz)")
        self.ax_phase.set_xscale("log")
        fig.tight_layout()
        self.canvas = FigureCanvasTkAgg(fig, master=self)
        self.canvas.get_tk_widget().pack(fill="both", expand=True, padx=6, pady=6)
        self.fig = fig

        ttk.Label(self, text="Log:").pack(anchor="w", padx=6)
        self.log = scrolledtext.ScrolledText(self, height=10, font=("monospace", 9))
        self.log.pack(fill="both", expand=False, padx=6, pady=(0, 6))

    # ---- logging helper ----
    def _log(self, text):
        # _build_flash_worker_inner calls this from a background thread, and
        # Tk isn't thread-safe on Windows -- calls made off the main thread
        # observably raced/dropped frames (a "Flash complete" line took
        # several seconds and extra redraws to actually appear). Marshal
        # through .after() whenever we're not already on the main thread.
        if threading.current_thread() is not threading.main_thread():
            self.after(0, self._log, text)
            return
        self.log.insert("end", text + "\n")
        self.log.see("end")

    # ---- build & flash ----
    def _refresh_boards(self):
        current = self.board_var.get()
        previous = self.boards.get(current)
        try:
            boards = list_boards()
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            self._log(f"Could not enumerate DAPLink boards: {exc}")
            boards = []
        daplinks = [b for b in boards if b.serial]
        self.boards = {}
        all_label = None
        if len(daplinks) > 1:
            all_label = f"All DAPLink boards ({len(daplinks)})"
            self.boards[all_label] = ALL_BOARDS
        self.boards.update((board.label, board) for board in boards)
        self.board_combo["values"] = list(self.boards)
        if previous is ALL_BOARDS:
            self.board_var.set(all_label or (daplinks[0].label if daplinks else ""))
        elif previous is not None:
            # Follow the same probe even if its port/drive changed.
            retained = next((b for b in boards if b.key == previous.key), None)
            self.board_var.set(retained.label if retained else "")
        elif not current:
            if len(daplinks) == 1:
                self.board_var.set(daplinks[0].label)
        # Otherwise it's a manually typed port path: leave it alone.

    def _selected_boards(self):
        """The Board choice as a list: every DAPLink board for "All", one
        board, a plain Board for a typed port path, or [] for nothing."""
        choice = self.boards.get(self.board_var.get())
        if choice is ALL_BOARDS:
            return [b for b in self.boards.values()
                    if isinstance(b, Board) and b.serial]
        if choice is not None:
            return [choice]
        typed = self.board_var.get().strip()
        return [Board("", typed)] if typed else []

    def _update_board_lock(self):
        # Changing boards mid-connection or mid-flash would split the serial
        # port and the flash target across two boards again.
        locked = bool(self.conns) or self._flashing
        self.board_combo.config(state="disabled" if locked else "normal")
        self.refresh_boards_btn.config(state="disabled" if locked else "normal")

    def _boards_to_flash(self):
        """The selected boards as they are right now, not as of the last
        Refresh: the dropdown is locked while connected, so its entries can
        be stale (e.g. a board whose drive hadn't been identified yet when
        it was listed). "All" means every DAPLink attached right now."""
        selected = self._selected_boards()
        try:
            current = [b for b in list_boards() if b.serial]
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            self._log(f"Could not re-scan boards, using the last list: {exc}")
            return selected
        if self.boards.get(self.board_var.get()) is ALL_BOARDS:
            return current
        by_key = {b.key: b for b in current}
        return [by_key.get(b.key, b) for b in selected]

    def _on_build_flash(self):
        boards = self._boards_to_flash()
        targets = [b.flash for b in boards if b.flash is not None]
        if not targets:
            self._log("Select a DAPLink board with a flash drive in Board first "
                      "(press Refresh if it isn't listed).")
            return
        for board in boards:
            if board.serial and board.flash is None:
                self._log(f"Skipping {board.label}: its flash drive isn't present.")
        # Capture Tk values on the UI thread; this job keeps its own targets
        # even if other selections change while make is running.
        name = self.firmware_var.get()
        self._flashing = True
        self.build_btn.config(state="disabled")
        self._update_board_lock()
        threading.Thread(
            target=self._build_flash_worker, args=(name, targets), daemon=True
        ).start()

    def _finish_build_flash(self):
        self._flashing = False
        self.build_btn.config(state="normal")
        self._update_board_lock()

    def _build_flash_worker(self, name, targets):
        try:
            self._build_flash_worker_inner(name, targets)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            self._log(f"Build/flash failed: {exc}")
        finally:
            self.after(0, self._finish_build_flash)

    def _build_flash_worker_inner(self, name, targets):
        """Build once, then flash and reset each target in turn. A board
        that fails doesn't stop the rest; any failure is raised at the end
        so the caller reports it."""
        # Re-resolve by unique ID before building: a board that's gone stops
        # the job here rather than after a long make.
        targets = [resolve_flash_target(t) for t in targets]
        project_dir = PROJECT_ROOT / name
        self._log(f"=== make ({name}) ===")
        proc = subprocess.run(
            ["make"], cwd=project_dir, capture_output=True, text=True
        )
        self._log(proc.stdout + proc.stderr)
        if proc.returncode != 0:
            self._log("Build failed, not flashing.")
            return
        bin_path = project_dir / f"{name.replace('-', '_')}.bin"
        failed = []
        for selected in targets:
            self._log(f"Flash target: {selected.label}")
            try:
                ok = flash_board(self._log, project_dir, bin_path, selected)
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                self._log(f"Flashing {selected.label} failed: {exc}")
                ok = False
            if not ok:
                failed.append(selected.device)
        if failed:
            raise ValueError(
                f"{len(failed)} of {len(targets)} board(s) not flashed and reset: "
                + ", ".join(failed)
            )
        if len(targets) > 1:
            self._log(f"=== All {len(targets)} boards flashed ===")

    # ---- serial connect/disconnect ----
    def _on_connect_toggle(self):
        if not self.conns:
            boards = self._selected_boards()
            if not boards:
                self._log("Select a board (or type a port path) in Board first.")
                return
            for board in boards:
                if not board.port:
                    self._log(f"Skipping {board.label}: it has no serial port "
                              "(press Refresh).")
                    continue
                try:
                    ser = serial.Serial(board.port, 230400, timeout=0.2)
                except serial.SerialException as e:
                    self._log(f"Could not open {board.port}: {e}")
                    continue
                conn = Connection(board.key, board.serial, board.port, ser, self.line_queue)
                self.conns[conn.key] = conn
                conn.reader.start()
            if not self.conns:
                return
            self._make_plot_lines()
            self.connect_btn.config(text="Disconnect")
            self.status_var.set(
                "Connected to " + ", ".join(c.port for c in self.conns.values()) + "."
            )
        else:
            self._stop_recording()
            for conn in self.conns.values():
                conn.close()
            self.conns = {}
            self._make_plot_lines()
            self.connect_btn.config(text="Connect")
            self.status_var.set("Not connected.")
        self._update_board_lock()
        self._update_control_states()

    def _make_plot_lines(self):
        """One |Z| line and one phase line per connected board, the same
        color on both plots; a legend only once there's more than one."""
        for ax in (self.ax_mag, self.ax_phase):
            for line in list(ax.lines):
                line.remove()
            if ax.get_legend() is not None:
                ax.get_legend().remove()
        conns = list(self.conns.values())
        for i, conn in enumerate(conns):
            mag_color = f"C{i}"
            # Keep the old single-board look (blue |Z|, orange phase).
            phase_color = "tab:orange" if len(conns) == 1 else mag_color
            conn.mag_line, = self.ax_mag.plot(
                [], [], "o-", markersize=3, color=mag_color, label=conn.tag)
            conn.phase_line, = self.ax_phase.plot(
                [], [], "o-", markersize=3, color=phase_color, label=conn.tag)
        if len(conns) > 1:
            self.ax_mag.legend(loc="upper right", fontsize=8)
        self._redraw()

    # ---- firmware selection changes which controls are usable ----
    def _on_firmware_change(self, _event=None):
        fw = self.firmware_var.get()
        is_time_series = fw in TIME_SERIES_FIRMWARES
        is_time_series_2wire = fw == TIME_SERIES_2WIRE_FIRMWARE

        self.freq_entry.pack_forget()
        self.zero_ts_btn.pack_forget()
        self.continuous_btn.pack_forget()
        self.stop_btn.pack_forget()
        self.zero_btn.pack_forget()
        self.start_btn.pack_forget()
        self.window_label.pack_forget()
        self.window_spin.pack_forget()

        if is_time_series:
            self.freq_entry.pack(side="left", padx=(0, 4))
            if is_time_series_2wire:
                self.zero_ts_btn.pack(side="left", padx=(0, 4))
            self.continuous_btn.pack(side="left", padx=(0, 4))
            self.stop_btn.pack(side="left", padx=(0, 8))
            self.window_label.pack(side="left", padx=(0, 4))
            self.window_spin.pack(side="left", padx=(0, 8))
        else:
            self.start_btn.config(text="Start Sweep")
            self.zero_btn.pack(side="left", padx=(0, 8))
            self.start_btn.pack(side="left")
            self.title("AD5940-BIOZ")
        self._update_control_states()

    def _update_control_states(self):
        connected = bool(self.conns)
        fw = self.firmware_var.get()
        is_time_series = fw in TIME_SERIES_FIRMWARES
        is_time_series_2wire = fw == TIME_SERIES_2WIRE_FIRMWARE
        state = "normal" if connected else "disabled"
        self.continuous_btn.config(state=state if is_time_series else "disabled")
        self.zero_ts_btn.config(state=state if is_time_series_2wire else "disabled")
        self.stop_btn.config(state=state if is_time_series else "disabled")
        self.zero_btn.config(state=state if not is_time_series else "disabled")
        self.start_btn.config(state=state if not is_time_series else "disabled")
        self.record_btn.config(state=state)

    # ---- CSV recording (independent of the bounded live-plot buffers --
    # see TIME_SERIES_MAXLEN) ----
    # "board" is the DAPLink unique ID (or the port path for a non-DAPLink
    # port). It's last so readers that pick columns by name are unaffected.
    RECORD_HEADER = [
        "kind", "sample_num", "freq_hz", "time_s",
        "real_ohm", "imag_ohm", "mag_ohm", "phase_deg", "calibrated", "board",
    ]

    def _on_record_toggle(self):
        if self.recording:
            self._stop_recording()
            return
        path = filedialog.asksaveasfilename(
            title="Record to CSV",
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
        )
        if not path:
            return
        conns = list(self.conns.values())
        # One file per board, so each file stays a single run (what
        # frequency_analyzer.py expects): name.csv -> name-ttyACM0.csv, ...
        paths = [Path(path)] if len(conns) == 1 else [
            Path(path).with_name(f"{Path(path).stem}-{c.tag}{Path(path).suffix}")
            for c in conns
        ]
        opened = []
        try:
            for conn, out_path in zip(conns, paths):
                conn.record_file = open(out_path, "w", newline="")
                opened.append(conn)
        except OSError as e:
            self._log(f"Could not open {out_path} for recording: {e}")
            for conn in opened:
                conn.record_file.close()
                conn.record_file = None
            return
        for conn, out_path in zip(conns, paths):
            conn.record_writer = csv.writer(conn.record_file)
            conn.record_writer.writerow(self.RECORD_HEADER)
            self._log(f"Recording {conn.tag} to {out_path}")
        self.recording = True
        self.record_btn.config(text="Stop Recording")

    def _stop_recording(self):
        was_recording = self.recording
        for conn in self.conns.values():
            if conn.record_file is not None:
                conn.record_file.close()
            conn.record_file = None
            conn.record_writer = None
        self.recording = False
        self.record_btn.config(text="Start Recording")
        if was_recording:
            self._log("Recording stopped.")

    def _on_zero_continuous(self):
        try:
            freq = float(self.freq_var.get())
        except ValueError:
            self._log(f"Not a valid frequency: {self.freq_var.get()!r}")
            return
        self._send(f"zero {freq:.0f}")

    def _on_start_continuous(self):
        try:
            freq = float(self.freq_var.get())
        except ValueError:
            self._log(f"Not a valid frequency: {self.freq_var.get()!r}")
            return
        self.title(f"AD5940-BIOZ — {freq:.0f} Hz")
        self._active_freq = freq
        self._send(f"start {freq:.0f}")

    def _send(self, command):
        if not self.conns:
            return
        # A fresh command means fresh data -- old points would otherwise
        # stay mixed in with the new ones on the plot.
        for conn in self.conns.values():
            conn.clear_data()
        self._ts_epoch = None
        self._redraw()
        for conn in self.conns.values():
            try:
                conn.ser.write((command + "\r\n").encode())
            except serial.SerialException as e:
                self._log(f"Could not send '{command}' to {conn.port}: {e}")
        boards = "" if len(self.conns) == 1 else f" to {len(self.conns)} boards"
        self.status_var.set(f"Sent '{command}'{boards}...")

    # ---- queue draining / plotting ----
    def _poll_queue(self):
        redraw_needed = False
        multi = len(self.conns) > 1
        while True:
            try:
                key, kind, payload = self.line_queue.get_nowait()
            except queue.Empty:
                break
            conn = self.conns.get(key)
            if conn is None:
                continue  # arrived after that board was disconnected
            prefix = f"[{conn.tag}] " if multi else ""

            if kind == "sample":
                sample_num, real, imag, apply_baseline, recv_time = payload
                mag = math.hypot(real, imag)
                phase = math.degrees(math.atan2(imag, real))
                suffix = "" if apply_baseline else " (uncalibrated -- run 'zero' first)"
                self._log(
                    f"{prefix}sample={sample_num} freq={self._active_freq:.1f}Hz "
                    f"Z=({real:.2f},{imag:.2f})ohm |Z|={mag:.2f}ohm "
                    f"phase={phase:.2f}deg{suffix}"
                )
                if self.plot_mode != "timeseries":
                    self.plot_mode = "timeseries"
                    self._configure_axes()
                if self._ts_epoch is None:
                    self._ts_epoch = recv_time
                ts_sec = recv_time - self._ts_epoch
                conn.ts_sample.append(sample_num)
                conn.ts_time.append(ts_sec)
                conn.ts_mag.append(mag)
                conn.ts_phase.append(phase)
                if conn.record_writer is not None:
                    conn.record_writer.writerow([
                        "sample", sample_num, self._active_freq, f"{ts_sec:.6f}",
                        real, imag, mag, phase, int(apply_baseline), conn.key,
                    ])
                    conn.record_file.flush()
                redraw_needed = True
                continue

            line = payload
            self._log(prefix + line)

            m = DATA_LINE_RE.search(line)
            if m:
                freq, _real, _imag, mag, phase = (float(x) for x in m.groups())
                if self.plot_mode != "sweep":
                    self.plot_mode = "sweep"
                    self._configure_axes()
                conn.sweep_freq.append(freq)
                conn.sweep_mag.append(mag)
                conn.sweep_phase.append(phase)
                if conn.record_writer is not None:
                    conn.record_writer.writerow([
                        "sweep", "", freq, "", _real, _imag, mag, phase, "", conn.key,
                    ])
                    conn.record_file.flush()
                redraw_needed = True
            elif "BIOZ Stop Now" in line:
                self.status_var.set(f"{prefix}Sweep complete.")
            elif "Zero calibration captured" in line:
                self.status_var.set(f"{prefix}Zero calibration captured.")
        if redraw_needed:
            self._redraw()
        self.after(100, self._poll_queue)

    def _configure_axes(self):
        """Switches axis scale/labels between the sweep view (|Z|/phase vs.
        frequency, log-x) and the impedance time-series view (vs. time in
        seconds since the first sample of the run, linear-x). Called
        whenever the format of incoming data lines changes, not tied to the
        firmware dropdown -- see _poll_queue."""
        if self.plot_mode == "timeseries":
            self.ax_mag.set_ylabel("|Z| (ohm)")
            self.ax_phase.set_ylabel("phase (deg)")
            self.ax_mag.set_xscale("linear")
            self.ax_phase.set_xscale("linear")
            self.ax_phase.set_xlabel("time (s)")
        else:
            self.ax_mag.set_ylabel("|Z| (ohm)")
            self.ax_phase.set_ylabel("phase (deg)")
            self.ax_mag.set_xscale("log")
            self.ax_phase.set_xscale("log")
            self.ax_phase.set_xlabel("frequency (Hz)")

    def _windowed_timeseries(self, conn):
        """Returns (time, mag, phase) trimmed to the last ts_window_var
        seconds of conn.ts_time, out of whatever TIME_SERIES_MAXLEN has
        actually buffered. Feeding only this slice into the plot (rather
        than the full buffer with set_xlim() applied after) means a small
        window stays cheap to redraw even once the buffer's full, since
        matplotlib never sees the off-screen points at all. Falls back to
        the whole buffer if the window field doesn't parse -- typing a new
        value goes through a transient empty/partial state on every
        keystroke via the StringVar trace, so this has to tolerate that
        rather than erroring."""
        times = list(conn.ts_time)
        mags = list(conn.ts_mag)
        phases = list(conn.ts_phase)
        try:
            window = float(self.ts_window_var.get())
        except ValueError:
            window = None
        if window is not None and window > 0 and times:
            lo = bisect.bisect_left(times, times[-1] - window)
            times, mags, phases = times[lo:], mags[lo:], phases[lo:]
        return times, mags, phases

    def _redraw(self):
        for conn in self.conns.values():
            if conn.mag_line is None:
                continue
            if self.plot_mode == "timeseries":
                x, mag, phase = self._windowed_timeseries(conn)
            else:
                x, mag, phase = conn.sweep_freq, conn.sweep_mag, conn.sweep_phase
            conn.mag_line.set_data(x, mag)
            conn.phase_line.set_data(x, phase)
        for ax in (self.ax_mag, self.ax_phase):
            ax.relim()
            ax.autoscale_view()
        self.canvas.draw_idle()


if __name__ == "__main__":
    App().mainloop()
