"""Save one prospectively selected pair of B0267 board images on a single Pi 5."""

import argparse
from collections import deque
from contextlib import ExitStack
import json
import os
from pathlib import Path
from statistics import median
import tempfile
import threading

from opencv_sync import Capture, SyncSession, boot_time_ns, sync_config


UNITS = ("board-1", "board-2")
SECOND = 1_000_000_000
LEAD_NS = 2_000_000


class StillPair:
    """Use completed pairs to nominate one future exposure on each board."""

    def __init__(self, fps, aligned_sequences, wait_seconds):
        self.fps = fps
        self.period = SECOND // fps
        self.aligned = aligned_sequences
        self.wait_seconds = wait_seconds
        self.latest = {u: -1 for u in UNITS}
        self.pending = {u: deque(maxlen=fps) for u in UNITS}
        self.errors = deque(maxlen=3)
        self.previous = None
        self.request_ns = None
        self.targets = None
        self.committed_ns = None
        self.arrived = set()

    def request(self, now_ns):
        self.request_ns = now_ns
        self.deadline_ns = now_ns + self.wait_seconds * SECOND

    def observe(self, unit, sequence, sensor_ns, now_ns):
        """Return true only for the nominated frame, with valid exposure timing."""
        if self.targets is not None:
            target = self.targets[unit]
            if unit in self.arrived or sequence < target:
                return False
            if sequence != target:
                raise RuntimeError(f"{unit} skipped nominated frame {target}")
            if not self.committed_ns < sensor_ns <= self.deadline_ns:
                raise RuntimeError(f"{unit} exposed outside the nominated time window")
            self.arrived.add(unit)
            return True

        other = UNITS[1] if unit == UNITS[0] else UNITS[0]
        index = sequence - self.aligned[unit]
        self.latest[unit] = index
        peers = self.pending[other]
        while peers and peers[0][0] < index:
            peers.popleft()
        if not peers or peers[0][0] != index:
            if index > self.latest[other]:
                self.pending[unit].append((index, sensor_ns))
            return False
        _, peer_ns = peers.popleft()
        if self.previous != index - 1:
            self.errors.clear()
        self.previous = index
        self.errors.append(abs(sensor_ns - peer_ns))
        if self.request_ns is None or len(self.errors) < 3:
            return False
        if now_ns >= self.deadline_ns:
            raise RuntimeError("The shot deadline expired before a pair could be nominated")
        if self.wait_seconds == 5 and now_ns - self.request_ns < 2 * SECOND:
            quiet = median(self.errors) <= 14_000
        else:
            quiet = self.errors[-1] <= 15_000
        if not quiet and now_ns < self.deadline_ns - 3 * self.period - LEAD_NS:
            return False

        # Callbacks can arrive a frame or more after the actual exposure.
        ahead = max(1, (now_ns + LEAD_NS - min(sensor_ns, peer_ns)) // self.period + 1)
        target_index = max(index + ahead, max(self.latest.values()) + 1)
        self.targets = {u: self.aligned[u] + target_index for u in UNITS}
        self.reason = "low_phase" if quiet else "deadline"
        self.committed_ns = now_ns
        return False


class StillCapture(Capture):
    output_size = (5120, 800)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.shot = None
        self.shot_error = None
        self.pair_ready = threading.Event()

    def handle_frame(self, np, board, observation, buffer):
        with self.lock:
            shot = self.shot
            if shot is None or self.pair_ready.is_set():
                return
            unit = board.timing.unit_id
            sequence, sensor_ns = observation[:2]
            deciding = shot.targets is None
            try:
                retain = shot.observe(unit, sequence, sensor_ns, boot_time_ns())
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
                self.image_timing[unit] = (sequence, sensor_ns)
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
            sequence, sensor_ns = capture.image_timing[unit]
            filename = unit + ".png"
            image = capture.images[unit]
            if not cv2.imwrite(str(staging / filename), image):
                raise RuntimeError(f"Could not encode {filename}")
            frames.append(dict(unit=unit, camera_id=camera_id, sequence=sequence,
                               nominated_sequence=shot.targets[unit], aligned_from_sequence=shot.aligned[unit],
                               sensor_timestamp_ns=sensor_ns, filename=filename,
                               width=image.shape[1], height=image.shape[0]))
        a, b = (f["sensor_timestamp_ns"] for f in frames)
        metadata = dict(fps=shot.fps, wait_seconds=shot.wait_seconds,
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("camera_ids", nargs="*", help="Reference and follower camera IDs (auto-detected by default)")
    parser.add_argument("--list", action="store_true", help="List camera IDs and exit")
    parser.add_argument("--fps", type=int, default=40, help="Nominal frame rate (default 40)")
    parser.add_argument("--wait", type=int, choices=(1, 5), default=1, help="Shot exposure budget in seconds")
    parser.add_argument("--on-enter", action="store_true", help="Wait for Enter to request the shot after synchronization")
    parser.add_argument("--output", type=Path, default=Path("stills"), help="Parent directory for saved shots")
    parser.add_argument("-v", "--verbose", action="store_true", help="Show camera startup diagnostics")
    args = parser.parse_args()
    if args.fps <= 0 or len(args.camera_ids) not in (0, 2) or len(set(args.camera_ids)) != len(args.camera_ids):
        parser.error("provide a positive frame rate and either zero or two distinct camera IDs")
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
        capture = StillCapture(ids, config, stack, verbose=args.verbose)
        stack.callback(capture.close)
        capture.start(np)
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
            if args.on_enter:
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
    save_pair(args.output, capture, shot, ids)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, EOFError) as error:
        raise SystemExit(f"Still capture failed: {error}")
