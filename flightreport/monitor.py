"""Watch one flight: read its tlog and thermal recordings as the proxy
writes them and record what is found.

This process reads files only. It never opens a network connection of
any kind and has no means of sending MAVLink.
"""
import math
import os
import sys
import time

from . import (config, detections, hotspots, mission, modes, projection, recordings,
               store, terrain, views,
               tlogfollow, video)
from .clocksync import PositionTimes

TICK_S = 1.0
# how long past an orbit's end to wait for its video (tlog time)
VIDEO_WAIT_S = 120.0
IMAGE_QUIET_S = 20.0        # log time without a sighting before images are made
SIGHTING_POSITION_STALE_S = 5.0
IMAGES_PER_TICK = 6
BUSY = 500                  # messages in a tick that mean there is a backlog
# a vehicle entry's tlogs are searched this far back for the mission
MISSION_LOOKBACK_US = 24 * 3600 * 1000000


class Monitor:
    def __init__(self, cfg, st, flight):
        self.cfg = cfg
        self.store = st
        self.flight_id = flight['id']
        self.settings = flight['settings']
        self.auto_splat = self.settings.get('auto_splat', True)
        self.start_usec = flight['start_usec']
        self.not_before = self.settings.get('not_before') or 0
        entry_dir = cfg.entry_dir(flight['port2'])
        self.follower = tlogfollow.TlogFollower(entry_dir, start_usec=self.start_usec)
        self.end_t = None
        if flight['status'] == 'ended':
            self.end_t = (flight['summary'] or {}).get('end_t')
        self.video = video.FlightVideo(
            entry_dir, self.start_usec, self.end_t, self.settings.get('tz_hours'))
        self.mission_follower = None
        if flight['vehicle_port2'] and not flight['mission']:
            self.mission_follower = tlogfollow.TlogFollower(
                cfg.entry_dir(flight['vehicle_port2']),
                start_usec=self.start_usec - MISSION_LOOKBACK_US)
        self.uploaded_mission = flight['mission']
        self.modes = modes.ModeTracker()
        self.pose = hotspots.Pose()
        self.pose.model = terrain.Terrain(cfg.terrain_dir)
        self.positions = PositionTimes()
        self.hotspots = hotspots.Hotspots(
            float(self.settings.get('threshold_c') or 0),
            cfg['thermal_width'], cfg['thermal_height'], cfg['thermal_hfov_deg'])
        self.tracks = detections.DetectionTracks()
        self.mission = mission.MissionCollector()
        self.mission_version = -1
        self.orbit_settings = modes.OrbitSettings(
            orbit_modes=tuple(self.settings['orbit_modes']),
            end_modes=tuple(self.settings['end_modes']),
            min_s=float(self.settings['orbit_min_s']),
            min_sweep_deg=float(self.settings['orbit_min_sweep_deg']))
        self.track = []             # (t, lat, lon, relative alt) at 1 Hz
        self.new_track = []
        self.new_items = []
        self.new_orbits = []
        self.last_t = 0.0           # log time of the newest message
        # an ended flight is replayed only up to where it ended: the
        # entry's log goes on into its next flight
        self.past_end = False
        self.mission_past_end = False
        self.old_summary = flight['summary']
        saved_hfov = self.old_summary.get('hfov_deg')
        if saved_hfov is not None:
            self.hotspots.hfov_deg = saved_hfov
        self.cleared = False
        self.first_tlog = None
        # A partial replay would discard findings from expired logs.
        self.keep = False
        self.expected_first_tlog = None
        if flight['status'] == 'ended' and self.old_summary.get('messages'):
            self.expected_first_tlog = self.old_summary.get('first_tlog')
            self.keep = not self.expected_first_tlog or not os.path.exists(
                os.path.join(entry_dir, self.expected_first_tlog))
        self.last_growth = time.time()
        self.counts = {'messages': 0, 'thermal_reports': 0, 'detection_reports': 0}
        self.autopilot_comp = None
        self.orbit_run = []
        self.sightings = {}         # (kind, number): views.Sightings
        # images from an earlier run, kept where they cannot be made again:
        # the proxy deletes an entry's oldest recordings
        old_items = {kind: st.items(flight['id'], kind)
                     for kind in ('hotspot', 'detection')}
        self.old_images = {
            (kind, self.source_key(kind, item)): item['images']
            for kind in ('hotspot', 'detection') for item in old_items[kind]
            if item.get('images')}
        st.stabilize_hidden(flight['id'], old_items)
        applied = flight['summary'].get('settings') or {}
        if applied.get('threshold_c') != self.settings.get('threshold_c'):
            # new settings number the hotspots afresh
            self.old_images = {k: v for k, v in self.old_images.items() if k[0] != 'hotspot'}
        self.sighted = {}           # (kind, number): log time of the last one
        self.images = {}            # (kind, number): (picks made, image dicts)

    # tlog messages

    def handle(self, usec, msg):
        t = usec * 1.0e-6
        name = msg.get_type()
        sysid = msg.get_srcSystem()
        compid = msg.get_srcComponent()
        self.counts['messages'] += 1
        self.last_t = max(self.last_t, t)
        if name == 'HEARTBEAT':
            if modes.is_autopilot(msg) and self.modes.sysid in (None, sysid):
                self.autopilot_comp = compid
            self.modes.handle(t, sysid, compid, msg)
            for seg in self.modes.closed():
                self.segment_closed(seg)
            return
        if name.startswith('MISSION_') and self.mission_follower is None:
            # to or from the vehicle being reported on: a link may carry others
            if self.modes.sysid is not None and self.modes.sysid in (
                    sysid, getattr(msg, 'target_system', None)):
                self.mission.handle(msg)
            return
        # everything else must come from the vehicle being reported on
        if self.modes.sysid is None or sysid != self.modes.sysid:
            return
        if name == 'GLOBAL_POSITION_INT':
            if compid != self.autopilot_comp:
                return
            if not msg.lat and not msg.lon:
                return
            self.pose.handle(t, msg)
            self.positions.add(usec, msg.lat, msg.lon)
            sec = int(t)
            if not self.track or self.track[-1][0] != sec:
                point = (sec, msg.lat * 1.0e-7, msg.lon * 1.0e-7,
                         msg.alt * 1.0e-3, msg.relative_alt * 1.0e-3)
                self.track.append((point[0], point[1], point[2], point[4]))
                self.new_track.append(point)
        elif name == 'CAMERA_THERMAL_RANGE':
            self.counts['thermal_reports'] += 1
            g = self.hotspots.handle(t, sysid, compid, msg, self.pose)
            if g is not None:
                self.sighting('hotspot', g.number, usec, g.lat, g.lon, msg.max,
                              (msg.max_point_x, msg.max_point_y))
        elif name == 'DATA96':
            tr = self.tracks.handle(t, sysid, compid, msg)
            if tr is not None:
                self.counts['detection_reports'] += 1
                if not tr.lost:
                    self.sighting('detection', tr.number, usec, tr.det['lat'],
                                  tr.det['lon'], tr.det['peak_c'] or 0.0)
        elif name in ('GIMBAL_DEVICE_ATTITUDE_STATUS', 'ATTITUDE',
                      'AUTOPILOT_STATE_FOR_GIMBAL_DEVICE', 'TERRAIN_REPORT',
                      'HOME_POSITION'):
            # the vehicle's own state comes from its autopilot only
            if name != 'GIMBAL_DEVICE_ATTITUDE_STATUS' and compid != self.autopilot_comp:
                return
            if name == 'TERRAIN_REPORT' and not self.terrain_applies(msg):
                return
            self.pose.handle(t, msg)

    # images

    def sighting(self, kind, number, usec, lat, lon, score, mark=None):
        """Note where the aircraft was when it saw a heat source"""
        if (self.pose.position is None or
                usec * 1.0e-6 - self.pose.position[0] > SIGHTING_POSITION_STALE_S):
            return
        _, vlat, vlon, valt, height = self.pose.position
        key = (kind, number)
        s = self.sightings.setdefault(key, views.Sightings())
        # height above home stands for height above the source
        elevation = math.degrees(math.atan2(
            height, projection.gps_distance(lat, lon, vlat, vlon)))
        s.add(usec, views.bearing_deg(lat, lon, vlat, vlon), score,
              mark[0] if mark else None, mark[1] if mark else None, elevation)
        if kind == 'detection':
            tr = self.tracks.tracks[number - 1]
            above = height
            if tr.det['alt'] is not None and valt - tr.det['alt'] > 1.0:
                above = valt - tr.det['alt']
            ground = projection.gps_distance(lat, lon, vlat, vlon)
            tr.seen(math.hypot(above, ground), math.degrees(math.atan2(above, ground)),
                    self.pose.slew_dps(usec * 1.0e-6))
        self.sighted[key] = usec * 1.0e-6

    def make_images(self, final):
        """Write the images of sources that have gone quiet"""
        out_dir = os.path.join(self.cfg.work_dir, self.flight_id, 'images')
        made = 0
        for key, s in self.sightings.items():
            if not final and self.last_t - self.sighted[key] < IMAGE_QUIET_S:
                continue
            if key[0] == 'hotspot' and self.hotspots.groups[key[1] - 1].merged_into:
                continue
            shown = s.picks()
            picks = shown + s.more(shown)
            want = tuple((p[0], p[1]) for p in picks)
            if self.images.get(key, (None,))[0] == want:
                continue
            if made >= IMAGES_PER_TICK and not final:
                break
            frames = [self.video.frame_at(p[1]) for p in picks]
            if not final and self.last_t - self.sighted[key] < VIDEO_WAIT_S and any(
                    f is None and not after for f, after in frames):
                continue        # its video is still to come
            os.makedirs(out_dir, mode=0o700, exist_ok=True)
            images = []
            for (sector, usec, _, x, y, elevation), (frame, _) in zip(picks, frames):
                if frame is None:
                    continue
                name = '%s%u-%u.png' % (key[0][0], key[1], usec // 1000)
                path = os.path.join(out_dir, name)
                made += 1
                mark = (x, y) if x is not None else None
                if key[0] == 'detection':
                    # the frame the camera found it in, and where
                    seen = self.video.detection_frame(
                        usec, self.tracks.tracks[key[1] - 1].key[-1])
                    if seen is not None:
                        frame, mark = seen
                image = views.make_image(frame, path, mark)
                if image is None:
                    continue
                image.update(file=name, t=usec * 1.0e-6, **{'from': views.COMPASS[sector]})
                if elevation is not None:
                    image['elevation'] = round(elevation)
                if (sector, usec) not in [(p[0], p[1]) for p in shown]:
                    image['more'] = True    # only in the gallery
                images.append(image)
            sources = self.hotspots.groups if key[0] == 'hotspot' else self.tracks.tracks
            source = sources[key[1] - 1]
            old = self.old_images.get((key[0], self.source_key(key[0], source)), [])
            if len(images) < len(picks) and len(old) > len(images) and all(
                    os.path.exists(os.path.join(out_dir, im['file'])) for im in old):
                images = old
            self.images[key] = (want, images)
            source.changed = True

    def item(self, kind, source):
        d = source.as_dict()
        d['source_key'] = self.source_key(kind, d)
        images = self.images.get((kind, source.number), (None, []))[1]
        if not images:
            images = self.old_images.get((kind, d['source_key']), [])
        d['images'] = images
        return d

    @staticmethod
    def source_key(kind, source):
        """A replay-stable identity from the source's first report."""
        if isinstance(source, dict):
            first_t = source.get('source_t', source['first_t'])
            object_id = source.get('object_id', 0)
        else:
            first_t = getattr(source, 'source_t', source.first_t)
            object_id = source.det.get('object_id', 0) if kind == 'detection' else 0
        return int(round(first_t * 1000000.0)) * 1024 + int(object_id) % 1024

    def terrain_applies(self, msg):
        """A TERRAIN_REPORT is used only for the ground under the vehicle"""
        if msg.spacing == 0 or self.pose.position is None:
            return False
        _, lat, lon, _, _ = self.pose.position
        return projection.gps_distance(lat, lon, msg.lat * 1.0e-7,
                                       msg.lon * 1.0e-7) < 200.0

    # orbits

    def segment_closed(self, seg):
        if seg.mode in self.orbit_settings.orbit_modes and seg.armed:
            # a pilot may go between orbit modes at one site (GUIDED to
            # reposition, CIRCLE again): the run of them is one orbit
            self.orbit_run.append(seg)
            if seg.next_mode in self.orbit_settings.orbit_modes:
                return
        if not self.orbit_run:
            return
        # also reached when the run ended by disarming in an orbit mode
        run, self.orbit_run = self.orbit_run, []
        seg = run[-1]
        first = run[0]
        longest = max(run, key=lambda s: s.end - s.start)
        found = modes.assess_orbit(first.start, seg.end, seg.next_mode, True,
                                   self.track, self.orbit_settings,
                                   fit=(longest.start, longest.end))
        found.update(mode=longest.mode, next_mode=seg.next_mode,
                     segment_start=first.start, segment_end=seg.end)
        if 'lat' in found:
            found['target'] = self.orbit_target(found)
        self.new_orbits.append((int(first.start * 1.0e6), found))

    def orbit_target(self, orbit):
        """What the orbit was around: a camera detection or hotspot group
        seen during it inside the circle, else its centre"""
        best = None
        candidates = [('detection', tr.number, tr.det['lat'], tr.det['lon'],
                       tr.first_t, tr.last_t) for tr in self.tracks.tracks]
        candidates += [('hotspot', g.number, g.lat, g.lon, g.first_t, g.last_t)
                       for g in self.hotspots.groups if g.merged_into is None]
        for source, number, lat, lon, first_t, last_t in candidates:
            if last_t < orbit['start'] or first_t > orbit['end']:
                continue
            d = projection.gps_distance(orbit['lat'], orbit['lon'], lat, lon)
            if d > orbit['radius_m']:
                continue
            # a camera detection is preferred to a hotspot group
            rank = (0 if source == 'detection' else 1, d)
            if best is None or rank < best[0]:
                best = (rank, {'lat': lat, 'lon': lon, 'source': source,
                               'number': number})
        if best is not None:
            return best[1]
        return {'lat': orbit['lat'], 'lon': orbit['lon'], 'source': 'centre'}

    # jobs

    def start_jobs(self):
        """Queue splats for new orbits and for requests from the UI"""
        have = {}
        for job in self.store.jobs(self.flight_id):
            have.setdefault(job['orbit'], []).append(job)
        for orbit in self.store.orbits(self.flight_id):
            if 'lat' not in orbit:
                if orbit['request'] == 'splat':
                    self.store.clear_orbit_request(self.flight_id, orbit['key'])
                continue
            wanted = orbit['request'] == 'splat'
            first = orbit['queue'] and self.auto_splat \
                and orbit['key'] not in have
            if not (wanted or first):
                continue
            target = orbit['target']
            self.store.create_job(self.flight_id, orbit['key'], target['lat'],
                                  target['lon'], int(orbit['start'] * 1.0e6),
                                  int(orbit['end'] * 1.0e6), store.WAITING_VIDEO)
            if wanted:
                self.store.clear_orbit_request(self.flight_id, orbit['key'])

    def cut_jobs(self, final):
        """Cut the video for jobs whose frames have arrived"""
        offsets = {o['key']: o['offset_us'] for o in self.store.orbits(self.flight_id)}
        for job in self.store.jobs(self.flight_id, store.MONITOR_STATES):
            if job['cancel']:
                self.store.update_job(job['id'], state=store.CANCELLED,
                                      finished=time.time())
                continue
            sel = self.video.select(job['start_usec'], job['end_usec'],
                                    offsets.get(job['orbit']))
            waited = self.last_t - job['end_usec'] * 1.0e-6 > VIDEO_WAIT_S
            if not sel['clock']:
                if job['state'] != store.WAITING_CLOCK:
                    self.store.update_job(job['id'], state=store.WAITING_CLOCK)
                continue
            if not sel['after'] and not waited and not final:
                if job['state'] != store.WAITING_VIDEO:
                    self.store.update_job(job['id'], state=store.WAITING_VIDEO)
                continue
            if sel['frames'] < video.MIN_FRAMES or sel['coverage'] < video.MIN_COVERAGE:
                self.store.update_job(
                    job['id'], state=store.FAILED, finished=time.time(),
                    frames=sel['frames'], coverage=sel['coverage'],
                    error='the recorded thermal video has %u frames covering %.0f%% '
                          'of the orbit' % (sel['frames'], sel['coverage'] * 100))
                continue
            out_dir = os.path.join(self.cfg.work_dir, self.flight_id)
            os.makedirs(out_dir, mode=0o700, exist_ok=True)
            path = os.path.join(out_dir, job['id'] + '.mkv')
            try:
                frames = video.mkv.cut(sel['parts'], path)
            except (OSError, video.mkv.BadFile, video.mkv.NeedMore) as e:
                self.store.update_job(job['id'], state=store.FAILED,
                                      finished=time.time(),
                                      error='could not cut the video: %s' % e)
                continue
            self.store.update_job(
                job['id'], state=store.QUEUED, input_path=path, frames=frames,
                coverage=sel['coverage'], input_size=os.path.getsize(path),
                input_sha256=video.sha256_file(path))

    # one pass

    def tick(self, final=False):
        """Read what is new and write it down. Returns the number of
        messages read."""
        before = self.counts['messages']
        # the recording's field of view places the hotspots read below
        self.use_video()
        for usec, msg in () if self.past_end else self.follower.poll():
            if self.end_t is not None and usec * 1.0e-6 > self.end_t:
                self.past_end = True
                break
            if usec * 1.0e-6 <= self.not_before:
                continue
            self.handle(usec, msg)
        # not until the vehicle is known: its messages are picked by that
        if self.mission_follower is not None and not self.mission_past_end \
                and self.modes.sysid is not None:
            for usec, msg in self.mission_follower.poll(max_chunks=None if final else 1):
                if self.end_t is not None and usec * 1.0e-6 > self.end_t:
                    self.mission_past_end = True    # the entry's next flight
                    break
                if msg.get_type().startswith('MISSION_') and self.modes.sysid is not None \
                        and self.modes.sysid in (msg.get_srcSystem(),
                                                 getattr(msg, 'target_system', None)):
                    self.mission.handle(msg)
        read = self.counts['messages'] - before
        if read:
            self.last_growth = time.time()
        self.first_tlog = self.follower.first_path
        if self.expected_first_tlog and read and self.first_tlog != self.expected_first_tlog:
            self.keep = True
        self.tracks.idle(self.last_t)
        self.use_video()

        clear = False
        if final:
            # what was being flown when the log stopped
            self.modes.finish()
            for seg in self.modes.closed():
                self.segment_closed(seg)
        if not self.keep and not self.cleared and self.counts['messages']:
            # a replay rebuilds these, perhaps with a new threshold. They
            # are kept when the proxy no longer has the log to replay.
            self.cleared = True
            clear = True
        if not self.keep:
            self.make_images(final)
        items = self.new_items
        self.new_items = []
        for tr in self.tracks.tracks:
            if tr.changed:
                tr.changed = False
                items.append(('detection', tr.number, self.item('detection', tr)))
        for g in self.hotspots.groups:
            if g.changed:
                g.changed = False
                items.append(('hotspot', g.number, self.item('hotspot', g)))
        if self.uploaded_mission is None and self.mission.version != self.mission_version:
            self.mission_version = self.mission.version
            if self.mission.items is not None:
                items.append(('mission', 0, {'items': self.mission.items}))
        new_track, self.new_track = self.new_track, []
        new_orbits, self.new_orbits = self.new_orbits, []
        summary = self.summary()
        if self.old_summary and (self.keep or not self.counts['messages']):
            updated, end_t = summary['updated'], summary['end_t']
            summary = dict(self.old_summary)
            summary.update(updated=updated, end_t=end_t)
            if self.keep or final:
                summary['unavailable_settings'] = config.replay_settings(self.settings)
        if self.keep:
            items, new_track, new_orbits = [], [], []
        applied = self.old_summary.get('settings', self.settings)
        self.store.write_tick(self.flight_id, items, new_track, new_orbits, summary,
                              clear=clear, clear_hidden_hotspots=(
                                  applied.get('threshold_c') != self.settings.get('threshold_c')))
        self.start_jobs()
        self.cut_jobs(final)
        return read

    def use_video(self):
        self.video.update(self.positions)
        hfov = self.video.hfov_deg()
        if hfov:
            self.hotspots.hfov_deg = hfov

    def summary(self):
        cur = self.modes.current
        clock = self.video.clock()
        path, offset = self.follower.position()
        return {
            'updated': time.time(),
            'last_t': self.last_t,
            'tlog': path,
            'first_tlog': self.first_tlog,
            'tlog_offset': offset,
            'sysid': self.modes.sysid,
            'vehicle_type': self.modes.vehicle_type,
            'mode': cur.mode if cur else None,
            'armed': cur.armed if cur else None,
            'armed_spans': recordings.armed_spans(self.modes.segments),
            'end_t': self.end_t,
            'messages': self.counts['messages'],
            'thermal_reports': self.counts['thermal_reports'],
            'detection_reports': self.counts['detection_reports'],
            'hotspot_points': self.hotspots.points,
            'hotspot_unprojected': self.hotspots.unprojected,
            'video_files': clock[2],
            'video_frames': self.video.frame_count(),
            'video_slot': self.video.slot,
            'clock_offset_us': clock[0],
            'clock_files': clock[1],
            'hfov_deg': self.hotspots.hfov_deg,
            'settings': config.replay_settings(self.settings),
        }

    def run(self):
        idle_stop = float(self.cfg['idle_stop_s'])
        while True:
            flight = self.store.flight(self.flight_id)
            if flight is None or config.replay_settings(flight['settings']) != \
                    config.replay_settings(self.settings):
                return      # gone, or to be read again with new settings
            self.auto_splat = flight['settings'].get('auto_splat', True)
            if flight['status'] == 'stopping' and self.end_t is None:
                # what arrives after the stop is not waited for
                self.end_t = time.time()
            read = self.tick()
            if read >= BUSY or (read and flight['status'] != 'monitoring'):
                continue
            if read:
                time.sleep(TICK_S)
                continue
            if flight['status'] == 'ended':
                # asked for after the flight: do what the recordings allow
                self.tick(final=True)
                return
            if flight['status'] == 'stopping':
                self.end_t = self.last_t
                self.tick(final=True)
                self.store.update_flight(self.flight_id, status='ended')
                return
            if time.time() - self.last_growth > idle_stop:
                self.store.update_flight(self.flight_id, status='stopping')
            time.sleep(TICK_S)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        sys.exit('usage: python3 -m flightreport.monitor FLIGHT_ID')
    cfg = config.Config()
    st = store.Store(cfg.db_path)
    flight = st.flight(argv[0])
    if flight is None:
        sys.exit('no such flight')
    Monitor(cfg, st, flight).run()


if __name__ == '__main__':
    main()
