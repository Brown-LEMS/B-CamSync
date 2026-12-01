"""Exercise single-Pi remote acquisition and paired publication over local fixture SSH."""

from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import remote_pi5_still as remote


FAKE_CAPTURE = """
import argparse, json, os, shutil
from pathlib import Path
from still_pair import add_shutter_argument

def main(argv=None, *, request_on_ready=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("camera_ids", nargs="*")
    parser.add_argument("--fps", type=int, default=40)
    parser.add_argument("--wait", type=int, default=1)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--on-enter", action="store_true")
    add_shutter_argument(parser)
    args = parser.parse_args(argv)
    checkout = Path(os.environ["FIXTURE_CHECKOUT"])
    if (checkout / "bad-shutter").exists():
        raise RuntimeError("board-2 did not respond to the shutter probe")
    (checkout / "ready").write_text(str(Path(__file__).parent))
    if request_on_ready:
        request_on_ready()
    pair = args.output / "shot-1000000000-fixture"
    shutil.copytree(checkout / "fixture", pair)
    (checkout / "remote-result").write_text(str(pair))
    (checkout / "controls").write_text(json.dumps([args.fps, args.exposure_us, args.wait, args.camera_ids]))
    return pair
"""


def board_png(value):
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    header = struct.pack(">IIBBBBB", 5120, 800, 8, 0, 0, 0, 0)
    pixels = (b"\0" + bytes([value]) * 5120) * 800
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")


class ArgumentsTests(unittest.TestCase):
    def test_default_host_and_explicit_target_exposure(self):
        args = remote.parse_args([])
        self.assertEqual(args.host, "bapd8@192.168.0.106")
        self.assertEqual((args.fps, args.wait, args.exposure_us, args.on_enter), (40, 1, 10_000, False))
        args = remote.parse_args(["pi5-lab", "--shutter", "1/1000", "--on-enter", "--wait", "5"])
        self.assertEqual((args.host, args.exposure_us, args.on_enter, args.wait), ("pi5-lab", 1000, True, 5))
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            remote.parse_args(["--fps", "40", "--shutter", "1/20"])
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            remote.parse_args(["--camera-id-a", "reference-only"])


class RemotePairTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.checkout = root / "Pi 'checkout'"
        self.fixture = self.checkout / "fixture"
        self.fixture.mkdir(parents=True)
        self.output = root / "retrieved"
        frames = []
        for i in range(2):
            unit = f"board-{i + 1}"
            filename = unit + ".png"
            (self.fixture / filename).write_bytes(board_png(80 + i))
            check = dict(requested_us=250, probe_us=2500, attempt=1,
                         before_exposure_us=245 + i, probe_exposure_us=2499, restored_exposure_us=245 + i,
                         before_luma=[18, 15, 30, 24], probe_luma=[87, 80, 175, 140], restored_luma=[18, 16, 29, 24])
            frames.append(dict(unit=unit, filename=filename, camera_id=f"camera-{i}",
                               sequence=156 + i, nominated_sequence=156 + i, aligned_from_sequence=100 + i,
                               sensor_timestamp_ns=1_040_000_000 + 12_000 * i,
                               requested_exposure_us=250, exposure_us=245 + i, width=5120, height=800,
                               shutter_check=check))
        self.metadata = dict(fps=40, wait_seconds=5, requested_exposure_us=250, request_ns=1_000_000_000,
                             committed_ns=1_015_000_000, deadline_ns=6_000_000_000, reason="low_phase",
                             frames=frames, timestamp_difference_us=12.0, wait_ms=40.012)
        (self.fixture / "metadata.json").write_text(json.dumps(self.metadata))
        self.ssh = root / "ssh"
        self.ssh.write_text('#!/bin/sh\nfor arg do :; done\nexec /bin/sh -c "$arg"\n')
        self.ssh.chmod(0o700)
        self.enterContext(patch.dict(os.environ, PATH=str(root) + os.pathsep + os.environ["PATH"],
                                     FIXTURE_CHECKOUT=str(self.checkout)))
        examples = root / "examples"
        examples.mkdir()
        (examples / "opencv_still.py").write_text(FAKE_CAPTURE)
        (examples / "opencv_sync.py").write_text("")
        (examples / "still_pair.py").write_bytes((remote.EXAMPLES / "still_pair.py").read_bytes())
        (examples / "still_exposure.py").write_bytes((remote.EXAMPLES / "still_exposure.py").read_bytes())
        self.enterContext(patch.object(remote, "EXAMPLES", examples))
        self.args = remote.parse_args(["pi5-lab", "--shutter", "1/4000", "--wait", "5",
                                       "--camera-id-a", "camera-0", "--camera-id-b", "camera-1",
                                       "--output", str(self.output), "--remote-dir", str(self.checkout),
                                       "--remote-python", sys.executable])

    def assert_pair_files(self, saved):
        self.assertEqual({p.name for p in saved.iterdir()}, {"board-1.png", "board-2.png", "metadata.json"})
        for row in self.metadata["frames"]:
            filename = row["filename"]
            self.assertEqual((saved / filename).read_bytes(), (self.fixture / filename).read_bytes())
        result = json.loads((saved / "metadata.json").read_text())
        self.assertEqual((result["clock_domain"], result["ssh_host"]), ("local", "pi5-lab"))
        self.assertEqual(result["timestamp_difference_us"], 12)
        self.assertEqual(result["requested_exposure_us"], 250)
        self.assertEqual([r["exposure_us"] for r in result["frames"]], [245, 246])
        for frame, expected in zip(result["frames"], self.metadata["frames"]):
            self.assertEqual(frame["sensor_timestamp_ns"], expected["sensor_timestamp_ns"])
            self.assertEqual(frame["shutter_check"], expected["shutter_check"])
        self.assertEqual(json.loads((self.checkout / "controls").read_text()), [40, 250, 5, ["camera-0", "camera-1"]])

    def test_enter_at_readiness_returns_both_boards_and_their_capture_metadata(self):
        self.args.on_enter = True

        def press_enter(prompt):
            self.assertTrue((self.checkout / "ready").is_file())
            self.assertFalse((self.checkout / "remote-result").exists())
            return ""

        with patch("builtins.input", side_effect=press_enter) as enter:
            saved = remote.shoot(self.args)
        enter.assert_called_once()
        self.assert_pair_files(saved)
        self.assertFalse(Path((self.checkout / "remote-result").read_text()).exists())

    def test_failed_remote_shutter_check_reaches_operator_before_ready(self):
        (self.checkout / "bad-shutter").touch()
        self.args.on_enter = True
        with patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
            with self.assertRaisesRegex(RuntimeError, "board-2 did not respond"):
                remote.shoot(self.args)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_truncated_second_image_discards_staging(self):
        self.ssh.write_text(f"#!{sys.executable}\n" + """
import subprocess, sys
with subprocess.Popen(["/bin/sh", "-c", sys.argv[-1]], stdout=subprocess.PIPE) as worker:
    output = sys.stdout.buffer
    output.write(worker.stdout.readline())
    output.flush()
    output.write(worker.stdout.read()[:-1])
    sys.exit(worker.wait())
""")
        with patch("builtins.input", side_effect=AssertionError("unexpected interactive prompt")):
            with self.assertRaises((RuntimeError, ValueError, EOFError)):
                remote.shoot(self.args)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_closed_operator_input_cancels_the_ready_worker(self):
        self.args.on_enter = True
        with patch("builtins.input", side_effect=EOFError), self.assertRaises(EOFError):
            remote.shoot(self.args)
        scratch = Path((self.checkout / "ready").read_text())
        self.assertFalse(scratch.exists())
        self.assertFalse((self.checkout / "remote-result").exists())
        self.assertEqual(list(self.output.iterdir()), [])

    def test_wrong_nominated_sequence_rejects_the_pair(self):
        self.metadata["frames"][1]["sequence"] += 1
        (self.fixture / "metadata.json").write_text(json.dumps(self.metadata))
        with self.assertRaises((RuntimeError, ValueError)):
            remote.shoot(self.args)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_inconsistent_timestamp_difference_rejects_the_pair(self):
        self.metadata["timestamp_difference_us"] = 3.0
        (self.fixture / "metadata.json").write_text(json.dumps(self.metadata))
        with self.assertRaises(ValueError):
            remote.shoot(self.args)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_bad_shutter_evidence_prevents_publication(self):
        frame = self.metadata["frames"][1]
        good = frame.pop("shutter_check")
        for changes in (None, {"restored_exposure_us": 245}, {"probe_luma": [87, 80, 30, 140]},
                        {"probe_exposure_us": good["before_exposure_us"]}, {"attempt": 4},
                        {"probe_luma": [87, 80, float("inf"), 140]}):
            with self.subTest(changes=changes):
                if changes is not None:
                    frame["shutter_check"] = {**good, **changes}
                (self.fixture / "metadata.json").write_text(json.dumps(self.metadata))
                with self.assertRaisesRegex(ValueError, "optical shutter check"):
                    remote.shoot(self.args)
                self.assertEqual(list(self.output.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
