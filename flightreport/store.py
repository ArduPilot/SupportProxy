"""State shared by the monitor, the job runner and the web UI.

One SQLite file in WAL mode. Rows the monitor derives from a tlog have
keys that come from the log itself, so replaying a flight after a
restart rewrites the same rows instead of adding new ones.
"""
import json
import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS flights (
    id TEXT PRIMARY KEY,
    port2 INTEGER NOT NULL,
    owner INTEGER NOT NULL,
    entry_name TEXT NOT NULL,
    title TEXT NOT NULL,
    created REAL NOT NULL,
    start_usec INTEGER NOT NULL,
    status TEXT NOT NULL,           -- monitoring, stopping, ended
    published INTEGER NOT NULL DEFAULT 1,
    vehicle_port2 INTEGER,
    settings TEXT NOT NULL,
    mission TEXT,                   -- uploaded waypoints, JSON
    summary TEXT,                   -- what the monitor last saw, JSON
    rev INTEGER NOT NULL DEFAULT 0, -- bumped on every change to publish
    published_rev INTEGER NOT NULL DEFAULT -1
);
CREATE TABLE IF NOT EXISTS items (
    flight TEXT NOT NULL,
    kind TEXT NOT NULL,             -- detection, hotspot, mission
    key INTEGER NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (flight, kind, key)
);
-- heat sources the operator removed from the report
CREATE TABLE IF NOT EXISTS hidden (
    flight TEXT NOT NULL,
    kind TEXT NOT NULL,             -- detection, hotspot
    key INTEGER NOT NULL,
    PRIMARY KEY (flight, kind, key)
);
CREATE TABLE IF NOT EXISTS track (
    flight TEXT NOT NULL,
    t INTEGER NOT NULL,             -- whole seconds
    lat REAL, lon REAL, alt REAL, rel REAL,
    PRIMARY KEY (flight, t)
);
CREATE TABLE IF NOT EXISTS orbits (
    flight TEXT NOT NULL,
    key INTEGER NOT NULL,           -- start of its mode segment, usec
    data TEXT NOT NULL,
    request TEXT,                   -- set by the web UI: 'splat'
    offset_us INTEGER,              -- camera clock offset given by hand
    PRIMARY KEY (flight, key)
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    flight TEXT NOT NULL,
    orbit INTEGER NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL,
    stage TEXT,
    host TEXT,
    slot INTEGER,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    start_usec INTEGER NOT NULL,
    end_usec INTEGER NOT NULL,
    input_path TEXT,
    input_size INTEGER,
    input_sha256 TEXT,
    frames INTEGER,
    coverage REAL,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    started REAL,
    finished REAL,
    error TEXT,
    log_tail TEXT,
    result TEXT,                    -- JSON: files published, final target
    cancel INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_orbit ON jobs (flight, orbit, attempt);
"""

# job states
WAITING_VIDEO = 'waiting_video'
WAITING_CLOCK = 'waiting_clock'
QUEUED = 'queued'
RUNNING = 'running'
DONE = 'done'
FAILED = 'failed'
CANCELLED = 'cancelled'
ACTIVE_STATES = (WAITING_VIDEO, WAITING_CLOCK, QUEUED, RUNNING)
MONITOR_STATES = (WAITING_VIDEO, WAITING_CLOCK)


class Store:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript(SCHEMA)
        self.db.row_factory = sqlite3.Row

    def close(self):
        self.db.close()

    # flights

    def create_flight(self, flight_id, port2, owner, entry_name, title,
                      start_usec, settings, vehicle_port2=None, mission=None,
                      published=True):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            active = self.db.execute(
                "SELECT id FROM flights WHERE port2=? AND status!='ended'"
                " ORDER BY created DESC LIMIT 1", (port2,)).fetchone()
            if active is not None:
                return active['id']
            self.db.execute(
                'INSERT INTO flights (id, port2, owner, entry_name, title, created,'
                ' start_usec, status, vehicle_port2, settings, mission, published)'
                ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (flight_id, port2, owner, entry_name, title, time.time(),
                 start_usec, 'monitoring', vehicle_port2, json.dumps(settings),
                 json.dumps(mission) if mission else None, int(published)))
        return None

    def flight(self, flight_id):
        row = self.db.execute('SELECT * FROM flights WHERE id=?',
                              (flight_id,)).fetchone()
        return self._flight(row)

    def flights(self):
        rows = self.db.execute('SELECT * FROM flights ORDER BY created DESC')
        return [self._flight(r) for r in rows]

    @staticmethod
    def _flight(row):
        if row is None:
            return None
        d = dict(row)
        d['settings'] = json.loads(d['settings'])
        d['mission'] = json.loads(d['mission']) if d['mission'] else None
        d['summary'] = json.loads(d['summary']) if d['summary'] else {}
        return d

    def update_flight(self, flight_id, **fields):
        for k in ('settings', 'mission', 'summary'):
            if k in fields and fields[k] is not None:
                fields[k] = json.dumps(fields[k])
        cols = ', '.join('%s=?' % k for k in fields)
        with self.db:
            self.db.execute('UPDATE flights SET %s, rev=rev+1 WHERE id=?' % cols,
                            list(fields.values()) + [flight_id])

    def touch(self, flight_id):
        with self.db:
            self.db.execute('UPDATE flights SET rev=rev+1 WHERE id=?', (flight_id,))

    def mark_published(self, flight_id, rev):
        with self.db:
            self.db.execute('UPDATE flights SET published_rev=? WHERE id=?',
                            (rev, flight_id))

    def _clear_findings(self, flight_id):
        """Forget what a replay rebuilds: the heat sources, and the
        orbits nothing has been asked of"""
        self.db.execute("DELETE FROM items WHERE flight=? AND kind IN"
                        " ('hotspot', 'detection')", (flight_id,))
        self.db.execute(
            'DELETE FROM orbits WHERE flight=? AND request IS NULL AND offset_us IS NULL'
            ' AND key NOT IN (SELECT orbit FROM jobs WHERE flight=?)',
            (flight_id, flight_id))

    # derived rows, written by the monitor in one transaction per tick

    def write_tick(self, flight_id, items=(), track=(), orbits=(), summary=None,
                   clear=False, clear_hidden_hotspots=False):
        """items: (kind, key, dict); track: (t, lat, lon, alt, rel);
        orbits: (key, dict). With clear, what a replay rebuilds goes
        first, so that a reader never sees the report without it."""
        with self.db:
            if clear:
                self._clear_findings(flight_id)
                if clear_hidden_hotspots:
                    self.db.execute("DELETE FROM hidden WHERE flight=? AND kind='hotspot'",
                                    (flight_id,))
            self.db.executemany(
                'INSERT OR REPLACE INTO items (flight, kind, key, data) VALUES (?,?,?,?)',
                [(flight_id, kind, key, json.dumps(data)) for kind, key, data in items])
            self.db.executemany(
                'INSERT OR REPLACE INTO track (flight, t, lat, lon, alt, rel)'
                ' VALUES (?,?,?,?,?,?)',
                [(flight_id,) + tuple(p) for p in track])
            for key, data in orbits:
                # A replay may replace a retained orbit only with another circle.
                self.db.execute(
                    'INSERT INTO orbits (flight, key, data) VALUES (?,?,?)'
                    ' ON CONFLICT (flight, key) DO UPDATE SET data=excluded.data WHERE ?',
                    (flight_id, key, json.dumps(data), 'lat' in data))
            if summary is not None:
                self.db.execute('UPDATE flights SET summary=? WHERE id=?',
                                (json.dumps(summary), flight_id))
            self.db.execute('UPDATE flights SET rev=rev+1 WHERE id=?', (flight_id,))

    def items(self, flight_id, kind):
        rows = self.db.execute(
            'SELECT data FROM items WHERE flight=? AND kind=? ORDER BY key',
            (flight_id, kind))
        return [json.loads(r['data']) for r in rows]

    def hidden(self, flight_id):
        rows = self.db.execute('SELECT kind, key FROM hidden WHERE flight=?', (flight_id,))
        return {(r['kind'], r['key']) for r in rows}

    def stabilize_hidden(self, flight_id, items):
        """Translate ordinal hides made by older reports to source keys."""
        hidden = self.hidden(flight_id)
        replacements = []
        for kind, found in items.items():
            by_number = {item['number']: item for item in found}
            for old_kind, key in hidden:
                item = by_number.get(key) if old_kind == kind else None
                if item is None or 'source_key' in item:
                    continue
                object_id = item.get('object_id', 0) if kind == 'detection' else 0
                stable = int(round(item['first_t'] * 1000000.0)) * 1024 + \
                    int(object_id) % 1024
                replacements.append((kind, key, stable))
        if not replacements:
            return
        with self.db:
            for kind, old, stable in replacements:
                self.db.execute('DELETE FROM hidden WHERE flight=? AND kind=? AND key=?',
                                (flight_id, kind, old))
                self.db.execute('INSERT OR IGNORE INTO hidden (flight, kind, key)'
                                ' VALUES (?,?,?)', (flight_id, kind, stable))

    def set_hidden(self, flight_id, kind, key, hide):
        row = self.db.execute(
            'SELECT data FROM items WHERE flight=? AND kind=? AND key=?',
            (flight_id, kind, key)).fetchone()
        if row is not None:
            item = json.loads(row['data'])
            key = item.get('source_key', key)
        with self.db:
            if hide:
                self.db.execute('INSERT OR IGNORE INTO hidden (flight, kind, key)'
                                ' VALUES (?,?,?)', (flight_id, kind, key))
            else:
                self.db.execute('DELETE FROM hidden WHERE flight=? AND kind=? AND key=?',
                                (flight_id, kind, key))
            self.db.execute('UPDATE flights SET rev=rev+1 WHERE id=?', (flight_id,))

    def track(self, flight_id):
        rows = self.db.execute(
            'SELECT t, lat, lon, alt, rel FROM track WHERE flight=? ORDER BY t',
            (flight_id,))
        return [tuple(r) for r in rows]

    def orbits(self, flight_id):
        rows = self.db.execute(
            'SELECT key, data, request, offset_us FROM orbits WHERE flight=? ORDER BY key',
            (flight_id,))
        out = []
        for r in rows:
            d = json.loads(r['data'])
            d.update(key=r['key'], request=r['request'], offset_us=r['offset_us'])
            out.append(d)
        return out

    def request_orbit(self, flight_id, key, request, offset_us=None):
        with self.db:
            cur = self.db.execute(
                'UPDATE orbits SET request=?, offset_us=COALESCE(?, offset_us)'
                ' WHERE flight=? AND key=?', (request, offset_us, flight_id, key))
            self.db.execute('UPDATE flights SET rev=rev+1 WHERE id=?', (flight_id,))
        return cur.rowcount == 1

    def clear_orbit_request(self, flight_id, key):
        with self.db:
            self.db.execute('UPDATE orbits SET request=NULL WHERE flight=? AND key=?',
                            (flight_id, key))

    # jobs

    def jobs(self, flight_id=None, states=None):
        sql = 'SELECT * FROM jobs'
        where, args = [], []
        if flight_id is not None:
            where.append('flight=?')
            args.append(flight_id)
        if states:
            where.append('state IN (%s)' % ','.join('?' * len(states)))
            args.extend(states)
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        rows = self.db.execute(sql + ' ORDER BY created', args)
        return [self._job(r) for r in rows]

    def job(self, job_id):
        row = self.db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        return self._job(row) if row else None

    @staticmethod
    def _job(row):
        d = dict(row)
        d['result'] = json.loads(d['result']) if d['result'] else None
        return d

    def create_job(self, flight_id, orbit, lat, lon, start_usec, end_usec, state):
        """A new attempt at an orbit's splat, unless one is still active.
        Returns the job id or None."""
        with self.db:
            # the monitor and the web UI may both ask at once
            self.db.execute('BEGIN IMMEDIATE')
            rows = self.db.execute(
                'SELECT attempt, state FROM jobs WHERE flight=? AND orbit=?',
                (flight_id, orbit)).fetchall()
            if any(r['state'] in ACTIVE_STATES for r in rows):
                return None
            attempt = 1 + max([r['attempt'] for r in rows], default=0)
            job_id = '%s-o%u-a%u' % (flight_id, orbit // 1000000, attempt)
            now = time.time()
            self.db.execute(
                'INSERT INTO jobs (id, flight, orbit, attempt, state, lat, lon,'
                ' start_usec, end_usec, created, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (job_id, flight_id, orbit, attempt, state, lat, lon,
                 start_usec, end_usec, now, now))
            self.db.execute('UPDATE flights SET rev=rev+1 WHERE id=?', (flight_id,))
        return job_id

    def update_job(self, job_id, expect_states=None, unless_cancelled=False, **fields):
        """Change a job if its state and cancellation flag allow it.
        Returns whether it changed."""
        if 'result' in fields and fields['result'] is not None:
            fields['result'] = json.dumps(fields['result'])
        fields['updated'] = time.time()
        cols = ', '.join('%s=?' % k for k in fields)
        sql = 'UPDATE jobs SET %s WHERE id=?' % cols
        args = list(fields.values()) + [job_id]
        if expect_states:
            sql += ' AND state IN (%s)' % ','.join('?' * len(expect_states))
            args.extend(expect_states)
        if unless_cancelled:
            sql += ' AND cancel=0'
        with self.db:
            cur = self.db.execute(sql, args)
            self.db.execute(
                'UPDATE flights SET rev=rev+1 WHERE id=(SELECT flight FROM jobs WHERE id=?)',
                (job_id,))
        return cur.rowcount == 1
