"""Objects the camera detects and geolocates itself.

The camera reports each object in DATA96 type 68, length 80, with the
fields of the proposed CAMERA_DETECTION message. Positions are the
camera's own and are not projected again here. Where the camera gives
no accuracy, one is estimated from where the aircraft was.
"""
import math
import struct

from . import hotspots, projection

DATA96_TYPE = 68
PAYLOAD = struct.Struct('<BBHHBxQIIiif5f6f')
VERSION = 1

TYPE_HEAT_SOURCE = 1
FLAG_FIRST = 1
FLAG_LOST = 2

# a track not reported for this long is shown as silent
SILENT_S = 30.0
# time_boot_ms this far behind the newest means the camera restarted
RESTART_MS = 60000


def _finite(v):
    return v if math.isfinite(v) else None


def decode(msg):
    """A DATA96 message as a dict, or None if it is not a detection."""
    if msg.type != DATA96_TYPE or msg.len != PAYLOAD.size:
        return None
    f = PAYLOAD.unpack(bytes(bytearray(msg.data[:PAYLOAD.size])))
    if f[0] != VERSION or f[2] != TYPE_HEAT_SOURCE:
        return None
    lat = f[8] * 1.0e-7
    lon = f[9] * 1.0e-7
    if abs(lat) > 90 or abs(lon) > 180 or (f[8] == 0 and f[9] == 0):
        return None
    data = f[16:22]
    return {
        'camera_device_id': f[1],
        'type': f[2],
        'flags': f[3],
        'level': f[4],
        'time_utc': f[5],
        'time_boot_ms': f[6],
        'object_id': f[7],
        'lat': lat,
        'lon': lon,
        'alt': _finite(f[10]),
        'h_acc': _finite(f[11]),
        'peak_c': _finite(data[0]),
        'gap_c': _finite(data[1]),
    }


class Track:
    def __init__(self, key, number, t, det):
        self.key = key
        self.number = number        # unique in this flight
        self.first_t = t
        self.count = 0
        self.max_peak_c = None
        self.silent = False
        self.changed = True
        self.acc_m = None           # of the position last reported
        self.elevation = None       # the aircraft's, seen from there (deg)
        self.newest_boot = det['time_boot_ms']
        self.update(t, det)

    def update(self, t, det):
        self.last_t = t
        self.lost = bool(det['flags'] & FLAG_LOST)
        self.silent = False
        self.changed = True
        self.newest_boot = max(self.newest_boot, det['time_boot_ms'])
        if self.lost and self.count:
            self.det = det
            return      # repeats the last sighting
        self.det = det
        self.count += 1
        peak = det['peak_c']
        if peak is not None and (self.max_peak_c is None or peak > self.max_peak_c):
            self.max_peak_c = peak
        self.changed = True

    def seen(self, slant_m, elevation_deg, slew_dps):
        """Note the geometry of the newest report: how far the aircraft
        was, its angle above the horizon from the object, and how fast
        the camera was turning"""
        pointing = math.hypot(hotspots.POINTING_DEG, slew_dps * hotspots.PAIRING_S)
        self.acc_m = projection.reading_sigma(slant_m, max(elevation_deg, 1.0), pointing)[0]
        self.elevation = elevation_deg
        self.changed = True

    def state(self):
        if self.lost:
            return 'lost'
        return 'silent' if self.silent else 'tracked'

    def as_dict(self):
        d = self.det
        return {
            'number': self.number,
            'object_id': d['object_id'],
            'type': d['type'],
            'lat': d['lat'],
            'lon': d['lon'],
            'alt': d['alt'],
            'h_acc': d['h_acc'],
            # the camera's own figure if it gives one
            'acc_m': d['h_acc'] if d['h_acc'] is not None else self.acc_m,
            'far': (self.elevation is not None and
                    self.elevation < hotspots.LOW_ANGLE_DEG),
            'max_elevation': self.elevation,
            'peak_c': self.max_peak_c,
            'gap_c': d['gap_c'],
            'first_t': self.first_t,
            'last_t': self.last_t,
            'count': self.count,
            'state': self.state(),
        }


class DetectionTracks:
    """Tracks by (sysid, compid, camera, object id). The newest report
    of an object wins; object ids start again when the camera restarts,
    which begins new tracks."""

    def __init__(self):
        self.open = {}
        self.tracks = []
        self.newest_boot = {}

    def handle(self, t, sysid, compid, msg):
        det = decode(msg)
        if det is None:
            return None
        source = (sysid, compid, det['camera_device_id'])
        newest = self.newest_boot.get(source)
        boot = det['time_boot_ms']
        if det['flags'] & FLAG_LOST:
            boot = newest       # a lost report carries an old image time
        elif newest is not None and boot + RESTART_MS < newest:
            for key in [k for k in self.open if k[:3] == source]:
                track = self.open.pop(key)
                if not track.lost:
                    track.silent = True
                    track.changed = True
            newest = None
        if boot is not None and (newest is None or boot > newest):
            self.newest_boot[source] = boot
        key = source + (det['object_id'],)
        track = self.open.get(key)
        if track is None:
            track = Track(key, len(self.tracks) + 1, t, det)
            self.open[key] = track
            self.tracks.append(track)
        elif (not det['flags'] & FLAG_LOST and
              (boot < track.newest_boot or (boot == track.newest_boot and track.lost))):
            return None
        elif det == track.det:
            return None
        else:
            track.update(t, det)
        return track

    def idle(self, t):
        """Mark tracks not heard from as silent; t is log time."""
        for track in self.open.values():
            if not track.lost and not track.silent and t - track.last_t > SILENT_S:
                track.silent = True
                track.changed = True
