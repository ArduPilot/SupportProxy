"""Terrain height from SRTM tiles kept in a directory.

Nothing here uses a network. For a tile it lacks, a reader leaves a
NAME.wanted file, and scripts/flightreport_terrain.py, which runs as its
own unit, fetches it. Tiles are the usual one degree .hgt files, zipped as the
ArduPilot terrain server has them, 30 m (3601 samples) or 90 m (1201).
"""
import math
import os
import time
import zipfile

import numpy as np

VOID = -32768
RECHECK_S = 10.0
MAX_TILE_BYTES = 64 << 20
SIZES = (3601, 1201)


def tile_name(lat, lon):
    """The tile holding a position, e.g. S36E149"""
    la, lo = math.floor(lat), math.floor(lon)
    return '%s%02u%s%03u' % ('S' if la < 0 else 'N', abs(la), 'W' if lo < 0 else 'E', abs(lo))


def read_tile(path):
    """The heights of a zipped .hgt as a square array, north row first"""
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if n.lower().endswith('.hgt')]
        if len(names) != 1 or z.getinfo(names[0]).file_size > MAX_TILE_BYTES:
            raise ValueError('not a terrain tile')
        data = z.read(names[0])
    for n in SIZES:
        if len(data) == n * n * 2:
            return np.frombuffer(data, dtype='>i2').reshape(n, n)
    raise ValueError('not a terrain tile')


class Terrain:
    def __init__(self, directory):
        self.directory = directory
        self.tiles = {}         # name: array, or None while there is no file
        self.checked = {}       # name: when the file was last looked for

    def tile(self, name):
        tile = self.tiles.get(name)
        if tile is not None:
            return tile
        now = time.monotonic()
        if now - self.checked.get(name, -RECHECK_S) < RECHECK_S:
            return None
        self.checked[name] = now
        path = os.path.join(self.directory, name + '.hgt.zip')
        if os.path.exists(path):
            try:
                self.tiles[name] = read_tile(path)
            except (OSError, ValueError, zipfile.BadZipFile):
                return None
            return self.tiles[name]
        if not os.path.exists(os.path.join(self.directory, name + '.none')):
            try:
                os.makedirs(self.directory, mode=0o700, exist_ok=True)
                open(os.path.join(self.directory, name + '.wanted'), 'a').close()
            except OSError:
                pass
        return None

    def height(self, lat, lon):
        """Terrain height AMSL in metres, or None where there is no data"""
        if not (math.isfinite(lat) and math.isfinite(lon)) or abs(lat) >= 90:
            return None
        lon = (lon + 180.0) % 360.0 - 180.0
        tile = self.tile(tile_name(lat, lon))
        if tile is None:
            return None
        n = tile.shape[0] - 1
        row = (math.floor(lat) + 1 - lat) * n
        col = (lon - math.floor(lon)) * n
        r0, c0 = min(int(row), n - 1), min(int(col), n - 1)
        fr, fc = row - r0, col - c0
        h = tile[r0:r0 + 2, c0:c0 + 2].astype(float)
        if (h == VOID).any():
            return None
        return float((h[0, 0] * (1 - fc) + h[0, 1] * fc) * (1 - fr) +
                     (h[1, 0] * (1 - fc) + h[1, 1] * fc) * fr)
