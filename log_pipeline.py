"""Concurrent log discovery with newest-first scheduling across board folders."""
import itertools
import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path


class LogPipeline:
    def __init__(self, cfg, known, process, status, emit):
        self.cfg = cfg
        self.known = known
        self.process = process
        self.status = status
        self.emit = emit
        self.jobs = queue.PriorityQueue()
        self.results = queue.Queue()
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.folders = ()
        self.outstanding = {}
        self.queued = {}
        self.observed = {}
        self.retry = {}
        self.folder_cache = {}
        self.sequence = itertools.count()
        self.threads = []
        self.discovery = threading.Thread(target=self.discover, name='log-discovery', daemon=True)
        self.discovery.start()
        for i in range(cfg['workers']):
            thread = threading.Thread(target=self.worker, name=f'log-worker-{i+1}', daemon=True)
            thread.start()
            self.threads.append(thread)

    def set_folders(self, folders):
        with self.lock:
            self.folders = tuple(folders)

    def discover(self):
        # Each folder has its own next check time. A slow share cannot hold
        # back completed checks for other folders or the processing workers.
        concurrency=self.cfg.get('discovery_workers',8)
        due={}
        running={}
        with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix='folder-check') as checks:
            while not self.stop.is_set():
                with self.lock:
                    folders = self.folders
                current=set(folders)
                due={folder: when for folder,when in due.items() if folder in current}
                busy=set(running.values())
                now=time.monotonic()
                eligible=sorted((f for f in folders if f not in busy and due.get(f,0)<=now),
                                key=lambda f:due.get(f,0))
                for folder in eligible[:max(0,concurrency-len(running))]:
                    running[checks.submit(self.scan_folder,folder)]=folder
                if not running:
                    self.status.update(folder='', phase='Waiting for next discovery poll')
                    self.stop.wait(.2)
                    continue
                completed,_=wait(running,timeout=.2,return_when=FIRST_COMPLETED)
                for future in completed:
                    folder=running.pop(future)
                    due[folder]=time.monotonic()+self.cfg['poll_seconds']
                    try:
                        ready=future.result()
                        if ready and folder in current and not self.stop.is_set():
                            self.schedule(ready)
                    except Exception as exc:
                        self.emit('SCAN ERROR: '+str(folder)+' | '+str(exc))
                        self.status.event('SCAN ERROR', folder, exc)
            for future in running:
                future.cancel()

    def scan_folder(self, folder):
        self.status.update(folder=str(folder), phase='Discovering logs')
        now = time.monotonic()
        stamp = folder.stat().st_mtime_ns
        with self.lock:
            cached = self.folder_cache.get(folder)
            needs_check = any(p.parent == folder for p in self.observed)
        if cached and cached[0] == stamp and now-cached[1] < self.cfg.get('log_refresh_seconds',10) and not needs_check:
            return []
        files = []
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.lower().endswith('.txt') and entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    files.append((st.st_mtime_ns, Path(entry.path), f'{st.st_size}:{st.st_mtime_ns}'))
        ready = []
        deferred = False
        with self.lock:
            for modified, path, sig in files:
                key = str(path)
                if self.known.get(key, (None, ''))[0] == sig or key in self.outstanding:
                    self.observed.pop(path, None)
                    continue
                previous = self.observed.get(path)
                if not previous or previous[0] != sig:
                    self.observed[path] = (sig, now)
                    deferred = True
                    continue
                if now-previous[1] < self.cfg['stable_seconds'] or self.retry.get(key, 0) > now:
                    deferred = True
                    continue
                ready.append((modified, path, sig))
            if deferred:
                self.folder_cache.pop(folder, None)
            else:
                self.folder_cache[folder] = (stamp, now)
        return ready

    def schedule(self, ready):
        # Keep the newest files within the bounded outstanding window.
        # A newer discovery can replace an older job that has not started.
        for modified, path, sig in sorted(ready, key=lambda item: (-item[0], str(item[1]).casefold())):
            key = str(path)
            with self.lock:
                if key in self.outstanding or self.known.get(key, (None, ''))[0] == sig:
                    continue
                if len(self.outstanding) >= self.cfg['max_pending']:
                    if not self.queued:
                        self.folder_cache.pop(path.parent, None)
                        continue
                    oldest_key, oldest = min(self.queued.items(), key=lambda item: item[1][0])
                    if modified <= oldest[0]:
                        self.folder_cache.pop(path.parent, None)
                        continue
                    self.queued.pop(oldest_key)
                    self.outstanding.pop(oldest_key, None)
                    old_path = Path(oldest_key)
                    self.observed[old_path] = (oldest[1], time.monotonic()-self.cfg['stable_seconds'])
                    self.folder_cache.pop(old_path.parent, None)
                seq = next(self.sequence)
                self.outstanding[key] = sig
                self.queued[key] = (modified, sig, seq)
                self.observed.pop(path, None)
                self.jobs.put((-modified, seq, path, sig))
                self.status.event('QUEUED', path)

    def worker(self):
        while True:
            _, seq, path, sig = self.jobs.get()
            try:
                if path is None:
                    return
                with self.lock:
                    job = self.queued.get(str(path))
                    if not job or job[2] != seq:
                        continue
                    self.queued.pop(str(path))
                result = self.process(path, sig)
                self.results.put((path, sig, result, None))
            except Exception as exc:
                self.results.put((path, sig, None, exc))
            finally:
                self.jobs.task_done()

    def acknowledge(self, path, sig, status, error):
        key = str(path)
        with self.lock:
            if error is None:
                self.known[key] = (sig, status)
                self.retry.pop(key, None)
            else:
                self.retry[key] = time.monotonic()+self.cfg['retry_seconds']
                self.folder_cache.pop(path.parent, None)
            self.outstanding.pop(key, None)

    def snapshot(self):
        with self.lock:
            return list(self.outstanding)

    def close(self):
        self.stop.set()
        self.discovery.join()
        for _ in self.threads:
            self.jobs.put((float('inf'), next(self.sequence), None, None))
        for thread in self.threads:
            thread.join()
