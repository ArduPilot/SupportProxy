"""Login / logout / session helpers and role guard decorators."""
import functools
import hashlib
import hmac
import time
from urllib.parse import urlparse

from flask import (Blueprint, abort, current_app, flash, redirect,
                   render_template, request, session, url_for)

import keydb_lib

from . import throttle
from .db import tdb_readonly
from .forms import LoginForm

bp = Blueprint('auth', __name__)

# Constant sleep on every failed login. Slows raw brute-force from a
# single IP regardless of the throttle counter; pairs with throttle.py
# for an explicit per-IP cap. Skipped under TESTING.
_LOGIN_FAIL_SLEEP_S = 0.5


def current_owner():
    """port2 of the logged-in user, or None."""
    return session.get('owner')


def key_fingerprint(ke):
    """Ties a session to the entry's passphrase as well as its port2, so
    a cookie from a deleted entry can't be reused when the port is given
    to a new one, and a passphrase change ends other sessions. Keyed with
    the app secret, since the session cookie is readable by its holder."""
    secret = current_app.config['SECRET_KEY']
    if isinstance(secret, str):
        secret = secret.encode('utf-8')
    return hmac.new(secret, b'session:' + bytes(ke.secret_key),
                    hashlib.sha256).hexdigest()[:32]


def session_matches(ke):
    """True if the session was issued for ke's current passphrase."""
    return (session.get('owner') == ke.port2
            and hmac.compare_digest(session.get('key_fp', ''),
                                    key_fingerprint(ke)))


def bind_session(ke):
    session['owner'] = ke.port2
    session['is_admin'] = ke.is_admin()
    session['key_fp'] = key_fingerprint(ke)


def still_admin(db):
    """Re-check the caller inside a route's own transaction, since
    require_admin's check is a separate one that may be stale by now."""
    port2 = current_owner()
    if port2 is None:
        return False
    ke = keydb_lib.KeyEntry(port2)
    return ke.fetch(db) and session_matches(ke) and ke.is_admin()


def _refresh_role():
    """Re-fetch the session's entry from keys.tdb, drop the session if
    it's gone, and sync session['is_admin'] with the entry's current
    FLAG_ADMIN bit. Returns the live KeyEntry (or None when the session
    pointed at an entry that no longer exists).

    Called from require_login / require_admin so that an admin demoted
    or deleted via the web UI / keydb.py CLI can't keep using a stale
    session cookie.
    """
    port2 = current_owner()
    if port2 is None:
        return None
    with tdb_readonly() as db:
        ke = keydb_lib.KeyEntry(port2)
        if not ke.fetch(db) or not session_matches(ke):
            session.clear()
            return None
        live_admin = ke.is_admin()
    if session.get('is_admin') != live_admin:
        session['is_admin'] = live_admin
    return ke


def current_entry():
    """Return the logged-in user's live entry, or None.

    Unlike current_owner(), this revalidates the session against keys.tdb and
    refreshes its admin role. Routes with optional authentication use this
    when anonymous access may also be valid.
    """
    return _refresh_role()


def is_admin():
    """For *display* only (templates). Authorisation paths must call
    require_admin so the role is re-validated from keys.tdb."""
    return bool(session.get('is_admin'))


def require_login(view):
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        if current_owner() is None:
            return redirect(url_for('auth.login', next=request.path))
        if _refresh_role() is None:
            # entry was deleted; session has been cleared
            return redirect(url_for('auth.login', next=request.path))
        return view(*args, **kwargs)
    return wrapper


def require_admin(view):
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        ke = _refresh_role()
        if ke is None or not ke.is_admin():
            abort(403)
        return view(*args, **kwargs)
    return wrapper


def _is_safe_local_redirect(target):
    """Accept only a same-origin path. Reject scheme-relative URLs like
    '//evil.example/path' (which Flask would 302 to as an external
    redirect) and any URL that names a host."""
    if not target or not target.startswith('/'):
        return False
    if target.startswith('//') or target.startswith('/\\'):
        return False
    parsed = urlparse(target)
    return parsed.scheme == '' and parsed.netloc == ''


@bp.route('/login', methods=['GET', 'POST'])
def login():
    form = LoginForm()
    if form.validate_on_submit():
        # Skip the throttle/slowdown when running under pytest so the
        # webadmin test suite's many sequential login attempts don't
        # trip it. In production it's always live.
        testing = bool(current_app.config.get('TESTING'))
        ip = request.remote_addr or ''

        if not testing and throttle.is_blocked(ip):
            time.sleep(_LOGIN_FAIL_SLEEP_S)
            flash('Too many failed login attempts; try again in a minute.',
                  'error')
            return render_template('login.html', form=form)

        port = form.port.data
        passphrase = form.passphrase.data
        with tdb_readonly() as db:
            ke = keydb_lib.find_by_port(db, port)
            ok = ke is not None and ke.passphrase_matches(passphrase)
        if ok:
            if not testing:
                throttle.record_success(ip)
            session.clear()
            bind_session(ke)
            next_url = request.args.get('next')
            if _is_safe_local_redirect(next_url):
                return redirect(next_url)
            return redirect(url_for('index'))
        # Failed login: record and slow down. The sleep dominates an
        # attacker's throughput on a single IP; the counter then hard-
        # caps the burst once they exceed MAX_FAILURES_PER_WINDOW.
        if not testing:
            throttle.record_failure(ip)
            time.sleep(_LOGIN_FAIL_SLEEP_S)
        flash('Login failed: unknown port or wrong passphrase.', 'error')
    return render_template('login.html', form=form)


@bp.route('/logout', methods=['POST'])
def logout():
    session.clear()
    return redirect(url_for('auth.login'))
