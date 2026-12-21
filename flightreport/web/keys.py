"""Read-only access to the proxy's key database.

The database is opened O_RDONLY and never created, so nothing here can
change an entry. keydb_lib is used only to parse records.
"""
import errno
import hashlib
import hmac
import os
import time

import tdb

import keydb_lib


def _open(path):
    last = None
    for delay in (0.0, 0.01, 0.05, 0.1, 0.25):
        if delay:
            time.sleep(delay)
        try:
            return tdb.open(path, flags=os.O_RDONLY)
        except OSError as e:
            if e.errno != errno.EBUSY:
                raise
            last = e
    raise last


def fingerprint(ke, signing_key):
    """Changes when the entry's passphrase does, without revealing it"""
    if isinstance(signing_key, str):
        signing_key = signing_key.encode()
    data = b'flightreport-session|' + bytes(ke.secret_key)
    return hmac.new(signing_key, data, hashlib.sha256).hexdigest()[:32]


def check_login(path, port, passphrase):
    """The entry for a port and passphrase, or None"""
    db = _open(path)
    try:
        ke = keydb_lib.find_by_port(db, port)
        if ke is not None and ke.passphrase_matches(passphrase):
            return ke
    finally:
        db.close()
    return None


def entry(path, port2):
    db = _open(path)
    try:
        ke = keydb_lib.KeyEntry(port2)
        return ke if ke.fetch(db) else None
    finally:
        db.close()


def entries(path):
    db = _open(path)
    try:
        return keydb_lib.list_entries(db)
    finally:
        db.close()


def records(ke):
    """What an entry needs before it can be monitored: a list of what is
    missing, empty when it is ready"""
    missing = []
    if not ke.flags & keydb_lib.FLAG_TLOG:
        missing.append('tlog recording is off')
    if not ke.video_enabled():
        missing.append('video is off')
    elif not any(ke.slot_opts(i) & keydb_lib.VIDEO_SLOT_RECORD
                 for i in range(keydb_lib.MAX_VIDEO_PORTS)):
        missing.append('no video stream is set to record')
    return missing
