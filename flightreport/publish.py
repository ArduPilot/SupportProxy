"""Write the public report tree from the stored state.

    <public_root>/index.html                list of published flights
    <public_root>/static/                   the report page's files
    <public_root>/<flight>/index.html       the report page
    <public_root>/<flight>/report.json      its data
    <public_root>/<flight>/splats/<job>/    splat.spz, meta.json
    <public_root>/<flight>/clips/<job>.mkv  the thermal video of an orbit

Nothing here names a host, a login or a log file.
"""
import html
import json
import math
import os
import shutil
import time
import traceback
from urllib.parse import quote

from . import config, mission, projection, recordings, store

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'report')
MAX_TRACK_POINTS = 3000
# a hotspot group with fewer readings is shown to the operator only
MIN_PUBLIC_READINGS = 3

# the proxy deletes its recordings, so a report's copies are the only ones
KEPT = ('splats', 'clips', 'video')
PART = '.part'
# job states in which the orbit's video has been cut
CLIP_STATES = (store.QUEUED, store.RUNNING, store.DONE, store.FAILED)

PUBLIC_JOB_STATE = {
    store.WAITING_VIDEO: 'queued',
    store.WAITING_CLOCK: 'queued',
    store.QUEUED: 'queued',
    store.RUNNING: 'processing',
    store.DONE: 'ready',
    store.FAILED: 'failed',
}


def write_atomic(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(data)
    os.chmod(tmp, 0o644)
    os.rename(tmp, path)


def flight_dir(cfg, flight_id):
    return os.path.join(cfg.public_root, flight_id)


def held_dir(cfg, flight_id):
    """Where an unpublished flight's results wait, out of public view"""
    return os.path.join(cfg.work_dir, flight_id, 'held')


def results_dir(cfg, flight):
    """Where a flight's splats and clips go"""
    if flight['published']:
        return flight_dir(cfg, flight['id'])
    return held_dir(cfg, flight['id'])


def move_kept(src, dst):
    """Move what cannot be made again from one of those to the other"""
    for sub in KEPT:
        old = os.path.join(src, sub)
        if not os.path.isdir(old):
            continue
        new = os.path.join(dst, sub)
        os.makedirs(new, mode=0o755, exist_ok=True)
        for name in os.listdir(old):
            if name.endswith(PART) or os.path.lexists(os.path.join(new, name)):
                continue
            src_path = os.path.join(old, name)
            # what an interrupted copy left
            part = os.path.join(new, name + PART)
            if os.path.isdir(part) and not os.path.islink(part):
                shutil.rmtree(part)
            elif os.path.lexists(part):
                os.unlink(part)
            try:
                os.rename(src_path, os.path.join(new, name))
                continue
            except OSError:
                pass
            # another filesystem: copied under another name until it is
            # whole, and the original goes only after that
            if os.path.isdir(src_path) and not os.path.islink(src_path):
                shutil.copytree(src_path, part, symlinks=True)
            else:
                shutil.copy2(src_path, part, follow_symlinks=False)
            os.rename(part, os.path.join(new, name))
        shutil.rmtree(old, ignore_errors=True)


def latest_jobs(jobs):
    """The newest attempt for each orbit"""
    out = {}
    for job in jobs:
        cur = out.get(job['orbit'])
        if cur is None or job['attempt'] > cur['attempt']:
            out[job['orbit']] = job
    return out


def copy_public(src, dst):
    """Put a file in the public tree unless it is already there"""
    try:
        if os.path.getsize(dst) == os.path.getsize(src):
            return
    except OSError:
        pass
    os.makedirs(os.path.dirname(dst), mode=0o755, exist_ok=True)
    tmp = dst + '.tmp'
    try:
        shutil.copyfile(src, tmp)
        os.chmod(tmp, 0o644)
        os.rename(tmp, dst)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def video_copy(f, dst, old):
    """Plan the copy, preserving archived pieces which have since expired."""
    sources = f['sources']
    names = [os.path.basename(src) for src in sources]
    prefix = {}
    size = f['size']
    if old is not None:
        try:
            with open(parts_path(dst)) as note:
                had = json.load(note)
        except (FileNotFoundError, ValueError):
            had = []
        if not had and size < old['size']:
            return None
        if isinstance(had, list):
            # Older manifests only identify the end of the whole archive.
            had = dict.fromkeys(had)
            if had:
                had[next(reversed(had))] = old['size']
        missing = set(had) - set(names)
        if missing:
            # Keep the archived prefix through the last expired piece.
            for name, end in had.items():
                prefix[name] = end
                missing.discard(name)
                if not missing and end is not None:
                    break
            sources = [src for src in sources if os.path.basename(src) not in prefix]
            names = list(prefix) + [os.path.basename(src) for src in sources]
            size = end + sum(os.path.getsize(src) for src in sources)
            if size < old['size'] and had[next(reversed(had))] != old['size']:
                # Stale offsets and expired sources cannot rebuild the whole archive.
                return None
        if names == list(had) and size <= old['size'] and had[names[-1]] == old['size']:
            return None
    return dict(f, sources=sources, prefix=prefix, size=size)


def parts_path(dst):
    return os.path.join(os.path.dirname(dst), '.%s.parts' % os.path.basename(dst))


def join_public(f, dst):
    os.makedirs(os.path.dirname(dst), mode=0o755, exist_ok=True)
    tmp = dst + '.tmp'
    try:
        with open(tmp, 'wb') as out:
            parts = dict(f['prefix'])
            if parts:
                left = parts[next(reversed(parts))]
                with open(dst, 'rb') as archive:
                    while left:
                        chunk = archive.read(min(1024 * 1024, left))
                        if not chunk:
                            raise OSError('incomplete archived video')
                        out.write(chunk)
                        left -= len(chunk)
            for src in f['sources']:
                with open(src, 'rb') as piece:
                    shutil.copyfileobj(piece, out, 1024 * 1024)
                parts[os.path.basename(src)] = out.tell()
        os.chmod(tmp, 0o644)
        os.utime(tmp, (f['end'], f['end']))
        os.rename(tmp, dst)
        write_atomic(parts_path(dst), json.dumps(parts).encode())
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def flight_videos(cfg, flight, copied_only=False):
    """The whole-flight video files of a report: those already copied to
    it and, unless copied_only, those the proxy holds that are still to copy"""
    if not flight['settings'].get('publish_video'):
        return []
    vdir = os.path.join(results_dir(cfg, flight), 'video')
    found = {f['name']: f for f in recordings.published(vdir)}
    for f in () if copied_only else recordings.flight_files(cfg, flight):
        plan = video_copy(f, os.path.join(vdir, f['name']), found.get(f['name']))
        if plan is not None:
            found[f['name']] = plan
    return sorted(found.values(), key=lambda f: (f['start'], f['slot']))


def publish_videos(cfg, flight, fdir):
    """Copy the flight's video while the proxy still has it. A copy is
    kept after the proxy deletes its own."""
    vdir = os.path.join(fdir, 'video')
    if not flight['settings'].get('publish_video'):
        try:
            shutil.rmtree(vdir)
        except FileNotFoundError:
            if os.path.lexists(vdir):
                raise
        return
    for f in videos_to_copy(cfg, flight):
        dst = os.path.join(vdir, f['name'])
        try:
            join_public(f, dst)
        except OSError:
            _video_retry[dst] = time.monotonic() + VIDEO_RETRY_S


VIDEO_RETRY_S = 60
_video_retry = {}       # destination: earliest next copy attempt


def videos_to_copy(cfg, flight):
    root = cfg.public_root if flight['published'] else cfg.work_dir
    room = int(cfg['public_min_free_mb']) * 1024 * 1024
    vdir = os.path.join(results_dir(cfg, flight), 'video')
    now = time.monotonic()
    for dst in list(_video_retry):
        if _video_retry[dst] <= now:
            del _video_retry[dst]
    for f in flight_videos(cfg, flight):
        dst = os.path.join(vdir, f['name'])
        if 'sources' in f and dst not in _video_retry:
            os.makedirs(root, exist_ok=True)
            if shutil.disk_usage(root).free >= f['size'] + room:
                yield f
            else:
                _video_retry[dst] = now + VIDEO_RETRY_S


def publish_files(cfg, st, flight, report):
    """The orbit clips and heat source images the report refers to"""
    fid = flight['id']
    fdir = flight_dir(cfg, fid)
    newest = latest_jobs(st.jobs(fid))
    for orbit in report['orbits']:
        job = newest.get(orbit['key'])
        if 'clip' in orbit and job is not None:
            copy_public(job['input_path'], os.path.join(fdir, orbit['clip']))
    wanted = set()
    src_dir = os.path.join(cfg.work_dir, fid, 'images')
    for source in report['detections'] + report['hotspots'] + report.get('combined', []):
        for image in source.get('images') or []:
            name = os.path.basename(image['file'])
            wanted.add(name)
            copy_public(os.path.join(src_dir, name), os.path.join(fdir, 'images', name))
    # images of sources no longer in the report go
    try:
        for name in os.listdir(os.path.join(fdir, 'images')):
            if name not in wanted:
                os.unlink(os.path.join(fdir, 'images', name))
    except OSError:
        pass


def shown(st, fid, kind, drop):
    '''heat sources of one kind, with those the operator removed either
    dropped or marked'''
    hidden = st.hidden(fid)
    out = []
    for item in st.items(fid, kind):
        if item.get('merged_into'):
            continue        # a far group that became part of another
        if (kind, item['number']) in hidden:
            if drop:
                continue
            item['hidden'] = True
        out.append(item)
    return out


def on_public_page(hotspot):
    """A group of few readings, or one only seen from far, is a place
    for the operator to look at and not a finding"""
    return hotspot['count'] >= MIN_PUBLIC_READINGS and not hotspot.get('far')


def combined_source(group):
    """Summarise members in a stable order, averaging positions on the sphere."""
    group.sort(key=lambda pair: (pair[1]['number'], pair[0]))
    members = []
    images = []
    peaks = []
    count = 0
    x = y = z = 0.0
    for kind, item in group:
        members.append({'kind': kind, 'number': item['number']})
        images.extend(item.get('images') or [])
        peak = item.get('peak_c' if kind == 'detection' else 'max_c')
        if peak is not None:
            peaks.append(peak)
        weight = item.get('count') or 1
        count += weight
        lat, lon = math.radians(item['lat']), math.radians(item['lon'])
        x += weight * math.cos(lat) * math.cos(lon)
        y += weight * math.cos(lat) * math.sin(lon)
        z += weight * math.sin(lat)
    # Each member has a unique candidate number, even across kinds.
    first = members[0]
    number = 2 * first['number'] - (first['kind'] == 'detection')
    return {'number': number, 'members': members, 'count': count,
            'lat': math.degrees(math.atan2(z, math.hypot(x, y))),
            'lon': math.degrees(math.atan2(y, x)),
            'peak_c': max(peaks, default=None), 'images': images,
            'first_t': min(item['first_t'] for _, item in group),
            'last_t': max(item['last_t'] for _, item in group)}


def combine_sources(report, radius):
    """Join neighbours transitively. Admin-only hotspots stay separate."""
    sources = [('detection', d) for d in report['detections']]
    sources.extend(('hotspot', h) for h in report['hotspots'] if on_public_page(h))
    sources.sort(key=lambda pair: pair[1]['lat'])
    parent = list(range(len(sources)))

    def root(i):
        while i != parent[i]:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    lat_span = math.degrees(radius / projection.EARTH_RADIUS_M)
    for i, (_, a) in enumerate(sources):
        for j in range(i + 1, len(sources)):
            b = sources[j][1]
            if b['lat'] - a['lat'] > lat_span:
                break
            if projection.gps_distance(a['lat'], a['lon'], b['lat'], b['lon']) <= radius:
                parent[root(j)] = root(i)
    groups = {}
    for i, source in enumerate(sources):
        groups.setdefault(root(i), []).append(source)
    combined = [combined_source(group) for group in groups.values() if len(group) > 1]
    report['combined'] = sorted(combined, key=lambda c: c['number'])
    grouped = {(m['kind'], m['number']) for c in combined for m in c['members']}
    for kind in ('detection', 'hotspot'):
        report[kind + 's'] = [s for s in report[kind + 's']
                              if (kind, s['number']) not in grouped]


def covering_orbit(source, orbits):
    """Nearest centre whose orbit circle contains the displayed source."""
    nearest = None
    best = None
    for orbit in orbits:
        distance = projection.gps_distance(source['lat'], source['lon'],
                                           orbit['lat'], orbit['lon'])
        rank = (distance, orbit['key'])
        if distance <= orbit['radius_m'] and (best is None or rank < best):
            best = rank
            nearest = orbit
    return nearest


def build(cfg, st, flight, public=True):
    """The report as a dict. The public form leaves out what only an
    operator should see."""
    fid = flight['id']
    track = st.track(fid)
    stride = max(1, -(-len(track) // MAX_TRACK_POINTS))
    thin = track[::stride]
    if track and thin[-1] != track[-1]:
        thin.append(track[-1])
    uploaded = flight['mission']
    found = st.items(fid, 'mission')
    items = uploaded or (found[0]['items'] if found else None)
    jobs = st.jobs(fid)
    newest = latest_jobs(jobs)
    base = cfg['public_url'].rstrip('/')
    if not public and not flight['published']:
        base = ''       # nothing of it is in the public tree to link to
    orbits = []
    model_orbits = []
    finished = latest_jobs([j for j in jobs if j['state'] == store.DONE])
    for orbit in st.orbits(fid):
        if 'lat' not in orbit:
            continue
        job = newest.get(orbit['key'])
        entry = {
            'key': orbit['key'],
            'start': orbit['start'], 'end': orbit['end'],
            'lat': orbit['lat'], 'lon': orbit['lon'],
            'radius_m': orbit['radius_m'], 'mode': orbit['mode'],
            'target': orbit.get('target'),
        }
        if not public:
            entry.update(queue=orbit['queue'], reason=orbit['reason'],
                         sweep_deg=orbit['sweep_deg'], next_mode=orbit['next_mode'],
                         request=orbit['request'], offset_us=orbit['offset_us'])
        clip = 'clips/%s.mkv' % job['id'] if job is not None else None
        if job is not None and job['state'] in CLIP_STATES and job['input_path'] and (
                os.path.exists(job['input_path'])
                or os.path.exists(os.path.join(results_dir(cfg, flight), clip))) and (
                public or base):
            # the orbit's video is shown whether or not a splat is made.
            # The admin page is not beside the files.
            entry['clip'] = clip if public else '%s/%s/%s' % (base, fid, clip)
            if base:
                entry['video'] = '%s?url=%s' % (
                    cfg['video_viewer'], quote('%s/%s/%s' % (base, fid, clip), safe=''))
        # an earlier model stays on show until a newer attempt replaces it
        done = finished.get(orbit['key'])
        splat = {}
        if job is not None and job['state'] in PUBLIC_JOB_STATE:
            splat['state'] = PUBLIC_JOB_STATE[job['state']]
        if done is not None:
            rel = '%s/splats/%s/splat.spz' % (fid, done['id'])
            if public or base:
                splat['file'] = 'splats/%s/splat.spz' % done['id'] if public \
                    else '%s/%s' % (base, rel)
            else:
                splat['held'] = True
            if base:
                splat['view'] = '%s?url=%s' % (
                    cfg['splat_viewer'], quote('%s/%s' % (base, rel), safe=''))
                if job['state'] == store.DONE:
                    model_orbits.append(entry)
            if splat.get('state', 'failed') == 'failed':
                splat['state'] = 'ready'
            trim = (done['result'] or {}).get('trim')
            if trim and not public:
                # the camera's trim fitted from this orbit, for its operator
                splat['trim'] = dict(trim, file='%s/%s/splats/%s/calibration.json' % (
                    base, fid, done['id']) if base else None)
        if splat:
            entry['splat'] = splat
        orbits.append(entry)
    summary = flight['summary']
    videos = []
    for f in flight_videos(cfg, flight, copied_only=True) if public or base else ():
        v = {'file': 'video/' + f['name'], 'start': f['start'], 'end': f['end'],
             'size': f['size'], 'stream': f['slot'],
             'thermal': f['ext'] == 'mkv'}
        if base:
            v['view'] = '%s?url=%s' % (
                cfg['video_viewer'], quote('%s/%s/%s' % (base, fid, v['file']), safe=''))
            if not public:
                v['file'] = '%s/%s/%s' % (base, fid, v['file'])
        videos.append(v)
    report = {
        'id': fid,
        'title': flight['title'],
        'status': 'live' if flight['status'] != 'ended' else 'ended',
        'generated': time.time(),
        'start': flight['start_usec'] / 1.0e6,
        'last_t': summary.get('last_t'),
        'mode': summary.get('mode'),
        'armed': summary.get('armed'),
        'threshold_c': summary.get('settings', flight['settings']).get('threshold_c') or 0,
        'videos': videos,
        'track': [[p[0], round(p[1], 7), round(p[2], 7), round(p[4], 1)] for p in thin],
        'mission': mission.route(items),
        'modes': [m for m in st.items(fid, 'mode') if m['armed']],
        'detections': shown(st, fid, 'detection', True),
        'hotspots': [h for h in shown(st, fid, 'hotspot', True)
                     if not public or on_public_page(h)],
        'orbits': orbits,
        'active': flight['status'] != 'ended' or any(
            j['state'] in store.ACTIVE_STATES for j in newest.values()) or any(
            o['request'] for o in st.orbits(fid)),
        'map': {'tiles': cfg['map_tiles'], 'subdomains': cfg['map_subdomains'],
                'attribution': cfg['map_attribution'],
                'fallback': cfg['map_tiles_fallback'],
                'fallback_attribution': cfg['map_attribution_fallback']},
    }
    radius = flight['settings'].get('combine_radius_m')
    if radius:
        combine_sources(report, radius)
    if model_orbits:
        for kind in ('detections', 'hotspots', 'combined'):
            for source in report.get(kind, []):
                orbit = covering_orbit(source, model_orbits)
                if orbit is not None:
                    source['model_view'] = orbit['splat']['view']
    if not public:
        report['active'] = report['active'] or config.replay_pending(flight)
        report['summary'] = summary
        report['all_detections'] = shown(st, fid, 'detection', False)
        report['all_hotspots'] = shown(st, fid, 'hotspot', False)
        report['jobs'] = [{k: j[k] for k in (
            'id', 'orbit', 'attempt', 'state', 'stage', 'host', 'frames', 'coverage',
            'created', 'updated', 'started', 'finished', 'error', 'log_tail', 'cancel')}
            for j in jobs]
        for j in report['jobs']:
            j['has_log'] = os.path.exists(job_log_path(cfg, fid, j['id']))
    return report


def install_static(cfg):
    """Copy the page's files into the public tree when they differ"""
    dst_root = os.path.join(cfg.public_root, 'static')
    for dirpath, _, names in os.walk(STATIC_DIR):
        rel = os.path.relpath(dirpath, STATIC_DIR)
        os.makedirs(os.path.join(dst_root, rel), mode=0o755, exist_ok=True)
        for name in names:
            src = os.path.join(dirpath, name)
            dst = os.path.join(dst_root, rel, name)
            try:
                same = os.path.getsize(dst) == os.path.getsize(src) and \
                    os.path.getmtime(dst) >= os.path.getmtime(src)
            except OSError:
                same = False
            if not same:
                with open(src, 'rb') as f:
                    write_atomic(dst, f.read())


def page(title):
    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            '<title>%s</title>\n'
            '<link rel="stylesheet" href="../static/vendor/leaflet/leaflet.css">\n'
            '<link rel="stylesheet" href="../static/report.css">\n'
            '</head><body data-report="report.json">\n'
            '<div id="report"></div>\n'
            '<script src="../static/vendor/leaflet/leaflet.js"></script>\n'
            '<script src="../static/report.js"></script>\n'
            '</body></html>\n') % html.escape(title)


def publish_flight(cfg, st, flight):
    """Write, or with publishing off remove, a flight's public files"""
    fdir = flight_dir(cfg, flight['id'])
    held = held_dir(cfg, flight['id'])
    if not flight['published']:
        if os.path.isdir(fdir):
            # out of reach at once: the move may fail part way
            os.chmod(fdir, 0o700)
            move_kept(fdir, held)
            shutil.rmtree(fdir)
        # its video is still copied while the proxy has it
        publish_videos(cfg, flight, held)
        return
    os.makedirs(fdir, mode=0o755, exist_ok=True)
    os.chmod(fdir, 0o755)
    os.chmod(cfg.public_root, 0o755)
    if os.path.isdir(held):
        move_kept(held, fdir)
        shutil.rmtree(held, ignore_errors=True)
    install_static(cfg)
    write_atomic(os.path.join(fdir, 'index.html'), page(flight['title']).encode())
    # the report lists the video that has been copied
    publish_videos(cfg, flight, fdir)
    report = build(cfg, st, flight)
    publish_files(cfg, st, flight, report)
    data = json.dumps(report, separators=(',', ':'), allow_nan=False)
    write_atomic(os.path.join(fdir, 'report.json'), data.encode())


def publish_index(cfg, st):
    rows = []
    for flight in st.flights():
        if not flight['published'] or not flight['settings'].get('listed', True):
            continue
        when = time.strftime('%Y-%m-%d %H:%M UTC',
                             time.gmtime(flight['start_usec'] / 1.0e6))
        rows.append('<li><a href="%s/">%s</a> <span>%s%s</span></li>' % (
            quote(flight['id']), html.escape(flight['title']), when,
            '' if flight['status'] == 'ended' else ', in progress'))
    body = ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            '<title>%s</title>\n<link rel="stylesheet" href="static/report.css">\n'
            '</head><body><main class="index"><h1>%s</h1>\n<ul>\n%s\n</ul>\n'
            '</main></body></html>\n') % (
                html.escape(cfg['title']), html.escape(cfg['title']),
                '\n'.join(rows) or '<li>No flights yet.</li>')
    os.makedirs(cfg.public_root, mode=0o755, exist_ok=True)
    install_static(cfg)
    write_atomic(os.path.join(cfg.public_root, 'index.html'), body.encode())


def job_log_path(cfg, flight_id, job_id):
    """Where a finished job's whole log is kept (not public)"""
    return os.path.join(cfg.work_dir, flight_id, 'logs', job_id + '.txt')


_failed = {}        # flight id: the revision whose failure was logged
_index_written = False


def publish_changed(cfg, st):
    """Publish every flight changed since it was last written"""
    changed = False
    for flight in st.flights():
        try:
            if flight['rev'] == flight['published_rev']:
                if flight['status'] != 'ended' or not any(videos_to_copy(cfg, flight)):
                    continue
                # Retry the report too if writing it fails after the video copy.
                st.mark_published(flight['id'], -1)
            publish_flight(cfg, st, flight)
        except (OSError, ValueError, KeyError, TypeError):
            # one flight's trouble must not stop the others. It stays to
            # be done: a report being withdrawn must not be left up.
            if _failed.get(flight['id']) != flight['rev']:
                _failed[flight['id']] = flight['rev']
                traceback.print_exc()
            continue
        st.mark_published(flight['id'], flight['rev'])
        changed = True
    # the list of reports is there from the start, even with none to list,
    # and is written again by a service that stopped before writing it
    global _index_written
    if changed or not _index_written or not os.path.exists(
            os.path.join(cfg.public_root, 'index.html')):
        os.makedirs(cfg.public_root, mode=0o755, exist_ok=True)
        install_static(cfg)
        publish_index(cfg, st)
        _index_written = True
    return changed
