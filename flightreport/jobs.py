"""Run splat jobs on the GPU servers and publish the reports.

The only part of the service that uses the network: ssh to the
configured GPU servers, where the service's key can run nothing but the
job agent (gpu/agent.py). It never reads a tlog.
"""
import gzip
import json
import math
import os
import shutil
import sqlite3
import subprocess
import threading
import sys
import time
import traceback
import zlib
from urllib.parse import quote

from . import config, publish, store

POLL_S = 5.0
HEALTH_S = 300
SSH_TIMEOUT_S = 30
UPLOAD_TIMEOUT_S = 1800
# give up on a running job whose server has not answered for this long
LOST_S = 900
UPLOAD_TRIES = 3
COLLECT_TRIES = 5           # at fetching a finished job's files
TRIM_FILE = 'calibration.json'
MAX_TRIM = 4 * 1024 * 1024
MAX_RESULT = {'splat.spz': 600 * 1024 * 1024, 'meta.json': 1024 * 1024}
MAX_LOG = 64 * 1024 * 1024


class Host:
    """A GPU server. 'ssh' is user@host; 'command' (for tests and for a
    GPU in the same machine) runs the agent directly instead."""

    def __init__(self, cfg, spec):
        self.name = spec['name']
        self.priority = spec.get('priority', 0)
        self.skip_until = 0.0
        if 'command' in spec:
            self.argv = list(spec['command'])
            self.local = True
        else:
            self.local = False
            self.argv = ['ssh', '-i', cfg.ssh_key(), '-o', 'BatchMode=yes',
                         '-o', 'IdentitiesOnly=yes',
                         '-o', 'StrictHostKeyChecking=yes',
                         '-o', 'UserKnownHostsFile=' + cfg.known_hosts(),
                         '-o', 'ConnectTimeout=10', '-p', str(spec.get('port', 22)),
                         spec['ssh'], '--']

    def run(self, words, stdin=None, stdout=subprocess.PIPE, timeout=SSH_TIMEOUT_S,
            max_bytes=None):
        """The agent's exit status and output, (None, b'') if it could
        not be reached. max_bytes stops a file being written past that."""
        env = None

        argv = self.argv + words
        if self.local:
            env = dict(os.environ, SSH_ORIGINAL_COMMAND=' '.join(words))
            argv = self.argv
        if max_bytes is not None:
            limit = max_bytes + 1
            argv = ['prlimit', '--fsize=%u:%u' % (limit, limit), '--'] + argv
        try:
            p = subprocess.run(argv, stdin=stdin or subprocess.DEVNULL, stdout=stdout,
                               stderr=subprocess.DEVNULL, timeout=timeout, env=env)
        except (subprocess.TimeoutExpired, OSError):
            return None, b''
        if p.returncode == 255 and not self.local:
            return None, b''        # ssh itself failed
        return p.returncode, p.stdout or b''

    def ask(self, words, **kw):
        """A JSON reply, or None"""
        rc, out = self.run(words, **kw)
        if rc is None:
            return None
        try:
            reply = json.loads(out.decode('utf-8', 'replace'))
        except ValueError:
            return None
        return reply if isinstance(reply, dict) else None


class JobRunner:
    def __init__(self, cfg, st):
        self.cfg = cfg
        self.store = st
        self.hosts = sorted((Host(cfg, h) for h in cfg['hosts']),
                            key=lambda h: h.priority)
        self.health = {}
        self.unanswered = {}        # job id: when its server first failed to answer
        self.uploads = {}           # job id: thread sending its video
        self.downloads = {}         # job id: thread fetching its result
        self.collect_tries = {}     # job id: failed tries at fetching its result
        self.upload_tries = {}      # job id: uploads its server never had

    def host(self, name):
        for h in self.hosts:
            if h.name == name:
                return h
        return None

    def guarded(self, fn, job):
        """One job's trouble must not stop the others"""
        try:
            fn(job)
        except sqlite3.Error:
            raise       # not the job's doing: the service restarts
        except Exception as e:
            traceback.print_exc()
            self.fail(job, 'internal error: %s' % type(e).__name__)

    def step(self):
        for job in self.store.jobs(states=(store.QUEUED,)):
            self.guarded(self.start, job)
        for job_id in [j for j, t in self.uploads.items() if not t.is_alive()]:
            del self.uploads[job_id]
        for job_id in [j for j, t in self.downloads.items() if not t.is_alive()]:
            del self.downloads[job_id]
        for job in self.store.jobs(states=(store.RUNNING,)):
            # the server does not know a job until its upload ends
            if job['id'] not in self.uploads and job['id'] not in self.downloads:
                self.guarded(self.follow, job)

    def wait_uploads(self):
        for thread in list(self.uploads.values()):
            thread.join()
        for thread in list(self.downloads.values()):
            thread.join()

    def fail(self, job, error, log=None):
        fields = {'state': store.FAILED, 'error': error, 'finished': time.time()}
        if log is not None:
            fields['log_tail'] = log
        self.store.update_job(job['id'], **fields)

    @staticmethod
    def drop_input(job):
        """The cut video of a cancelled job"""
        try:
            os.unlink(job['input_path'])
        except (OSError, TypeError):
            pass

    def start(self, job):
        if job['cancel']:
            self.store.update_job(job['id'], state=store.CANCELLED, finished=time.time())
            self.drop_input(job)
            return
        if not job['input_path'] or not os.path.exists(job['input_path']):
            self.fail(job, 'the cut video is missing')
            return
        now = time.time()
        for host in self.hosts:
            if now < host.skip_until:
                continue
            health = host.ask(['health'])
            self.health[host.name] = dict(health or {'ok': False}, checked=now)
            if not health or not health.get('ready'):
                host.skip_until = now + 60
                continue
            # an upload under way may not show as a taken slot yet
            sending = sum(1 for t in self.uploads.values()
                          if t.is_alive() and t.name == host.name)
            slots_free = health.get('slots_free', 0)
            if not isinstance(slots_free, (int, float)) or not math.isfinite(slots_free):
                continue
            if slots_free - sending <= 0:
                continue
            # the host is recorded before the request so that a lost
            # reply is settled with that host, not sent to another
            if not self.store.update_job(job['id'], expect_states=(store.QUEUED,),
                                         state=store.RUNNING, host=host.name,
                                         stage='uploading', started=now, error=None):
                return
            job['host'] = host.name
            self.start_upload(job, host)
            return

    def start_upload(self, job, host):
        """Upload on its own thread: it takes minutes, and other jobs are
        started and followed meanwhile"""
        thread = threading.Thread(target=self.upload, args=(job, host),
                                  name=host.name, daemon=True)
        self.uploads[job['id']] = thread
        thread.start()

    def upload(self, job, host):
        st = store.Store(self.store.path)
        try:
            self.submit(job, host, st)
        finally:
            st.close()

    def submit(self, job, host, st=None):
        st = st or self.store
        words = ['submit', job['id'], '%.7f' % job['lat'], '%.7f' % job['lon'],
                 str(job['input_size']), job['input_sha256']]
        if self.cfg['camera_model']:
            words.append(quote(str(self.cfg['camera_model']), safe=''))
        with open(job['input_path'], 'rb') as f:
            reply = host.ask(words, stdin=f, timeout=UPLOAD_TIMEOUT_S)
        if reply is None:
            return          # unknown outcome: follow() asks the host
        if reply.get('busy') or reply.get('error') == 'disk space low':
            # another server may have room
            host.skip_until = time.time() + 60
            st.update_job(job['id'], state=store.QUEUED, host=None, stage=None)
        elif 'error' in reply:
            st.update_job(job['id'], state=store.FAILED, finished=time.time(),
                          error='the GPU server refused the job: %s' % reply['error'])
        else:
            st.update_job(job['id'], stage=reply.get('stage'))

    def follow(self, job):
        host = self.host(job['host'])
        if host is None:
            self.fail(job, 'its GPU server is no longer configured')
            return
        if job['cancel']:
            host.ask(['cancel', job['id']])
        status = host.ask(['status', job['id']])
        if status is None:
            # timed by this process's own clock from the first failure, so
            # that a pause here (or a single lost reply) does not count
            since = self.unanswered.setdefault(job['id'], time.monotonic())
            if time.monotonic() - since > LOST_S:
                del self.unanswered[job['id']]
                self.fail(job, 'the GPU server stopped answering')
            return
        self.unanswered.pop(job['id'], None)
        if status.get('unknown') and job['cancel']:
            self.store.update_job(job['id'], state=store.CANCELLED, finished=time.time())
            self.drop_input(job)
            return
        if status.get('unknown'):
            tries = self.upload_tries.get(job['id'], 0) + 1
            self.upload_tries[job['id']] = tries
            if tries > UPLOAD_TRIES:
                del self.upload_tries[job['id']]
                self.fail(job, 'the video could not be sent to the GPU server')
                return
            # the upload never arrived
            self.start_upload(job, host)
            return
        self.upload_tries.pop(job['id'], None)
        for field in ('state', 'stage', 'log', 'error'):
            if field in status and not isinstance(status[field], str):
                status[field] = None
        log = status.get('log')
        state = status.get('state')
        if state == 'running':
            self.store.update_job(job['id'], stage=status.get('stage'), log_tail=log)
        else:
            self.start_download(job, host, status)

    def start_download(self, job, host, status):
        """Fetch finished output without stopping publication or other jobs."""
        thread = threading.Thread(target=self.finish, args=(job, host, status),
                                  name=host.name, daemon=True)
        self.downloads[job['id']] = thread
        thread.start()

    def finish(self, job, host, status):
        st = store.Store(self.store.path)
        try:
            self.fetch_log(job, host)
            state = status.get('state')
            log = status.get('log')
            cancelled = state == 'done' and st.job(job['id'])['cancel']
            if state == 'done' and not cancelled:
                self.finish_done(job, host, log, st)
            elif state == 'cancelled' or cancelled:
                self.finish_cancelled(job, host, log, st)
            else:
                st.update_job(job['id'], state=store.FAILED,
                              error=status.get('error') or 'the job failed',
                              log_tail=log, finished=time.time())
                host.ask(['clean', job['id']])
        except Exception as e:
            traceback.print_exc()
            st.update_job(job['id'], state=store.FAILED,
                          error='internal error: %s' % type(e).__name__,
                          finished=time.time())
        finally:
            st.close()

    def finish_cancelled(self, job, host, log, st):
        self.collect_tries.pop(job['id'], None)
        st.update_job(job['id'], state=store.CANCELLED, log_tail=log, finished=time.time())
        self.drop_input(job)
        host.ask(['clean', job['id']])

    def finish_done(self, job, host, log, st):
        try:
            error = self.collect(job, host, st)
            again = error is not None and error.startswith('could not fetch')
        except OSError as e:
            error, again = 'could not keep the result: %s' % e.strerror, True
        if st.job(job['id'])['cancel']:
            self.finish_cancelled(job, host, log, st)
            return
        if error and again:
            # the server keeps the result while fetching it is retried
            tries = self.collect_tries.get(job['id'], 0) + 1
            self.collect_tries[job['id']] = tries
            if tries < COLLECT_TRIES:
                return
        self.collect_tries.pop(job['id'], None)
        if error:
            st.update_job(job['id'], state=store.FAILED, error=error,
                          log_tail=log, finished=time.time())
        host.ask(['clean', job['id']])

    def fetch_log(self, job, host):
        """Keep a finished job's whole log, for the admin page only"""
        path = publish.job_log_path(self.cfg, job['flight'], job['id'])
        tmp = path + '.tmp'
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            with open(tmp, 'wb') as out:
                rc, _ = host.run(['fetch', job['id'], 'log.txt'], stdout=out,
                                 timeout=UPLOAD_TIMEOUT_S, max_bytes=MAX_LOG)
            if rc == 0 and 0 < os.path.getsize(tmp) <= MAX_LOG:
                os.replace(tmp, path)
        except OSError:
            pass
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def fetch_trim(self, job, host, staging):
        """The camera trim fitted from the orbit, if the job made one: a
        summary of it, with the file left in staging"""
        path = os.path.join(staging, TRIM_FILE)
        try:
            with open(path, 'wb') as out:
                rc, _ = host.run(['fetch', job['id'], TRIM_FILE], stdout=out,
                                 timeout=UPLOAD_TIMEOUT_S, max_bytes=MAX_TRIM)
            if rc != 0 or not 0 < os.path.getsize(path) <= MAX_TRIM:
                raise ValueError('none')
            with open(path) as f:
                doc = json.load(f)
            lens = doc['lenses']['thermal']
            if doc['schema'] != 'apcg.calibration.v1':
                raise ValueError('schema')
            values = (float(lens['trim_deg']['roll']), float(lens['trim_deg']['tilt']),
                      float(lens['trim_deg']['pan']), float(lens['focal_scale']))
            if not all(math.isfinite(value) for value in values):
                raise ValueError('non-finite trim')
            return {'camera_model': str(doc['camera_model'])[:40],
                    'status': str(lens['status'])[:20],
                    'roll': values[0], 'tilt': values[1], 'pan': values[2],
                    'focal_scale': values[3]}
        except (OSError, ValueError, KeyError, TypeError):
            try:
                os.unlink(path)
            except OSError:
                pass
            return None

    def collect(self, job, host, st=None):
        """Fetch a finished job's files, check them and publish them.
        Returns an error string or None."""
        st = st or self.store
        download = os.path.join(self.cfg.work_dir, '.staging', job['id'])
        staging = None
        shutil.rmtree(download, ignore_errors=True)
        os.makedirs(download, mode=0o700)
        try:
            for name, limit in MAX_RESULT.items():
                path = os.path.join(download, name)
                with open(path, 'wb') as out:
                    rc, _ = host.run(['fetch', job['id'], name], stdout=out,
                                     timeout=UPLOAD_TIMEOUT_S, max_bytes=limit)
                size = os.path.getsize(path)
                if size > limit:
                    return '%s is too large' % name
                if rc != 0 or size == 0:
                    return 'could not fetch %s' % name
            trim = self.fetch_trim(job, host, download)
            try:
                with open(os.path.join(download, 'meta.json')) as f:
                    meta = json.load(f)
                with gzip.open(os.path.join(download, 'splat.spz')) as f:
                    while f.read(1 << 20):      # to the end: it may be cut short
                        pass
            except (OSError, ValueError, EOFError, zlib.error):
                return 'the result files are damaged'
            result = {'files': sorted(MAX_RESULT)}
            if trim is not None:
                result['files'].append(TRIM_FILE)
                result['trim'] = trim
            if isinstance(meta, dict) and isinstance(meta.get('title'), str):
                result['title'] = meta['title'][:200]
            with publish.flight_lock(self.cfg, job['flight']):
                if st.job(job['id'])['cancel']:
                    return None
                flight = st.flight(job['flight'])
                fdir = publish.results_dir(self.cfg, flight)
                dest = os.path.join(fdir, 'splats', job['id'])
                staging = os.path.join(fdir, '.staging', job['id'])
                shutil.rmtree(staging, ignore_errors=True)
                os.makedirs(os.path.dirname(staging), mode=0o700, exist_ok=True)
                shutil.move(download, staging)
                os.makedirs(os.path.join(fdir, 'splats'), mode=0o755, exist_ok=True)
                os.makedirs(os.path.join(fdir, 'clips'), mode=0o755, exist_ok=True)
                # Both files become visible by renames on the destination filesystem.
                clip_tmp = os.path.join(staging, 'clip.mkv')
                shutil.copyfile(job['input_path'], clip_tmp)
                os.chmod(clip_tmp, 0o644)
                clip = os.path.join(fdir, 'clips', job['id'] + '.mkv')
                os.rename(clip_tmp, clip)
                for name in os.listdir(staging):
                    os.chmod(os.path.join(staging, name), 0o644)
                os.chmod(staging, 0o755)
                shutil.rmtree(dest, ignore_errors=True)
                os.rename(staging, dest)
                if not st.update_job(job['id'], expect_states=(store.RUNNING,),
                                     unless_cancelled=True, state=store.DONE, stage='done',
                                     finished=time.time(), result=result):
                    # A cancellation won the race with the installation.
                    shutil.rmtree(dest)
                    os.unlink(clip)
                    return None
        finally:
            shutil.rmtree(download, ignore_errors=True)
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
        try:
            os.unlink(job['input_path'])
        except OSError:
            pass
        return None

    def check_hosts(self):
        '''keep the admin page's view of the GPU servers fresh between jobs'''
        now = time.time()
        for host in self.hosts:
            last = self.health.get(host.name, {}).get('checked', 0)
            if now - last >= HEALTH_S:
                self.health[host.name] = dict(host.ask(['health']) or {'ok': False},
                                              checked=now)

    def run(self):
        while True:
            self.step()
            self.check_hosts()
            publish.publish_changed(self.cfg, self.store)
            self.write_health()
            time.sleep(POLL_S)

    def write_health(self):
        path = os.path.join(self.cfg.data_dir, 'hosts.json')
        tmp = path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(self.health, f)
        os.rename(tmp, path)


def main(argv=None):
    cfg = config.Config()
    st = store.Store(cfg.db_path)
    JobRunner(cfg, st).run()


if __name__ == '__main__':
    sys.exit(main())
