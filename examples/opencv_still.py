"""Save one prospectively selected pair of B0267 board images on a single Pi 5."""

import argparse
from collections.abc import Callable
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
import threading
import time

from opencv_sync import Capture, SyncSession, boot_time_ns, sync_config
from still_exposure import LINE_TOLERANCE_US, SHUTTER_ATTEMPTS, probe_exposure_us, response_passes, view_luma
from still_pair import LEAD_NS, SECOND, UNITS, StillPair, add_shutter_argument


STAGE_FRAMES = 7


class ShutterResponseError(RuntimeError):
    """The camera stream did not demonstrate the requested manual shutter response."""


class StillCapture(Capture):
    output_size = (5120, 800)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.shot = None
        self.shot_error = None
        self.pair_ready = threading.Event()
        self.probe_control_us = None
        self.probe_samples = None
        self.stage_ready = threading.Event()
        self.shutter_check = {}

    def queue(self, board, request):
        exposure = self.probe_control_us
        if exposure is not None:
            request.set_control(self.sdk.controls.ExposureTime, exposure)
        super().queue(board, request)

    def measure_stage(self, np, exposure_us):
        # Allow the queued requests and sensor controls to drain before measuring pixels.
        board = self.cameras[0]
        period_ns = board.timing.baseline_us * 1000
        settle_ns = (len(board.buffers) + 4) * period_ns
        with self.lock:
            self.stage_ready.clear()
            self.probe_control_us = exposure_us
            self.probe_after_ns = boot_time_ns() + settle_ns
            samples = self.probe_samples = {unit: [] for unit in self.units}
        deadline = time.monotonic() + (settle_ns + 2 * STAGE_FRAMES * period_ns) / SECOND + 2
        while not self.stage_ready.wait(0.1):
            if self.error is not None:
                raise self.error
            if time.monotonic() >= deadline:
                raise ShutterResponseError(f"Timed out collecting settled frames at {exposure_us} us")
        with self.lock:
            self.probe_samples = None
        return {unit: (rows[0][0], np.median([luma for _, luma in rows], axis=0).tolist())
                for unit, rows in samples.items()}

    def verify_shutter(self, np):
        limits = [b.camera.controls[self.sdk.controls.ExposureTime] for b in self.cameras]
        probe = probe_exposure_us(self.exposure_us, max(limit.min for limit in limits),
                                  min(self.cameras[0].timing.baseline_us, *(limit.max for limit in limits)))
        print(f"Checking shutter response: {self.exposure_us} -> {probe} -> {self.exposure_us} us", flush=True)
        before = self.measure_stage(np, self.exposure_us)
        stepped = self.measure_stage(np, probe)
        restored = self.measure_stage(np, self.exposure_us)
        self.probe_control_us = None
        failed = []
        for unit in self.units:
            first_us, first_y = before[unit]
            step_us, step_y = stepped[unit]
            last_us, last_y = restored[unit]
            if (first_us != last_us or (step_us - first_us) * (probe - self.exposure_us) <= 0
                    or not response_passes(self.exposure_us, probe, first_y, step_y, last_y)):
                failed.append(unit)
                print(f"{unit}: reported shutter (us) {first_us} -> {step_us} -> {last_us}; "
                      f"view luma {np.round(first_y, 1)} -> {np.round(step_y, 1)} -> {np.round(last_y, 1)}",
                      flush=True)
            self.shutter_check[unit] = dict(requested_us=self.exposure_us, probe_us=probe,
                                            before_exposure_us=first_us, probe_exposure_us=step_us,
                                            restored_exposure_us=last_us, before_luma=first_y,
                                            probe_luma=step_y, restored_luma=last_y)
        if failed:
            raise ShutterResponseError(f"{', '.join(failed)}: could not verify a reversible shutter response "
                                       "in all four views; keep the scene steady and visibly lit")

    def handle_frame(self, np, board, observation, buffer, metadata):
        with self.lock:
            unit = board.timing.unit_id
            if self.probe_samples is not None:
                rows = self.probe_samples[unit]
                if observation[1] >= self.probe_after_ns and len(rows) < STAGE_FRAMES:
                    actual = self.frame_exposure_us(metadata)
                    if rows and rows[-1][0] != actual:
                        rows.clear()
                    if abs(actual - self.probe_control_us) <= LINE_TOLERANCE_US:
                        image = self.copy_luma(np, board.stream, buffer)
                        rows.append((actual, view_luma(np, image)))
                    if all(len(stage) == STAGE_FRAMES for stage in self.probe_samples.values()):
                        self.stage_ready.set()
                return
            shot = self.shot
            if shot is None or self.pair_ready.is_set():
                return
            sequence, sensor_ns = observation[:2]
            deciding = shot.targets is None
            try:
                retain = shot.observe(unit, sequence, sensor_ns, boot_time_ns())
                if retain:
                    exposure_us = self.frame_exposure_us(metadata)
                    if exposure_us != self.shutter_check[unit]["restored_exposure_us"]:
                        raise RuntimeError(f"{unit}: nominated exposure {exposure_us} us differs from verified shutter")
            except RuntimeError as error:
                # Keep servicing camera requests while the session restores its controls.
                self.shot_error = error
                self.pair_ready.set()
                return
            if deciding and shot.targets is not None:
                # Witness publication after both sequence numbers have been assigned.
                shot.committed_ns = boot_time_ns()
            if retain:
                self.images[unit] = self.copy_luma(np, board.stream, buffer)
                self.image_timing[unit] = (sequence, sensor_ns, exposure_us)
                if len(self.images) == 2:
                    self.pair_ready.set()


def save_pair(output, capture, shot, camera_ids):
    """Publish both lossless grayscale images and their timing metadata together."""
    import cv2

    output.mkdir(parents=True, exist_ok=True)
    frames = []
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        staging = Path(tmp) / "pair"
        staging.mkdir()
        for unit, camera_id in zip(UNITS, camera_ids):
            sequence, sensor_ns, exposure_us = capture.image_timing[unit]
            filename = unit + ".png"
            image = capture.images[unit]
            if not cv2.imwrite(str(staging / filename), image):
                raise RuntimeError(f"Could not encode {filename}")
            frames.append(dict(unit=unit, camera_id=camera_id, sequence=sequence,
                               nominated_sequence=shot.targets[unit], aligned_from_sequence=shot.aligned[unit],
                               sensor_timestamp_ns=sensor_ns, filename=filename,
                               requested_exposure_us=capture.exposure_us, exposure_us=exposure_us,
                               shutter_check=capture.shutter_check[unit],
                               width=image.shape[1], height=image.shape[0]))
        a, b = (f["sensor_timestamp_ns"] for f in frames)
        metadata = dict(fps=shot.fps, wait_seconds=shot.wait_seconds,
                        requested_exposure_us=capture.exposure_us,
                        request_ns=shot.request_ns, committed_ns=shot.committed_ns,
                        deadline_ns=shot.deadline_ns, reason=shot.reason, frames=frames,
                        timestamp_difference_us=abs(b - a) / 1000,
                        wait_ms=(max(a, b) - shot.request_ns) / 1e6)
        (staging / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
        destination = output / f"shot-{shot.request_ns}-{Path(tmp).name}"
        staging.rename(destination)
    print(f"Saved {destination}  |  timestamp difference {metadata['timestamp_difference_us']:.1f} µs"
          f"  |  request to exposure {metadata['wait_ms']:.1f} ms", flush=True)
    return destination


def check_ready(session, capture):
    if capture.error is not None:
        raise capture.error
    status = session.status()
    if not status.ready:
        raise RuntimeError(f"Synchronization {status.state}: {status.fault or 'not ready'}")
    return status


def open_verified_capture(ids, config, stack, np, *, verbose, exposure_us):
    for attempt in range(1, SHUTTER_ATTEMPTS + 1):
        with ExitStack() as trial:
            capture = StillCapture(ids, config, trial, verbose=verbose, exposure_us=exposure_us)
            trial.callback(capture.close)
            capture.start(np)
            try:
                capture.verify_shutter(np)
            except ShutterResponseError as error:
                print(f"Shutter check {attempt}/{SHUTTER_ATTEMPTS} failed: {error}", flush=True)
                if attempt == SHUTTER_ATTEMPTS:
                    raise
                print("Reopening both cameras before synchronization...", flush=True)
            else:
                for report in capture.shutter_check.values():
                    report["attempt"] = attempt
                stack.enter_context(trial.pop_all())
                print(f"Shutter verified on both boards (attempt {attempt})", flush=True)
                return capture
        del capture  # Drop the old libcamera buffers before acquiring a fresh pair.


def main(argv=None, *, request_on_ready: Callable[[], None] | None = None) -> Path | None:
    """Return the saved pair's directory; a request callback may wait once both boards are ready."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("camera_ids", nargs="*", help="Reference and follower camera IDs (auto-detected by default)")
    parser.add_argument("--list", action="store_true", help="List camera IDs and exit")
    parser.add_argument("--fps", type=int, default=40, help="Nominal frame rate (default 40)")
    add_shutter_argument(parser)
    parser.add_argument("--wait", type=int, choices=(1, 5), default=1, help="Shot exposure budget in seconds")
    parser.add_argument("--on-enter", action="store_true", help="Wait for Enter to request the shot after synchronization")
    parser.add_argument("--output", type=Path, default=Path("stills"), help="Parent directory for saved shots")
    parser.add_argument("-v", "--verbose", action="store_true", help="Show camera startup diagnostics")
    args = parser.parse_args(argv)
    if args.fps <= 0 or len(args.camera_ids) not in (0, 2) or len(set(args.camera_ids)) != len(args.camera_ids):
        parser.error("provide a positive frame rate and either zero or two distinct camera IDs")
    if args.exposure_us > 1_000_000 // args.fps:
        parser.error("--shutter must fit within the requested frame period")
    if not args.verbose and not os.environ.get("LIBCAMERA_LOG_FILE"):
        os.environ.setdefault("LIBCAMERA_LOG_LEVELS", "*:FATAL")
    ids = args.camera_ids
    if args.list or not ids:
        import libcamera
        ids = sorted(camera.id for camera in libcamera.CameraManager.singleton().cameras)
        if args.list:
            for camera_id in ids:
                print(camera_id)
            return
        if len(ids) < 2:
            parser.error(f"two cameras are required; found {len(ids)}")
        ids = ids[:2]
    import cv2  # Load codecs before camera startup.
    import numpy as np

    print(f"Reference: {ids[0]}\nFollower: {ids[1]}", flush=True)
    config = sync_config()
    config.fps = args.fps
    config.validate()
    with ExitStack() as stack:
        capture = open_verified_capture(ids, config, stack, np, verbose=args.verbose, exposure_us=args.exposure_us)
        session = SyncSession(config, config.nodes[0].id, capture.units)
        try:
            print("Waiting for synchronization readiness...", flush=True)
            session.start()
            if not session.wait_ready(config.startup_timeout_seconds):
                raise RuntimeError("Synchronization did not reach ready")
            status = check_ready(session, capture)
            aligned = {u.unit_id: u.aligned_from_sequence for u in status.units}
            shot = StillPair(args.fps, aligned, args.wait)
            with capture.lock:
                capture.shot = shot
            if request_on_ready is not None:
                request_on_ready()
            elif args.on_enter:
                input("Ready. Press Enter to take one synchronized shot. ")
            check_ready(session, capture)
            print(f"Requesting a frame pair within {args.wait} s...", flush=True)
            with capture.lock:
                shot.request(boot_time_ns())
            # The deadline applies to exposure. Allow two more seconds for buffer delivery.
            while not capture.pair_ready.wait(0.05):
                check_ready(session, capture)
                if boot_time_ns() >= shot.deadline_ns + 2 * SECOND:
                    raise RuntimeError("The nominated frame pair was not delivered in time")
            if capture.shot_error is not None:
                raise capture.shot_error
            check_ready(session, capture)
        finally:
            # Keep the capture thread alive for the controller's baseline restoration.
            session.stop()
    return save_pair(args.output, capture, shot, ids)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, EOFError) as error:
        raise SystemExit(f"Still capture failed: {error}")
