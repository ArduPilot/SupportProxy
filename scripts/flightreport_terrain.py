#!/usr/bin/env python3
"""Fetch the terrain tiles the flight report monitor asks for.

    flightreport_terrain.py DIR [--url URL] [--once]

The monitor reads tlogs with no network. When it needs a terrain tile it
has not got, it leaves NAME.wanted in its terrain directory; this
fetches NAME.hgt.zip into the same directory. It talks to the terrain
server and nothing else, and needs to write only to DIR.
"""
import argparse
import http.client
import io
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from flightreport.terrain import MAX_TILE_BYTES, read_tile  # noqa: E402

URL = 'https://terrain.ardupilot.org/SRTM1/'
POLL_S = 10.0
RETRY_S = 300.0


def fetch_wanted(directory, url, failed, timeout=60):
    """Fetch the tiles asked for. failed is a dict the caller keeps:
    tiles that could not be had are not retried at once."""
    if not os.path.isdir(directory):
        return
    for entry in sorted(os.listdir(directory)):
        if not entry.endswith('.wanted'):
            continue
        name = entry[:-len('.wanted')]
        wanted = os.path.join(directory, entry)
        dest = os.path.join(directory, name + '.hgt.zip')
        if os.path.exists(dest):
            os.unlink(wanted)
            continue
        if time.monotonic() - failed.get(name, -RETRY_S) < RETRY_S:
            continue
        try:
            with urllib.request.urlopen(url.rstrip('/') + '/' + name + '.hgt.zip',
                                        timeout=timeout) as r:
                data = r.read(MAX_TILE_BYTES + 1)
            if len(data) > MAX_TILE_BYTES:
                raise ValueError('too large')
            read_tile(io.BytesIO(data))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                # sea, or outside the data: do not ask again
                open(os.path.join(directory, name + '.none'), 'a').close()
                os.unlink(wanted)
            else:
                failed[name] = time.monotonic()
            continue
        except (OSError, ValueError, zipfile.BadZipFile, http.client.IncompleteRead):
            failed[name] = time.monotonic()
            continue
        tmp = dest + '.part'
        with open(tmp, 'wb') as f:
            f.write(data)
        os.replace(tmp, dest)
        os.unlink(wanted)
        print('fetched %s' % name, flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('directory')
    ap.add_argument('--url', default=URL, help='where NAME.hgt.zip is fetched from')
    ap.add_argument('--once', action='store_true', help='fetch what is wanted now and exit')
    args = ap.parse_args()
    if not args.url.startswith('https://'):
        ap.error('the url must be https')
    failed = {}
    while True:
        fetch_wanted(args.directory, args.url, failed)
        if args.once:
            break
        time.sleep(POLL_S)


if __name__ == '__main__':
    main()
