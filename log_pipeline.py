"""Concurrent log discovery and priority-based processing."""
import itertools
import os
import queue
import threading
import time
from pathlib import Path


class LogPipeline:
    """Discover files independently and process the newest ready files first."""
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
        while not self.stop.is_set():
            with self.lock:
                folders = list(self.folders)
            # The index is maintained newest-first by the folder scanner.
            # Preserve that order while discovering additional files.
            for folder in folders:
                if self.stop.is_set():
                    break
                self.status.update(folder=str(folder), phase='Discovering logs')
                self.scan_folder(folder)
            self.status.update(phase='Waiting for next discovery poll')
            self.stop.wait(self.cfg['poll_seconds'])

    def scan_folder(self, folder):
        now = time.monotonic()
        try:
            stamp = folder.stat().st_mtime_ns
            with self.lock:
                cached = self.folder_cache.get(folder)
                needs_check = any(p.parent == folder for p in self.observed)
            if cached and cached[0] == stamp and now-cached[1] < self.cfg['discovery_seconds'] and not needs_check:
                return
            files = []
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name.lower().endswith('.txt') and entry.is_file(follow_symlinks=False):
                        st = entry.stat(follow_symlinks=False)
                        files.append((st.st_mtime_ns, Path(entry.path), f'{st.st_size}:{st.st_mtime_ns}'))
            files.sort(key=lambda item: item[0], reverse=True)
            deferred = False
            for modified, path, sig in files:
                key = str(path)
                with self.lock:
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
                    if len(self.outstanding) >= self.cfg['max_pending']:
                        deferred = True
                        continue
                    self.outstanding[key] = sig
                    self.observed.pop(path, None)
                    self.jobs.put((-modified, next(self.sequence), path, sig))
                    self.status.event('QUEUED', path)
            with self.lock:
                self.folder_cache[folder] = (stamp, 0 if deferred else now)
                if deferred:
                    self.folder_cache.pop(folder, None)
        except OSError as exc:
            self.emit('SCAN ERROR: '+str(folder)+' | '+str(exc))
            self.status.event('SCAN ERROR', folder, exc)

    def worker(self):
        while True:
            _, _, path, sig = self.jobs.get()
            try:
                if path is None:
                    return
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
