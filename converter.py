"""Offline i3070 report converter. Python 3.10+, standard library only."""
import re, os, zipfile, tempfile, threading, queue, argparse, sys
if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')
from pathlib import Path
from xml.sax.saxutils import escape
from dataclasses import dataclass, field

HEADERS = ['TestFileName','Value','TestResult','Type','Nominal','Tol+','Tol-','Unit','Node']
def read(p): return p.read_bytes().decode('utf-8-sig', errors='replace')
def key(s): return s.replace('\\','/').split('/')[-1].casefold()
def number(s):
    try: return float(s)
    except (ValueError, TypeError): return s or ''

@dataclass
class Record:
    tag: str
    fields: list
    children: list = field(default_factory=list)

def parse(text):
    roots=[]; stack=[]
    for m in re.finditer(r'\{@([^{}]*?)(?=[{}])|}', text):
        if m.group() == '}':
            if not stack: raise ValueError('Unbalanced closing brace')
            stack.pop()
        else:
            parts=m[1].strip().split('|'); r=Record(parts[0],parts[1:])
            (stack[-1].children if stack else roots).append(r); stack.append(r)
    if stack: raise ValueError('Incomplete log: unclosed records')
    return roots

class Sources:
    def __init__(self, root):
        self.root=root; self.tests={}; self.groups={}; self.cache={}
        self.pin_nets={}
        board=root/'board'
        if board.is_file():
            net=''
            for line in read(board).splitlines():
                line=line.split('!')[0].rstrip()
                header=re.fullmatch(r'  (\S+)',line)
                if header: net=header[1].strip('";')
                pin=re.fullmatch(r'\s{4,}([\w%]+)\.([\w]+)\s*;?',line)
                if pin and net: self.pin_nets.setdefault((pin[1].upper(),pin[2].upper()),set()).add(net)
        routines={}; current=''
        for line in read(root/'testplan').splitlines():
            line=line.split('!')[0].strip()
            m=re.match(r'sub\s+(\w+)',line,re.I)
            if m: current=m[1]; routines.setdefault(current,[])
            if current: routines[current].append(line)
            if re.match(r'subend',line,re.I): current=''
        for group, lines in routines.items():
            for line in lines:
                m=re.search(r'(?:^test\s+|call\s+Tup\s*\(\s*)"([^"]+)"',line,re.I)
                if m:
                    path=m[1]; self.tests.setdefault(key(path),set()).add(path)
                    self.groups.setdefault(key(path),set()).add(group)
        # Preserve explicitly named nested helper ownership; ambiguous calls are disclosed.
        for folder in ('analog','digital','mixed'):
            d=root/folder
            if d.exists():
                for p in d.iterdir():
                    if p.is_file() and not p.suffix and not p.name.endswith('~'):
                        self.tests.setdefault(key(p.name),set()).add(folder+'/'+p.name)

    def lookup(self, name, sub):
        k=key(name); paths=self.tests.get(k,set())
        if not paths and '%' in k: k=k.split('%',1)[1]; paths=self.tests.get(k,set())
        groups=self.groups.get(k,set()); group=' / '.join(sorted(groups)) or 'UNRESOLVED'
        notes=[]
        if len(groups)>1: notes.append('Multiple possible groups: '+group)
        if not groups: notes.append('No literal testplan group mapping')
        if len(paths)!=1: return group,'','',notes+['Missing or ambiguous test source']
        path=self.root/next(iter(paths))
        if not path.is_file(): return group,'','',notes+['Source file missing']
        if path not in self.cache: self.cache[path]=read(path)
        src=self.cache[path]; selected=src
        if sub:
            sections=list(re.finditer(r'^\s*subtest\s+"([^"]+)"(.*?)(?=^\s*end subtest)',src,re.I|re.M|re.S))
            match=[m[2] for m in sections if m[1].casefold()==sub.casefold()]
            if match: selected=match[0]
            elif sections: return group,'','',notes+['Subtest source not matched; nodes omitted']
        nodes=[]
        for line in selected.splitlines():
            line=line.split('!')[0]
            ground=re.match(r'\s*connect\s+(\w+)\s+to\s+ground\b',line,re.I)
            if ground:
                nodes.append(ground[1].upper()+': GROUND (tester reference)'); continue
            explicit=re.match(r'\s*connect\s+(\w+)\s+to\s+device\s+"([^"]+)"\s+pins\s+(.*)',line,re.I)
            if explicit:
                line='connect '+explicit[1]+' to pins '+explicit[3]
            m=re.match(r'\s*connect\s+(\w+)\s+to\s+(?:(nodes|pins)\s+)?(.*)',line,re.I)
            if m:
                targets=re.findall(r'"([^"]+)"|\b(\d+)\b',m[3])
                for quoted,numeric in targets:
                    node=quoted or numeric
                    if (m[2] or '').lower()=='pins':
                        device=explicit[2].upper() if explicit else path.name.split('%')[0].upper()
                        nets=self.pin_nets.get((device,node.upper()),set())
                        # Never equate S to S1/S2/S3 without an explicit pin alias.
                        if len(nets)==1: node=device+'.'+node+' -> '+next(iter(nets))
                        else:
                            node='UNRESOLVED: '+device+'.'+node
                            notes.append('Pin-to-net mapping missing or ambiguous: '+node)
                    label=m[1].upper()+': '+node
                    if label not in nodes: nodes.append(label)
        if not nodes: notes.append('No explicit connect nodes found')
        unit=''
        if re.search(r'\bdetector\s+dcv\b',selected,re.I): unit='V'
        return group,'; '.join(nodes),unit,notes

def plain_nodes(nodes):
    result=[]
    for node in nodes.split('; '):
        if not node: continue
        node=re.sub(r'^\w+:\s*','',node)
        if ' -> ' in node: node=node.split(' -> ',1)[1]
        if node not in result: result.append(node)
    return result

def convert_rows(records, sources):
    rows=[]; issues=[]
    units={'A-RES':'Ohm','A-JUM':'Ohm','A-CAP':'F','A-IND':'H','A-DIO':'V','A-ZEN':'V'}
    def walk(r, block=''):
        if r.tag=='BLOCK': block=r.fields[0]
        f=r.fields
        if r.tag.startswith('A-') or r.tag in ('D-T','PF','TS','TJET','BS-CON'):
            name=block; sub=''; value=''; status=''; nominal=hi=lo=''
            if r.tag.startswith('A-'):
                status=f[0] if f else ''; value=number(f[1]) if len(f)>1 else ''
                sub=f[2] if len(f)>2 else ''
            elif r.tag=='D-T':
                status=f[0] if f else ''; name=name or (f[4] if len(f)>4 else '')
                sub=f[4] if len(f)>4 and block and f[4]!=block else ''
            elif r.tag in ('TS','TJET'):
                status=f[0] if f else ''; name=name or (f[4] if r.tag=='TS' and len(f)>4 else (f[2] if len(f)>2 else r.tag))
            else:
                name=name or (f[0] if f else r.tag); status=f[1] if len(f)>1 else ''
            for c in r.children:
                if c.tag=='LIM2' and len(c.fields)>=2: hi,lo=map(number,c.fields[:2])
                if c.tag=='LIM3' and len(c.fields)>=3: nominal,hi,lo=map(number,c.fields[:3])
            group,nodes,unit,notes=sources.lookup(name,sub)
            result='PASS' if status and set(status)=={'0'} else ('FAIL ('+status+')' if status.isdigit() else 'UNKNOWN')
            rows.append([name,value,result,group,nominal,hi,lo,units.get(r.tag,unit),';'.join(plain_nodes(nodes))])
            for note in notes: issues.append([len(rows)+1,name,sub,note])
        for c in r.children: walk(c,block)
    for r in records: walk(r)
    return rows,issues

def xlsx(path, sheets):
    """Write portable OOXML without requiring Excel or third-party packages."""
    ns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    def cell(col,row,v):
        n=col; letters=''
        while n: n,a=divmod(n-1,26); letters=chr(65+a)+letters
        ref=letters+str(row); style=' s="1"' if row==1 else ''
        if isinstance(v,(int,float)): return f'<c r="{ref}"{style}><v>{v}</v></c>'
        v=re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]','',str(v))[:32767]
        return f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{escape(v)}</t></is></c>'
    with zipfile.ZipFile(path,'w',zipfile.ZIP_DEFLATED) as z:
        overrides=''.join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(1,len(sheets)+1))
        z.writestr('[Content_Types].xml','<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'+overrides+'</Types>')
        z.writestr('_rels/.rels','<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr('xl/workbook.xml',f'<workbook xmlns="{ns}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'+''.join(f'<sheet name="{escape(name)}" sheetId="{i}" r:id="rId{i}"/>' for i,(name,_) in enumerate(sheets,1))+'</sheets></workbook>')
        z.writestr('xl/_rels/workbook.xml.rels','<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'+''.join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in range(1,len(sheets)+1))+f'<Relationship Id="rId{len(sheets)+1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
        z.writestr('xl/styles.xml',f'<styleSheet xmlns="{ns}"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills><borders count="1"><border/></borders><cellStyleXfs count="1"><xf/></cellStyleXfs><cellXfs count="2"><xf xfId="0"/><xf fontId="1" applyFont="1" xfId="0"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
        for i,(_,data) in enumerate(sheets,1):
            body=''.join(f'<row r="{j}">'+''.join(cell(k,j,v) for k,v in enumerate(row,1))+'</row>' for j,row in enumerate(data,1))
            z.writestr(f'xl/worksheets/sheet{i}.xml',f'<worksheet xmlns="{ns}"><sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><cols><col min="1" max="8" width="22" customWidth="1"/><col min="9" max="9" width="70" customWidth="1"/></cols><sheetData>{body}</sheetData></worksheet>')

def output_folder(root, mode, format='txt'):
    if mode not in ('both','pass','fail'): raise ValueError('Invalid export mode')
    base=Path(root)/('TEST_REPORTS_FULL' if format=='txt' else 'TEST_REPORTS_EXCEL')
    return base if mode=='both' else base/mode.upper()

def board_result(text):
    # Last board-test record represents the final attempt in this log.
    statuses=re.findall(r'\{@BTEST\|[^|]*\|([^|{}]*)',text)
    if not statuses or not statuses[-1].strip().isdigit(): return 'unknown'
    return 'pass' if int(statuses[-1].strip())==0 else 'fail'

def enrich_txt(text, sources):
    records=parse(text)
    blocks=[]
    def walk(r):
        if r.tag=='BLOCK': blocks.append(r)
        for c in r.children: walk(c)
    for r in records: walk(r)
    metadata=[]
    for block in blocks:
        subs=[c.fields[2] for c in block.children if c.tag.startswith('A-') and len(c.fields)>2] or ['']
        groups=[]; nets=[]
        for sub in subs:
            group,nodes,_,_=sources.lookup(block.fields[0],sub)
            if group not in groups: groups.append(group)
            for node in plain_nodes(nodes):
                if node not in nets: nets.append(node)
        def safe(v): return v.replace('|','/').replace('{','(').replace('}',')').replace('\n',' ')
        metadata.append('|'+safe(' / '.join(groups))+'|'+safe(';'.join(nets)))
    index=iter(metadata)
    return re.sub(r'(\{@BLOCK\|[^{}\r\n]*?)(?=[\r\n{}])',lambda m:m[1]+next(index),text)

def run(root, emit=print, mode='both', format='txt'):
    if format not in ('txt','excel'): raise ValueError('Invalid output format')
    root=Path(str(root).strip().strip('"')).resolve()
    if not (root/'testplan').is_file() or not (root/'TEST_REPORTS').is_dir(): raise ValueError('Folder must contain testplan and TEST_REPORTS')
    sources=Sources(root); out=output_folder(root,mode,format); out.mkdir(parents=True,exist_ok=True)
    counts={'created':0,'skipped':0,'errors':0}
    for log in sorted((root/'TEST_REPORTS').iterdir()):
        if not log.is_file(): continue
        text=read(log)
        if '{@BTEST|' not in text: continue
        if mode!='both' and board_result(text)!=mode:
            emit('FILTERED '+log.name+' ('+board_result(text).upper()+')'); continue
        dest=out/(log.name if format=='txt' else log.stem+'.xlsx')
        if dest.exists(): counts['skipped']+=1; emit('SKIP '+dest.name); continue
        temp=None
        try:
            if format=='txt':
                # latin-1 round trip preserves every original byte outside BLOCK headers.
                enriched=enrich_txt(log.read_bytes().decode('latin-1'),sources)
                fd,temp=tempfile.mkstemp(prefix='.report-',suffix='.txt',dir=out); os.close(fd)
                Path(temp).write_bytes(enriched.encode('latin-1'))
                if dest.exists(): raise FileExistsError(dest)
                os.rename(temp,dest); temp=None; counts['created']+=1; emit('OK '+dest.name)
                continue
            rows,issues=convert_rows(parse(text),sources)
            if not rows: raise ValueError('No supported test records')
            notes=[['Property','Value'],['Source log',str(log)],['Source testplan',str(root/'testplan')],['Limits','Tol+ = absolute upper limit; Tol- = absolute lower limit (not percentages).'],['Units','Values and limits stay in base units; no engineering-prefix scaling.'],['Nodes','Unique net names separated by semicolons, as in TXT output; unresolved pins remain explicit.'],['Mapping','Multiple groups are listed; unresolved source mappings appear in Mapping issues.'],['Coverage','Report includes analog, digital, pins, shorts summary, TestJet and boundary-scan summary; raw details retained below.']]
            raw=[['Line','Original log']]+[[i,l] for i,l in enumerate(text.splitlines(),1)]
            fd,temp=tempfile.mkstemp(prefix='.report-',suffix='.xlsx',dir=out); os.close(fd)
            xlsx(temp,[('Report',[HEADERS]+rows),('Mapping issues',[['Excel row','Test','Subtest','Issue']]+issues),('Info',notes),('Raw log',raw)])
            # Windows rename refuses an existing target, including a concurrent export.
            if dest.exists(): raise FileExistsError(dest)
            os.rename(temp,dest); temp=None; counts['created']+=1; emit(f'OK {dest.name}: {len(rows)} rows, {len(issues)} mapping notes')
        except Exception as e: counts['errors']+=1; emit('ERROR '+log.name+': '+str(e))
        finally:
            if temp and os.path.exists(temp): os.unlink(temp)
    emit(f"Completed: {counts['created']} {format.upper()} files created; {counts['skipped']} existing files skipped; {counts['errors']} errors.")
    if counts['skipped'] and not counts['created'] and not counts['errors']:
        emit('Output files already exist. Click Open output folder to view them.')
    emit('Output folder: '+str(out))
    return counts

def gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    win=tk.Tk(); win.title('ICT Report Helper'); win.geometry('920x580')
    box=ttk.Frame(win,padding=18); box.pack(fill='both',expand=True)
    ttk.Label(box,text='Board folder (contains testplan and TEST_REPORTS)').pack(anchor='w')
    path=tk.StringVar(); bar=ttk.Frame(box); bar.pack(fill='x',pady=8)
    ttk.Entry(bar,textvariable=path).pack(side='left',fill='x',expand=True)
    ttk.Button(bar,text='Browse...',command=lambda:path.set(filedialog.askdirectory() or path.get())).pack(side='right')
    mode=tk.StringVar(value='both')
    choices=ttk.Frame(box); choices.pack(fill='x',pady=6)
    toggles=[]
    format=tk.StringVar(value='txt')
    for label,value in [('TXT','txt'),('Excel','excel')]:
        toggle=ttk.Radiobutton(choices,text=label,value=value,variable=format)
        toggle.pack(side='left',padx=8); toggles.append(toggle)
    for label,value in [('Both','both'),('Pass Only','pass'),('Fail Only','fail')]:
        toggle=ttk.Radiobutton(choices,text=label,value=value,variable=mode)
        toggle.pack(side='left',padx=8); toggles.append(toggle)
    output_hint=tk.StringVar()
    def update_hint(*_):
        output_hint.set('Output: '+str(output_folder('',mode.get(),format.get()))+'. Existing files will be skipped.')
    mode.trace_add('write',update_hint); format.trace_add('write',update_hint); update_hint()
    ttk.Label(box,textvariable=output_hint).pack(anchor='w')
    status=tk.StringVar(value='Ready')
    ttk.Label(box,textvariable=status).pack(anchor='w')
    actions=ttk.Frame(box); actions.pack(fill='x',pady=8)
    log=tk.Text(box,wrap='word',height=10); log.pack(fill='both',expand=True,pady=12)
    q=queue.Queue()
    def start():
        value=path.get(); selected=mode.get(); selected_format=format.get(); button.config(state='disabled'); status.set('Processing...'); log.delete('1.0','end')
        for toggle in toggles: toggle.config(state='disabled')
        def work():
            try: run(value,q.put,selected,selected_format)
            except Exception as e: q.put('ERROR: '+str(e))
            finally: q.put(None)
        threading.Thread(target=work,daemon=True).start()
    def open_output():
        target=output_folder(path.get().strip().strip('"'),mode.get(),format.get())
        if not target.is_dir():
            messagebox.showinfo('Output folder','No output folder found. Select a board folder and create reports first.'); return
        try: os.startfile(str(target.resolve()))
        except OSError as e: messagebox.showerror('Cannot open folder',str(e))
    ttk.Button(actions,text='Open output folder',command=open_output).pack(side='left')
    button=ttk.Button(actions,text='Create reports',command=start); button.pack(side='right')
    def poll():
        while not q.empty():
            item=q.get()
            if item is None:
                button.config(state='normal'); status.set('Finished. See the messages below for results.')
                for toggle in toggles: toggle.config(state='normal')
            else: log.insert('end',item+'\n'); log.see('end')
        win.after(100,poll)
    poll(); win.mainloop()

if __name__=='__main__':
    ap=argparse.ArgumentParser(); ap.add_argument('--folder'); ap.add_argument('--mode',choices=['both','pass','fail'],default='both'); ap.add_argument('--format',choices=['txt','excel'],default='txt'); args=ap.parse_args()
    if args.folder: run(args.folder,mode=args.mode,format=args.format)
    else: gui()
