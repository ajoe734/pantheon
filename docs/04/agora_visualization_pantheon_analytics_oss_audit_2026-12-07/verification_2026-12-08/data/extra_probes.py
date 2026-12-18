"""Read-only, bounded follow-up evidence; never a deployment/load test."""
from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
import platform
import resource
import subprocess
import sys
import time
import traceback

ROOT = Path('/workspace/scratch/cf851ce4a273/verify3_data')
OUT = Path('/workspace/scratch/cf851ce4a273/verify3_evidence/data')


def child():
    from datetime import datetime, timedelta, timezone
    from services.registry import factor_rule as fr

    n, window = 5503, 504
    expression = {'op': 'ts_corr', 'args': [
        {'ref': 'close'}, {'ref': 'volume'}, {'const_param': 'window'}]}
    env = {
        'close': [100 + (i % 97) * 0.1 + i * 0.001 for i in range(n)],
        'volume': [1000 + (i % 113) * 3 + i * 0.1 for i in range(n)],
    }
    start = datetime(2000, 1, 1, tzinfo=timezone.utc)
    stamps = [(start + timedelta(days=i)).isoformat() for i in range(n)]
    wall, cpu = time.perf_counter(), time.process_time()
    points, warmup = fr.evaluate_factor_series(expression, env, {'window': window}, stamps)
    elapsed, cpu_elapsed = time.perf_counter() - wall, time.process_time() - cpu
    print(json.dumps({
        'operation': 'single ts_corr node, first evaluation in fresh subprocess',
        'input_count_per_feature': n, 'feature_count': 2,
        'rolling_window': window, 'finite_output_bars': sum(v is not None for _, v in points),
        'warmup_count': warmup, 'total_points': len(points),
        'ast_depth': 2, 'ast_nodes': 4,
        'wall_seconds': elapsed, 'cpu_seconds': cpu_elapsed,
        'max_rss_kib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        'python': platform.python_version(), 'platform': platform.platform(),
        'logical_cpu_count_visible': os.cpu_count(),
        'limitations': 'One local cold calculation, no concurrency, hosted access, deadline/SLO or production DoS inference. The 15-second subprocess timeout belongs to this audit harness, not the product.',
    }))


def main():
    sys.path.insert(0, str(ROOT))
    import fastapi.routing
    from services.control_plane.bff.agora.trading_data.models import WidgetDataQueryRequest
    from services.control_plane.bff.agora.trading_data.factor_series import FactorSeriesParams, FactorDatasetProvider
    from services.registry import factor_rule as fr

    schema = {
        'source_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        'WidgetDataQueryRequest': WidgetDataQueryRequest.model_json_schema(),
        'FactorSeriesParams': FactorSeriesParams.model_json_schema(),
        'dataset_provider_signature': str(inspect.signature(FactorDatasetProvider.get_inputs)),
        'evaluator_signature': str(inspect.signature(fr.evaluate_factor_series)),
        'nullable_input_scope': 'Current evaluator annotation is Sequence[float], not a declared v1 nullable contract. Corrected Freeze §4.3 and F10 require nullable support. No concrete production Factor dataset provider exists in this source. HTTP 500 is reproduced through an explicitly supplied test provider; it is not a claim that live default wiring accepts nullable data.',
        'fastapi_endpoint_execution': inspect.getsource(fastapi.routing.run_endpoint_function),
    }
    (OUT / 'current_contracts.json').write_text(json.dumps(schema, indent=2))
    try:
        fr.evaluate_factor_series({'ref': 'close'}, {'close': [None, 2]}, {}, ['2026-12-01T00:00:00Z', '2026-12-02T00:00:00Z'])
    except Exception:
        (OUT / 'nullable_exception.log').write_text(traceback.format_exc())

    cmd = [sys.executable, str(Path(__file__)), '--benchmark-child']
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE='1')
    started = time.perf_counter()
    result = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=15)
    (OUT / 'benchmark.log').write_text(result.stdout + result.stderr)
    report = {
        'source_sha': schema['source_sha'], 'command': cmd,
        'timeout_seconds': 15, 'returncode': result.returncode,
        'subprocess_wall_seconds': time.perf_counter() - started,
        'result': json.loads(result.stdout) if result.returncode == 0 else None,
    }
    (OUT / 'benchmark.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    if '--benchmark-child' in sys.argv:
        child()
    else:
        main()
