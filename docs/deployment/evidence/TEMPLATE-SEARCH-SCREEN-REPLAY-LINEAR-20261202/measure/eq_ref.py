import sys,hashlib,json,pickle
sys.path.insert(0,sys.argv[0].rsplit('/',1)[0])
from harness import *
from services.registry.test_candidate_pool import reference_screened_views
n,d,pk,shard,nshard=int(sys.argv[1]),int(sys.argv[2]),sys.argv[3],int(sys.argv[4]),int(sys.argv[5])
art,market=setup(n,d)
with open(pk, 'rb') as fh:
    rec = pickle.load(fh)
bad = 0
cnt = 0
for i,(day,pos,dig) in enumerate(rec):
    if i%nshard!=shard: continue
    v=reference_screened_views(art,market,day,positions=pos)
    h=hashlib.sha256(json.dumps(v,sort_keys=True,default=str).encode()).hexdigest()
    cnt+=1; bad+= h!=dig
print('shard',shard,'days',cnt,'mismatch',bad)
