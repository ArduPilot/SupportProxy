"""Hotspots from the camera's CAMERA_THERMAL_RANGE reports.

The hottest point of a frame above a threshold is projected to the
ground with the gimbal and vehicle pose at that time, and points close
together are kept as one group. The method is MAVProxy's
`camera hotspot`, with log time in place of the clock.

A reading's ground error is the pointing error spread over the ground:
it grows with range, steeply as the ray gets shallow, and with the rate
the camera was turning at. A group is placed by its readings from at
least LOW_ANGLE_DEG below the horizon, weighted by that error. Shallower
readings alone make a "seen from far" group, to go and look at, which a
later steep reading replaces.
"""
import math
from collections import deque

from pymavlink.dialects.v20 import all as mavlink

from . import projection

GROUP_RADIUS_M = 50.0
# pose older than this (log time) gives no point
GIMBAL_STALE_S = 2.0
VEHICLE_STALE_S = 5.0
EXTRAPOLATE_S = 0.5
# a frame this far behind the newest is late; further back is a restart
LATE_MS = 10000
REMEMBER_FRAMES = 256
# a ray shallower than this below the horizon does not place a group
LOW_ANGLE_DEG = 30.0
# pointing error of a steady camera, and how stale its attitude is when
# a frame is paired with it: a turning camera is out by rate x this
POINTING_DEG = 2.0
PAIRING_S = 0.25
SLEW_WINDOW_S = 0.5
# a point this many sigma from a far group, or a far reading from a
# group, belongs to it
FAR_SIGMAS = 2.0


class Pose:
    """The latest position and attitude messages of one vehicle."""

    def __init__(self):
        self.position = None        # (t, lat, lon, alt_amsl, relative_alt)
        self.gimbal = None          # (t, msg)
        self.vehicle_yaw = None     # (t, yaw rad, yaw rate rad/s)
        self.terrain = None         # (t, terrain height AMSL)
        self.used_terrain = False   # the last projection had terrain data
        self.model = None           # terrain.Terrain, heights anywhere
        self.model_offset = None    # added to the model: it is tied to home
        self.home_fixed = False
        self.home_seen = False
        self.model_fix = None       # last on-ground fix, or home when known
        self.looks = deque(maxlen=16)   # (t, camera forward north, east, down)

    def handle(self, t, msg):
        name = msg.get_type()
        if name == 'GLOBAL_POSITION_INT':
            self.position = (t, msg.lat * 1.0e-7, msg.lon * 1.0e-7,
                             msg.alt * 1.0e-3, msg.relative_alt * 1.0e-3)
            if abs(self.position[4]) < 1.0 and not self.home_seen:
                # on the ground at home's height, until home itself is seen
                self.model_fix = (self.position[1], self.position[2],
                                  self.position[3] - self.position[4])
            if self.model_offset is None and self.model_fix is not None:
                self.tie_model(*self.model_fix)
        elif name == 'HOME_POSITION':
            self.home_seen = True
            self.model_fix = (msg.latitude * 1.0e-7, msg.longitude * 1.0e-7,
                              msg.altitude * 1.0e-3)
            if not self.home_fixed and self.tie_model(*self.model_fix):
                self.home_fixed = True
        elif name == 'GIMBAL_DEVICE_ATTITUDE_STATUS':
            self.gimbal = (t, msg)
            self.note_look(t)
        elif name == 'ATTITUDE':
            self.vehicle_yaw = (t, msg.yaw, msg.yawspeed)
        elif name == 'AUTOPILOT_STATE_FOR_GIMBAL_DEVICE':
            try:
                yaw = projection.quaternion_to_euler(msg.q)[2]
            except ValueError:
                return
            rate = msg.angular_velocity_z
            self.vehicle_yaw = (t, yaw, rate if math.isfinite(rate) else 0.0)
        elif name == 'TERRAIN_REPORT':
            if msg.loaded > 0 and msg.pending == 0:
                self.terrain = (t, msg.terrain_height)

    def tie_model(self, lat, lon, alt):
        """Shift the terrain model to agree with the vehicle's height at a
        place on the ground, taking out their difference in datum"""
        if self.model is None:
            return False
        h = self.model.height(lat, lon)
        if h is None:
            return False
        self.model_offset = alt - h
        return True

    def note_look(self, t):
        attitude = self.attitude(t)
        if attitude is not None:
            self.looks.append((t,) + projection.pixel_ray_ned(1, 1, 2, 2, 90.0, *attitude))

    def slew_dps(self, t):
        """How fast the camera's view was turning just before t (deg/s)"""
        rate = 0.0
        last = None
        for look in self.looks:
            if last is not None and t - SLEW_WINDOW_S <= look[0] <= t and look[0] - last[0] > 0.02:
                dot = sum(a * b for a, b in zip(look[1:], last[1:]))
                angle = math.degrees(math.acos(max(-1.0, min(1.0, dot))))
                rate = max(rate, angle / (look[0] - last[0]))
            if last is None or look[0] > last[0]:
                last = look
        return rate

    def model_ground(self, lat, lon):
        h = self.model.height(lat, lon)
        return None if h is None else h + self.model_offset

    def ground_height(self, t):
        """Terrain height AMSL under the vehicle: the autopilot's terrain
        data if it has any, else the height of home."""
        if self.terrain is not None and t - self.terrain[0] <= VEHICLE_STALE_S:
            return self.terrain[1]
        if self.position is not None:
            return self.position[3] - self.position[4]
        return None

    def attitude(self, t):
        """Camera roll, pitch and earth-frame yaw in degrees, or None"""
        if self.gimbal is None:
            return None
        gt, g = self.gimbal
        if t - gt > GIMBAL_STALE_S:
            return None
        try:
            angles = list(projection.quaternion_to_euler(g.q))
        except ValueError:
            return None
        dt = max(0.0, min(EXTRAPOLATE_S, t - gt))
        rates = (g.angular_velocity_x, g.angular_velocity_y, g.angular_velocity_z)
        for i, rate in enumerate(rates):
            if math.isfinite(rate):
                angles[i] += rate * dt
        roll, pitch, yaw = angles
        explicit = g.flags & (mavlink.GIMBAL_DEVICE_FLAGS_YAW_IN_VEHICLE_FRAME |
                              mavlink.GIMBAL_DEVICE_FLAGS_YAW_IN_EARTH_FRAME)
        earth = bool(g.flags & mavlink.GIMBAL_DEVICE_FLAGS_YAW_IN_EARTH_FRAME or
                     (not explicit and g.flags & mavlink.GIMBAL_DEVICE_FLAGS_YAW_LOCK))
        if not earth:
            if self.vehicle_yaw is None:
                return None
            vt, vyaw, vrate = self.vehicle_yaw
            if t - vt > VEHICLE_STALE_S:
                return None
            yaw += vyaw + vrate * max(0.0, min(EXTRAPOLATE_S, t - vt))
        yaw_deg = (math.degrees(yaw) + 180.0) % 360.0 - 180.0
        return math.degrees(roll), math.degrees(pitch), yaw_deg

    def project(self, t, x, y, width, height, hfov_deg, ground=None):
        """The projection.Hit on the ground of pixel x,y of a width x
        height image, with the camera's turn rate as its slew_dps"""
        if self.position is None or t - self.position[0] > VEHICLE_STALE_S:
            return None
        attitude = self.attitude(t)
        if attitude is None:
            return None
        _, lat, lon, alt, _ = self.position
        hit = None
        self.used_terrain = True
        if ground is None and self.model is not None and self.model_offset is not None:
            hit = projection.project_ray(x, y, width, height, hfov_deg,
                                         lat, lon, alt, *attitude, self.model_ground)
        if hit is None:
            if ground is None:
                # no terrain model here: a level plane under the vehicle
                flat = self.ground_height(t)
                self.used_terrain = (self.terrain is not None and
                                     t - self.terrain[0] <= VEHICLE_STALE_S)
                ground = lambda lat, lon: flat      # noqa: E731
            hit = projection.project_ray(x, y, width, height, hfov_deg,
                                         lat, lon, alt, *attitude, ground)
        if hit is not None:
            hit.slew_dps = self.slew_dps(t)
        return hit


class Reading:
    """One projected hot point and how far out it may be"""

    def __init__(self, t, lat, lon, alt, temp, flat=False, elevation_deg=90.0,
                 slant_m=0.0, bearing_deg=0.0, slew_dps=0.0):
        self.t = t
        self.lat = lat
        self.lon = lon
        self.alt = alt
        self.temp = temp
        self.flat = flat
        self.elevation_deg = elevation_deg
        self.bearing_deg = bearing_deg
        self.slew_dps = slew_dps
        pointing = math.hypot(POINTING_DEG, slew_dps * PAIRING_S)
        self.along_m, self.across_m = projection.reading_sigma(
            slant_m, elevation_deg, pointing)
        self.steep = elevation_deg >= LOW_ANGLE_DEG
        self.weight = 1.0 / max(self.along_m, 1.0) ** 2

    def reaches(self, lat, lon, margin=GROUP_RADIUS_M):
        """How far a position is from this reading as a fraction of its
        error ellipse: up to 1 is inside"""
        along, across = projection.along_across(self.lat, self.lon, self.bearing_deg, lat, lon)
        return math.hypot(along / (FAR_SIGMAS * self.along_m + margin),
                          across / (FAR_SIGMAS * self.across_m + margin))


class Group:
    """Hotspot readings of one heat source.

    far: only seen from a low angle so far. Its position is then that of
    its low readings and `best` is the most accurate of them."""

    def __init__(self, number, r):
        self.number = number
        self.lat = r.lat
        self.lon = r.lon
        self.alt = r.alt
        self.max_c = r.temp
        self.count = 0
        self.first_t = r.t
        self.source_t = r.t
        self.spread_m = 0.0
        self.max_elevation = None
        self.max_slew = 0.0
        self.far = not r.steep
        self.merged_into = None
        self.weight = 0.0
        self.placed = 0             # readings that set the position
        self.flat = 0               # of those, the ones with no terrain data
        self.best = None
        self.add(r)

    def add(self, r):
        self.count += 1
        self.max_c = max(self.max_c, r.temp)
        self.last_t = r.t
        self.max_slew = max(self.max_slew, r.slew_dps)
        if self.max_elevation is None or r.elevation_deg > self.max_elevation:
            self.max_elevation = r.elevation_deg
        self.changed = True
        if r.steep and self.far:
            # the first good look at it replaces what was seen from afar
            self.far = False
            self.weight = 0.0
            self.placed = self.flat = 0
            self.spread_m = 0.0
            self.best = None
        elif self.far == r.steep:
            return          # a low reading does not move a placed group
        if self.best is None or r.along_m < self.best.along_m:
            self.best = r
        self.placed += 1
        self.flat += 1 if r.flat else 0
        self.weight += r.weight
        f = r.weight / self.weight
        self.lat += (r.lat - self.lat) * f
        dlon = (r.lon - self.lon + 180.0) % 360.0 - 180.0
        self.lon = (self.lon + dlon * f + 180.0) % 360.0 - 180.0
        self.alt += (r.alt - self.alt) * f
        self.spread_m = max(self.spread_m,
                            projection.gps_distance(self.lat, self.lon, r.lat, r.lon))

    def absorb(self, other):
        """Take over a far group that turns out to be this source"""
        other.merged_into = self.number
        other.changed = True
        self.count += other.count
        self.max_c = max(self.max_c, other.max_c)
        self.first_t = min(self.first_t, other.first_t)
        self.last_t = max(self.last_t, other.last_t)
        self.max_elevation = max(self.max_elevation, other.max_elevation)
        self.max_slew = max(self.max_slew, other.max_slew)
        self.changed = True

    def accuracy_m(self):
        """About how far out the position may be. Readings share most of
        their pointing error, so more of them do not shrink it: it is the
        typical error of one, with the better ones counting for more."""
        return math.sqrt(self.placed / self.weight)

    def as_dict(self):
        d = {'number': self.number, 'lat': self.lat, 'lon': self.lon,
             'alt': self.alt, 'max_c': self.max_c, 'count': self.count,
             'first_t': self.first_t, 'source_t': self.source_t,
             'last_t': self.last_t,
             'spread_m': self.spread_m, 'approximate': self.flat * 2 > self.placed,
             'max_elevation': self.max_elevation, 'max_slew_dps': self.max_slew,
             'acc_m': self.accuracy_m(), 'far': self.far}
        if self.far:
            # the error ellipse of its best reading: half-lengths along
            # and across the direction it was seen in
            d.update(along_m=FAR_SIGMAS * self.best.along_m,
                     across_m=FAR_SIGMAS * self.best.across_m,
                     bearing_deg=self.best.bearing_deg)
        if self.merged_into is not None:
            d['merged_into'] = self.merged_into
        return d


class Hotspots:
    """Threshold hotspots of one flight.

    width, height and hfov_deg describe the raw thermal image the
    reported point is a fraction of.
    """

    def __init__(self, threshold_c, width=640, height=512, hfov_deg=24.0,
                 ground=None):
        self.threshold_c = threshold_c
        self.width = width
        self.height = height
        self.hfov_deg = hfov_deg
        self.ground = ground
        self.groups = []
        self.newest = {}
        self.seen = {}
        self.points = 0
        self.unprojected = 0

    def _fresh(self, source, msg):
        """False for a repeat or a late frame from another link"""
        frame = (msg.time_boot_ms, msg.max, msg.max_point_x, msg.max_point_y)
        seen = self.seen.setdefault(source, deque(maxlen=REMEMBER_FRAMES))
        if frame in seen:
            return False
        newest = self.newest.get(source)
        if newest is not None:
            behind = (newest - msg.time_boot_ms) & 0xFFFFFFFF
            if 0 < behind <= LATE_MS:
                return False
        seen.append(frame)
        self.newest[source] = msg.time_boot_ms
        return True

    def handle(self, t, sysid, compid, msg, pose):
        """Take a CAMERA_THERMAL_RANGE; returns the group it joined"""
        if self.threshold_c <= 0 or msg.camera_device_id != 0:
            return None
        if not self._fresh((sysid, compid, msg.stream_id), msg):
            return None
        values = (msg.max, msg.max_point_x, msg.max_point_y)
        if not all(math.isfinite(v) for v in values):
            return None
        if msg.max <= self.threshold_c:
            return None
        if not (0.0 <= msg.max_point_x <= 1.0 and 0.0 <= msg.max_point_y <= 1.0):
            return None
        hit = pose.project(t, msg.max_point_x * self.width,
                           msg.max_point_y * self.height,
                           self.width, self.height, self.hfov_deg, self.ground)
        if hit is None:
            self.unprojected += 1
            return None
        self.points += 1
        return self.add_reading(Reading(
            t, hit.lat, hit.lon, hit.alt, msg.max, not pose.used_terrain,
            hit.elevation_deg, hit.slant_m, hit.bearing_deg, hit.slew_dps))

    def add_reading(self, r):
        """Put a reading in the group it belongs to, or a new one"""
        live = [g for g in self.groups if g.merged_into is None]
        placed = [g for g in live if not g.far]
        far = [g for g in live if g.far]
        best = None
        if r.steep:
            best_d = GROUP_RADIUS_M
            for g in placed:
                d = projection.gps_distance(g.lat, g.lon, r.lat, r.lon)
                if d <= best_d:
                    best, best_d = g, d
            if best is None:
                # a far group it lies inside the ellipse of becomes this
                best_d = 1.0
                for g in far:
                    d = g.best.reaches(r.lat, r.lon)
                    if d <= best_d:
                        best, best_d = g, d
        else:
            # along its view the reading may be well out: any group
            # inside its ellipse will do, a placed one first
            for candidates in (placed, far):
                best_d = 1.0
                for g in candidates:
                    d = r.reaches(g.lat, g.lon)
                    if d <= best_d:
                        best, best_d = g, d
                if best is not None:
                    break
        if best is None:
            best = Group(len(self.groups) + 1, r)
            self.groups.append(best)
        else:
            best.add(r)
        if not best.far:
            for g in far:
                if g is not best and g.best.reaches(best.lat, best.lon) <= 1.0:
                    best.absorb(g)
        return best
