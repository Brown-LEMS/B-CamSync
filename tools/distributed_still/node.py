"""SSH worker that retains one nominated full-resolution B0267 frame on a Pi."""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import sys
import threading
import time
from types import SimpleNamespace


class LocalShot:
    """Serialize arming with frame callbacks and witness both on this Pi's boot clock."""

    def __init__(self, unit, clock, boot_now, events):
        self.unit, self.clock, self.boot_now, self.events = unit, clock, boot_now, events
        self.lock = threading.Lock()
        self.active = False
        self.latest = -1
        self.target = None

    def mapping(self):
        clock = self.clock()
        if not clock.valid:
            raise RuntimeError("Group clock mapping is invalid")
        return clock

    def start(self):
        with self.lock:
            self.active = True

    def arm(self, sequence, deadline_ns):
        with self.lock:
            if not self.active or self.target is not None or sequence <= self.latest:
                raise RuntimeError(f"Cannot nominate sequence {sequence} after {self.latest}")
            clock = self.mapping()
            self.target, self.deadline_ns = sequence, deadline_ns
            self.armed_boot_ns = self.boot_now()
            self.armed_ns = clock.map(self.armed_boot_ns)
            if self.armed_ns >= deadline_ns:
                raise RuntimeError("Shot deadline expired before local nomination")
            return dict(unit=self.unit, sequence=sequence, armed_ns=self.armed_ns,
                        armed_boot_ns=self.armed_boot_ns)

    def observe(self, sequence, sensor_ns, read_target):
        with self.lock:
            if not self.active:
                return
            try:
                clock = self.mapping()
                self.latest = sequence
                frame = dict(unit=self.unit, sequence=sequence, sensor_ns=sensor_ns,
                             mapped_ns=clock.map(sensor_ns), now_ns=clock.map(self.boot_now()),
                             offset_ns=clock.offset_ns, uncertainty_ns=clock.uncertainty_ns)
                self.events.put(("frame", frame))
                if self.target is None or sequence < self.target:
                    return
                if sequence != self.target:
                    raise RuntimeError(f"{self.unit} skipped nominated frame {self.target}")
                if sensor_ns <= self.armed_boot_ns or not self.armed_ns < frame["mapped_ns"] <= self.deadline_ns:
                    raise RuntimeError(f"{self.unit} exposed outside the nominated time window")
                exposure_us, image = read_target()
                frame = dict(frame, armed_ns=self.armed_ns, armed_boot_ns=self.armed_boot_ns,
                             exposure_us=exposure_us)
                self.events.put(("image", (frame, image)))
            except Exception as error:
                # The camera must keep submitting requests during session.stop() restoration.
                self.events.put(("error", error))
            self.active = False


def read_commands(events):
    with os.fdopen(os.dup(sys.stdin.fileno()), encoding="utf-8") as commands:
        try:
            for line in commands:
                command = json.loads(line)
                if not isinstance(command, dict):
                    raise ValueError("Expected a JSON command object")
                events.put(("command", command))
        except (OSError, ValueError) as error:
            events.put(("error", error))
        finally:
            events.put(("command", {"op": "stop"}))


def save_frame(path, image, imwrite):
    if image.shape != (800, 5120) or image.dtype.name != "uint8":
        raise RuntimeError("Expected a 5120 × 800 8-bit grayscale image")
    if not imwrite(str(path), image):
        raise RuntimeError(f"Could not encode {path.name}")
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                width=image.shape[1], height=image.shape[0])


def serve(args, emit):
    # The launcher supplies the Pi's repository root as the working directory.
    sys.path.append(str(Path.cwd() / "examples"))
    import cv2
    import libcamera
    import numpy as np
    from opencv_sync import Capture, SyncSession, boot_time_ns
    from two_nodes_sync import sync_config

    class StillCapture(Capture):
        output_size = (5120, 800)

        def handle_frame(self, np, board, observation, buffer, metadata):
            def read_target():
                return self.frame_exposure_us(metadata), self.copy_luma(np, board.stream, buffer)
            self.shot.observe(*observation[:2], read_target)

    group = sync_config(args.address_a, args.address_b, 1, 1)
    group.fps = args.fps
    group.validate()
    manager = libcamera.CameraManager.singleton()
    ids = sorted(c.id for c in manager.cameras)
    if args.camera_id is None and len(ids) != 1:
        raise ValueError(f"Expected one local camera, found {ids}. Specify a camera ID.")
    camera_id = args.camera_id if args.camera_id is not None else ids[0]
    local_units = [u for u in group.units if u.node_id == args.node]
    unit = local_units[0].id
    events = SimpleQueue()
    threading.Thread(target=read_commands, args=(events,), daemon=True).start()
    with ExitStack() as stack:
        capture = StillCapture([camera_id], SimpleNamespace(units=local_units, fps=group.fps),
                               stack, verbose=args.verbose, exposure_us=args.exposure_us)
        stack.callback(capture.close)
        session = SyncSession(group, args.node, capture.units)
        shot = capture.shot = LocalShot(unit, session.clock, boot_time_ns, events)
        stream = capture.cameras[0].stream
        if (stream.size.width, stream.size.height) != capture.output_size:
            raise RuntimeError(f"Camera changed the requested full-resolution size to {stream.size}")
        capture.start(np)
        session.start()
        stack.callback(session.stop)
        expires = time.monotonic() + group.startup_timeout_seconds
        ready = saved = False
        previous = None
        while True:
            try:
                kind, data = events.get(timeout=0.05)
            except Empty:
                kind, data = None, None
            if kind == "command" and data["op"] == "stop":
                return
            if kind == "error":
                raise RuntimeError(str(data)) from data
            if capture.error is not None:
                raise capture.error
            status = session.status()
            if status.state != previous:
                print(f"{args.node}: {status.state}", flush=True, file=sys.stderr)
                previous = status.state
            if not saved and (status.fault or (ready and not status.ready) or status.state == "stopped"):
                raise RuntimeError(f"Synchronization {status.state}: {status.fault or 'not ready'}")
            if not ready:
                if status.ready:
                    aligned = {u.unit_id: u.aligned_from_sequence for u in status.units}
                    clock = shot.mapping()
                    emit("ready", node=args.node, unit=unit, camera_id=camera_id,
                         aligned=aligned, now_ns=clock.map(boot_time_ns()))
                    shot.start()
                    ready = True
                elif time.monotonic() >= expires:
                    raise RuntimeError("Synchronization did not reach ready")
            if kind == "command":
                if not ready:
                    raise RuntimeError("Shot command arrived before synchronization readiness")
                if data["op"] == "request" and args.node == "node-a":
                    emit("requested", request_ns=shot.mapping().map(boot_time_ns()))
                elif data["op"] == "arm":
                    emit("armed", **shot.arm(data["sequence"], data["deadline_ns"]))
                else:
                    raise ValueError(f"Unknown worker command {data['op']!r}")
            elif kind == "frame":
                emit("frame", **data)
            elif kind == "image":
                frame, image = data
                details = save_frame(args.output, image, cv2.imwrite)
                if not session.status().ready:
                    raise RuntimeError("Synchronization lost before shot delivery")
                emit("saved", camera_id=camera_id, requested_exposure_us=capture.exposure_us,
                     **frame, **details)
                saved = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", choices=("node-a", "node-b"), required=True)
    parser.add_argument("--address-a", required=True)
    parser.add_argument("--address-b", required=True)
    parser.add_argument("--fps", type=int, required=True)
    parser.add_argument("--exposure-us", type=int, default=10_000)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--camera-id")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    # Both Python and native libraries write diagnostics through file descriptor 1.
    with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8") as protocol:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        def emit(event, **fields):
            print(json.dumps({"event": event, **fields}), file=protocol, flush=True)
        try:
            if not args.verbose and not os.environ.get("LIBCAMERA_LOG_FILE"):
                os.environ.setdefault("LIBCAMERA_LOG_LEVELS", "*:FATAL")
            serve(args, emit)
        except Exception as error:
            emit("error", message=str(error))
            return 1
        return 0


if __name__ == "__main__":
    sys.exit(main())
