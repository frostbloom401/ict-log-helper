"""Find TEST_REPORTS folders and maintain the shared text index."""
import os, sys, time, logging, argparse, json
from pathlib import Path
from logging.handlers import RotatingFileHandler

HOME = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent

def within_root(path, root):
    try:
        return os.path.commonpath((os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(root)))) == os.path.normcase(os.path.abspath(root))
    except ValueError:
        return False


def load_scanner_config(path):
    """Read only the settings needed by the scanner, without starting/importing the worker."""
    raw = path.read_text(encoding='utf-8-sig')
    cleaned = '\n'.join(line.split('//', 1)[0].rstrip() for line in raw.splitlines())
    cfg = json.loads(cleaned)
    root = Path(os.path.expandvars(cfg['root_path']))
    output = Path(os.path.expandvars(cfg.get('output_path') or './output'))
    cfg['root_path'] = (path.parent / root).resolve() if not root.is_absolute() else root.resolve()
    cfg['output_path'] = (path.parent / output).resolve() if not output.is_absolute() else output.resolve()
    interval = cfg.get('discovery_seconds', 60)
    if not isinstance(interval, (int, float)) or not 1 <= interval <= 86400:
        raise ValueError('discovery_seconds must be between 1 and 86400')
    cfg['discovery_seconds'] = interval
    return cfg

class FolderScanner:
    def __init__(self,cfg,index,emit=print):
        self.cfg=cfg; self.index=Path(index); self.emit=emit
        self.cache_path=self.index.parent/'runtime'/'folder_scan_cache.json'
        self.visited=0; self.checked=0; self.skipped=0
        self.last_status=0

    def status(self,phase,path,found,force=False):
        now=time.monotonic()
        if not force and now-self.last_status<1: return
        self.last_status=now
        target=self.cache_path.parent/'scanner_status.json'
        try:
            target.parent.mkdir(parents=True,exist_ok=True)
            tmp=target.with_suffix('.tmp')
            tmp.write_text(json.dumps(dict(phase=phase,path=str(path),visited=self.visited,checked=self.checked,found=found),ensure_ascii=False),encoding='utf-8')
            os.replace(tmp,target)
        except OSError:
            pass

    def read_cache(self,root):
        try: cache=json.loads(self.cache_path.read_text(encoding='utf-8-sig'))
        except (OSError,ValueError): cache={}
        if os.path.normcase(cache.get('root',''))!=os.path.normcase(str(root)):
            return {'root':str(root),'visited_dirs':{},'boards':{}}
        cache.setdefault('visited_dirs',{}); cache.setdefault('boards',{})
        return cache

    def save_cache(self,cache):
        self.cache_path.parent.mkdir(parents=True,exist_ok=True)
        tmp=self.cache_path.with_suffix('.tmp')
        with tmp.open('w',encoding='utf-8',newline='\n') as f:
            json.dump(cache,f,ensure_ascii=False,indent=2)
        os.replace(tmp,self.cache_path)

    def read_existing(self):
        try: lines=self.index.read_text(encoding='utf-8-sig').splitlines()
        except OSError: return set()
        return {Path(s.strip()) for s in lines if s.strip() and not s.startswith('#')
                and within_root(s.strip(),self.cfg['root_path'])}

    def scan_once(self):
        root=self.cfg['root_path']; output_key=os.path.normcase(os.path.abspath(self.cfg['output_path'])); home_key=os.path.normcase(os.path.abspath(HOME))
        previous=self.read_existing(); found=set(previous); latest={}; errors=[]; self.visited=0; self.checked=0; self.skipped=0
        self.status('Checking root',root,len(found),True)
        cache=self.read_cache(root); visited_dirs=cache['visited_dirs']; boards=cache['boards']
        self.emit(f'SCAN START: checking root access: {root}')
        try:
            with os.scandir(root) as entries: next(entries,None)
        except OSError as exc:
            self.write_index(previous,'root_unavailable')
            self.emit(f'ROOT SCAN FAILED: cannot read {root} | {exc}')
            return False
        self.emit(f'ROOT ACCESS OK: {root}; checking cached folders={len(visited_dirs)+len(boards)}; cached boards={len(boards)}')
        self.index.parent.mkdir(parents=True,exist_ok=True)
        last_progress=time.monotonic()
        # Publish a complete initial index atomically, then append discoveries as they arrive.
        self.write_index(previous, 'scanning')
        with self.index.open('a',encoding='utf-8',newline='\n') as index_file:
            def onerror(exc):
                errors.append(str(exc)); self.emit(f'SCAN ACCESS ERROR: {exc}')
            root_key=os.path.normcase(os.path.abspath(root))
            to_scan={root_key:Path(root)}
            # Check cached directory metadata. Unchanged folders need no listing again;
            # changed folders are reopened so newly added boards/revisions are found.
            for key,mtime in list(visited_dirs.items()):
                self.status('Checking cached folders',key,len(found))
                if key==root_key: continue
                try:
                    self.checked+=1
                    if Path(key).stat().st_mtime_ns!=mtime: to_scan[key]=Path(key)
                    else: self.skipped+=1
                except OSError as exc:
                    if getattr(exc,'winerror',None)==3 or isinstance(exc,FileNotFoundError):
                        visited_dirs.pop(key,None)
                    else: errors.append(f'{key}: {exc}')
                if time.monotonic()-last_progress>=5:
                    last_progress=time.monotonic(); self.emit(f'SCAN PROGRESS: checked {self.checked} cached folders; queued {len(to_scan)} changed folders; found {len(found)} TEST_REPORTS folders')
            for key,info in list(boards.items()):
                self.status('Checking cached boards',key,len(found))
                board_path=Path(info.get('path',key))
                try:
                    self.checked+=1
                    current_mtime=board_path.stat().st_mtime_ns
                    if current_mtime!=info.get('mtime_ns'): to_scan[key]=board_path
                    else: self.skipped+=1
                except OSError as exc:
                    if getattr(exc,'winerror',None)==3 or isinstance(exc,FileNotFoundError): boards.pop(key,None)
                    else: errors.append(f'{board_path}: {exc}')
                if time.monotonic()-last_progress>=5:
                    last_progress=time.monotonic(); self.emit(f'SCAN PROGRESS: checked {self.checked} cached folders; queued {len(to_scan)} changed folders; found {len(found)} TEST_REPORTS folders')
            stack=list(to_scan.values()); queued=set(to_scan); scanned=set()
            while stack:
                parent=stack.pop()
                self.status('Scanning',parent,len(found))
                try:
                    parent_stat=parent.stat(); parent_key=os.path.normcase(os.path.abspath(parent))
                    if parent_key in scanned: continue
                    scanned.add(parent_key)
                    known=boards.get(parent_key)
                    with os.scandir(parent) as entries:
                        self.visited+=1
                        child_dirs=[]; report_dir=None; has_results=False
                        for entry in entries:
                            if not entry.is_dir(follow_symlinks=False): continue
                            child=Path(entry.path); child_key=os.path.normcase(os.path.abspath(child))
                            if child_key in (output_key,home_key) or (hasattr(os.path,'isjunction') and os.path.isjunction(entry.path)): continue
                            if entry.name.casefold()=='test_reports': report_dir=child
                            elif entry.name.casefold()=='results': has_results=True
                            else:
                                try: child_dirs.append((child,entry.stat(follow_symlinks=False).st_mtime_ns))
                                except OSError as exc: errors.append(f'{child}: {exc}')
                    is_board=known is not None or report_dir is not None or has_results
                    if is_board:
                        visited_dirs.pop(parent_key,None)
                        boards[parent_key]={'path':str(parent),'mtime_ns':parent_stat.st_mtime_ns,'test_reports':str(report_dir) if report_dir else (known or {}).get('test_reports')}
                        report_value=boards[parent_key].get('test_reports')
                        if report_value:
                            report_dir=Path(report_value)
                            if report_dir not in found:
                                found.add(report_dir); index_file.write(str(report_dir)+'\n'); index_file.flush()
                    else:
                        visited_dirs[parent_key]=parent_stat.st_mtime_ns
                        # A previously seen child is only reopened when its own
                        # directory timestamp changed. New children are scanned fully.
                        for child,child_mtime in child_dirs:
                            child_key=os.path.normcase(os.path.abspath(child))
                            child_cache=boards.get(child_key)
                            if child_cache:
                                if child_cache.get('mtime_ns')!=child_mtime and child_key not in queued:
                                    stack.append(child); queued.add(child_key)
                            elif child_key not in visited_dirs or visited_dirs[child_key]!=child_mtime:
                                if child_key not in queued:
                                    stack.append(child); queued.add(child_key)
                    if self.visited%1000==0: self.save_cache(cache)
                    if time.monotonic()-last_progress>=5:
                        last_progress=time.monotonic(); self.emit(f'SCAN PROGRESS: visited {self.visited} folders; checked {self.checked} cached; skipped {self.skipped} unchanged; found {len(found)} TEST_REPORTS folders')
                except OSError as exc:
                    onerror(exc)
        # Refresh sort timestamps only for known TEST_REPORTS folders, never their subfolders.
        for report_dir in found:
            try:
                with os.scandir(report_dir) as entries:
                    for entry in entries:
                        if entry.name.lower().endswith('.txt') and entry.is_file(follow_symlinks=False):
                            latest[report_dir]=max(latest.get(report_dir,0),entry.stat(follow_symlinks=False).st_mtime)
            except OSError as exc: errors.append(f'{report_dir}: {exc}')
        self.save_cache(cache)
        self.write_index(found,'complete_with_errors' if errors else 'complete',latest)
        self.status('Scan complete',root,len(found),True)
        self.emit(f'SCAN COMPLETE: visited {self.visited} folders; checked {self.checked} cached; skipped {self.skipped} unchanged; indexed {len(found)} TEST_REPORTS folders; list: {self.index}; errors: {len(errors)}')
        return not errors

    def write_index(self,folders,status,latest=None):
        latest=latest or {}; ordered=sorted(folders,key=lambda p:(latest.get(p,-1),str(p).casefold()),reverse=True)
        tmp=self.index.with_suffix('.tmp')
        with tmp.open('w',encoding='utf-8',newline='\n') as f:
            f.write(f'# status={status} root={self.cfg["root_path"]} scanned={self.visited} count={len(ordered)} updated={time.strftime("%Y-%m-%d %H:%M:%S")}\n')
            for path in ordered: f.write(str(path)+'\n')
        os.replace(tmp,self.index)

    def run(self):
        while True:
            started=time.monotonic(); self.scan_once()
            time.sleep(max(.1,self.cfg['discovery_seconds']-(time.monotonic()-started)))

def main():
    parser=argparse.ArgumentParser(); parser.add_argument('--config',type=Path,default=HOME/'config.json'); args=parser.parse_args()
    runtime=HOME/'runtime'; runtime.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(message)s',handlers=[logging.StreamHandler(),RotatingFileHandler(runtime/'scanner.log',maxBytes=3_000_000,backupCount=2,encoding='utf-8')])
    lock=open(runtime/'scanner.lock','a+b'); lock.seek(0); lock.write(b'0'); lock.flush(); lock.seek(0)
    import msvcrt
    try: msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    except OSError: raise SystemExit('Folder scanner is already running.')
    cfg=load_scanner_config(args.config.resolve()); index=HOME/'test_reports_index.txt'
    logging.info('Folder scanner running; index=%s; rescan interval=%ss',index,cfg['discovery_seconds'])
    try: FolderScanner(cfg,index,logging.info).run()
    finally: lock.close()

if __name__=='__main__': main()
