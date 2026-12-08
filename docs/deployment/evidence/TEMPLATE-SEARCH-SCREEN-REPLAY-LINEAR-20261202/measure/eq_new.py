import sys,time,hashlib,json,copy,pickle
sys.path.insert(0,sys.argv[0].rsplit('/',1)[0])
from harness import *
n,d,out=int(sys.argv[1]),int(sys.argv[2]),sys.argv[3]
art,market=setup(n,d)
days=market['trading_sessions']
pos={s:{'current_direction':'FLAT','holding_bars':0} for s in market['symbols']}
rec=[]
def before(day):
    for p in pos.values():
        if p['current_direction']!='FLAT': p['holding_bars']+=1
def after(day,v):
    rec.append((day,copy.deepcopy(pos),hashlib.sha256(json.dumps(v,sort_keys=True,default=str).encode()).hexdigest()))
    for s,view in v.items():
        pv=pos[s]; pos[s]={'current_direction':view.get('target_direction',pv['current_direction']),'holding_bars':view.get('holding_bars',pv['holding_bars'])}
t=time.time(); cp.replay_screened_views(art,market,days,pos,before_day=before,after_day=after)
el=time.time()-t
with open(out, 'wb') as fh:
    pickle.dump(rec, fh)
held=sum(1 for _,p,_ in rec if any(x['current_direction']!='FLAT' for x in p.values()))
print('replay secs',round(el,2),'days',len(rec),'days_with_held',held)
