#!/usr/bin/env python3
"""Select a synchronized still pair on two Raspberry Pis and retrieve it over SSH."""

import argparse
from contextlib import contextmanager, suppress
import hashlib
from ipaddress import IPv4Address
import json
from pathlib import Path
import queue
import select
import shlex
import struct
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4

from distributed_still.coordinator import run_shot


WORKER = Path(__file__).parent / "distributed_still" / "node.py"
NODES = ("node-a", "node-b")
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
       "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2", "--"]


def worker_command(args, node, scratch):
    # The new worker runs against the installed camera library and checkout examples.
    remote = [args.remote_python, "-u", "-c", WORKER.read_text(), "--node", node,
              "--address-a", args.address_a, "--address-b", args.address_b,
              "--fps", str(args.fps), "--output", f"{scratch}/frame.png"]
    camera_id = args.camera_id_a if node == "node-a" else args.camera_id_b
    if camera_id:
        remote.extend(("--camera-id", camera_id))
    if args.verbose:
        remote.append("--verbose")
    cleanup = shlex.quote("rm -f -- " + scratch + "/frame.png; rmdir -- " + scratch)
    command = (f"cd {shlex.quote(args.remote_dir)} && mkdir -m 700 -- {scratch} && "
               f"trap {cleanup} EXIT && export PATH=\"$PATH:/usr/sbin\" && {shlex.join(remote)}")
    return [*SSH, args.host_a if node == "node-a" else args.host_b, command]


@contextmanager
def workers(args, scratch):
    processes, readers = {}, []
    inbox = queue.Queue()

    def read(node, process):
        try:
            for line in process.stdout:
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError("expected a JSON object")
                inbox.put((node, event))
        except (ValueError, OSError) as error:
            inbox.put((node, RuntimeError(f"{node} protocol error: {error}")))
        finally:
            inbox.put((node, RuntimeError(f"{node} closed its SSH output")))

    def receive(timeout):
        node, event = inbox.get(timeout=timeout)
        if isinstance(event, Exception):
            raise event
        return node, event

    def send(node, command):
        stream = processes[node].stdin
        stream.write(json.dumps(command) + "\n")
        stream.flush()

    completed = False
    try:
        for node in NODES:
            print(f"Starting {node} on {args.host_a if node == 'node-a' else args.host_b}...",
                  file=sys.stderr, flush=True)
            process = subprocess.Popen(worker_command(args, node, scratch[node]), stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, text=True, start_new_session=True)
            processes[node] = process
            reader = threading.Thread(target=read, args=(node, process), daemon=True)
            readers.append(reader)
            reader.start()
        yield receive, send
        completed = True
    finally:
        # EOF also stops the worker if launching its peer failed during startup.
        for process in processes.values():
            with suppress(OSError):
                process.stdin.close()
        deadline = time.monotonic() + 15
        failures = []
        for node, process in processes.items():
            try:
                code = process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                failures.append(f"{node}: remote shutdown unconfirmed")
            else:
                if code:
                    failures.append(f"{node}: SSH exited with status {code}")
        for reader in readers:
            reader.join()
        for process in processes.values():
            process.stdout.close()
        if failures:
            message = ", ".join(failures)
            if completed:
                raise RuntimeError(message)
            print(message, file=sys.stderr, flush=True)


def wait_for_enter():
    prompted = False

    def ready():
        nonlocal prompted
        if not prompted:
            print("Ready. Press Enter to request the synchronized shot.", file=sys.stderr, flush=True)
            prompted = True
        if not select.select([sys.stdin], [], [], 0)[0]:
            return False
        if not sys.stdin.readline():
            raise EOFError("standard input closed before the shot was requested")
        return True

    return ready


def download(host, remote_path, destination, expected_sha256):
    print(f"Retrieving {destination.name} from {host}...", file=sys.stderr, flush=True)
    with destination.open("xb") as image:
        subprocess.run([*SSH, host, shlex.join(["cat", "--", remote_path])],
                       stdin=subprocess.DEVNULL, stdout=image, check=True, timeout=90)
    with destination.open("rb") as image:
        digest = hashlib.file_digest(image, "sha256").hexdigest()
        if digest != expected_sha256:
            raise ValueError(f"{destination.name}: SHA-256 mismatch")
        image.seek(0)
        header = image.read(26)
    if (header[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" or
            header[16:26] != struct.pack(">IIBB", 5120, 800, 8, 0)):
        raise ValueError(f"{destination.name}: expected a 5120 x 800 grayscale 8-bit PNG")


def shoot(args):
    token = uuid4().hex
    scratch = {node: f"/tmp/bcamsync-still-{token}-{node}" for node in NODES}
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output) as temporary:
        staging = Path(temporary) / "pair"
        staging.mkdir()
        with workers(args, scratch) as (receive, send):
            on_ready = wait_for_enter() if args.on_enter else lambda: True
            metadata = run_shot(receive, send, args.fps, args.wait, on_ready=on_ready)
            frames = metadata["frames"]
            if [frame["node"] for frame in frames] != list(NODES):
                raise ValueError("Incomplete shot pair")
            for frame, host, address in zip(frames, (args.host_a, args.host_b), (args.address_a, args.address_b)):
                remote_path = frame.pop("remote_path")
                filename = frame["filename"]
                if (remote_path != f"{scratch[frame['node']]}/frame.png"
                        or filename != frame["unit"] + ".png" or filename != Path(filename).name):
                    raise ValueError("Unexpected shot image path")
                download(host, remote_path, staging / filename, frame["sha256"])
                frame["node_address"] = address
            (staging / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
        destination = args.output / f"shot-{metadata['request_ns']}-{token}"
        staging.rename(destination)
    print(f"Saved {destination}  |  mapped timestamp difference "
          f"{metadata['timestamp_difference_us']:.3f} µs  |  request to exposure "
          f"{metadata['wait_ms']:.1f} ms", flush=True)
    return destination


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host_a", help="reference Pi SSH destination (alias or user@host)")
    parser.add_argument("host_b", help="follower Pi SSH destination")
    parser.add_argument("--address-a", help="reference Ethernet IPv4 address; inferred for user@IPv4")
    parser.add_argument("--address-b", help="follower Ethernet IPv4 address; inferred for user@IPv4")
    parser.add_argument("--remote-dir", default="B-CamSync", help="checkout on each Pi, relative to its SSH home or absolute")
    parser.add_argument("--remote-python", default=".venv/bin/python", help="Python in the Pi camera environment")
    parser.add_argument("--camera-id-a", help="reference camera ID when several cameras are present")
    parser.add_argument("--camera-id-b", help="follower camera ID when several cameras are present")
    parser.add_argument("--wait", type=int, choices=(1, 5), default=1, help="maximum request-to-exposure time in seconds")
    parser.add_argument("--on-enter", action="store_true", help="wait for Enter on the workstation once both nodes are ready")
    parser.add_argument("--fps", type=int, default=40)
    parser.add_argument("--output", type=Path, default=Path("stills"), help="local parent directory for saved shots")
    parser.add_argument("-v", "--verbose", action="store_true", help="show detailed camera startup diagnostics on each Pi")
    args = parser.parse_args(argv)
    for suffix, host in (("a", args.host_a), ("b", args.host_b)):
        if not host or host.startswith("-") or any(c in host for c in "\0\r\n"):
            parser.error(f"invalid SSH host for node-{suffix}")
        try:
            address = IPv4Address(getattr(args, "address_" + suffix) or host.rsplit("@", 1)[-1])
        except ValueError:
            parser.error(f"provide --address-{suffix} with the Ethernet IPv4 address of {host}")
        setattr(args, "address_" + suffix, str(address))
    if args.address_a == args.address_b or args.host_a == args.host_b:
        parser.error("the two Pis need distinct SSH hosts and Ethernet addresses")
    if args.fps <= 0:
        parser.error("--fps must be positive")
    return args


if __name__ == "__main__":
    try:
        shoot(parse_args())
    except KeyboardInterrupt:
        raise SystemExit("Shot cancelled")
    except (RuntimeError, OSError, ValueError, EOFError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Still capture failed: {error}")
