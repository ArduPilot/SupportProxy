"""Builders for flight report tests: tlog records, raw thermal
recordings and a stand-in for the splat tools."""
import json
import math
import os
import struct
import sys

from pymavlink.dialects.v20 import all as mavlink

COPTER_AUTO, COPTER_GUIDED, COPTER_RTL, COPTER_CIRCLE = 3, 4, 6, 7
LAT0, LON0 = -35.3632620, 149.1652370
HOME_ALT = 584.0
TILE = 'S36E149'      # the terrain tile LAT0, LON0 is in
M_PER_DEG = 111319.5
# seconds per lap; not a whole number of position reports, so no position repeats
LAP_S = 61.37


class TlogWriter:
    """MAVLink messages as the proxy writes them to a tlog"""

    def __init__(self):
        self.mav = mavlink.MAVLink(None)
        self.data = bytearray()

    def add(self, usec, msg, sysid=1, compid=1):
        self.mav.srcSystem = sysid
        self.mav.srcComponent = compid
        self.data += int(usec).to_bytes(8, 'big') + msg.pack(self.mav)

    def heartbeat(self, usec, mode, armed=True, vehicle=mavlink.MAV_TYPE_QUADROTOR):
        base = mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED
        if armed:
            base |= mavlink.MAV_MODE_FLAG_SAFETY_ARMED
        self.add(usec, mavlink.MAVLink_heartbeat_message(
            vehicle, mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, base, mode, 0, 3))

    def position(self, usec, lat, lon, rel=100.0):
        self.add(usec, mavlink.MAVLink_global_position_int_message(
            int(usec // 1000) & 0xFFFFFFFF, int(round(lat * 1e7)), int(round(lon * 1e7)),
            int((HOME_ALT + rel) * 1000), int(rel * 1000), 0, 0, 0, 0))

    def gimbal_down(self, usec, flags=mavlink.GIMBAL_DEVICE_FLAGS_YAW_IN_VEHICLE_FRAME,
                    q=(math.sqrt(0.5), 0.0, -math.sqrt(0.5), 0.0)):
        nan = float('nan')
        self.add(usec, mavlink.MAVLink_gimbal_device_attitude_status_message(
            0, 0, 0, flags, list(q), nan, nan, nan, 0), compid=154)

    def gimbal_at(self, usec, pitch_deg, yaw_deg):
        """Gimbal attitude with an earth-frame yaw"""
        p, y = math.radians(pitch_deg) / 2, math.radians(yaw_deg) / 2
        q = (math.cos(y) * math.cos(p), -math.sin(y) * math.sin(p),
             math.cos(y) * math.sin(p), math.sin(y) * math.cos(p))
        self.gimbal_down(usec, mavlink.GIMBAL_DEVICE_FLAGS_YAW_IN_EARTH_FRAME, q)

    def attitude(self, usec, yaw=0.0):
        self.add(usec, mavlink.MAVLink_attitude_message(0, 0, 0, yaw, 0, 0, 0))

    def thermal(self, usec, boot_ms, max_c, x=0.5, y=0.5):
        self.add(usec, mavlink.MAVLink_camera_thermal_range_message(
            boot_ms, 2, 0, max_c, x, y, 20.0, 0.1, 0.1), compid=100)

    def detection(self, usec, boot_ms, object_id, lat, lon, peak=180.0, flags=1):
        nan = float('nan')
        payload = struct.pack('<BBHHBxQIIiif5f6f', 1, 0, 1, flags, 255, int(usec), boot_ms,
                              object_id, int(round(lat * 1e7)), int(round(lon * 1e7)),
                              HOME_ALT, nan, nan, nan, nan, nan,
                              peak, 12.75, nan, nan, nan, nan)
        self.add(usec, mavlink.MAVLink_data96_message(
            68, len(payload), list(payload) + [0] * (96 - len(payload))), compid=100)


def circle_point(i, n, radius=100.0, lat0=LAT0, lon0=LON0):
    a = 2 * math.pi * i / n
    lat = lat0 + radius * math.cos(a) / M_PER_DEG
    lon = lon0 + radius * math.sin(a) / (M_PER_DEG * math.cos(math.radians(lat0)))
    return lat, lon


def flight_tlog(start_usec, orbit_s=120, hot=150.0, end_mode=COPTER_AUTO, detect=True):
    """A copter flight: AUTO for 20 s, then CIRCLE about LAT0,LON0 for
    orbit_s with the gimbal on a hot source at the centre, then
    end_mode for 20 s. Returns (TlogWriter, orbit start usec, orbit end
    usec, [(usec, lat_e7, lon_e7)] positions at 5 Hz)."""
    w = TlogWriter()
    positions = []
    total = 20 + orbit_s + 20
    orbit_start = start_usec + 20 * 1000000
    orbit_end = orbit_start + orbit_s * 1000000
    for tick in range(total * 5):
        usec = start_usec + tick * 200000
        sec = tick / 5.0
        if sec < 20:
            mode = COPTER_AUTO
            lat, lon = circle_point(0, 1, radius=100.0 + (20 - sec) * 15)
        elif sec < 20 + orbit_s:
            mode = COPTER_CIRCLE
            lat, lon = circle_point(sec - 20, LAP_S)
        else:
            mode = end_mode
            lat, lon = circle_point(0, 1, radius=100.0 + (sec - 20 - orbit_s) * 15)
        if tick % 5 == 0:
            w.heartbeat(usec, mode)
        w.position(usec, lat, lon)
        positions.append((usec, int(round(lat * 1e7)), int(round(lon * 1e7))))
        in_orbit = mode == COPTER_CIRCLE
        if in_orbit:
            # 100 m out and 100 m up, looking at the centre
            w.gimbal_at(usec + 1000, -45.0, (sec - 20) * 360.0 / LAP_S + 180.0)
        else:
            w.gimbal_down(usec + 1000)
        w.attitude(usec + 2000)
        w.thermal(usec + 3000, tick * 200, hot if in_orbit else 30.0)
        if detect and in_orbit and tick % 5 == 0:
            w.detection(usec + 4000, tick * 200, 1, LAT0, LON0,
                        flags=1 if sec == 20 else 0)
    return w, orbit_start, orbit_end, positions


def _size(n):
    return b'\x01' + n.to_bytes(7, 'big')


def _el(ident, payload):
    return ident + _size(len(payload)) + payload


EBML_ID = bytes.fromhex('1a45dfa3')
SEGMENT_UNKNOWN = bytes.fromhex('1853806701ffffffffffffff')
INFO_ID = bytes.fromhex('1549a966')
TRACKS_ID = bytes.fromhex('1654ae6b')
CLUSTER_ID = bytes.fromhex('1f43b675')


def mkv_header(tag=b'track'):
    return (_el(EBML_ID, b'\x42\x82\x88matroska') + SEGMENT_UNKNOWN +
            _el(INFO_ID, b'\x2a\xd7\xb1\x83\x0f\x42\x40') + _el(TRACKS_ID, tag))


def mkv_cluster(ticks, meta, frame=b'\x00' * 64):
    block = _el(b'\xa1', b'\x81\x00\x00\x00' + frame)
    more = _el(b'\xa6', _el(b'\xee', b'\x02') + _el(b'\xa5', json.dumps(meta).encode()))
    group = _el(b'\xa0', block + _el(b'\x75\xa1', more))
    return _el(CLUSTER_ID, _el(b'\xe7', ticks.to_bytes(4, 'big')) + group)


def frame_meta(utc_us, lat_e7, lon_e7, age_ms=40):
    return {'schema': 'apcg.thermal.v1', 'hfov_deg': 24.2,
            'telemetry': {'utc_us': utc_us,
                          'position': {'lat_e7': lat_e7, 'lon_e7': lon_e7,
                                       'age_ms': age_ms}}}


def flight_mkv(positions, clock_offset_us, first=0, last=None, tag=b'track', extra=None):
    """A recording with one frame per position from first to last. The
    camera's clock is clock_offset_us behind the tlog's. extra(i, cam
    time) gives more metadata for a frame."""
    out = bytearray(mkv_header(tag))
    for i, (usec, lat, lon) in enumerate(positions[first:last]):
        cam = usec + 40000 - clock_offset_us
        meta = frame_meta(cam, lat, lon)
        if extra is not None:
            meta.update(extra(first + i, cam) or {})
        out += mkv_cluster((first + i) * 200, meta)
    return bytes(out)


FAKE_TOOLS = {
    'extract_frames.py': '''
import os, sys
assert os.path.getsize(sys.argv[1]) > 0
os.makedirs(sys.argv[2])
print('extracted', sys.argv[sys.argv.index('--lat') + 1], ' '.join(sys.argv[5:]))
if os.environ.get('FAKE_SPLAT_FAIL') == 'extract':
    sys.exit('no frames see the target')
''',
    'sfm.py': 'import sys\nprint("mapped", sys.argv[1:])\n',
    'apply_trim.py': '''
import os, sys
if os.environ.get('FAKE_SPLAT_FAIL') == 'pretrim':
    sys.exit('not a calibration')
print('pretrimmed', os.path.basename(sys.argv[2]))
''',
    'telemetry_trim.py': '''
import json, os, sys
a = sys.argv
if os.environ.get('FAKE_SPLAT_FAIL') == 'trim':
    sys.exit('too few frames')
print('trim', a[1:])
json.dump({'schema': 'apcg.calibration.v1',
           'camera_model': a[a.index('--camera-model') + 1],
           'lenses': {'thermal': {'status': 'caution', 'focal_scale': 1.02,
                                  'trim_deg': {'roll': 1.0, 'tilt': -0.5, 'pan': 4.0}}}},
          open(a[a.index('--out') + 1], 'w'))
''',
    'train.py': '''
import os, sys, time
time.sleep(float(os.environ.get('FAKE_SPLAT_TRAIN_S', '0')))
os.makedirs(os.path.join(sys.argv[1], 'splat'))
''',
    'export_web.py': '''
import gzip, json, os, sys
out = os.path.join(sys.argv[2], sys.argv[3])
os.makedirs(out)
with gzip.open(os.path.join(out, 'splat.spz'), 'wb') as f:
    f.write(b'splat' * 100)
with open(os.path.join(out, 'meta.json'), 'w') as f:
    json.dump({'title': 'test splat'}, f)
''',
}


def fake_agent(tmp_path, slots=1):
    """Install stand-in splat tools and an agent config; returns the
    host entry for flightreport.json and the config path."""
    tools = tmp_path / 'tools'
    tools.mkdir()
    for name, body in FAKE_TOOLS.items():
        (tools / name).write_text(body)
    cfg = tmp_path / 'agent.json'
    cfg.write_text(json.dumps({
        'splat_dir': str(tools), 'python': sys.executable,
        'jobs_dir': str(tmp_path / 'gpujobs'), 'min_free_mb': 0,
        'calibration_dir': str(tmp_path / 'calibration'),
        'slots': [{'gpu': str(i)} for i in range(slots)], 'timeout_s': 60}))
    agent = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         'flightreport', 'gpu', 'agent.py')
    return {'name': 'fake', 'command': [sys.executable, agent]}, str(cfg)
