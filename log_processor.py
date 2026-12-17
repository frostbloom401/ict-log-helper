"""Convert and publish individual log files, independently of discovery."""
import os
import time
import threading
import tempfile
import converter as engine

def signature(p):
    s=p.stat(); return f'{s.st_size}:{s.st_mtime_ns}'

def decode_log(raw):
    if raw.startswith(b'\xff\xfe'): encoding='utf-16-le'
    elif raw.startswith(b'\xfe\xff'): encoding='utf-16-be'
    elif raw.startswith(b'\xef\xbb\xbf'): encoding='utf-8-sig'
    else: encoding='latin-1'
    return raw.decode(encoding),encoding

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

class LogProcessor:
    def __init__(self, cfg, state, status):
        self.cfg=cfg; self.state=state; self.status=status
        self.cache={}; self.locks={}; self.guard=threading.Lock()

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
        sources=None
        if records and (board/'testplan').is_file():
            with self.guard: lock=self.locks.setdefault(board,threading.Lock())
            with lock: sources=self.source(board)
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

