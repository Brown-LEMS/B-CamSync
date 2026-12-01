"""Exercise prospective frame selection with independent camera sequence counters."""

from pathlib import Path
from contextlib import redirect_stderr
import io
import json
import os
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))
from opencv_still import StillCapture, StillPair, main, save_pair


class StillRequestTests(unittest.TestCase):
    def setUp(self):
        self.capture = Mock(lock=threading.Lock(), error=None, shot_error=None)
        self.session = Mock()
        units = [SimpleNamespace(unit_id=unit, aligned_from_sequence=seq)
                 for unit, seq in (("board-1", 101), ("board-2", 914))]
        self.session.status.return_value = SimpleNamespace(ready=True, units=units)
        self.capture.pair_ready.wait.return_value = True
        config = Mock(nodes=[SimpleNamespace(id="pi5")])
        self.enterContext(patch.dict(os.environ))
        self.enterContext(patch.dict(sys.modules, {"cv2": Mock()}))
        self.enterContext(patch("opencv_still.sync_config", return_value=config))
        self.enterContext(patch("opencv_still.SyncSession", return_value=self.session))
        self.enterContext(patch("opencv_still.StillCapture", return_value=self.capture))
        self.clock = self.enterContext(patch("opencv_still.boot_time_ns", return_value=1234))
        self.save = self.enterContext(patch("opencv_still.save_pair", return_value=Path("stills/shot-1234")))

    def test_remote_request_starts_budget_after_ready_and_returns_published_pair(self):
        def receive_request():
            self.session.wait_ready.assert_called_once()
            self.assertEqual(self.capture.shot.aligned, {"board-1": 101, "board-2": 914})
            self.assertIsNone(self.capture.shot.request_ns)
            self.clock.assert_not_called()

        result = main(["reference", "follower", "--shutter", "1/1000"], request_on_ready=receive_request)
        self.assertEqual(result, Path("stills/shot-1234"))
        self.assertEqual(self.capture.shot.request_ns, 1234)
        self.save.assert_called_once_with(Path("stills"), self.capture, self.capture.shot, ["reference", "follower"])

    def test_eof_before_request_stops_session_and_closes_cameras_without_saving(self):
        with self.assertRaises(EOFError):
            main(["reference", "follower"], request_on_ready=Mock(side_effect=EOFError))
        self.session.stop.assert_called_once()
        self.capture.close.assert_called_once()
        self.clock.assert_not_called()
        self.save.assert_not_called()


class StillPairTests(unittest.TestCase):
    period = 25_000_000
    epoch = 4_000_000_000
    first = {"board-1": 101, "board-2": 914}

    def setUp(self):
        self.shot = StillPair(40, self.first, 1)
        for frame in range(5):
            self.deliver(frame, 30_000)
        self.requested = self.epoch + 4 * self.period + 8_000_000
        self.shot.request(self.requested)

    def deliver(self, frame, skew):
        start = self.epoch + frame * self.period
        keep = []
        for unit, offset in (("board-2", skew), ("board-1", 0)):
            sensor = start + offset
            now = start + (3_000_000 if unit == "board-2" else 4_000_000)
            if self.shot.observe(unit, self.first[unit] + frame, sensor, now):
                keep.append(unit)
        return keep

    def nominate(self):
        for frame in range(5, 10):
            self.assertFalse(self.deliver(frame, 30_000))
            self.assertIsNone(self.shot.targets)
        for frame in range(10, 15):
            self.assertFalse(self.deliver(frame, 14_000))
            if self.shot.targets is not None:
                break
        self.assertIsNotNone(self.shot.targets)
        target = self.shot.targets["board-1"] - self.first["board-1"]
        self.assertEqual(self.shot.targets["board-2"], self.first["board-2"] + target)
        self.assertGreater(target, frame)
        self.assertGreater(self.epoch + target * self.period, self.shot.committed_ns)
        return target

    def test_keep_only_nominated_frames_even_when_later_reference_arrives_before_peer(self):
        frame = self.nominate()
        start = self.epoch + frame * self.period
        ref, peer = self.shot.targets["board-1"], self.shot.targets["board-2"]
        self.assertTrue(self.shot.observe("board-1", ref, start, start + 4_000_000))
        self.assertFalse(self.shot.observe("board-1", ref + 1, start + self.period,
                                          start + self.period + 4_000_000))
        self.assertTrue(self.shot.observe("board-2", peer, start + 19_000,
                                         start + self.period + 5_000_000))

    def test_skipped_target_rejected(self):
        frame = self.nominate()
        later = self.epoch + (frame + 1) * self.period
        with self.assertRaises(RuntimeError):
            self.shot.observe("board-1", self.shot.targets["board-1"] + 1, later, later + 4_000_000)

    def test_target_already_exposed_at_commitment_rejected(self):
        self.nominate()
        sensor = self.shot.committed_ns
        with self.assertRaises(RuntimeError):
            self.shot.observe("board-1", self.shot.targets["board-1"], sensor, sensor + 4_000_000)

    def test_over_budget_exposure_rejected_even_with_correct_sequence(self):
        self.nominate()
        late = self.requested + 1_000_000_001
        with self.assertRaises(RuntimeError):
            self.shot.observe("board-1", self.shot.targets["board-1"], late, late + 4_000_000)

    def test_deadline_nomination_stays_prospective_when_phase_remains_high(self):
        for frame in range(5, 45):
            if self.shot.targets is not None:
                break
            self.assertFalse(self.deliver(frame, 30_000))
        self.assertIsNotNone(self.shot.targets)
        target = self.shot.targets["board-1"] - self.first["board-1"]
        start = self.epoch + target * self.period
        self.assertGreater(start, self.shot.committed_ns)
        self.assertLessEqual(start + 30_000, self.requested + 1_000_000_000)
        self.assertEqual(self.deliver(target, 30_000), ["board-2", "board-1"])

    def test_five_second_policy_uses_recent_quiet_band(self):
        self.shot = StillPair(40, self.first, 5)
        for frame in range(5):
            self.deliver(frame, 30_000)
        self.shot.request(self.requested)
        for frame, skew in ((5, 14_000), (6, 24_000)):
            self.deliver(frame, skew)
            self.assertIsNone(self.shot.targets)
        self.deliver(7, 14_000)
        self.assertEqual(self.shot.targets["board-1"], self.first["board-1"] + 8)

    def test_shot_failure_wakes_waiter_without_interrupting_later_capture_callbacks(self):
        frame = self.nominate()
        capture = StillCapture.__new__(StillCapture)
        capture.shot, capture.images, capture.shot_error = self.shot, {}, None
        capture.lock, capture.pair_ready = threading.Lock(), threading.Event()
        board = SimpleNamespace(timing=SimpleNamespace(unit_id="board-1"))
        for later in (frame + 1, frame + 2):
            sensor = self.epoch + later * self.period
            capture.handle_frame(np, board, (self.first["board-1"] + later, sensor, 25_000, None), None, {})
        self.assertTrue(capture.pair_ready.is_set())
        self.assertIsInstance(capture.shot_error, RuntimeError)
        self.assertFalse(capture.images)

    def test_selected_frame_without_reported_exposure_rejects_shot(self):
        frame = self.nominate()
        capture = StillCapture.__new__(StillCapture)
        capture.shot, capture.images, capture.shot_error = self.shot, {}, None
        capture.lock, capture.pair_ready = threading.Lock(), threading.Event()
        capture.sdk = SimpleNamespace(controls=SimpleNamespace(ExposureTime="ExposureTime"))
        board = SimpleNamespace(timing=SimpleNamespace(unit_id="board-1"))
        sensor = self.epoch + frame * self.period
        capture.handle_frame(np, board, (self.shot.targets["board-1"], sensor, 25_000, None), None, {})
        self.assertTrue(capture.pair_ready.is_set())
        self.assertRegex(str(capture.shot_error), "ExposureTime")
        self.assertFalse(capture.images)

    def test_cli_rejects_shutter_longer_than_frame_period(self):
        message = io.StringIO()
        with patch.object(sys, "argv", ["opencv_still", "--fps", "40", "--shutter", "1/20"]), redirect_stderr(message):
            with self.assertRaises(SystemExit) as error:
                main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn("requested frame period", message.getvalue())

    def test_nominated_pixels_survive_buffer_reuse_and_save_failure(self):
        target = self.nominate()
        capture = StillCapture.__new__(StillCapture)
        capture.shot, capture.images, capture.image_timing = self.shot, {}, {}
        capture.lock, capture.pair_ready = threading.Lock(), threading.Event()
        capture.exposure_us = 500
        capture.sdk = SimpleNamespace(controls=SimpleNamespace(ExposureTime="ExposureTime"))
        stream = SimpleNamespace(stride=4, size=SimpleNamespace(width=2, height=1))
        start = self.epoch + target * self.period
        with tempfile.TemporaryFile() as sdk_memory:
            plane = SimpleNamespace(fd=sdk_memory.fileno(), offset=3)
            buffer = SimpleNamespace(planes=[plane])
            for i, unit in enumerate(self.first):
                sdk_memory.seek(0)
                sdk_memory.write(bytes([0, 0, 0, i + 1, i + 2, 99, 99]))
                sdk_memory.flush()
                board = SimpleNamespace(stream=stream, timing=SimpleNamespace(unit_id=unit))
                seq, sensor = self.shot.targets[unit], start + i * 14_000
                with patch("opencv_still.boot_time_ns", return_value=sensor + 4_000_000):
                    capture.handle_frame(np, board, (seq, sensor, 25_000, None), buffer,
                                         {"ExposureTime": 492 + i})
                self.assertEqual(capture.pair_ready.is_set(), i == 1)
                self.assertEqual(capture.image_timing[unit], (seq, sensor, 492 + i))
            sdk_memory.seek(0)
            sdk_memory.write(bytes(7))
            sdk_memory.flush()
        np.testing.assert_array_equal(capture.images["board-1"], [[1, 2]])
        np.testing.assert_array_equal(capture.images["board-2"], [[2, 3]])

        def write_pixels(name, image):
            Path(name).write_bytes(image.tobytes())
            return True

        sdk = SimpleNamespace(imwrite=Mock(side_effect=write_pixels))
        ids = ["ref-cam", "peer-cam"]
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"cv2": sdk}):
            parent = Path(temp)
            published = save_pair(parent, capture, self.shot, ids)
            self.assertEqual((published / "board-1.png").read_bytes(), bytes([1, 2]))
            self.assertEqual((published / "board-2.png").read_bytes(), bytes([2, 3]))
            metadata = json.loads((published / "metadata.json").read_text())
            self.assertEqual(metadata["timestamp_difference_us"], 14.0)
            self.assertEqual(metadata["requested_exposure_us"], 500)
            self.assertEqual((metadata["fps"], metadata["wait_seconds"]), (40, 1))
            self.assertEqual(metadata["committed_ns"], self.shot.committed_ns)
            self.assertEqual(metadata["wait_ms"], (start + 14_000 - self.requested) / 1e6)
            for record, (unit, seq), camera_id in zip(metadata["frames"], self.shot.targets.items(), ids, strict=True):
                self.assertEqual((record["unit"], record["camera_id"], record["sequence"]), (unit, camera_id, seq))
                self.assertEqual((record["nominated_sequence"], record["aligned_from_sequence"]), (seq, self.first[unit]))
                self.assertEqual(record["sensor_timestamp_ns"], capture.image_timing[unit][1])
                self.assertEqual((record["requested_exposure_us"], record["exposure_us"]),
                                 (500, capture.image_timing[unit][2]))
                self.assertEqual((record["width"], record["height"]), (2, 1))
            # The second encode fails after the first file was already written.
            failed = parent / "failed"
            failed.mkdir()
            sdk.imwrite.side_effect = lambda name, image: (write_pixels(name, image)
                                                          if Path(name).name == "board-1.png" else False)
            with self.assertRaises((RuntimeError, OSError)):
                save_pair(failed, capture, self.shot, ids)
            self.assertEqual(list(failed.iterdir()), [])
            self.assertEqual(sdk.imwrite.call_count, 4)


if __name__ == "__main__":
    unittest.main()
