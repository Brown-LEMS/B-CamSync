"""Workstation SSH still capture with local fixture processes and real image transfers."""

from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import remote_still


FAKE_NODE = """
import argparse, hashlib, json, struct, sys, zlib
from pathlib import Path

parser = argparse.ArgumentParser()
for name in ("node", "address-a", "address-b", "fps", "output", "camera-id", "exposure-us"):
    parser.add_argument("--" + name)
args = parser.parse_args()
def chunk(name, payload):
    return struct.pack(">I", len(payload)) + name + payload + struct.pack(">I", zlib.crc32(name + payload))
image = b"\\x89PNG\\r\\n\\x1a\\n"
image += chunk(b"IHDR", struct.pack(">IIBBBBB", 5120, 800, 8, 0, 0, 0, 0))
image += chunk(b"IDAT", zlib.compress((b"\\0" + args.node[-1].encode() * 5120) * 800))
image += chunk(b"IEND", b"")
print(json.dumps({"event": "ready"}), flush=True)
for command in sys.stdin:
    if json.loads(command)["op"] == "save":
        remote = Path(args.output)
        remote.write_bytes(image)
        digest = hashlib.sha256(image).hexdigest()
        if Path("corrupt-" + args.node).exists():
            digest = "0" * 64
        unit = "board-" + args.node[-1] + "1"
        print(json.dumps(dict(node=args.node, unit=unit, filename=unit+".png", sha256=digest,
                              requested_exposure_us=int(args.exposure_us), exposure_us=int(args.exposure_us)-6,
                              remote_path=str(remote))), flush=True)
Path("closed-" + args.node).write_text(args.output)
"""


def fixture_shot(receive, send, fps, wait_seconds, on_ready):
    nodes = [receive(5)[0], receive(5)[0]]
    if set(nodes) != set(remote_still.NODES) or not on_ready():
        raise RuntimeError("both fixture nodes must be ready")
    for node in nodes:
        send(node, {"op": "save"})
    frames = dict([receive(5), receive(5)])
    return {"request_ns": 123, "wait_ms": 18, "timestamp_difference_us": 4,
            "frames": [frames[node] for node in remote_still.NODES]}


class WorkstationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.checkout = self.directory / "Pi 'checkout'"
        self.checkout.mkdir()
        ssh = self.directory / "ssh"
        ssh.write_text('#!/bin/sh\nfor arg do :; done\nexec /bin/sh -c "$arg"\n')
        ssh.chmod(0o700)
        worker = self.directory / "node.py"
        worker.write_text(FAKE_NODE)
        self.enterContext(patch.dict(os.environ, PATH=str(self.directory) + os.pathsep + os.environ["PATH"]))
        self.enterContext(patch.object(remote_still, "WORKER", worker))
        self.enterContext(patch.object(remote_still, "run_shot", fixture_shot))
        self.args = remote_still.parse_args(["pi@192.0.2.1", "pi@192.0.2.2",
                                             "--remote-dir", str(self.checkout), "--remote-python", sys.executable,
                                             "--shutter", "1/1000", "--output", str(self.directory / "stills")])

    def assert_clean_shutdown(self):
        for node in remote_still.NODES:
            path = Path((self.checkout / ("closed-" + node)).read_text())
            self.assertFalse(path.parent.exists())

    def test_download_hash_and_atomic_pair(self):
        shot = remote_still.shoot(self.args)
        metadata = json.loads((shot / "metadata.json").read_text())
        self.assertEqual(set(p.name for p in shot.iterdir()), {"board-a1.png", "board-b1.png", "metadata.json"})
        self.assertEqual(len(metadata["frames"]), 2)
        self.assertEqual(metadata["requested_exposure_us"], 1000)
        self.assertEqual([f["exposure_us"] for f in metadata["frames"]], [994, 994])
        self.assertEqual([f["node_address"] for f in metadata["frames"]], ["192.0.2.1", "192.0.2.2"])
        self.assertNotIn("remote_path", metadata["frames"][0])
        self.assertNotEqual((shot / "board-a1.png").read_bytes(), (shot / "board-b1.png").read_bytes())
        self.assert_clean_shutdown()

    def test_failed_second_download_does_not_publish_half_a_pair(self):
        (self.checkout / "corrupt-node-b").touch()
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            remote_still.shoot(self.args)
        self.assertEqual(list(self.args.output.iterdir()), [])
        self.assert_clean_shutdown()

    def test_ssh_alias_requires_explicit_link_address(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            remote_still.parse_args(["pi-a", "pi@192.0.2.2"])
        args = remote_still.parse_args(["pi-a", "pi@192.0.2.2", "--address-a", "192.0.2.1"])
        self.assertEqual((args.address_a, args.address_b), ("192.0.2.1", "192.0.2.2"))

    def test_default_nodes_and_manual_shutter_in_seconds(self):
        args = remote_still.parse_args([])
        self.assertEqual((args.host_a, args.host_b), ("bapd8@192.168.0.100", "bapd8@192.168.0.101"))
        self.assertEqual((args.address_a, args.address_b), ("192.168.0.100", "192.168.0.101"))
        self.assertEqual(args.exposure_us, 10_000)
        self.assertEqual(remote_still.parse_args(["--shutter", "0.001"]).exposure_us, 1000)
        self.assertEqual(remote_still.parse_args(["--shutter", "1/60"]).exposure_us, 16_667)
        for invalid in ("0", "-1", "1/0", "1/10000000", "fast", "1/10"):
            with self.subTest(invalid=invalid), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                remote_still.parse_args(["--shutter", invalid])


if __name__ == "__main__":
    unittest.main()
