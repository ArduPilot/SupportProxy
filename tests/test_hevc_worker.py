"""Software HEVC playback, under node: the worker's TS demux and the
shipped WASM decoding real HEVC MPEG-TS fixtures, and the share page's
mode transitions."""
import os
import shutil
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))


def _run(script):
    r = subprocess.run(['node', os.path.join(HERE, 'js', script)],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr
    # an early exit must not pass as success
    assert ' tests, 0 failed' in r.stdout, r.stdout + r.stderr


@pytest.mark.skipif(shutil.which('node') is None, reason='needs node')
def test_hevc_worker_decodes_fixture():
    _run('hevc_worker_test.cjs')


@pytest.mark.skipif(shutil.which('node') is None, reason='needs node')
def test_share_page_mode_transitions():
    _run('watch_controller_test.cjs')
