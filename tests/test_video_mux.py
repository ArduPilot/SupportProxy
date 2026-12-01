"""The combined Matroska stream: an MPEG-TS slot and a raw thermal slot as two tracks.

The RGB slot is fed by a real encoder, because the proxy hands it to ffmpeg to
remux. The thermal slot is fed synthetic Clusters whose bytes can be compared.
"""
import os
import re
import shutil
import signal
import socket
import subprocess
import time
from urllib.parse import quote

import pytest

import keydb_lib
from test_video_child import Proxy, PORT_ENG, PORT_USER, PASSPHRASE, VPORT, VPORT2, _W
from test_video_view import http_get, ws_connect, mint_token

VPORT3 = 18204 + _W * 8
PUBLISH = 'thermal-publish'

pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(shutil.which('ffmpeg') is None,
                                 reason='the combined stream needs ffmpeg')]


def element(eid, payload):
    width = max(1, (eid.bit_length() + 7) // 8)
    n = next(n for n in range(1, 9) if len(payload) < (1 << (7 * n)) - 1)
    return eid.to_bytes(width, 'big') + ((1 << (7 * n)) | len(payload)).to_bytes(n, 'big') + payload


def uint(eid, value):
    return element(eid, value.to_bytes(max(1, (value.bit_length() + 7) // 8), 'big'))


SEGMENT = bytes.fromhex('1853806701ffffffffffffff')


def thermal_head(name=b'apcg.thermal.v1 JSON', uid=77, number=1, reordered=False):
    width = uint(0xB0, 640)
    height = uint(0xBA, 512)
    mapping = element(0x41E4, element(0x41A4, name) + uint(0x41E7, 0x41504347))
    if reordered:
        video = element(0xE0, height + element(0xB0, (640).to_bytes(4, 'big')))
        fields = mapping + video
    else:
        fields = element(0xE0, width + height) + mapping
    entry = (uint(0xD7, number) + uint(0x73C5, uid) + uint(0x83, 1) +
             element(0x86, b'V_FFV1') + fields)
    return (element(0x1A45DFA3, element(0x4282, b'matroska')) + SEGMENT +
            element(0x1549A966, uint(0x2AD7B1, 1000000)) +
            element(0x1654AE6B, element(0xAE, entry)))


def thermal_group(i, number=1):
    block = bytes([0x80 | number]) + b'\x00\x00\x00' + b'frame%06d' % i + bytes([i % 251]) * 600
    additions = element(0x75A1, element(0xA6, uint(0xEE, 2) +
                                        element(0xA5, b'{"frame_id":%d}' % i)))
    return element(0xA0, element(0xA1, block) + additions)


def thermal_cluster(i, ms, number=1):
    return element(0x1F43B675, uint(0xE7, ms) + thermal_group(i, number))


class Thermal:
    """Publishes thermal Clusters on slot 2 at about 10 a second."""

    def __init__(self, head=None, port=VPORT2, path='/v2.mkv', number=1):
        self.number = number
        self.head = head or thermal_head(number=number)
        self.groups = []
        self.sock = socket.create_connection(('127.0.0.1', port), timeout=4)
        self.sock.sendall(('PUT %s?pw=%s HTTP/1.1\r\nHost: localhost\r\n'
                           'Content-Type: video/x-matroska\r\nTransfer-Encoding: chunked\r\n'
                           'Expect: 100-continue\r\n\r\n' % (path, quote(PUBLISH))).encode())
        response = b''
        while b'\r\n\r\n' not in response:
            part = self.sock.recv(1024)
            assert part, response
            response += part
        assert b'100 Continue' in response, response
        self._send(self.head)
        self.count = 0

    def _send(self, data):
        self.sock.sendall(('%x\r\n' % len(data)).encode() + data + b'\r\n')

    def run(self, seconds, first=None):
        start = time.time()
        while time.time() - start < seconds:
            i = self.count if first is None else first + self.count
            self.groups.append(thermal_group(i, self.number))
            self._send(thermal_cluster(i, 1000 + self.count * 100, self.number))
            self.count += 1
            time.sleep(0.1)

    def close(self):
        self.sock.close()


def rgb_publisher(port=VPORT, bframes=0, lookahead=False):
    """A live H.264 encoder sending MPEG-TS over UDP."""
    # zerolatency would turn B-pictures off again. Without it (lookahead) the
    # remuxer's short probe guesses a frame duration that varies between starts.
    tune = [] if bframes or lookahead else ['-tune', 'zerolatency']
    return subprocess.Popen([
        'ffmpeg', '-hide_banner', '-loglevel', 'error', '-re',
        # noise, so that no two compressed pictures are the same
        '-f', 'lavfi', '-i', 'testsrc=size=320x240:rate=15,noise=alls=12:allf=t',
        '-c:v', 'libx264', '-preset', 'ultrafast', *tune,
        '-bf', str(bframes), '-g', '15', '-pix_fmt', 'yuv420p',
        '-f', 'mpegts', 'udp://127.0.0.1:%d?pkt_size=1316' % port,
    ])


def stop(proc):
    proc.kill()
    proc.wait(timeout=5)


def workdir(tmp_path, viewer_pass=None, cert=None):
    p = tmp_path / 'work'
    p.mkdir()
    db = keydb_lib.init_db(str(p / 'keys.tdb'))
    db.transaction_start()
    keydb_lib.add_entry(db, PORT_USER, PORT_ENG, 'vid', PASSPHRASE)
    keydb_lib.set_flag(db, PORT_ENG, 'video')
    keydb_lib.set_video_ports(db, PORT_ENG, [VPORT, VPORT2, VPORT3])
    keydb_lib.set_video_slot_flag(db, PORT_ENG, 0, 'open_publish')
    keydb_lib.set_video_publish_pass(db, PORT_ENG, PUBLISH)
    if viewer_pass:
        keydb_lib.set_video_viewer_pass(db, PORT_ENG, viewer_pass)
    db.transaction_prepare_commit()
    db.transaction_commit()
    db.close()
    if cert:
        cert(p)
    return p


class Reader:
    """Binary payload of a WebSocket; a frame split across reads is kept for the next."""

    def __init__(self, sock, initial=b''):
        self.sock = sock
        self.buf = bytearray(initial)
        self.closed = False

    def read(self, seconds):
        out = bytearray()
        deadline = time.time() + seconds
        self.sock.settimeout(0.2)
        while time.time() < deadline and not self.closed:
            try:
                part = self.sock.recv(65536)
                if not part:
                    self.closed = True
                self.buf += part
            except socket.timeout:
                pass
            except OSError:
                self.closed = True
            while len(self.buf) >= 2:
                size, at = self.buf[1] & 0x7F, 2
                if size == 126:
                    if len(self.buf) < 4:
                        break
                    size, at = int.from_bytes(self.buf[2:4], 'big'), 4
                elif size == 127:
                    if len(self.buf) < 10:
                        break
                    size, at = int.from_bytes(self.buf[2:10], 'big'), 10
                if len(self.buf) < at + size:
                    break
                if self.buf[0] & 0x0F == 0x2:
                    out += self.buf[at:at + size]
                elif self.buf[0] & 0x0F == 0x8:
                    self.closed = True
                del self.buf[:at + size]
        return bytes(out)


def vint_width(first):
    assert first, 'zero lead byte in an EBML ID or size'
    width = 1
    while not first & (0x80 >> (width - 1)):
        width += 1
    return width


class Parsed:
    """The combined stream as a viewer received it."""

    def __init__(self, data):
        self.data = data
        self.uid = None
        self.tracks = {}            # number -> codec id
        self.clusters = []          # (timestamp, track, key, element bytes, payload)
        at = 0
        at = self._expect(at, 0x1A45DFA3)
        assert data[at:at + 12] == SEGMENT
        at += 12
        info, at = self._take(at, 0x1549A966)
        for eid, body, _ in self._children(info):
            if eid == 0x73A4:
                self.uid = body
            if eid == 0x2AD7B1:
                assert int.from_bytes(body, 'big') == 1000000
        tracks, at = self._take(at, 0x1654AE6B)
        for eid, body, whole in self._children(tracks):
            assert eid == 0xAE
            fields = {e: b for e, b, _ in self._children(body)}
            self.tracks[int.from_bytes(fields[0xD7], 'big')] = fields[0x86]
            if fields[0x86] == b'V_FFV1':
                self.thermal_entry = whole
        self.head_size = at
        while True:
            head = self._head(at)
            if head is None:
                break
            eid, size, start = head
            if start + size > len(data):
                break       # the last Cluster was cut by the end of the read
            assert eid == 0x1F43B675, hex(eid)
            children = list(self._children(data[start:start + size]))
            assert [c[0] for c in children][0] == 0xE7
            assert len(children) == 2, [hex(c[0]) for c in children]
            ts = int.from_bytes(children[0][1], 'big')
            beid, body, whole = children[1]
            if beid == 0xA3:
                assert body[1:3] == b'\0\0'
                self.clusters.append((ts, body[0] & 0x7f, bool(body[3] & 0x80), whole, body[4:]))
            else:
                assert beid == 0xA0
                block = next(b for e, b, _ in self._children(body) if e == 0xA1)
                self.clusters.append((ts, block[0] & 0x7f, True, whole, block[4:]))
            at = start + size

    def _head(self, at):
        data = self.data
        if at >= len(data):
            return None
        width = vint_width(data[at])
        if at + width >= len(data):
            return None
        eid = int.from_bytes(data[at:at + width], 'big')
        n = vint_width(data[at + width])
        if at + width + n > len(data):
            return None
        size = int.from_bytes(data[at + width:at + width + n], 'big') & ((1 << (7 * n)) - 1)
        return eid, size, at + width + n

    def _take(self, at, want):
        eid, size, start = self._head(at)
        assert eid == want, hex(eid)
        return self.data[start:start + size], start + size

    def _expect(self, at, want):
        return self._take(at, want)[1]

    @staticmethod
    def _children(body):
        at = 0
        while at < len(body):
            width = vint_width(body[at])
            eid = int.from_bytes(body[at:at + width], 'big')
            n = vint_width(body[at + width])
            size = int.from_bytes(body[at + width:at + width + n], 'big') & ((1 << (7 * n)) - 1)
            start = at + width + n
            assert start + size <= len(body)
            yield eid, body[start:start + size], body[at:start + size]
            at = start + size

    def number(self, codec):
        return next(n for n, c in self.tracks.items() if c == codec)

    def of(self, number):
        return [c for c in self.clusters if c[1] == number]


@pytest.fixture
def running(tmp_path):
    made = {}

    def start(**kw):
        wd = workdir(tmp_path, **kw)
        proxy = Proxy(wd)
        # registered first, so that it is stopped whatever follows
        made.update(proxy=proxy, wd=wd, procs=[], socks=[])
        assert proxy.wait_for('video slot 2 listening'), proxy.log
        return made

    yield start
    for p in made.get('procs', []):
        if p.poll() is None:
            stop(p)
    for s in made.get('socks', []):
        s.close()
    if 'proxy' in made:
        made['proxy'].stop()


def both(env, thermal_seconds=0.5, **kw):
    """Start both publishers and wait for the RGB slot to be joinable."""
    rgb = rgb_publisher(**kw)
    env['procs'].append(rgb)
    thermal = Thermal()
    env['socks'].append(thermal.sock)
    thermal.run(thermal_seconds)
    assert env['proxy'].wait_for(r'slot 0 stats.*join=ready', timeout=25), env['proxy'].log
    return rgb, thermal


def view(env, thermal, seconds, target='/mux/1,2', port=VPORT):
    """Watch the combined stream while the thermal publisher keeps sending."""
    ws, head, rest = ws_connect(port, target)
    env['socks'].append(ws)
    assert b'101' in head, head
    reader = Reader(ws, rest)
    return reader, watch(reader, thermal, seconds)


def watch(reader, thermal, seconds, until=None):
    """More of the stream; stops early once until() is true."""
    payload = b''
    end = time.time() + seconds
    while time.time() < end and not (until and until()):
        if thermal is not None:
            thermal.run(0.3)
        payload += reader.read(0.3)
    return payload


def check_stream(parsed):
    stamps = [c[0] for c in parsed.clusters]
    assert all(b > a for a, b in zip(stamps, stamps[1:])), 'timestamps must strictly increase'
    assert sorted(parsed.tracks.values()) == [b'V_FFV1', b'V_MPEG4/ISO/AVC']
    assert parsed.uid and len(parsed.uid) == 16


def test_selftest():
    from test_video_child import SUPPORTPROXY_BIN
    r = subprocess.run([SUPPORTPROXY_BIN, '--selftest-video'], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
    assert 'videomux selftest passed' in r.stdout


def test_two_tracks_with_thermal_bytes_unchanged(running, tmp_path):
    env = running()
    rgb, thermal = both(env)
    ws, payload = view(env, thermal, 6)
    parsed = Parsed(payload)
    check_stream(parsed)
    rgb_frames = parsed.of(parsed.number(b'V_MPEG4/ISO/AVC'))
    thermal_frames = parsed.of(parsed.number(b'V_FFV1'))
    assert len(rgb_frames) > 30 and len(thermal_frames) > 20
    assert rgb_frames[0][2], 'RGB must start at a keyframe'
    assert any(not f[2] for f in rgb_frames)
    # the publisher's track entry and every BlockGroup, additions included
    assert parsed.thermal_entry in thermal.head
    sent = set(thermal.groups)
    assert all(f[3] in sent for f in thermal_frames)
    # the frames are consecutive: none lost between publisher and viewer
    order = [thermal.groups.index(f[3]) for f in thermal_frames]
    assert order == list(range(order[0], order[0] + len(order)))

    out = tmp_path / 'combined.mkv'
    out.write_bytes(payload)
    probe = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_name',
                            '-of', 'csv=p=0', str(out)], capture_output=True, text=True)
    assert sorted(probe.stdout.split()) == ['ffv1', 'h264'], probe.stdout + probe.stderr

    # a second viewer joins the same run of the mux at a keyframe
    ws2, payload2 = view(env, thermal, 3)
    again = Parsed(payload2)
    check_stream(again)
    assert again.uid == parsed.uid
    assert again.of(again.number(b'V_MPEG4/ISO/AVC'))[0][2]
    assert 'video mux remuxer pid' in env['proxy'].log
    assert env['proxy'].log.count('video mux remuxer pid') == 1


def test_slot_viewers_still_get_their_own_bytes(running):
    env = running()
    rgb, thermal = both(env)
    ws, _ = view(env, thermal, 2)
    mkv, head, body = http_get(VPORT2, '/v2.mkv')
    env['socks'].append(mkv)
    assert b'video/x-matroska' in head
    thermal.run(1.0)
    mkv.settimeout(1.0)
    try:
        while len(body) < len(thermal.head) + 3000:
            part = mkv.recv(65536)
            assert part, 'the slot viewer was closed'
            body += part
    except socket.timeout:
        pass
    assert body.startswith(thermal.head)
    assert body[len(thermal.head):len(thermal.head) + 4] == bytes.fromhex('1f43b675')
    ts, head, body = http_get(VPORT, '/v1.ts')
    env['socks'].append(ts)
    assert b'video/mp2t' in head
    while len(body) < 188 * 4:
        part = ts.recv(65536)
        assert part, 'the slot viewer was closed'
        body += part
    assert body[0] == 0x47 and body[188] == 0x47


def test_refusals(running):
    env = running()
    for target in ('/mux/1,1', '/mux/2,1', '/mux/1,9', '/mux/1,4', '/mux/1,0', '/mux/', '/mux/1'):
        s, head, _ = http_get(VPORT, target)
        s.close()
        assert b' 404 ' in head, (target, head)
        # nor does a WebSocket get the slot's own stream under a bad pair
        ws, head, _ = ws_connect(VPORT, target)
        ws.close()
        assert b' 404 ' in head, (target, head)
    # nothing publishing: an HTTP viewer is told after a wait, a WebSocket viewer waits
    started = time.time()
    s, head, _ = http_get(VPORT, '/mux/1,2', timeout=12)
    s.close()
    assert b' 503 ' in head
    assert time.time() - started > 3
    ws, head, _ = ws_connect(VPORT, '/mux/1,2')
    env['socks'].append(ws)
    assert b'101' in head
    # while it has a viewer, the pair in use is the only one offered
    s, head, _ = http_get(VPORT, '/mux/1,3')
    s.close()
    assert b' 409 ' in head
    ws3, head, _ = ws_connect(VPORT, '/mux/1,3')
    ws3.close()
    assert b' 409 ' in head
    # once nobody is watching it, another pair may take its place
    ws.close()
    time.sleep(1.5)
    ws3, head, _ = ws_connect(VPORT, '/mux/1,3')
    env['socks'].append(ws3)
    assert b'101' in head, head


@pytest.mark.parametrize('publisher', ['rgb', 'thermal'])
def test_waiting_pair_released_when_publisher_has_wrong_format(running, publisher):
    env = running()
    ws, head, rest = ws_connect(VPORT2, '/mux/2,1')
    env['socks'].append(ws)
    assert b'101' in head
    if publisher == 'rgb':
        env['procs'].append(rgb_publisher())
    else:
        thermal = Thermal()
        env['socks'].append(thermal.sock)
    reader = Reader(ws, rest)
    reader.read(6)
    assert reader.closed
    ws, head, _ = ws_connect(VPORT, '/mux/1,2')
    env['socks'].append(ws)
    assert b'101' in head, head


def test_pair_the_wrong_way_round_is_refused(running):
    env = running()
    rgb, thermal = both(env)
    # slot 2 is the raw thermal publisher, slot 1 the MPEG-TS one
    s, head, _ = http_get(VPORT2, '/mux/2,1')
    s.close()
    assert b' 404 ' in head, head
    # and a request that is refused does not hold a mux open
    s, head, _ = http_get(VPORT, '/mux/1,2', headers='X: y\r\n')
    s.close()
    assert 'video mux of slots 1 and 0' not in env['proxy'].log


def test_first_http_viewer_starts_the_stream(running):
    env = running()
    rgb, thermal = both(env, thermal_seconds=0)
    # Complete Tracks suffice even if the first thermal Cluster has yet to arrive.
    s, head, body = http_get(VPORT, '/mux/1,2', timeout=12)
    env['socks'].append(s)
    assert b' 200 ' in head and b'video/x-matroska' in head, head
    s.settimeout(0.3)
    end = time.time() + 4
    while time.time() < end:
        thermal.run(0.2)
        try:
            part = s.recv(65536)
            assert part, 'the combined viewer was closed'
            body += part
        except socket.timeout:
            pass
    parsed = Parsed(body)
    check_stream(parsed)
    assert parsed.of(parsed.number(b'V_MPEG4/ISO/AVC'))


def test_password_not_token(running):
    env = running(viewer_pass='look')
    rgb, thermal = both(env)
    s, head, _ = http_get(VPORT, '/mux/1,2')
    s.close()
    assert b' 401 ' in head
    token = mint_token(env['wd'], PORT_ENG, 0)
    s, head, _ = http_get(VPORT, '/v1.ts?t=' + token)
    s.close()
    assert b' 200 ' in head, 'the token is good for its own slot'
    for target in ('/mux/1,2?t=' + token, '/mux/1,2?pw=wrong'):
        ws, head, _ = ws_connect(VPORT, target)
        ws.close()
        assert b' 401 ' in head, (target, head)
        s, head, _ = http_get(VPORT, target)
        s.close()
        assert b' 401 ' in head, (target, head)
    reader, payload = view(env, thermal, 3, target='/mux/1,2?pw=look')
    check_stream(Parsed(payload))
    # and over plain HTTP, now that the stream is running
    s, head, body = http_get(VPORT, '/mux/1,2?pw=look')
    env['socks'].append(s)
    assert b' 200 ' in head and b'video/x-matroska' in head
    s.settimeout(0.3)
    end = time.time() + 3
    while time.time() < end:
        thermal.run(0.2)
        try:
            part = s.recv(65536)
            assert part, 'the combined viewer was closed'
            body += part
        except socket.timeout:
            pass
    check_stream(Parsed(body))


def test_tls_websocket_password_not_token(running):
    from test_video_view import _make_cert, wss_connect, closed_within
    env = running(viewer_pass='look', cert=_make_cert)
    rgb, thermal = both(env)
    token = mint_token(env['wd'], PORT_ENG, 0)
    # the request is inside the encryption: a refusal is a close after the upgrade
    for target in ('/mux/1,2?t=' + token, '/mux/1,2'):
        ws, head, _ = wss_connect(VPORT, target)
        assert closed_within(ws, 5), target
        ws.close()
    ws, head, rest = wss_connect(VPORT, '/mux/1,2?pw=look')
    assert b'101' in head, head
    env['socks'].append(ws)
    reader = Reader(ws, rest)
    payload = watch(reader, thermal, 4)
    check_stream(Parsed(payload))


def test_thermal_restart_same_and_changed(running):
    env = running()
    rgb, thermal = both(env)
    reader, payload = view(env, thermal, 3)
    before = Parsed(payload)
    thermal.close()
    time.sleep(0.5)
    # The new publisher uses the number assigned to RGB in the combined stream.
    second = Thermal(head=thermal_head(uid=91, number=2, reordered=True), number=2)
    env['socks'].append(second.sock)
    second.count = 5000
    more = watch(reader, second, 3)
    after = Parsed(payload + more)
    check_stream(after)
    number = after.number(b'V_FFV1')
    expected = {thermal_group(i, number) for i in range(5000, second.count)}
    assert any(f[3] in expected for f in after.of(number))
    assert len(after.clusters) > len(before.clusters)
    # a different track: the stream ends, and the next viewer gets a new one
    second.close()
    time.sleep(0.5)
    third = Thermal(head=thermal_head(name=b'another mapping'))
    env['socks'].append(third.sock)
    third.run(1.0)
    assert env['proxy'].wait_for('stream format changed', timeout=8), env['proxy'].log
    reader.read(2.0)
    assert reader.closed
    reader2, payload2 = view(env, third, 4)
    fresh = Parsed(payload2)
    check_stream(fresh)
    assert fresh.uid != before.uid
    assert b'another mapping' in fresh.thermal_entry


def test_unsupported_first_thermal_releases_waiting_viewer(running):
    env = running()
    ws, head, rest = ws_connect(VPORT, '/mux/1,2')
    env['socks'].append(ws)
    assert b'101' in head
    wrong = Thermal(head=thermal_head().replace(b'V_FFV1', b'V_XFV1'))
    env['socks'].append(wrong.sock)
    reader = Reader(ws, rest)
    reader.read(8)
    assert reader.closed
    ws, head, _ = ws_connect(VPORT, '/mux/1,3')
    env['socks'].append(ws)
    assert b'101' in head, head


def test_unsupported_thermal_replacement_ends_the_stream(running):
    env = running()
    rgb, thermal = both(env)
    reader, payload = view(env, thermal, 2)
    thermal.close()
    time.sleep(0.5)
    wrong = Thermal(head=thermal_head().replace(b'V_FFV1', b'V_XFV1'))
    env['socks'].append(wrong.sock)
    wrong.run(1.0)
    assert env['proxy'].wait_for('stream format changed', timeout=8), env['proxy'].log
    reader.read(2.0)
    assert reader.closed


@pytest.mark.parametrize('lookahead', [False, True])
def test_remuxer_killed_recovers_without_repeats(running, lookahead):
    env = running()
    rgb, thermal = both(env, lookahead=lookahead)
    reader, payload = view(env, thermal, 3)
    pid = int(re.search(r'video mux remuxer pid (\d+)', env['proxy'].log).group(1))
    os.kill(pid, signal.SIGKILL)
    log = env['proxy']
    more = watch(reader, thermal, 30, until=lambda: log.log.count('video mux remuxer pid') == 2)
    assert log.log.count('video mux remuxer pid') == 2, log.log
    more += watch(reader, thermal, 4)
    assert not reader.closed, 'the same stream is the same format'
    assert 'stream format changed' not in log.log
    parsed = Parsed(payload + more)
    check_stream(parsed)
    frames = parsed.of(parsed.number(b'V_MPEG4/ISO/AVC'))
    # the encoder never makes the same picture twice, so a repeat is a replay
    pictures = [f[4] for f in frames]
    seen, repeats = {}, []
    for i, picture in enumerate(pictures):
        if picture in seen:
            repeats.append((seen[picture], i, len(picture), frames[i][2]))
        seen.setdefault(picture, i)
    assert not repeats, repeats[:12]
    stamps = [f[0] for f in frames]
    gap = max(range(1, len(stamps)), key=lambda i: stamps[i] - stamps[i - 1])
    assert stamps[gap] - stamps[gap - 1] > 500, 'the kill left a gap'
    assert frames[gap][2], 'RGB resumes at a keyframe'
    assert len(frames) - gap > 15
    # thermal carried on through the gap
    thermal_stamps = [f[0] for f in parsed.of(parsed.number(b'V_FFV1'))]
    assert any(stamps[gap - 1] < t < stamps[gap] for t in thermal_stamps)


def test_rgb_restart_keeps_the_viewer(running):
    env = running()
    rgb, thermal = both(env)
    reader, payload = view(env, thermal, 3)
    stop(rgb)
    log = env['proxy']
    more = watch(reader, thermal, 40, until=lambda: 'slot 0 publisher idle' in log.log)
    assert 'slot 0 publisher idle' in log.log, log.log
    env['procs'].append(rgb_publisher())
    more += watch(reader, thermal, 40, until=lambda: log.log.count('video mux remuxer pid') == 2)
    more += watch(reader, thermal, 5)
    assert not reader.closed
    parsed = Parsed(payload + more)
    check_stream(parsed)
    frames = parsed.of(parsed.number(b'V_MPEG4/ISO/AVC'))
    stamps = [f[0] for f in frames]
    gap = max(range(1, len(stamps)), key=lambda i: stamps[i] - stamps[i - 1])
    assert stamps[gap] - stamps[gap - 1] > 5000
    assert frames[gap][2]
    assert len(frames) - gap > 30, 'RGB came back on the same stream'


def test_rgb_replaced_before_the_idle_tick(running):
    """A new publisher inside the idle window restarts the ring's offsets."""
    env = running()
    rgb, thermal = both(env)
    reader, payload = view(env, thermal, 4)
    log = env['proxy']
    # Stop just after a tick. The publisher is released by the first tick more than
    # 10 s after its last bytes, which is then the one 15 s on: at 12 s it is past
    # its idle time and not yet released.
    ticks = log.log.count('slot 0 stats')
    more = watch(reader, thermal, 10, until=lambda: log.log.count('slot 0 stats') > ticks)
    stop(rgb)
    more += watch(reader, thermal, 12)
    assert 'slot 0 publisher idle' not in log.log, 'the old publisher was already released'
    env['procs'].append(rgb_publisher())
    more += watch(reader, thermal, 40, until=lambda: log.log.count('video mux remuxer pid') == 2)
    more += watch(reader, thermal, 5)
    assert 'slot 0 publisher idle' not in log.log
    parsed = Parsed(payload + more)
    check_stream(parsed)
    frames = parsed.of(parsed.number(b'V_MPEG4/ISO/AVC'))
    stamps = [f[0] for f in frames]
    gap = max(range(1, len(stamps)), key=lambda i: stamps[i] - stamps[i - 1])
    assert frames[gap][2]
    assert len(frames) - gap > 30, 'RGB came back after the replacement'


def test_thermal_slot_taken_by_a_video_publisher_ends_the_stream(running):
    env = running()
    rgb, thermal = both(env)
    reader, payload = view(env, thermal, 2)
    thermal.close()
    time.sleep(0.5)
    # slot 2 only admits a publisher with the password, which RTSP can carry
    wrong = subprocess.Popen([
        'ffmpeg', '-hide_banner', '-loglevel', 'error', '-re',
        '-f', 'lavfi', '-i', 'testsrc=size=160x120:rate=10',
        '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '10', '-pix_fmt', 'yuv420p',
        '-f', 'rtsp', '-rtsp_transport', 'tcp',
        'rtsp://127.0.0.1:%d/v2?pw=%s' % (VPORT2, quote(PUBLISH)),
    ])
    env['procs'].append(wrong)
    assert env['proxy'].wait_for('stream format changed', timeout=20), env['proxy'].log
    reader.read(2.0)
    assert reader.closed


def test_b_pictures_refused(running):
    env = running()
    env['procs'].append(rgb_publisher(bframes=2))
    thermal = Thermal()
    env['socks'].append(thermal.sock)
    thermal.run(0.5)
    assert env['proxy'].wait_for(r'slot 0 stats.*join=ready', timeout=25), env['proxy'].log
    reader, payload = view(env, thermal, 5)
    assert env['proxy'].wait_for('has B-pictures', timeout=5), env['proxy'].log
    parsed = Parsed(payload)
    check_stream(parsed)
    assert parsed.of(parsed.number(b'V_FFV1'))
