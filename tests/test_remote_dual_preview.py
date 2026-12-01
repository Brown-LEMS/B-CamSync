"""Check the merged preview and camera cleanup with local streaming processes."""

from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import remote_dual_preview as preview


FAKE_NODE = """
import json, os, select, sys, zlib
from pathlib import Path
node, *options = sys.argv[1:]
directory = Path(os.environ["PREVIEW_DIRECTORY"])
(directory / (node + ".json")).write_text(json.dumps(options))
if os.environ.get("FAIL_NODE") == node:
    sys.exit(2)
payload = zlib.compress(node[-1].encode() * (1280 * 224))
header = json.dumps(dict(width=1280, height=224, length=len(payload))).encode() + b"\\n"
while not select.select([sys.stdin], [], [], .03)[0]:
    sys.stdout.buffer.write(header + payload)
    sys.stdout.buffer.flush()
(directory / (node + ".stopped")).touch()
"""


class DualPreviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(patch.dict(os.environ, PREVIEW_DIRECTORY=str(self.root)))
        self.enterContext(patch.object(preview, "worker_command",
                                      lambda args, node, worker, scratch, options:
                                      [sys.executable, "-u", "-c", FAKE_NODE, node, *options]))
        self.player = self.root / "ffplay"
        self.player.write_text(
            f"#!{sys.executable}\nimport os, sys\nfrom pathlib import Path\n"
            f"frame = sys.stdin.buffer.read({preview.ROW_BYTES * 2})\n"
            "Path(os.environ['PREVIEW_DIRECTORY'], 'frame').write_bytes(frame)\n")
        self.player.chmod(0o700)

    def test_single_window_receives_both_strips_and_its_close_releases_both_cameras(self):
        args = preview.parse_args(["--shutter", "1/2000", "--fps", "40", "--preview-fps", "10"])
        preview.show(args, str(self.player))
        frame = (self.root / "frame").read_bytes()
        self.assertEqual(frame, b"a" * preview.ROW_BYTES + b"b" * preview.ROW_BYTES)
        for node, address in (("node-a", args.address_a), ("node-b", args.address_b)):
            self.assertTrue((self.root / (node + ".stopped")).exists())
            options = json.loads((self.root / (node + ".json")).read_text())
            self.assertIn(address, options[options.index("--label") + 1])
            for flag, value in (("--exposure-us", "500"), ("--fps", "40"), ("--preview-fps", "10")):
                self.assertEqual(options[options.index(flag) + 1], value)

    def test_failed_peer_aborts_window_and_stops_healthy_camera(self):
        with patch.dict(os.environ, FAIL_NODE="node-b"):
            with self.assertRaisesRegex(RuntimeError, "node-b: remote preview stream closed"):
                preview.show(preview.parse_args([]), str(self.player))
        self.assertTrue((self.root / "node-a.stopped").exists())

    def test_truncated_binary_frame_does_not_replace_last_picture(self):
        payload = zlib.compress(b"x" * preview.ROW_BYTES)
        header = json.dumps(dict(width=1280, height=224, length=len(payload))).encode()
        with self.assertRaisesRegex(EOFError, "incomplete preview frame"):
            preview.read_strip(BytesIO(header + b"\n" + payload[:-1]))


if __name__ == "__main__":
    unittest.main()
