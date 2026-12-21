"""Thermal images of a heat source, chosen to show it from different
directions.

Each sighting of a source is filed by the compass sector the aircraft
was in as seen from the source. The hottest sighting of a sector stands
for it, and up to four sectors at least a quarter turn apart are shown.
A view from well above the source is preferred to an oblique one from
far away, which shows little and places the source badly. Further
images, the best of narrower sectors, fill a gallery of up to ten.
Frames are decoded with the ffmpeg program and written as PNG, so the
page has every level the image was given.
"""

import math
import os
import struct
import subprocess
import zlib

import numpy as np

from . import mkv

SECTORS = 8
MIN_APART = 2           # sectors between two images
MAX_IMAGES = 4
MAX_GALLERY = 10        # with the further images
FINE = 2                # narrower sectors in a sector, for the further images
# a view from at least this far above the horizon, seen from the source (deg)
STEEP_DEG = 30.0
FFMPEG_TIMEOUT_S = 30
COMPASS = ('north', 'north-east', 'east', 'south-east',
           'south', 'south-west', 'west', 'north-west')


def bearing_deg(from_lat, from_lon, to_lat, to_lon):
    """Compass bearing between two nearby points"""
    north = to_lat - from_lat
    dlon = (to_lon - from_lon + 180.0) % 360.0 - 180.0
    east = dlon * math.cos(math.radians(from_lat))
    return math.degrees(math.atan2(east, north)) % 360.0


class Sightings:
    """The best sighting of one source from each direction"""

    def __init__(self):
        self.best = {}          # sector: (rank, usec, bearing, x, y, elevation)
        self.fine = {}          # the same, by narrower sector

    def add(self, usec, bearing, score, x=None, y=None, elevation=None):
        """elevation is the aircraft's angle above the horizon as seen
        from the source, if known"""
        sector = int((bearing + 180.0 / SECTORS) % 360.0 // (360.0 / SECTORS))
        rank = (elevation is None or elevation >= STEEP_DEG, score)
        fine = int((bearing + 180.0 / SECTORS) % 360.0 // (360.0 / (SECTORS * FINE)))
        for best, key in ((self.best, sector), (self.fine, fine)):
            old = best.get(key)
            if old is None or rank > old[0]:
                best[key] = (rank, usec, bearing, x, y, elevation)

    def picks(self):
        """[(sector, usec, bearing, x, y, elevation)] for the images to show"""
        chosen = []
        for sector, s in sorted(self.best.items(), key=lambda kv: kv[1][0], reverse=True):
            apart = [min((sector - c[0]) % SECTORS, (c[0] - sector) % SECTORS)
                     for c in chosen]
            if all(a >= MIN_APART for a in apart):
                chosen.append((sector,) + s[1:])
            if len(chosen) == MAX_IMAGES:
                break
        return sorted(chosen)

    def more(self, picks):
        """Further images for the gallery, best first, in the form of picks()"""
        used = {p[1] for p in picks}
        out = []
        for fine, s in sorted(self.fine.items(), key=lambda kv: kv[1][0], reverse=True):
            if len(picks) + len(out) >= MAX_GALLERY:
                break
            if s[1] not in used:
                used.add(s[1])
                out.append((fine // FINE,) + s[1:])
        return out


def decode(path, width, height):
    """The first frame of a recording as a uint16 array, or None"""
    try:
        out = subprocess.run(
            ['ffmpeg', '-nostdin', '-v', 'error', '-i', path, '-frames:v', '1',
             '-f', 'rawvideo', '-pix_fmt', 'gray16le', '-'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=FFMPEG_TIMEOUT_S).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if len(out) != width * height * 2:
        return None
    return np.frombuffer(out, dtype='<u2').reshape(height, width)


def encode(grey, path):
    """Write a grey image as a PNG, which loses nothing; returns success"""
    h, w = grey.shape[:2]
    # each row as its difference from the one above (the "up" filter)
    rows = grey.astype(np.uint8).copy()
    rows[1:] -= grey[:-1]
    data = b''.join(b'\x02' + rows[y].tobytes() for y in range(h))

    def chunk(tag, body):
        return (struct.pack('>I', len(body)) + tag + body +
                struct.pack('>I', zlib.crc32(tag + body)))
    tmp = path + '.tmp'
    try:
        with open(tmp, 'wb') as f:
            f.write(b'\x89PNG\r\n\x1a\n' +
                    chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 0, 0, 0, 0)) +
                    chunk(b'IDAT', zlib.compress(data, 9)) + chunk(b'IEND', b''))
        os.rename(tmp, path)
    except OSError:
        return False
    return True


def render(raw, rotation_deg=0, mark=None):
    """A raw frame as an upright grey image, cold dark and hot bright,
    for the page to colour and stretch: (image, mark, (raw value of
    black, raw value of white)). The whole range up to the hottest pixel
    is kept, as its square root so that a few very hot pixels do not
    leave the rest only a handful of grey levels. mark, a point as
    fractions of the upright image's width and height (as the camera
    reports it), is returned unchanged."""
    lo = float(np.percentile(raw, 0.1))
    hi = max(float(raw.max()), lo + 1.0)
    v = np.clip((raw.astype(np.float32) - lo) / (hi - lo), 0.0, 1.0)
    grey = np.round(np.sqrt(v) * 255.0).astype(np.uint8)
    k = (int(rotation_deg) // 90) % 4
    if k:
        grey = np.rot90(grey, k)
    return np.ascontiguousarray(grey), mark, (lo, hi)


def make_image(frame, out_path, mark=None):
    """Write the image of one recorded frame, (path, start, end) from the
    video index. Returns None, or a dict holding the image's 'mark' (the
    hot point as fractions of its width and height) if it has one and
    'range_c' (the temperatures of black and white) if they are known."""
    path, start, end = frame
    one = out_path + '.frame.mkv'
    try:
        if not mkv.cut([(path, [(start, end)])], one):
            return None
        with open(path, 'rb') as f:
            f.seek(start)
            meta = mkv.cluster_info(f.read(end - start))[1] or {}
        width = int(meta.get('width') or 0)
        height = int(meta.get('height') or 0)
        if not (0 < width <= 4096 and 0 < height <= 4096):
            return None
        raw = decode(one, width, height)
        if raw is None:
            return None
        grey, mark, limits = render(raw, meta.get('rotation_deg') or 0, mark)
        if not encode(grey, out_path):
            return None
        out = {'mark': [round(mark[0], 4), round(mark[1], 4)]} if mark else {}
        out['curve'] = 'sqrt'
        try:
            scale = float(meta.get('temperature_scale_k') or 0)
            offset = float(meta.get('temperature_offset_k') or 0)
        except (TypeError, ValueError):
            scale = 0.0
        if scale > 0 and math.isfinite(scale) and math.isfinite(offset):
            out['range_c'] = [round(v * scale + offset - 273.15, 2) for v in limits]
        return out
    except (OSError, ValueError, TypeError, OverflowError, mkv.BadFile, mkv.NeedMore):
        return None
    finally:
        try:
            os.unlink(one)
        except OSError:
            pass
