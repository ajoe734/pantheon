import sys,time,threading,gc,tempfile,os,json
sys.path.insert(0,sys.argv[0].rsplit('/',1)[0])
from harness import *
from pathlib import Path
from services.research.alpha_replication.admission import evaluate_template_candidate
from services.research.alpha_replication.shared_stores import SharedBacktestRunStore, SharedReplicationGate
n,d=int(sys.argv[1]),int(sys.argv[2])
ds,market=dataset_and_market(n,d)
art=artifact(ds,sorted(market['symbols']))
tmp=Path(tempfile.mkdtemp())
gate=SharedReplicationGate(trial_counter_path=tmp/'t.json',backtest_run_store=SharedBacktestRunStore(tmp/'r.json'))
gds={**ds,'candidate_pool_market':market}
def rss(): return int(open('/proc/self/statm').read().split()[1])*os.sysconf('SC_PAGE_SIZE')
gc.collect(); base=rss(); peak=[base]; stop=[False]
def sample():
    while not stop[0]:
        peak[0]=max(peak[0],rss()); time.sleep(0.02)
th=threading.Thread(target=sample,daemon=True); th.start()
demand={'tenant_id':'t','demand_id':'d','persona_id':'p'}
t=time.time()
resp=evaluate_template_candidate(gate=gate,artifact=art,dataset=gds,demand=demand,family_id='template:qlib_alpha158:KMID',source_ref='registry:x',timestamp='2026-11-13T00:00:00Z')
el=time.time()-t; stop[0]=True; th.join()
print(json.dumps({'symbols':n,'days':d,'seconds':round(el,2),'baseline_rss_bytes':base,'peak_rss_bytes':peak[0],'increment_bytes':peak[0]-base,'increment_mib':round((peak[0]-base)/2**20,1),'status':resp.admission_status.value}))
