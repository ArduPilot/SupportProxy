"""Browser check of HEVC playback: a real proxy, a live ffmpeg publisher,
the webadmin, and headless Chrome with HEVC MSE refused, as on a browser
without an HEVC decoder.

Skipped unless node, Chrome, ffmpeg (libx264 + libx265) and playwright
are available. Point PLAYWRIGHT_MODULE at a playwright install if it is
not resolvable from here, and CHROME at the browser binary.
"""
import os
import shutil
import subprocess
import sys
import threading

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from test_video_child import PASSPHRASE, PORT_ENG, PORT_USER, VPORT  # noqa: E402
from test_video_view import session  # noqa: F401,E402

import keydb_lib  # noqa: E402

CHROME = os.environ.get('CHROME') or next(
    (p for p in map(shutil.which, ('google-chrome', 'google-chrome-stable',
                                   'chromium', 'chromium-browser')) if p), '')


def _has_encoders():
    try:
        out = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return 'libx265' in out and 'libx264' in out


def _playwright_ok():
    if shutil.which('node') is None:
        return False
    mod = os.environ.get('PLAYWRIGHT_MODULE', 'playwright')
    try:
        r = subprocess.run(['node', '-e', 'require(%r)' % mod],
                           capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


pytestmark = pytest.mark.skipif(
    not (CHROME and os.path.exists(CHROME) and _has_encoders() and _playwright_ok()),
    reason='needs Chrome, ffmpeg with libx264/libx265, node and playwright')


class Publisher:
    def __init__(self):
        self.proc = None

    def start(self, codec):
        self.stop()
        enc = (['-c:v', 'libx265', '-preset', 'ultrafast', '-tune', 'zerolatency',
                '-x265-params', 'keyint=25:repeat-headers=1:log-level=error']
               if codec == 'hevc' else
               ['-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency',
                '-g', '25'])
        self.proc = subprocess.Popen(
            ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-re', '-f', 'lavfi',
             '-i', 'testsrc2=size=640x360:rate=25'] + enc +
            ['-pix_fmt', 'yuv420p', '-f', 'mpegts',
             'udp://127.0.0.1:%d?pkt_size=1316' % VPORT],
            stdin=subprocess.DEVNULL)

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc.wait(timeout=10)
            self.proc = None


def test_hevc_plays_in_software_and_h264_natively(session):  # noqa: F811
    from werkzeug.serving import make_server
    from webadmin import create_app, videotoken

    s = session()
    keydb = str(s.workdir / 'keys.tdb')
    app = create_app({'KEYDB_PATH': keydb, 'SECRET_KEY': 'test',
                      'SESSION_COOKIE_SECURE': False, 'TESTING': True})
    server = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = 'http://127.0.0.1:%d' % server.server_port

    db = keydb_lib.open_db(keydb)
    ke = keydb_lib.KeyEntry(PORT_ENG)
    ke.fetch(db)
    db.close()
    share = '/watch/%d/0/%s/' % (PORT_ENG, videotoken.mint_share(
        ke.secret_key, PORT_ENG, 0, 3600))

    pub = Publisher()
    pub.start('hevc')
    node = subprocess.Popen(
        ['node', os.path.join(HERE, 'js', 'hevc_browser_test.cjs'),
         base, share, str(PORT_USER), PASSPHRASE],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env=dict(os.environ, CHROME=CHROME))
    out = []
    # a hung browser must not hang the suite
    watchdog = threading.Timer(300, node.kill)
    watchdog.start()
    try:
        for line in node.stdout:
            out.append(line)
            sys.stdout.write(line)
            if line.startswith('STAGE '):
                stage = line.split()[1]
                pub.start({'hevc': 'h264', 'h264': 'hevc', 'restart': 'hevc'}[stage])
                node.stdin.write('next\n')
                node.stdin.flush()
        node.wait(timeout=60)
    finally:
        watchdog.cancel()
        if node.poll() is None:
            node.kill()
        pub.stop()
        server.shutdown()
    text = ''.join(out)
    assert node.returncode == 0 and 'PASS' in text, text + s.proxy.log[-3000:]
