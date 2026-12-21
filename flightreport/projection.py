"""Where on the ground a pixel of the camera's image is.

A pinhole model with no lens distortion, giving the same answer as
MAVProxy's camera_projection for an undistorted camera over level
ground.
"""
import math

EARTH_RADIUS_M = 6378100.0


def quaternion_to_euler(q):
    """MAVLink w,x,y,z quaternion to roll, pitch, yaw in radians, with
    zero roll chosen at +/-90 degrees of pitch."""
    if q is None or len(q) != 4 or not all(math.isfinite(v) for v in q):
        raise ValueError('invalid quaternion')
    w, x, y, z = q
    sin_pitch = max(-1.0, min(1.0, 2.0 * (w * y - z * x)))
    pitch = math.asin(sin_pitch)
    if abs(sin_pitch) > 1.0 - 1.0e-7:
        return 0.0, pitch, 2.0 * math.atan2(z, w)
    roll = math.atan2(2.0 * (w * x + y * z), 1.0 - 2.0 * (x * x + y * y))
    yaw = math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z))
    return roll, pitch, yaw


def gps_offset(lat, lon, east, north):
    """Position east and north metres from lat, lon (degrees)"""
    bearing = math.atan2(east, north)
    dr = math.hypot(east, north) / EARTH_RADIUS_M
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)
    lat2 = math.asin(math.sin(lat1) * math.cos(dr) +
                     math.cos(lat1) * math.sin(dr) * math.cos(bearing))
    lon2 = lon1 + math.atan2(math.sin(bearing) * math.sin(dr) * math.cos(lat1),
                             math.cos(dr) - math.sin(lat1) * math.sin(lat2))
    return math.degrees(lat2), (math.degrees(lon2) + 180.0) % 360.0 - 180.0


def gps_distance(lat1, lon1, lat2, lon2):
    """Metres between two positions"""
    lat1, lon1, lat2, lon2 = map(math.radians, (lat1, lon1, lat2, lon2))
    a = (math.sin(0.5 * (lat2 - lat1)) ** 2 +
         math.sin(0.5 * (lon2 - lon1)) ** 2 * math.cos(lat1) * math.cos(lat2))
    return EARTH_RADIUS_M * 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def pixel_ray_ned(x, y, width, height, hfov_deg, roll_deg, pitch_deg, yaw_deg):
    """Unit-forward ray through pixel x,y (from the top left) as north,
    east, down. Pitch 0 looks at the horizon, -90 straight down; yaw is
    clockwise from north; positive roll is right side down."""
    f = 0.5 * width / math.tan(math.radians(hfov_deg) * 0.5)
    # camera forward, right, down
    b = (1.0, (x - 0.5 * width) / f, (y - 0.5 * height) / f)
    cr, sr = math.cos(math.radians(roll_deg)), math.sin(math.radians(roll_deg))
    cp, sp = math.cos(math.radians(pitch_deg)), math.sin(math.radians(pitch_deg))
    cy, sy = math.cos(math.radians(yaw_deg)), math.sin(math.radians(yaw_deg))
    north = (cp * cy * b[0] + (sr * sp * cy - cr * sy) * b[1] +
             (cr * sp * cy + sr * sy) * b[2])
    east = (cp * sy * b[0] + (sr * sp * sy + cr * cy) * b[1] +
            (cr * sp * sy - sr * cy) * b[2])
    down = -sp * b[0] + sr * cp * b[1] + cr * cp * b[2]
    return north, east, down


class Hit:
    """Where a pixel's ray meets the ground"""

    def __init__(self, lat, lon, alt, slant_m, elevation_deg, bearing_deg):
        self.lat = lat
        self.lon = lon
        self.alt = alt
        self.slant_m = slant_m              # camera to ground along the ray
        self.elevation_deg = elevation_deg  # of the ray below the horizon
        self.bearing_deg = bearing_deg      # of the ray, clockwise from north


# steps along the ray: short enough not to jump a rise in 30 m terrain data
STEP_MIN_M = 10.0
STEP_MAX_M = 30.0


def project_ray(x, y, width, height, hfov_deg, lat, lon, alt_amsl,
                roll_deg, pitch_deg, yaw_deg, ground, max_range=10000.0):
    """The Hit of a pixel's ray on the terrain, or None.

    ground(lat, lon) gives the terrain height AMSL, or None if unknown.
    The ray is walked out from the camera, so a ridge in front of a
    valley is what it hits.
    """
    if width <= 0 or height <= 0 or not 0.0 < hfov_deg < 180.0:
        return None
    base = ground(lat, lon)
    if base is None or not math.isfinite(base) or alt_amsl <= base:
        return None
    north, east, down = pixel_ray_ned(x, y, width, height, hfov_deg,
                                      roll_deg, pitch_deg, yaw_deg)
    length = math.sqrt(north * north + east * east + down * down)
    north, east, down = north / length, east / length, down / length
    if down <= 1.0e-6:
        return None             # at or above the horizon

    def clearance(s):
        """Height of the ray above the ground s metres along it"""
        at = gps_offset(lat, lon, east * s, north * s)
        g = ground(at[0], at[1])
        if g is None or not math.isfinite(g):
            return None
        return alt_amsl - down * s - g

    s0, c0 = 0.0, alt_amsl - base
    while True:
        # no further than half way to where level ground would be
        s1 = s0 + max(STEP_MIN_M, min(STEP_MAX_M, 0.5 * c0 / down))
        if s1 > max_range:
            return None
        c1 = clearance(s1)
        if c1 is None:
            return None
        if c1 <= 0.0:
            break
        s0, c0 = s1, c1
    for _ in range(8):
        mid = 0.5 * (s0 + s1)
        c = clearance(mid)
        if c is None:
            return None
        if c > 0.0:
            s0, c0 = mid, c
        else:
            s1, c1 = mid, c
    s = s0 + (s1 - s0) * c0 / (c0 - c1) if c0 > c1 else s1
    hit = gps_offset(lat, lon, east * s, north * s)
    return Hit(hit[0], hit[1], alt_amsl - down * s, s,
               math.degrees(math.asin(min(1.0, down))),
               math.degrees(math.atan2(east, north)) % 360.0)


def project_pixel(x, y, width, height, hfov_deg, lat, lon, alt_amsl,
                  roll_deg, pitch_deg, yaw_deg, ground, max_range=10000.0):
    """Ground (lat, lon, alt AMSL) seen at a pixel, or None"""
    hit = project_ray(x, y, width, height, hfov_deg, lat, lon, alt_amsl,
                      roll_deg, pitch_deg, yaw_deg, ground, max_range)
    return None if hit is None else (hit.lat, hit.lon, hit.alt)


def reading_sigma(slant_m, elevation_deg, pointing_deg):
    """One-sigma ground error of a reading (along, across the view) in
    metres, for a pointing error of pointing_deg. Along the view a
    shallow ray spreads the error out by 1 / sin(elevation)."""
    across = slant_m * math.radians(pointing_deg)
    return across / max(math.sin(math.radians(elevation_deg)), 1.0e-3), across


def along_across(lat, lon, bearing_deg, lat2, lon2):
    """Offset in metres of the second position from the first, along and
    to the right of a bearing"""
    north = math.radians(lat2 - lat) * EARTH_RADIUS_M
    dlon = (lon2 - lon + 180.0) % 360.0 - 180.0
    east = math.radians(dlon) * EARTH_RADIUS_M * math.cos(math.radians(lat))
    c, sn = math.cos(math.radians(bearing_deg)), math.sin(math.radians(bearing_deg))
    return north * c + east * sn, east * c - north * sn
