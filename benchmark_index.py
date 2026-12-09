"""Benchmark the actual index worker; never modify the application's cache."""
import argparse
import hashlib
from pathlib import Path
import tempfile
import time
import putty_replay as app


def run_index(path,params,percent,folder,reference):
    folder.mkdir(parents=True,exist_ok=True);cp=folder/'checkpoints';cp.mkdir()
    stat=path.stat();batch=int(params['batch']);total=stat.st_size
    step=max(batch,((total*percent+100*batch-1)//(100*batch))*batch)
    args={'path':str(path.resolve()),'params':params,'total':total,'signature':[total,stat.st_mtime_ns],
          'base':str(folder/'index'),'cp_dir':str(cp),'cp_pct':percent,'cp_step':step,
          'reference_index':reference}
    began=time.perf_counter();app.index_worker(args);elapsed=time.perf_counter()-began
    progress=app.read_progress(folder/'index.progress.json')
    result={'seconds':elapsed,'frame':progress['frame'],'checkpoints':{p.stem:hashlib.sha256(p.read_bytes()).hexdigest() for p in cp.glob('*.cp')}}
    print(f'{"Reference" if reference else "Lazy comparison"}: {app.human_size(total)} in {elapsed:.3f} s; {total/max(elapsed,.001)/1048576:.3f} MiB/s; {result["frame"]} frames; {len(result["checkpoints"])} checkpoints',flush=True)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('log',type=Path);p.add_argument('--cols',type=int,default=237);p.add_argument('--rows',type=int,default=64);p.add_argument('--batch',type=int,default=32768);p.add_argument('--encoding',default='utf-8');p.add_argument('--checkpoints',type=int,default=5);p.add_argument('--vim',action='store_true');p.add_argument('--no-dec-graphics',action='store_true');p.add_argument('--compare-reference',action='store_true');p.add_argument('--reference-only',action='store_true');a=p.parse_args()
    if a.batch<=0 or not 0<=a.checkpoints<=100 or a.cols<1 or a.rows<1:p.error('Invalid geometry, interval or checkpoint percentage')
    if a.compare_reference and a.reference_only:p.error('Choose only one reference option')
    params={'cols':str(a.cols),'rows':str(a.rows),'enc':a.encoding,'batch':str(a.batch),'graphics':not a.no_dec_graphics,'auto_geometry':False,'vim':a.vim}
    with tempfile.TemporaryDirectory(prefix='tlr-index-benchmark-') as d:
        d=Path(d);fast=run_index(a.log,params,a.checkpoints,d/'first',a.reference_only)
        if a.compare_reference:
            ref=run_index(a.log,params,a.checkpoints,d/'reference',True)
            equal=fast['frame']==ref['frame'] and fast['checkpoints']==ref['checkpoints']
            print('Final frame count and checkpoint offsets/SHA-256 identical: '+('YES' if equal else 'NO'))
            print(f'Index speedup: {ref["seconds"]/max(fast["seconds"],.001):.2f}x')
            if not equal:return 1
    return 0
if __name__=='__main__':raise SystemExit(main())
