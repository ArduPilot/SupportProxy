"""The raw thermal recordings of a flight: which frames cover a time
range of the tlog, and cutting them out."""
import hashlib
import os
import re

from . import clocksync, mkv, recordings

MKV_RE = re.compile(r'^\d{4}_\d{2}_\d{2}_\d{2}:\d{2}:\d{2}(?:-\d+)?\.v(\d)\.mkv$')
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')

PAD_US = 3000000
FRAME_TOL_US = 300000       # how far a frame may be from the time asked for
MIN_FRAMES = 50
# a detection report is repeated in the frames of this long after its image
REPORT_US = 2500000
MIN_COVERAGE = 0.5
# camera time going back this far between frames is a clock step
STEP_US = 5000000
END_MARGIN_S = 5 * 60


class Recording:
    """One recorded file and the offset of its camera clock"""

    def __init__(self, path):
        self.index = mkv.SegmentIndex(path)
        self.prefix = None
        self.offset_us = None
        self._tried = 0
        self._tried_positions = 0

    def first_utc(self):
        for frame in self.index.frames:
            if frame[2]:
                return frame[2]
        return None

    def update(self, positions):
        added = self.index.update()
        if self.prefix is None and self.index.prefix_len is not None:
            try:
                with open(self.index.path, 'rb') as f:
                    self.prefix = mkv.read_prefix(f)[0]
            except (OSError, mkv.BadFile, mkv.NeedMore):
                pass
        # look for the clock offset again as frames arrive
        n = len(self.index.frames)
        known = len(positions.times)
        if self.offset_us is None and n and (
                n >= self._tried + 25 or known >= self._tried_positions + 50):
            self._tried = n
            self._tried_positions = known
            triples = [f[3:6] for f in self.index.frames]
            self.offset_us = clocksync.offset_us(triples, positions)
        return added


class FlightVideo:
    """The .vN.mkv files of an entry from a start time on"""

    def __init__(self, entry_dir, start_usec, end_t=None, tz_hours=None):
        self.entry_dir = entry_dir
        self.start_s = start_usec / 1.0e6
        self.end_t = end_t
        self.tz_hours = tz_hours
        self.recordings = {}
        self.slot = None

    def _scan(self):
        try:
            dates = sorted(d for d in os.listdir(self.entry_dir) if DATE_RE.match(d))
        except OSError:
            return
        for date in dates:
            ddir = os.path.join(self.entry_dir, date)
            try:
                names = os.listdir(ddir)
            except OSError:
                continue
            found = []
            for name in names:
                m = MKV_RE.match(name)
                if not m:
                    continue
                begin = recordings.start_time(name, self.tz_hours)
                if self.end_t is not None and begin > self.end_t + END_MARGIN_S:
                    continue
                path = os.path.join(ddir, name)
                if path in self.recordings:
                    continue
                try:
                    if os.stat(path).st_mtime < self.start_s:
                        continue
                except OSError:
                    continue
                found.append((int(m.group(1)), path))
            for slot, path in found:
                if self.slot is None or slot == self.slot:
                    self.recordings[path] = Recording(path)

    def update(self, positions):
        self._scan()
        added = 0
        for path in list(self.recordings):
            if not os.path.exists(path):
                del self.recordings[path]      # expired by the proxy
                continue
            added += self.recordings[path].update(positions)
        if self.slot is None:
            thermal = [int(MKV_RE.match(os.path.basename(path)).group(1))
                       for path, rec in self.recordings.items()
                       if any(frame[2] for frame in rec.index.frames)]
            if thermal:
                self.slot = min(thermal)
                self.recordings = {
                    path: rec for path, rec in self.recordings.items()
                    if int(MKV_RE.match(os.path.basename(path)).group(1)) == self.slot}
        return added

    def ordered(self):
        recs = [r for r in self.recordings.values() if r.index.frames]
        recs.sort(key=lambda r: (r.first_utc() or 0, r.index.path))
        return recs

    def hfov_deg(self):
        for rec in self.ordered():
            if rec.index.hfov_deg:
                return rec.index.hfov_deg
        return None

    def frame_count(self):
        return sum(len(r.index.frames) for r in self.recordings.values())

    def clock(self):
        """(offset_us, files with an offset, files) for the status page"""
        recs = self.ordered()
        known = [r.offset_us for r in recs if r.offset_us is not None]
        return (known[-1] if known else None), len(known), len(recs)

    def _offset_for(self, recs, i):
        """A file's clock offset: its own, else that of the nearest file
        of the same stream (same header) which has one"""
        if recs[i].offset_us is not None:
            return recs[i].offset_us
        for d in range(1, len(recs)):
            for j in (i - d, i + d):
                if 0 <= j < len(recs) and recs[j].offset_us is not None \
                        and recs[j].prefix == recs[i].prefix:
                    return recs[j].offset_us
        return None

    def frame_at(self, usec):
        """The frame nearest a tlog time: ((path, start, end) or None,
        whether frames from after that time have been recorded)"""
        recs = self.ordered()
        best = None
        after = False
        for i, rec in enumerate(recs):
            offset = self._offset_for(recs, i)
            if offset is None:
                continue
            for frame in rec.index.frames:
                if not frame[2]:
                    continue
                d = frame[2] + offset - usec
                if d > FRAME_TOL_US:
                    after = True
                    continue    # the clock may step back later in the file
                if d >= -FRAME_TOL_US and (best is None or abs(d) < best[0]):
                    best = (abs(d), (rec.index.path, frame[0], frame[1]))
        return (best[1] if best else None), after

    def detection_frame(self, usec, object_id):
        """The frame a camera detection reported at a tlog time was made
        in, from the copy of the report in the frames' metadata:
        ((path, start, end), (x, y) as fractions of the upright image),
        or None"""
        recs = self.ordered()
        best = None
        for i, rec in enumerate(recs):
            offset = self._offset_for(recs, i)
            if offset is None:
                continue
            near = [f for f in rec.index.frames
                    if f[2] and abs(f[2] + offset - usec) <= REPORT_US]
            if not near:
                continue
            try:
                with open(rec.index.path, 'rb') as f:
                    for frame in near:
                        f.seek(frame[0])
                        meta = mkv.cluster_info(f.read(frame[1] - frame[0]))[1] or {}
                        dets = meta.get('detections')
                        for det in dets if isinstance(dets, list) else []:
                            if not isinstance(det, dict) or det.get('id') != object_id \
                                    or not isinstance(det.get('utc_us'), (int, float)):
                                continue
                            d = abs(frame[2] + offset - usec)
                            if best is None or d < best[0]:
                                best = (d, rec, det, meta)
            except (OSError, ValueError, RecursionError, mkv.BadFile, mkv.NeedMore):
                continue
        if best is None:
            return None
        _, rec, det, meta = best
        try:
            frame = min((f for f in rec.index.frames if f[2]),
                        key=lambda f: abs(f[2] - det['utc_us']))
            if abs(frame[2] - det['utc_us']) > FRAME_TOL_US:
                return None
            x = float(det['x']) / float(meta['width'])
            y = float(det['y']) / float(meta['height'])
            turns = (int(meta.get('rotation_deg') or 0) // 90) % 4
        except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
            return None
        # the report's pixel is in the frame as stored
        for _ in range(turns):
            x, y = y, 1.0 - x
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            return None
        return (rec.index.path, frame[0], frame[1]), (x, y)

    def select(self, start_usec, end_usec, manual_offset_us=None):
        """Frames covering a tlog time range.

        Returns a dict: 'parts' [(path, [(start, end)])] for the longest
        run of frames from one stream, 'frames', 'coverage' (fraction of
        the range the run spans), 'after' (frames exist past the range),
        'clock' (False when frames exist but no clock offset is known).
        """
        lo = start_usec - PAD_US
        hi = end_usec + PAD_US
        recs = self.ordered()
        runs = []
        run = None
        after = False
        unknown = False
        last_t = None
        for i, rec in enumerate(recs):
            offset = manual_offset_us
            if offset is None:
                offset = self._offset_for(recs, i)
            if offset is None:
                unknown = True
                continue
            picked = []
            for frame in rec.index.frames:
                if not frame[2]:
                    continue
                t = frame[2] + offset
                if t > hi:
                    after = True
                    continue    # the clock may step back later in the file
                if t < lo:
                    continue
                # a new run where the stream or its clock changes, or
                # the recording has a hole
                if (run is None or run['prefix'] != rec.prefix or
                        (last_t is not None and abs(t - last_t) > STEP_US)):
                    if picked:
                        run['files'].append((rec.index.path, picked))
                        picked = []
                    run = {'prefix': rec.prefix, 'files': [], 'first': t, 'last': t, 'n': 0}
                    runs.append(run)
                picked.append((frame[0], frame[1]))
                run['last'] = t
                run['n'] += 1
                last_t = t
            if picked:
                run['files'].append((rec.index.path, picked))
        out = {'parts': [], 'frames': 0, 'coverage': 0.0, 'after': after,
               'clock': not (unknown and not runs)}
        if runs:
            best = max(runs, key=lambda r: r['n'])
            out['parts'] = best['files']
            out['frames'] = best['n']
            span = max(1, end_usec - start_usec)
            out['coverage'] = min(1.0, max(0, min(best['last'], end_usec) -
                                           max(best['first'], start_usec)) / span)
        return out


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()
