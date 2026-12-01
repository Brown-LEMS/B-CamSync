"""Exercise prospective local nomination with independent boot and group clocks."""

import hashlib
from pathlib import Path
from queue import SimpleQueue
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "distributed_still"))
from node import LocalShot, save_frame


class LocalShotTests(unittest.TestCase):
    def setUp(self):
        self.offset = 5_000_000
        self.clock = SimpleNamespace(valid=True, offset_ns=self.offset, uncertainty_ns=2_000,
                                     map=lambda timestamp: timestamp + self.clock.offset_ns)
        self.events = SimpleQueue()
        self.now = Mock(return_value=200)
        self.shot = LocalShot("board-b1", lambda: self.clock, self.now, self.events)
        self.pixels = Mock(return_value=(847, b"retained"))
        self.deadline = self.offset + 250

    def test_retains_exact_future_target_on_its_local_clock(self):
        self.shot.observe(9, 100, self.pixels)
        self.assertTrue(self.events.empty())
        self.shot.start()
        self.shot.observe(10, 150, self.pixels)
        self.assertEqual(self.events.get()[0], "frame")
        with self.assertRaisesRegex(RuntimeError, "Cannot nominate"):
            self.shot.arm(10, self.deadline)
        witness = self.shot.arm(12, self.deadline)
        self.assertEqual((witness["armed_boot_ns"], witness["armed_ns"]), (200, self.offset + 200))
        self.shot.observe(11, 190, self.pixels)
        self.assertEqual(self.events.get()[0], "frame")
        self.pixels.assert_not_called()
        self.now.return_value = 270  # Buffer callback can arrive after the exposure deadline.
        self.shot.observe(12, 250, self.pixels)
        self.shot.observe(13, 275, self.pixels)
        _, frame = self.events.get()
        self.assertEqual((frame["sequence"], frame["mapped_ns"]), (12, self.deadline))
        self.assertEqual(frame["uncertainty_ns"], self.clock.uncertainty_ns)
        kind, (saved, pixels) = self.events.get()
        self.assertEqual((kind, pixels, saved["armed_ns"]), ("image", b"retained", self.offset + 200))
        self.assertEqual(saved["exposure_us"], 847)
        self.pixels.assert_called_once_with()
        self.assertTrue(self.events.empty())

    def test_rejects_already_exposed_target_despite_clock_mapping_update(self):
        self.shot.start()
        self.shot.arm(12, self.deadline)
        self.clock.offset_ns += 10  # The mapped timestamp alone would now be accepted.
        self.shot.observe(12, 199, self.pixels)
        self.assertEqual(self.events.get()[0], "frame")
        kind, error = self.events.get()
        self.assertEqual(kind, "error")
        self.assertIn("outside", str(error))
        self.pixels.assert_not_called()

    def test_rejects_missed_frame_late_exposure_and_invalid_mapping(self):
        for sequence, sensor, valid, message in ((13, 240, True, "skipped"),
                                                  (12, 251, True, "outside"),
                                                  (12, 240, False, "invalid")):
            with self.subTest(message=message):
                self.clock.valid = True
                shot = LocalShot("board-b1", lambda: self.clock, self.now, self.events)
                shot.start()
                shot.arm(12, self.deadline)
                self.clock.valid = valid
                shot.observe(sequence, sensor, self.pixels)
                if valid:
                    self.assertEqual(self.events.get()[0], "frame")
                kind, error = self.events.get()
                self.assertEqual(kind, "error")
                self.assertIn(message, str(error))
                self.pixels.assert_not_called()

    def test_saved_checksum_covers_the_encoded_file(self):
        image = SimpleNamespace(shape=(800, 5120), dtype=SimpleNamespace(name="uint8"))
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "local.png"
            def encode(path, received):
                self.assertIs(received, image)
                Path(path).write_bytes(b"encoded bytes")
                return True
            fields = save_frame(filename, image, encode)
            self.assertEqual(fields["sha256"], hashlib.sha256(b"encoded bytes").hexdigest())
            self.assertEqual((fields["width"], fields["height"]), (5120, 800))
            image.shape = (200, 1280)
            with self.assertRaisesRegex(RuntimeError, "5120"):
                save_frame(filename, image, encode)


if __name__ == "__main__":
    unittest.main()
