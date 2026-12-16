"""Local, read-only status dashboard for the scanner and log processor."""
import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path(__file__).resolve().parent
PORT = 8765

class Status:
    def __init__(self):
        self.lock = threading.Lock()
        self.values = {}
        self.events = deque(maxlen=100)
        self.active = {}

    def update(self, **values):
        with self.lock:
            self.values.update(values)

    def event(self, kind, path, detail=''):
        with self.lock:
            self.events.appendleft(dict(time=time.strftime('%H:%M:%S'), kind=kind, path=str(path), detail=str(detail)))

    def working(self, path, stage=None):
        with self.lock:
            if stage is None:
                self.active.pop(str(path), None)
            else:
                self.active[str(path)] = stage

    def snapshot(self):
        with self.lock:
            result = dict(self.values, active=dict(self.active), events=list(self.events))
        try:
            file = HOME / 'runtime' / 'scanner_status.json'
            scanner = json.loads(file.read_text(encoding='utf-8'))
            scanner['age_seconds'] = round(time.time() - file.stat().st_mtime, 1)
        except (OSError, ValueError):
            scanner = {}
        result['scanner'] = scanner
        return result

PAGE = """<!doctype html>
<html lang="vi"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ICT Log Dashboard</title>
<style>
body{font:15px system-ui,sans-serif;background:#101827;color:#e5edf8;margin:0;padding:24px}
main{max-width:1200px;margin:auto}h1{margin:0 0 6px}h2{font-size:19px;margin-top:0}
small,.muted{color:#a3b4cc}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px;margin:20px 0}
section{background:#1b283c;border:1px solid #30445e;border-radius:12px;padding:18px;margin-bottom:16px}
.grid section{margin:0}.path{overflow-wrap:anywhere;font-family:Consolas,monospace;color:#9ed6ff}
.row{margin:10px 0}.pill{display:inline-block;border-radius:20px;padding:4px 10px;background:#284460}
table{width:100%;border-collapse:collapse;table-layout:fixed}td,th{text-align:left;padding:9px;border-bottom:1px solid #30445e;overflow-wrap:anywhere;vertical-align:top}
th:first-child,td:first-child{width:85px} .error{color:#ff9d9d}.done{color:#8ce4ad}
</style><main><h1>ICT Log Dashboard</h1><small>Theo dõi chỉ đọc · <span id="connection">Đang kết nối</span></small>
<div class="grid"><section><h2>Folder scanner</h2><div id="scanstate" class="pill">Chưa có trạng thái</div><div class="row">Thư mục hiện tại<div id="scanpath" class="path">—</div></div><div id="counts"></div></section>
<section><h2>Log processor</h2><div id="stats"></div><div class="row">Thư mục đang kiểm tra<div id="folder" class="path">—</div></div></section></div>
<section><h2>File đang xử lý</h2><div id="active"></div><h2>Hàng đợi</h2><div id="queued"></div></section>
<section><h2>Sự kiện gần đây</h2><table><thead><tr><th>Giờ</th><th>Trạng thái / đường dẫn</th></tr></thead><tbody id="events"></tbody></table></section></main>
<script>
const el=id=>document.getElementById(id);
const put=(id,s)=>el(id).textContent=s;
async function refresh(){
try{
const r=await fetch('/api/status',{cache:'no-store'});if(!r.ok)throw Error();
const s=await r.json(), c=s.scanner||{};
put('connection','Cập nhật '+new Date().toLocaleTimeString());
put('scanstate',c.phase ? c.phase+(c.age_seconds>30?' · lâu chưa cập nhật':''):'Chưa có trạng thái');
put('scanpath',c.path||'—');
put('counts','Visited: '+(c.visited??0)+' · Checked: '+(c.checked??0)+' · TEST_REPORTS: '+(c.found??0));
put('stats','Boards: '+(s.boards??0)+' · Pending: '+(s.pending??0)+' · Done: '+(s.done??0)+' · Errors: '+(s.errors??0));
put('folder',s.folder||'—');
el('active').replaceChildren();
for(const [p,stage] of Object.entries(s.active||{})){const d=document.createElement('div');d.className='row path';d.textContent=stage+' · '+p;el('active').append(d)}
if(!el('active').children.length)el('active').textContent='Không có file đang xử lý';
el('queued').replaceChildren();
for(const p of s.queued||[]){const d=document.createElement('div');d.className='row path';d.textContent=p;el('queued').append(d)}
if(!el('queued').children.length)el('queued').textContent='Không có file chờ';
el('events').replaceChildren();
for(const e of s.events||[]){const tr=document.createElement('tr'),t=document.createElement('td'),v=document.createElement('td');t.textContent=e.time;v.textContent=e.kind+' · '+e.path+(e.detail?' · '+e.detail:'');v.className=e.kind==='ERROR'?'error':e.kind==='DONE'?'done':'';tr.append(t,v);el('events').append(tr)}
}catch(e){put('connection','Mất kết nối')}
}
refresh();setInterval(refresh,2000);
</script></html>"""

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/':
            body, content = PAGE.encode('utf-8'), 'text/html; charset=utf-8'
        elif self.path == '/api/status':
            body, content = json.dumps(self.server.status.snapshot(), ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8'
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', content)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

def start(status):
    server = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    server.status = status
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
