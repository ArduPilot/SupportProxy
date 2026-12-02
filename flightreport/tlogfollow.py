"""Read MAVLink messages from the tlog files the proxy records.

File access only: this never opens a MAVLink connection and has no way
to send. Frames are decoded with a parser that has no output file.
"""
import os
import re
import time

from pymavlink.dialects.v20 import all as mavlink

# <stamp>[-N].tlog, as session.cpp names them
TLOG_RE = re.compile(r'^(\d{4}_\d{2}_\d{2}_\d{2}:\d{2}:\d{2})(?:-(\d+))?\.tlog$')
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')

MAGIC_V1 = 0xFE
MAGIC_V2 = 0xFD
SIGNED = 0x01
# the proxy's wide system ID frames
SYSID32 = 0x02
TARGET32 = 0x04

# receive times outside this range mean we are not on a record boundary
MIN_USEC = 1420070400 * 1000000        # 2015-01-01
MAX_AHEAD_S = 86400


def frame_length(buf, pos):
    """Length of the MAVLink frame at pos, 0 if more bytes are needed,
    -1 if there is no frame there."""
    if pos >= len(buf):
        return 0
    magic = buf[pos]
    if magic == MAGIC_V2:
        if pos + 3 > len(buf):
            return 0
        flags = buf[pos + 2]
        n = 12 + buf[pos + 1]
        if flags & SIGNED:
            n += 13
        if flags & SYSID32:
            n += 3
        if flags & TARGET32:
            n += 4
        return n
    if magic == MAGIC_V1:
        if pos + 2 > len(buf):
            return 0
        return 8 + buf[pos + 1]
    return -1


class TlogParser:
    """Turns tlog bytes into (usec, message) pairs.

    A record is an 8 byte big-endian receive time in microseconds and
    one MAVLink frame. Bytes that are not a record are skipped one at a
    time until a record boundary is found again.
    """

    def __init__(self):
        self.mav = mavlink.MAVLink(None)
        self.buf = bytearray()
        self.skipped = 0
        self.bad = 0

    def _plausible(self, pos, now_usec):
        """1 a record starts at pos, 0 cannot tell yet, -1 it does not"""
        if pos + 9 > len(self.buf):
            return 0
        usec = int.from_bytes(self.buf[pos:pos + 8], 'big')
        if usec < MIN_USEC or usec > now_usec + MAX_AHEAD_S * 1000000:
            return -1
        if self.buf[pos + 8] not in (MAGIC_V1, MAGIC_V2):
            return -1
        return 1

    def feed(self, data, final=False):
        """Add bytes and yield the complete records in them. With final
        the caller knows no more bytes are coming."""
        self.buf += data
        now_usec = int(time.time() * 1000000)
        pos = 0
        buf = self.buf
        while True:
            ok = self._plausible(pos, now_usec)
            if ok == 0:
                break
            if ok < 0:
                pos += 1
                self.skipped += 1
                continue
            n = frame_length(buf, pos + 8)
            end = pos + 8 + n
            if n == 0 or end > len(buf):
                break
            usec = int.from_bytes(buf[pos:pos + 8], 'big')
            try:
                msg = self.mav.decode(bytearray(buf[pos + 8:end]))
            except mavlink.MAVError:
                msg = None
            if isinstance(msg, mavlink.MAVLink_unknown):
                msg = None
            if msg is None:
                # an unknown message or a bad checksum. It is a record
                # only if another follows it or the data ends with it.
                nxt = self._plausible(end, now_usec)
                if nxt == 0 and end != len(buf) and not final:
                    break
                if nxt < 0:
                    pos += 1
                    self.skipped += 1
                else:
                    pos = end
                    self.bad += 1
                continue
            pos = end
            msg._timestamp = usec * 1.0e-6
            yield usec, msg
        del self.buf[:pos]

    def pending(self):
        return len(self.buf)


def first_usec(path):
    """Receive time of a tlog's first record, None if it has none yet"""
    try:
        with open(path, 'rb') as f:
            head = f.read(8)
    except OSError:
        return None
    if len(head) < 8:
        return None
    return int.from_bytes(head, 'big')


def list_tlogs(entry_dir, cache=None):
    """The entry's tlogs as (first record usec, relative path), oldest
    first. Ordered by content, as names are in local time. Files with no
    record yet are left out."""
    cache = {} if cache is None else cache
    out = []
    try:
        dates = sorted(d for d in os.listdir(entry_dir) if DATE_RE.match(d))
    except OSError:
        return out
    for date in dates:
        try:
            names = os.listdir(os.path.join(entry_dir, date))
        except OSError:
            continue
        for name in names:
            if not TLOG_RE.match(name):
                continue
            rel = os.path.join(date, name)
            usec = cache.get(rel)
            if usec is None:
                usec = first_usec(os.path.join(entry_dir, rel))
                if usec is None:
                    continue
                cache[rel] = usec
            out.append((usec, rel))
    out.sort()
    return out


class TlogFollower:
    """Follows an entry's tlogs through session and date changes.

    position() is (relative path, byte offset of the first byte not yet
    consumed); give it back to a new follower to carry on after a
    restart.
    """

    CHUNK = 1 << 20
    # a file with a newer one after it is finished once quiet this long
    SETTLE_S = 3.0

    def __init__(self, entry_dir, path=None, offset=0, start_usec=0):
        self.entry_dir = entry_dir
        self.path = path
        self.offset = offset
        # tlogs that begin before this are not read
        self.start_usec = start_usec
        self.parser = TlogParser()
        self._first = {}
        self.first_path = path      # the first file read

    def position(self):
        return self.path, self.offset

    def _next_path(self):
        tlogs = list_tlogs(self.entry_dir, self._first)
        after = self.start_usec - 1
        if self.path is not None:
            mine = self._first.get(self.path)
            if mine is None:
                mine = first_usec(os.path.join(self.entry_dir, self.path))
            if mine is not None:
                after = mine
        for usec, rel in tlogs:
            if usec > after and rel != self.path:
                return rel
        return None

    def poll(self, max_chunks=None):
        """Yield new records, stopping after max_chunks data reads if set."""
        chunks = 0
        while True:
            if self.path is None:
                self.path = self._next_path()
                if self.path is None:
                    return
                self.offset = 0
                self.parser = TlogParser()
                self.start_usec = max(self.start_usec, self._first[self.path])
            full = os.path.join(self.entry_dir, self.path)
            try:
                with open(full, 'rb') as f:
                    f.seek(self.offset + self.parser.pending())
                    data = f.read(self.CHUNK)
            except OSError:
                data = b''
            if data:
                self.first_path = self.first_path or self.path
                before = self.parser.pending()
                for rec in self.parser.feed(data):
                    yield rec
                self.offset += before + len(data) - self.parser.pending()
                chunks += 1
                if max_chunks is not None and chunks >= max_chunks:
                    return
                continue
            nxt = self._next_path()
            if nxt is None:
                return
            try:
                quiet = time.time() - os.stat(full).st_mtime
            except OSError:
                quiet = self.SETTLE_S
            if quiet < self.SETTLE_S:
                return
            # finished: take what a truncated tail allows, then move on
            for rec in self.parser.feed(b'', final=True):
                yield rec
            self.path = nxt
            self.offset = 0
            self.parser = TlogParser()
