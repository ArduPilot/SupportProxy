#!/usr/bin/env python3
"""Splat job agent for a GPU server.

Installed as the forced command of the flight report service's ssh key,
so that key can do nothing here but these requests:

    health
    submit JOB LAT LON SIZE SHA256      (the thermal recording on stdin)
    status JOB
    fetch JOB splat.spz|meta.json|calibration.json|log.txt   (the file on stdout)
    cancel JOB
    clean JOB

Every reply except fetch is one JSON object. The pipeline and all of its
options are fixed here; a request supplies only a job name, the target
position and the recording. Standard library only.
"""
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse

JOB_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$')
SHA_RE = re.compile(r'^[0-9a-f]{64}$')
NUM_RE = re.compile(r'^-?\d{1,3}(\.\d{1,9})?$')
RESULT_FILES = ('splat.spz', 'meta.json')
# the camera's trim, fitted from the orbit; made only when it can be
TRIM_FILE = 'calibration.json'
MODEL_RE = re.compile(r'^[A-Za-z0-9 ._-]{1,40}$')
LOG_FILE = 'log.txt'
KEEP_LOGS = 200
# Longer than the runner's fetch retries, including their SSH timeouts.
FINISHED_KEEP_S = 24 * 3600

DEFAULTS = {
    # tools/GaussianSplat of an AP_CameraGimbal checkout, and its python
    'splat_dir': '~/AP_CameraGimbal/tools/GaussianSplat',
    'python': '',
    'jobs_dir': '~/flightreport-jobs',
    # one job at a time per slot; "gpu" is its CUDA_VISIBLE_DEVICES
    'slots': [{'gpu': '0'}],
    'max_upload_mb': 4096,
    'min_free_mb': 15000,
    'timeout_s': 2700,
    # keep every Nth frame, and the prior mapper's rounds: bundle
    # adjustment time grows quickly with both
    'frame_step': 2,
    'sfm_thresholds': '16,4',
    # more arguments for sfm.py and train.py, e.g. "--max-features 2048 --ba-iterations 15"
    # and "--iterations 15000"
    'sfm_args': '',
    'train_args': '',
    # CAMERA-MODEL.json files here are applied to the poses before sfm, which
    # lets one round ("sfm_thresholds": "8") do
    'calibration_dir': '~/flightreport-calibration',
    # level the camera's temperature drift, for frames within this of typical (C); 0: off
    'level_c': 40,
    # directories to add to PATH for the tools (e.g. where node is)
    'path': [],
}

CONFIG_PATH = os.environ.get('FLIGHTREPORT_AGENT_CONFIG',
                             os.path.expanduser('~/flightreport-agent.json'))


def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH) as f:
            cfg.update(json.load(f))
    for k in ('splat_dir', 'jobs_dir', 'python', 'calibration_dir'):
        cfg[k] = os.path.expanduser(cfg[k])
    if not cfg['python']:
        cfg['python'] = os.path.join(cfg['splat_dir'], '.venv', 'bin', 'python')
    return cfg


def reply(obj):
    sys.stdout.write(json.dumps(obj) + '\n')
    sys.stdout.flush()


def fail(msg):
    reply({'error': msg})
    sys.exit(1)


def free_mb(path):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize // (1024 * 1024)


def job_dir(cfg, job):
    if job == 'logs' or not JOB_RE.fullmatch(job):
        fail('bad job name')
    return os.path.join(cfg['jobs_dir'], job)


def read_status(jdir):
    try:
        with open(os.path.join(jdir, 'status.json')) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_status(jdir, status):
    status['updated'] = time.time()
    tmp = os.path.join(jdir, 'status.json.tmp')
    with open(tmp, 'w') as f:
        json.dump(status, f)
    os.rename(tmp, os.path.join(jdir, 'status.json'))


def log_tail(jdir, n=4000):
    try:
        with open(os.path.join(jdir, 'log.txt'), 'rb') as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - n))
            return f.read().decode('utf-8', 'replace')
    except OSError:
        return ''


def take_slot(cfg):
    """Lock a free slot: (index, open lock file) or (None, None)"""
    sdir = os.path.join(cfg['jobs_dir'], '.slots')
    os.makedirs(sdir, mode=0o700, exist_ok=True)
    for attempt in range(2):
        for i in range(len(cfg['slots'])):
            f = open(os.path.join(sdir, '%u.lock' % i), 'a+')
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return i, f
            except OSError:
                f.close()
        if attempt == 0:
            time.sleep(0.01)
    return None, None


def slots_free(cfg):
    n = 0
    sdir = os.path.join(cfg['jobs_dir'], '.slots')
    os.makedirs(sdir, mode=0o700, exist_ok=True)
    for i in range(len(cfg['slots'])):
        with open(os.path.join(sdir, '%u.lock' % i), 'a+') as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                n += 1
            except OSError:
                pass
    return n


def cmd_health(cfg, args):
    os.makedirs(cfg['jobs_dir'], mode=0o700, exist_ok=True)
    reply({'ok': True,
           'slots': len(cfg['slots']),
           'slots_free': slots_free(cfg),
           'free_mb': free_mb(cfg['jobs_dir']),
           'ready': os.path.exists(cfg['python']) and
           os.path.exists(os.path.join(cfg['splat_dir'], 'extract_frames.py'))})


def prune_finished(cfg, keep):
    """Remove old finished jobs left by a lost clean request."""
    now = time.time()
    try:
        names = os.listdir(cfg['jobs_dir'])
    except OSError:
        return
    for name in names:
        if name == keep or not JOB_RE.fullmatch(name):
            continue
        jdir = os.path.join(cfg['jobs_dir'], name)
        status = read_status(jdir)
        if status is None or status.get('state') not in ('done', 'failed', 'cancelled') \
                or now - status.get('finished', now) < FINISHED_KEEP_S:
            continue
        keep_log(cfg, name, jdir)
        shutil.rmtree(jdir, ignore_errors=True)


def cmd_submit(cfg, args):
    if len(args) not in (5, 6):
        fail('usage: submit JOB LAT LON SIZE SHA256 [CAMERA-MODEL]')
    job, lat, lon, size, sha = args[:5]
    # the camera's model name, percent-encoded: asks for its trim
    model = urllib.parse.unquote(args[5]) if len(args) == 6 else ''
    if model and not MODEL_RE.fullmatch(model):
        fail('bad camera model')
    jdir = job_dir(cfg, job)
    if not NUM_RE.fullmatch(lat) or not NUM_RE.fullmatch(lon) or \
            abs(float(lat)) > 90 or abs(float(lon)) > 180:
        fail('bad position')
    if not size.isdigit() or not SHA_RE.fullmatch(sha):
        fail('bad size or digest')
    size = int(size)
    os.makedirs(cfg['jobs_dir'], mode=0o700, exist_ok=True)
    prune_finished(cfg, job)
    old = read_status(jdir)
    if old is not None:
        # a repeat of a request whose reply was lost
        if old.get('sha256') != sha:
            fail('job exists with a different recording')
        old['repeat'] = True
        reply(old)
        return
    if size == 0 or size > cfg['max_upload_mb'] * 1024 * 1024:
        fail('recording too large')
    if free_mb(cfg['jobs_dir']) < cfg['min_free_mb'] + size // (1024 * 1024):
        fail('disk space low')
    slot, lock = take_slot(cfg)
    if slot is None:
        reply({'busy': True})
        return
    # an upload that died leaves a directory with no status
    shutil.rmtree(jdir, ignore_errors=True)
    os.makedirs(jdir, mode=0o700)
    try:
        h = hashlib.sha256()
        left = size
        with open(os.path.join(jdir, 'in.mkv'), 'wb') as out:
            while left:
                block = sys.stdin.buffer.read(min(left, 1 << 20))
                if not block:
                    break
                out.write(block)
                h.update(block)
                left -= len(block)
        if left or h.hexdigest() != sha or sys.stdin.buffer.read(1):
            raise ValueError('recording does not match its size and digest')
    except Exception as e:
        shutil.rmtree(jdir, ignore_errors=True)
        fail(str(e))
    status = {'job': job, 'state': 'running', 'stage': 'starting', 'slot': slot,
              'lat': lat, 'lon': lon, 'sha256': sha, 'started': time.time()}
    if model:
        status['camera_model'] = model
    log = open(os.path.join(jdir, LOG_FILE), 'ab')
    # The runner and its stages inherit this job-specific lock on stdout.
    fcntl.flock(log, fcntl.LOCK_EX)
    status['log_locked'] = True
    write_status(jdir, status)
    # the runner inherits the slot lock and holds it for the job
    subprocess.Popen([sys.executable, os.path.abspath(__file__), '--run', job,
                      str(slot), str(lock.fileno())],
                     stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                     pass_fds=(lock.fileno(),), start_new_session=True,
                     env=runner_env())
    reply(status)


def runner_env():
    env = dict(os.environ, FLIGHTREPORT_AGENT_CONFIG=CONFIG_PATH)
    env.pop('SSH_ORIGINAL_COMMAND', None)
    return env


def cmd_status(cfg, args):
    if len(args) != 1:
        fail('usage: status JOB')
    jdir = job_dir(cfg, args[0])
    status = read_status(jdir)
    if status is None:
        reply({'unknown': True})
        return
    stop_orphan(jdir, status)
    # a runner that died without saying so
    if status['state'] == 'running' and not job_active(jdir, status):
        # The runner may have finished between reading status and checking the lock.
        status = read_status(jdir)
        if status is None:
            reply({'unknown': True})
            return
        if status['state'] == 'running':
            if os.path.exists(os.path.join(jdir, 'cancel')):
                status['state'] = 'cancelled'
            else:
                status['state'] = 'failed'
                status['error'] = stage_error(jdir, status) or 'the job stopped unexpectedly'
            status['finished'] = time.time()
            write_status(jdir, status)
    status['log'] = log_tail(jdir)
    reply(status)


def job_active(jdir, status):
    if status.get('log_locked'):
        try:
            with open(os.path.join(jdir, LOG_FILE), 'rb') as log:
                fcntl.flock(log, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except FileNotFoundError:
            pass    # already cleaned
        return False
    pid = status.get('pid')
    if not pid:
        # not started yet: allow it a moment
        return time.time() - status.get('started', 0) < 30
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def cmd_fetch(cfg, args):
    if len(args) != 2 or args[1] not in RESULT_FILES + (TRIM_FILE, LOG_FILE):
        fail('usage: fetch JOB splat.spz|meta.json|calibration.json|log.txt')
    jdir = job_dir(cfg, args[0])
    path = os.path.join(jdir, args[1] if args[1] == LOG_FILE else os.path.join('out', args[1]))
    try:
        with open(path, 'rb') as f:
            shutil.copyfileobj(f, sys.stdout.buffer)
    except OSError:
        sys.exit(1)


def cmd_cancel(cfg, args):
    if len(args) != 1:
        fail('usage: cancel JOB')
    jdir = job_dir(cfg, args[0])
    status = read_status(jdir)
    if status is None:
        reply({'unknown': True})
        return
    if status['state'] == 'running':
        # the runner sees this and stops its stage
        open(os.path.join(jdir, 'cancel'), 'w').close()
        stop_orphan(jdir, status)
    reply({'ok': True})


def keep_log(cfg, job, jdir):
    """File a job's log under logs/, keeping the newest KEEP_LOGS"""
    logs = os.path.join(cfg['jobs_dir'], 'logs')
    try:
        os.makedirs(logs, exist_ok=True)
        os.replace(os.path.join(jdir, LOG_FILE), os.path.join(logs, job + '.txt'))
        old = sorted((os.path.getmtime(os.path.join(logs, n)), n) for n in os.listdir(logs))
        for _, name in old[:-KEEP_LOGS]:
            os.unlink(os.path.join(logs, name))
    except OSError:
        pass


def cmd_clean(cfg, args):
    if len(args) != 1:
        fail('usage: clean JOB')
    jdir = job_dir(cfg, args[0])
    status = read_status(jdir)
    if status is not None and status['state'] == 'running' and job_active(jdir, status):
        fail('job is running')
    keep_log(cfg, args[0], jdir)
    shutil.rmtree(jdir, ignore_errors=True)
    reply({'ok': True})


def stage_error(jdir, status):
    if os.path.exists(os.path.join(jdir, 'cancel')):
        return 'cancelled'
    if time.time() > status.get('deadline', float('inf')):
        return 'timed out in %s' % status['stage']
    return None


def stop_orphan(jdir, status):
    if status['state'] != 'running' or not status.get('stage_pgid') or not stage_error(
            jdir, status):
        return
    with open(os.path.join(jdir, 'runner.lock'), 'rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # the runner stops its own stage
        status = read_status(jdir)
        if status and status.get('stage_pgid') and stage_error(jdir, status) and job_active(
                jdir, status):
            stop_group(status['stage_pgid'], signal.SIGKILL)


def stop_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass


def run_job(cfg, job, slot, lock_fd):
    """The detached runner: the pipeline, one stage at a time"""
    jdir = job_dir(cfg, job)
    status = read_status(jdir)
    status['pid'] = os.getpid()
    write_status(jdir, status)
    work = os.path.join(jdir, 'work')
    site = os.path.join(jdir, 'site')
    py = cfg['python']
    sd = cfg['splat_dir']
    level = []
    if float(cfg['level_c']) > 0:
        level = ['--level', '--max-median-dev', '%g' % float(cfg['level_c'])]
    stages = [
        ('extract', [py, os.path.join(sd, 'extract_frames.py'),
                     os.path.join(jdir, 'in.mkv'), work,
                     '--lat', status['lat'], '--lon', status['lon'],
                     '--step', str(int(cfg['frame_step']))] + level),
        ('sfm', [py, os.path.join(sd, 'sfm.py'), work, '--mapper', 'prior',
                 '--thresholds', str(cfg['sfm_thresholds'])] + shlex.split(cfg['sfm_args'])),
        ('train', [py, os.path.join(sd, 'train.py'), work] + shlex.split(cfg['train_args'])),
    ]
    trim = os.path.join(jdir, TRIM_FILE)
    if status.get('camera_model'):
        stored = os.path.join(cfg['calibration_dir'], status['camera_model'] + '.json')
        if os.path.isfile(stored):
            stages.insert(1, ('pretrim', [py, os.path.join(sd, 'apply_trim.py'), work, stored]))
        # the gimbal's trim from the orbit's poses; the splat does not need it
        stages.insert(len(stages) - 1, ('trim', [
            py, os.path.join(sd, 'telemetry_trim.py'), '--fit', work,
            '--lens', 'thermal', '--camera-model', status['camera_model'],
            '--optical-zoom', '1', '--digital-zoom', '1',
            '--flight-id', job, '--out', trim]))
    stages += [
        ('export', [py, os.path.join(sd, 'export_web.py'),
                    os.path.join(work, 'splat'), site, 'job/splat/run',
                    '--title', job]),
    ]
    env = dict(os.environ, CUDA_VISIBLE_DEVICES=str(cfg['slots'][slot].get('gpu', '0')))
    extra = [os.path.expanduser(d) for d in cfg['path']]
    env['PATH'] = os.pathsep.join(extra + [env.get('PATH', os.defpath)])
    status['deadline'] = time.time() + cfg['timeout_s']
    trim_ok = False

    def register_stage():
        # Record the group before exec so it survives a runner exit during launch.
        status['stage_pgid'] = os.getpid()
        write_status(jdir, status)

    error = None
    for name, argv in stages:
        status['stage'] = name
        write_status(jdir, status)
        print('=== %s' % name, flush=True)
        if free_mb(jdir) < cfg['min_free_mb'] // 4:
            error = 'disk space low'
            break
        # in a process group of its own, so that its children end with it
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, env=env, cwd=jdir,
                                pass_fds=(lock_fd,), start_new_session=True,
                                preexec_fn=register_stage)
        while proc.poll() is None:
            error = stage_error(jdir, status)
            if error:
                stop_group(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    pass
                stop_group(proc.pid, signal.SIGKILL)
                proc.wait()
                break
            time.sleep(1)
        if error:
            if name in ('pretrim', 'trim') and error == 'timed out in %s' % name:
                print('no %s: it timed out' % name, flush=True)
                error = None
                status['deadline'] = min(time.time() + cfg['timeout_s'],
                                         status['started'] + 2 * cfg['timeout_s'])
                continue
            break
        if proc.returncode != 0:
            if name in ('pretrim', 'trim'):
                print('no %s: it failed' % name, flush=True)
                continue
            error = '%s failed' % name
            break
        if name == 'trim':
            trim_ok = True
    if not error:
        out = os.path.join(jdir, 'out')
        os.makedirs(out, exist_ok=True)
        try:
            for name in RESULT_FILES:
                shutil.copyfile(os.path.join(site, 'job', 'splat', 'run', name),
                                os.path.join(out, name))
        except OSError as e:
            error = 'export left no %s' % os.path.basename(e.filename or 'result')
        if trim_ok and os.path.exists(trim):
            os.replace(trim, os.path.join(out, TRIM_FILE))
    # the bulky intermediates go whatever happened
    for d in (work, site):
        shutil.rmtree(d, ignore_errors=True)
    try:
        os.unlink(os.path.join(jdir, 'in.mkv'))
    except OSError:
        pass
    if error == 'cancelled':
        status['state'] = 'cancelled'
    elif error:
        status['state'] = 'failed'
        status['error'] = error
    else:
        status['state'] = 'done'
        status['stage'] = 'done'
    status['finished'] = time.time()
    write_status(jdir, status)


COMMANDS = {'health': cmd_health, 'submit': cmd_submit, 'status': cmd_status,
            'fetch': cmd_fetch, 'cancel': cmd_cancel, 'clean': cmd_clean}


def main():
    cfg = load_config()
    if len(sys.argv) >= 5 and sys.argv[1] == '--run' and \
            'SSH_ORIGINAL_COMMAND' not in os.environ:
        with open(os.path.join(job_dir(cfg, sys.argv[2]), 'runner.lock'), 'wb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            run_job(cfg, sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
        return
    words = os.environ.get('SSH_ORIGINAL_COMMAND', '').split()
    if not words or words[0] not in COMMANDS:
        fail('unknown request')
    command, args = words[0], words[1:]
    if command in ('submit', 'clean', 'status', 'cancel') and args:
        job_dir(cfg, args[0])  # validate the lock name
        locks = os.path.join(cfg['jobs_dir'], '.admission')
        os.makedirs(locks, mode=0o700, exist_ok=True)
        with open(os.path.join(locks, args[0]), 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            COMMANDS[command](cfg, args)
    else:
        COMMANDS[command](cfg, args)


if __name__ == '__main__':
    main()
