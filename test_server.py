import sys, tempfile, time, json
sys.dont_write_bytecode=True
from pathlib import Path
from server import Monitor,load_config

LOG='{@BATCH|demo\n{@BTEST|SN|00\n{@BLOCK|r2|00\n{@A-JUM|0|3.6{@LIM2|6.01|0}}\n}\n}}\n'
def board(root,i):
    b=root/f'Company_{i%10}'/f'Board_{i}'
    (b/'TEST_REPORTS').mkdir(parents=True); (b/'analog').mkdir()
    (b/'testplan').write_text('sub Pre_Shorts\n test "analog/r2"\nsubend\n')
    (b/'analog/r2').write_text('connect s to "PG_PBUS"\nconnect i to "EN_P3V3"\njumper 6.01\n')
    return b
def drain(m,n,timeout=30):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        m.tick()
        if m.done>=n: return
        time.sleep(.01)
    raise AssertionError((m.done,n,m.errors))

def main():
    work=Path(__file__).parent/'work'; work.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        p=Path(tmp); root=p/'root'; root.mkdir(); boards=[board(root,i) for i in range(100)]
        cfg={'root_path':root,'output_path':p/'output','format':'txt','process_existing':False,'poll_seconds':.2,'discovery_seconds':1,'stable_seconds':.03,'workers':4,'max_pending':128,'retry_seconds':1,'source_cache_seconds':60}
        (boards[0]/'TEST_REPORTS/old.txt').write_text(LOG)
        messages=[]; m=Monitor(cfg,p/'state',messages.append); m.tick()
        assert not list((p/'output').rglob('*.txt'))
        start=time.monotonic()
        for b in boards: (b/'TEST_REPORTS/same_name.txt').write_text(LOG)
        drain(m,100)
        print(f'100 boards / 10 companies / 100 new logs: {time.monotonic()-start:.2f}s (local synthetic test)')
        assert len(list((p/'output').rglob('*.txt')))==100
        for b in boards:
            central=p/'output'/b.relative_to(root)/'same_name.txt'
            assert central.read_bytes()==(b/'TEST_REPORTS_FULL/same_name.txt').read_bytes()
            assert '|Pre_Shorts|PG_PBUS;EN_P3V3' in central.read_text()
        m.close()
        # Offline arrivals, restart deduplication, new board discovery.
        (boards[0]/'TEST_REPORTS/offline.txt').write_text(LOG)
        m=Monitor(cfg,p/'state',messages.append); drain(m,1); assert m.done==1
        new=board(root,101); (new/'TEST_REPORTS/new.txt').write_text(LOG); m.next_discovery=0; drain(m,2)
        # Partial writes do not publish; retry after completed write.
        partial=new/'TEST_REPORTS/partial.txt'; partial.write_text(LOG[:-4]); m.tick(); time.sleep(.05); m.tick(); time.sleep(.05); m.tick()
        assert not (new/'TEST_REPORTS_FULL/partial.txt').exists()
        partial.write_text(LOG); m.retry.clear(); drain(m,3)
        # A failed second destination must retry, without corrupting first copy.
        conflict=new/'TEST_REPORTS/conflict.txt'; conflict.write_text(LOG)
        target=p/'output'/new.relative_to(root)/'conflict.txt'; target.write_text('user data')
        m.tick(); time.sleep(.05); m.tick(); time.sleep(.05); m.tick()
        assert target.read_text()=='user data'; target.rename(target.with_suffix('.backup')); m.retry.clear(); drain(m,4)
        m.close()
        # Excel output and same two-destination guarantees.
        cfg.update(format='excel',root_path=new,output_path=p/'excel',process_existing=True)
        m=Monitor(cfg,p/'excel-state',messages.append); drain(m,3); m.close()
        import openpyxl
        for f in (p/'excel').glob('*.xlsx'):
            w=openpyxl.load_workbook(f,read_only=True); rows=list(w['Report'].values)
            assert len(rows[0])==9 and rows[1][-1]=='PG_PBUS;EN_P3V3'; w.close()
        print('PASS: baseline, both destinations, collisions, restart/offline, new boards, partial writes, retry, TXT + Excel')

if __name__=='__main__': main()
