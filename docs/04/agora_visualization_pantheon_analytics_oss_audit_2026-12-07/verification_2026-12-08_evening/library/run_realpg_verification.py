"""Start private loopback PostgreSQL, run tests in the same exec namespace, stop.

No application source mutation, hosted access, global installation or privilege
escalation is performed. All PostgreSQL data lives beneath verify3_pg.
"""
from pathlib import Path
import hashlib
import importlib.metadata
import json
import os
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path('/workspace/scratch/cf851ce4a273')
REPO = ROOT / 'audit4_be'
EVIDENCE = ROOT / 'audit4_evidence/library'
PG = ROOT / 'audit4_library_venv/lib/python3.12/site-packages/pgserver/pginstall/bin'
DATA = Path(tempfile.mkdtemp(prefix='cluster-integrated-', dir=ROOT / 'audit4_library_pg'))
PYTHON = ROOT / 'audit4_library_venv/bin/python'
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
    listener.bind(('127.0.0.1', 0))
    port = listener.getsockname()[1]
dsn = f'postgresql://verify3_library@127.0.0.1:{port}/postgres'
env = os.environ.copy()
env['TEST_DATABASE_URL'] = dsn
env['VERIFY3_LIBRARY_REPO'] = str(REPO)
env['PYTHONPATH'] = str(REPO) + ':' + str(REPO / 'services/control-plane')
report = {
    'source_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=REPO, text=True).strip(),
    'source_status_before': subprocess.check_output(['git', 'status', '--short'], cwd=REPO, text=True),
    'postgres_data_directory': str(DATA), 'listen_address': '127.0.0.1', 'port': port,
    'postgres_binary_version': subprocess.check_output([str(PG/'postgres'), '--version'], text=True).strip(),
    'psycopg_version': importlib.metadata.version('psycopg'),
    'pytest_version': importlib.metadata.version('pytest'),
    'commands': [], 'runs': [],
}


def run(command, logfile, timeout=240):
    report['commands'].append(command)
    started = time.monotonic()
    with (EVIDENCE / logfile).open('w') as output:
        result = subprocess.run(command, cwd=REPO, env=env, stdout=output, stderr=subprocess.STDOUT, timeout=timeout)
    return {'command': command, 'log': logfile, 'exit_code': result.returncode, 'seconds': round(time.monotonic()-started, 3)}


started = False
try:
    init = run([str(PG/'initdb'), '-D', str(DATA), '-U', 'verify3_library', '-A', 'trust', '--no-locale', '--encoding=UTF8'], 'integrated-initdb.log', 30)
    assert init['exit_code'] == 0, init
    start = run([str(PG/'pg_ctl'), '-D', str(DATA), '-l', str(EVIDENCE/'integrated-postgres.log'),
                 '-o', f"-h 127.0.0.1 -p {port} -c unix_socket_directories='' -c max_connections=20 -c shared_buffers=32MB", '-w', '-t', '20', 'start'], 'integrated-pg-start.log', 30)
    assert start['exit_code'] == 0, start
    started = True
    import psycopg
    with psycopg.connect(dsn) as connection:
        report['database_server_version'] = connection.execute('select version()').fetchone()[0]
        report['database_fsync'] = connection.execute('show fsync').fetchone()[0]
        report['database_unix_socket_directories'] = connection.execute('show unix_socket_directories').fetchone()[0]
    print(json.dumps({'postgres_ready': True, 'port': port, 'version': report['database_server_version']}), flush=True)
    cases = [
        ('repository_trading_room_suite', ['services/control-plane/bff/agora/trading_room']),
        ('http_replay_acceptance', [str(EVIDENCE/'test_http_replay.py')]),
        ('realpg_isolation_acceptance', [str(EVIDENCE/'test_realpg_isolation.py')]),
    ]
    for name, paths in cases:
        command = [str(PYTHON), '-m', 'pytest', *paths, '-q', '-p', 'no:cacheprovider', '--timeout=45', '--junitxml='+str(EVIDENCE/(name+'.xml'))]
        result = run(command, name+'.log')
        result['name'] = name
        report['runs'].append(result)
        (EVIDENCE/'verification-report.json').write_text(json.dumps(report, indent=2)+'\n')
        print(json.dumps({'completed': name, 'exit_code': result['exit_code'], 'seconds': result['seconds']}), flush=True)
finally:
    if started:
        stop = run([str(PG/'pg_ctl'), '-D', str(DATA), '-m', 'fast', '-w', '-t', '20', 'stop'], 'integrated-pg-stop.log', 30)
        report['postgres_shutdown'] = stop
    report['source_status_after'] = subprocess.check_output(['git', 'status', '--short'], cwd=REPO, text=True)
    (EVIDENCE/'verification-report.json').write_text(json.dumps(report, indent=2)+'\n')
print(json.dumps({'report': str(EVIDENCE/'verification-report.json'), 'runs': len(report['runs'])}), flush=True)
