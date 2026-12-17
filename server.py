"""Portable polling service. All application state stays beside this file/exe."""
import os, sys, json, time, sqlite3, hashlib, logging, argparse, socket
from pathlib import Path
from logging.handlers import RotatingFileHandler
import dashboard
from log_pipeline import LogPipeline
from log_processor import LogProcessor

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
    for name,default,minimum,maximum in [('poll_seconds',2,.2,3600),('discovery_seconds',60,1,86400),('log_refresh_seconds',10,1,86400),('discovery_workers',8,1,32),('stable_seconds',3,0,3600),('retry_seconds',15,1,3600),('workers',4,1,32),('max_pending',128,1,10000),('source_cache_seconds',60,0,86400)]:
        cfg[name]=cfg.get(name,default)
        if not isinstance(cfg[name],(int,float)) or not minimum<=cfg[name]<=maximum: raise ValueError('Invalid '+name)
    cfg['workers']=int(cfg['workers']); cfg['max_pending']=int(cfg['max_pending']); cfg['discovery_workers']=int(cfg['discovery_workers'])
    if not isinstance(cfg['process_existing'],bool): raise ValueError('process_existing must be true or false')
    if not isinstance(cfg['preserve_output_structure'],bool): raise ValueError('preserve_output_structure must be true or false')
    cfg.setdefault('restart_on_run',True)
    if not isinstance(cfg['restart_on_run'],bool): raise ValueError('restart_on_run must be true or false')
    if not cfg['root_path'].is_dir(): raise ValueError('root_path is unavailable: '+str(cfg['root_path']))
    if cfg['output_path']==cfg['root_path']: raise ValueError('output_path must not equal root_path')
    return cfg

def within_root(path,root):
    try:
        return os.path.commonpath((os.path.normcase(os.path.abspath(path)),os.path.normcase(os.path.abspath(root))))==os.path.normcase(os.path.abspath(root))
    except ValueError:
        return False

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
        self.boards=set()
        self.test_report_dirs=set(); self.registry_path=HOME/'test_reports_index.txt'
        self.registry_mtime=None; self.registry_count=-1; self.registry_complete=False
        self.done=0; self.errors=0; self.started=time.monotonic()
        self.processor=LogProcessor(cfg,self.state,self.status)
        self.pipeline=LogPipeline(cfg,self.known,self.processor.process,self.status,self.emit)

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
        paths=[]; seen=set()
        for line in lines[1:] if header else lines:
            value=line.strip()
            if value and within_root(value,self.cfg['root_path']) and Path(value).name.casefold()=='test_reports' and Path(value) not in seen:
                paths.append(Path(value)); seen.add(Path(value))
        self.test_report_dirs=paths
        self.pipeline.set_folders(paths)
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

    def tick(self):
        self.load_registry()
        self.drain_results()
        active=self.status.active_paths()
        outstanding=self.pipeline.snapshot()
        self.status.update(boards=len(self.boards),pending=len(outstanding),done=self.done,errors=self.errors,
                           queued=[p for p in outstanding if p not in active])
        self.db.commit()

    def drain_results(self):
        import queue
        while True:
            try: p,sig,status,error=self.pipeline.results.get_nowait()
            except queue.Empty: break
            self.pipeline.acknowledge(p,sig,status,error)
            if error is not None:
                self.errors+=1; self.emit('RETRY: '+str(p)+' | '+str(error))
                self.status.event('ERROR',p,error)
                continue
            self.remember(p,sig,status)
            if status=='done':
                self.done+=1; self.emit('NEW LOG: '+p.name)
                self.status.event('DONE',p)

    def close(self):
        self.pipeline.close()
        self.drain_results()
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
                logging.info('STATUS boards=%d pending=%d completed=%d retry_events=%d',len(monitor.boards),len(monitor.pipeline.snapshot()),monitor.done,monitor.errors)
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
