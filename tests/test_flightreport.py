"""Flight report service: tlog following, detections, hotspots, orbits,
video cutting, the job agent and the whole chain on a synthetic flight.
No network and no GPU are used."""
import calendar
import hashlib
import json
import math
import io
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import quote

import numpy as np
import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
for _p in (_REPO_ROOT, os.path.dirname(os.path.abspath(__file__))):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import flightreport_util as util  # noqa: E402
from flightreport import (clocksync, config, detections, hotspots, jobs,  # noqa: E402
                          mission, mkv, modes, monitor, projection, publish,
                          recordings,
                          store, supervisor, terrain, tlogfollow, video)
from pymavlink.dialects.v20 import all as mavlink  # noqa: E402

T0 = 1796000000 * 1000000
DATE = '2026-11-30'
PORT2 = 21006


def write_log(base, name, data, port2=PORT2):
    d = base / 'logs' / str(port2) / DATE
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(data)
    return d / name


# tlog follower

def test_parser_partial_record_and_garbage():
    w = util.TlogWriter()
    for i in range(5):
        w.heartbeat(T0 + i * 1000000, util.COPTER_AUTO)
    data = bytes(w.data)
    p = tlogfollow.TlogParser()
    cut = len(data) - 7
    first = list(p.feed(data[:cut]))
    assert len(first) == 4 and p.pending() > 0
    assert len(list(p.feed(data[cut:]))) == 1
    # junk between records is skipped and framing recovers
    p = tlogfollow.TlogParser()
    got = list(p.feed(data[:len(data) // 5] + b'\x00junk\xff' * 3 + data[len(data) // 5:]))
    assert len(got) == 5 and p.skipped > 0


def test_parser_wide_sysid_frame_keeps_framing():
    w = util.TlogWriter()
    w.heartbeat(T0, util.COPTER_AUTO)
    normal = bytes(w.data)
    frame = bytearray(normal[8:])
    # the proxy's SYSID32 frames carry three more header bytes
    wide = bytes([frame[0], frame[1], frame[2] | tlogfollow.SYSID32]) + bytes(frame[3:6]) + \
        b'\x01\x02\x03' + bytes(frame[6:])
    assert tlogfollow.frame_length(wide, 0) == len(frame) + 3
    data = normal + (T0 + 1).to_bytes(8, 'big') + wide + normal
    p = tlogfollow.TlogParser()
    got = [m.get_type() for _, m in p.feed(data)]
    assert got.count('HEARTBEAT') >= 2 and p.skipped == 0


def test_follower_orders_by_content_and_follows(tmp_path):
    a = util.TlogWriter()
    a.heartbeat(T0, util.COPTER_AUTO)
    b = util.TlogWriter()
    b.heartbeat(T0 + 60000000, util.COPTER_GUIDED)
    # the later session has the name that sorts first
    write_log(tmp_path, '2026_11_30_10:00:00.tlog', bytes(b.data))
    first = write_log(tmp_path, '2026_11_30_11:00:00.tlog', bytes(a.data))
    old = time.time() - 60
    os.utime(first, (old, old))
    f = tlogfollow.TlogFollower(str(tmp_path / 'logs' / str(PORT2)))
    assert [m.custom_mode for _, m in f.poll()] == [util.COPTER_AUTO, util.COPTER_GUIDED]
    # more arrives in the newest file
    b2 = util.TlogWriter()
    b2.heartbeat(T0 + 61000000, util.COPTER_RTL)
    with open(tmp_path / 'logs' / str(PORT2) / DATE / '2026_11_30_10:00:00.tlog', 'ab') as fh:
        fh.write(bytes(b2.data))
    assert [m.custom_mode for _, m in f.poll()] == [util.COPTER_RTL]
    # a restart from the saved position reads nothing twice
    path, offset = f.position()
    g = tlogfollow.TlogFollower(str(tmp_path / 'logs' / str(PORT2)), path, offset)
    assert list(g.poll()) == []


def test_follower_start_time_skips_older_sessions(tmp_path):
    a = util.TlogWriter()
    a.heartbeat(T0, util.COPTER_AUTO)
    b = util.TlogWriter()
    b.heartbeat(T0 + 60000000, util.COPTER_GUIDED)
    write_log(tmp_path, '2026_11_30_10:00:00.tlog', bytes(a.data))
    write_log(tmp_path, '2026_11_30_11:00:00.tlog', bytes(b.data))
    f = tlogfollow.TlogFollower(str(tmp_path / 'logs' / str(PORT2)),
                                start_usec=T0 + 60000000)
    assert [m.custom_mode for _, m in f.poll()] == [util.COPTER_GUIDED]


# detections

def data96(usec, boot_ms, object_id, lat, lon, peak=180.0, flags=1):
    w = util.TlogWriter()
    w.detection(usec, boot_ms, object_id, lat, lon, peak, flags)
    p = tlogfollow.TlogParser()
    return next(p.feed(bytes(w.data)))[1]


def test_detection_decode_and_lifecycle():
    msg = data96(T0, 1000, 3, -35.3632621, 149.1652374, 182.4)
    det = detections.decode(msg)
    assert det['object_id'] == 3 and det['type'] == detections.TYPE_HEAT_SOURCE
    assert abs(det['lat'] + 35.3632621) < 1e-7 and abs(det['peak_c'] - 182.4) < 1e-3
    assert det['h_acc'] is None and abs(det['gap_c'] - 12.75) < 1e-6
    tracks = detections.DetectionTracks()
    tr = tracks.handle(100.0, 1, 100, msg)
    tracks.handle(101.0, 1, 100, data96(T0, 2000, 3, -35.3632, 149.1652, 190.0, 0))
    assert tr.count == 2 and tr.max_peak_c > 189 and tr.state() == 'tracked'
    # a lost report repeats the last sighting: not a sighting, not a restart
    tracks.handle(105.0, 1, 100, data96(T0, 2000, 3, -35.3632, 149.1652, 190.0, 2))
    assert tr.count == 2 and tr.state() == 'lost' and len(tracks.tracks) == 1
    # found again under the same id
    tracks.handle(106.0, 1, 100, data96(T0, 9000, 3, -35.3632, 149.1652, 150.0, 0))
    assert tr.count == 3 and tr.state() == 'tracked'
    tracks.idle(200.0)
    assert tr.state() == 'silent'
    # the camera restarts and counts from 1 again: a new track
    retired = tracks.handle(300.0, 1, 100, data96(T0, 9000000, 7, -35.3, 149.1))
    retired.changed = False
    other = tracks.handle(400.0, 1, 100, data96(T0, 500, 7, -35.4, 149.2))
    assert retired.changed and retired.state() == 'silent' and other.state() == 'tracked'
    assert len(tracks.tracks) == 3 and other.number == 3


def test_detection_rejects_other_data96():
    msg = data96(T0, 1000, 3, -35.36, 149.16)
    msg.type = 71
    assert detections.decode(msg) is None
    msg = data96(T0, 1000, 3, 0.0, 0.0)
    assert detections.decode(msg) is None


# projection and hotspots

def test_projection_nadir_and_oblique():
    flat = lambda lat, lon: 584.0  # noqa: E731
    hit = projection.project_pixel(320, 256, 640, 512, 24.0, util.LAT0, util.LON0,
                                   684.0, 0, -90, 0, flat)
    assert projection.gps_distance(hit[0], hit[1], util.LAT0, util.LON0) < 0.01
    # 45 degrees down looking east from 100 m: 100 m east
    hit = projection.project_pixel(320, 256, 640, 512, 24.0, util.LAT0, util.LON0,
                                   684.0, 0, -45, 90, flat)
    east = projection.gps_offset(util.LAT0, util.LON0, 100.0, 0.0)
    assert projection.gps_distance(hit[0], hit[1], east[0], east[1]) < 0.5
    # a pixel right of centre lands to the right of the view direction
    hit = projection.project_pixel(600, 256, 640, 512, 24.0, util.LAT0, util.LON0,
                                   684.0, 0, -45, 0, flat)
    assert hit[1] > util.LON0 and hit[0] > util.LAT0
    # a pixel below centre lands nearer
    near = projection.project_pixel(320, 500, 640, 512, 24.0, util.LAT0, util.LON0,
                                    684.0, 0, -45, 0, flat)
    centre = projection.project_pixel(320, 256, 640, 512, 24.0, util.LAT0, util.LON0,
                                      684.0, 0, -45, 0, flat)
    assert near[0] < centre[0]
    # above the horizon, or the camera below the ground: nothing
    assert projection.project_pixel(320, 256, 640, 512, 24.0, util.LAT0, util.LON0,
                                    684.0, 0, 5, 0, flat) is None
    assert projection.project_pixel(320, 256, 640, 512, 24.0, util.LAT0, util.LON0,
                                    500.0, 0, -45, 0, flat) is None


def test_projection_matches_mavproxy():
    cp = pytest.importorskip('MAVProxy.modules.lib.camera_projection')

    class Flat:
        def GetElevation(self, lat, lon):
            return 600.0

    import random
    rnd = random.Random(3)
    for _ in range(200):
        fov = rnd.uniform(15, 80)
        pitch, yaw = rnd.uniform(-90, -25), rnd.uniform(-180, 180)
        x, y = rnd.uniform(0, 640), rnd.uniform(0, 512)
        p = cp.CameraProjection(cp.CameraParams(xresolution=640, yresolution=512, FOV=fov),
                                elevation_model=Flat())
        a = p.get_latlonalt_for_pixel(x, y, util.LAT0, util.LON0, 700.0, 0, pitch, yaw)
        b = projection.project_pixel(x, y, 640, 512, fov, util.LAT0, util.LON0, 700.0,
                                     0, pitch, yaw, lambda la, lo: 600.0)
        assert (a is None) == (b is None)
        if a is not None:
            assert projection.gps_distance(a[0], a[1], b[0], b[1]) < 2.0


def read_all(data):
    return list(tlogfollow.TlogParser().feed(bytes(data)))


def test_hotspot_yaw_frames_and_grouping():
    for earth in (True, False):
        w = util.TlogWriter()
        w.position(T0, util.LAT0, util.LON0)
        if earth:
            w.gimbal_at(T0 + 1000, -45.0, 90.0)
            w.attitude(T0 + 2000, yaw=1.0)       # must be ignored
        else:
            # vehicle-frame yaw 0 with the vehicle heading east
            q = (math.cos(-math.pi / 8), 0.0, math.sin(-math.pi / 8), 0.0)
            w.gimbal_down(T0 + 1000, q=q)
            w.attitude(T0 + 2000, yaw=math.pi / 2)
        w.thermal(T0 + 3000, 1000, 150.0)
        w.thermal(T0 + 3000, 1000, 150.0)           # the same frame on a second link
        w.thermal(T0 + 4000, 900, 150.0)            # late
        w.thermal(T0 + 5000, 1200, 40.0)            # below the threshold
        w.thermal(T0 + 6000, 1400, 160.0, 0.52, 0.5)
        pose = hotspots.Pose()
        hs = hotspots.Hotspots(100.0, hfov_deg=24.0)
        for usec, msg in read_all(w.data):
            if msg.get_type() == 'CAMERA_THERMAL_RANGE':
                hs.handle(usec * 1e-6, 1, 100, msg, pose)
            else:
                pose.handle(usec * 1e-6, msg)
        assert hs.points == 2 and len(hs.groups) == 1
        g = hs.groups[0]
        east = projection.gps_offset(util.LAT0, util.LON0, 100.0, 0.0)
        assert projection.gps_distance(g.lat, g.lon, east[0], east[1]) < 3.0
        assert g.count == 2 and g.max_c == 160.0


def reading(east, north, elevation=60.0, height=100.0, temp=100.0, slew=0.0, bearing=0.0, t=0.0):
    """A hot point east and north of LAT0, LON0 seen from height metres up"""
    lat, lon = projection.gps_offset(util.LAT0, util.LON0, east, north)
    slant = height / math.sin(math.radians(elevation))
    return hotspots.Reading(t, lat, lon, 584.0, temp, False, elevation, slant, bearing, slew)


def off(group, east, north):
    at = projection.gps_offset(util.LAT0, util.LON0, east, north)
    return projection.gps_distance(group.lat, group.lon, at[0], at[1])


def test_hotspot_readings_weighted_by_angle_and_slew():
    # a shallow reading and one made while the camera turned count for less
    hs = hotspots.Hotspots(50.0)
    hs.add_reading(reading(0, 0, elevation=80))
    g = hs.add_reading(reading(0, 30, elevation=35))
    assert len(hs.groups) == 1 and g.count == 2 and off(g, 0, 0) < 4.0
    hs = hotspots.Hotspots(50.0)
    hs.add_reading(reading(0, 0, elevation=60))
    g = hs.add_reading(reading(0, 30, elevation=60, slew=60.0))
    assert off(g, 0, 0) < 1.0 and g.max_slew == 60.0
    # the accuracy is that of a typical reading, not shrunk by their number
    hs = hotspots.Hotspots(50.0)
    for i in range(50):
        g = hs.add_reading(reading(0, 0, elevation=45))
    one = projection.reading_sigma(100 / math.sin(math.radians(45)), 45, hotspots.POINTING_DEG)[0]
    assert g.as_dict()['acc_m'] == pytest.approx(one)
    assert 6.0 < one < 8.0


def test_hotspot_seen_from_far():
    # looking north at 12 degrees down from 100 m: a long ellipse
    hs = hotspots.Hotspots(50.0)
    far = hs.add_reading(reading(0, 0, elevation=12, bearing=0.0))
    d = far.as_dict()
    assert d['far'] and d['along_m'] > 150 and d['across_m'] < 50
    assert abs(d['bearing_deg']) < 1.0e-6
    # another low reading well along the same view is the same thing
    assert hs.add_reading(reading(0, 120, elevation=12)) is far
    # one out to the side is not
    side = hs.add_reading(reading(150, 0, elevation=12))
    assert side is not far and side.far and len(hs.groups) == 2
    # a steep reading inside the first ellipse replaces it
    g = hs.add_reading(reading(5, 100, elevation=70))
    assert g is far and not g.far and off(g, 5, 100) < 0.01 and g.count == 3
    assert 'along_m' not in g.as_dict()
    # low readings no longer move it, but are counted
    hs.add_reading(reading(0, -40, elevation=14))
    assert off(g, 5, 100) < 0.01 and g.count == 4


def test_hotspot_far_group_absorbed():
    # a placed group just outside a far one's ellipse leaves it be
    hs = hotspots.Hotspots(50.0)
    far = hs.add_reading(reading(0, -150, elevation=12, bearing=0.0))
    placed = hs.add_reading(reading(60, 0, elevation=70))
    assert placed is not far and far.far and far.merged_into is None
    # when its position moves inside, the far one becomes part of it
    assert hs.add_reading(reading(40, 0, elevation=70)) is placed
    assert far.merged_into == placed.number and placed.count == 3
    assert far.as_dict()['merged_into'] == placed.number
    # and takes no more readings
    assert hs.add_reading(reading(0, -150, elevation=12)) is placed


def test_far_and_merged_groups_not_listed():
    class Store:
        def hidden(self, fid):
            return {('hotspot', 4)}

        def items(self, fid, kind):
            return [{'number': 1, 'count': 9}, {'number': 2, 'count': 9, 'far': True},
                    {'number': 3, 'count': 9, 'merged_into': 1}, {'number': 4, 'count': 9}]

    # a merged group is gone for everyone; the operator sees the rest
    assert [h['number'] for h in publish.shown(Store(), 'f', 'hotspot', False)] == [1, 2, 4]
    listed = publish.shown(Store(), 'f', 'hotspot', True)
    assert [h['number'] for h in listed] == [1, 2]
    # one only seen from far is not on the public page
    assert [h['number'] for h in listed if publish.on_public_page(h)] == [1]
    assert not publish.on_public_page({'number': 5, 'count': 2})


def test_projection_over_terrain():
    # level at 584 m, with a 60 m ridge 150 to 190 m north
    def ridge(lat, lon):
        north = (lat - util.LAT0) * 111194.0
        return 644.0 if 150.0 < north < 190.0 else 584.0
    # 20 degrees down from 100 m: 275 m away on the level, but the ray is
    # 45 m up at the ridge and stops on its near face
    args = (320, 256, 640, 512, 24.0, util.LAT0, util.LON0, 684.0, 0, -20, 0)
    level = projection.project_ray(*args, lambda la, lo: 584.0)
    assert level.slant_m * math.cos(math.radians(20)) == pytest.approx(274.7, abs=0.5)
    assert level.elevation_deg == pytest.approx(20.0) and level.bearing_deg == pytest.approx(0.0)
    hit = projection.project_ray(*args, ridge)
    north = projection.gps_distance(hit.lat, hit.lon, util.LAT0, util.LON0)
    assert 149.0 < north < 151.0 and hit.alt > 620.0
    # steeper, it lands in front of the ridge as before
    hit = projection.project_ray(320, 256, 640, 512, 24.0, util.LAT0, util.LON0,
                                 684.0, 0, -45, 0, ridge)
    assert projection.gps_distance(hit.lat, hit.lon, util.LAT0, util.LON0) == pytest.approx(
        100.0, abs=0.5)


def write_tile(directory, name, heights):
    import zipfile
    os.makedirs(directory, exist_ok=True)
    with zipfile.ZipFile(os.path.join(directory, name + '.hgt.zip'), 'w') as z:
        z.writestr(name + '.hgt', heights.astype('>i2').tobytes())


def test_terrain_tiles(tmp_path):
    directory = str(tmp_path / 'terrain')
    assert terrain.tile_name(-35.36, 149.17) == 'S36E149'
    assert terrain.tile_name(0.5, -0.5) == 'N00W001'
    model = terrain.Terrain(directory)
    # no tile: no height, and a request for it is left
    assert model.height(-35.5, 149.5) is None
    assert os.path.exists(os.path.join(directory, 'S36E149.wanted'))
    # heights rise 1 m per sample eastwards and 2 m per sample northwards
    n = 1201
    rows = np.arange(n)[:, None]
    cols = np.arange(n)[None, :]
    heights = 100 + cols + 2 * (n - 1 - rows)
    heights[0, 0] = terrain.VOID
    write_tile(directory, 'S36E149', heights)
    model = terrain.Terrain(directory)
    step = 1.0 / (n - 1)
    assert model.height(-36.0, 149.0) == pytest.approx(100.0)
    assert model.height(-36.0 + 10 * step, 149.0 + 5.5 * step) == pytest.approx(125.5)
    assert model.height(-35.0 - 0.5 * step, 150.0 - 0.5 * step) == pytest.approx(
        100 + 1199.5 + 2 * 1199.5)
    assert model.height(-35.0 - 0.5 * step, 149.0 + 0.5 * step) is None     # a void
    with open(os.path.join(directory, 'S37E149.hgt.zip'), 'wb') as f:
        f.write(b'not a zip')
    assert model.height(-36.5, 149.5) is None


def test_pose_uses_terrain_tied_to_home(tmp_path):
    # the tile is 20 m above what the vehicle calls home's height: tied
    # at home, level ground gives the same answer as before
    directory = str(tmp_path / 'terrain')
    write_tile(directory, util.TILE, np.full((1201, 1201), int(util.HOME_ALT) + 20))
    w = util.TlogWriter()
    w.position(T0, util.LAT0, util.LON0, rel=0.0)
    w.position(T0 + 500000, util.LAT0, util.LON0)
    w.gimbal_at(T0 + 900000, -45.0, 90.0)
    w.gimbal_at(T0 + 1000000, -45.0, 90.0)
    pose = hotspots.Pose()
    pose.model = terrain.Terrain(directory)
    for usec, msg in read_all(w.data):
        pose.handle(usec * 1e-6, msg)
    assert pose.model_offset == pytest.approx(-20.0 + util.HOME_ALT - int(util.HOME_ALT))
    hit = pose.project(T0 * 1e-6 + 1.0, 320, 256, 640, 512, 24.0)
    east = projection.gps_offset(util.LAT0, util.LON0, 100.0, 0.0)
    assert projection.gps_distance(hit.lat, hit.lon, east[0], east[1]) < 1.0
    assert pose.used_terrain and hit.slew_dps == pytest.approx(0.0, abs=0.01)
    # turning 20 degrees in 0.2 s
    pose.handle(T0 * 1e-6 + 1.2, [m for _, m in read_all(
        gimbal_bytes(T0 + 1200000, -45.0, 110.0))][0])
    assert pose.slew_dps(T0 * 1e-6 + 1.2) == pytest.approx(
        math.degrees(math.acos(math.cos(math.radians(45)) ** 2 * math.cos(math.radians(20)) +
                               math.sin(math.radians(45)) ** 2)) / 0.2, rel=0.01)


def gimbal_bytes(usec, pitch, yaw):
    w = util.TlogWriter()
    w.gimbal_at(usec, pitch, yaw)
    return w.data


def test_hotspot_needs_fresh_pose():
    w = util.TlogWriter()
    w.position(T0, util.LAT0, util.LON0)
    w.gimbal_at(T0, -45.0, 0.0)
    w.thermal(T0 + 4000000, 1000, 150.0)
    pose = hotspots.Pose()
    hs = hotspots.Hotspots(100.0)
    for usec, msg in read_all(w.data):
        if msg.get_type() == 'CAMERA_THERMAL_RANGE':
            hs.handle(usec * 1e-6, 1, 100, msg, pose)
        else:
            pose.handle(usec * 1e-6, msg)
    assert hs.points == 0 and hs.unprojected == 1


# modes and orbits

def run_modes(writer):
    mt = modes.ModeTracker()
    track = []
    out = []
    for usec, msg in read_all(writer.data):
        t = usec * 1e-6
        if msg.get_type() == 'HEARTBEAT':
            mt.handle(t, msg.get_srcSystem(), msg.get_srcComponent(), msg)
            out.extend(mt.closed())
        elif msg.get_type() == 'GLOBAL_POSITION_INT':
            if not track or track[-1][0] != int(t):
                track.append((int(t), msg.lat * 1e-7, msg.lon * 1e-7,
                              msg.relative_alt * 1e-3))
    return mt, out, track


def test_orbit_found_and_queued():
    w, start, end, _ = util.flight_tlog(T0)
    mt, closed, track = run_modes(w)
    seg = [s for s in closed if s.mode == 'CIRCLE'][0]
    assert seg.next_mode == 'AUTO' and seg.armed
    o = modes.assess_orbit(seg.start, seg.end, seg.next_mode, seg.armed, track,
                           modes.OrbitSettings())
    assert o['queue'] and o['reason'] is None
    assert abs(o['radius_m'] - 100) < 3 and o['sweep_deg'] > 500
    assert projection.gps_distance(o['lat'], o['lon'], util.LAT0, util.LON0) < 3
    json.dumps(o)


def test_orbit_not_queued_cases():
    s = modes.OrbitSettings()
    w, _, _, _ = util.flight_tlog(T0, end_mode=5)        # ends in LOITER
    _, closed, track = run_modes(w)
    seg = [x for x in closed if x.mode == 'CIRCLE'][0]
    o = modes.assess_orbit(seg.start, seg.end, seg.next_mode, True, track, s)
    assert not o['queue'] and 'LOITER' in o['reason'] and 'lat' in o
    w, _, _, _ = util.flight_tlog(T0, orbit_s=30)
    _, closed, track = run_modes(w)
    seg = [x for x in closed if x.mode == 'CIRCLE'][0]
    o = modes.assess_orbit(seg.start, seg.end, seg.next_mode, True, track, s)
    assert not o['queue'] and 'shorter' in o['reason']
    # a straight GUIDED leg is not an orbit
    w = util.TlogWriter()
    for i in range(100 * 5):
        usec = T0 + i * 200000
        if i % 5 == 0:
            w.heartbeat(usec, util.COPTER_GUIDED if i < 450 else util.COPTER_AUTO)
        w.position(usec, util.LAT0 + i * 1e-5, util.LON0)
    _, closed, track = run_modes(w)
    seg = [x for x in closed if x.mode == 'GUIDED'][0]
    o = modes.assess_orbit(seg.start, seg.end, seg.next_mode, True, track, s)
    assert not o['queue']


def test_heartbeat_gap_does_not_complete_an_orbit():
    w = util.TlogWriter()
    for i in range(100):
        w.heartbeat(T0 + i * 1000000, util.COPTER_CIRCLE)
    # link lost, then the vehicle is next heard in AUTO
    w.heartbeat(T0 + 200 * 1000000, util.COPTER_AUTO)
    w.heartbeat(T0 + 201 * 1000000, util.COPTER_RTL)
    _, closed, _ = run_modes(w)
    circle = [s for s in closed if s.mode == 'CIRCLE'][0]
    assert circle.next_mode is None


def test_modes_ignore_gcs_and_other_systems():
    w = util.TlogWriter()
    w.heartbeat(T0, util.COPTER_AUTO)
    w.add(T0 + 1, mavlink.MAVLink_heartbeat_message(
        mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0, 3), sysid=255, compid=190)
    w.mav.srcSystem = 2
    w.add(T0 + 2, mavlink.MAVLink_heartbeat_message(
        mavlink.MAV_TYPE_QUADROTOR, mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, 128,
        util.COPTER_RTL, 0, 3), sysid=2)
    w.heartbeat(T0 + 1000000, util.COPTER_AUTO)
    mt, closed, _ = run_modes(w)
    assert mt.sysid == 1 and closed == [] and mt.current.mode == 'AUTO'
    plane = mavlink.MAVLink_heartbeat_message(
        mavlink.MAV_TYPE_FIXED_WING, mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, 128, 15, 0, 3)
    assert modes.mode_name(plane) == 'GUIDED'
    plane.custom_mode = 99
    assert modes.mode_name(plane) == 'MODE(99)'


# mission

def test_mission_needs_ack_and_route():
    def item(seq, cmd, lat, lon, current=0):
        return mavlink.MAVLink_mission_item_int_message(
            1, 1, seq, 3, cmd, current, 1, 0, 0, 0, 0, int(lat * 1e7), int(lon * 1e7), 50)

    c = mission.MissionCollector()
    c.handle(mavlink.MAVLink_mission_count_message(1, 1, 3))
    c.handle(item(0, 16, -35.0, 149.0))
    c.handle(item(1, 16, -35.1, 149.1))
    c.handle(item(1, 16, -35.9, 149.9, current=2))     # guided target
    c.handle(item(2, 20, 0, 0))
    assert c.items is None
    c.handle(mavlink.MAVLink_mission_ack_message(255, 190, 0))
    assert c.version == 1 and len(c.items) == 3
    r = mission.route(c.items)
    assert [p['seq'] for p in r] == [0, 1, 2] and r[2]['lat'] == r[0]['lat']
    # a rejected transfer does not replace it
    c.handle(mavlink.MAVLink_mission_count_message(1, 1, 1))
    c.handle(item(0, 16, -36.0, 150.0))
    c.handle(mavlink.MAVLink_mission_ack_message(255, 190, 1))
    assert c.version == 1 and abs(c.items[0]['lat'] + 35.0) < 1e-6


def test_waypoint_file():
    text = ('QGC WPL 110\n0\t1\t0\t16\t0\t0\t0\t0\t-35.36\t149.16\t584\t1\n'
            '1\t0\t3\t16\t0\t0\t0\t0\t-35.37\t149.17\t100\t1\n')
    items = mission.parse_waypoint_file(text)
    assert len(items) == 2 and items[1]['lon'] == 149.17
    with pytest.raises(ValueError):
        mission.parse_waypoint_file('<html>')


# recordings

def test_mkv_scan_truncated_and_cut(tmp_path):
    _, _, _, positions = util.flight_tlog(T0, orbit_s=20)
    data = util.flight_mkv(positions, 2500000)
    path = tmp_path / 'a.mkv'
    path.write_bytes(data[:len(data) - 30])          # still being written
    ix = mkv.SegmentIndex(str(path))
    n = ix.update()
    assert n == len(positions) - 1 and ix.failed is None and ix.hfov_deg == 24.2
    path.write_bytes(data)
    assert ix.update() == 1 and ix.update() == 0
    frame = ix.frames[10]
    assert frame[2] == positions[10][0] + 40000 - 2500000
    assert frame[3] == frame[2] - 40000 and frame[4] == positions[10][1]
    out = tmp_path / 'cut.mkv'
    assert mkv.cut([(str(path), [f[:2] for f in ix.frames[5:25]])], str(out)) == 20
    cut = mkv.SegmentIndex(str(out))
    assert cut.update() == 20 and cut.frames[0][2] == ix.frames[5][2]
    if subprocess.run(['which', 'ffprobe'], capture_output=True).returncode == 0:
        # a real demuxer reads the container
        r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                            'format=format_name', str(out)], capture_output=True, text=True)
        assert 'matroska' in r.stdout


def test_mkv_rejects_other_files(tmp_path):
    path = tmp_path / 'x.mkv'
    path.write_bytes(b'\x00' * 100)
    ix = mkv.SegmentIndex(str(path))
    assert ix.update() == 0 and ix.failed


def positions_index(positions):
    pt = clocksync.PositionTimes()
    for usec, lat, lon in positions:
        pt.add(usec, lat, lon)
    return pt


def test_clock_offset_found_and_refused():
    _, _, _, positions = util.flight_tlog(T0, orbit_s=30)
    pt = positions_index(positions)
    frames = [(u - 2500000, lat, lon) for u, lat, lon in positions]
    assert clocksync.offset_us(frames, pt) == 2500000
    # a parked vehicle repeats one position: nothing to match
    parked = clocksync.PositionTimes()
    for i in range(100):
        parked.add(T0 + i * 200000, 1, 2)
    assert clocksync.offset_us([(T0 + i * 200000, 1, 2) for i in range(100)], parked) is None
    # matches that disagree are refused
    mixed = [(u - (2500000 if i % 2 else 9000000), lat, lon)
             for i, (u, lat, lon) in enumerate(positions)]
    assert clocksync.offset_us(mixed, pt) is None
    assert clocksync.offset_us(frames[:5], pt) is None


def test_detection_frame_from_metadata(tmp_path):
    _, start, end, positions = util.flight_tlog(T0)
    pt = positions_index(positions)
    offset = 2500000
    cam = [u + 40000 - offset for u, _, _ in positions]

    def extra(i, _):
        # found in frame 20, reported in the three frames after it
        out = {'width': 640, 'height': 512, 'rotation_deg': 180}
        if 21 <= i <= 23:
            out['detections'] = [
                {'seq': 4, 'id': 9, 'utc_us': cam[5], 'x': 1.0, 'y': 1.0},
                {'seq': 5, 'id': 7, 'utc_us': cam[20], 'x': 160.0, 'y': 384.0}]
        return out

    d = tmp_path / 'logs' / str(PORT2) / DATE
    d.mkdir(parents=True)
    (d / '2026_11_30_10:00:00.v3.mkv').write_bytes(
        util.flight_mkv(positions, offset, extra=extra))
    fv = video.FlightVideo(str(tmp_path / 'logs' / str(PORT2)), T0 - 10 ** 9)
    fv.slot = 3
    fv.update(pt)
    frames = fv.ordered()[0].index.frames
    # the report reached the tlog two frames after the image
    frame, mark = fv.detection_frame(positions[22][0], 7)
    assert frame[1:] == frames[20][:2]
    # the pixel is in the stored frame, the mark in the upright image
    assert mark == pytest.approx((0.75, 0.25))
    assert fv.detection_frame(positions[22][0], 8) is None
    assert fv.detection_frame(positions[60][0], 7) is None


def test_select_across_files_and_stream_change(tmp_path):
    _, start, end, positions = util.flight_tlog(T0)
    pt = positions_index(positions)
    half = len(positions) // 2
    d = tmp_path / 'logs' / str(PORT2) / DATE
    d.mkdir(parents=True)
    (d / '2026_11_30_10:00:00.v3.mkv').write_bytes(
        util.flight_mkv(positions, 2500000, 0, half))
    (d / '2026_11_30_10:01:20.v3.mkv').write_bytes(
        util.flight_mkv(positions, 2500000, half, None))
    (d / '2026_11_30_10:00:00.v1.mkv').write_bytes(util.flight_mkv(positions, 0, 0, 10))
    fv = video.FlightVideo(str(tmp_path / 'logs' / str(PORT2)), T0 - 10 ** 9)
    fv.slot = 3
    fv.update(pt)
    assert len(fv.recordings) == 2 and fv.clock()[0] == 2500000
    sel = fv.select(start, end)
    assert sel['clock'] and sel['after'] and sel['coverage'] > 0.99
    assert len(sel['parts']) == 2
    assert sel['frames'] == (end - start) // 200000 + 2 * 15
    out = tmp_path / 'cut.mkv'
    assert mkv.cut(sel['parts'], str(out)) == sel['frames']
    # the camera reconnected with another stream for the second file
    (d / '2026_11_30_10:01:20.v3.mkv').write_bytes(
        util.flight_mkv(positions, 2500000, half, None, tag=b'other'))
    fv = video.FlightVideo(str(tmp_path / 'logs' / str(PORT2)), T0 - 10 ** 9)
    fv.slot = 3
    fv.update(pt)
    sel = fv.select(start, end)
    assert len(sel['parts']) == 1 and sel['coverage'] < 0.8


def test_select_without_clock_is_not_cut(tmp_path):
    _, start, end, positions = util.flight_tlog(T0)
    d = tmp_path / 'logs' / str(PORT2) / DATE
    d.mkdir(parents=True)
    (d / '2026_11_30_10:00:00.v3.mkv').write_bytes(util.flight_mkv(positions, 2500000))
    fv = video.FlightVideo(str(tmp_path / 'logs' / str(PORT2)), T0 - 10 ** 9)
    fv.update(clocksync.PositionTimes())            # the tlog has no positions
    sel = fv.select(start, end)
    assert not sel['clock'] and sel['frames'] == 0
    sel = fv.select(start, end, manual_offset_us=2500000)
    assert sel['clock'] and sel['coverage'] > 0.99


# the whole chain

@pytest.fixture
def site(tmp_path, monkeypatch):
    """A proxy directory with one recorded flight and a stand-in GPU"""
    base = tmp_path / 'proxy'
    base.mkdir()
    host, agent_cfg = util.fake_agent(tmp_path)
    monkeypatch.setenv('FLIGHTREPORT_AGENT_CONFIG', agent_cfg)
    monkeypatch.setenv('FLIGHTREPORT_BASE', str(base))
    (base / 'flightreport').mkdir()
    (base / 'flightreport' / 'flightreport.json').write_text(json.dumps({
        'hosts': [host], 'public_url': 'https://example.org/reports'}))
    w, start, end, positions = util.flight_tlog(T0)
    write_log(base, '2026_11_30_10:00:00.tlog', bytes(w.data))
    write_log(base, '2026_11_30_10:00:01.v3.mkv', util.flight_mkv(positions, 2500000))
    cfg = config.Config(str(base))
    st = store.Store(cfg.db_path)
    settings = dict(config.FLIGHT_DEFAULTS, threshold_c=100.0)
    st.create_flight('f1', PORT2, PORT2, 'Cam', 'Test <b>flight</b>', T0, settings)
    return cfg, st, (start, end)


def run_jobs(cfg, st, want, timeout=30):
    runner = jobs.JobRunner(cfg, st)
    deadline = time.time() + timeout
    while time.time() < deadline:
        runner.step()
        states = [j['state'] for j in st.jobs()]
        if states and all(s in want for s in states):
            break
        time.sleep(0.2)
    publish.publish_changed(cfg, st)
    return runner


def test_flight_to_published_splat(site):
    cfg, st, (start, end) = site
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    flight = st.flight('f1')
    assert flight['status'] == 'ended'
    assert flight['summary']['clock_offset_us'] == 2500000
    orbits = st.orbits('f1')
    assert len(orbits) == 1 and orbits[0]['queue']
    assert orbits[0]['target']['source'] == 'detection'
    hot = st.items('f1', 'hotspot')
    assert len(hot) == 1
    assert projection.gps_distance(hot[0]['lat'], hot[0]['lon'], util.LAT0, util.LON0) < 5
    assert len(st.items('f1', 'detection')) == 1
    job = st.jobs('f1')[0]
    assert job['state'] == store.QUEUED and job['coverage'] > 0.99
    assert abs(job['frames'] - (120 * 5 + 30)) <= 2
    # replaying after a restart neither repeats nor loses anything
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    assert len(st.orbits('f1')) == 1 and len(st.jobs('f1')) == 1
    assert len(st.items('f1', 'hotspot')) == 1

    run_jobs(cfg, st, (store.DONE, store.FAILED))
    job = st.jobs('f1')[0]
    assert job['state'] == store.DONE, job['error']
    root = cfg.public_root
    fdir = os.path.join(root, 'f1')
    assert os.path.getsize(os.path.join(fdir, 'splats', job['id'], 'splat.spz')) > 0
    assert os.path.exists(os.path.join(fdir, 'clips', job['id'] + '.mkv'))
    assert not os.path.exists(job['input_path'])
    assert not os.listdir(os.path.join(root, '.staging'))
    # the whole log is kept, here and on the GPU server, but not published
    with open(publish.job_log_path(cfg, 'f1', job['id'])) as f:
        log = f.read()
    assert '=== export' in log
    assert '--step 2 --level --max-median-dev 40' in log
    assert publish.build(cfg, st, st.flight('f1'), public=False)['jobs'][0]['has_log']
    assert not any('log' in n for _, _, names in os.walk(root) for n in names)
    with open(os.path.join(fdir, 'report.json')) as f:
        text = f.read()
    report = json.loads(text)
    assert report['status'] == 'ended' and not report['active']
    assert report['orbits'][0]['splat']['state'] == 'ready'
    assert report['orbits'][0]['splat']['view'].startswith(
        'https://plot.ardupilot.org/splat/?url=https%3A%2F%2Fexample.org%2Freports%2Ff1%2F')
    assert len(report['track']) > 100 and report['detections'] and report['hotspots']
    # nothing an operator sees leaks into the public data
    for word in ('fake', 'log_tail', 'input_path', 'summary', 'gpujobs', str(cfg.base)):
        assert word not in text
    # the title is escaped in the static pages
    with open(os.path.join(fdir, 'index.html')) as f:
        assert '<b>' not in f.read()
    with open(os.path.join(root, 'index.html')) as f:
        index = f.read()
    assert 'Test &lt;b&gt;flight&lt;/b&gt;' in index and 'href="f1/"' in index
    assert os.path.exists(os.path.join(root, 'static', 'report.js'))
    # the GPU server's job directory is cleaned up, bar the log
    gpujobs = os.path.join(os.path.dirname(cfg.base), 'gpujobs')
    assert [n for n in os.listdir(gpujobs) if not n.startswith('.')] == ['logs']
    assert os.listdir(os.path.join(gpujobs, 'logs')) == [job['id'] + '.txt']
    # while the model is made again the earlier one stays on show
    assert st.request_orbit('f1', report['orbits'][0]['key'], 'splat')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    again = st.jobs('f1')[-1]
    assert again['id'] != job['id'] and again['state'] == store.QUEUED
    splat = publish.build(cfg, st, st.flight('f1'))['orbits'][0]['splat']
    assert splat['state'] == 'queued' and job['id'] in splat['view']
    st.update_job(again['id'], state=store.FAILED)
    splat = publish.build(cfg, st, st.flight('f1'))['orbits'][0]['splat']
    assert splat['state'] == 'ready' and job['id'] in splat['file']
    # unpublishing removes the flight's public files
    st.update_flight('f1', published=0)
    publish.publish_changed(cfg, st)
    assert not os.path.exists(fdir)
    with open(os.path.join(root, 'index.html')) as f:
        assert 'f1' not in f.read()


def test_failed_pipeline_and_manual_retry(site, monkeypatch):
    cfg, st, _ = site
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    monkeypatch.setenv('FAKE_SPLAT_FAIL', 'extract')
    run_jobs(cfg, st, (store.DONE, store.FAILED))
    job = st.jobs('f1')[0]
    assert job['state'] == store.FAILED and 'extract failed' in job['error']
    assert 'no frames see the target' in job['log_tail']
    with open(os.path.join(cfg.public_root, 'f1', 'report.json')) as f:
        assert json.load(f)['orbits'][0]['splat']['state'] == 'failed'
    # a replay does not start another attempt by itself
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    assert len(st.jobs('f1')) == 1
    # asked for from the UI, after the flight
    monkeypatch.delenv('FAKE_SPLAT_FAIL')
    orbit = st.orbits('f1')[0]
    assert st.request_orbit('f1', orbit['key'], 'splat')
    assert supervisor.wants_monitor(st, st.flight('f1'))
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    assert not supervisor.wants_monitor(st, st.flight('f1'))
    run_jobs(cfg, st, (store.DONE, store.FAILED))
    states = sorted(j['state'] for j in st.jobs('f1'))
    assert states == [store.DONE, store.FAILED]


def test_no_clock_waits_then_takes_an_offset(site):
    cfg, st, _ = site
    # this recording's positions never appear in the tlog
    d = os.path.join(cfg.logs_dir, str(PORT2), DATE)
    _, _, _, positions = util.flight_tlog(T0)
    shifted = [(u, lat + 5, lon + 5) for u, lat, lon in positions]
    with open(os.path.join(d, '2026_11_30_10:00:01.v3.mkv'), 'wb') as f:
        f.write(util.flight_mkv(shifted, 2500000))
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    job = st.jobs('f1')[0]
    assert job['state'] == store.WAITING_CLOCK and job['input_path'] is None
    assert not supervisor.wants_monitor(st, st.flight('f1'))
    orbit = st.orbits('f1')[0]
    st.request_orbit('f1', orbit['key'], None, 2500000)
    assert supervisor.wants_monitor(st, st.flight('f1'))
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    assert st.jobs('f1')[0]['state'] == store.QUEUED


def test_cancel_and_busy_agent(site, monkeypatch):
    cfg, st, _ = site
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    monkeypatch.setenv('FAKE_SPLAT_TRAIN_S', '30')
    runner = jobs.JobRunner(cfg, st)
    runner.step()
    # the upload is under way on its own thread; the job is not followed
    # (the server does not know it yet) until that ends
    job = st.jobs('f1')[0]
    assert job['state'] == store.RUNNING and job['host'] == 'fake'
    runner.step()
    runner.wait_uploads()
    assert st.jobs('f1')[0]['state'] == store.RUNNING
    # the one slot is taken: a second job is told so and stays queued
    host = runner.hosts[0]
    assert host.ask(['health'])['slots_free'] == 0
    other = os.path.join(cfg.work_dir, 'other.mkv')
    with open(other, 'wb') as f:
        f.write(b'x' * 10)
    with open(other, 'rb') as f:
        reply = host.ask(['submit', 'other', '1.0', '2.0', '10', video.sha256_file(other)],
                         stdin=f)
    assert reply == {'busy': True}
    # sending the first job again is recognised, not run twice
    runner.submit(job, host)
    assert st.jobs('f1')[0]['state'] == store.RUNNING
    st.update_job(job['id'], cancel=1)
    deadline = time.time() + 20
    while time.time() < deadline and st.jobs('f1')[0]['state'] == store.RUNNING:
        runner.step()
        time.sleep(0.3)
    assert st.jobs('f1')[0]['state'] == store.CANCELLED
    assert host.ask(['health'])['slots_free'] == 1
    assert os.path.exists(publish.job_log_path(cfg, 'f1', job['id']))


def agent(words, stdin=None):
    path = os.path.join(_REPO_ROOT, 'flightreport', 'gpu', 'agent.py')
    env = dict(os.environ, SSH_ORIGINAL_COMMAND=' '.join(words))
    p = subprocess.run([sys.executable, path], input=stdin, capture_output=True, env=env)
    return p.returncode, p.stdout


def test_orphan_stage_holds_slot_and_job(tmp_path, monkeypatch):
    _, agent_cfg = util.fake_agent(tmp_path)
    monkeypatch.setenv('FLIGHTREPORT_AGENT_CONFIG', agent_cfg)
    (tmp_path / 'tools' / 'extract_frames.py').write_text(
        "from pathlib import Path\nimport time\nPath('ready').touch()\n"
        "for i in range(200):\n    if Path('release').exists(): break\n    time.sleep(.05)\n")
    job = tmp_path / 'gpujobs' / 'orphan'
    rc, _ = agent(['submit', 'orphan', '1', '2', '1', hashlib.sha256(b'x').hexdigest()], b'x')
    assert rc == 0
    try:
        deadline = time.monotonic() + 5
        while not (job / 'ready').exists():
            assert time.monotonic() < deadline
            time.sleep(.05)
        os.kill(json.loads((job / 'status.json').read_text())['pid'], signal.SIGKILL)
        assert json.loads(agent(['health'])[1])['slots_free'] == 0
        assert json.loads(agent(['status', 'orphan'])[1])['state'] == 'running'
        assert agent(['clean', 'orphan'])[0] != 0 and job.exists()
    finally:
        (job / 'release').touch()
    deadline = time.monotonic() + 5
    while not json.loads(agent(['health'])[1])['slots_free']:
        assert time.monotonic() < deadline
        time.sleep(.05)
    assert json.loads(agent(['status', 'orphan'])[1])['state'] == 'failed'
    assert agent(['clean', 'orphan'])[0] == 0 and not job.exists()


def test_agent_refuses_bad_requests(tmp_path, monkeypatch):
    _, agent_cfg = util.fake_agent(tmp_path)
    monkeypatch.setenv('FLIGHTREPORT_AGENT_CONFIG', agent_cfg)
    sha = '0' * 64
    for words in (['rm', '-rf', '/'], [], ['submit', '../x', '1', '2', '3', sha],
                  ['submit', 'j', '1;id', '2', '3', sha], ['submit', 'j', '95', '2', '3', sha],
                  ['submit', 'j', '1', '2', '3', 'zz'], ['fetch', 'j', '../../etc/passwd'],
                  ['fetch', 'j', 'in.mkv'], ['status', 'a/b'], ['clean', '..'],
                  ['submit', 'j', '1', '2', str(10 ** 13), sha]):
        rc, out = agent(words)
        assert rc != 0, words
    # the recording must match its stated size and digest
    rc, out = agent(['submit', 'j', '1.0', '2.0', '4', sha], stdin=b'abcd')
    assert rc != 0 and b'does not match' in out
    assert not os.path.exists(tmp_path / 'gpujobs' / 'j')
    rc, out = agent(['status', 'j'])
    assert json.loads(out) == {'unknown': True}


# the read-only rule

def test_no_mavlink_connection_code():
    """The service reads tlog files; nothing in it may open a MAVLink
    connection or a socket (the job runner uses ssh only)."""
    pkg = os.path.join(_REPO_ROOT, 'flightreport')
    banned = re.compile(
        r'mavlink_connection|mavfile|mavudp|mavtcp|mavserial|'
        r'\bimport socket\b|from socket import|\.send\(|\.sendto\(|'
        r'import MAVProxy|from MAVProxy|urllib\.request|http\.client|import requests')
    for dirpath, _, names in os.walk(pkg):
        if 'vendor' in dirpath:
            continue
        for name in names:
            if not name.endswith('.py'):
                continue
            with open(os.path.join(dirpath, name)) as f:
                for n, line in enumerate(f, 1):
                    code = line.split('#', 1)[0]
                    assert not banned.search(code), '%s:%u %s' % (name, n, line.strip())


def test_monitor_runs_with_sockets_denied(site, monkeypatch):
    cfg, st, _ = site

    def denied(*a, **kw):
        raise AssertionError('the monitor tried to open a socket')

    monkeypatch.setattr(socket, 'socket', denied)
    monkeypatch.setattr(socket, 'create_connection', denied)
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    assert st.flight('f1')['status'] == 'ended' and st.jobs('f1')


# the admin web UI

KEYDB_PY = os.path.join(_REPO_ROOT, 'keydb.py')


def keydb(base, *args):
    subprocess.run([sys.executable, KEYDB_PY, '--keydb', str(base / 'keys.tdb')] +
                   [str(a) for a in args], check=True, capture_output=True, cwd=str(base))


@pytest.fixture
def web(site):
    pytest.importorskip('flask_wtf')
    pytest.importorskip('tdb')
    from flightreport.web import create_app
    cfg, st, _ = site
    base = pathlib.Path(cfg.base)
    keydb(base, 'initialise')
    keydb(base, 'add', 10001, 11001, 'Boss', 'bosspass')
    keydb(base, 'setflag', 11001, 'admin')
    keydb(base, 'add', 20006, PORT2, 'Cam', 'campass')
    keydb(base, 'setflag', PORT2, 'tlog')
    keydb(base, 'setflag', PORT2, 'video')
    keydb(base, 'setvideo', PORT2, 40011, 40012, 40013)
    keydb(base, 'videoflag', PORT2, 3, 'record')
    keydb(base, 'add', 20008, 21008, 'Other', 'otherpass')
    app = create_app(cfg, testing=True)
    return app, cfg, st, base


def token(page):
    return re.search(rb'name="csrf_token" value="([^"]+)"', page).group(1).decode()


def login(client, port, passphrase):
    page = client.get('/login').data
    return client.post('/login', data={'csrf_token': token(page), 'port': port,
                                       'passphrase': passphrase})


def test_web_login_and_permissions(web):
    app, cfg, st, base = web
    c = app.test_client()
    assert c.get('/').status_code == 302
    assert c.get('/flight/f1/data.json').status_code == 401
    assert login(c, 20006, 'wrong').status_code == 401
    assert login(c, 20006, 'campass').status_code == 302
    # the owner of the camera entry sees its flight
    assert c.get('/flight/f1/').status_code == 200
    data = c.get('/flight/f1/data.json').get_json()
    assert data['id'] == 'f1' and 'summary' in data and 'jobs' in data
    # either port of the entry logs in
    c2 = app.test_client()
    assert login(c2, PORT2, 'campass').status_code == 302
    # another entry does not see it and cannot act on it
    o = app.test_client()
    assert login(o, 20008, 'otherpass').status_code == 302
    assert o.get('/flight/f1/').status_code == 404
    assert o.get('/flight/f1/data.json').status_code == 404
    page = o.get('/').data
    assert b'Test' not in page
    assert o.post('/flight/f1/stop', data={'csrf_token': token(page)}).status_code == 404
    assert o.post('/start', data={'csrf_token': token(page),
                                  'port2': PORT2}).status_code == 403
    # an admin sees every flight
    a = app.test_client()
    assert login(a, 10001, 'bosspass').status_code == 302
    assert a.get('/flight/f1/').status_code == 200
    # posts need the CSRF token
    assert c.post('/flight/f1/stop').status_code == 400
    assert st.flight('f1')['status'] == 'monitoring'
    page = c.get('/flight/f1/').data
    assert c.post('/flight/f1/stop', data={'csrf_token': token(page)}).status_code == 302
    assert st.flight('f1')['status'] == 'stopping'
    # a changed passphrase ends the session
    keydb(base, 'setpass', PORT2, 'newpass')
    assert c.get('/flight/f1/').status_code == 302


def test_web_keys_are_opened_read_only(web, monkeypatch):
    app, cfg, st, base = web
    import tdb
    from flightreport.web import keys
    seen = []
    real = tdb.open

    def spy(path, *a, **kw):
        seen.append(kw.get('flags'))
        return real(path, *a, **kw)

    monkeypatch.setattr(keys.tdb, 'open', spy)
    c = app.test_client()
    login(c, 20006, 'campass')
    c.get('/')
    assert seen and all(f == os.O_RDONLY for f in seen)
    # a missing database is not created
    os.rename(base / 'keys.tdb', base / 'keys.moved')
    with pytest.raises(OSError):
        keys.entries(cfg.keydb_path)
    assert not os.path.exists(base / 'keys.tdb')


def test_web_start_settings_and_requests(web):
    app, cfg, st, base = web
    st.update_flight('f1', status='ended')
    c = app.test_client()
    login(c, 20006, 'campass')
    page = c.get('/').data
    assert b'Other' not in page         # only its own entry is offered
    wp = ('QGC WPL 110\n0\t1\t0\t16\t0\t0\t0\t0\t-35.36\t149.16\t584\t1\n'
          '1\t0\t3\t16\t0\t0\t0\t0\t-35.37\t149.17\t100\t1\n')
    r = c.post('/start', data={'csrf_token': token(page), 'port2': PORT2,
                               'title': 'Patrol', 'threshold_c': '120',
                               'published': '1', 'auto_splat': '1',
                               'vehicle_port2': '21008',
                               'waypoints': (io.BytesIO(wp.encode()), 'm.waypoints')},
               content_type='multipart/form-data')
    assert r.status_code == 302
    new = [f for f in st.flights() if f['id'] != 'f1'][0]
    assert new['title'] == 'Patrol' and new['settings']['threshold_c'] == 120.0
    assert new['owner'] == PORT2 and len(new['mission']) == 2
    assert new['vehicle_port2'] is None     # only an admin may name another entry
    assert re.match(r'^\d{4}-\d\d-\d\d-cam-1$', new['id'])
    # one monitor per entry at a time
    page = c.get('/').data
    r = c.post('/start', data={'csrf_token': token(page), 'port2': PORT2})
    assert len(st.flights()) == 2
    # the user lands on the running report, told what to do
    assert r.headers['Location'].rstrip('/').endswith('/flight/' + new['id'])
    assert b'Stop monitoring here first' in c.get(r.headers['Location']).data
    # settings
    page = c.get('/flight/%s/' % new['id']).data
    c.post('/flight/%s/settings' % new['id'], data={
        'csrf_token': token(page), 'threshold_c': '90', 'orbit_modes': 'guided loiter',
        'orbit_min_s': '45'})
    changed = st.flight(new['id'])
    assert changed['settings']['orbit_modes'] == ['GUIDED', 'LOITER']
    assert changed['settings']['threshold_c'] == 90.0 and changed['published'] == 0
    # a splat request for an orbit, with a clock offset
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    key = st.orbits('f1')[0]['key']
    page = c.get('/flight/f1/').data
    assert c.post('/flight/f1/orbit/%u/splat' % key, data={
        'csrf_token': token(page), 'offset_s': '2.5'}).status_code == 302
    orbit = st.orbits('f1')[0]
    assert orbit['request'] == 'splat' and orbit['offset_us'] == 2500000
    assert c.post('/flight/f1/orbit/12345/splat',
                  data={'csrf_token': token(page)}).status_code == 404
    job = st.jobs('f1')[0]
    c.post('/flight/f1/job/%s/cancel' % job['id'], data={'csrf_token': token(page)})
    assert st.job(job['id'])['cancel'] == 1


def test_web_remove_heat_source(web):
    app, cfg, st, base = web
    hot = {'lat': -35.36, 'lon': 149.16, 'alt': 580, 'max_c': 150.0, 'count': 9,
           'first_t': 10.0, 'last_t': 20.0, 'spread_m': 3.0, 'approximate': False}
    st.write_tick('f1', items=[('hotspot', 1, dict(hot, number=1)),
                               ('hotspot', 2, dict(hot, number=2))])
    c = app.test_client()
    login(c, 20006, 'campass')
    page = c.get('/flight/f1/').data
    rev = st.flight('f1')['rev']
    assert c.post('/flight/f1/source/hotspot/2/remove',
                  data={'csrf_token': token(page)}).status_code == 302
    assert st.flight('f1')['rev'] > rev     # the public page is rebuilt
    data = c.get('/flight/f1/data.json').get_json()
    assert [h['number'] for h in data['hotspots']] == [1]
    assert [(h['number'], h.get('hidden', False)) for h in data['all_hotspots']] == [
        (1, False), (2, True)]
    public = publish.build(cfg, st, st.flight('f1'), public=True)
    assert [h['number'] for h in public['hotspots']] == [1]
    assert 'all_hotspots' not in public
    # another entry cannot remove it, and it can be put back
    o = app.test_client()
    login(o, 20008, 'otherpass')
    assert o.post('/flight/f1/source/hotspot/1/remove',
                  data={'csrf_token': token(o.get('/').data)}).status_code == 404
    assert c.post('/flight/f1/source/track/1/remove',
                  data={'csrf_token': token(page)}).status_code == 404
    c.post('/flight/f1/source/hotspot/2/restore', data={'csrf_token': token(page)})
    assert len(publish.build(cfg, st, st.flight('f1'), public=True)['hotspots']) == 2


def test_images_from_different_directions():
    from flightreport import views
    s = views.Sightings()
    # hottest from the north; east and north-east close together
    for bearing, temp in ((2, 200), (40, 150), (95, 180), (185, 120), (200, 90)):
        s.add(int(bearing * 1e6), bearing, temp, 0.5, 0.5)
    picks = s.picks()
    assert [views.COMPASS[p[0]] for p in picks] == ['north', 'east', 'south']
    # a hotter sighting replaces its sector's
    s.add(77, 180, 300)
    assert [p[1] for p in s.picks() if p[0] == 4] == [77]
    for bearing in range(0, 360, 10):
        s.add(1000 + bearing, bearing, 50)
    picks = s.picks()
    assert len(picks) == views.MAX_IMAGES
    # the gallery adds other views, none twice
    more = s.more(picks)
    assert len(picks) + len(more) == views.MAX_GALLERY
    assert len({p[1:3] for p in picks + more}) == views.MAX_GALLERY
    few = views.Sightings()
    few.add(5, 10, 100)
    assert few.more(few.picks()) == []
    # a view from well above beats a hotter one from a low angle
    s = views.Sightings()
    s.add(1, 0, 150, elevation=15)
    s.add(2, 0, 60, elevation=70)
    s.add(3, 0, 80, elevation=40)
    s.add(4, 90, 90, elevation=10)
    assert [(p[1], p[5]) for p in s.picks()] == [(3, 40), (4, 10)]
    assert abs(views.bearing_deg(-35.0, 149.0, -35.0, 149.001) - 90) < 0.1
    assert abs(views.bearing_deg(-35.0, 149.0, -35.001, 149.0) - 180) < 0.1


def test_image_render_and_write(tmp_path):
    import shutil as sh
    from flightreport import views
    raw = (np.arange(64 * 48, dtype=np.uint16).reshape(48, 64) + 1000)
    grey, mark, limits = views.render(raw, 0, (0.25, 0.5))
    assert grey.shape == (48, 64) and grey.dtype == np.uint8
    assert grey[0, 0] < grey[-1, -1]            # cold dark, hot bright
    assert mark == (0.25, 0.5)
    # the whole range is kept, for the page to stretch
    assert limits[1] == raw.max() and grey[-1, -1] == 255
    mid = raw[24, 32]
    assert grey[24, 32] == round(255 * ((mid - limits[0]) / (limits[1] - limits[0])) ** 0.5)
    assert abs(limits[0] - raw.min()) < 5
    # the camera reports the hot point in the upright picture: turning
    # the frame upright leaves it where it is
    grey, mark, _ = views.render(raw, 180, (0.25, 0.25))
    assert mark == (0.25, 0.25) and grey[0, 0] > grey[-1, -1]
    assert views.render(raw, 90)[0].shape == (64, 48)
    out = str(tmp_path / 'a.png')
    assert views.encode(grey, out)
    with open(out, 'rb') as f:
        assert f.read(8) == b'\x89PNG\r\n\x1a\n'
    if sh.which('ffmpeg') is None:
        pytest.skip('ffmpeg is not installed')
    # nothing is lost
    back = subprocess.run(['ffmpeg', '-v', 'error', '-i', out, '-f', 'rawvideo', '-pix_fmt', 'gray', '-'],
                          stdout=subprocess.PIPE).stdout
    assert back == grey.tobytes()
    assert views.make_image((out, 0, 10), str(tmp_path / 'b.jpg')) is None


def test_publish_images_and_orbit_video(web):
    app, cfg, st, base = web
    hot = {'lat': -35.36, 'lon': 149.16, 'alt': 580, 'max_c': 150.0, 'count': 9,
           'first_t': 10.0, 'last_t': 20.0, 'spread_m': 3.0, 'approximate': False}
    img = {'file': 'h1-5.jpg', 't': 12.0, 'from': 'north'}
    st.write_tick('f1', items=[
        ('hotspot', 1, dict(hot, number=1, images=[img])),
        ('hotspot', 2, dict(hot, number=2, images=[dict(img, file='h2-6.jpg')]))],
        orbits=[(1000, {'lat': -35.36, 'lon': 149.16, 'radius_m': 100.0, 'start': 1.0,
                        'end': 90.0, 'mode': 'CIRCLE', 'queue': True, 'reason': None,
                        'sweep_deg': 400.0, 'next_mode': 'AUTO',
                        'target': {'lat': -35.36, 'lon': 149.16, 'source': 'hotspot',
                                   'number': 1}})])
    work = pathlib.Path(cfg.work_dir) / 'f1'
    (work / 'images').mkdir(parents=True)
    for name in ('h1-5.jpg', 'h2-6.jpg'):
        (work / 'images' / name).write_bytes(b'\xff\xd8 ' + name.encode())
    (work / 'clip.mkv').write_bytes(b'video')
    job = st.create_job('f1', 1000, -35.36, 149.16, 1000000, 90000000, store.WAITING_VIDEO)
    cfg.values['public_url'] = 'https://example.org/reports'
    st.update_flight('f1', published=1)
    publish.publish_flight(cfg, st, st.flight('f1'))
    fdir = pathlib.Path(publish.flight_dir(cfg, 'f1'))
    report = json.loads((fdir / 'report.json').read_text())
    assert 'clip' not in report['orbits'][0]        # not cut yet
    assert sorted(p.name for p in (fdir / 'images').iterdir()) == ['h1-5.jpg', 'h2-6.jpg']
    # the video is public once cut, before any splat exists
    st.update_job(job, state=store.QUEUED, input_path=str(work / 'clip.mkv'))
    st.set_hidden('f1', 'hotspot', 2, True)
    publish.publish_flight(cfg, st, st.flight('f1'))
    report = json.loads((fdir / 'report.json').read_text())
    orbit = report['orbits'][0]
    assert (fdir / orbit['clip']).read_bytes() == b'video'
    assert orbit['video'].startswith('https://plot.ardupilot.org/video/?url=https%3A%2F%2F')
    assert orbit['video'].endswith(quote('/f1/' + orbit['clip'], safe=''))
    # a removed source takes its images with it
    assert [p.name for p in (fdir / 'images').iterdir()] == ['h1-5.jpg']
    # the operator's page reads images from the work directory
    c = app.test_client()
    login(c, 20006, 'campass')
    assert c.get('/flight/f1/images/h2-6.jpg').data.startswith(b'\xff\xd8')
    assert c.get('/flight/f1/images/../clip.mkv').status_code == 404
    o = app.test_client()
    login(o, 20008, 'otherpass')
    assert o.get('/flight/f1/images/h1-5.jpg').status_code == 404


def test_one_missed_reply_does_not_fail_a_job(tmp_path, monkeypatch):
    cfg = config.Config(str(tmp_path))
    st = store.Store(cfg.db_path)
    st.create_flight('f1', PORT2, PORT2, 'cam', 'Test', 0, dict(config.FLIGHT_DEFAULTS))
    job = st.create_job('f1', 1000, -35.0, 149.0, 0, 1, store.WAITING_VIDEO)
    st.update_job(job, state=store.RUNNING, host='gpu', updated=time.time() - 86400)
    cfg.values['hosts'] = [{'name': 'gpu', 'command': ['/bin/false']}]
    runner = jobs.JobRunner(cfg, st)
    monkeypatch.setattr(jobs.Host, 'ask', lambda self, words, **kw: None)
    now = [1000.0]
    monkeypatch.setattr(jobs.time, 'monotonic', lambda: now[0])
    runner.follow(st.job(job))
    assert st.job(job)['state'] == store.RUNNING
    now[0] += jobs.LOST_S + 1
    runner.follow(st.job(job))
    assert st.job(job)['state'] == store.FAILED


def test_reports_index_exists_before_any_flight(tmp_path):
    cfg = config.Config(str(tmp_path))
    st = store.Store(cfg.db_path)
    assert not publish.publish_changed(cfg, st)
    root = pathlib.Path(cfg.public_root)
    assert 'No flights yet' in (root / 'index.html').read_text()
    assert (root / 'static' / 'report.css').exists()


@pytest.mark.parametrize('legacy_manifest', [False, True])
def test_flight_video_files(tmp_path, legacy_manifest):
    cfg = config.Config(str(tmp_path))
    ddir = pathlib.Path(cfg.entry_dir(21007)) / '2026-12-02'
    ddir.mkdir(parents=True)
    day = time.mktime((2026, 12, 2, 0, 0, 0, 0, 0, -1))

    def rec(clock, slot, ext, seconds, data):
        h, m, s = (int(v) for v in clock.split(':'))
        path = ddir / ('2026_12_02_%s.v%u.%s' % (clock, slot, ext))
        path.write_bytes(data)
        begin = day + h * 3600 + m * 60 + s
        os.utime(path, (begin + seconds, begin + seconds))
        return begin, path

    rec('18:40:00', 3, 'mkv', 600, b'old')            # before the flight
    t0, first = rec('19:00:11', 3, 'mkv', 599, b'thermal-a')
    rec('19:10:11', 3, 'mkv', 599, b'thermal-b')
    # a stream that reconnected: three pieces in one ten minutes
    _, piece = rec('19:00:20', 1, 'ts', 30, b'AA')
    rec('19:01:00', 1, 'ts', 40, b'BBB')
    rec('19:02:00', 1, 'ts', 20, b'C')
    rec('19:00:15', 2, 'ts', 595, b'second')
    rec('19:40:00', 3, 'mkv', 600, b'on the ground afterwards')
    (ddir / '2026_12_02_19:00:00.tlog').write_bytes(b'x')
    flight = {'id': 'f', 'port2': 21007, 'status': 'ended', 'published': 1,
              'start_usec': int((t0 - 3000) * 1e6), 'settings': {'publish_video': True},
              'summary': {'last_t': t0 + 5000, 'armed': False,
                          'armed_spans': [[t0 + 60, t0 + 1100]]}}
    found = recordings.flight_files(cfg, flight)
    assert [(f['name'], f['size'], len(f['sources'])) for f in found] == [
        ('20261202-190011.v3.mkv', 9, 1), ('20261202-190000.v2.ts', 6, 1),
        ('20261202-190000.v1.ts', 6, 3), ('20261202-191011.v3.mkv', 9, 1)]
    fdir = pathlib.Path(cfg.public_root) / 'f'
    fdir.mkdir(parents=True)
    publish.publish_videos(cfg, flight, str(fdir))
    assert (fdir / 'video' / '20261202-190000.v1.ts').read_bytes() == b'AABBBC'
    assert (fdir / 'video' / '20261202-191011.v3.mkv').read_bytes() == b'thermal-b'
    # the proxy deletes its oldest recordings: the copies stay, whole,
    # and stay in the report
    if legacy_manifest:
        manifest = fdir / 'video' / '.20261202-190000.v1.ts.parts'
        manifest.write_text(json.dumps(list(json.loads(manifest.read_text()))))
    first.unlink()
    piece.unlink()
    publish.publish_videos(cfg, flight, str(fdir))
    assert (fdir / 'video' / '20261202-190000.v1.ts').read_bytes() == b'AABBBC'
    listed = publish.flight_videos(cfg, flight)
    assert [(f['name'], f['size']) for f in listed][:3] == [
        ('20261202-190000.v1.ts', 6), ('20261202-190000.v2.ts', 6),
        ('20261202-190011.v3.mkv', 9)]
    assert abs(listed[2]['end'] - (t0 + 599)) < 1
    # a piece still being written waits while the flight is live
    live = dict(flight, status='monitoring', summary=dict(flight['summary'], armed=True))
    assert len(recordings.flight_files(cfg, live, now=t0 + 700)) == 2
    # two times armed: only the video of each, not the time between
    twice = dict(flight, summary=dict(flight['summary'], armed_spans=[
        [t0 - 2000, t0 - 1900], [t0 + 700, t0 + 1100]]))
    assert [f['name'] for f in recordings.flight_files(cfg, twice)] == [
        '20261202-191011.v3.mkv']
    for data in (b'DD', b'E'):
        _, new = rec('19:03:00' if data == b'DD' else '19:04:00', 1, 'ts', 10, data)
        publish.publish_videos(cfg, flight, str(fdir))
        if data == b'E':
            new.write_bytes(b'EEE')
            os.utime(new, (t0 + 250, t0 + 250))
            publish.publish_videos(cfg, flight, str(fdir))
        new.unlink()
    assert (fdir / 'video' / '20261202-190000.v1.ts').read_bytes() == b'AABBBCDDEEE'
    # never armed, or video not to be published: nothing, and the copies go
    idle = dict(flight, summary=dict(flight['summary'], armed_spans=[]))
    assert recordings.flight_files(cfg, idle) == []
    publish.publish_videos(cfg, dict(flight, settings={'publish_video': False}), str(fdir))
    assert not (fdir / 'video').exists()


def test_ended_flight_replay_stops_at_its_end(site):
    cfg, st, _ = site
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    ended = st.flight('f1')['summary']
    assert ended['end_t'] == ended['last_t']
    # the entry is flown again; the first flight's report is then rebuilt
    later = T0 + 3600 * 10 ** 6
    w, _, _, positions = util.flight_tlog(later)
    base = pathlib.Path(cfg.base)
    write_log(base, '2026_11_30_11:00:00.tlog', bytes(w.data))
    write_log(base, '2026_11_30_11:00:01.v3.mkv', util.flight_mkv(positions, 2500000))
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    again = st.flight('f1')['summary']
    assert again['last_t'] == ended['last_t'] and again['messages'] == ended['messages']
    assert len(st.orbits('f1')) == 1 and len(st.jobs('f1')) == 1


def test_splat_job_fits_camera_trim(site, monkeypatch):
    cfg, st, _ = site
    cfg.values['camera_model'] = 'SIYI ZR10'
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    run_jobs(cfg, st, (store.DONE, store.FAILED))
    job = st.jobs('f1')[0]
    assert job['state'] == store.DONE
    assert job['result']['trim'] == {
        'camera_model': 'SIYI ZR10', 'status': 'caution', 'roll': 1.0, 'tilt': -0.5,
        'pan': 4.0, 'focal_scale': 1.02}
    fdir = publish.flight_dir(cfg, 'f1')
    with open(os.path.join(fdir, 'splats', job['id'], 'calibration.json')) as f:
        assert json.load(f)['camera_model'] == 'SIYI ZR10'
    with open(publish.job_log_path(cfg, 'f1', job['id'])) as f:
        log = f.read()
    assert log.index('=== sfm') < log.index('=== trim') < log.index('=== train')
    # the operator's page has it, the public report does not
    trim = publish.build(cfg, st, st.flight('f1'), public=False)['orbits'][0]['splat']['trim']
    assert trim['pan'] == 4.0 and trim['file'].endswith('/calibration.json')
    assert 'trim' not in publish.build(cfg, st, st.flight('f1'))['orbits'][0]['splat']


@pytest.mark.parametrize('fail', [False, True])
def test_stored_calibration_is_applied_before_sfm(site, monkeypatch, fail):
    cfg, st, _ = site
    cfg.values['camera_model'] = 'MT11'
    with open(os.environ['FLIGHTREPORT_AGENT_CONFIG']) as f:
        stored = pathlib.Path(json.load(f)['calibration_dir'])
    stored.mkdir()
    (stored / 'MT11.json').write_text('{}')
    (stored / 'ZT30.json').write_text('{}')
    if fail:
        monkeypatch.setenv('FAKE_SPLAT_FAIL', 'pretrim')
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    run_jobs(cfg, st, (store.DONE, store.FAILED))
    job = st.jobs('f1')[0]
    assert job['state'] == store.DONE and job['result']['trim']['pan'] == 4.0
    with open(publish.job_log_path(cfg, 'f1', job['id'])) as f:
        log = f.read()
    order = [log.index('=== ' + n) for n in ('extract', 'pretrim', 'sfm', 'trim', 'train')]
    assert order == sorted(order)
    assert ('pretrimmed MT11.json' in log) != fail and ('no pretrim' in log) == fail


def test_splat_survives_a_failed_trim(site, monkeypatch):
    cfg, st, _ = site
    cfg.values['camera_model'] = 'MT11'
    monkeypatch.setenv('FAKE_SPLAT_FAIL', 'trim')
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    run_jobs(cfg, st, (store.DONE, store.FAILED))
    job = st.jobs('f1')[0]
    assert job['state'] == store.DONE and 'trim' not in job['result']
    assert job['result']['files'] == ['meta.json', 'splat.spz']


def test_rebuild_keeps_images_whose_video_is_gone(site, monkeypatch):
    from flightreport import views

    def fake_image(frame, out_path, mark=None):
        with open(out_path, 'wb') as f:
            f.write(b'jpeg')
        return {}

    monkeypatch.setattr(views, 'make_image', fake_image)
    cfg, st, _ = site
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    before = st.items('f1', 'hotspot')[0]['images']
    assert before
    # the proxy has since deleted the recording
    for path in pathlib.Path(cfg.entry_dir(PORT2)).glob('*/*.mkv'):
        path.unlink()
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    assert st.items('f1', 'hotspot')[0]['images'] == before


def test_combine_heat_sources(site, monkeypatch):
    cfg, st, _ = site
    f = st.flight('f1')
    det = dict(number=4, lat=0, lon=179.9999, peak_c=None, first_t=5, last_t=9,
               images=[{'file': 'd4.png'}])  # no count in this record
    hot = dict(number=4, lat=0, lon=-179.9999, max_c=78, first_t=7, last_t=12,
               count=3, images=[{'file': 'h4.png'}])
    end = dict(det, number=7, lon=-179.9997, count=2, peak_c=80, images=[])
    lone = dict(hot, number=9, lon=-179.9991, images=[])
    few = dict(hot, number=10, count=2)
    far = dict(hot, number=11, far=True)
    st.write_tick('f1', items=[('detection', 4, det), ('detection', 7, end),
                               ('hotspot', 4, hot), ('hotspot', 9, lone),
                               ('hotspot', 10, few), ('hotspot', 11, far)])
    monkeypatch.setattr(publish.time, 'time', lambda: 12345)
    original = publish.build(cfg, st, f)
    assert 'combined' not in original
    assert original['detections'] == [det, end] and original['hotspots'] == [hot, lone]
    f['settings']['combine_radius_m'] = 0
    assert publish.build(cfg, st, f) == original

    f['settings']['combine_radius_m'] = 25
    public = publish.build(cfg, st, f)
    admin = publish.build(cfg, st, f, public=False)
    assert public['detections'] == [] and public['hotspots'] == [lone]
    assert admin['combined'] == public['combined']
    assert admin['hotspots'] == [lone, few, far]
    group, = public['combined']
    assert group['members'] == [{'kind': 'detection', 'number': 4},
                                {'kind': 'hotspot', 'number': 4},
                                {'kind': 'detection', 'number': 7}]
    assert group['count'] == 6 and group['peak_c'] == 80
    assert group['lat'] == 0
    assert group['lon'] == pytest.approx(-179.9999 + 0.0002 / 6, abs=1e-9)
    assert (group['first_t'], group['last_t']) == (5, 12)
    assert group['images'] == det['images'] + hot['images']

    # A new, lower-numbered group does not renumber an existing group.
    st.write_tick('f1', items=[('hotspot', 1, dict(lone, number=1))])
    st.update_flight('f1', settings=f['settings'], published=1)
    work = pathlib.Path(cfg.work_dir) / 'f1' / 'images'
    work.mkdir(parents=True)
    for image in group['images']:
        (work / image['file']).write_bytes(b'image')
    publish.publish_changed(cfg, st)
    directory = pathlib.Path(publish.flight_dir(cfg, 'f1'))
    data = json.loads((directory / 'report.json').read_text())
    assert group in data['combined'] and len(data['combined']) == 2
    assert sorted(p.name for p in (directory / 'images').iterdir()) == ['d4.png', 'h4.png']

    # Removing the bridge splits the chain, and drops its image at publish.
    st.set_hidden('f1', 'hotspot', 4, True)
    publish.publish_changed(cfg, st)
    data = json.loads((directory / 'report.json').read_text())
    assert data['detections'] == [det, end] and data['hotspots'] == []
    assert len(data['combined']) == 1
    assert not (directory / 'images' / 'h4.png').exists()
    st.set_hidden('f1', 'hotspot', 4, False)
    assert group in publish.build(cfg, st, f)['combined']


def test_combine_radius_form(web):
    app, cfg, st, base = web
    c = app.test_client()
    login(c, 20006, 'campass')
    page = c.get('/flight/f1/').data
    assert b'name="combine_radius_m"' in page
    form = {'csrf_token': token(page), 'orbit_modes': 'GUIDED CIRCLE'}
    for value, expected in [('18.5', 18.5), ('999', 500), ('-1', 0), ('0', 0), ('', 0)]:
        form['combine_radius_m'] = value
        assert c.post('/flight/f1/settings', data=form).status_code == 302
        assert st.flight('f1')['settings']['combine_radius_m'] == expected
    rev = st.flight('f1')['rev']
    for invalid in ('abc', 'nan', 'inf'):
        form['combine_radius_m'] = invalid
        assert c.post('/flight/f1/settings', data=form).status_code == 400
        assert st.flight('f1')['rev'] == rev


def test_combine_radius_does_not_restart_monitor(site, monkeypatch):
    cfg, st, _ = site
    f = st.flight('f1')
    mon = monitor.Monitor(cfg, st, f)
    ticks = []

    def tick():
        ticks.append(1)
        if len(ticks) == 1:
            st.update_flight('f1', settings=dict(f['settings'], combine_radius_m=20))
        else:
            assert len(ticks) == 2
            st.update_flight('f1', settings=dict(f['settings'], threshold_c=200))
        return True

    monkeypatch.setattr(mon, 'tick', tick)
    mon.run()
    assert len(ticks) == 2


def test_covering_orbit():
    source = dict(lat=-35, lon=179.9999)
    distance = projection.gps_distance(-35, 179.9999, -35, -179.9999)
    edge = dict(key=2, lat=-35, lon=-179.9999, radius_m=distance)
    closer = dict(key=3, lat=-35, lon=179.99995, radius_m=distance)
    tied = dict(closer, key=1)
    assert publish.covering_orbit(source, [edge]) == edge
    assert publish.covering_orbit(source, [dict(edge, radius_m=distance - 0.01)]) is None
    assert publish.covering_orbit(source, [tied, edge, closer]) == tied
    assert publish.covering_orbit(source, [edge, closer, tied]) == tied


def test_published_heat_source_models(web):
    app, cfg, st, _ = web
    # Only the combined centroid is inside the small central orbit.
    orbit = dict(lat=0, lon=0, radius_m=5, start=10, end=20, mode='CIRCLE',
                 queue=True, reason=None, sweep_deg=360, next_mode='AUTO')
    d = dict(lat=0, lon=-0.0001, number=1, count=3, peak_c=80, first_t=1, last_t=2)
    h = dict(lat=0, lon=0.0001, number=1, count=3, max_c=90, first_t=1, last_t=2)
    st.write_tick('f1', orbits=[(1000000, orbit),
                                (2000000, dict(orbit, lon=0.0005, radius_m=100))],
                  items=[('detection', 1, d), ('hotspot', 1, h),
                         ('detection', 2, dict(d, number=2, lon=1))])
    near = st.create_job('f1', 1000000, 0, 0, 10, 20, store.DONE)
    other = st.create_job('f1', 2000000, 0, 0.0005, 10, 20, store.DONE)
    st.update_flight('f1', published=1)
    directory = pathlib.Path(publish.flight_dir(cfg, 'f1'))

    def published():
        publish.publish_flight(cfg, st, st.flight('f1'))
        return json.loads((directory / 'report.json').read_text())

    data = published()
    outer_view = data['orbits'][1]['splat']['view']
    assert other in outer_view
    assert data['detections'][0]['model_view'] == data['hotspots'][0]['model_view'] == outer_view
    assert 'model_view' not in data['detections'][1]
    st.update_flight('f1', settings=dict(st.flight('f1')['settings'], combine_radius_m=25))
    data = published()
    inner_view = data['orbits'][0]['splat']['view']
    assert near in inner_view and data['combined'][0]['model_view'] == inner_view
    c = app.test_client()
    login(c, 20006, 'campass')
    assert c.get('/flight/f1/data.json').get_json()['combined'] == data['combined']

    # A retry can leave an old model in the orbit table. Skip that orbit.
    retry = st.create_job('f1', 1000000, 0, 0, 10, 20, store.RUNNING)
    assert published()['combined'][0]['model_view'] == outer_view
    st.update_job(retry, state=store.FAILED)
    assert published()['combined'][0]['model_view'] == outer_view
    st.create_job('f1', 2000000, 0, 0.0005, 10, 20, store.QUEUED)
    assert 'model_view' not in published()['combined'][0]
    st.update_job(retry, state=store.DONE)
    cfg.values['public_url'] = ''
    assert 'model_view' not in published()['combined'][0]


def test_waypoint_file_needs_real_positions():
    line = '1\t0\t3\t16\t0\t0\t0\t0\t%s\t149.17\t100\t1\n'
    for bad in ('nan', 'inf'):
        with pytest.raises(ValueError):
            mission.parse_waypoint_file('QGC WPL 110\n' + line % bad)
    # the yaw parameter of a waypoint is often not a number
    ok = mission.parse_waypoint_file(
        'QGC WPL 110\n1\t0\t3\t16\t0\t0\t0\tnan\t-35.37\t149.17\t100\t1\n')
    assert ok[0]['lat'] == -35.37


def test_restart_keeps_findings_when_the_log_is_gone(site):
    cfg, st, _ = site
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    hot = st.items('f1', 'hotspot')
    summary = st.flight('f1')['summary']
    assert hot and len(st.orbits('f1')) == 1 and summary['armed_spans']
    assert not supervisor.wants_monitor(st, st.flight('f1')) or st.jobs('f1')
    for path in pathlib.Path(cfg.entry_dir(PORT2)).glob('*/*.tlog'):
        path.unlink()
    # a new threshold asks for the log to be read again
    flight = st.flight('f1')
    st.update_flight('f1', settings=dict(flight['settings'], threshold_c=120.0))
    for job in st.jobs('f1'):
        st.update_job(job['id'], state=store.FAILED)
    assert supervisor.wants_monitor(st, st.flight('f1'))
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    again = st.flight('f1')
    assert st.items('f1', 'hotspot') == hot and len(st.orbits('f1')) == 1
    assert again['summary']['armed_spans'] == summary['armed_spans']
    assert again['summary']['messages'] == summary['messages']
    assert publish.build(cfg, st, again)['threshold_c'] == 100
    assert again['summary']['settings'] == summary['settings']
    # asked once, not for ever
    assert not supervisor.wants_monitor(st, again)
    # what does not change the findings does not ask at all
    st.update_flight('f1', settings=dict(again['settings'], combine_radius_m=30.0,
                                         auto_splat=False))
    assert not supervisor.wants_monitor(st, st.flight('f1'))


def test_orbit_under_way_when_the_log_ends(site):
    cfg, st, _ = site
    base = pathlib.Path(cfg.base)
    for path in pathlib.Path(cfg.entry_dir(PORT2)).glob('*/*'):
        path.unlink()
    w, start, end, _ = util.flight_tlog(T0)
    # the log stops half way round
    half = tlogfollow.TlogParser()
    data = bytearray()
    for usec, msg in half.feed(bytes(w.data), final=True):
        if usec > start + 90 * 1000000:
            break
        data += usec.to_bytes(8, 'big') + msg.get_msgbuf()
    write_log(base, '2026_11_30_10:00:00.tlog', bytes(data))
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    orbits = st.orbits('f1')
    assert len(orbits) == 1 and not orbits[0]['queue']
    assert abs(orbits[0]['segment_end'] - (start / 1e6 + 90)) < 2


def test_unpublished_results_are_kept(site):
    cfg, st, _ = site
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    run_jobs(cfg, st, (store.DONE,))
    job = st.jobs('f1')[0]
    fdir = pathlib.Path(publish.flight_dir(cfg, 'f1'))
    splat = pathlib.Path('splats') / job['id'] / 'splat.spz'
    clip = pathlib.Path('clips') / (job['id'] + '.mkv')
    data = (fdir / splat).read_bytes()
    st.update_flight('f1', published=0)
    publish.publish_changed(cfg, st)
    held = pathlib.Path(publish.held_dir(cfg, 'f1'))
    assert not fdir.exists() and (held / splat).read_bytes() == data and (held / clip).exists()
    st.update_flight('f1', published=1)
    publish.publish_changed(cfg, st)
    assert (fdir / splat).read_bytes() == data and (fdir / clip).exists()
    assert not held.exists()


def test_unpublished_flight_splat_stays_private(site):
    cfg, st, _ = site
    st.update_flight('f1', status='stopping', published=0)
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    run_jobs(cfg, st, (store.DONE,))
    job = st.jobs('f1')[0]
    assert job['state'] == store.DONE
    assert not pathlib.Path(publish.flight_dir(cfg, 'f1')).exists()
    held = pathlib.Path(publish.held_dir(cfg, 'f1'))
    assert (held / 'splats' / job['id'] / 'splat.spz').exists()


def test_one_bad_flight_does_not_stop_publishing(site, monkeypatch):
    cfg, st, _ = site
    st.create_flight('f2', PORT2 + 2, PORT2, 'Cam', 'Second', T0, dict(config.FLIGHT_DEFAULTS))
    real = publish.build

    def build(cfg, st, flight, public=True):
        if flight['id'] == 'f1':
            raise ValueError('Out of range float values are not JSON compliant')
        return real(cfg, st, flight, public)

    monkeypatch.setattr(publish, 'build', build)
    publish.publish_changed(cfg, st)
    assert (pathlib.Path(publish.flight_dir(cfg, 'f2')) / 'report.json').exists()


def test_recording_names_in_the_entry_timezone(tmp_path):
    cfg = config.Config(str(tmp_path))
    ddir = pathlib.Path(cfg.entry_dir(21007)) / '2026-12-02'
    ddir.mkdir(parents=True)
    begin = calendar.timegm((2026, 12, 2, 8, 0, 0, 0, 0, 0))    # 19:00 at +11
    for name in ('2026_12_02_19:00:00.v3.mkv', '2026_12_02_19:00:00-1.v3.mkv'):
        (ddir / name).write_bytes(b'x' * (4 + len(name)))
        os.utime(ddir / name, (begin + 500, begin + 500))
    flight = {'id': 'f', 'port2': 21007, 'status': 'ended', 'published': 1,
              'start_usec': int((begin - 100) * 1e6),
              'settings': {'publish_video': True, 'tz_hours': 11.0},
              'summary': {'last_t': begin + 600, 'armed': False,
                          'armed_spans': [[begin + 10, begin + 400]]}}
    found = recordings.flight_files(cfg, flight)
    assert [abs(f['start'] - begin) < 1 for f in found] == [True, True]
    # two pieces begun in one second keep separate names
    names = [f['name'] for f in found]
    assert len(set(names)) == 2 and all(recordings.PUBLIC_RE.match(n) for n in names)
    # read in another timezone they are hours from the flight
    assert recordings.flight_files(
        cfg, dict(flight, settings={'publish_video': True, 'tz_hours': 0.0})) == []


def test_frame_metadata_of_the_wrong_type(tmp_path):
    from flightreport import mkv
    assert mkv.frame_summary({'telemetry': 'x'}) == (None, None, None, None)
    assert mkv.frame_summary({'telemetry': {'utc_us': 'soon', 'position': [1]}}) == (
        None, None, None, None)
    assert mkv.frame_summary({'telemetry': {'utc_us': 5000000, 'position': {
        'age_ms': 'old', 'lat_e7': 1.5, 'lon_e7': 2}}}) == (5000000, None, None, None)
    path = tmp_path / 'a.mkv'
    path.write_bytes(util.mkv_header() + util.mkv_cluster(0, ['not', 'a', 'dict'])
                     + util.mkv_cluster(40, {'hfov_deg': 'wide'}))
    index = mkv.SegmentIndex(str(path))
    assert index.update() == 2 and index.hfov_deg is None


def test_web_start_unpublished_and_bad_offset(web):
    app, cfg, st, base = web
    st.update_flight('f1', status='ended')
    c = app.test_client()
    login(c, 20006, 'campass')
    page = c.get('/').data
    assert b'Include the video recorded' in page
    r = c.post('/start', data={'csrf_token': token(page), 'port2': PORT2,
                               'video_choice': '1'})
    assert r.status_code == 302
    new = [f for f in st.flights() if f['id'] != 'f1'][0]
    # never public, not even for a moment, and without the flight's video
    assert not new['published'] and new['settings']['publish_video'] is False
    key = st.orbits('f1')[0]['key'] if st.orbits('f1') else 1
    page = c.get('/flight/f1/').data
    r = c.post('/flight/f1/orbit/%u/splat' % key,
               data={'csrf_token': token(page), 'offset_s': 'inf'})
    assert r.status_code == 400


@pytest.mark.parametrize('status,legacy', [('ended', False), ('monitoring', False),
                                         ('monitoring', True)])
def test_restart_after_first_log_expires(site, status, legacy):
    cfg, st, _ = site
    base = pathlib.Path(cfg.base)
    # a second session of the same flight, with nothing hot in it
    w, _, _, _ = util.flight_tlog(T0 + 400 * 10 ** 6, hot=30.0, detect=False)
    write_log(base, '2026_11_30_10:06:40.tlog', bytes(w.data))
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    hot = st.items('f1', 'hotspot')
    summary = st.flight('f1')['summary']
    assert hot and summary['first_tlog'].endswith('10:00:00.tlog')
    # The proxy deletes the oldest log before the monitor restarts.
    (base / 'logs' / str(PORT2) / DATE / '2026_11_30_10:00:00.tlog').unlink()
    if legacy:
        del summary['first_tlog']
    st.update_flight('f1', status=status, summary=summary)
    monitor.Monitor(cfg, st, st.flight('f1')).tick()
    replayed = st.flight('f1')['summary']
    if status == 'ended':
        assert st.items('f1', 'hotspot') == hot
        assert replayed['messages'] == summary['messages']
    else:
        assert replayed['first_tlog'].endswith('10:06:40.tlog')
        assert replayed['messages'] > 0
        assert st.track('f1')[-1][0] >= T0 // 10 ** 6 + 400


def test_live_flight_video_waits_for_the_armed_times():
    live = {'status': 'monitoring', 'start_usec': 10 ** 15, 'summary': {}}
    assert recordings.spans(live, now=2.0e9) == []
    assert recordings.spans(dict(live, status='ended'), now=2.0e9) == [(1.0e9, 2.0e9)]


def test_failed_withdrawal_is_tried_again(site, monkeypatch):
    cfg, st, _ = site
    publish.publish_changed(cfg, st)
    fdir = pathlib.Path(publish.flight_dir(cfg, 'f1'))
    assert (fdir / 'report.json').exists()
    st.update_flight('f1', published=0)
    real = shutil.rmtree

    def broken(path, *a, **kw):
        raise OSError(5, 'Input/output error')

    monkeypatch.setattr(shutil, 'rmtree', broken)
    publish.publish_changed(cfg, st)
    flight = st.flight('f1')
    assert flight['rev'] != flight['published_rev'] and fdir.exists()
    monkeypatch.setattr(shutil, 'rmtree', real)
    publish.publish_changed(cfg, st)
    assert not fdir.exists()


def test_result_fetch_is_retried_before_the_server_cleans(site, monkeypatch):
    cfg, st, _ = site
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    real = jobs.JobRunner.collect
    calls = []

    def flaky(self, job, host):
        calls.append(job['id'])
        if len(calls) < 3:
            return 'could not fetch splat.spz'
        return real(self, job, host)

    monkeypatch.setattr(jobs.JobRunner, 'collect', flaky)
    run_jobs(cfg, st, (store.DONE, store.FAILED))
    assert st.jobs('f1')[0]['state'] == store.DONE and len(calls) == 3


def test_coverage_does_not_count_a_hole(tmp_path):
    ddir = tmp_path / DATE
    ddir.mkdir()
    start = T0 + 20 * 10 ** 6
    positions = [(start + i * 200000, 10 ** 7 + i, 2 * 10 ** 7 + i) for i in range(600)]
    # frames for the first 20 s and the last 20 s of a two minute orbit
    holed = positions[:100] + positions[500:]
    (ddir / '2026_11_30_10:00:01.v3.mkv').write_bytes(util.flight_mkv(holed, 0))
    fv = video.FlightVideo(str(tmp_path), T0)
    times = clocksync.PositionTimes()
    for usec, lat, lon in positions:
        times.add(usec, lat, lon)
    fv.update(times)
    sel = fv.select(start, start + 120 * 10 ** 6, 0)
    assert sel['frames'] <= 110 and sel['coverage'] < 0.3


def test_first_log_is_the_first_of_several(tmp_path):
    d = tmp_path / DATE
    d.mkdir()
    for i, name in enumerate(('2026_11_30_10:00:00.tlog', '2026_11_30_10:05:00.tlog')):
        w = util.TlogWriter()
        w.heartbeat(T0 + i * 300 * 10 ** 6, util.COPTER_AUTO)
        (d / name).write_bytes(bytes(w.data))
        os.utime(d / name, (time.time() - 60, time.time() - 60))
    f = tlogfollow.TlogFollower(str(tmp_path))
    assert len(list(f.poll())) == 2
    assert f.first_path.endswith('10:00:00.tlog') and f.position()[0].endswith('10:05:00.tlog')


def test_mission_of_another_vehicle_is_ignored(site):
    cfg, st, _ = site
    m = monitor.Monitor(cfg, st, st.flight('f1'))
    w = util.TlogWriter()
    w.heartbeat(T0, util.COPTER_AUTO)
    for target in (9, 1):
        w.add(T0 + 1000, mavlink.MAVLink_mission_count_message(target, 1, 1), sysid=255)
        w.add(T0 + 2000, mavlink.MAVLink_mission_item_int_message(
            target, 1, 0, 3, 16, 0, 1, 0, 0, 0, 0, target * 10 ** 7, 10 ** 8, 50), sysid=255)
        w.add(T0 + 3000, mavlink.MAVLink_mission_ack_message(255, 0, 0), sysid=target)
        for usec, msg in tlogfollow.TlogParser().feed(bytes(w.data), final=True):
            m.handle(usec, msg)
        w = util.TlogWriter()
        assert (m.mission.items is None) == (target == 9)
    assert m.mission.items[0]['lat'] == 1.0


def test_interrupted_move_is_not_taken_for_whole(tmp_path):
    old, new = tmp_path / 'old', tmp_path / 'new'
    (old / 'clips').mkdir(parents=True)
    (old / 'clips' / 'a.mkv').write_bytes(b'whole')
    (new / 'clips').mkdir(parents=True)
    (new / 'clips' / ('a.mkv' + publish.PART)).write_bytes(b'wh')
    publish.move_kept(str(old), str(new))
    assert (new / 'clips' / 'a.mkv').read_bytes() == b'whole'
    assert sorted(os.listdir(new / 'clips')) == ['a.mkv']


def test_move_to_another_filesystem_keeps_the_original_until_whole(tmp_path, monkeypatch):
    old, new = tmp_path / 'old', tmp_path / 'new'
    (old / 'splats' / 'j1').mkdir(parents=True)
    (old / 'splats' / 'j1' / 'splat.spz').write_bytes(b'whole')
    real = os.rename

    def rename(a, b):
        if not str(a).endswith(publish.PART):
            raise OSError(18, 'cross-device')
        real(a, b)
    monkeypatch.setattr(os, 'rename', rename)

    def stopped(*a, **kw):
        raise KeyboardInterrupt
    monkeypatch.setattr(shutil, 'copytree', stopped)
    with pytest.raises(KeyboardInterrupt):
        publish.move_kept(str(old), str(new))
    assert (old / 'splats' / 'j1' / 'splat.spz').read_bytes() == b'whole'
    monkeypatch.undo()
    monkeypatch.setattr(os, 'rename', rename)
    publish.move_kept(str(old), str(new))
    assert (new / 'splats' / 'j1' / 'splat.spz').read_bytes() == b'whole'
    assert not (old / 'splats').exists()


def test_report_skips_the_log_before_the_last_report(site):
    cfg, st, _ = site
    flight = dict(st.flight('f1'))
    flight['settings'] = dict(flight['settings'], not_before=T0 * 1.0e-6 + 5)
    m = monitor.Monitor(cfg, st, flight)
    seen = []
    m.handle = lambda usec, msg: seen.append(usec)
    w = util.TlogWriter()
    for dt in (1, 4, 6, 9):
        w.heartbeat(T0 + dt * 10 ** 6, util.COPTER_AUTO)
    m.follower.poll = lambda: tlogfollow.TlogParser().feed(bytes(w.data), final=True)
    m.make_images = lambda final: None
    m.tick()
    assert seen == [T0 + 6 * 10 ** 6, T0 + 9 * 10 ** 6]


@pytest.mark.parametrize('expired', [False, True])
def test_threshold_change_waits_for_replay(web, expired):
    app, cfg, st, base = web
    st.update_flight('f1', status='stopping')
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    st.set_hidden('f1', 'hotspot', 1, True)
    if expired:
        (base / 'logs' / str(PORT2) / st.flight('f1')['summary']['first_tlog']).unlink()
    c = app.test_client()
    login(c, 20006, 'campass')
    page = c.get('/flight/f1/').data
    c.post('/flight/f1/settings', data={'csrf_token': token(page), 'threshold_c': '120',
                                        'orbit_modes': 'GUIDED LOITER'})
    assert ('hotspot', 1) in st.hidden('f1')
    pending = c.get('/flight/f1/data.json').get_json()
    assert pending['threshold_c'] == 100 and pending['active']
    monitor.Monitor(cfg, st, st.flight('f1')).run()
    assert (('hotspot', 1) in st.hidden('f1')) == expired
    assert c.get('/flight/f1/data.json').get_json()['threshold_c'] == (100 if expired else 120)
    summary = c.get('/flight/f1/data.json').get_json()['summary']
    assert ('unavailable_settings' in summary) == expired


def test_ended_video_growth_and_space_retry(site, monkeypatch):
    cfg, st, _ = site
    path = write_log(pathlib.Path(cfg.base), '2026_11_30_10:00:01.v1.ts', b'A')
    begin = time.mktime((2026, 11, 30, 10, 0, 1, 0, 0, -1))
    os.utime(path, (begin, begin))
    st.update_flight('f1', status='ended', start_usec=int(begin * 1e6),
                     summary={'armed_spans': [[begin, begin + 60]]})
    clock = [time.monotonic()]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    cfg.values['public_min_free_mb'] = 10 ** 12
    publish.publish_changed(cfg, st)
    fdir = pathlib.Path(publish.flight_dir(cfg, 'f1'))
    assert not (fdir / 'video').exists()
    assert not publish.publish_changed(cfg, st)
    cfg.values['public_min_free_mb'] = 0
    assert not publish.publish_changed(cfg, st)
    clock[0] += publish.VIDEO_RETRY_S
    for data in (b'A', b'ABC'):
        path.write_bytes(data)
        assert not publish.publish_changed(cfg, st)
        os.utime(path, (begin + len(data), begin + len(data)))
        assert publish.publish_changed(cfg, st)
        video = next(v for v in json.loads((fdir / 'report.json').read_text())['videos']
                     if v['stream'] == 1)
        assert video['size'] == len(data) and (fdir / video['file']).read_bytes() == data
    assert not publish.publish_changed(cfg, st)


def test_manifest_write_failure_retries_before_piece_expires(site, monkeypatch):
    cfg, st, _ = site
    base = pathlib.Path(cfg.base)
    first = write_log(base, '2026_11_30_10:00:01.v1.ts', b'A')
    second = write_log(base, '2026_11_30_10:00:12.v1.ts', b'Z')
    begin = time.mktime((2026, 11, 30, 10, 0, 1, 0, 0, -1))
    for path in (first, second):
        os.utime(path, (begin + 20, begin + 20))
    st.update_flight('f1', status='ended', start_usec=int(begin * 1e6),
                     summary={'armed_spans': [[begin, begin + 60]]})
    assert publish.publish_changed(cfg, st)
    vdir = pathlib.Path(publish.flight_dir(cfg, 'f1')) / 'video'
    manifest = next(vdir.glob('*.v1.ts.parts'))
    archive = next(vdir.glob('*.v1.ts'))
    first.write_bytes(b'ABC')
    os.utime(first, (begin + 20, begin + 20))
    clock = [time.monotonic()]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    original = publish.write_atomic

    def fail_manifest(path, data):
        if pathlib.Path(path) == manifest:
            raise OSError('manifest unavailable')
        original(path, data)

    monkeypatch.setattr(publish, 'write_atomic', fail_manifest)
    assert publish.publish_changed(cfg, st)
    assert archive.read_bytes() == b'ABCZ'
    assert not publish.publish_changed(cfg, st)
    monkeypatch.setattr(publish, 'write_atomic', original)
    clock[0] += publish.VIDEO_RETRY_S
    first.unlink()
    assert not publish.publish_changed(cfg, st)
    assert archive.read_bytes() == b'ABCZ'
    first.write_bytes(b'ABC')
    os.utime(first, (begin + 20, begin + 20))
    assert publish.publish_changed(cfg, st)
    assert list(json.loads(manifest.read_text()).values()) == [3, 4]
    manifest.unlink()
    assert publish.publish_changed(cfg, st)
    assert list(json.loads(manifest.read_text()).values()) == [3, 4]
    first.unlink()
    second.write_bytes(b'ZZ')
    os.utime(second, (begin + 21, begin + 21))
    assert publish.publish_changed(cfg, st)
    assert archive.read_bytes() == b'ABCZZ'


def test_video_withdrawal_retries_on_error(site, monkeypatch):
    cfg, st, _ = site
    publish.publish_changed(cfg, st)
    flight = st.flight('f1')
    vdir = pathlib.Path(publish.flight_dir(cfg, 'f1')) / 'video'
    vdir.mkdir(exist_ok=True)
    (vdir / 'recording.ts').write_bytes(b'video')
    st.update_flight('f1', settings=dict(flight['settings'], publish_video=False))
    with monkeypatch.context() as m:
        def denied(*args, **kwargs):
            raise PermissionError()
        m.setattr(os, 'unlink', denied)
        publish.publish_changed(cfg, st)
    flight = st.flight('f1')
    assert flight['published_rev'] != flight['rev'] and vdir.exists()
    assert publish.publish_changed(cfg, st) and not vdir.exists()


def test_unpublishing_closes_the_public_directory_first(site, monkeypatch):
    cfg, st, _ = site
    flight = st.flight('f1')
    fdir = publish.flight_dir(cfg, 'f1')
    os.makedirs(os.path.join(fdir, 'splats', 'j1'))

    def full(src, dst):
        raise OSError(28, 'no space')
    monkeypatch.setattr(publish, 'move_kept', full)
    with pytest.raises(OSError):
        publish.publish_flight(cfg, st, dict(flight, published=0))
    assert os.stat(fdir).st_mode & 0o077 == 0
    monkeypatch.undo()
    publish.publish_flight(cfg, st, dict(flight, published=1))
    assert os.stat(fdir).st_mode & 0o777 == 0o755


def test_hover_and_straight_leg_have_no_circle():
    s = modes.OrbitSettings()
    hover = [(T0 * 1e-6 + i, util.LAT0 + 1e-7 * math.sin(i / 9.0),
              util.LON0 + 1e-7 * math.cos(i / 9.0), 50.0) for i in range(180)]
    leg = [(T0 * 1e-6 + i, util.LAT0 + i * 1e-4, util.LON0, 50.0) for i in range(180)]
    for track in (hover, leg):
        o = modes.assess_orbit(track[0][0], track[-1][0], 'AUTO', True, track, s)
        assert not o['queue'] and o['reason'] == 'path is not a circle'
        assert 'lat' not in o and 'radius_m' not in o
