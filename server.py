"""Portable polling service. All application state stays beside this file/exe."""
import os, sys, json, time, sqlite3, hashlib, logging, threading, tempfile, argparse, signal, socket
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
import converter as engine
import dashboard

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

def decode_log(raw):
    if raw.startswith(b'\xff\xfe'): encoding='utf-16-le'
    elif raw.startswith(b'\xfe\xff'): encoding='utf-16-be'
    elif raw.startswith(b'\xef\xbb\xbf'): encoding='utf-8-sig'
    else: encoding='latin-1'
    return raw.decode(encoding),encoding

def within_root(path,root):
    try:
        return os.path.commonpath((os.path.normcase(os.path.abspath(path)),os.path.normcase(os.path.abspath(root))))==os.path.normcase(os.path.abspath(root))
    except ValueError:
        return False

def publish(path,data):
    """Create missing output without overwriting an existing file."""
    path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists(): return
    fd,tmp=tempfile.mkstemp(prefix='.ict-',suffix='.tmp',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f: f.write(data); f.flush(); os.fsync(f.fileno())
        try: os.rename(tmp,path)
        except FileExistsError: pass
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

class Monitor:
    def __init__(self,cfg,state,emit=logging.info,status=None):
        self.status=status or dashboard.Status()
        self.cfg=cfg; self.emit=emit; self.state=Path(state); self.state.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(self.state/'state.sqlite3'); self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('CREATE TABLE IF NOT EXISTS files (scope TEXT, path TEXT, sig TEXT, status TEXT, PRIMARY KEY(scope,path))')
        self.db.execute('CREATE TABLE IF NOT EXISTS meta (scope TEXT PRIMARY KEY)')
        self.scope=hashlib.sha256((str(cfg['root_path']).casefold()+'|'+str(cfg['output_path']).casefold()+'|'+cfg['format']).encode()).hexdigest()
        self.initial=self.db.execute('SELECT 1 FROM meta WHERE scope=?',(self.scope,)).fetchone() is None
        self.known={p:(s,status) for p,s,status in self.db.execute('SELECT path,sig,status FROM files WHERE scope=?',(self.scope,))}
        self.pool=ThreadPoolExecutor(max_workers=cfg['workers']); self.pending={}; self.observed={}; self.retry={}
        self.boards=set(); self.cache={}; self.locks={}; self.guard=threading.Lock()
        self.test_report_dirs=set(); self.registry_path=HOME/'test_reports_index.txt'
        self.registry_mtime=None; self.registry_count=-1; self.registry_complete=False
        self.folder_mtimes={}; self.folder_scanned_at={}
        self.done=0; self.errors=0; self.started=time.monotonic()

    def load_registry(self):
        try:
            stat=self.registry_path.stat(); stamp=(stat.st_mtime_ns,stat.st_size)
        except OSError as e:
            self.emit(f"INDEX WAIT: cannot access {self.registry_path} | {e}")
            return False
        if stamp==getattr(self,'registry_mtime',None): return self.registry_complete
        try:
            lines=self.registry_path.read_text(encoding='utf-8-sig').splitlines()
        except OSError as e:
            self.emit(f"INDEX READ ERROR: {e}")
            return False
        header=lines[0] if lines and lines[0].startswith('#') else ''
        paths=set()
        for line in lines[1:] if header else lines:
            value=line.strip()
            if value and within_root(value,self.cfg['root_path']) and Path(value).name.casefold()=='test_reports': paths.add(Path(value))
        self.test_report_dirs=paths
        self.boards={p.parent for p in paths}
        was_complete=self.registry_complete
        self.registry_complete='status=complete' in header or 'status=complete_with_errors' in header
        self.registry_mtime=stamp
        if len(paths)!=getattr(self,'registry_count',-1) or self.registry_complete!=was_complete:
            self.emit(f"INDEX UPDATE: status={'complete' if self.registry_complete else 'scanning'}; {len(paths)} TEST_REPORTS folders loaded from {self.registry_path}")
            self.registry_count=len(paths)
        return self.registry_complete

    def remember(self,p,s,status):
        self.known[str(p)]=(s,status)
        self.db.execute('INSERT OR REPLACE INTO files VALUES (?,?,?,?)',(self.scope,str(p),s,status))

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
        self.status.working(p,'Processing')
        try:
            return self._process(p,sig)
        finally:
            self.status.working(p)

    def _process(self,p,sig):
        board=p.parent.parent
        with self.guard: lock=self.locks.setdefault(board,threading.Lock())
        # Serialize only within a board; different boards convert concurrently.
        with lock:
            if signature(p)!=sig: raise ValueError('Source changed before reading')
            raw=p.read_bytes()
            if signature(p)!=sig: raise ValueError('Source changed while reading')
            text,encoding=decode_log(raw)
            # Files without supported records are still exported in their original form.
            try: records=engine.parse(text) if '{@' in text and text.rstrip().endswith('}') else []
            except ValueError: records=[]
            name=p.name if self.cfg['format']=='txt' else p.stem+'.xlsx'
            folder='TEST_REPORTS_FULL' if self.cfg['format']=='txt' else 'TEST_REPORTS_EXCEL'
            relative=board.relative_to(self.cfg['root_path'])
            central=(self.cfg['output_path']/relative/name if self.cfg.get('preserve_output_structure',False) else self.cfg['output_path']/name)
            local=board/folder/name
            # Both destinations must exist before this log can be skipped.
            if local.exists() and central.exists(): return 'exists'
            sources=self.source(board) if records and (board/'testplan').is_file() else None
            if self.cfg['format']=='txt':
                data=raw
                if sources and '{@BLOCK|' in text:
                    try: data=engine.enrich_txt(text,sources).encode(encoding)
                    except (ValueError,IndexError,StopIteration,UnicodeEncodeError): data=raw
            else:
                try: rows,issues=engine.convert_rows(records,sources) if sources else ([],[])
                except (ValueError,IndexError): rows,issues=[],[]
                report=[['Report'],['No supported measurements; see Raw log.']] if not rows else [engine.HEADERS]+rows
                fd,tmp=tempfile.mkstemp(suffix='.xlsx',dir=self.state); os.close(fd)
                try:
                    engine.xlsx(tmp,[('Report',report),('Mapping issues',[['Excel row','Test','Subtest','Issue']]+issues),('Info',[['Property','Value'],['Source log',str(p)],['Limits','Tol+ / Tol- are absolute upper/lower limits. Base units retained.'],['Nodes','Unique net names; unresolved source mappings remain explicit.']]),('Raw log',[['Line','Original log']]+[[i,l] for i,l in enumerate(text.splitlines(),1)])])
                    # Normalize ZIP timestamps so retries produce identical bytes.
                    import io,zipfile
                    buf=io.BytesIO()
                    with zipfile.ZipFile(tmp) as z, zipfile.ZipFile(buf,'w',zipfile.ZIP_DEFLATED) as out:
                        for n in z.namelist():
                            info=zipfile.ZipInfo(n,(2000,1,1,0,0,0)); info.compress_type=zipfile.ZIP_DEFLATED; out.writestr(info,z.read(n))
                    data=buf.getvalue()
                finally: os.unlink(tmp)
            if signature(p)!=sig: raise ValueError('Source changed during conversion')
            try:
                publish(local,data); publish(central,data)
            except FileExistsError:
                return 'exists'
            return 'done'

    def tick(self):
        now=time.monotonic()
        registry_complete=self.load_registry()
        for p,(future,sig) in list(self.pending.items()):
            if not future.done(): continue
            del self.pending[p]
            try:
                status=future.result(); self.remember(p,sig,status); self.retry.pop(p,None); self.observed.pop(p,None)
                if status=='done':
                    self.done+=1; self.emit('NEW LOG: '+p.name)
                    self.status.event('DONE',p)
                elif status!='exists': self.emit(status.upper()+': '+str(p))
            except Exception as e:
                self.errors+=1; self.retry[p]=now+self.cfg['retry_seconds']; self.emit('RETRY: '+str(p)+' | '+str(e))
                self.status.event('ERROR',p,e)
        baseline_ok=registry_complete
        for reports_dir in sorted(self.test_report_dirs):
            self.status.update(folder=str(reports_dir), phase='Checking reports')
            board=reports_dir.parent
            try:
                try: folder_mtime=reports_dir.stat().st_mtime_ns
                except OSError as e:
                    baseline_ok=False; self.emit('SCAN ERROR: '+str(reports_dir)+' | '+str(e)); continue
                # On network shares, avoid reopening unchanged folders every poll.
                # Any newly observed file is still rechecked for stability below.
                candidates=[p for p in self.observed if p.parent==reports_dir]
                last_scan=self.folder_scanned_at.get(reports_dir,0)
                refresh_due=now-last_scan>=self.cfg['discovery_seconds']
                if self.folder_mtimes.get(reports_dir)==folder_mtime and not candidates and not refresh_due: continue
                self.folder_mtimes[reports_dir]=folder_mtime
                self.folder_scanned_at[reports_dir]=now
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
                        self.status.event('QUEUED',p)
                        self.status.update(pending=len(self.pending))
            except OSError as e:
                baseline_ok=False; self.emit('SCAN ERROR: '+str(reports_dir)+' | '+str(e))
        if self.initial and baseline_ok:
            self.db.execute('INSERT OR IGNORE INTO meta VALUES (?)',(self.scope,)); self.initial=False
            self.emit('INITIAL SCAN COMPLETE (existing logs '+('queued after stabilization' if self.cfg['process_existing'] else 'recorded as baseline')+')')
        self.db.commit()
        self.status.update(boards=len(self.boards),pending=len(self.pending),done=self.done,errors=self.errors,
                           phase='Waiting for next poll', queued=[str(p) for p in self.pending if str(p) not in self.status.snapshot()['active']])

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
    monitor=None; web=None
    try:
        cfg=load_config(args.config.resolve()); logging.info('ROOT %s | OUTPUT %s | FORMAT %s',cfg['root_path'],cfg['output_path'],cfg['format'])
        # The server lock is held and configuration is valid. Rebuild tracking
        # from the indexed logs on every launch; exported files remain intact.
        state_path=runtime/'state.sqlite3'
        for path in (state_path,Path(str(state_path)+'-wal'),Path(str(state_path)+'-shm')):
            path.unlink(missing_ok=True)
        cfg['process_existing']=True
        logging.info('Tracking state reset; checking all existing logs against outputs.')
        monitor=Monitor(cfg,runtime); logging.info('Server running. Ctrl+C or launching again requests a graceful restart.')
        try:
            web=dashboard.start(monitor.status)
            logging.info('Dashboard: http://127.0.0.1:%d',dashboard.PORT)
        except OSError as e: logging.warning('Dashboard unavailable: %s',e)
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
        if web: web.shutdown(); web.server_close()
        if monitor: monitor.close()
        lock.close(); control.close()
    return 0

if __name__=='__main__': raise SystemExit(main())
