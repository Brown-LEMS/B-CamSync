"""Stream one Pi's live grayscale view and per-frame exposure metadata over SSH."""

import argparse
from contextlib import ExitStack
import json
import os
import signal
import sys
import threading
from types import SimpleNamespace
import zlib


def send_frame(output, cv2, np, label, frame):
    sequence, sensor_ns, exposure_us, image = frame
    if image.shape != (200, 1280):
        raise RuntimeError(f"Expected a 1280 x 200 camera preview, got {image.shape}")
    panel = np.empty((224, 1280), dtype=np.uint8)
    panel[:24] = 24
    panel[24:] = image
    caption = f"{label}    frame {sequence}    exposure {exposure_us} us"
    cv2.putText(panel[:24], caption, (8, 17), cv2.FONT_HERSHEY_SIMPLEX,
                0.5, 245, 1, cv2.LINE_AA)
    payload = zlib.compress(panel, level=1)
    header = dict(sequence=sequence, sensor_ns=sensor_ns, exposure_us=exposure_us,
                  width=panel.shape[1], height=panel.shape[0], length=len(payload))
    output.write(json.dumps(header, separators=(",", ":")).encode("ascii") + b"\n")
    output.write(payload)
    output.flush()


def serve(args, output):
    import cv2
    import libcamera
    import numpy as np
    from opencv_sync import Capture

    class PreviewCapture(Capture):
        latest = None

        def handle_frame(self, np, board, observation, buffer, metadata):
            sequence, sensor_ns = observation[:2]
            exposure_us = self.frame_exposure_us(metadata)
            image = self.copy_luma(np, board.stream, buffer)
            with self.lock:
                self.latest = (sequence, sensor_ns, exposure_us, image)

    manager = libcamera.CameraManager.singleton()
    ids = sorted(camera.id for camera in manager.cameras)
    if args.camera_id is None and len(ids) != 1:
        raise ValueError(f"Expected one local camera, found {ids}. Specify a camera ID.")
    camera_id = args.camera_id if args.camera_id is not None else ids[0]
    config = SimpleNamespace(units=[SimpleNamespace(id="preview")], fps=args.fps)
    with ExitStack() as stack:
        capture = PreviewCapture([camera_id], config, stack, exposure_us=args.exposure_us,
                                 verbose=args.verbose)
        stack.callback(capture.close)
        stopped = threading.Event()

        def stop():
            stopped.set()
            # Wake startup as well as the streaming loop when SSH closes.
            capture.ready.set()

        def watch_stdin():
            os.read(sys.stdin.fileno(), 1)
            stop()

        signal.signal(signal.SIGTERM, lambda *_: stop())
        threading.Thread(target=watch_stdin, daemon=True).start()
        print(f"{args.label}: starting {camera_id} at {args.fps} fps, "
              f"requested exposure {args.exposure_us} us", file=sys.stderr, flush=True)
        if stopped.is_set():
            return
        capture.start(np)
        previous = None
        while not stopped.is_set():
            if capture.error is not None:
                raise capture.error
            with capture.lock:
                frame = capture.latest
            if frame is not None and frame[0] != previous:
                send_frame(output, cv2, np, args.label, frame)
                previous = frame[0]
            stopped.wait(1 / args.preview_fps)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True)
    parser.add_argument("--camera-id")
    parser.add_argument("--fps", type=int, default=40)
    parser.add_argument("--preview-fps", type=int, default=8)
    parser.add_argument("--exposure-us", type=int, required=True)
    parser.add_argument("-v", "--verbose", action="store_true", help="Show detailed camera diagnostics")
    args = parser.parse_args()
    if not 1 <= args.preview_fps <= args.fps:
        parser.error("preview fps must be positive and at most the sensor fps")
    if not 1 <= args.exposure_us <= 1_000_000 // args.fps:
        parser.error("exposure must be positive and fit in one sensor period")
    # Keep SDK and camera startup messages off the binary SSH channel.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        try:
            if not args.verbose and not os.environ.get("LIBCAMERA_LOG_FILE"):
                os.environ.setdefault("LIBCAMERA_LOG_LEVELS", "*:FATAL")
            serve(args, output)
        except BrokenPipeError:
            return 0
        except (OSError, RuntimeError, ValueError) as error:
            print(f"Preview failed: {error}", file=sys.stderr, flush=True)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
