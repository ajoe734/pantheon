from pathlib import Path
from datetime import datetime, timezone
import json
import os
import subprocess
import sys
import time

ROOT = Path('/workspace/scratch/cf851ce4a273/verify3_data')
OUT = Path('/workspace/scratch/cf851ce4a273/verify3_evidence/data')
PYTHON = '/workspace/scratch/cf851ce4a273/verify3_venv/bin/python'
OUT.mkdir(parents=True, exist_ok=True)
mode = sys.argv[1]
targets = {
    'existing': [
        'services/control-plane/bff/agora/trading_data',
        'services/control-plane/bff/agora/performance/test_agora_projections_performance_widgets.py',
        'services/control-plane/bff/tests/test_agora_widget_contracts_v2_1.py',
        'services/registry/test_factor_rule.py',
        'services/registry/tests/test_factor_series_contract_fixture.py',
        'services/source_ingestion/tests/test_feature_catalogue.py',
    ],
    'integration': [str(OUT / 'test_http_semantics.py')],
}[mode]
command = [PYTHON, '-m', 'pytest', '-q', '--tb=short', '--disable-warnings',
           '-p', 'no:cacheprovider', '--timeout=30',
           '--junitxml=' + str(OUT / (mode + '.xml')), *targets]
if mode == 'integration':
    command += ['--confcutdir=' + str(OUT)]
env = os.environ.copy()
for key in ('PANTHEON_TASK_STATE_STORE_MODE', 'PANTHEON_TASK_STATE_EVENT_LOG'):
    env.pop(key, None)
env['PYTHONDONTWRITEBYTECODE'] = '1'
env['PYTHONPATH'] = str(ROOT)
env['PANTHEON_BFF_AUTH_STUB'] = 'true'
env['PANTHEON_BFF_AUTH_MODE'] = 'permissive'
env['REGISTRY_STORE_BACKEND'] = 'memory'
env['RANKING_STORE_BOOTSTRAP'] = '0'
env['RANKING_STORE_DSN'] = 'postgresql://test:test@localhost:5432/test'
started = datetime.now(timezone.utc).isoformat()
t0 = time.monotonic()
log = OUT / (mode + '.log')
with log.open('w') as handle:
    process = subprocess.run(command, cwd=ROOT, env=env, stdout=handle,
                             stderr=subprocess.STDOUT, timeout=300)
record = {
    'mode': mode, 'source_sha': subprocess.check_output(
        ['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
    'cwd': str(ROOT), 'command': command, 'started_utc': started,
    'duration_seconds': round(time.monotonic() - t0, 3),
    'returncode': process.returncode, 'log': str(log),
    'constraints': 'Local actual source tests; memory-backed read fixtures; no hosted claim.',
}
(OUT / (mode + '_command.json')).write_text(json.dumps(record, indent=2) + '\n')
print(json.dumps(record, indent=2))
print(log.read_text()[-18000:])
sys.exit(process.returncode)
