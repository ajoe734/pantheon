"""Local synthetic executable checks; never substitute for hosted acceptance."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from services.source_ingestion.scheduler import IngestReceipt

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--baseline-runtime', type=Path, required=True)
args = parser.parse_args()
repo = Path(__file__).resolve().parents[4]
probe = repo / 'docs/deployment/evidence/SOURCE-FRESHNESS-NEWEST-VALID-RECEIPT-20261202/replay_hosted.py'
cid = 'collector-tw-twse-price-history'
INCIDENT_CURSOR = '2026-12-02T16:04:55Z#status-recollect-2025-12-02'
CURRENT_CURSOR = '2026-12-02T15:59:55Z#status-current-2026-12-02'
WRONG_LABEL_CURSOR = '2026-12-02T16:04:55Z#status-recollect-2025-12-01'
MISSING_HASH_WATERMARK = 'status-recollect-2025-12-02'
temporary = tempfile.TemporaryDirectory(prefix='source-freshness-replay-')
root = Path(temporary.name)

def row(kind, payload):
    return json.dumps({'record_type': kind, 'payload': payload}) + '\n'

def receipt(rid, ts, finished, watermark=None):
    if watermark is None:
        watermark = INCIDENT_CURSOR if rid.startswith('ingest-3') else CURRENT_CURSOR
    return IngestReceipt(ingest_run_id=rid, connector_id=cid, status='completed',
        trigger_type='scheduled', trace_id='synthetic-local-only', started_at=finished,
        finished_at=finished, created_at=finished, raw_count=1, normalized_count=1,
        rejected_count=0, watermark=watermark,
        source_timestamp=ts, source_timestamp_status='valid').to_dict()

try:
    original = [receipt('current', '2026-12-02T06:00:00Z', '2026-12-02T16:00:00Z'),
                receipt('ingest-3ec22b9a1f2f', '2025-12-02T06:00:00Z', '2026-12-02T16:05:00Z')]
    later = receipt('later', '2026-12-02T16:20:00Z', '2026-12-02T16:20:00Z',
                    watermark='2026-12-02T16:19:55Z#status-later-2026-12-02')
    (root / 'ingest_schedule.jsonl').write_text(''.join(row('ingest_receipt', r) for r in original + [later]))
    (root / 'connector_config.jsonl').write_text(row('connector_config', {'connector': {'connector_id': cid, 'metadata': {}}}))
    (root / 'connector_schedule.jsonl').write_text(row('connector_schedule', {'connector_id': cid, 'enabled': True,
        'interval_seconds': 86400, 'updated_at': '2026-12-02T16:00:00Z'}))
    guard = root / 'guard.py'
    guard.write_text('''import os,runpy,sys
def audit(event,args):
    if event == 'open':
        mode, flags = args[1:3]
        if (isinstance(mode,str) and any(c in mode for c in 'wax+')) or (isinstance(flags,int) and flags & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND)):
            raise RuntimeError('replay attempted a file write')
    if event in {'os.mkdir','os.remove','os.rename','socket.connect','socket.bind','socket.__new__'}:
        raise RuntimeError('replay attempted mutation or network: '+event)
sys.addaudithook(audit)
probe=sys.argv.pop(1)
sys.argv[0]=probe
runpy.run_path(probe,run_name='__main__')
''')
    env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}
    command = [sys.executable, str(guard), str(probe), '--snapshot-dir', str(root),
               '--baseline-runtime', str(args.baseline_runtime.resolve())]
    def execute(expected):
        before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()}
        result = subprocess.run(command, env=env, cwd=repo, text=True, capture_output=True, timeout=90)
        print(result.stdout, end='')
        if result.stderr:
            print(result.stderr, file=sys.stderr, end='')
        print('SYNTHETIC_REPLAY_EXIT=' + str(result.returncode))
        assert result.returncode == expected
        assert before == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()}
        return json.loads(result.stdout)

    result = execute(0)
    assert result['verdict'] == 'passed'
    assert result['receipt_count'] == 2
    assert result['before']['stale'] is True
    assert result['after']['stale'] is False
    assert result['before']['source_timestamp'] == original[1]['source_timestamp']
    assert result['after']['source_timestamp'] == original[0]['source_timestamp']

    wrong_label = [original[0], receipt('ingest-3ec22b9a1f2f', '2025-12-02T06:00:00Z',
                                        '2026-12-02T16:05:00Z', watermark=WRONG_LABEL_CURSOR)]
    (root / 'ingest_schedule.jsonl').write_text(''.join(row('ingest_receipt', r) for r in wrong_label))
    assert execute(77)['verdict'] == 'unavailable'

    missing_hash = [original[0], receipt('ingest-3ec22b9a1f2f', '2025-12-02T06:00:00Z',
                                         '2026-12-02T16:05:00Z', watermark=MISSING_HASH_WATERMARK)]
    (root / 'ingest_schedule.jsonl').write_text(''.join(row('ingest_receipt', r) for r in missing_hash))
    assert execute(77)['verdict'] == 'unavailable'

    (root / 'ingest_schedule.jsonl').write_text(row('ingest_receipt', original[0]))
    assert execute(77)['verdict'] == 'unavailable'

    baseline_fresh = [original[1], receipt('current', '2026-12-02T06:00:00Z', '2026-12-02T16:08:00Z')]
    (root / 'ingest_schedule.jsonl').write_text(''.join(row('ingest_receipt', r) for r in baseline_fresh))
    res_baseline_fresh = execute(1)
    assert res_baseline_fresh['verdict'] == 'failed'
    assert res_baseline_fresh['before']['stale'] is False
    assert res_baseline_fresh['after']['stale'] is False

    (root / 'ingest_schedule.jsonl').write_text(row('ingest_receipt', original[1]))
    res_candidate_stale = execute(1)
    assert res_candidate_stale['verdict'] == 'failed'
    assert res_candidate_stale['before']['stale'] is True
    assert res_candidate_stale['after']['stale'] is True

    print('SYNTHETIC_REPLAY_CHECKS=passed (real cursor 0, wrong-label/missing-#/missing-receipt 77, baseline-fresh/candidate-stale 1, clock cutoff, no file writes, no network, unchanged snapshots)')
finally:
    temporary.cleanup()
