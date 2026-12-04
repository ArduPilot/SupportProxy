"""Flight mode segments from autopilot heartbeats, and which of them
are orbits worth making a splat from."""
import math

import numpy as np
# mode tables only; no connection is ever made
from pymavlink import mavutil
from pymavlink.dialects.v20 import all as mavlink

NOT_VEHICLES = (
    mavlink.MAV_TYPE_GCS,
    mavlink.MAV_TYPE_GIMBAL,
    mavlink.MAV_TYPE_CAMERA,
    mavlink.MAV_TYPE_ONBOARD_CONTROLLER,
    mavlink.MAV_TYPE_ADSB,
    mavlink.MAV_TYPE_ANTENNA_TRACKER,
)

# a smaller fit is a vehicle holding position
MIN_RADIUS_M = 10.0
EARTH_M_PER_DEG = 111319.5


def is_autopilot(msg):
    return (msg.autopilot == mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA
            and msg.type not in NOT_VEHICLES)


def mode_name(msg):
    table = mavutil.mode_mapping_bynumber(msg.type)
    if table and msg.custom_mode in table:
        return table[msg.custom_mode]
    return 'MODE(%u)' % msg.custom_mode


class Segment:
    def __init__(self, number, mode, armed, start):
        self.number = number
        self.mode = mode
        self.armed = armed
        self.start = start
        self.end = start        # last heartbeat seen in this segment
        self.next_mode = None   # set when the segment closes

    def as_dict(self):
        return {'number': self.number, 'mode': self.mode, 'armed': self.armed,
                'start': self.start, 'end': self.end, 'next_mode': self.next_mode}


class ModeTracker:
    """Mode segments of one vehicle. A segment closes when the mode or
    armed state changes; closed() hands each closed segment out once."""

    # heartbeats this far apart are a break in the log, not one segment
    GAP_S = 30.0

    def __init__(self, sysid=None):
        # the vehicle: the given system, else the first autopilot heard
        self.sysid = sysid
        self.vehicle_type = None
        self.current = None
        self.segments = []
        self._closed = []

    def handle(self, t, sysid, compid, msg):
        if not is_autopilot(msg):
            return
        if self.sysid is None:
            self.sysid = sysid
        if sysid != self.sysid:
            return
        self.vehicle_type = msg.type
        mode = mode_name(msg)
        armed = bool(msg.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
        cur = self.current
        if cur is not None and t - cur.end > self.GAP_S:
            self._close(None)
            cur = None
        if cur is not None and cur.mode == mode and cur.armed == armed:
            cur.end = t
            return
        if cur is not None:
            cur.end = t
            self._close(mode)
        self.current = Segment(len(self.segments) + 1, mode, armed, t)
        self.segments.append(self.current)

    def _close(self, next_mode):
        self.current.next_mode = next_mode
        self._closed.append(self.current)
        self.current = None

    def finish(self):
        """Close the segment under way: the log has ended"""
        if self.current is not None:
            self._close(None)

    def closed(self):
        out, self._closed = self._closed, []
        return out


def to_local(points, lat0, lon0):
    """(lat, lon) degrees to metres east/north of a reference"""
    pts = np.asarray(points, dtype=float)
    scale = math.cos(math.radians(lat0))
    x = (pts[:, 1] - lon0) * EARTH_M_PER_DEG * scale
    y = (pts[:, 0] - lat0) * EARTH_M_PER_DEG
    return x, y


def fit_circle(x, y):
    """Least-squares circle through points: (cx, cy, radius)"""
    a = np.column_stack((2 * x, 2 * y, np.ones(len(x))))
    b = x * x + y * y
    (cx, cy, c), _, _, _ = np.linalg.lstsq(a, b, rcond=None)
    return cx, cy, math.sqrt(max(c + cx * cx + cy * cy, 0.0))


def sweep_deg(x, y, cx, cy):
    """Total angle the path turns through about the centre"""
    ang = np.unwrap(np.arctan2(y - cy, x - cx))
    return math.degrees(float(ang.max() - ang.min()))


class OrbitSettings:
    def __init__(self, **kw):
        self.orbit_modes = ('GUIDED', 'CIRCLE')
        self.end_modes = ('AUTO', 'RTL', 'QRTL', 'SMART_RTL', 'AUTO_RTL')
        self.min_s = 60.0
        self.min_sweep_deg = 180.0
        self.max_radius_m = 2000.0
        self.min_alt_m = 10.0
        # points within this fraction of the radius are on the circle
        self.ring_fraction = 0.3
        # this share of the orbit's positions must be on the circle
        self.min_on_ring = 0.6
        for k, v in kw.items():
            if not hasattr(self, k):
                raise ValueError('unknown orbit setting %s' % k)
            setattr(self, k, v)


def assess_orbit(seg_start, seg_end, next_mode, armed, track, settings, fit=None):
    """Decide whether a mode segment was an orbit.

    track is a list of (t, lat, lon, relative_alt_m) covering the
    segment. Returns a dict with 'queue' (make a splat automatically),
    'reason' when not, and the fitted circle and time range when one
    could be fitted. fit is an optional (start, end) within the segment
    to fit the circle to, e.g. its longest stretch in one mode.
    """
    out = {'start': seg_start, 'end': seg_end, 'queue': False, 'reason': None}
    pts = [p for p in track if seg_start <= p[0] <= seg_end]
    if not armed:
        out['reason'] = 'not armed'
        return out
    if seg_end - seg_start < settings.min_s:
        out['reason'] = 'shorter than %.0f s' % settings.min_s
        return out
    if len(pts) < 10:
        out['reason'] = 'no position for this time'
        return out
    if max(p[3] for p in pts) < settings.min_alt_m:
        out['reason'] = 'not flying'
        return out
    lat0, lon0 = pts[0][1], pts[0][2]
    x, y = to_local([(p[1], p[2]) for p in pts], lat0, lon0)
    use = np.ones(len(pts), dtype=bool)
    if fit is not None:
        times = np.array([p[0] for p in pts])
        inside = (times >= fit[0]) & (times <= fit[1])
        if inside.sum() >= 10:
            use = inside
    cx, cy, radius = fit_circle(x[use], y[use])
    # the flight to the orbit pulls the fit off: fit again to the points
    # near the circle, and start the orbit at the first of them
    for _ in range(3):
        dist = np.hypot(x - cx, y - cy)
        on = np.abs(dist - radius) <= radius * settings.ring_fraction
        if on.sum() < 10:
            break
        cx, cy, radius = fit_circle(x[on], y[on])
    dist = np.hypot(x - cx, y - cy)
    near = np.nonzero(np.abs(dist - radius) <= radius * settings.ring_fraction)[0]
    if len(near) >= 10 and near[0] > 0:
        first = int(near[0])
        pts, x, y = pts[first:], x[first:], y[first:]
    dist = np.hypot(x - cx, y - cy)
    on_ring = float(np.mean(np.abs(dist - radius) <= radius * settings.ring_fraction))
    scale = math.cos(math.radians(lat0))
    out.update({
        'start': float(pts[0][0]),
        'lat': float(lat0 + cy / EARTH_M_PER_DEG),
        'lon': float(lon0 + cx / (EARTH_M_PER_DEG * scale)),
        'radius_m': float(radius),
        'sweep_deg': sweep_deg(x, y, cx, cy),
    })
    if out['end'] - out['start'] < settings.min_s:
        out['reason'] = 'shorter than %.0f s' % settings.min_s
    elif not MIN_RADIUS_M <= radius <= settings.max_radius_m or \
            on_ring < settings.min_on_ring:
        out['reason'] = 'path is not a circle'
        # the fit of a straight leg or a hover is not shown as one
        for k in ('lat', 'lon', 'radius_m', 'sweep_deg'):
            del out[k]
    elif out['sweep_deg'] < settings.min_sweep_deg:
        out['reason'] = 'turned %.0f degrees about the centre' % out['sweep_deg']
    elif next_mode not in settings.end_modes:
        out['reason'] = 'ended in %s' % (next_mode or 'a break in the log')
    else:
        out['queue'] = True
    return out
