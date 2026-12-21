"""Raw thermal Matroska recordings: index the frames and cut a time
range without decoding video.

The proxy records the camera's stream as a header (EBML, a Segment of
unknown size, Info, Tracks) followed by one Cluster per frame. Each
frame carries its telemetry as JSON in a BlockAdditional. A file being
written just ends early, possibly part way through a Cluster.
"""
import json
import math
import os

EBML = 0x1A45DFA3
SEGMENT = 0x18538067
INFO = 0x1549A966
TRACKS = 0x1654AE6B
CLUSTER = 0x1F43B675
TIMESTAMP = 0xE7
BLOCK_GROUP = 0xA0
BLOCK_ADDITIONS = 0x75A1
BLOCK_MORE = 0xA6
BLOCK_ADD_ID = 0xEE
BLOCK_ADDITIONAL = 0xA5

# the telemetry JSON's BlockAddID
APCG_ADD_ID = 2

MAX_PREFIX = 131072
MAX_CLUSTER = 4 * 1024 * 1024
UNKNOWN_SEGMENT = bytes.fromhex('1853806701ffffffffffffff')


class NeedMore(Exception):
    """The element runs past the bytes available"""


class BadFile(Exception):
    pass


def element(data, at, end=None):
    """(id, payload offset, payload size or None if unknown) at `at`"""
    end = len(data) if end is None else end
    if at >= end:
        raise NeedMore()
    first = data[at]
    if first == 0:
        raise BadFile('bad element id')
    id_len = 9 - first.bit_length()
    if id_len > 4:
        raise BadFile('bad element id')
    if at + id_len >= end:
        raise NeedMore()
    ident = int.from_bytes(data[at:at + id_len], 'big')
    first = data[at + id_len]
    if first == 0:
        raise BadFile('bad element size')
    size_len = 9 - first.bit_length()
    if at + id_len + size_len > end:
        raise NeedMore()
    raw = int.from_bytes(data[at + id_len:at + id_len + size_len], 'big')
    mask = (1 << (7 * size_len)) - 1
    size = raw & mask
    return ident, at + id_len + size_len, None if size == mask else size


def children(data, start, end):
    """Yield (id, payload start, payload end) of the elements in a range"""
    at = start
    while at < end:
        ident, payload, size = element(data, at, end)
        if size is None or payload + size > end:
            raise BadFile('element overruns its parent')
        yield ident, payload, payload + size
        at = payload + size


def read_prefix(f):
    """The header of a recording: (bytes up to the first Cluster with the
    Segment's size made unknown, offset of the first Cluster). Raises
    NeedMore while the header is still being written."""
    f.seek(0)
    data = f.read(MAX_PREFIX)
    ident, payload, size = element(data, 0)
    if ident != EBML or size is None:
        raise BadFile('not a Matroska file')
    at = payload + size
    head = [bytes(data[:at])]
    ident, payload, size = element(data, at)
    if ident != SEGMENT:
        raise BadFile('no Segment')
    head.append(UNKNOWN_SEGMENT)
    at = payload
    for want in (INFO, TRACKS):
        ident, payload, size = element(data, at)
        if ident != want or size is None:
            raise BadFile('expected Info and Tracks before the first Cluster')
        if payload + size > len(data):
            if len(data) >= MAX_PREFIX:
                raise BadFile('header too large')
            raise NeedMore()
        head.append(bytes(data[at:payload + size]))
        at = payload + size
    return b''.join(head), at


def cluster_info(data):
    """(timestamp ticks, telemetry dict or None) of one whole Cluster"""
    ident, payload, size = element(data, 0)
    ticks = None
    meta = None
    for cid, start, end in children(data, payload, payload + size):
        if cid == TIMESTAMP:
            ticks = int.from_bytes(data[start:end], 'big')
        elif cid == BLOCK_GROUP and meta is None:
            meta = _group_metadata(data, start, end)
    # a recording's JSON is whatever the camera wrote
    return ticks, meta if isinstance(meta, dict) else None


def _group_metadata(data, start, end):
    for cid, s, e in children(data, start, end):
        if cid != BLOCK_ADDITIONS:
            continue
        for mid, ms, me in children(data, s, e):
            if mid != BLOCK_MORE:
                continue
            add_id = 1
            body = None
            for bid, bs, be in children(data, ms, me):
                if bid == BLOCK_ADD_ID:
                    add_id = int.from_bytes(data[bs:be], 'big')
                elif bid == BLOCK_ADDITIONAL:
                    body = bytes(data[bs:be])
            if add_id == APCG_ADD_ID and body is not None:
                try:
                    return json.loads(body)
                except (ValueError, RecursionError):
                    return None
    return None


def scan_clusters(f, offset):
    """Yield (start, end, ticks, metadata) for each whole Cluster from
    offset. Stops at the end of the file or at a Cluster still being
    written; raises BadFile on anything else."""
    while True:
        f.seek(offset)
        head = f.read(12)
        try:
            ident, payload, size = element(head, 0)
        except NeedMore:
            return
        if ident != CLUSTER or size is None:
            raise BadFile('expected a Cluster at %u' % offset)
        total = payload + size
        if total > MAX_CLUSTER:
            raise BadFile('Cluster too large at %u' % offset)
        f.seek(offset)
        data = f.read(total)
        if len(data) < total:
            return
        try:
            ticks, meta = cluster_info(data)
        except (BadFile, NeedMore):
            raise BadFile('damaged Cluster at %u' % offset)
        yield offset, offset + total, ticks, meta
        offset += total


def frame_summary(meta):
    """The parts of a frame's telemetry the index keeps:
    (utc_us, position utc_us, lat_e7, lon_e7), any of them None"""
    tel = (meta or {}).get('telemetry')
    tel = tel if isinstance(tel, dict) else {}
    utc = tel.get('utc_us')
    try:
        utc = int(utc) if isinstance(utc, (int, float)) and math.isfinite(utc) and utc > 0 \
            else None
    except OverflowError:
        utc = None
    pos = tel.get('position')
    pos = pos if isinstance(pos, dict) else {}
    age, lat, lon = pos.get('age_ms'), pos.get('lat_e7'), pos.get('lon_e7')
    pos_utc = None
    if utc and isinstance(age, (int, float)):
        try:
            if math.isfinite(age):
                pos_utc = int(utc - age * 1000)
        except OverflowError:
            pass
    if not (isinstance(lat, int) and isinstance(lon, int)):
        lat = lon = None
    return (utc, pos_utc, lat, lon)


class SegmentIndex:
    """The frames of one recorded file, extended as the file grows.

    frames holds (start, end, utc_us, position utc_us, lat_e7, lon_e7).
    """

    def __init__(self, path):
        self.path = path
        self.prefix_len = None
        self.next_offset = None
        self.frames = []
        self.hfov_deg = None
        self.failed = None

    def update(self):
        """Index what has been written since the last call; returns the
        number of new frames."""
        if self.failed:
            return 0
        added = 0
        try:
            with open(self.path, 'rb') as f:
                if self.next_offset is None:
                    try:
                        prefix, at = read_prefix(f)
                    except NeedMore:
                        return 0
                    self.prefix_len = len(prefix)
                    self.next_offset = at
                for start, end, ticks, meta in scan_clusters(f, self.next_offset):
                    self.frames.append((start, end) + frame_summary(meta))
                    hfov = meta.get('hfov_deg') if meta else None
                    if self.hfov_deg is None and isinstance(hfov, (int, float)) \
                            and 0 < hfov < 180:
                        self.hfov_deg = float(hfov)
                    self.next_offset = end
                    added += 1
        except (BadFile, ValueError, TypeError, OverflowError, RecursionError) as e:
            self.failed = str(e)
        except OSError:
            pass
        return added


def cut(parts, out_path):
    """Write a recording holding the given frames.

    parts is a list of (path, [(start, end), ...]) in time order; the
    header comes from the first file. Returns the number of frames.
    """
    count = 0
    tmp = out_path + '.tmp'
    try:
        with open(tmp, 'wb') as out:
            wrote_prefix = False
            for path, ranges in parts:
                if not ranges:
                    continue
                with open(path, 'rb') as f:
                    if not wrote_prefix:
                        out.write(read_prefix(f)[0])
                        wrote_prefix = True
                    for start, end in ranges:
                        f.seek(start)
                        data = f.read(end - start)
                        if len(data) != end - start:
                            raise BadFile('%s is shorter than its index' % path)
                        out.write(data)
                        count += 1
            out.flush()
            os.fsync(out.fileno())
        if count:
            os.rename(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return count
