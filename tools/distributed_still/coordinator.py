"""Coordinate one prospective still in the Pis' common clock domain."""

from pathlib import Path
from queue import Empty
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "examples"))
from still_pair import LEAD_NS, SECOND, StillPair


NODES = ("node-a", "node-b")


def next_event(events, timeout):
    node, event = events(timeout)
    if node not in NODES:
        raise RuntimeError(f"Unknown still node {node}")
    if event["event"] == "error":
        raise RuntimeError(f"{node}: {event['message']}")
    return node, event


def wait_for_ready(events):
    ready = {}
    until = time.monotonic() + 120
    while len(ready) < 2:
        remaining = until - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Both cameras did not reach synchronization readiness")
        try:
            node, event = next_event(events, remaining)
        except Empty:
            continue
        if event["event"] == "frame":
            continue
        if event["event"] != "ready" or node in ready or event["node"] != node:
            raise RuntimeError(f"Unexpected startup event from {node}: {event['event']}")
        ready[node] = event
        print(f"{node}: {event['unit']} ready ({event['camera_id']})", file=sys.stderr, flush=True)
    aligned = ready["node-a"]["aligned"]
    units = {r["unit"] for r in ready.values()}
    if (len(units) != 2 or set(aligned) != units or aligned != ready["node-b"]["aligned"]
            or any(type(seq) is not int or seq < 0 for seq in aligned.values())):
        raise RuntimeError("The two nodes did not agree on the aligned camera sequences")
    return ready


def nominate(events, send, on_ready, ready, shot):
    sent = None
    while shot.targets is None:
        if sent is None and on_ready():
            sent = time.monotonic_ns()
            send("node-a", {"op": "request"})
        if sent is not None and time.monotonic_ns() - sent > (shot.wait_seconds + 2) * SECOND:
            raise TimeoutError("Timed out waiting for a shot nomination")
        try:
            node, event = next_event(events, 0.1)
        except Empty:
            continue
        if event["event"] == "requested":
            if node != "node-a" or sent is None or shot.request_ns is not None:
                raise RuntimeError(f"Unexpected request acknowledgement from {node}")
            shot.request(event["request_ns"])
            continue
        if event["event"] != "frame" or event["unit"] != ready[node]["unit"]:
            raise RuntimeError(f"Unexpected selection event from {node}: {event['event']}")
        now = event["now_ns"]
        if shot.request_ns is not None:
            # Bound the age of queued telemetry using elapsed host time only.
            # The reference sampled request_ns after the host sent its request.
            now = max(now, shot.request_ns + time.monotonic_ns() - sent)
        shot.observe(event["unit"], event["sequence"], event["mapped_ns"], now)
    print(f"Nominated {shot.targets} ({shot.reason})", file=sys.stderr, flush=True)
    for node in NODES:
        unit = ready[node]["unit"]
        send(node, {"op": "arm", "sequence": shot.targets[unit], "deadline_ns": shot.deadline_ns})


def collect(events, shot, ready):
    armed, saved = {}, {}
    # Exposure is limited by the original request deadline. The extra time permits
    # delivery from the camera pipeline and lossless PNG encoding on each Pi.
    until = time.monotonic() + shot.wait_seconds + 10
    while len(saved) < 2:
        remaining = until - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("The nominated images did not arrive from both nodes")
        try:
            node, event = next_event(events, remaining)
        except Empty:
            continue
        kind = event["event"]
        if kind == "frame":
            continue
        unit = ready[node]["unit"]
        if event.get("unit") != unit or event.get("sequence") != shot.targets[unit]:
            raise RuntimeError(f"{node} did not report its nominated frame")
        if kind == "armed" and node not in armed:
            if not shot.request_ns <= event["armed_ns"] < shot.deadline_ns:
                raise RuntimeError(f"{node} armed outside the requested shot window")
            armed[node] = event
        elif kind == "saved" and node in armed and node not in saved:
            if (event["camera_id"] != ready[node]["camera_id"]
                    or (event["width"], event["height"]) != (5120, 800)
                    or event["armed_ns"] != armed[node]["armed_ns"]
                    or event["sensor_ns"] <= armed[node]["armed_boot_ns"]
                    or event["mapped_ns"] != event["sensor_ns"] + event["offset_ns"]
                    or event["exposure_us"] <= 0 or event["requested_exposure_us"] <= 0
                    or event["uncertainty_ns"] < 0):
                raise RuntimeError(f"{node} returned inconsistent image or timing metadata")
            saved[node] = event
        else:
            raise RuntimeError(f"Unexpected result from {node}: {kind}")

    committed = max(a["armed_ns"] for a in armed.values())
    frames = []
    for node in NODES:
        row = saved[node]
        if not committed < row["mapped_ns"] <= shot.deadline_ns:
            raise RuntimeError(f"{node} exposed outside the jointly nominated time window")
        unit = row["unit"]
        frames.append(dict(node=node, unit=unit, camera_id=row["camera_id"], sequence=row["sequence"],
                           nominated_sequence=shot.targets[unit], aligned_from_sequence=shot.aligned[unit],
                           sensor_timestamp_ns=row["sensor_ns"], mapped_timestamp_ns=row["mapped_ns"],
                           exposure_us=row["exposure_us"], requested_exposure_us=row["requested_exposure_us"],
                           clock_offset_ns=row["offset_ns"], clock_uncertainty_ns=row["uncertainty_ns"],
                           armed_ns=row["armed_ns"], armed_boot_ns=armed[node]["armed_boot_ns"],
                           width=row["width"], height=row["height"], filename=f"{unit}.png",
                           remote_path=row["path"], sha256=row["sha256"]))
    a, b = (f["mapped_timestamp_ns"] for f in frames)
    return dict(fps=shot.fps, wait_seconds=shot.wait_seconds, clock_domain="common",
                request_ns=shot.request_ns, committed_ns=committed, deadline_ns=shot.deadline_ns,
                reason=shot.reason, frames=frames, timestamp_difference_us=abs(b - a) / 1000,
                wait_ms=(max(a, b) - shot.request_ns) / 1e6)


def run_shot(events, send, fps, wait_seconds, on_ready=lambda: True):
    """Use one event stream per worker, merged by the host; on_ready is nonblocking."""
    ready = wait_for_ready(events)
    # Allow one additional frame period for the prospective arm message to reach
    # both Pis. They retain only the named frame and record when arming completed.
    shot = StillPair(fps, ready["node-a"]["aligned"], wait_seconds, lead_ns=SECOND // fps + LEAD_NS)
    nominate(events, send, on_ready, ready, shot)
    return collect(events, shot, ready)
