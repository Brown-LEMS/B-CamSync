"""Workstation arguments and SSH launch for a camera worker on either lab Pi."""

import hashlib
from ipaddress import IPv4Address
from pathlib import Path
import shlex
import struct
import sys

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
sys.path.insert(0, str(EXAMPLES))
from still_pair import add_shutter_argument


NODES = ("node-a", "node-b")
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
       "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2", "--"]


def verify_still_image(path, expected_sha256):
    """Verify the transferred file and the required full-resolution grayscale PNG format."""
    with path.open("rb") as image:
        if hashlib.file_digest(image, "sha256").hexdigest() != expected_sha256:
            raise ValueError(f"{path.name}: SHA-256 mismatch")
        image.seek(0)
        header = image.read(26)
    if (header[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" or
            header[16:26] != struct.pack(">IIBB", 5120, 800, 8, 0)):
        raise ValueError(f"{path.name}: expected a 5120 x 800 grayscale 8-bit PNG")


def add_camera_arguments(parser):
    for suffix, role, ip in (("a", "reference", "192.168.0.100"), ("b", "follower", "192.168.0.101")):
        host = "bapd8@" + ip
        parser.add_argument("host_" + suffix, nargs="?", default=host, help=f"{role} SSH target (default {host})")
        parser.add_argument("--address-" + suffix, help=f"{role} Ethernet IPv4 address; inferred for user@IPv4")
        parser.add_argument("--camera-id-" + suffix, help=f"{role} camera ID when several cameras are present")
    parser.add_argument("--remote-dir", default="B-CamSync", help="Pi checkout, relative to its SSH home or absolute")
    parser.add_argument("--remote-python", default=".venv/bin/python", help="Python in the Pi camera environment")
    parser.add_argument("--fps", type=int, default=40, help="sensor frame rate (default 40)")
    parser.add_argument("-v", "--verbose", action="store_true", help="show detailed camera startup diagnostics")
    add_shutter_argument(parser)


def validate_camera_arguments(parser, args):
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
    if args.exposure_us * args.fps > 1_000_000:
        parser.error("--shutter must fit within a frame at the selected --fps")


def worker_command(args, node, worker, scratch, options):
    # Stage the capture implementation together with its worker so a Pi can use
    # the workstation's camera controls with its installed SDK and native core.
    capture_path = scratch + "/opencv_sync.py"
    worker_path = scratch + "/worker.py"
    cleanup = shlex.join(["rm", "-f", "--", worker_path, capture_path, scratch + "/frame.png"])
    cleanup += "; " + shlex.join(["rmdir", "--", scratch])
    commands = [shlex.join(["cd", args.remote_dir]), shlex.join(["mkdir", "-m", "700", "--", scratch]),
                "trap " + shlex.quote(cleanup) + " EXIT", 'export PATH="$PATH:/usr/sbin"']
    for source, destination in ((EXAMPLES / "opencv_sync.py", capture_path), (worker, worker_path)):
        commands.append(shlex.join(["printf", "%s", source.read_text()]) + " > " + shlex.quote(destination))
    commands.append(shlex.join([args.remote_python, "-B", "-u", worker_path, *options]))
    return [*SSH, args.host_a if node == "node-a" else args.host_b, " && ".join(commands)]
