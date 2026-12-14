"""Keep one monitor process running for each flight that needs one.

Like the monitors it starts, this reads files only and uses no network.
"""
import os
import subprocess
import sys
import time

from . import config, store

POLL_S = 2.0
RESTART_S = 10.0
MAX_RESTART_S = 300.0
STABLE_S = 300.0
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def wants_monitor(st, flight):
    if flight['status'] != 'ended':
        return True
    # settings changed since its log was last read
    if config.replay_pending(flight):
        return True
    # after a flight: a splat asked for from the UI, or a clock offset
    # supplied for a job that was waiting for one
    orbits = st.orbits(flight['id'])
    if any(o['request'] for o in orbits):
        return True
    offsets = {o['key'] for o in orbits if o['offset_us'] is not None}
    for job in st.jobs(flight['id'], store.MONITOR_STATES):
        if job['cancel'] or job['state'] == store.WAITING_VIDEO or job['orbit'] in offsets:
            return True
    return False


def run(cfg, st):
    children = {}
    started = {}
    failures = {}
    retry_at = {}
    while True:
        for fid, proc in list(children.items()):
            if proc.poll() is not None:
                del children[fid]
                runtime = time.time() - started.get(fid, time.time())
                if proc.returncode == 0:
                    failures[fid] = 0
                    retry_at[fid] = started.get(fid, time.time()) + RESTART_S
                else:
                    failures[fid] = 1 if runtime >= STABLE_S \
                        else failures.get(fid, 0) + 1
                    exponent = min(5, max(0, failures[fid] - 1))
                    delay = min(MAX_RESTART_S, RESTART_S * 2 ** exponent)
                    retry_at[fid] = time.time() + delay
        for flight in st.flights():
            fid = flight['id']
            if fid in children or not wants_monitor(st, flight):
                continue
            if time.time() < retry_at.get(fid, 0):
                continue
            started[fid] = time.time()
            children[fid] = subprocess.Popen(
                [sys.executable, '-m', 'flightreport.monitor', fid],
                stdin=subprocess.DEVNULL, cwd=cfg.base,
                env=dict(os.environ, FLIGHTREPORT_BASE=cfg.base,
                         PYTHONPATH=os.pathsep.join(
                             p for p in (REPO, os.environ.get('PYTHONPATH')) if p)))
        time.sleep(POLL_S)


def main():
    cfg = config.Config()
    run(cfg, store.Store(cfg.db_path))


if __name__ == '__main__':
    main()
