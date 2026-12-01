"""Browser playback page.

Serves a player per configured video slot, with a short-lived token so
the viewer password never appears in a URL. H.264 plays natively; HEVC
plays natively where the browser's MSE supports it and otherwise in a
software decoder (static/hevc-*.js). A copyable ffplay/VLC command is
always offered for playing outside the browser.
"""
from flask import (Blueprint, Response, abort, current_app, jsonify,
                   make_response, render_template, request, url_for)

import functools
import http.client
import re
from urllib.parse import quote, urlsplit, urlunsplit

import keydb_lib

from .auth import current_owner, is_admin, require_login
from .db import tdb_readonly
from . import anon_limit, videotoken, connections
import conntdb_lib

bp = Blueprint('video', __name__, url_prefix='/video')


def _viewer_host():
    """Host the browser should open the video socket on.

    The video port is served by the proxy itself, not through this app,
    so the player connects directly to the same host on that port.
    """
    return request.host.split(':')[0]


def _live_viewer_link(host, port, path='/'):
    """Link that opens a video port's stream in the live web viewer, or None.

    The viewer connects to the video port's TLS WebSocket itself, so the
    link carries only the address: a viewer password is typed there.
    """
    viewer = current_app.config.get('LIVE_VIEWER_URL') or ''
    try:
        parts = urlsplit(viewer)
    except ValueError:      # e.g. an unclosed IPv6 bracket
        return None
    if parts.scheme not in ('http', 'https'):
        return None
    # in the query, ahead of any fragment the configured URL carries
    live = 'live=' + quote('wss://%s:%d%s' % (host, port, path), safe='')
    query = parts.query + '&' + live if parts.query else live
    return urlunsplit(parts._replace(query=query))


def _resolve_port2():
    """Which entry this request is about. An admin may name any entry
    with ?port2=; an owner only ever gets their own."""
    port2 = current_owner()
    want = request.args.get('port2', type=int)
    if want is not None and want != port2:
        if not is_admin():
            abort(403)
        port2 = want
    return port2


@bp.route('/token', methods=['GET'])
@require_login
def token():
    """Mint a fresh viewer token.

    Tokens last a minute by design, but a player reconnects for as long
    as the page is open -- after a publisher restart, a network blip, or
    a laptop waking up. A page that minted one token at render would
    stop being able to reconnect after that minute, which presents as
    "it only works if I reload".
    """
    port2 = _resolve_port2()
    slot = request.args.get('slot', type=int)
    if slot is None or slot < 0 or slot >= keydb_lib.MAX_VIDEO_PORTS:
        abort(400)

    with tdb_readonly() as db:
        ke = keydb_lib.KeyEntry(port2)
        if not ke.fetch(db):
            abort(404)
        if not ke.video_enabled() or not ke.video_ports[slot]:
            abort(404)
        return jsonify({'token': videotoken.mint(ke.secret_key, port2, slot)})


@bp.route('/share', methods=['POST'])
@require_login
def share():
    """Create a public viewer link for one slot.

    The link is a signed, expiring URL: it needs no account and no
    stored state, so there is nothing to revoke -- it simply stops
    working. Rotating the entry's secret key ends every link at once.
    """
    port2 = _resolve_port2()
    slot = request.form.get('slot', type=int)
    hours = request.form.get('hours', type=int)
    if slot is None or slot < 0 or slot >= keydb_lib.MAX_VIDEO_PORTS:
        abort(400)
    if hours not in videotoken.SHARE_TTL_CHOICES_H:
        abort(400)

    with tdb_readonly() as db:
        ke = keydb_lib.KeyEntry(port2)
        if not ke.fetch(db):
            abort(404)
        if not ke.video_enabled() or not ke.video_ports[slot]:
            abort(404)
        token = videotoken.mint_share(ke.secret_key, port2, slot,
                                      hours * 3600)
    return jsonify({
        'url': url_for('watch.page', port2=port2, slot=slot, token=token,
                       _external=True),
        'hours': hours,
    })


@bp.route('/', methods=['GET'])
@require_login
def index():
    port2 = _resolve_port2()

    with tdb_readonly() as db:
        ke = keydb_lib.KeyEntry(port2)
        if not ke.fetch(db):
            abort(404)

        pubs = [c for c in connections.list_for_port2(port2)
                if c.role == conntdb_lib.CONN_ROLE_VIDEO_PUB]
        raw_slots = {c.stream_idx for c in pubs
                     if c.app_proto == conntdb_lib.CONN_APP_MATROSKA}
        video_slots = {c.stream_idx for c in pubs} - raw_slots
        slots = []
        host = _viewer_host()
        ports = dict(ke.active_video_ports())
        # The proxy combines a video slot and a raw thermal slot into one
        # two-track stream: offer the first of each that is publishing.
        mux = None
        video = min((s for s in video_slots if s in ports), default=None)
        raw = min((s for s in raw_slots if s in ports), default=None)
        if video is not None and raw is not None:
            url = _live_viewer_link(host, ports[video],
                                    '/mux/%d,%d' % (video + 1, raw + 1))
            if url:
                mux = {'url': url, 'video': video + 1, 'raw': raw + 1,
                       'needs_password': ke.video_viewer_pass_set()}
        for slot, port in ke.active_video_ports():
            slots.append({
                'slot': slot,
                'raw_thermal': slot in raw_slots,
                'live_url': (_live_viewer_link(host, port)
                             if slot in raw_slots else None),
                'number': slot + 1,
                'port': port,
                'opts': ke.slot_opt_names(slot),
                'token': videotoken.mint(ke.secret_key, port2, slot),
                'needs_password': ke.video_viewer_pass_set(),
            })

    return render_template(
        'video.html',
        entry=ke,
        port2=port2,
        slots=slots,
        mux=mux,
        host=host,
        enabled=ke.video_enabled(),
        # Carries ?port2= so an admin watching someone else's stream
        # keeps refreshing tokens for *that* entry, not their own.
        token_url=url_for('video.token', port2=port2),
        share_url=url_for('video.share', port2=port2),
        share_hours=videotoken.SHARE_TTL_CHOICES_H,
    )


# ---------------------------------------------------------------------
# Public viewing. No login: the signed share token in the URL is the
# credential, and it is only ever good for watching one slot.

watch_bp = Blueprint('watch', __name__, url_prefix='/watch')

# The proxy's video child is on this host; the port comes from the
# entry, never from the request.
HLS_UPSTREAM_HOST = '127.0.0.1'
HLS_UPSTREAM_TIMEOUT_S = 5
HLS_MAX_BODY = 32 * 1024 * 1024
MAX_PORT2 = 2 ** 31 - 1

# The video child appends the viewer token to segment URIs for clients
# that talk to it directly. Here every request carries its own, minted
# fresh, so leaving it in would give each playlist its own segment URLs
# and defeat caching.
_SEGMENT_TOKEN = re.compile(rb'(\.ts)\?t=[0-9.a-f]+')


@watch_bp.after_request
def _watch_headers(resp):
    # The token is in the URL, so keep it out of Referer and caches.
    resp.headers.setdefault('Cache-Control', 'no-store')
    resp.headers['Referrer-Policy'] = 'no-referrer'
    resp.headers['X-Robots-Tag'] = 'noindex'
    return resp


def _shared_entry(port2, slot, token):
    """The entry a share link points at, or an abort.

    Every failure other than expiry is the same 404, so a visitor cannot
    tell which part of a guessed link was wrong.
    """
    # port2 is a signed 32-bit key in the keydb; anything beyond that
    # cannot be an entry, and would make fetch() raise.
    if slot < 0 or slot >= keydb_lib.MAX_VIDEO_PORTS \
            or port2 > MAX_PORT2:
        abort(404)
    with tdb_readonly() as db:
        ke = keydb_lib.KeyEntry(port2)
        found = ke.fetch(db)
    if not found or not ke.video_enabled() or not ke.video_ports[slot]:
        abort(404)
    state = videotoken.check_share(ke.secret_key, port2, slot, token)
    if state == 'expired':
        abort(make_response(render_template('watch_expired.html'), 410))
    if state != 'ok':
        abort(404)
    return ke


@watch_bp.route('/<int:port2>/<int:slot>/<token>/')
def page(port2, slot, token):
    ke = _shared_entry(port2, slot, token)
    raw_thermal = any(
        c.stream_idx == slot and c.role == conntdb_lib.CONN_ROLE_VIDEO_PUB
        and c.app_proto == conntdb_lib.CONN_APP_MATROSKA
        for c in connections.list_for_port2(port2))
    base = url_for('watch.page', port2=port2, slot=slot, token=token)
    return render_template(
        'watch.html',
        entry=ke,
        number=slot + 1,
        port=ke.video_ports[slot],
        host=_viewer_host(),
        raw_thermal=raw_thermal,
        hls_url=base + 'index.m3u8',
        token_url=base + 'ws-token',
    )


@watch_bp.route('/<int:port2>/<int:slot>/<token>/ws-token')
def ws_token(port2, slot, token):
    """A 60 s viewer token for the player's WebSocket, minted from the
    share link for as long as the link is good."""
    ke = _shared_entry(port2, slot, token)
    # Carry the link's expiry into the token, so the viewer it admits is
    # dropped when the link lapses rather than watching on for as long
    # as the publisher streams.
    until = videotoken.share_expiry(token)
    return jsonify({'token': videotoken.mint(ke.secret_key, port2, slot,
                                             until=until)})


def _upstream(ke, port2, slot, path):
    """GET `path` from the video child. Returns (status, body)."""
    tok = videotoken.mint(ke.secret_key, port2, slot)
    conn = http.client.HTTPConnection(
        HLS_UPSTREAM_HOST, ke.video_ports[slot],
        timeout=HLS_UPSTREAM_TIMEOUT_S)
    try:
        conn.request('GET', '%s?t=%s' % (path, tok))
        resp = conn.getresponse()
        body = resp.read(HLS_MAX_BODY + 1)
        status = resp.status
        # read(n) returns what arrived if the child closes mid-response;
        # resp.length is the Content-Length not yet received. A cut
        # segment must not be served as a good, cacheable one.
        short = bool(resp.length)
    except (OSError, http.client.HTTPException):
        return 503, b''
    finally:
        conn.close()
    if len(body) > HLS_MAX_BODY:
        return 502, b''
    if short:
        return 503, b''
    return status, body


# Bystanders need no login, and each HLS request holds a web worker
# thread while it is fetched and then sent to a possibly slow client.
# They share the anonymous budget (see anon_limit) with public log
# playback, so a crowd cannot starve the login page and the admin UI.
HLS_MAX_CONCURRENT = anon_limit.MAX
_hls_slots = anon_limit.slots


def _hls_busy():
    resp = Response('Too many viewers right now; retrying shortly.\n',
                    status=503, mimetype='text/plain')
    resp.headers['Retry-After'] = '2'
    return resp


def _hls_limited(fn):
    """Run an HLS route under the concurrency cap. The slot is held until
    the response has been sent, not just until it is built."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if not _hls_slots.acquire(blocking=False):
            return _hls_busy()
        try:
            resp = fn(*args, **kwargs)
        except BaseException:
            _hls_slots.release()
            raise
        resp.call_on_close(_hls_slots.release)
        return resp
    return wrapper


def _is_ts(body):
    # segments are whole packets, so sync bytes repeat every 188
    return (len(body) >= 188 and len(body) % 188 == 0
            and body[:1] == b'\x47' and body[188:189] in (b'', b'\x47'))


def _is_playlist(body):
    return body.startswith(b'#EXTM3U')


def _hls_response(status, body, content_type, cache, check):
    # Owners choose their ports, so whatever answers there is only relayed
    # if it looks like what a video child serves.
    if status == 200 and not check(body):
        status = 502
    if status == 200:
        return Response(body, mimetype=content_type,
                        headers={'Cache-Control': cache})
    # Normalise: a player only needs to know whether to retry.
    code = 404 if status == 404 else 503
    return Response('Stream not available\n', status=code,
                    mimetype='text/plain')


# HLS is fetched through this app rather than straight from the video
# port: the video port speaks TLS only for WebSocket, so an https page
# could not load it, and a share link should be one origin.
@watch_bp.route('/<int:port2>/<int:slot>/<token>/index.m3u8')
@_hls_limited
def hls_playlist(port2, slot, token):
    ke = _shared_entry(port2, slot, token)
    status, body = _upstream(ke, port2, slot, '/v%d.m3u8' % (slot + 1))
    body = _SEGMENT_TOKEN.sub(rb'\1', body)
    return _hls_response(status, body, 'application/vnd.apple.mpegurl',
                         'no-cache', _is_playlist)


@watch_bp.route('/<int:port2>/<int:slot>/<token>/'
                'v<int:number>-<int:inc>-<int:seq>.ts')
@_hls_limited
def hls_segment(port2, slot, token, number, inc, seq):
    ke = _shared_entry(port2, slot, token)
    if number != slot + 1:
        abort(404)
    status, body = _upstream(ke, port2, slot,
                             '/v%d-%d-%d.ts' % (number, inc, seq))
    return _hls_response(status, body, 'video/mp2t', 'public, max-age=60',
                         _is_ts)
