#!/opt/homebrew/bin/python3.14
r"""Android logcat + screencast viewer.

Top:    device picker + Connected / Not connected status.
Middle: editable package combo (pre-filled with PACKAGE_PREFIX); a trailing *
        acts as a wildcard, e.g. "com*" follows every process starting with com.
Left:   logcat of the selected package (Info / Warn / Error filter,
        optional pretty-printing of JSON found in log lines,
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
# ======================================================================

import io
import json
import queue
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import *
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

try:
    import av  # PyAV, for decoding the device's H.264 stream
except ImportError:
    av = None

ADB = shutil.which("adb") or str(
    Path.home() / "Library/Android/sdk/platform-tools/adb")
SCRCPY = shutil.which("scrcpy")
DOWNLOADS = Path.home() / "Downloads"

PRIORITY_ORDER = "VDIWEF"
LEVEL_MIN = {"Info": "I", "Warn": "W", "Error": "E"}
MAX_LOG_LINES = 20000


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
            check=True).stdout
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


def logcat_priority(line):
    """Priority letter from a '-v threadtime' logcat line, or None."""
    parts = line.split(None, 5)
    return parts[4] if len(parts) >= 5 and parts[4] in PRIORITY_ORDER else None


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

        self.devices = {}            # serial -> display string
        self.serial = None
        self.package = PACKAGE_PREFIX
        self.connected = False
        self.generation = 0          # bumped on device/package change
        self.log_lines = []          # [(priority, text)]
        self.log_queue = queue.Queue()
        self.frame_image = None      # latest PIL image from the device
        self.frame_lock = threading.Lock()
        self.procs = []              # child processes to kill on exit
        self.dest_dir = DOWNLOADS    # where LOG / PNG files are saved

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
            values=["Info", "Warn", "Error"])
        self.level_combo.set("Info")
        self.level_combo.pack(side=LEFT, padx=6)
        self.level_combo.bind("<<ComboboxSelected>>",
                              lambda e: self._rerender_log())
        self.pretty_json = BooleanVar(value=False)
        Checkbutton(controls, text="pretty-print json",
                    variable=self.pretty_json,
                    command=self._rerender_log).pack(side=LEFT, padx=6)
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
        self.log_queue.put(("meta", note))
        self._rerender_log()

    def _open_scrcpy(self):
        if self.serial:
            self.procs.append(subprocess.Popen([SCRCPY, "-s", self.serial]))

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
            self.log_queue.put(("meta", f"--- saving to {folder} ---"))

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
        pkgs = sorted(line.removeprefix("package:").strip()
                      for line in out.splitlines() if line.startswith("package:"))
        matching = [p for p in pkgs if p.startswith(PACKAGE_PREFIX)] or pkgs
        self.root.after(0, lambda: self.package_combo.configure(values=matching))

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
            self.log_queue.put(("meta", f"--- waiting for {pkg} to run ---"))
            while self.generation == gen and not pid:
                time.sleep(2)
                pid = self._pid_of(pkg)
            if self.generation != gen:
                return
        self.log_queue.put(("meta", f"--- attached to {pkg} (pid {pid}) ---"))
        proc = subprocess.Popen(
            adb_cmd(serial, "logcat", "-v", "threadtime", "--pid", pid),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        for raw in proc.stdout:
            if self.generation != gen:
                break
            line = raw.decode(errors="replace").rstrip("\n")
            prio = logcat_priority(line)
            if prio:
                self.log_queue.put((prio, line))
        proc.kill()
        if self.generation == gen:   # process died (app restart?)
            self.log_queue.put(("meta", f"--- {pkg} (pid {pid}) ended ---"))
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
            self.log_queue.put(
                ("meta", f"--- waiting for a process matching {prefix}* ---"))
            while self.generation == gen and not pids:
                time.sleep(2)
                pids = self._pids_with_prefix(serial, prefix)
            if self.generation != gen:
                return
        self.log_queue.put(("meta",
                            f"--- following {prefix}* "
                            f"({len(pids)} running process(es)) ---"))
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
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        for raw in proc.stdout:
            if self.generation != gen:
                break
            line = raw.decode(errors="replace").rstrip("\n")
            parts = line.split(None, 5)
            if (len(parts) >= 5 and parts[4] in PRIORITY_ORDER
                    and parts[2] in pid_set):
                self.log_queue.put((parts[4], line))
        proc.kill()
        if self.generation == gen:
            self.log_queue.put(("meta", "--- logcat stream ended ---"))
            time.sleep(1)

    def _passes_filter(self, prio):
        if prio == "meta":
            return True
        minimum = LEVEL_MIN[self.level_combo.get()]
        return PRIORITY_ORDER.index(prio) >= PRIORITY_ORDER.index(minimum)

    def _append_log_line(self, prio, line):
        if prio != "meta" and self.pretty_json.get():
            line = prettify_json(line)
        self.log_text.insert(END, line + "\n",
                             prio if prio in ("W", "E", "F", "meta") else ())

    def _rerender_log(self):
        self.log_text.config(state=NORMAL)
        self.log_text.delete("1.0", END)
        for prio, line in self.log_lines:
            if self._passes_filter(prio):
                self._append_log_line(prio, line)
        self.log_text.config(state=DISABLED)
        self.log_text.see(END)

    # ------------------------------------------------------ Screencast

    def _video_worker(self):
        while True:
            gen, serial = self.generation, self.serial
            if not (serial and self.connected):
                time.sleep(1)
                continue
            # Seed with an instant screenshot (the H.264 stream only emits
            # frames when the screen changes, so this fills the gap).
            self._screencap_frame(serial)
            if av and self._stream_h264(gen, serial):
                continue
            # Fallback: ~1 fps screenshot polling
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
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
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
            self.log_lines.extend(batch)
            if len(self.log_lines) > MAX_LOG_LINES:
                del self.log_lines[:len(self.log_lines) - MAX_LOG_LINES]
                self._rerender_log()
            else:
                at_end = self.log_text.yview()[1] > 0.97
                self.log_text.config(state=NORMAL)
                for prio, line in batch:
                    if self._passes_filter(prio):
                        self._append_log_line(prio, line)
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
