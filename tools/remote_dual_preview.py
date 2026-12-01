#!/usr/bin/env python3
"""Display both Pis' live four-view camera strips in one workstation window."""

import argparse
from contextlib import contextmanager, suppress
import json
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time
from uuid import uuid4
import zlib

from distributed_still.remote import NODES, add_camera_arguments, validate_camera_arguments, worker_command
from remote_preview import terminate


WORKER = Path(__file__).parent / "distributed_still" / "preview_node.py"
WIDTH, ROW_HEIGHT = 1280, 224
ROW_BYTES = WIDTH * ROW_HEIGHT


def read_strip(stream):
    header = stream.readline(1024)
    if not header:
        raise EOFError("remote preview stream closed")
    if not header.endswith(b"\n"):
        raise ValueError("incomplete preview header")
    frame = json.loads(header)
    length = frame["length"]
    if ((frame["width"], frame["height"]) != (WIDTH, ROW_HEIGHT)
            or not isinstance(length, int) or not 0 < length <= ROW_BYTES + 4096):
        raise ValueError("unexpected preview dimensions or payload size")
    payload = stream.read(length)
    if len(payload) != length:
        raise EOFError("incomplete preview frame")
    decoder = zlib.decompressobj()
    pixels = decoder.decompress(payload, ROW_BYTES + 1)
    if len(pixels) != ROW_BYTES or not decoder.eof or decoder.unused_data:
        raise ValueError("incomplete grayscale strip")
    return pixels


@contextmanager
def streams(args):
    processes, readers = {}, []
    latest, lock, errors = {}, threading.Lock(), queue.Queue()
    token = uuid4().hex

    def read(node, stream):
        try:
            while True:
                pixels = read_strip(stream)
                with lock:
                    if node not in latest:
                        print(f"{node}: receiving live frames", file=sys.stderr, flush=True)
                    latest[node] = (time.monotonic(), pixels)
        except (EOFError, OSError, ValueError, KeyError, TypeError, zlib.error) as error:
            errors.put((node, error))
            # Keep draining a malformed stream until the main thread closes the worker's stdin.
            with suppress(OSError):
                while stream.read(65536):
                    pass

    try:
        for node, address, camera_id in zip(NODES, (args.address_a, args.address_b),
                                            (args.camera_id_a, args.camera_id_b)):
            options = ["--label", f"{node}   {address}", "--exposure-us", str(args.exposure_us),
                       "--fps", str(args.fps), "--preview-fps", str(args.preview_fps)]
            if camera_id:
                options.extend(("--camera-id", camera_id))
            if args.verbose:
                options.append("--verbose")
            command = worker_command(args, node, WORKER, f"/tmp/bcamsync-preview-{token}-{node}", options)
            print(f"Starting {node} preview ({address})...", file=sys.stderr, flush=True)
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       start_new_session=True)
            processes[node] = process
            thread = threading.Thread(target=read, args=(node, process.stdout), daemon=True)
            thread.start()
            readers.append(thread)
        yield latest, lock, errors
    finally:
        # Sending EOF to both before waiting lets both cameras release together.
        for process in processes.values():
            with suppress(OSError):
                process.stdin.close()
        deadline = time.monotonic() + 15
        for node, process in processes.items():
            try:
                code = process.wait(timeout=max(0, deadline - time.monotonic()))
                if code:
                    print(f"{node}: SSH exited with status {code}", file=sys.stderr)
            except subprocess.TimeoutExpired:
                print(f"{node}: remote camera shutdown unconfirmed", file=sys.stderr)
                terminate(process)
        for thread in readers:
            thread.join()
        for process in processes.values():
            process.stdout.close()


def show(args, executable):
    command = [executable, "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer",
               "-flags", "low_delay", "-probesize", "32", "-analyzeduration", "0",
               "-framedrop", "-autoexit", "-window_title", "B-CamSync | Dual camera preview",
               "-f", "rawvideo", "-pixel_format", "gray", "-video_size", f"{WIDTH}x{2 * ROW_HEIGHT}",
               "-framerate", str(args.preview_fps), "-i", "pipe:0"]
    with streams(args) as (latest, lock, errors):
        player = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        done = threading.Event()

        def render():
            # Pipe backpressure can stall ffplay. The camera readers continue replacing
            # their latest strips, so unshown frames never accumulate on the workstation.
            try:
                while not done.is_set():
                    began = time.monotonic()
                    with lock:
                        rows = [latest[node][1] for node in NODES if node in latest]
                    if len(rows) == len(NODES):
                        for row in rows:
                            player.stdin.write(row)
                        player.stdin.flush()
                    done.wait(max(0, 1 / args.preview_fps - (time.monotonic() - began)))
            except BrokenPipeError:
                pass  # ffplay closed its window.
            except OSError as error:
                errors.put(("ffplay", error))

        renderer = threading.Thread(target=render, name="dual-preview-display", daemon=True)
        renderer.start()
        print("Top: node-a. Bottom: node-b. Press Q or Esc in the window to stop.", file=sys.stderr, flush=True)
        started = time.monotonic()
        try:
            while player.poll() is None:
                try:
                    source, error = errors.get(timeout=0.1)
                except queue.Empty:
                    now = time.monotonic()
                    with lock:
                        for node in NODES:
                            if node not in latest:
                                if now - started >= 90:
                                    raise TimeoutError(f"{node}: timed out waiting for its first preview frame")
                            elif now - latest[node][0] > 5:
                                raise TimeoutError(f"{node}: live preview stopped receiving frames")
                else:
                    raise RuntimeError(f"{source}: {error}") from error
            if player.returncode:
                raise RuntimeError(f"ffplay exited with status {player.returncode}")
        finally:
            done.set()
            terminate(player)
            renderer.join()
            with suppress(BrokenPipeError):
                player.stdin.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_camera_arguments(parser)
    parser.add_argument("--preview-fps", type=int, default=8,
                        help="number of live frames per second from each node (default 8)")
    args = parser.parse_args(argv)
    validate_camera_arguments(parser, args)
    if not 1 <= args.preview_fps <= args.fps:
        parser.error("--preview-fps must be between 1 and the sensor --fps")
    return args


if __name__ == "__main__":
    try:
        options = parse_args()
        ffplay = shutil.which("ffplay")
        if ffplay is None:
            raise SystemExit("Install FFmpeg with ffplay on the workstation to open the preview.")
        show(options, ffplay)
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Preview failed: {error}")
