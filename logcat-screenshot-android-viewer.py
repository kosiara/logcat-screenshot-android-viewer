#!/opt/homebrew/bin/python3.14
r"""Android logcat + screencast viewer.

Top:    device picker + Connected / Not connected status.
Middle: editable package combo (pre-filled with PACKAGE_PREFIX); a trailing *
        acts as a wildcard, e.g. "com*" follows every process starting with com.
Left:   logcat of the selected package (Verbose / Debug / Info / Warn /
        Error filter,
        optional pretty-printing of JSON found in log lines,
        ONLY-BFF = show only matching BFF API exchanges (Configure opens a
        popup for the API path prefix and what to include),
        Clear logcat = clear the device-side log buffer,
        LOG = save last hour of logcat, PNG = screenshot; both go to the
        destination folder — ~/Downloads until changed via "Change dst folder").
Right:  live screencast (H.264 stream decoded in-app; scrcpy button for
        a full interactive mirror window).

Requires: adb on PATH, Pillow, PyAV (pip install av). scrcpy optional.

Installing dependencies (macOS):

    # Python with a modern Tk (the system Python's Tk 8.5 is broken on macOS)
    brew install python-tk@3.14

    # create a venv and install the Python packages
    /opt/homebrew/bin/python3.14 -m venv .venv
    .venv/bin/pip install -r requirements.txt   # or: pip install Pillow av

    # optional, for the interactive mirror window
    brew install scrcpy

Then run with: .venv/bin/python logcat-screenshot-android-viewer.py

Installing dependencies (Windows):

    # Python from python.org already bundles a modern Tk (keep the
    # "tcl/tk and IDLE" option checked in the installer)
    winget install Python.Python.3.14

    # create a venv and install the Python packages
    python -m venv .venv
    .venv\Scripts\pip install -r requirements.txt   # or: pip install Pillow av

    # adb: install Android SDK platform-tools and add them to PATH,
    # e.g. winget install Google.PlatformTools

    # optional, for the interactive mirror window
    winget install Genymobile.scrcpy

Then run with: .venv\Scripts\python logcat-screenshot-android-viewer.py
"""

# ======================================================================
# User-editable configuration
# ======================================================================
PACKAGE_PREFIX = "com."
IS_EXECUTABLE_STANDALONE_BUILD = False
# ======================================================================

import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import namedtuple
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import *
from tkinter import filedialog, messagebox, ttk

if getattr(sys, "frozen", False):
    IS_EXECUTABLE_STANDALONE_BUILD = True

from PIL import Image, ImageTk

try:
    import av  # PyAV, for decoding the device's H.264 stream
except ImportError as exc:
    av = None
    AV_IMPORT_ERROR = str(exc)
else:
    AV_IMPORT_ERROR = None

if IS_EXECUTABLE_STANDALONE_BUILD:
    bundle_dir = Path(__file__).resolve().parent
    executable_suffix = ".exe" if sys.platform == "win32" else ""
    ADB = str(bundle_dir / "vendor" / "platform-tools" / f"adb{executable_suffix}")
    SCRCPY = str(bundle_dir / "vendor" / "scrcpy" / f"scrcpy{executable_suffix}")
    SCRCPY_SERVER = str(bundle_dir / "vendor" / "scrcpy" / "scrcpy-server")
else:
    ADB = shutil.which("adb") or str(
        Path.home() / "Library/Android/sdk/platform-tools/adb")
    SCRCPY = shutil.which("scrcpy")
    SCRCPY_SERVER = None
DOWNLOADS = Path.home() / "Downloads"
ADB_CREATION_FLAGS = (
    subprocess.CREATE_NO_WINDOW
    if IS_EXECUTABLE_STANDALONE_BUILD and sys.platform == "win32" else 0
)

PRIORITY_ORDER = "VDIWEF"
LEVEL_MIN = {"Verbose": "V", "Debug": "D", "Info": "I",
             "Warn": "W", "Error": "E"}
MAX_LOG_LINES = 20000

DEFAULT_BFF_PREFIX = "/bff/"
CONFIG_PATH = Path.home() / ".logcat-screenshot-android-viewer.json"
URL_RE = re.compile(r"https?://\S+")
HEADER_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+:\s")
LogEntry = namedtuple("LogEntry", "prio line tag thread message cont")


def bundled_dependency_errors():
    if not IS_EXECUTABLE_STANDALONE_BUILD:
        return []
    required = [Path(ADB), Path(SCRCPY), Path(SCRCPY_SERVER)]
    if sys.platform == "win32":
        required.extend(Path(ADB).parent / name
                        for name in ("AdbWinApi.dll", "AdbWinUsbApi.dll"))
    errors = [f"Missing bundled file: {path}" for path in required
              if not path.is_file()]
    if sys.platform != "win32":
        errors.extend(f"Bundled executable is not executable: {path}"
                      for path in required[:2]
                      if path.is_file() and not os.access(path, os.X_OK))
    if av is None:
        errors.append(f"Could not load bundled PyAV: {AV_IMPORT_ERROR}")
    return errors


def load_config():
    try:
        data = json.loads(CONFIG_PATH.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(data):
    try:
        CONFIG_PATH.write_text(json.dumps(data, indent=2))
    except OSError:
        pass


def adb_cmd(serial, *args):
    cmd = [ADB]
    if serial:
        cmd += ["-s", serial]
    return cmd + list(args)


def run_adb(serial, *args, timeout=5, binary=False):
    """Run an adb command, return stdout or None on failure."""
    try:
        out = subprocess.run(
            adb_cmd(serial, *args), capture_output=True, timeout=timeout,
            check=True, creationflags=ADB_CREATION_FLAGS).stdout
        return out if binary else out.decode(errors="replace")
    except (subprocess.SubprocessError, OSError):
        return None


def list_devices():
    """Return {serial: description} of adb devices in 'device' state."""
    out = run_adb(None, "devices", "-l") or ""
    devices = {}
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            model = next((p.split(":", 1)[1] for p in parts
                          if p.startswith("model:")), "")
            devices[parts[0]] = f"{parts[0]}  ({model})" if model else parts[0]
    return devices


def parse_logcat_line(line):
    """Parse a '-v threadtime' line into (tag, thread, priority, message).

    Handles both the classic format (date time PID TID PRIORITY TAG: msg)
    and the newer format that includes the process name and a combined
    PID-TID (date time PID-TID TAG PROCESS PRIORITY msg).
    Returns None when the line is not a logcat line (e.g. a continuation)."""
    parts = line.split(None, 5)
    if len(parts) < 5:
        return None
    # Newer format: date time PID-TID TAG PROCESS PRIORITY message
    if "-" in parts[2]:
        pid = parts[2].split("-", 1)[0]
        rest = parts[5] if len(parts) == 6 else ""
        if pid.isdigit() and rest and rest[0] in PRIORITY_ORDER:
            return parts[3], parts[2], rest[0], rest[1:].lstrip()
    # Classic format: date time PID TID PRIORITY TAG: message
    if parts[4] in PRIORITY_ORDER:
        tag_msg = parts[5] if len(parts) == 6 else ""
        tag, sep, msg = tag_msg.partition(":")
        return tag.strip(), f"{parts[2]}-{parts[3]}", parts[4], msg.lstrip()
    return None


def logcat_priority(line):
    """Priority letter from a '-v threadtime' logcat line, or None."""
    parsed = parse_logcat_line(line)
    return parsed[2] if parsed else None


def extract_url(message):
    m = URL_RE.search(message)
    return m.group(0) if m else ""


class BffMatcher:
    """Decide which log entries belong to BFF API calls matching a prefix.

    Network blocks are tracked per thread: an OkHttp exchange starts with
    '--> METHOD url', followed by headers/body until '--> END', then
    '<-- status url', headers/body until '<-- END HTTP'."""

    def __init__(self, prefix, show_headers, show_end_markers,
                 show_other_tags):
        self.prefix = prefix
        self.show_headers = show_headers
        self.show_end_markers = show_end_markers
        self.show_other_tags = show_other_tags
        self._blocks = {}          # thread -> {matched, headers_done}
        self._last_included = False

    def accepts(self, entry):
        if entry.prio == "meta":
            self._last_included = False
            return True
        if entry.cont:
            ok = self._last_included
            self._last_included = ok
            return ok
        ok = self._classify(entry)
        self._last_included = ok
        return ok

    def _classify(self, entry):
        prefix = self.prefix
        if entry.tag == "Network":
            msg = entry.message
            thread = entry.thread
            if msg.startswith("--> "):
                if msg.startswith("--> END"):
                    block = self._blocks.get(thread, {})
                    matched = bool(block.get("matched"))
                    if block:
                        block["headers_done"] = True
                    return matched and self.show_end_markers
                url = extract_url(msg)
                matched = bool(prefix) and (
                    prefix in url if url else prefix in msg)
                self._blocks[thread] = {"matched": matched,
                                        "headers_done": False}
                return matched          # API address line
            if msg.startswith("<-- "):
                if msg.startswith("<-- END"):
                    block = self._blocks.pop(thread, {})
                    matched = bool(block.get("matched"))
                    return matched and self.show_end_markers
                url = extract_url(msg)
                block = self._blocks.get(thread, {})
                if url:
                    matched = bool(prefix) and prefix in url
                else:
                    matched = bool(block.get("matched"))
                self._blocks[thread] = {"matched": matched,
                                        "headers_done": False}
                return matched          # API address line
            block = self._blocks.get(thread)
            if not block or not block["matched"]:
                return False
            if not block["headers_done"] and HEADER_RE.match(msg):
                return self.show_headers
            block["headers_done"] = True
            return True                 # body
        if not self.show_other_tags or not prefix:
            return False
        return prefix in entry.message


_JSON_DECODER = json.JSONDecoder()


def prettify_json(line):
    """If the line contains a JSON object/array, expand it over indented
    lines; otherwise return the line unchanged."""
    tried = 0
    for i, ch in enumerate(line):
        if ch not in "{[":
            continue
        tried += 1
        if tried > 8:            # don't rescan brace-heavy non-JSON lines
            break
        try:
            obj, end = _JSON_DECODER.raw_decode(line, i)
        except ValueError:
            continue
        if not isinstance(obj, (dict, list)) or not obj:
            continue
        pretty = json.dumps(obj, indent=2, ensure_ascii=False)
        out = line[:i].rstrip() + "\n" + "\n".join(
            "    " + l for l in pretty.splitlines())
        rest = line[end:].strip()
        return out + ("\n    " + rest if rest else "")
    return line


class App:
    def __init__(self):
        self.root = Tk()
        self.root.title("Android logcat & screen viewer")
        self.root.geometry("1280x800")
        errors = bundled_dependency_errors()
        if errors:
            self.root.withdraw()
            messagebox.showerror("Incomplete application bundle",
                                 "\n".join(errors), parent=self.root)
            self.root.destroy()
            return

        self.devices = {}            # serial -> display string
        self.serial = None
        self.package = PACKAGE_PREFIX
        self.connected = False
        self.generation = 0          # bumped on device/package change
        self.log_lines = []          # [LogEntry]
        self.log_queue = queue.Queue()
        self.frame_image = None      # latest PIL image from the device
        self.frame_lock = threading.Lock()
        self.procs = []              # child processes to kill on exit
        self.dest_dir = DOWNLOADS    # where LOG / PNG files are saved

        cfg = load_config()
        self.only_bff = BooleanVar(value=False)
        self.bff_prefix = str(cfg.get("bff_prefix") or DEFAULT_BFF_PREFIX)
        self.bff_show_headers = BooleanVar(
            value=bool(cfg.get("bff_show_headers", False)))
        self.bff_show_end_markers = BooleanVar(
            value=bool(cfg.get("bff_show_end_markers", False)))
        self.bff_show_other_tags = BooleanVar(
            value=bool(cfg.get("bff_show_other_tags", False)))
        self._bff_matcher = None
        self._bff_flags = []         # visibility flags aligned with log_lines

        self._build_ui()

        threading.Thread(target=self._device_watcher, daemon=True).start()
        threading.Thread(target=self._logcat_worker, daemon=True).start()
        threading.Thread(target=self._video_worker, daemon=True).start()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(80, self._pump)
        self.root.mainloop()

    # ------------------------------------------------------------------ UI

    def _build_ui(self):
        top = Frame(self.root)
        top.pack(fill=X, padx=8, pady=(8, 2))
        Label(top, text="Device:").pack(side=LEFT)
        self.device_combo = ttk.Combobox(top, state="readonly", width=40)
        self.device_combo.pack(side=LEFT, padx=6)
        self.device_combo.bind("<<ComboboxSelected>>", self._on_device_change)
        self.status_label = Label(top, text="Not connected", fg="red",
                                  font=("TkDefaultFont", 0, "bold"))
        self.status_label.pack(side=LEFT, padx=10)

        pkg_row = Frame(self.root)
        pkg_row.pack(fill=X, padx=8, pady=2)
        Label(pkg_row, text="Package:").pack(side=LEFT)
        self.package_combo = ttk.Combobox(pkg_row, width=50)
        self.package_combo.set(PACKAGE_PREFIX)
        self.package_combo.pack(side=LEFT, padx=6, fill=X, expand=True)
        for event in ("<<ComboboxSelected>>", "<Return>", "<FocusOut>"):
            self.package_combo.bind(event, self._on_package_change)

        main = Frame(self.root)
        main.pack(fill=BOTH, expand=True, padx=8, pady=4)
        main.columnconfigure(0, weight=2, uniform="cols")
        main.columnconfigure(1, weight=1, uniform="cols")
        main.rowconfigure(0, weight=1)

        # Left column: logcat + controls
        left = Frame(main)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        self.log_text = Text(left, wrap=NONE, state=DISABLED,
                             bg="#111111", fg="#dddddd",
                             font=("Menlo", 11))
        self.log_text.grid(row=0, column=0, sticky="nsew")
        self.log_text.tag_configure("W", foreground="#e5c07b")
        self.log_text.tag_configure("E", foreground="#e06c75")
        self.log_text.tag_configure("F", foreground="#e06c75")
        self.log_text.tag_configure("meta", foreground="#61afef")
        scroll = ttk.Scrollbar(left, command=self.log_text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scroll.set)

        controls = Frame(left)
        controls.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        Label(controls, text="Level:").pack(side=LEFT)
        self.level_combo = ttk.Combobox(
            controls, state="readonly", width=8,
            values=["Verbose", "Debug", "Info", "Warn", "Error"])
        self.level_combo.set("Debug")
        self.level_combo.pack(side=LEFT, padx=6)
        self.level_combo.bind("<<ComboboxSelected>>",
                              lambda e: self._rerender_log())
        self.pretty_json = BooleanVar(value=False)
        Checkbutton(controls, text="pretty-print json",
                    variable=self.pretty_json,
                    command=self._rerender_log).pack(side=LEFT, padx=6)
        Checkbutton(controls, text="ONLY-BFF",
                    variable=self.only_bff,
                    command=self._on_bff_toggle).pack(side=LEFT, padx=(3, 0))
        Button(controls, text="Configure",
               command=self._open_bff_dialog).pack(side=LEFT, padx=(2, 3))
        Button(controls, text="Change dst folder",
               command=self._change_dest_dir).pack(side=RIGHT, padx=2)
        Button(controls, text="PNG", width=6,
               command=self._save_png).pack(side=RIGHT, padx=2)
        Button(controls, text="LOG", width=6,
               command=self._save_log).pack(side=RIGHT, padx=2)
        Button(controls, text="Clear logcat",
               command=self._clear_device_logcat).pack(side=RIGHT, padx=2)

        # Right column: screencast
        right = Frame(main, bg="#222222")
        right.grid(row=0, column=1, sticky="nsew")
        right.rowconfigure(0, weight=1)
        right.columnconfigure(0, weight=1)
        self.video_label = Label(right, bg="#222222", fg="#888888",
                                 text="no video")
        self.video_label.grid(row=0, column=0, sticky="nsew")
        if SCRCPY:
            Button(right, text="Open in scrcpy",
                   command=self._open_scrcpy).grid(row=1, column=0, pady=4)

    # --------------------------------------------------------- UI events

    def _on_device_change(self, _event=None):
        display = self.device_combo.get()
        serial = next((s for s, d in self.devices.items() if d == display),
                      None)
        if serial != self.serial:
            self.serial = serial
            self.generation += 1
            self._clear_log(f"--- switched to device {serial} ---")
            threading.Thread(target=self._load_packages, args=(serial,),
                             daemon=True).start()

    def _on_package_change(self, _event=None):
        pkg = self.package_combo.get().strip()
        if pkg != self.package:
            self.package = pkg
            self.generation += 1
            self._clear_log(f"--- package: {pkg or '(none)'} ---")

    def _clear_log(self, note):
        self.log_lines.clear()
        self._put_meta(note)
        self._rerender_log()

    def _put_meta(self, note):
        self.log_queue.put(LogEntry("meta", note, "", "", note, False))

    def _new_bff_matcher(self):
        return BffMatcher(
            self.bff_prefix,
            self.bff_show_headers.get(),
            self.bff_show_end_markers.get(),
            self.bff_show_other_tags.get())

    def _on_bff_toggle(self):
        self._rerender_log()

    def _open_bff_dialog(self):
        dlg = Toplevel(self.root)
        dlg.title("ONLY-BFF filter")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        body = Frame(dlg, padx=12, pady=10)
        body.pack(fill=BOTH, expand=True)
        Label(body, text="API CALL:").grid(row=0, column=0, sticky="w")
        prefix_var = StringVar(value=self.bff_prefix)
        entry = Entry(body, textvariable=prefix_var, width=44)
        entry.grid(row=0, column=1, sticky="ew", padx=(6, 0), pady=(0, 8))
        headers_var = BooleanVar(value=self.bff_show_headers.get())
        end_var = BooleanVar(value=self.bff_show_end_markers.get())
        other_var = BooleanVar(value=self.bff_show_other_tags.get())
        Checkbutton(body, text="Headers (request / response)",
                    variable=headers_var).grid(
            row=1, column=0, columnspan=2, sticky="w")
        Checkbutton(body, text="END markers (--> END / <-- END HTTP)",
                    variable=end_var).grid(
            row=2, column=0, columnspan=2, sticky="w")
        Checkbutton(body, text="Other-tag logs (PzuLogger etc.)"
                              " + stack traces",
                    variable=other_var).grid(
            row=3, column=0, columnspan=2, sticky="w")
        btns = Frame(body)
        btns.grid(row=4, column=0, columnspan=2, sticky="e", pady=(10, 0))

        def apply(prefix, headers, end_markers, other):
            self.bff_prefix = prefix or DEFAULT_BFF_PREFIX
            self.bff_show_headers.set(headers)
            self.bff_show_end_markers.set(end_markers)
            self.bff_show_other_tags.set(other)
            save_config({
                "bff_prefix": self.bff_prefix,
                "bff_show_headers": headers,
                "bff_show_end_markers": end_markers,
                "bff_show_other_tags": other,
            })
            if self.only_bff.get():
                self._rerender_log()
            dlg.destroy()

        def on_save():
            prefix = prefix_var.get().strip() or DEFAULT_BFF_PREFIX
            apply(prefix, headers_var.get(), end_var.get(), other_var.get())

        def on_clear():
            apply(DEFAULT_BFF_PREFIX, False, False, False)

        Button(btns, text="SAVE", width=8,
               command=on_save).pack(side=LEFT, padx=(0, 6))
        Button(btns, text="CLEAR", width=8,
               command=on_clear).pack(side=LEFT)
        dlg.bind("<Return>", lambda e: on_save())
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        entry.focus_set()
        dlg.grab_set()

    def _open_scrcpy(self):
        if self.serial:
            env = os.environ.copy()
            if IS_EXECUTABLE_STANDALONE_BUILD:
                env["ADB"] = ADB
                env["SCRCPY_SERVER_PATH"] = SCRCPY_SERVER
            try:
                self.procs.append(subprocess.Popen(
                    [SCRCPY, "-s", self.serial], env=env))
            except OSError as exc:
                messagebox.showerror("scrcpy", f"Failed to launch scrcpy: {exc}")

    def _clear_device_logcat(self):
        if not (self.serial and self.connected):
            messagebox.showwarning("Clear logcat", "No connected device.")
            return
        serial = self.serial

        def work():
            ok = run_adb(serial, "logcat", "-c", timeout=10) is not None
            note = ("--- device logcat cleared ---" if ok
                    else "--- failed to clear device logcat ---")
            self.root.after(0, self._clear_log, note)

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------ Save buttons

    def _change_dest_dir(self):
        folder = filedialog.askdirectory(
            title="Save logs / screenshots to…", initialdir=self.dest_dir)
        if folder:
            self.dest_dir = Path(folder)
            self._put_meta(f"--- saving to {folder} ---")

    def _save_log(self):
        if not (self.serial and self.connected):
            messagebox.showwarning("LOG", "No connected device.")
            return
        since = (datetime.now() - timedelta(hours=1)
                 ).strftime("%m-%d %H:%M:%S.000")
        args = ["logcat", "-d", "-v", "threadtime", "-t", since]
        pid = self._pid_of(self.package)
        if pid:
            args += ["--pid", pid]
        out = run_adb(self.serial, *args, timeout=60)
        if out is None:
            messagebox.showerror("LOG", "Failed to read logcat from device.")
            return
        name = (self.package or "device").replace("/", "_")
        path = self.dest_dir / (
            f"{name}_{datetime.now():%Y%m%d_%H%M%S}.log")
        path.write_text(out)
        messagebox.showinfo("LOG", f"Saved {len(out.splitlines())} lines to\n{path}")

    def _save_png(self):
        if not (self.serial and self.connected):
            messagebox.showwarning("PNG", "No connected device.")
            return
        data = run_adb(self.serial, "exec-out", "screencap", "-p",
                       timeout=15, binary=True)
        if not data:
            messagebox.showerror("PNG", "Failed to capture the screen.")
            return
        path = self.dest_dir / f"screen_{self.serial}_{datetime.now():%Y%m%d_%H%M%S}.png"
        path.write_bytes(data)
        messagebox.showinfo("PNG", f"Screenshot saved to\n{path}")

    # -------------------------------------------------- Device watching

    def _device_watcher(self):
        while True:
            devices = list_devices()
            ok = bool(self.serial and self.serial in devices and
                      (run_adb(self.serial, "shell", "echo", "ok",
                               timeout=3) or "").strip() == "ok")
            self.root.after(0, self._apply_device_state, devices, ok)
            time.sleep(2)

    def _apply_device_state(self, devices, ok):
        self.connected = ok
        self.status_label.config(
            text="Connected" if ok else "Not connected",
            fg="#1a9c3e" if ok else "red")
        if devices != self.devices:
            self.devices = devices
            self.device_combo["values"] = list(devices.values())
            if self.serial not in devices:
                self.serial = None
                self.device_combo.set("")
            if not self.serial and devices:   # auto-pick the first device
                self.device_combo.set(next(iter(devices.values())))
                self._on_device_change()

    def _load_packages(self, serial):
        out = run_adb(serial, "shell", "pm", "list", "packages",
                      timeout=15) or ""
        pkgs = sorted({line.removeprefix("package:").strip()
                       for line in out.splitlines()
                       if line.startswith("package:")})
        # Show every package, with pl.* first 
        ordered = ([p for p in pkgs if p.startswith("pl.")]
                   + [p for p in pkgs if not p.startswith("pl.")])
        self.root.after(
            0, lambda: self.package_combo.configure(values=ordered))

    def _pid_of(self, package):
        if not package:
            return None
        out = run_adb(self.serial, "shell", "pidof", "-s", package, timeout=3)
        return out.strip() if out and out.strip().isdigit() else None

    # ----------------------------------------------------------- Logcat

    def _logcat_worker(self):
        while True:
            gen, serial, pkg = self.generation, self.serial, self.package
            if not (serial and pkg):
                time.sleep(1)
                continue
            if pkg.endswith("*"):
                self._logcat_wildcard(gen, serial, pkg[:-1])
            else:
                self._logcat_single(gen, serial, pkg)

    def _logcat_single(self, gen, serial, pkg):
        pid = self._pid_of(pkg)
        if not pid:
            self._put_meta(f"--- waiting for {pkg} to run ---")
            while self.generation == gen and not pid:
                time.sleep(2)
                pid = self._pid_of(pkg)
            if self.generation != gen:
                return
        self._put_meta(f"--- attached to {pkg} (pid {pid}) ---")
        proc = subprocess.Popen(
            adb_cmd(serial, "logcat", "-v", "threadtime", "--pid", pid),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=ADB_CREATION_FLAGS)
        self.procs.append(proc)
        last = None
        for raw in proc.stdout:
            if self.generation != gen:
                break
            line = raw.decode(errors="replace").rstrip("\n")
            parsed = parse_logcat_line(line)
            if parsed:
                tag, thread, prio, message = parsed
                self.log_queue.put(
                    LogEntry(prio, line, tag, thread, message, False))
                last = (prio, tag, thread)
            elif last and line.strip() and line[:1].isspace():
                prio, tag, thread = last
                self.log_queue.put(
                    LogEntry(prio, line, tag, thread, line, True))
            elif line.strip():
                last = None
        proc.kill()
        if self.generation == gen:   # process died (app restart?)
            self._put_meta(f"--- {pkg} (pid {pid}) ended ---")
            time.sleep(1)

    def _pids_with_prefix(self, serial, prefix):
        """{pid: process name} of running processes whose name starts
        with prefix (app processes are named after their package)."""
        out = run_adb(serial, "shell", "ps", "-A", "-o", "PID,ARGS",
                      timeout=5) or ""
        pids = {}
        for line in out.splitlines()[1:]:
            parts = line.split(None, 1)
            if (len(parts) == 2 and parts[0].isdigit()
                    and parts[1].startswith(prefix)):
                pids[parts[0]] = parts[1]
        return pids

    def _logcat_wildcard(self, gen, serial, prefix):
        """Stream the whole-device logcat, keeping only lines whose PID
        belongs to a process named <prefix>*; the PID set is refreshed
        every 2 s so apps starting/stopping are picked up live."""
        pids = self._pids_with_prefix(serial, prefix)
        if not pids:
            self._put_meta(
                f"--- waiting for a process matching {prefix}* ---")
            while self.generation == gen and not pids:
                time.sleep(2)
                pids = self._pids_with_prefix(serial, prefix)
            if self.generation != gen:
                return
        self._put_meta(f"--- following {prefix}* "
                       f"({len(pids)} running process(es)) ---")
        pid_set = set(pids)

        def refresh():
            nonlocal pid_set
            while self.generation == gen:
                time.sleep(2)
                new = self._pids_with_prefix(serial, prefix)
                if new:
                    pid_set = set(new)

        threading.Thread(target=refresh, daemon=True).start()
        proc = subprocess.Popen(
            adb_cmd(serial, "logcat", "-v", "threadtime"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=ADB_CREATION_FLAGS)
        self.procs.append(proc)
        last = None
        for raw in proc.stdout:
            if self.generation != gen:
                break
            line = raw.decode(errors="replace").rstrip("\n")
            parsed = parse_logcat_line(line)
            if parsed:
                tag, thread, prio, message = parsed
                pid = thread.split("-", 1)[0]
                if pid in pid_set:
                    self.log_queue.put(
                        LogEntry(prio, line, tag, thread, message, False))
                    last = (prio, tag, thread)
                else:
                    last = None
            elif last and line.strip() and line[:1].isspace():
                prio, tag, thread = last
                self.log_queue.put(
                    LogEntry(prio, line, tag, thread, line, True))
            elif line.strip():
                last = None
        proc.kill()
        if self.generation == gen:
            self._put_meta("--- logcat stream ended ---")
            time.sleep(1)

    def _passes_level(self, prio):
        if prio == "meta":
            return True
        minimum = LEVEL_MIN[self.level_combo.get()]
        return PRIORITY_ORDER.index(prio) >= PRIORITY_ORDER.index(minimum)

    def _append_log_line(self, entry):
        line = entry.line
        if entry.prio != "meta" and self.pretty_json.get():
            line = prettify_json(line)
        self.log_text.insert(
            END, line + "\n",
            entry.prio if entry.prio in ("W", "E", "F", "meta") else ())

    def _rerender_log(self):
        self.log_text.config(state=NORMAL)
        self.log_text.delete("1.0", END)
        only_bff = self.only_bff.get()
        self._bff_matcher = self._new_bff_matcher() if only_bff else None
        self._bff_flags = []
        for entry in self.log_lines:
            if only_bff:
                show = self._bff_matcher.accepts(entry)
                self._bff_flags.append(show)
            else:
                show = self._passes_level(entry.prio)
            if show:
                self._append_log_line(entry)
        self.log_text.config(state=DISABLED)
        self.log_text.see(END)

    # ------------------------------------------------------ Screencast

    def _video_worker(self):
        fallback_reported = False
        while True:
            gen, serial = self.generation, self.serial
            if not (serial and self.connected):
                time.sleep(1)
                continue
            # Seed with an instant screenshot (the H.264 stream only emits
            # frames when the screen changes, so this fills the gap).
            self._screencap_frame(serial)
            if av and self._stream_h264(gen, serial):
                if fallback_reported:
                    self._put_meta("--- H.264 screen stream resumed ---")
                    fallback_reported = False
                continue
            # Fallback: ~1 fps screenshot polling
            if not fallback_reported:
                reason = "PyAV unavailable" if av is None else "H.264 stream failed or produced no frames"
                self._put_meta(f"--- {reason}; using screenshot polling ---")
                fallback_reported = True
            self._screencap_frame(serial)
            time.sleep(1)

    def _screencap_frame(self, serial):
        data = run_adb(serial, "exec-out", "screencap", "-p",
                       timeout=10, binary=True)
        if data:
            try:
                img = Image.open(io.BytesIO(data)).convert("RGB")
                with self.frame_lock:
                    self.frame_image = img
            except OSError:
                pass

    def _stream_h264(self, gen, serial):
        """Decode `adb screenrecord` H.264 into frames. True = stream ran."""
        proc = subprocess.Popen(
            adb_cmd(serial, "exec-out", "screenrecord",
                    "--output-format=h264", "--time-limit=179", "-"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=ADB_CREATION_FLAGS)
        self.procs.append(proc)
        got_frames = False
        try:
            # Small probe window: with the default (~5 MB) av.open() blocks
            # until a static screen has produced enough data, i.e. for ages.
            container = av.open(proc.stdout, format="h264",
                                options={"probesize": "65536",
                                         "analyzeduration": "200000"})
            for frame in container.decode(video=0):
                if self.generation != gen or self.serial != serial:
                    break
                with self.frame_lock:
                    self.frame_image = frame.to_image()
                got_frames = True
        except Exception:
            pass
        finally:
            proc.kill()
        return got_frames

    # -------------------------------------------------------- UI pump

    def _pump(self):
        # Drain logcat queue into the text view
        batch = []
        try:
            while len(batch) < 500:
                batch.append(self.log_queue.get_nowait())
        except queue.Empty:
            pass
        if batch:
            old_len = len(self.log_lines)
            self.log_lines.extend(batch)
            if len(self.log_lines) > MAX_LOG_LINES:
                del self.log_lines[:len(self.log_lines) - MAX_LOG_LINES]
                self._rerender_log()
            else:
                only_bff = self.only_bff.get()
                if only_bff and (self._bff_matcher is None
                                 or len(self._bff_flags) != old_len):
                    self._rerender_log()
                else:
                    at_end = self.log_text.yview()[1] > 0.97
                    self.log_text.config(state=NORMAL)
                    for entry in batch:
                        if only_bff:
                            show = self._bff_matcher.accepts(entry)
                            self._bff_flags.append(show)
                        else:
                            show = self._passes_level(entry.prio)
                        if show:
                            self._append_log_line(entry)
                    self.log_text.config(state=DISABLED)
                    if at_end:
                        self.log_text.see(END)

        # Show the newest video frame, scaled to the right column
        with self.frame_lock:
            img = self.frame_image
        if img:
            w = max(self.video_label.winfo_width(), 50)
            h = max(self.video_label.winfo_height(), 50)
            scale = min(w / img.width, h / img.height)
            size = (max(int(img.width * scale), 1),
                    max(int(img.height * scale), 1))
            photo = ImageTk.PhotoImage(img.resize(size, Image.BILINEAR))
            self.video_label.configure(image=photo, text="")
            self.video_label.image = photo  # keep a reference

        self.root.after(80, self._pump)

    def _on_close(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
        self.root.destroy()


if __name__ == "__main__":
    App()
