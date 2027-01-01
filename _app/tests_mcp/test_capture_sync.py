"""Capture must preserve frame selection on FFmpeg builds without -vsync."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ai_pack
import video_screenshot_compiler as core


class CaptureSyncTests(unittest.TestCase):
    def test_only_legacy_builds_get_vsync(self):
        for help_text, code, option, passthrough in [
            ("-fps_mode", 0, "-fps_mode", "passthrough"),
            ("-vsync\n-fps_mode", 0, "-fps_mode", "passthrough"),
            ("", 0, "-fps_mode", "passthrough"),
            ("Unknown argument -vsync", 1, "-fps_mode", "passthrough"),
            ("-vsync", 0, "-vsync", "0"),
        ]:
            result = subprocess.CompletedProcess([], code, stdout="", stderr=help_text)
            with self.subTest(help=help_text), patch.dict(ai_pack._CAPS, clear=True), \
                    patch.object(ai_pack, "run_cmd", return_value=result):
                self.assertEqual(ai_pack._sync_args("ffmpeg"), [option, passthrough])
                self.assertEqual(ai_pack._sync_args("ffmpeg", "vfr"), [option, "vfr"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs FFmpeg and FFprobe")
    def test_scheduled_and_interval_captures(self):
        # Reproduce the reported size and duration using a small synthetic source.
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "test clip.mp4"
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=96x64:rate=2:duration=528", "-c:v", "mpeg4", str(source)],
                           check=True)
            details = {"duration": 528, "fps": 2, "frame_count": 1056}
            schedules = core.normalize_schedules([{"value": 9}, {"value": 300, "offset": 1}])
            expected = sorted([*range(0, 528, 9), 1, 301])
            progress = core.ScreenshotProgress(lambda *_: None, len(expected))

            def output(name):
                path = Path(tmp) / name
                path.mkdir()
                return path

            # A transitional FFmpeg may still accept -vsync. Check the actual
            # commands so that reintroducing the removed flag fails there too.
            modern = ai_pack.ffmpeg_caps("ffmpeg")["fps_mode"]
            with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as start:
                single = core.run_scheduled_screenshot_capture(
                    "ffmpeg", source, output("single"), details, schedules, progress, 1, 1)
                parallel = core.run_parallel_scheduled_capture(
                    "ffmpeg", "ffprobe", source, output("parallel"), details, schedules, progress, "2")
                for frames, requested, actual, *_ in (single, parallel):
                    self.assertEqual(len(frames), 61)
                    self.assertTrue(all(path.stat().st_size for path in frames))
                    self.assertEqual(requested, expected)
                    self.assertEqual(actual, expected)
                plain = core.run_sequential_screenshot_capture(
                    "ffmpeg", source, output("plain"), "seconds", 9, progress, 1, 1)
                segments = core.run_segmented_screenshot_capture(
                    "ffmpeg", source, output("segments"), details, "seconds", 9, progress, "2")
                self.assertEqual(len(plain), 59)
                self.assertEqual(len(segments[0]), 59)
                if modern:
                    for call in start.call_args_list:
                        cmd = call.args[0]
                        if "mjpeg" in cmd:
                            self.assertNotIn("-vsync", cmd)
                            self.assertIn("-fps_mode", cmd)
