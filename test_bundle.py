import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "logcat_viewer", ROOT / "logcat-screenshot-android-viewer.py")
viewer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(viewer)


class BundleTests(unittest.TestCase):
    def test_normal_script_mode_does_not_require_bundled_tools(self):
        with mock.patch.object(viewer, "IS_EXECUTABLE_STANDALONE_BUILD", False):
            self.assertEqual([], viewer.bundled_dependency_errors())

    def test_frozen_mode_resolves_paths_relative_to_bundle(self):
        code = (
            "import runpy, sys; sys.frozen = True; "
            "m = runpy.run_path(sys.argv[1], run_name='viewer_test'); "
            "assert m['IS_EXECUTABLE_STANDALONE_BUILD']; "
            "print(m['ADB']); print(m['SCRCPY']); print(m['SCRCPY_SERVER'])"
        )
        result = subprocess.run(
            [sys.executable, "-c", code, str(ROOT / "logcat-screenshot-android-viewer.py")],
            check=True, capture_output=True, text=True)
        paths = result.stdout.splitlines()
        suffix = ".exe" if sys.platform == "win32" else ""
        self.assertEqual([
            str(ROOT / "vendor" / "platform-tools" / ("adb" + suffix)),
            str(ROOT / "vendor" / "scrcpy" / ("scrcpy" + suffix)),
            str(ROOT / "vendor" / "scrcpy" / "scrcpy-server"),
        ], paths)

    def test_missing_bundle_files_and_pyav_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.multiple(
                viewer, IS_EXECUTABLE_STANDALONE_BUILD=True,
                ADB=str(root / "adb"), SCRCPY=str(root / "scrcpy"),
                SCRCPY_SERVER=str(root / "scrcpy-server"),
                av=None, AV_IMPORT_ERROR="missing test module",
            ):
                errors = viewer.bundled_dependency_errors()
        self.assertEqual(4, len(errors))
        self.assertIn("missing test module", errors[-1])

    def test_complete_bundle_and_executable_permissions(self):
        if sys.platform == "win32":
            self.skipTest("POSIX executable permissions")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adb, scrcpy, server = (root / name for name in
                                   ("adb", "scrcpy", "scrcpy-server"))
            for path in (adb, scrcpy, server):
                path.touch()
            adb.chmod(0o755)
            scrcpy.chmod(0o644)
            with mock.patch.multiple(
                viewer, IS_EXECUTABLE_STANDALONE_BUILD=True, ADB=str(adb),
                SCRCPY=str(scrcpy), SCRCPY_SERVER=str(server), av=object(),
            ):
                self.assertEqual(
                    [f"Bundled executable is not executable: {scrcpy}"],
                    viewer.bundled_dependency_errors())
                scrcpy.chmod(0o755)
                self.assertEqual([], viewer.bundled_dependency_errors())

    def test_windows_bundle_requires_adb_dlls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adb, scrcpy, server = (root / name for name in
                                   ("adb.exe", "scrcpy.exe", "scrcpy-server"))
            for path in (adb, scrcpy, server):
                path.touch()
            with mock.patch.multiple(
                viewer, IS_EXECUTABLE_STANDALONE_BUILD=True, ADB=str(adb),
                SCRCPY=str(scrcpy), SCRCPY_SERVER=str(server), av=object(),
            ), mock.patch.object(viewer.sys, "platform", "win32"):
                errors = viewer.bundled_dependency_errors()
                self.assertEqual(2, len(errors))
                (root / "AdbWinApi.dll").touch()
                (root / "AdbWinUsbApi.dll").touch()
                self.assertEqual([], viewer.bundled_dependency_errors())

    def test_scrcpy_receives_bundled_tool_paths(self):
        app = mock.Mock(serial="device", procs=[])
        with mock.patch.multiple(
            viewer, IS_EXECUTABLE_STANDALONE_BUILD=True,
            ADB="/bundle/adb", SCRCPY="/bundle/scrcpy",
            SCRCPY_SERVER="/bundle/scrcpy-server",
        ), mock.patch.object(viewer.subprocess, "Popen") as popen:
            viewer.App._open_scrcpy(app)
        args, kwargs = popen.call_args
        self.assertEqual(["/bundle/scrcpy", "-s", "device"], args[0])
        self.assertEqual("/bundle/adb", kwargs["env"]["ADB"])
        self.assertEqual("/bundle/scrcpy-server", kwargs["env"]["SCRCPY_SERVER_PATH"])
        self.assertEqual(os.environ.get("PATH"), kwargs["env"].get("PATH"))
        self.assertEqual([popen.return_value], app.procs)

    def test_scrcpy_launch_error_is_shown(self):
        app = mock.Mock(serial="device", procs=[])
        with mock.patch.object(viewer.subprocess, "Popen", side_effect=OSError("cannot launch")), \
                mock.patch.object(viewer.messagebox, "showerror") as showerror:
            viewer.App._open_scrcpy(app)
        showerror.assert_called_once_with("scrcpy", "Failed to launch scrcpy: cannot launch")
        self.assertEqual([], app.procs)

    def test_video_fallback_is_reported_once_and_recovery_is_reported(self):
        app = mock.Mock(generation=1, serial="device", connected=True)
        app._stream_h264.side_effect = [False, False, True, StopIteration]
        with mock.patch.object(viewer, "av", object()), \
                mock.patch.object(viewer.time, "sleep"), \
                self.assertRaises(StopIteration):
            viewer.App._video_worker(app)
        self.assertEqual([
            mock.call("--- H.264 stream failed or produced no frames; using screenshot polling ---"),
            mock.call("--- H.264 screen stream resumed ---"),
        ], app._put_meta.call_args_list)


if __name__ == "__main__":
    unittest.main()
