"""
Plaintext passphrases, so an admin can look one up in the web UI.

keys.tdb only holds sha256(passphrase), which is the MAVLink signing key,
so a passphrase cannot be recovered from it. A separate tdb next to it
(keys.passphrases.tdb) records the plaintext whenever the webadmin or
keydb.py sets a passphrase. The daemon never opens it.

A record is only returned when it still hashes to the entry's key, so a
passphrase changed by a path that did not record it reads as not
recorded rather than showing a stale value.
"""
import contextlib
import errno
import os
import struct
import time

import tdb


def path_for(keydb_path):
    """The passphrase db that belongs to keydb_path: keys.tdb ->
    keys.passphrases.tdb, so two key dbs in one directory stay apart."""
    root, ext = os.path.splitext(keydb_path)
    return root + '.passphrases' + (ext or '.tdb')


def _open(path, create, readonly=False):
    flags = (os.O_RDONLY if readonly
             else os.O_RDWR | (os.O_CREAT if create else 0))
    last = None
    # same EBUSY retry as keydb_lib.open_db
    for delay in (0.0, 0.01, 0.05, 0.1, 0.25):
        if delay:
            time.sleep(delay)
        try:
            db = tdb.open(path, hash_size=1024, tdb_flags=0,
                          flags=flags, mode=0o600)
            # mode only applies on creation; also fix a copied-in file
            if create and os.stat(path).st_mode & 0o077:
                os.chmod(path, 0o600)
            return db
        except OSError as e:
            if e.errno != errno.EBUSY:
                raise
            last = e
    raise last


@contextlib.contextmanager
def _transaction(path, create):
    db = _open(path, create)
    db.transaction_start()
    try:
        yield db
    except Exception:
        db.transaction_cancel()
        db.close()
        raise
    db.transaction_prepare_commit()
    db.transaction_commit()
    db.close()


def _key(port2):
    return struct.pack('<i', port2)


def record(keydb_path, port2, passphrase):
    with _transaction(path_for(keydb_path), create=True) as db:
        db.store(_key(port2), passphrase.encode('utf-8'), tdb.REPLACE)


def forget(keydb_path, port2):
    try:
        with _transaction(path_for(keydb_path), create=False) as db:
            if db.get(_key(port2)) is not None:
                db.delete(_key(port2))
    except FileNotFoundError:
        pass


def lookup(keydb_path, ke):
    """The plaintext passphrase of KeyEntry ke, or None if not recorded."""
    try:
        db = _open(path_for(keydb_path), create=False, readonly=True)
    except FileNotFoundError:
        return None
    try:
        v = db.get(_key(ke.port2))
    finally:
        db.close()
    if v is None:
        return None
    passphrase = v.decode('utf-8', errors='replace')
    return passphrase if ke.passphrase_matches(passphrase) else None
