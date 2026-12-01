"""Check paired selection and joint commitment on independent Pi boot clocks."""

from collections import deque
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from distributed_still.coordinator import run_shot


class TwoCameras:
    """A time-ordered pair stream; each worker only saves its nominated future frame."""

    epoch = 1_796_000_000_000_000_000
    period = 25_000_000
    aligned = {"board-a1": 101, "board-b1": 718}

    def __init__(self, skew=8_000, *, late_arm=False):
        self.skew, self.late_arm = skew, late_arm
        self.pending = deque()
        self.frame = 0
        self.commands = []
        self.units = {"node-a": "board-a1", "node-b": "board-b1"}
        self.boot_offsets = {"node-a": self.epoch - 2_000_000_000,
                             "node-b": self.epoch - 59_000_000_000}
        for node, unit in self.units.items():
            self.pending.append((node, dict(event="ready", node=node, unit=unit,
                                            camera_id=node, aligned=self.aligned, now_ns=self.epoch)))

    def receive(self, timeout):
        if not self.pending:
            for node, unit in self.units.items():
                skew = self.skew if node == "node-b" else 0
                mapped = self.epoch + self.frame * self.period + skew
                self.pending.append((node, dict(event="frame", unit=unit,
                                                sequence=self.aligned[unit] + self.frame,
                                                mapped_ns=mapped, now_ns=mapped + 12_000_000)))
            self.frame += 1
        return self.pending.popleft()

    def send(self, node, message):
        self.commands.append((node, message))
        if message["op"] == "request":
            self.request_ns = self.epoch + self.frame * self.period
            self.pending.append((node, dict(event="requested", request_ns=self.request_ns)))
            return
        sequence = message["sequence"]
        unit = self.units[node]
        target = self.epoch + (sequence - self.aligned[unit]) * self.period
        exposure = target + (self.skew if node == "node-b" else 0)
        armed = target - 8_000_000
        if node == "node-b" and self.late_arm:
            armed = target + self.skew // 2
        offset = self.boot_offsets[node]
        witness = dict(unit=unit, sequence=sequence, armed_ns=armed, armed_boot_ns=armed-offset)
        self.pending.append((node, dict(event="armed", **witness)))
        self.pending.append((node, dict(event="saved", **witness, sensor_ns=exposure-offset,
                                        mapped_ns=exposure, offset_ns=offset, uncertainty_ns=50_000,
                                        requested_exposure_us=1000, exposure_us=994,
                                        camera_id=node, width=5120, height=800, path=node + ".png",
                                        sha256="5" * 64)))

    def run(self, wait=1, on_ready=lambda: True):
        with redirect_stderr(StringIO()):
            return run_shot(self.receive, self.send, 40, wait, on_ready)


class DistributedStillTests(unittest.TestCase):
    def test_explicit_request_warmup_future_targets_and_mapped_frame_difference(self):
        cameras = TwoCameras()
        result = cameras.run(5, on_ready=lambda: cameras.frame >= 5)
        self.assertEqual(cameras.commands[0], ("node-a", {"op": "request"}))
        self.assertEqual(result["request_ns"], cameras.epoch + 5 * cameras.period)
        self.assertEqual(result["reason"], "low_phase")
        self.assertEqual(result["timestamp_difference_us"], 8)
        a, b = result["frames"]
        for row in (a, b):
            self.assertEqual((row["requested_exposure_us"], row["exposure_us"]), (1000, 994))
        self.assertGreater(a["mapped_timestamp_ns"], result["committed_ns"])
        self.assertEqual(a["sequence"] - 101, b["sequence"] - 718)
        self.assertNotEqual(a["sensor_timestamp_ns"], b["sensor_timestamp_ns"])
        self.assertEqual(result["committed_ns"], max(a["armed_ns"], b["armed_ns"]))
        self.assertEqual(result["deadline_ns"], cameras.request_ns + 5_000_000_000)

    def test_deadline_mode_nominates_in_time_with_network_lead(self):
        cameras = TwoCameras(30_000)
        result = cameras.run()
        self.assertEqual(result["reason"], "deadline")
        self.assertGreater(result["wait_ms"], 850)
        self.assertLessEqual(result["wait_ms"], 1000)
        self.assertEqual(result["timestamp_difference_us"], 30)

    def test_remote_nomination_reaching_peer_after_reference_exposure_is_rejected(self):
        # Both exposures occur after their own local arming. Only the joint
        # commitment check detects the reference preceded the follower's arm.
        with self.assertRaisesRegex(RuntimeError, "jointly nominated"):
            TwoCameras(late_arm=True).run()

    def test_inconsistent_alignment_and_worker_fault_end_request(self):
        cameras = TwoCameras()
        cameras.pending[-1][1]["aligned"] = {"board-a1": 102, "board-b1": 718}
        with self.assertRaisesRegex(RuntimeError, "aligned"):
            cameras.run()
        self.assertEqual(cameras.commands, [])
        cameras = TwoCameras()
        cameras.pending.append(("node-b", {"event": "error", "message": "lost readiness"}))
        with self.assertRaisesRegex(RuntimeError, "node-b: lost readiness"):
            cameras.run()


if __name__ == "__main__":
    unittest.main()
