"""Offset between the camera's clock and the tlog's receive times.

Each recorded thermal frame carries the vehicle position the camera
last received and how old it was. The same position appears in the
tlog with the proxy's receive time, so pairing them gives the offset.
"""
import statistics

MIN_MATCHES = 10
AGREE_US = 1000000
DUPLICATE_US = 100000


class PositionTimes:
    """tlog receive time of each GLOBAL_POSITION_INT position, for the
    positions that occur once, apart from near-simultaneous link copies."""

    def __init__(self):
        self.times = {}

    def add(self, usec, lat_e7, lon_e7):
        key = (lat_e7, lon_e7)
        if key in self.times:
            previous = self.times[key]
            if previous is not None and abs(usec - previous) <= DUPLICATE_US:
                return
            self.times[key] = None      # repeated later, cannot be paired
        else:
            self.times[key] = usec

    def lookup(self, lat_e7, lon_e7):
        return self.times.get((lat_e7, lon_e7))


def offset_us(frames, positions):
    """Microseconds to add to camera time to get tlog time, or None if
    the frames and the tlog do not agree on one.

    frames is an iterable of (position utc_us, lat_e7, lon_e7).
    """
    diffs = []
    last = None
    for pos_utc, lat, lon in frames:
        if pos_utc is None or lat is None or lon is None:
            continue
        key = (lat, lon)
        if key == last:
            continue        # the camera repeats a position until the next
        last = key
        t = positions.lookup(lat, lon)
        if t is not None:
            diffs.append(t - pos_utc)
    if len(diffs) < MIN_MATCHES:
        return None
    mid = statistics.median(diffs)
    agree = sum(1 for d in diffs if abs(d - mid) <= AGREE_US)
    if agree * 2 <= len(diffs):
        return None
    return int(mid)
