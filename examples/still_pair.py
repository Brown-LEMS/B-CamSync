"""Prospectively select a pair using timestamps in a common clock domain."""

import argparse
from collections import deque
from fractions import Fraction
from statistics import median


UNITS = ("board-1", "board-2")
SECOND = 1_000_000_000
LEAD_NS = 2_000_000


def shutter_us(seconds):
    try:
        microseconds = Fraction(seconds) * 1_000_000
    except (ValueError, ZeroDivisionError) as error:
        raise argparse.ArgumentTypeError("use seconds such as 1/100 or 0.001") from error
    if microseconds < 1:
        raise argparse.ArgumentTypeError("shutter must be at least one microsecond")
    return round(microseconds)


def add_shutter_argument(parser):
    parser.add_argument("--shutter", dest="exposure_us", metavar="SECONDS", type=shutter_us,
                        default=10_000, help="manual exposure in seconds, e.g. 1/100 (default), 1/1000 or 1/4000")


class StillPair:
    """Use completed pairs to nominate one future exposure on each board."""

    def __init__(self, fps, aligned_sequences, wait_seconds, *, lead_ns=LEAD_NS):
        self.fps = fps
        self.period = SECOND // fps
        self.lead_ns = lead_ns
        self.units = tuple(aligned_sequences)
        self.aligned = aligned_sequences
        self.wait_seconds = wait_seconds
        self.latest = {u: -1 for u in self.units}
        self.pending = {u: deque(maxlen=fps) for u in self.units}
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

        other = self.units[1] if unit == self.units[0] else self.units[0]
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
        if not quiet and now_ns < self.deadline_ns - 3 * self.period - self.lead_ns:
            return False

        # Callbacks can arrive a frame or more after the actual exposure.
        ahead = max(1, (now_ns + self.lead_ns - min(sensor_ns, peer_ns)) // self.period + 1)
        target_index = max(index + ahead, max(self.latest.values()) + 1)
        self.targets = {u: self.aligned[u] + target_index for u in self.units}
        self.reason = "low_phase" if quiet else "deadline"
        self.committed_ns = now_ns
        return False
