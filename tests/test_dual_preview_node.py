"""The Pi preview worker streams a labeled local frame and releases the camera on EOF."""

from contextlib import ExitStack
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "distributed_still"))
import preview_node


class PreviewNodeTests(unittest.TestCase):
    def test_stream_carries_same_frame_pixels_and_actual_exposure_until_stdin_closes(self):
        image = np.arange(200 * 1280, dtype=np.uint32).astype(np.uint8).reshape(200, 1280)
        camera = SimpleNamespace(id="test-camera")
        sdk = SimpleNamespace(CameraManager=SimpleNamespace(singleton=lambda: SimpleNamespace(cameras=[camera])),
                              controls=SimpleNamespace(ExposureTime="exposure"))
        cv2 = SimpleNamespace(putText=Mock(), FONT_HERSHEY_SIMPLEX=0, LINE_AA=16)
        opened, closed = [], []

        class Capture:
            def __init__(self, ids, config, stack, *, exposure_us, verbose):
                self.sdk, self.ready = sdk, threading.Event()
                self.error, self.lock = None, threading.Lock()
                opened.append((ids, config.fps, exposure_us, verbose))

            def start(self, np):
                self.handle_frame(np, SimpleNamespace(stream=None), (17, 987654321, 25000),
                                  image, {"exposure": 985})

            def copy_luma(self, np, stream, buffer):
                return buffer.copy()

            def frame_exposure_us(self, metadata):
                return metadata[self.sdk.controls.ExposureTime]

            def close(self):
                closed.append(True)

        with ExitStack() as stack:
            read_fd, write_fd = os.pipe()
            stdin = stack.enter_context(os.fdopen(read_fd, "rb"))
            writer = stack.enter_context(os.fdopen(write_fd, "wb"))

            class Transport(BytesIO):
                def flush(self):
                    super().flush()
                    writer.close()

            stream = Transport()
            modules = {"cv2": cv2, "libcamera": sdk, "opencv_sync": SimpleNamespace(Capture=Capture)}
            with patch.dict(sys.modules, modules), patch.object(sys, "stdin", stdin), patch.object(
                    preview_node.signal, "signal"):
                args = SimpleNamespace(label="node-a", fps=40, preview_fps=8,
                                       exposure_us=1000, camera_id=None, verbose=True)
                preview_node.serve(args, stream)

        stream.seek(0)
        header = json.loads(stream.readline())
        payload = stream.read(header.pop("length"))
        self.assertEqual(stream.read(), b"")
        self.assertEqual(header, dict(sequence=17, sensor_ns=987654321, exposure_us=985,
                                      width=1280, height=224))
        panel = np.frombuffer(zlib.decompress(payload), dtype=np.uint8).reshape(224, 1280)
        np.testing.assert_array_equal(panel[24:], image)
        label_area, caption = cv2.putText.call_args.args[:2]
        self.assertEqual(label_area.shape, (24, 1280))
        self.assertIn("node-a", caption)
        self.assertIn("985 us", caption)
        self.assertEqual(opened, [(["test-camera"], 40, 1000, True)])
        self.assertEqual(closed, [True])

    def test_changed_geometry_is_rejected_before_publishing(self):
        stream = BytesIO()
        with self.assertRaisesRegex(RuntimeError, "1280 x 200"):
            preview_node.send_frame(stream, None, np, "node-b", (2, 30, 900, np.zeros((2, 4))))
        self.assertEqual(stream.getvalue(), b"")

    def test_ssh_disconnect_interrupts_camera_startup(self):
        camera = SimpleNamespace(id="test-camera")
        sdk = SimpleNamespace(CameraManager=SimpleNamespace(singleton=lambda: SimpleNamespace(cameras=[camera])))
        closed = threading.Event()
        with ExitStack() as stack:
            read_fd, write_fd = os.pipe()
            stdin = stack.enter_context(os.fdopen(read_fd, "rb"))
            writer = stack.enter_context(os.fdopen(write_fd, "wb"))

            class WaitingCapture:
                def __init__(self, *args, **kwargs):
                    self.ready = threading.Event()

                def start(self, np):
                    writer.close()
                    if not self.ready.wait(1):
                        raise AssertionError("Startup was not interrupted by EOF")

                def close(self):
                    closed.set()

            modules = {"cv2": Mock(), "libcamera": sdk, "opencv_sync": SimpleNamespace(Capture=WaitingCapture)}
            output = BytesIO()
            with patch.dict(sys.modules, modules), patch.object(sys, "stdin", stdin), patch.object(
                    preview_node.signal, "signal"):
                args = SimpleNamespace(label="node-b", fps=40, preview_fps=8,
                                       exposure_us=1000, camera_id=None, verbose=False)
                preview_node.serve(args, output)
        self.assertTrue(closed.is_set())
        self.assertEqual(output.getvalue(), b"")


if __name__ == "__main__":
    unittest.main()
