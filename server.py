"""Portable polling service. All application state stays beside this file/exe."""
import os, sys, json, time, sqlite3, hashlib, logging, threading, tempfile, argparse, signal, socket
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
import converter as engine

HOME = Path(sys.executable).parent if getattr(sys,'frozen',False) else Path(__file__).resolve().parent
EXCLUDE={'test_reports_full','test_reports_excel','test_reports_detail','.git','.venv','.venv-build','__pycache__','runtime','work'}

def load_config(path):
    config_text=path.read_text(encoding='utf-8-sig')
    config_text='\n'.join(line.split('//',1)[0].rstrip() for line in config_text.splitlines())
    try:
        cfg=json.loads(config_text)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid config.json at line {e.lineno}, column {e.colno}. In JSON paths, use forward slashes (for example Z:/ICT_2026/boards) or escape backslashes (Z:\\\\ICT_2026). Details: {e.msg}") from e
    if cfg.get('output_path') in (None, '', './output'):
        cfg['output_path']=str(HOME/'output')
    for name in ('root_path','output_path'):
        p=Path(os.path.expandvars(cfg[name]))
        cfg[name]=(path.parent/p).resolve() if not p.is_absolute() else p.resolve()
    if cfg.get('format','txt') not in ('txt','excel'): raise ValueError('format must be txt or excel')
    cfg.setdefault('format','txt'); cfg.setdefault('process_existing',False); cfg.setdefault('preserve_output_structure',False)
    for name,default,minimum,maximum in [('poll_seconds',2,.2,3600),('discovery_seconds',60,1,86400),('stable_seconds',3,0,3600),('retry_seconds',15,1,3600),('workers',4,1,32),('max_pending',128,1,10000),('source_cache_seconds',60,0,86400)]:
        cfg[name]=cfg.get(name,default)
        if not isinstance(cfg[name],(int,float)) or not minimum<=cfg[name]<=maximum: raise ValueError('Invalid '+name)
    cfg['workers']=int(cfg['workers']); cfg['max_pending']=int(cfg['max_pending'])
    if not isinstance(cfg['process_existing'],bool): raise ValueError('process_existing must be true or false')
    if not isinstance(cfg['preserve_output_structure'],bool): raise ValueError('preserve_output_structure must be true or false')
    cfg.setdefault('restart_on_run',True)
    if not isinstance(cfg['restart_on_run'],bool): raise ValueError('restart_on_run must be true or false')
    if not cfg['root_path'].is_dir(): raise ValueError('root_path is unavailable: '+str(cfg['root_path']))
    if cfg['output_path']==cfg['root_path']: raise ValueError('output_path must not equal root_path')
    return cfg

def signature(p):
    s=p.stat(); return f'{s.st_size}:{s.st_mtime_ns}'

def publish(path,data):
    """Never overwrite user data. A different existing output is a visible conflict."""
    path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists():
        if path.read_bytes()==data: return
        raise FileExistsError('Output conflict; move the existing file aside: '+str(path))
    fd,tmp=tempfile.mkstemp(prefix='.ict-',suffix='.tmp',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f: f.write(data); f.flush(); os.fsync(f.fileno())
        try: os.rename(tmp,path)
        except FileExistsError:
            if path.read_bytes()!=data: raise
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

class Monitor:
    def __init__(self,cfg,state,emit=logging.info):
        self.cfg=cfg; self.emit=emit; self.state=Path(state); self.state.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(self.state/'state.sqlite3'); self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('CREATE TABLE IF NOT EXISTS files (scope TEXT, path TEXT, sig TEXT, status TEXT, PRIMARY KEY(scope,path))')
        self.db.execute('CREATE TABLE IF NOT EXISTS meta (scope TEXT PRIMARY KEY)')
        self.scope=hashlib.sha256((str(cfg['root_path']).casefold()+'|'+str(cfg['output_path']).casefold()+'|'+cfg['format']).encode()).hexdigest()
        self.initial=self.db.execute('SELECT 1 FROM meta WHERE scope=?',(self.scope,)).fetchone() is None
        self.known={p:(s,status) for p,s,status in self.db.execute('SELECT path,sig,status FROM files WHERE scope=?',(self.scope,))}
        self.pool=ThreadPoolExecutor(max_workers=cfg['workers']); self.pending={}; self.observed={}; self.retry={}
        self.boards=set(); self.next_discovery=0; self.cache={}; self.locks={}; self.guard=threading.Lock()
        self.test_report_dirs=set(); self.registry_path=HOME/'test_reports_index.json'
        self.folder_mtimes={}
        self.done=0; self.errors=0; self.started=time.monotonic()
        self.write_registry('scanning',self.test_report_dirs)

    def write_registry(self,status,folders,latest=None):
        latest=latest or {}
        ordered=sorted(folders,key=lambda p:(latest.get(p,-1),str(p).casefold()),reverse=True)
        paths=[str(p) for p in ordered]
        payload={'root_path':str(self.cfg['root_path']),'root_accessible':status not in ('root_unavailable','scan_error'),'status':status,'updated_at':time.strftime('%Y-%m-%dT%H:%M:%S%z'),'scanned_directories':getattr(self,'scan_dirs',0),'count':len(paths),'sort_order':'latest .txt log modification time, newest first','test_reports_folders':paths,'latest_log_modified':{str(p):time.strftime('%Y-%m-%dT%H:%M:%S%z',time.localtime(latest[p])) for p in ordered if p in latest}}
        fd,tmp=tempfile.mkstemp(prefix='.test-reports-index-',suffix='.tmp',dir=self.registry_path.parent)
        try:
            with os.fdopen(fd,'w',encoding='utf-8') as f: json.dump(payload,f,indent=2); f.write('\n')
            os.replace(tmp,self.registry_path)
        finally:
            if os.path.exists(tmp): os.unlink(tmp)

    def remember(self,p,s,status):
        self.known[str(p)]=(s,status)
        self.db.execute('INSERT OR REPLACE INTO files VALUES (?,?,?,?)',(self.scope,str(p),s,status))

    def discover(self):
        errors=[]; found=set(); latest={}; root=self.cfg['root_path']; output=self.cfg['output_path']; self.scan_dirs=0
        self.emit(f'SCAN START: checking root access: {root}')
        try:
            with os.scandir(root) as entries: next(entries,None)
        except OSError as e:
            self.write_registry('root_unavailable',found); self.emit(f'ROOT SCAN FAILED: cannot read {root} | {e}'); return False
        self.emit(f'ROOT ACCESS OK: {root}; walking folders for TEST_REPORTS')
        last_registry_write=time.monotonic()
        for parent,dirs,files in os.walk(root,onerror=lambda e:errors.append(str(e)),followlinks=False):
            self.scan_dirs+=1
            parent=Path(parent)
            if parent.name.casefold()=='test_reports':
                found.add(parent)
                try:
                    with os.scandir(parent) as entries:
                        for entry in entries:
                            if entry.name.lower().endswith('.txt') and entry.is_file(follow_symlinks=False):
                                stamp=entry.stat(follow_symlinks=False).st_mtime
                                latest[parent]=max(latest.get(parent,0),stamp)
                except OSError as e:
                    errors.append(f'{parent}: {e}')
                dirs[:]=[]
            else:
                dirs[:]=[d for d in dirs if d.casefold() not in EXCLUDE and (parent/d).resolve()!=output and (parent/d).resolve()!=HOME and not (parent/d).is_symlink() and not (hasattr(os.path,'isjunction') and os.path.isjunction(parent/d))]
            if time.monotonic()-last_registry_write>=5:
                self.write_registry('scanning',found,latest); last_registry_write=time.monotonic()
                self.emit(f'SCAN PROGRESS: visited {self.scan_dirs} directories; found {len(found)} TEST_REPORTS folders so far')
        self.test_report_dirs=found
        self.boards={folder.parent for folder in found}
        folders=[str(p) for p in sorted(found)]
        self.write_registry('complete' if not errors else 'complete_with_errors',found,latest)
        self.emit(f'SCAN COMPLETE: root accessible; visited {self.scan_dirs} directories; found {len(found)} TEST_REPORTS folders; sorted by newest log; index: {self.registry_path}; {len(errors)} directory errors')
        for error in errors[:20]: self.emit('DISCOVERY ERROR: '+error)
        return not errors

    def source(self,board):
        now=time.monotonic(); cached=self.cache.get(board)
        if cached and now-cached[0]<self.cfg['source_cache_seconds']: return cached[2]
        paths=[board/'testplan',board/'board']
        for folder in ('analog','digital','mixed'):
            d=board/folder
            if d.is_dir(): paths.extend(p for p in d.iterdir() if p.is_file() and not p.suffix and not p.name.endswith('~'))
        fingerprint=tuple((str(p),signature(p)) for p in paths if p.is_file())
        obj=cached[2] if cached and cached[1]==fingerprint else engine.Sources(board)
        self.cache[board]=(now,fingerprint,obj); return obj

    def process(self,p,sig):
        board=p.parent.parent
        with self.guard: lock=self.locks.setdefault(board,threading.Lock())
        # Serialize only within a board; different boards convert concurrently.
        with lock:
            if signature(p)!=sig: raise ValueError('Source changed before reading')
            raw=p.read_bytes()
            if signature(p)!=sig: raise ValueError('Source changed while reading')
            text=raw.decode('latin-1')
            if '{@BTEST|' not in text: return 'ignored'
            records=engine.parse(text)
            if not records or not text.rstrip().endswith('}'): raise ValueError('Log is not complete')
            sources=self.source(board)
            if self.cfg['format']=='txt': data=engine.enrich_txt(text,sources).encode('latin-1'); name=p.name; folder='TEST_REPORTS_FULL'
            else:
                rows,issues=engine.convert_rows(records,sources)
                if not rows: raise ValueError('No supported measurements')
                name=p.stem+'.xlsx'; folder='TEST_REPORTS_EXCEL'
                fd,tmp=tempfile.mkstemp(suffix='.xlsx',dir=self.state); os.close(fd)
                try:
                    engine.xlsx(tmp,[('Report',[engine.HEADERS]+rows),('Mapping issues',[['Excel row','Test','Subtest','Issue']]+issues),('Info',[['Property','Value'],['Source log',str(p)],['Limits','Tol+ / Tol- are absolute upper/lower limits. Base units retained.'],['Nodes','Unique net names; unresolved source mappings remain explicit.']]),('Raw log',[['Line','Original log']]+[[i,l] for i,l in enumerate(text.splitlines(),1)])])
                    # Normalize ZIP timestamps so retries produce identical bytes.
                    import io,zipfile
                    buf=io.BytesIO()
                    with zipfile.ZipFile(tmp) as z, zipfile.ZipFile(buf,'w',zipfile.ZIP_DEFLATED) as out:
                        for n in z.namelist():
                            info=zipfile.ZipInfo(n,(2000,1,1,0,0,0)); info.compress_type=zipfile.ZIP_DEFLATED; out.writestr(info,z.read(n))
                    data=buf.getvalue()
                finally: os.unlink(tmp)
            if signature(p)!=sig: raise ValueError('Source changed during conversion')
            relative=board.relative_to(self.cfg['root_path'])
            central=(self.cfg['output_path']/relative/name if self.cfg.get('preserve_output_structure',False) else self.cfg['output_path']/name)
            local=board/folder/name
            publish(local,data); publish(central,data)
            return 'done'

    def tick(self):
        now=time.monotonic()
        if now>=self.next_discovery:
            discovered=self.discover(); self.next_discovery=now+self.cfg['discovery_seconds']
        else: discovered=True
        for p,(future,sig) in list(self.pending.items()):
            if not future.done(): continue
            del self.pending[p]
            try:
                status=future.result(); self.remember(p,sig,status); self.retry.pop(p,None); self.observed.pop(p,None)
                self.done+=status=='done'; self.emit(status.upper()+': '+str(p))
            except Exception as e:
                self.errors+=1; self.retry[p]=now+self.cfg['retry_seconds']; self.emit('RETRY: '+str(p)+' | '+str(e))
        baseline_ok=discovered
        for reports_dir in sorted(self.test_report_dirs):
            board=reports_dir.parent
            try:
                try: folder_mtime=reports_dir.stat().st_mtime_ns
                except OSError as e:
                    baseline_ok=False; self.emit('SCAN ERROR: '+str(reports_dir)+' | '+str(e)); continue
                # On network shares, avoid reopening unchanged folders every poll.
                # Any newly observed file is still rechecked for stability below.
                candidates=[p for p in self.observed if p.parent==reports_dir]
                if self.folder_mtimes.get(reports_dir)==folder_mtime and not candidates: continue
                self.folder_mtimes[reports_dir]=folder_mtime
                with os.scandir(reports_dir) as entries:
                    for e in entries:
                        if not e.name.lower().endswith('.txt') or not e.is_file(follow_symlinks=False): continue
                        p=Path(e.path); st=e.stat(); sig=f'{st.st_size}:{st.st_mtime_ns}'
                        if self.initial and not self.cfg['process_existing']:
                            self.remember(p,sig,'baseline'); continue
                        previous=self.known.get(str(p),(None,''))
                        if previous[0]==sig and not (previous[1]=='baseline' and self.cfg['process_existing']): continue
                        old=self.observed.get(p)
                        if not old or old[0]!=sig: self.observed[p]=(sig,now); continue
                        if now-old[1]<self.cfg['stable_seconds'] or p in self.pending or self.retry.get(p,0)>now: continue
                        if len(self.pending)>=self.cfg['max_pending']: continue
                        self.pending[p]=(self.pool.submit(self.process,p,sig),sig)
            except OSError as e:
                baseline_ok=False; self.emit('SCAN ERROR: '+str(reports_dir)+' | '+str(e))
        if self.initial and baseline_ok:
            self.db.execute('INSERT OR IGNORE INTO meta VALUES (?)',(self.scope,)); self.initial=False
            self.emit('INITIAL SCAN COMPLETE (existing logs '+('queued after stabilization' if self.cfg['process_existing'] else 'recorded as baseline')+')')
        self.db.commit()

    def close(self):
        self.pool.shutdown(wait=True)
        for p,(future,sig) in self.pending.items():
            try: self.remember(p,sig,future.result())
            except Exception as e: self.emit('Pending retry on restart: '+str(e))
        self.db.commit(); self.db.close()

def main():
    ap=argparse.ArgumentParser(); ap.add_argument('--config',type=Path,default=HOME/'config.json'); ap.add_argument('--run-seconds',type=float,default=0); args=ap.parse_args()
    runtime=HOME/'runtime'; runtime.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(message)s',handlers=[logging.StreamHandler(),RotatingFileHandler(runtime/'server.log',maxBytes=5_000_000,backupCount=3,encoding='utf-8')])
    # A local control socket lets a new launch request a graceful stop of the old one.
    control=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
    try: control.bind(('127.0.0.1',48761))
    except OSError:
        cfg=load_config(args.config.resolve())
        if cfg.get('restart_on_run',True):
            try:
                with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sender: sender.sendto(b'STOP',('127.0.0.1',48761))
                for _ in range(300):
                    time.sleep(.1)
                    try: control.bind(('127.0.0.1',48761)); break
                    except OSError: continue
                else: raise SystemExit('Previous server did not stop in time. Close it manually and retry.')
            except OSError as e: raise SystemExit('Could not request previous server to stop: '+str(e))
        else: raise SystemExit('Another server instance is already running.')
    control.setblocking(False)
    # Prevent two processes racing on the same state/output configuration.
    lock=open(runtime/'server.lock','a+b'); lock.seek(0); lock.write(b'0'); lock.flush(); lock.seek(0)
    import msvcrt
    try: msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:
        control.close(); raise SystemExit('Another server instance is already running.')
    monitor=None
    try:
        cfg=load_config(args.config.resolve()); logging.info('ROOT %s | OUTPUT %s | FORMAT %s',cfg['root_path'],cfg['output_path'],cfg['format'])
        monitor=Monitor(cfg,runtime); logging.info('Server running. Ctrl+C or launching again requests a graceful restart.')
        deadline=time.monotonic()+args.run_seconds if args.run_seconds>0 else float('inf')
        heartbeat=0
        while time.monotonic()<deadline:
            try:
                if control.recvfrom(64)[0]==b'STOP':
                    logging.info('Restart requested; waiting for in-flight exports...'); break
            except BlockingIOError: pass
            monitor.tick()
            if time.monotonic()>=heartbeat:
                logging.info('STATUS boards=%d pending=%d completed=%d retry_events=%d',len(monitor.boards),len(monitor.pending),monitor.done,monitor.errors)
                heartbeat=time.monotonic()+60
            time.sleep(cfg['poll_seconds'])
    except KeyboardInterrupt: logging.info('Stopping; waiting for in-flight exports...')
    except Exception: logging.exception('Server stopped due to an error'); return 1
    finally:
        if monitor: monitor.close()
        lock.close(); control.close()
    return 0

if __name__=='__main__': raise SystemExit(main())
