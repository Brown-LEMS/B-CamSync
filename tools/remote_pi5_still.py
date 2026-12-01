#!/usr/bin/env python3
"""Take one synchronized still with two B0267 boards on the same Raspberry Pi 5."""

import argparse
from contextlib import suppress
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from uuid import uuid4

from distributed_still import pi5_node
from distributed_still.remote import EXAMPLES, SSH, add_shutter_argument, verify_still_image
from still_exposure import LINE_TOLERANCE_US, SHUTTER_ATTEMPTS, response_passes
from still_pair import UNITS


IRQ_HELPER = Path(pi5_node.__file__).with_name("pi5_irq.py")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", nargs="?", default="bapd8@192.168.0.106", help="Pi 5 SSH target (default %(default)s)")
    parser.add_argument("--remote-dir", default="B-CamSync", help="Pi checkout relative to SSH home or absolute")
    parser.add_argument("--remote-python", default=".venv/bin/python", help="Python in the Pi camera environment")
    parser.add_argument("--camera-id-a", help="reference camera ID (board-1)")
    parser.add_argument("--camera-id-b", help="follower camera ID (board-2)")
    parser.add_argument("--fps", type=int, default=40, help="sensor frame rate (default 40)")
    parser.add_argument("--split-csi-irqs", action="store_true",
                        help="route the two Pi 5 CSI interrupts to CPUs 2 and 3 for this capture")
    add_shutter_argument(parser)
    parser.add_argument("--wait", type=int, choices=(1, 5), default=1, help="maximum request-to-exposure time in seconds")
    parser.add_argument("--on-enter", action="store_true", help="wait for workstation Enter after synchronization")
    parser.add_argument("--output", type=Path, default=Path("stills"), help="local parent directory for shot pairs")
    parser.add_argument("-v", "--verbose", action="store_true", help="show detailed Pi camera diagnostics")
    args = parser.parse_args(argv)
    if not args.host or args.host.startswith("-") or any(c in args.host for c in "\0\r\n"):
        parser.error("invalid SSH host")
    if args.fps <= 0 or args.exposure_us * args.fps > 1_000_000:
        parser.error("use a positive --fps and a --shutter that fits within one frame")
    ids = (args.camera_id_a, args.camera_id_b)
    if any(ids) and (not all(ids) or ids[0] == ids[1]):
        parser.error("provide both distinct camera IDs or omit both for automatic detection")
    return args


def ssh_command(args):
    command = [args.remote_python, "-B", "-u", "-c", Path(pi5_node.__file__).read_text(),
               "--fps", str(args.fps), "--wait", str(args.wait), "--shutter", f"{args.exposure_us}/1000000"]
    if args.verbose:
        command.append("--verbose")
    if args.camera_id_a:
        command.extend(["--", args.camera_id_a, args.camera_id_b])
    return [*SSH, args.host, shlex.join(["cd", args.remote_dir]) + " && exec " + shlex.join(command)]


def event(stream, expected):
    line = stream.readline(65536)
    if not line:
        raise RuntimeError(f"Pi 5 connection closed while waiting for {expected}")
    message = json.loads(line)
    if message["event"] == "error":
        raise RuntimeError(message["message"])
    if message["event"] != expected:
        raise ValueError(f"Expected {expected} from Pi 5")
    return message


def verify_shutter_check(frame):
    check = frame.get("shutter_check")
    if not isinstance(check, dict):
        raise ValueError(f"Missing optical shutter check for {frame['unit']}")
    exposure_fields = ("requested_us", "probe_us", "before_exposure_us", "probe_exposure_us", "restored_exposure_us")
    if (any(type(check.get(key)) is not int or check[key] <= 0 for key in exposure_fields)
            or type(check.get("attempt")) is not int or not 1 <= check["attempt"] <= SHUTTER_ATTEMPTS):
        raise ValueError(f"Invalid optical shutter check for {frame['unit']}")
    stages = [check.get(key) for key in ("before_luma", "probe_luma", "restored_luma")]
    for stage in stages:
        if (not isinstance(stage, list) or len(stage) != 4
                or any(type(value) not in (int, float) or not 0 <= value <= 255 for value in stage)):
            raise ValueError(f"Invalid optical shutter check for {frame['unit']}")
    requested, probe = check["requested_us"], check["probe_us"]
    initial, stepped, final = (check[k] for k in ("before_exposure_us", "probe_exposure_us", "restored_exposure_us"))
    if (requested != frame["requested_exposure_us"] or initial != final or final != frame["exposure_us"]
            or abs(initial - requested) > LINE_TOLERANCE_US or abs(stepped - probe) > LINE_TOLERANCE_US
            or (probe - requested) * (stepped - initial) <= 0 or not response_passes(requested, probe, *stages)):
        raise ValueError(f"Invalid optical shutter check for {frame['unit']}")


def retrieve(stream, args, staging):
    metadata = event(stream, "saved")["metadata"]
    frames = metadata["frames"]
    if args.split_csi_irqs:
        bindings = metadata.get("csi_irq_affinity")
        if (not isinstance(bindings, list) or len(bindings) != 2
                or not all(isinstance(row, dict) and type(row.get("irq")) is int and row["irq"] > 0
                           and type(row.get("cpu")) is int and type(row.get("interrupt_count")) is int
                           and row["interrupt_count"] > 0 for row in bindings)
                or len({row["irq"] for row in bindings}) != 2 or {row["cpu"] for row in bindings} != {2, 3}):
            raise ValueError("Pi 5 did not confirm distinct CSI IRQ bindings on CPUs 2 and 3")
    if (metadata["requested_exposure_us"] != args.exposure_us or metadata["fps"] != args.fps
            or metadata["wait_seconds"] != args.wait or [row["unit"] for row in frames] != list(UNITS)):
        raise ValueError("Pi 5 returned a different shot configuration")
    request = metadata["request_ns"]
    a, b = (frame["sensor_timestamp_ns"] for frame in frames)
    deadline = request + args.wait * 1_000_000_000
    if (metadata["deadline_ns"] != deadline or not request <= metadata["committed_ns"] < min(a, b)
            or max(a, b) > deadline or metadata["timestamp_difference_us"] != abs(a - b) / 1000
            or metadata["wait_ms"] != (max(a, b) - request) / 1e6):
        raise ValueError("Inconsistent Pi 5 sensor timestamps or shot window")
    for frame in frames:
        filename = frame["unit"] + ".png"
        size = frame.pop("length")
        if (frame["filename"] != filename or (frame["width"], frame["height"]) != (5120, 800)
                or frame["sequence"] != frame["nominated_sequence"] or frame["exposure_us"] <= 0
                or frame["requested_exposure_us"] != args.exposure_us or not 0 < size <= 8 * 1024 * 1024):
            raise ValueError(f"Inconsistent Pi 5 frame metadata for {filename}")
        verify_shutter_check(frame)
        print(f"Retrieving {filename}...", file=sys.stderr, flush=True)
        pixels = stream.read(size)
        if len(pixels) != size:
            raise ValueError(f"Incomplete download of {filename}")
        path = staging / filename
        path.write_bytes(pixels)
        verify_still_image(path, frame["sha256"])
    if stream.read(1):
        raise ValueError("Unexpected trailing Pi 5 image data")
    metadata.update(clock_domain="local", ssh_host=args.host)
    (staging / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
    return metadata


def shoot(args):
    sources = {name: (EXAMPLES / name).read_text() for name in pi5_node.MODULES}
    if args.split_csi_irqs:
        sources[IRQ_HELPER.name] = IRQ_HELPER.read_text()
    args.output.mkdir(parents=True, exist_ok=True)
    print(f"Starting both cameras on {args.host}...", file=sys.stderr, flush=True)
    with tempfile.TemporaryDirectory(dir=args.output) as temporary:
        staging = Path(temporary) / "pair"
        staging.mkdir()
        with subprocess.Popen(ssh_command(args), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              start_new_session=True) as process:
            try:
                process.stdin.write(json.dumps(sources).encode() + b"\n")
                process.stdin.flush()
                event(process.stdout, "ready")
                if args.on_enter:
                    input("Ready. Press Enter to take one synchronized shot. ")
                print("Requesting the synchronized pair...", file=sys.stderr, flush=True)
                process.stdin.write(b"shoot\n")
                process.stdin.flush()
                metadata = retrieve(process.stdout, args, staging)
                if process.wait(timeout=15):
                    raise RuntimeError(f"Pi 5 SSH exited with status {process.returncode}")
            finally:
                with suppress(OSError):
                    process.stdin.close()
                process.stdout.close()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    raise RuntimeError("Pi 5 camera shutdown could not be confirmed")
        destination = args.output / f"shot-{metadata['request_ns']}-{uuid4().hex}"
        staging.rename(destination)
    a, b = metadata["frames"]
    print(f"Saved {destination}  |  reported exposure A/B {a['exposure_us']}/{b['exposure_us']} µs"
          f"  |  sensor timestamp difference {metadata['timestamp_difference_us']:.3f} µs"
          f"  |  request to exposure {metadata['wait_ms']:.1f} ms", flush=True)
    return destination


if __name__ == "__main__":
    try:
        shoot(parse_args())
    except KeyboardInterrupt:
        sys.exit("Shot cancelled")
    except (OSError, ValueError, RuntimeError, KeyError, EOFError, subprocess.SubprocessError) as error:
        sys.exit(f"Remote Pi 5 still failed: {error}")
