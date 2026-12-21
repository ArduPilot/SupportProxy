"""Write the public report tree from the stored state.

    <public_root>/index.html                list of published flights
    <public_root>/static/                   the report page's files
    <public_root>/<flight>/index.html       the report page
    <public_root>/<flight>/report.json      its data
    <public_root>/<flight>/splats/<job>/    splat.spz, meta.json
    <public_root>/<flight>/clips/<job>.mkv  the thermal video of an orbit

Nothing here publishes a host, login credential or log file.
"""
import html
import json
import math
import os
import shutil
import threading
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

_flight_locks = {}


def flight_lock(cfg, flight_id):
    """Serialize changes to one flight's result directories."""
    return _flight_locks.setdefault((cfg.base, flight_id), threading.Lock())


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


def latest_clip_jobs(cfg, flight, jobs):
    """The newest attempt per orbit whose cut video is still available."""
    root = results_dir(cfg, flight)
    return latest_jobs([job for job in jobs if job['state'] in CLIP_STATES and (
        (job['input_path'] and os.path.exists(job['input_path'])) or
        os.path.exists(os.path.join(root, 'clips', job['id'] + '.mkv')))])


def copy_public(src, dst):
    """Put a file in the public tree unless it is already there"""
    try:
        dst_size = os.path.getsize(dst)
    except OSError:
        pass
    else:
        try:
            src_size = os.path.getsize(src)
        except FileNotFoundError:
            return              # the durable public copy outlived its input
        if dst_size == src_size:
            return
    os.makedirs(os.path.dirname(dst), mode=0o755, exist_ok=True)
    tmp = dst + '.tmp'
    try:
        shutil.copyfile(src, tmp)
        os.chmod(tmp, 0o644)
        os.rename(tmp, dst)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        if isinstance(e, FileNotFoundError) and not os.path.exists(src):
            return
        raise


def read_parts(path):
    try:
        with open(path) as note:
            return json.load(note)
    except (FileNotFoundError, ValueError):
        return {}


def video_copy(f, dst, old):
    """Plan the copy, preserving archived pieces which have since expired."""
    sources = f['sources']
    names = [os.path.basename(src) for src in sources]
    prefix = {}
    size = f['size']
    manifest_stale = False
    pending = False
    if old is not None:
        manifest = parts_path(dst)
        # The archive may have been renamed before its manifest.
        had = read_parts(manifest + '.pending')
        pending = isinstance(had, dict) and bool(had) and had[next(reversed(had))] == old['size']
        if not pending:
            had = read_parts(manifest)
        if not had and size < old['size']:
            return None
        if isinstance(had, list):
            # Older manifests only identify the end of the whole archive.
            had = dict.fromkeys(had)
            if had:
                had[next(reversed(had))] = old['size']
        if had and had[next(reversed(had))] < old['size']:
            recovered = recover_parts(dst, sources, had, old['size'])
            manifest_stale = recovered != had
            had = recovered
        missing = set(had) - set(names)
        if missing:
            if had[next(reversed(had))] != old['size']:
                # Only the whole archive has a known boundary.
                had = dict.fromkeys(had)
                had[next(reversed(had))] = old['size']
            # Keep the archived prefix through the last expired piece.
            for name, end in had.items():
                prefix[name] = end
                missing.discard(name)
                if not missing and end is not None:
                    break
            sources = [src for src in sources if os.path.basename(src) not in prefix]
            names = list(prefix) + [os.path.basename(src) for src in sources]
            try:
                size = end + sum(os.path.getsize(src) for src in sources)
            except FileNotFoundError:
                return None
        if not manifest_stale and names == list(had) and size <= old['size'] and \
                had[names[-1]] == old['size']:
            return None
    return dict(f, sources=sources, prefix=prefix, size=size, pending=pending)


def recover_parts(dst, sources, parts, archive_size):
    """Recover complete source boundaries beyond a stale manifest."""
    if not sources:
        return parts
    names = list(parts)
    first = os.path.basename(sources[0])
    if first in parts:
        index = names.index(first)
        start = 0 if index == 0 else parts[names[index - 1]]
    else:
        start = parts[names[-1]]
    if start is None or start >= archive_size:
        return parts
    recovered = dict(parts)
    pos = start
    try:
        with open(dst, 'rb') as archive:
            archive.seek(start)
            for src in sources:
                if pos == archive_size:
                    return recovered
                with open(src, 'rb') as piece:
                    while True:
                        chunk = piece.read(1024 * 1024)
                        if not chunk:
                            break
                        left = archive_size - pos
                        if len(chunk) > left:
                            if archive.read(left) != chunk[:left]:
                                return parts
                            recovered[os.path.basename(src)] = archive_size
                            return recovered
                        if archive.read(len(chunk)) != chunk:
                            return parts
                        pos += len(chunk)
                recovered[os.path.basename(src)] = pos
        if pos == archive_size:
            return recovered
    except OSError:
        pass
    return parts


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
        manifest = parts_path(dst)
        pending = manifest + '.pending'
        # Preserve the current boundaries if the next archive rename fails.
        if f.get('pending'):
            os.rename(pending, manifest)
        write_atomic(pending, json.dumps(parts).encode())
        os.rename(tmp, dst)
        os.rename(pending, manifest)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def flight_videos(cfg, flight, copied_only=False, include_unsettled=False):
    """The whole-flight video files of a report: those already copied to
    it and, unless copied_only, those the proxy holds that are still to copy"""
    if not flight['settings'].get('publish_video'):
        return []
    vdir = os.path.join(results_dir(cfg, flight), 'video')
    found = {f['name']: f for f in recordings.published(vdir)}
    available = () if copied_only else recordings.flight_files(
        cfg, flight, include_unsettled=include_unsettled)
    for f in available:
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
    jobs = {job['id']: job for job in st.jobs(fid)}
    for orbit in report['orbits']:
        clip_id = os.path.splitext(os.path.basename(orbit.get('clip', '')))[0]
        job = jobs.get(clip_id)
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
    prune_job_assets(cfg, st, flight, [orbit.get('clip') for orbit in report['orbits']])
    prune_work_files(cfg, st, flight)


def _prune_names(path, wanted):
    try:
        names = os.listdir(path)
    except OSError:
        return
    for name in names:
        if name in wanted:
            continue
        target = os.path.join(path, name)
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target)
        else:
            os.unlink(target)


def prune_job_assets(cfg, st, flight, shown_clips=()):
    """Drop clips and models belonging to attempts no longer displayed."""
    all_jobs = st.jobs(flight['id'])
    finished = latest_jobs([job for job in all_jobs if job['state'] == store.DONE])
    active = [job for job in all_jobs if job['state'] in store.ACTIVE_STATES]
    root = results_dir(cfg, flight)
    clip_jobs = latest_clip_jobs(cfg, flight, all_jobs)
    clips = {job['id'] + '.mkv' for job in clip_jobs.values()}
    clips.update(job['id'] + '.mkv' for job in finished.values())
    clips.update(os.path.basename(name) for name in shown_clips if name)
    splats = {job['id'] for job in list(finished.values()) + active}
    _prune_names(os.path.join(root, 'clips'), clips)
    _prune_names(os.path.join(root, 'splats'), splats)


def prune_work_files(cfg, st, flight):
    """Remove superseded cut videos."""
    fid = flight['id']
    all_jobs = st.jobs(fid)
    clips = latest_clip_jobs(cfg, flight, all_jobs)
    current = {job['id'] for job in clips.values()}
    for job in all_jobs:
        path = job['input_path']
        durable = os.path.join(results_dir(cfg, flight), 'clips', job['id'] + '.mkv')
        if not path or (job['id'] in current and
                        (job['state'] in store.ACTIVE_STATES or
                         not os.path.exists(durable))):
            continue
        try:
            os.unlink(path)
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
        if (kind, item.get('source_key', item['number'])) in hidden:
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
    clips = latest_clip_jobs(cfg, flight, jobs)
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
        clip_job = clips.get(orbit['key'])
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
        clip = 'clips/%s.mkv' % clip_job['id'] if clip_job is not None else None
        if clip_job is not None and (public or base):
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
        'detections': shown(st, fid, 'detection', True),
        'hotspots': [h for h in shown(st, fid, 'hotspot', True)
                     if not public or on_public_page(h)],
        'orbits': orbits,
        'active': flight['status'] != 'ended' or any(
            j['state'] in store.ACTIVE_STATES for j in newest.values()) or any(
            o['request'] for o in st.orbits(fid)) or any(
            'sources' in f for f in flight_videos(cfg, flight, include_unsettled=True)),
        'map': {'tiles': cfg['map_tiles'], 'subdomains': cfg['map_subdomains'],
                'attribution': cfg['map_attribution'],
                'fallback': cfg['map_tiles_fallback'],
                'fallback_attribution': cfg['map_attribution_fallback']},
    }
    radius = flight['settings'].get('combine_radius_m')
    if radius:
        combine_sources(report, radius)
    if public:
        visible = {(kind, source['number']) for kind in ('detection', 'hotspot')
                   for source in report[kind + 's']}
        visible.update((member['kind'], member['number'])
                       for group in report.get('combined', []) for member in group['members'])
        for orbit in report['orbits']:
            target = orbit.get('target')
            if target and (target.get('source'), target.get('number')) not in visible:
                del orbit['target']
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


def _publish_flight(cfg, st, flight):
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
        prune_job_assets(cfg, st, flight)
        prune_work_files(cfg, st, flight)
        return
    os.makedirs(fdir, mode=0o755, exist_ok=True)
    os.chmod(fdir, 0o755)
    try:
        os.chmod(cfg.public_root, 0o755)
    except PermissionError:
        pass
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


def publish_flight(cfg, st, flight):
    """Write, or with publishing off remove, a flight's public files"""
    with flight_lock(cfg, flight['id']):
        _publish_flight(cfg, st, flight)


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


_failed = {}        # flight id: the last failure logged
_index_written = False
_video_idle = {}    # flight id: (destination, source signature, unchanged since)


def ended_videos_to_copy(cfg, flight):
    """Scan an ended flight until its source files have settled, then stop."""
    fid = (cfg.base, flight['id'])
    destination = results_dir(cfg, flight)
    vdir = os.path.join(destination, 'video')
    previous = _video_idle.get(fid)
    retrying = any(os.path.dirname(dst) == vdir for dst in _video_retry)
    if previous is not None and previous[0] == destination and previous[2] is None \
            and not retrying:
        return []
    pending = recordings.flight_files(cfg, flight, include_unsettled=True)
    signature = tuple((f['name'], f['size'], f['end']) for f in pending)
    now = time.monotonic()
    if previous is None or previous[:2] != (destination, signature):
        _video_idle[fid] = (destination, signature, now)
    copies = list(videos_to_copy(cfg, flight))
    owed = copies or any(os.path.dirname(dst) == vdir for dst in _video_retry)
    if owed:
        _video_idle[fid] = (destination, signature, now)
    elif _video_idle[fid][2] is not None and \
            now - _video_idle[fid][2] >= recordings.SETTLE_S:
        _video_idle[fid] = (destination, signature, None)
    return copies


def publish_changed(cfg, st):
    """Publish every flight changed since it was last written"""
    changed = False
    for flight in st.flights():
        try:
            if flight['rev'] == flight['published_rev']:
                if flight['status'] != 'ended' or not ended_videos_to_copy(cfg, flight):
                    continue
                # Retry the report too if writing it fails after the video copy.
                st.mark_published(flight['id'], -1)
            publish_flight(cfg, st, flight)
        except (OSError, ValueError, KeyError, TypeError) as e:
            # one flight's trouble must not stop the others. It stays to
            # be done: a report being withdrawn must not be left up.
            failure = (type(e).__name__, str(e))
            if _failed.get(flight['id']) != failure:
                _failed[flight['id']] = failure
                traceback.print_exc()
            continue
        _failed.pop(flight['id'], None)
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
