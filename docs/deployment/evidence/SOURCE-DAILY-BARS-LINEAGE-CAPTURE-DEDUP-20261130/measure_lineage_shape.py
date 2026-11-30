import sys, json, tempfile, pathlib
sys.path.insert(0, sys.argv[1])
from services.source_ingestion.connectors import SourceRecord
from services.source_ingestion.daily_bars_store import DailyBarsStore
DAY="2026-11-30"; C={"TWSE":("collector-tw-twse-price-history","MI_INDEX"),"TPEx":("collector-tw-tpex-price-history","dailyQuotes")}
def rec(sym,v,bundle):
    cid,ep=C[v]
    return SourceRecord(source_id=f"collector:{cid}:{sym}.{v}:0123456789ab",connector_id="c",source_type="market",title="t",content_ref=f"r{sym}",
      metadata={"symbol":sym,"close":10.0,"market":"TW","dataset":"tw_price_daily","trade_date":DAY,"exchange":v.upper(),"upstream_endpoint":ep,"volume":100.0,"trading_status":"traded","collector":{"source_id":cid,"bundle_sha256":bundle*32}})
d=pathlib.Path(tempfile.mkdtemp()); s=DailyBarsStore(d); n=0
for run in range(60):
    b=[]
    for _ in range(126):
        b.append(rec(f"{1000+n:04d}","TWSE","ab")); b.append(rec(f"{90000+n:05d}","TPEx","cd")); n+=1
    s.write_records(b,ingest_run_id=f"ingest-{run:03d}-20261130T0{run%10}0000Z",connector_id="collector",observed_at="2026-11-30T00:00:00Z",default_market="TW")
doc=json.loads((d/"lineage"/f"date={DAY}.json").read_text())
caps=sum(len(r.get("captures",[])) for r in doc["runs"].values())
print(json.dumps({"rows":n*2,"runs":len(doc["runs"]),"capture_entries":caps,"lineage_bytes":(d/"lineage"/f"date={DAY}.json").stat().st_size,"venues":sorted(s.lineage_venues(DAY))}))
