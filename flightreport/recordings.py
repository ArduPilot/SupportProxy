"""The proxy's recordings of a flight, as the files a report offers.

The proxy writes each video slot in pieces: a new file every ten minutes
and one each time a stream reconnects. A raw thermal piece (.mkv) is
offered as it is. The .ts pieces of a slot are joined into one file per
ten minutes, so that a stream that kept reconnecting is not dozens of
links; MPEG-TS can be joined end to end.

The proxy deletes an entry's oldest recordings to stay inside its
storage limit, so what a report is to offer has to be copied while it
is still there.
"""

import calendar
import os
import re
import time

PUBLIC_RE = re.compile(r'^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})(?:-\d+)?\.v(\d)\.(ts|mkv)$')
NAME_RE = re.compile(r'^(\d{4})_(\d{2})_(\d{2})_(\d{2}):(\d{2}):(\d{2})(-\d+)?\.v(\d)\.(ts|mkv)$')
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
BLOCK_S = 600
SETTLE_S = 30           # a piece not written for this long is complete
MARGIN_S = 30           # video kept either side of the time armed
JOIN_GAP_S = 120        # disarmed for less than this is one flight


def start_time(name, tz_hours=None):
    """The start time encoded in a proxy recording name."""
    m = NAME_RE.match(name)
    if not m:
        return None
    fields = tuple(int(v) for v in m.groups()[:6])
    if tz_hours is None:
        return time.mktime(fields + (0, 0, -1))
    return calendar.timegm(fields + (0, 0, 0)) - tz_hours * 3600.0


def armed_spans(segments):
    """[[start, end]] of the times armed, from the mode segments"""
    out = []
    for seg in segments:
        if not seg.armed:
            continue
        if out and seg.start - out[-1][1] <= JOIN_GAP_S:
            out[-1][1] = max(out[-1][1], seg.end)
        else:
            out.append([seg.start, seg.end])
    return out


def pieces(entry_dir, spans, settled_before=None, tz_hours=None):
    """The recorded pieces overlapping any of the (start, end) spans,
    oldest first. With settled_before, pieces written since then are
    left for later. tz_hours is the entry's own offset from UTC, if its
    files are named in one."""
    out = []
    try:
        dates = sorted(d for d in os.listdir(entry_dir) if DATE_RE.match(d))
    except OSError:
        return out
    for date in dates:
        ddir = os.path.join(entry_dir, date)
        try:
            names = os.listdir(ddir)
        except OSError:
            continue
        for name in names:
            m = NAME_RE.match(name)
            if not m:
                continue
            path = os.path.join(ddir, name)
            try:
                info = os.stat(path)
            except OSError:
                continue
            begin = start_time(name, tz_hours)
            if info.st_size == 0 or not any(
                    info.st_mtime >= start and begin <= end for start, end in spans):
                continue
            if settled_before is not None and info.st_mtime > settled_before:
                continue
            out.append({'path': path, 'slot': int(m.group(8)), 'ext': m.group(9),
                        'again': m.group(7) or '', 'start': begin,
                        'end': info.st_mtime, 'size': info.st_size})
    out.sort(key=lambda p: (p['start'], p['slot'], int(p['again'][1:] or 0)))
    return out


def files(found):
    """The files to offer for some pieces: [{name, slot, ext, start, end,
    size, sources}], sources being the pieces joined to make each"""
    out = []
    blocks = {}
    for p in found:
        if p['ext'] == 'ts':
            block = int(p['start'] // BLOCK_S)
            key = (p['slot'], block)
            if key in blocks:
                f = blocks[key]
                f['sources'].append(p['path'])
                f['size'] += p['size']
                f['end'] = max(f['end'], p['end'])
                continue
        # a joined file is named for its ten minutes, so that the name
        # outlives the pieces
        named = block * BLOCK_S if p['ext'] == 'ts' else p['start']
        f = {'slot': p['slot'], 'ext': p['ext'], 'start': p['start'], 'end': p['end'],
             'size': p['size'], 'sources': [p['path']],
             # a raw piece keeps the proxy's mark of a second one in a second
             'name': '%s%s.v%u.%s' % (time.strftime('%Y%m%d-%H%M%S', time.localtime(named)),
                                      '' if p['ext'] == 'ts' else p.get('again', ''),
                                      p['slot'], p['ext'])}
        if p['ext'] == 'ts':
            blocks[key] = f
        out.append(f)
    return out


def spans(flight, now=None):
    """[(start, end)] of the video a flight's report offers: the times
    the vehicle was armed, or the whole flight if that is not known"""
    summary = flight['summary'] or {}
    live = flight['status'] != 'ended'
    now = time.time() if now is None else now
    start = flight['start_usec'] * 1.0e-6
    end = now if live else (summary.get('last_t') or now)
    if 'armed_spans' not in summary:
        # not known yet: a live flight's video waits for the monitor
        return [] if live else [(start, end)]
    out = [(max(start, a - MARGIN_S), b + MARGIN_S) for a, b in summary['armed_spans']]
    if out and live and summary.get('armed'):
        # as far as the log has got: a link that drops while armed must
        # not have the video run on
        out[-1] = (out[-1][0], min(now, (summary.get('last_t') or now) + MARGIN_S))
    return out


def flight_files(cfg, flight, now=None, include_unsettled=False):
    """The video files of a flight's report that the proxy still holds"""
    now = time.time() if now is None else now
    settled = None if include_unsettled else now - SETTLE_S
    return files(pieces(cfg.entry_dir(flight['port2']), spans(flight, now), settled,
                        flight['settings'].get('tz_hours')))


def published(vdir):
    """The video files already in a report's video directory"""
    out = []
    try:
        names = os.listdir(vdir)
    except OSError:
        return out
    for name in names:
        m = PUBLIC_RE.match(name)
        if not m:
            continue
        try:
            info = os.stat(os.path.join(vdir, name))
        except OSError:
            continue
        begin = time.mktime(tuple(int(v) for v in m.groups()[:6]) + (0, 0, -1))
        out.append({'name': name, 'slot': int(m.group(7)), 'ext': m.group(8),
                    'start': begin, 'end': max(begin, info.st_mtime), 'size': info.st_size})
    return out
