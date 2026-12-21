"""Admin web UI for flight reports.

Logins are SupportProxy entries: port and passphrase, checked against
keys.tdb, which is only ever opened read-only. An admin entry can work
with any flight; any other entry only with flights of its own entry.
This app changes nothing but the service's own state database.
"""
import functools
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template,
                   request, send_from_directory, session, url_for)
from flask_wtf.csrf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix

from .. import config, mission, publish, store, tlogfollow
from . import keys

LOGIN_FAIL_SLEEP_S = 0.5
WINDOW_S = 60.0
MAX_FAILURES = 10
MAX_WAYPOINT_BYTES = 512 * 1024
MODE_RE = re.compile(r'^[A-Z_]{2,20}$')

_failures = {}
_failures_lock = threading.Lock()


def _blocked(ip):
    now = time.monotonic()
    with _failures_lock:
        for old_ip, failures in list(_failures.items()):
            recent = [t for t in failures if now - t < WINDOW_S]
            if recent:
                _failures[old_ip] = recent
            else:
                _failures.pop(old_ip, None)
        recent = _failures.get(ip, [])
        return len(recent) >= MAX_FAILURES


def _login_failed(ip):
    with _failures_lock:
        _failures.setdefault(ip, []).append(time.monotonic())


def _login_succeeded(ip):
    with _failures_lock:
        _failures.pop(ip, None)


def _secret(cfg):
    path = os.path.join(cfg.data_dir, '.web_secret')
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        pass
    os.makedirs(cfg.data_dir, mode=0o700, exist_ok=True)
    value = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(value)
    return value


def slug(text):
    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')[:30] or 'flight'


def create_app(cfg=None, testing=False):
    cfg = cfg or config.Config()
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=_secret(cfg),
        SESSION_COOKIE_NAME='flightreport',
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=not testing,
        PERMANENT_SESSION_LIFETIME=12 * 3600,
        MAX_CONTENT_LENGTH=MAX_WAYPOINT_BYTES + 65536,
        TESTING=testing,
    )
    if cfg['behind_proxy']:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
    CSRFProtect(app)

    def db():
        if 'flightreport_store' not in g:
            g.flightreport_store = store.Store(cfg.db_path)
        return g.flightreport_store

    @app.teardown_appcontext
    def close_db(_error):
        st = g.pop('flightreport_store', None)
        if st is not None:
            st.close()

    def current_user():
        """The logged-in entry, re-read on every request. A changed
        passphrase, or a port given to another entry, ends the session."""
        port2 = session.get('owner')
        if port2 is None:
            return None
        ke = keys.entry(cfg.keydb_path, port2)
        if ke is None or keys.fingerprint(ke, app.secret_key) != session.get('key'):
            session.clear()
            return None
        return ke

    def login_required(view):
        @functools.wraps(view)
        def wrapper(*args, **kwargs):
            user = current_user()
            if user is None:
                if request.method != 'GET' or request.path.endswith('.json'):
                    abort(401)
                return redirect(url_for('login'))
            return view(user, *args, **kwargs)
        return wrapper

    def may_use(user, flight):
        return user.is_admin() or flight['port2'] == user.port2

    def flight_or_404(user, flight_id):
        st = db()
        flight = st.flight(flight_id)
        if flight is None or not may_use(user, flight):
            abort(404)
        return st, flight

    @app.context_processor
    def common():
        return {'site_title': cfg['title'], 'public_url': cfg['public_url'].rstrip('/'),
                'user': current_user()}

    @app.route('/report-static/<path:filename>')
    def report_static(filename):
        return send_from_directory(publish.STATIC_DIR, filename)

    @app.route('/login', methods=['GET', 'POST'])
    def login():
        if request.method == 'POST':
            ip = request.remote_addr or ''
            if not testing and _blocked(ip):
                time.sleep(LOGIN_FAIL_SLEEP_S)
                flash('Too many failed logins; try again in a minute.')
                return render_template('login.html'), 429
            try:
                port = int(request.form.get('port', ''))
            except ValueError:
                port = -1
            ke = None
            if 0 < port < 65536:
                ke = keys.check_login(cfg.keydb_path, port,
                                      request.form.get('passphrase', ''))
            if ke is None:
                _login_failed(ip)
                if not testing:
                    time.sleep(LOGIN_FAIL_SLEEP_S)
                flash('Wrong port or passphrase.')
                return render_template('login.html'), 401
            _login_succeeded(ip)
            session.clear()
            session.permanent = True
            session['owner'] = ke.port2
            session['key'] = keys.fingerprint(ke, app.secret_key)
            return redirect(url_for('index'))
        return render_template('login.html')

    @app.route('/logout', methods=['POST'])
    def logout():
        session.clear()
        return redirect(url_for('login'))

    @app.route('/')
    @login_required
    def index(user):
        st = db()
        rows = []
        for f in st.flights():
            if not may_use(user, f):
                continue
            jobs = publish.latest_jobs(st.jobs(f['id']))
            done = sum(1 for j in jobs.values() if j['state'] == store.DONE)
            active = sum(1 for j in jobs.values() if j['state'] in store.ACTIVE_STATES)
            text = '%u ready' % done if done else ''
            if active:
                text = (text + ', ' if text else '') + '%u in progress' % active
            rows.append({
                'id': f['id'], 'title': f['title'], 'entry_name': f['entry_name'],
                'started': time.strftime('%Y-%m-%d %H:%M UTC',
                                         time.gmtime(f['start_usec'] / 1.0e6)),
                'state': {'monitoring': 'Monitoring', 'stopping': 'Stopping',
                          'ended': 'Ended'}[f['status']],
                'jobs': text, 'published': f['published']})
        everyone = keys.entries(cfg.keydb_path)
        mine = [e for e in everyone if user.is_admin() or e.port2 == user.port2]
        entries = [{'port1': e.port1, 'port2': e.port2, 'name': e.name,
                    'missing': keys.records(e)} for e in mine]
        entries.sort(key=lambda e: (bool(e['missing']), e['name'].lower()))
        return render_template('index.html', flights=rows, entries=entries,
                               all_entries=everyone, defaults=config.FLIGHT_DEFAULTS,
                               hosts=host_rows())

    def host_rows():
        try:
            with open(os.path.join(cfg.data_dir, 'hosts.json')) as f:
                health = json.load(f)
        except (OSError, ValueError):
            health = {}
        rows = []
        for h in cfg['hosts']:
            info = health.get(h['name'], {})
            if not info:
                state = 'not checked yet'
            elif not info.get('ok'):
                state = 'not reachable'
            elif not info.get('ready'):
                state = 'splat tools not installed'
            else:
                state = 'ready'
            free_mb = info.get('free_mb')
            if not isinstance(free_mb, (int, float)) or not math.isfinite(free_mb):
                free_mb = None
            checked = info.get('checked')
            try:
                checked = (time.strftime('%H:%M:%S UTC', time.gmtime(checked))
                           if isinstance(checked, (int, float)) and math.isfinite(checked)
                           else '')
            except (OverflowError, OSError, ValueError):
                checked = ''
            rows.append({
                'name': h['name'], 'state': state,
                'slots': '%s of %s' % (info.get('slots_free', '?'), info.get('slots', '?'))
                if info.get('ok') else '',
                'disk': '%.0f GB' % (free_mb / 1024.0) if free_mb is not None else '',
                'checked': checked})
        return rows

    @app.route('/start', methods=['POST'])
    @login_required
    def start(user):
        try:
            port2 = int(request.form.get('port2', ''))
        except ValueError:
            abort(400)
        if not user.is_admin() and port2 != user.port2:
            abort(403)
        if not 0 < port2 < 65536:
            abort(400)
        ke = keys.entry(cfg.keydb_path, port2)
        if ke is None:
            abort(404)
        missing = keys.records(ke)
        if missing:
            flash('%s cannot be monitored: %s.' % (ke.name, ', '.join(missing)))
            return redirect(url_for('index'))
        st = db()
        settings = dict(config.FLIGHT_DEFAULTS)
        try:
            settings['threshold_c'] = min(2000.0, max(0.0, float(
                request.form.get('threshold_c') or 0)))
        except ValueError:
            abort(400)
        settings['auto_splat'] = bool(request.form.get('auto_splat'))
        if 'video_choice' in request.form:
            settings['publish_video'] = bool(request.form.get('publish_video'))
        if ke.flags & keys.keydb_lib.FLAG_USE_TZ:
            # the offset its recordings are named in
            settings['tz_hours'] = float(ke.tz_offset_hours)
        items = None
        upload = request.files.get('waypoints')
        if upload is not None and upload.filename:
            data = upload.read(MAX_WAYPOINT_BYTES + 1)
            if len(data) > MAX_WAYPOINT_BYTES:
                flash('The waypoint file is too large.')
                return redirect(url_for('index'))
            try:
                items = mission.parse_waypoint_file(data.decode('utf-8', 'replace'))
            except ValueError:
                flash('That is not a waypoint file.')
                return redirect(url_for('index'))
        vehicle = None
        if user.is_admin() and request.form.get('vehicle_port2'):
            try:
                vehicle = int(request.form['vehicle_port2'])
            except ValueError:
                abort(400)
            if not 0 < vehicle < 65536:
                abort(400)
            if keys.entry(cfg.keydb_path, vehicle) is None:
                abort(404)
        # start with the tlog being written now, or with today's first
        now = time.time()
        tlogs = tlogfollow.list_tlogs(cfg.entry_dir(port2))
        start_usec = int(now * 1.0e6)
        if request.form.get('from_start'):
            # also a session begun before then that was still being written
            def mtime(name):
                try:
                    return os.stat(os.path.join(cfg.entry_dir(port2), name)).st_mtime
                except OSError:
                    return 0
            today = [u for u, name in tlogs
                     if u >= (now - 86400) * 1.0e6 or mtime(name) >= now - 86400]
            if today:
                start_usec = today[0]
        elif tlogs:
            path = os.path.join(cfg.entry_dir(port2), tlogs[-1][1])
            try:
                if now - os.stat(path).st_mtime < 30:
                    start_usec = tlogs[-1][0]
                    # a link kept up between flights has the last report's
                    # flight in the same log
                    settings['not_before'] = max(
                        [(f['summary'] or {}).get('last_t') or 0
                         for f in st.flights() if f['port2'] == port2], default=0)
            except OSError:
                pass
        title = (request.form.get('title') or '').strip()[:100] or \
            '%s %s' % (ke.name, time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(now)))
        day = time.strftime('%Y-%m-%d', time.gmtime(now))
        taken = {f['id'] for f in st.flights()}
        n = 1
        while '%s-%s-%u' % (day, slug(ke.name), n) in taken:
            n += 1
        flight_id = '%s-%s-%u' % (day, slug(ke.name), n)
        try:
            active = st.create_flight(
                flight_id, port2, user.port2, ke.name, title, start_usec, settings,
                vehicle_port2=vehicle, mission=items,
                published=bool(request.form.get('published')))
        except sqlite3.IntegrityError:
            # another report took the name in the same moment
            flash('No report was started. Try again.')
            return redirect(url_for('index'))
        if active is not None:
            # take them to it: that page has the button that stops it
            flash('No new report was started: this report is still monitoring %s. '
                  'Stop monitoring here first to start a new one, or leave it running '
                  'and the next flight is added to this report.' % ke.name)
            return redirect(url_for('flight', flight_id=active))
        return redirect(url_for('flight', flight_id=flight_id))

    @app.route('/flight/<flight_id>/')
    @login_required
    def flight(user, flight_id):
        st, f = flight_or_404(user, flight_id)
        web = cfg['webadmin_url'].rstrip('/')
        return render_template(
            'flight.html', flight=f,
            logs_url=('%s/admin/logs/%u/' % (web, f['port2']) if user.is_admin()
                      else '%s/me/logs/' % web) if web else None,
            live_viewer='%s/video' % web if web else None)

    @app.route('/flight/<flight_id>/data.json')
    @login_required
    def flight_data(user, flight_id):
        st, f = flight_or_404(user, flight_id)
        resp = jsonify(publish.build(cfg, st, f, public=False))
        resp.headers['Cache-Control'] = 'no-store'
        return resp

    @app.route('/flight/<flight_id>/images/<name>')
    @login_required
    def flight_image(user, flight_id, name):
        flight_or_404(user, flight_id)
        return send_from_directory(
            os.path.join(cfg.work_dir, flight_id, 'images'), name)

    @app.route('/flight/<flight_id>/log/<job_id>')
    @login_required
    def job_log(user, flight_id, job_id):
        flight_or_404(user, flight_id)
        return send_from_directory(
            os.path.join(cfg.work_dir, flight_id, 'logs'), job_id + '.txt',
            mimetype='text/plain')

    @app.route('/flight/<flight_id>/stop', methods=['POST'])
    @login_required
    def stop(user, flight_id):
        st, f = flight_or_404(user, flight_id)
        if f['status'] == 'monitoring':
            st.update_flight(flight_id, status='stopping')
        return redirect(url_for('flight', flight_id=flight_id))

    @app.route('/flight/<flight_id>/settings', methods=['POST'])
    @login_required
    def settings(user, flight_id):
        st, f = flight_or_404(user, flight_id)
        new = dict(f['settings'])
        try:
            new['threshold_c'] = min(2000.0, max(0.0, float(
                request.form.get('threshold_c') or 0)))
            if 'combine_radius_m' in request.form:
                radius = float(request.form['combine_radius_m'].strip() or 0)
                if not math.isfinite(radius):
                    abort(400)
                new['combine_radius_m'] = min(500.0, max(0.0, radius))
            new['orbit_min_s'] = min(3600.0, max(10.0, float(
                request.form.get('orbit_min_s') or 60)))
        except ValueError:
            abort(400)
        modes_list = request.form.get('orbit_modes', '').upper().split()
        if not modes_list or not all(MODE_RE.match(m) for m in modes_list):
            flash('Give the orbit modes as names, e.g. GUIDED CIRCLE.')
            return redirect(url_for('flight', flight_id=flight_id))
        new['orbit_modes'] = modes_list[:8]
        new['auto_splat'] = bool(request.form.get('auto_splat'))
        if 'video_choice' in request.form:
            new['publish_video'] = bool(request.form.get('publish_video'))
        st.update_flight(flight_id, settings=new,
                         published=1 if request.form.get('published') else 0)
        flash('Saved.')
        return redirect(url_for('flight', flight_id=flight_id))

    @app.route('/flight/<flight_id>/orbit/<int:key>/splat', methods=['POST'])
    @login_required
    def orbit_splat(user, flight_id, key):
        st, f = flight_or_404(user, flight_id)
        offset = None
        text = (request.form.get('offset_s') or '').strip()
        if text:
            try:
                offset = int(float(text) * 1.0e6)
            except (ValueError, OverflowError):
                abort(400)
            if abs(offset) > 86400 * 1000000:
                abort(400)
        # only an orbit with a circle to centre the splat on
        if not any(o['key'] == key and 'lat' in o for o in st.orbits(flight_id)):
            abort(404)
        if not st.request_orbit(flight_id, key, 'splat', offset):
            abort(404)
        return redirect(url_for('flight', flight_id=flight_id))

    @app.route('/flight/<flight_id>/source/<kind>/<int:key>/<action>', methods=['POST'])
    @login_required
    def source_hide(user, flight_id, kind, key, action):
        st, f = flight_or_404(user, flight_id)
        if kind not in ('detection', 'hotspot') or action not in ('remove', 'restore'):
            abort(404)
        st.set_hidden(flight_id, kind, key, action == 'remove')
        return redirect(url_for('flight', flight_id=flight_id))

    @app.route('/flight/<flight_id>/job/<job_id>/cancel', methods=['POST'])
    @login_required
    def job_cancel(user, flight_id, job_id):
        st, f = flight_or_404(user, flight_id)
        job = st.job(job_id)
        if job is None or job['flight'] != flight_id:
            abort(404)
        st.update_job(job_id, expect_states=store.ACTIVE_STATES, cancel=1)
        return redirect(url_for('flight', flight_id=flight_id))

    return app
