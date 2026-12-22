# Android Logcat & Screen Viewer

A single-file Python/tkinter desktop app for inspecting a connected Android device
(USB or emulator) without opening Android Studio.

![Python](https://img.shields.io/badge/python-3.x-blue) ![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey)

![Android logcat & screen viewer](screenshot.png)

## Features

- **Device picker** with live **Connected / Not connected** status (polled via adb
  every 2 s; auto-selects the first device).
- **Package selector** — an editable combo box pre-filled with a configurable prefix
  (`PACKAGE_PREFIX` at the top of the script) and populated with the device's
  installed packages matching it.
- **Live logcat** (left pane, 2/3 width) filtered to the selected app's process:
  attaches by PID, re-attaches automatically when the app restarts, colors warnings
  and errors. A **Level** filter switches between Verbose, Debug, Info, Warn and
  Error (each level includes the more severe ones; defaults to Debug so OkHttp
  `Network` logs are visible).
- **LOG button** — saves the last hour of the app's logcat to a folder you pick.
- **PNG button** — saves a screenshot of the device screen to `~/Downloads`.
- **Live screencast** (right pane, 1/3 width) — the device's H.264 `screenrecord`
  stream decoded in-app via PyAV, with an automatic fallback to screenshot polling;
  an **"Open in scrcpy"** button launches a full interactive mirror when touch
  control is needed.

## Requirements

- Python 3 with tkinter
- [Pillow](https://pypi.org/project/pillow/) and [PyAV](https://pypi.org/project/av/):
  `pip install pillow av`
- `adb` on PATH (Android SDK platform-tools)
- [scrcpy](https://github.com/Genymobile/scrcpy) — optional, for the interactive
  mirror button

## Usage

```bash
python3 logcat-screenshot-android-viewer.py
```

Configuration is at the top of the script:

```python
PACKAGE_PREFIX = "com."
IS_EXECUTABLE_STANDALONE_BUILD = False
```

Set it to your app's package prefix (e.g. `com.mycompany.`) so the package dropdown
lists only your apps.

`IS_EXECUTABLE_STANDALONE_BUILD` is `False` when running the script normally and
automatically becomes `True` in a PyInstaller-frozen build. Build mode uses the
bundled ADB and scrcpy tools instead of `PATH`. See [AI.info](AI.info) for the
required bundle layout, packaging and release checks.
