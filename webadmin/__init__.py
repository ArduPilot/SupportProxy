"""
SupportProxy web admin UI.

A Flask app that lets owners (port + passphrase) manage their own keys.tdb
entry and lets users with the KEY_FLAG_ADMIN bit set manage every entry.

Run standalone:
    gunicorn -w 2 -b 127.0.0.1:8080 webadmin.wsgi:application

or behind Apache via:
    ProxyPass        /admin/ http://127.0.0.1:8080/
    ProxyPassReverse /admin/ http://127.0.0.1:8080/

Site-specific options live in a JSON file alongside keys.tdb. If
$WEBADMIN_KEYDB_PATH is /home/proxy/keys.tdb then create_app() reads
/home/proxy/webui.json on startup. Recognised keys (all optional):

    {
        "title": "Support Proxy",   # site name shown in nav + <title>
        "mode":  "standalone",      # or "apache" — sets BEHIND_PROXY.
                                    # Use the explicit "behind_proxy"
                                    # field below if you also want
                                    # start_proxy.sh to launch gunicorn.
        "host":  "127.0.0.1",       # used by start_proxy.sh, not the app
        "port":  8080,              # used by start_proxy.sh, not the app
        "behind_proxy": true,       # set BEHIND_PROXY=True independently
                                    # of the "mode" field (nginx /
                                    # Apache reverse proxy in front).
        "live_viewer": "https://..." # web viewer the video page links
                                    # raw thermal streams to; "" for
                                    # no link.
    }
"""
import functools
import hashlib
import json
import os
import subprocess

import keydb_lib

from flask import Flask, redirect, url_for
from flask_wtf.csrf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix

from . import config

WEBUI_JSON_NAME = 'webui.json'
DEFAULT_GITHUB_REPO_URL = 'https://github.com/ArduPilot/SupportProxy'


def _resolve_git_version():
    """Short git hash for the running build, via `git rev-parse`.

    Both local dev and deploys (scripts/update_server.sh now rsyncs
    .git/ along with the source) have a working repo root, so a live
    rev-parse is enough. Returns None if git isn't available or the
    repo state is broken.
    """
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__),
                                             os.pardir))
    try:
        out = subprocess.check_output(
            ['git', '-C', repo_root, 'rev-parse', '--short', 'HEAD'],
            stderr=subprocess.DEVNULL, text=True, timeout=2)
        return out.strip() or None
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return None


def _load_webui_json(app):
    """Apply settings from webui.json (next to keys.tdb) to the Flask
    app config. Quiet no-op if the file is missing or unreadable."""
    keydb_path = os.path.abspath(app.config['KEYDB_PATH'])
    json_path = os.path.join(os.path.dirname(keydb_path), WEBUI_JSON_NAME)
    if not os.path.isfile(json_path):
        return
    try:
        with open(json_path) as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        app.logger.warning("ignoring %s: %s", json_path, e)
        return
    if isinstance(cfg, dict):
        if isinstance(cfg.get('title'), str):
            app.config['WEBUI_TITLE'] = cfg['title']
        if cfg.get('mode') == 'apache':
            app.config['BEHIND_PROXY'] = True
        if cfg.get('behind_proxy') is True:
            app.config['BEHIND_PROXY'] = True
        if isinstance(cfg.get('live_viewer'), str):
            app.config['LIVE_VIEWER_URL'] = cfg['live_viewer']
        if isinstance(cfg.get('github_repo'), str):
            app.config['GITHUB_REPO_URL'] = cfg['github_repo']


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_object(config.DefaultConfig)
    app.config.setdefault('GITHUB_REPO_URL', DEFAULT_GITHUB_REPO_URL)
    app.config['GIT_VERSION'] = _resolve_git_version()
    # test_config (when present) typically sets KEYDB_PATH to a fresh
    # tmpdir; apply it before reading webui.json so the json lookup
    # uses the final keys.tdb path rather than the default.
    if test_config is not None:
        app.config.update(test_config)
    _load_webui_json(app)

    if app.config.get('BEHIND_PROXY'):
        # honour X-Forwarded-* set by Apache so url_for and request.is_secure
        # behave correctly when mounted under a path prefix.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    CSRFProtect(app)

    from .auth import bp as auth_bp
    from .routes_owner import bp as owner_bp
    from .routes_admin import bp as admin_bp
    from .logs import admin_bp as admin_logs_bp, owner_bp as owner_logs_bp
    from .routes_video import bp as video_bp, watch_bp
    from .routes_system import bp as system_bp
    app.register_blueprint(auth_bp)
    app.register_blueprint(owner_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(admin_logs_bp)
    app.register_blueprint(owner_logs_bp)
    app.register_blueprint(video_bp)
    app.register_blueprint(watch_bp)
    app.register_blueprint(system_bp)

    # The video templates loop over slots; keep the count in one place
    # rather than repeating it in every route that renders them.
    app.jinja_env.globals['max_video_slots'] = keydb_lib.MAX_VIDEO_PORTS

    # Rehash cached assets when their size or modification time changes.
    @functools.lru_cache(maxsize=256)
    def static_hash(path, mtime_ns, size):
        with open(path, 'rb') as f:
            return hashlib.sha256(f.read()).hexdigest()[:12]

    def static_v(filename):
        path = os.path.join(app.static_folder, filename)
        try:
            st = os.stat(path)
            v = static_hash(path, st.st_mtime_ns, st.st_size)
        except OSError:
            v = '0'
        return url_for('static', filename=filename, v=v)

    app.jinja_env.globals['static_v'] = static_v

    @app.route('/')
    def index():
        from .auth import current_owner
        # One landing page for everyone, admins included.
        if current_owner() is not None:
            return redirect(url_for('owner.me'))
        return redirect(url_for('auth.login'))

    return app
