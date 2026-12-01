"""Verify the reversible shutter response required before single-Pi still capture."""

from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))
from still_exposure import probe_exposure_us, response_passes, view_luma


class StillExposureTests(unittest.TestCase):
    def test_probe_uses_the_larger_available_exposure_ratio(self):
        for requested, minimum, maximum, expected in (
            (1000, 25, 25_000, 10_000), (10_000, 25, 25_000, 1000),
            (73, 70, 500, 500), (24_000, 9000, 25_000, 9000),
            (500, 250, 600, 250),
        ):
            with self.subTest(requested=requested):
                self.assertEqual(probe_exposure_us(requested, minimum, maximum), expected)
        with self.assertRaisesRegex(ValueError, "twofold"):
            probe_exposure_us(1000, 900, 1100)
        with self.assertRaisesRegex(ValueError, "outside"):
            probe_exposure_us(2000, 100, 1500)

    def test_means_remain_in_view_order_at_arbitrary_view_width(self):
        image = np.concatenate([np.full((13, 19), v, dtype=np.uint8) for v in (17, 0, 255, 82)], axis=1)
        self.assertEqual(view_luma(np, image), (17, 0, 255, 82))
        with self.assertRaisesRegex(ValueError, "four equal-width"):
            view_luma(np, image[:, 1:])

    def test_both_requested_windows_must_respond_in_all_four_views(self):
        short, long = (14, 35, 13, 12), (88, 175, 81, 83)
        self.assertTrue(response_passes(1000, 10_000, short, long, short))
        self.assertTrue(response_passes(10_000, 1000, long, short, long))
        self.assertFalse(response_passes(1000, 10_000, short, long, long))
        self.assertFalse(response_passes(1000, 10_000, short, long, (65, 120, 58, 58)))
        self.assertFalse(response_passes(10_000, 1000, short, long, short))
        self.assertFalse(response_passes(1000, 10_000, short, short, short))
        self.assertFalse(response_passes(1000, 10_000, short, (14, 175, 81, 83), short))

    def test_both_absolute_and_proportional_luma_contrast_are_required(self):
        def passes(dim, bright):
            return response_passes(1000, 10_000, [dim] * 4, [bright] * 4, [dim] * 4)

        self.assertFalse(passes(2, 5))
        self.assertTrue(passes(2, 6))
        self.assertFalse(passes(244, 255))
        self.assertTrue(passes(200, 220))


if __name__ == "__main__":
    unittest.main()
