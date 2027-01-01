"""Isolated PostgreSQL + mounted HTTP proof, including process restart/CAS.

Run with GOV_APPROVAL_TEST_DSN pointing only to a dedicated gov_approval_test
 database. JWT signing material is generated in memory for synthetic principals.
"""
from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext

import httpx
import psycopg
import pytest


def token(secret, **overrides):
    payload = dict(sub='synthetic-reviewer', tenant_id='synthetic-tenant',
                   roles=['governance_reviewer'], iss='isolated-governance-test',
                   aud='isolated-governance', exp=time.time() + 900)
    payload.update(overrides)
    payload = {key: value for key, value in payload.items() if value is not None}
    encode = lambda value: base64.urlsafe_b64encode(value).rstrip(b'=')
    signed = encode(b'{"alg":"HS256","typ":"JWT"}') + b'.' + encode(json.dumps(payload).encode())
    return (signed + b'.' + encode(hmac.new(secret.encode(), signed, hashlib.sha256).digest())).decode()


@pytest.fixture(scope='module')
def owner_env():
    dsn = os.environ.get('GOV_APPROVAL_TEST_DSN', '')
    # Fail, never skip or silently select a shared business database.
    assert dsn and psycopg.conninfo.conninfo_to_dict(dsn).get('dbname') == 'gov_approval_test'
    schema = 'gov_test_' + uuid.uuid4().hex
    env = dict(os.environ)
    secret = secrets.token_hex(32)
    env.update(GOVERNANCE_STORE_BACKEND='postgres', GOVERNANCE_STORE_DSN=dsn,
               GOVERNANCE_AUDIT_BACKEND='postgres', GOVERNANCE_AUDIT_DSN=dsn,
               PANTHEON_GOVERNANCE_JWT_SECRET=secret,
               PANTHEON_GOVERNANCE_JWT_ISSUER='isolated-governance-test',
               PANTHEON_GOVERNANCE_JWT_AUDIENCE='isolated-governance',
               GOVERNANCE_DATA_DIR=tempfile.mkdtemp(prefix='gov-approval-test-'))
    for variable, table in [('GOVERNANCE_STORE_TABLE','decisions'), ('GOVERNANCE_AUDIT_TABLE','audit'),
                            ('GOVERNANCE_FREEZE_ORDER_STORE_TABLE','freeze'), ('GOVERNANCE_ROLLBACK_STORE_TABLE','rollback'),
                            ('GOVERNANCE_HUMAN_GATE_STORE_TABLE','human_gate'), ('GOVERNANCE_CONSULTATION_HANDOFF_STORE_TABLE','consultation')]:
        env[variable] = schema + '.' + table
    yield env


@contextmanager
def listening_socket():
    """Reserve the address until every child using it has exited."""
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        yield sock


def server_url(listener):
    host, port = listener.getsockname()
    return f'http://{host}:{port}'


@contextmanager
def server(env, app="services.governance.main:app", *, listener=None):
    # A caller can own the listener across restarts or reserve both owner URLs.
    reservation = listening_socket() if listener is None else nullcontext(listener)
    with reservation as sock, tempfile.TemporaryFile(mode='w+') as output:
        url = server_url(sock)
        fd = sock.fileno()
        process = subprocess.Popen([sys.executable, '-m', 'uvicorn', app,
                                    '--fd', str(fd), '--log-level', 'warning'],
                                   pass_fds=(fd,), env=env, stdout=output, stderr=subprocess.STDOUT)
        try:
            for _ in range(150):
                if process.poll() is not None:
                    output.seek(0)
                    pytest.fail(f'{app} failed startup: ' + output.read())
                try:
                    if httpx.get(url+'/health', timeout=.5).status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(.1)
            else:
                output.seek(0)
                pytest.fail(f'{app} startup timed out: ' + output.read())
            yield url
        finally:
            process.terminate()
            try:
                code = process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
                output.seek(0)
                pytest.fail(f'{app} failed to terminate: ' + output.read())
            output.seek(0)
            terminal_output = output.read()
            assert code in (0, -15), terminal_output


def test_listener_reserved_before_health_and_between_restarts(owner_env):
    with listening_socket() as listener:
        address = listener.getsockname()
        expected_url = server_url(listener)
        for _ in range(2):
            # No child is running here, so only the parent can hold the port.
            assert listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
            with socket.socket() as competitor, pytest.raises(OSError) as error:
                competitor.bind(address)
            assert error.value.errno == errno.EADDRINUSE
            with server(owner_env, listener=listener) as url:
                assert url == expected_url
                assert httpx.get(url + '/health', timeout=5).status_code == 200
        assert listener.getsockname() == address
    assert listener.fileno() == -1


@pytest.fixture(scope='module')
def mounted(owner_env):
    with server(owner_env) as url:
        yield url


def headers(env, key=None, **claims):
    result = {'Authorization': 'Bearer ' + token(env['PANTHEON_GOVERNANCE_JWT_SECRET'], **claims)}
    if key:
        result['Idempotency-Key'] = key
    return result


def proposal(**overrides):
    result = dict(target_type='registry_entry', target_id='synthetic-artifact', target_version='1.0.0',
                  tenant_id='synthetic-tenant', owner_user_id='synthetic-reviewer', expected_version=0,
                  candidate_digest='a'*64, expires_at='2099-01-01T00:00:00Z')
    result.update(overrides)
    return result


def post(url, path, env, body, key=None, **claims):
    return httpx.post(url+'/api/governance/approvals'+path, json=body,
                      headers=headers(env, key or uuid.uuid4().hex, **claims), timeout=10)


def approved(url, env, risk='low', role='governance_reviewer', **fields):
    r = post(url, '', env, proposal(risk_level=risk, **fields), roles=[role])
    assert r.status_code == 201, r.text
    decision_id = r.json()['decision_id']
    r = post(url, f'/{decision_id}/review', env, dict(expected_version=1, actor_id='synthetic-reviewer', actor_role=role), roles=[role])
    assert r.status_code == 200, r.text
    r = post(url, f'/{decision_id}/decide', env, dict(expected_version=2, actor_id='synthetic-reviewer', actor_role=role,
                                                   outcome='approved', rationale='isolated proof'), roles=[role])
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize('risk,role', [('low','governance_reviewer'),('low','automated_gate'),
    ('medium','governance_reviewer'),('medium','risk_owner'),('high','risk_owner'),
    ('high','governance_committee'),('critical','governance_committee')])
def test_all_risk_positive(mounted, owner_env, risk, role):
    decision = approved(mounted, owner_env, risk, role)
    response = httpx.get(mounted+'/api/governance/approvals/'+decision['decision_id'], headers=headers(owner_env))
    assert response.status_code == 200
    assert response.json() == decision
    assert decision['version'] == 3 and decision['event_id']


def approval_records(env, decision_id):
    """Snapshot all durable owner records for this decision, including receipts."""
    from psycopg import sql
    schema, table = env['GOVERNANCE_STORE_TABLE'].split('.')
    tables = [table, table + '_receipts', env['GOVERNANCE_AUDIT_TABLE'].split('.')[1]]
    with psycopg.connect(env['GOVERNANCE_STORE_DSN']) as conn:
        return [conn.execute(sql.SQL(
            'SELECT payload::text FROM {} WHERE payload::text LIKE %s ORDER BY payload::text'
        ).format(sql.Identifier(schema, name)), ('%' + decision_id + '%',)).fetchall()
                for name in tables]


@pytest.mark.parametrize('outcome,conditions', [
    ('approved', ['Must complete required canary observation']),
    ('rejected', ['Must complete required canary observation']),
    ('approved_with_conditions', []),
    ('approved_with_conditions', ['']),
    ('approved_with_conditions', ['  ']),
])
def test_inconsistent_conditions_never_commit_authority(mounted, owner_env, outcome, conditions):
    from services.governance.approval_authority import ApprovalReader, ApprovalInvalid
    created = post(mounted, '', owner_env, proposal()).json()
    decision_id = created['decision_id']
    path = '/' + decision_id
    review = dict(expected_version=1, actor_id='synthetic-reviewer', actor_role='governance_reviewer')
    reviewed = post(mounted, path + '/review', owner_env, review)
    assert reviewed.status_code == 200
    before = approval_records(owner_env, decision_id)
    key = uuid.uuid4().hex
    body = dict(review, expected_version=2, outcome=outcome, conditions=conditions,
                rationale='Approval is contingent on a pending requirement')
    for _ in range(2):
        rejected = post(mounted, path + '/decide', owner_env, body, key)
        assert rejected.status_code == 400, rejected.text
        assert approval_records(owner_env, decision_id) == before
        readback = httpx.get(mounted + '/api/governance/approvals' + path, headers=headers(owner_env))
        assert readback.json() == reviewed.json()
    reader = ApprovalReader(base_url=mounted, service_token=headers(owner_env)['Authorization'][7:])
    expected = dict(tenant_id='synthetic-tenant', target_type='registry_entry',
                    target_id='synthetic-artifact', target_version='1.0.0', candidate_digest='a' * 64)
    with pytest.raises(ApprovalInvalid):
        reader.verify(decision_id, expected=expected)
    # The rejected command left no receipt reservation. The same key can commit
    # an explicitly conditional decision, whose original replay preserves terms.
    corrected = dict(body, outcome='approved_with_conditions', conditions=['Complete canary observation'])
    accepted = post(mounted, path + '/decide', owner_env, corrected, key)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()['conditions'] == corrected['conditions']
    assert accepted.json()['decision'] == 'approved_with_conditions'
    assert post(mounted, path + '/decide', owner_env, corrected, key).json() == accepted.json()
    with pytest.raises(ApprovalInvalid):
        reader.verify(decision_id, expected=expected)


@pytest.mark.parametrize('field', ['target_id', 'target_version', 'decision_id'])
@pytest.mark.parametrize('value', ['', '  ', '\t\n'])
def test_empty_target_identity_never_creates_records(mounted, owner_env, field, value):
    decision_id = 'invalid-target-' + uuid.uuid4().hex
    body = proposal(decision_id=decision_id, **{field: value}) if field != 'decision_id' else proposal(decision_id=value)
    # Use an isolated target as a record marker when testing a malformed decision ID.
    if field == 'decision_id':
        body['target_id'] = decision_id
    before = approval_records(owner_env, decision_id)
    assert before == [[], [], []]
    key = uuid.uuid4().hex
    for _ in range(2):
        rejected = post(mounted, '', owner_env, body, key)
        assert rejected.status_code == 422, rejected.text
        assert approval_records(owner_env, decision_id) == before
    corrected = dict(body, **{field: decision_id if field == 'decision_id' else 'valid-target'})
    accepted = post(mounted, '', owner_env, corrected, key)
    assert accepted.status_code == 201, accepted.text
    assert post(mounted, '', owner_env, corrected, key).json() == accepted.json()


def test_invalid_decision_validation_rolls_back_reserved_receipt(mounted, owner_env):
    created = post(mounted, '', owner_env, proposal()).json()
    path = '/' + created['decision_id']
    review = dict(expected_version=1, actor_id='synthetic-reviewer', actor_role='governance_reviewer')
    assert post(mounted, path + '/review', owner_env, review).status_code == 200
    before = approval_records(owner_env, created['decision_id'])
    key = uuid.uuid4().hex
    body = dict(review, expected_version=2, outcome='approved', rationale='')
    rejected = post(mounted, path + '/decide', owner_env, body, key)
    assert rejected.status_code == 400, rejected.text
    assert 'rationale is required' in rejected.json()['detail']
    assert approval_records(owner_env, created['decision_id']) == before
    accepted = post(mounted, path + '/decide', owner_env, dict(body, rationale='Valid rationale'), key)
    assert accepted.status_code == 200, accepted.text


@pytest.mark.parametrize('claims', [{'sub': None},{'tenant_id':None},{'roles':None},{'roles':[]},
    {'exp':None},{'exp':0},{'exp':'invalid'},{'exp':float('inf')},{'iss':'wrong'},{'aud':'wrong'}])
def test_invalid_claims_fail_closed(mounted, owner_env, claims):
    r = post(mounted, '', owner_env, proposal(), **claims)
    assert r.status_code in (401,403), r.text


def test_private_ids_and_body_escalation(mounted, owner_env):
    decision = approved(mounted, owner_env)
    private = decision['decision_id']
    for path in ['', '/latest-approved?target_type=registry_entry&target_id=synthetic-artifact', '/'+private]:
        r = httpx.get(mounted+'/api/governance/approvals'+path, headers=headers(owner_env, tenant_id='other'))
        assert r.status_code == (404 if path == '/'+private else 200)
        assert private not in r.text
    r = post(mounted, f'/{private}/revoke', owner_env,
             dict(expected_version=3,actor_id='synthetic-reviewer',actor_role='risk_owner'))
    assert r.status_code == 403
    r = post(mounted, f'/{private}/revoke', owner_env,
             dict(expected_version=3,actor_id='synthetic-reviewer',actor_role='risk_owner'), roles=['risk_owner'], tenant_id='other')
    assert r.status_code == 404


def test_foreign_and_absent_targets_deny_without_commits(mounted, owner_env):
    decision = approved(mounted, owner_env)
    private = decision['decision_id']
    actor = dict(actor_id='synthetic-reviewer', actor_role='governance_reviewer')
    readback = httpx.get(mounted+'/api/governance/approvals/'+private, headers=headers(owner_env)).json()
    before = approval_records(owner_env, private)
    commands = [('review', dict(actor)), ('decide', dict(actor, outcome='approved', rationale='foreign attempt')),
                ('revoke', dict(actor))]
    for action, body in commands:
        for version in (0, 1, 3, 999):
            r = post(mounted, f'/{private}/{action}', owner_env, dict(body, expected_version=version),
                     tenant_id='other', roles=['governance_reviewer', 'risk_owner'])
            assert r.status_code == 404, (action, version, r.text)
            assert private not in r.text
            absent = 'absent-' + uuid.uuid4().hex
            r = post(mounted, f'/{absent}/{action}', owner_env, dict(body, expected_version=version),
                     roles=['governance_reviewer', 'risk_owner'])
            assert r.status_code == 404, (action, version, r.text)
            assert approval_records(owner_env, absent) == [[], [], []]
    assert approval_records(owner_env, private) == before
    assert httpx.get(mounted+'/api/governance/approvals/'+private, headers=headers(owner_env)).json() == readback


def test_two_process_cas_and_original_replay(mounted, owner_env):
    key = uuid.uuid4().hex
    body = proposal()
    first = post(mounted, '', owner_env, body, key)
    assert first.status_code == 201, first.text
    decision = first.json()
    with server(owner_env) as second:
        # Fresh interpreter and DB-backed original receipt after process boundary.
        retry = post(second, '', owner_env, body, key)
        assert retry.status_code == 201 and retry.json() == decision
        conflict = post(second, '', owner_env, proposal(target_version='2.0.0'), key)
        assert conflict.status_code == 409
        path = '/'+decision['decision_id']+'/review'
        review = dict(expected_version=1,actor_id='synthetic-reviewer',actor_role='governance_reviewer')
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(post, url, path, owner_env, review) for url in (mounted,second)]
            results = [f.result() for f in futures]
        assert sorted(r.status_code for r in results) == [200,409]
        assert post(second, '', owner_env, body, key).json() == decision


def test_atomic_rollback_on_audit_failure(mounted, owner_env):
    dsn = owner_env['GOVERNANCE_STORE_DSN']
    table = owner_env['GOVERNANCE_AUDIT_TABLE']
    from psycopg import sql
    with psycopg.connect(dsn) as conn:
        conn.execute(sql.SQL('ALTER TABLE {} ADD CONSTRAINT reject_test CHECK (false) NOT VALID').format(sql.Identifier(*table.split('.'))))
    key = uuid.uuid4().hex
    body = proposal(decision_id='failure-'+key)
    try:
        r = post(mounted, '', owner_env, body, key)
        assert r.status_code == 503
        r = httpx.get(mounted+'/api/governance/approvals/'+body['decision_id'], headers=headers(owner_env))
        assert r.status_code == 404
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(sql.SQL('ALTER TABLE {} DROP CONSTRAINT reject_test').format(sql.Identifier(*table.split('.'))))
    assert post(mounted, '', owner_env, body, key).status_code == 201


@contextmanager
def approved_registry_owners(env, *, strategy_id='strategy-l12-dep',
                             capital_pool_id='pool-l12-dep', persona_id='persona-l12-dep',
                             execution_bundle=False):
    """Real scoped Registry/Governance HTTP owners, on dedicated PG schemas.

    Consumers receive owner URLs and read principals only. No caller-provided
    approval object or local JSON snapshot authorizes the consumer.
    """
    registry_env = dict(env)
    schema = 'registry_gov_test_' + uuid.uuid4().hex
    registry_env.update(
        REGISTRY_STORE_BACKEND='postgres', REGISTRY_STORE_DSN=env['GOVERNANCE_STORE_DSN'],
        REGISTRY_ENTRIES_TABLE=schema+'.entries', REGISTRY_RECEIPTS_TABLE=schema+'.receipts',
        PANTHEON_REGISTRY_AUTH_MODE='strict',
        PANTHEON_REGISTRY_JWT_SECRET=env['PANTHEON_GOVERNANCE_JWT_SECRET'],
        PANTHEON_REGISTRY_JWT_ISSUER='isolated-governance-test',
        PANTHEON_REGISTRY_JWT_AUDIENCE='isolated-registry')
    read_token = token(env['PANTHEON_GOVERNANCE_JWT_SECRET'], roles=['approval_reader'])
    registry_token = token(env['PANTHEON_GOVERNANCE_JWT_SECRET'], roles=['operator'],
                           tenant='synthetic-tenant', aud='isolated-registry')
    with server(env) as governance_url:
        registry_env.update(REGISTRY_GOVERNANCE_BASE_URL=governance_url,
                            REGISTRY_GOVERNANCE_SERVICE_TOKEN=read_token)
        with server(registry_env, 'services.registry.service:app') as registry_url:
            with httpx.Client(base_url=registry_url, headers={'Authorization': 'Bearer '+registry_token}, timeout=10) as client:
                if execution_bundle:
                    from services.registry.strategy_artifact import load_strategy_artifact_registration, BUILTIN_STRATEGY_ARTIFACT_PATHS
                    artifact = load_strategy_artifact_registration(BUILTIN_STRATEGY_ARTIFACT_PATHS[0])['strategy_artifact']
                    artifact.update(artifact_id='isolated-bundle-'+uuid.uuid4().hex, strategy_id=strategy_id, version='1.0.0')
                    artifact['binding_intent'].update(persona_id=persona_id,
                                                      persona_capital_binding_id='pcb-l12-dep')
                    r = client.post('/api/registry/strategy-artifacts', json={'strategy_artifact': artifact})
                else:
                    r = client.post('/api/registry/entries', headers={'Idempotency-Key': uuid.uuid4().hex}, json={
                        'artifact_type': 'model_artifact', 'strategy_id': strategy_id,
                        'version': '1.0.0', 'artifact_state': 'draft', 'checksum': 'sha256:'+'a'*64,
                        'lineage': {'source_run_ids': ['isolated-governance-proof']},
                        'storage_ref': {'backend': 'object_store', 'path': 'isolated/model.bin'}})
                assert r.status_code == 200, r.text
                entry = r.json()['entry']
                registry_id = entry['registry_id']
                if entry['artifact_state'] == 'draft':
                    r = client.post(f'/api/registry/entries/{registry_id}/advance', json={
                        'target_state': 'candidate', 'expected_artifact_state': 'draft',
                        'expected_version': entry['version'], 'expected_updated_at': entry['updated_at'],
                        'command_key': uuid.uuid4().hex})
                    assert r.status_code == 200, r.text
                    candidate = r.json()['entry']
                else:
                    candidate = entry
                decision = approved(governance_url, env, target_id=registry_id,
                                    candidate_digest=entry['checksum'],
                                    capital_pool_id=capital_pool_id, persona_id=persona_id)
                approval_command = {
                    'target_state': 'approved', 'expected_artifact_state': 'candidate',
                    'expected_version': candidate['version'], 'expected_updated_at': candidate['updated_at'],
                    'command_key': uuid.uuid4().hex, 'approval_decision_id': decision['decision_id']}
                r = client.post(f'/api/registry/entries/{registry_id}/advance', json=approval_command)
                assert r.status_code == 200, r.text
                readback = client.get(f'/api/registry/entries/{registry_id}')
                assert readback.status_code == 200, readback.text
                assert readback.json() == r.json()
                yield dict(registry_url=registry_url, governance_url=governance_url,
                           registry_token=registry_token, governance_token=read_token,
                           entry=readback.json()['entry'], decision=decision, registry_env=registry_env,
                           approval_command=approval_command, approved_view=readback.json())


def test_deciding_competition_and_lost_response_replay(mounted, owner_env):
    proposed = post(mounted, '', owner_env, proposal()).json()
    path = '/'+proposed['decision_id']
    reviewed = post(mounted, path+'/review', owner_env, dict(expected_version=1, actor_id='synthetic-reviewer', actor_role='governance_reviewer'))
    assert reviewed.status_code == 200, reviewed.text
    commands = [dict(expected_version=2, actor_id=actor, actor_role='governance_reviewer', outcome=outcome, rationale='competing isolated decision')
                for actor, outcome in [('reviewer-one', 'approved'), ('reviewer-two', 'rejected')]]
    keys = [uuid.uuid4().hex, uuid.uuid4().hex]
    with server(owner_env) as second:
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(post, url, path+'/decide', owner_env, body, key, sub=body['actor_id'])
                       for url, body, key in zip((mounted, second), commands, keys)]
            responses = [f.result() for f in futures]
        assert sorted(r.status_code for r in responses) == [200, 409]
    winner = next(i for i, response in enumerate(responses) if response.status_code == 200)
    original = responses[winner].json()
    with server(owner_env) as restarted:
        replay = post(restarted, path+'/decide', owner_env, commands[winner], keys[winner], sub=commands[winner]['actor_id'])
        assert replay.status_code == 200 and replay.json() == original
        divergent = post(restarted, path+'/decide', owner_env, {**commands[winner], 'rationale': 'changed'}, keys[winner], sub=commands[winner]['actor_id'])
        assert divergent.status_code == 409


@pytest.mark.parametrize('failure', ['receipt', 'commit'])
def test_receipt_and_commit_failure_roll_back_every_record(mounted, owner_env, failure):
    from psycopg import sql
    schema, decision_table = owner_env['GOVERNANCE_STORE_TABLE'].split('.')
    receipt_table = decision_table+'_receipts'
    audit_table = owner_env['GOVERNANCE_AUDIT_TABLE'].split('.')[1]
    key = uuid.uuid4().hex
    body = proposal(decision_id='failure-'+key)
    with psycopg.connect(owner_env['GOVERNANCE_STORE_DSN']) as conn:
        if failure == 'receipt':
            # Reservation succeeds, final immutable receipt write fails.
            conn.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT reject_receipt CHECK (NOT (payload ? 'response')) NOT VALID").format(sql.Identifier(schema, receipt_table)))
        else:
            conn.execute(sql.SQL("CREATE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'isolated deferred commit failure'; END $$").format(sql.Identifier(schema, 'fail_commit')))
            conn.execute(sql.SQL('CREATE CONSTRAINT TRIGGER fail_commit AFTER INSERT ON {} DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {}()').format(sql.Identifier(schema, audit_table), sql.Identifier(schema, 'fail_commit')))
    try:
        response = post(mounted, '', owner_env, body, key)
        assert response.status_code == 503, response.text
        readback = httpx.get(mounted+'/api/governance/approvals/'+body['decision_id'], headers=headers(owner_env))
        assert readback.status_code == 404
        with psycopg.connect(owner_env['GOVERNANCE_STORE_DSN']) as conn:
            for table in [decision_table, receipt_table, audit_table]:
                # No command, response or event from the failed transaction is durable.
                count = conn.execute(sql.SQL('SELECT count(*) FROM {} WHERE payload::text LIKE %s').format(sql.Identifier(schema, table)), ('%'+body['decision_id']+'%',)).fetchone()[0]
                assert count == 0
    finally:
        with psycopg.connect(owner_env['GOVERNANCE_STORE_DSN']) as conn:
            if failure == 'receipt':
                conn.execute(sql.SQL('ALTER TABLE {} DROP CONSTRAINT reject_receipt').format(sql.Identifier(schema, receipt_table)))
            else:
                conn.execute(sql.SQL('DROP TRIGGER fail_commit ON {}').format(sql.Identifier(schema, audit_table)))
                conn.execute(sql.SQL('DROP FUNCTION {}()').format(sql.Identifier(schema, 'fail_commit')))
    retry = post(mounted, '', owner_env, body, key)
    assert retry.status_code == 201, retry.text
    assert post(mounted, '', owner_env, body, key).json() == retry.json()


def test_persona_exact_owner_predicates_and_revocation(mounted, owner_env):
    from services.persona.write_owner import HttpGovernanceApprovalVerifier
    decision = approved(mounted, owner_env, target_type='persona_training_target', target_id='persona-isolated',
                        persona_id='persona-isolated', target_version='1', session_id='session-isolated',
                        candidate_digest='a'*64, proof_digest='b'*64)
    verifier = HttpGovernanceApprovalVerifier(base_url=mounted, service_token=token(
        owner_env['PANTHEON_GOVERNANCE_JWT_SECRET'], roles=['approval_reader']))
    target = dict(approval_decision_id=decision['decision_id'], approval_decision_ref=decision['decision_id'],
                  target_version='1', persona_id='persona-isolated', tenant_id='synthetic-tenant',
                  session_id='session-isolated', candidate_digest='a'*64, proof_digest='b'*64)
    assert verifier.verify_training_target_approval(**target)
    for field in target:
        assert not verifier.verify_training_target_approval(**{**target, field: 'wrong-'+field}), field
    revoked = post(mounted, '/'+decision['decision_id']+'/revoke', owner_env,
                   dict(expected_version=3, actor_id='synthetic-reviewer', actor_role='risk_owner'), roles=['risk_owner'])
    assert revoked.status_code == 200, revoked.text
    assert not verifier.verify_training_target_approval(**target)


def test_original_approved_receipt_survives_revocation_and_process_restart(mounted, owner_env):
    created = post(mounted, '', owner_env, proposal()).json()
    path = '/'+created['decision_id']
    assert post(mounted, path+'/review', owner_env, dict(expected_version=1, actor_id='synthetic-reviewer', actor_role='governance_reviewer')).status_code == 200
    body = dict(expected_version=2, actor_id='synthetic-reviewer', actor_role='governance_reviewer', outcome='approved', rationale='response loss')
    key = uuid.uuid4().hex
    # Discard the committed response body at the client boundary.
    with httpx.stream('POST', mounted+'/api/governance/approvals'+path+'/decide', json=body, headers=headers(owner_env, key)) as response:
        assert response.status_code == 200
    original = httpx.get(mounted+'/api/governance/approvals'+path, headers=headers(owner_env)).json()
    assert original['decision'] == 'approved' and original['version'] == 3
    revoked = post(mounted, path+'/revoke', owner_env, dict(expected_version=3, actor_id='synthetic-reviewer', actor_role='risk_owner'), roles=['risk_owner'])
    assert revoked.status_code == 200
    with server(owner_env) as restarted:
        retry = post(restarted, path+'/decide', owner_env, body, key)
        assert retry.status_code == 200 and retry.json() == original
        current = httpx.get(restarted+'/api/governance/approvals'+path, headers=headers(owner_env)).json()
        assert current['decision_state'] == 'revoked' and current['version'] == 4


@pytest.fixture(scope='module')
def owner_chain(owner_env):
    with approved_registry_owners(owner_env) as owners:
        yield owners


@pytest.mark.parametrize('invalid', ['target', 'version', 'digest', 'tenant', 'conditions', 'expired', 'revoked', 'missing'])
def test_registry_rejects_invalid_owner_decision_without_transition(owner_chain, owner_env, invalid):
    owners = owner_chain
    with httpx.Client(base_url=owners['registry_url'], headers={'Authorization': 'Bearer '+owners['registry_token']}, timeout=10) as client:
        result = client.post('/api/registry/entries', json={
            'artifact_type': 'model_artifact', 'strategy_id': 'invalid-'+uuid.uuid4().hex,
            'version': '1.0.0', 'artifact_state': 'draft', 'checksum': 'sha256:'+'a'*64,
            'lineage': {'source_run_ids': ['isolated-negative']},
            'storage_ref': {'backend': 'object_store', 'path': 'isolated.bin'}})
        assert result.status_code == 200, result.text
        identity = result.json()['entry']['registry_id']
        candidate = client.post(f'/api/registry/entries/{identity}/advance', json={'target_state': 'candidate', 'expected_artifact_state': 'draft'}).json()['entry']
        fields = dict(target_id=identity, candidate_digest=candidate['checksum'])
        if invalid == 'target': fields['target_id'] = 'wrong-target'
        if invalid == 'version': fields['target_version'] = '2.0.0'
        if invalid == 'digest': fields['candidate_digest'] = 'wrong-digest'
        if invalid == 'expired': fields['expires_at'] = '2000-01-01T00:00:00Z'
        if invalid == 'tenant':
            # A separate verified tenant owns this private decision.
            r = post(owners['governance_url'], '', owner_env, proposal(tenant_id='other-tenant', **fields), tenant_id='other-tenant')
            assert r.status_code == 201, r.text
            decision = r.json()
        elif invalid == 'conditions':
            r = post(owners['governance_url'], '', owner_env, proposal(**fields))
            decision = r.json()
            path = '/'+decision['decision_id']
            assert post(owners['governance_url'], path+'/review', owner_env, dict(expected_version=1, actor_id='synthetic-reviewer', actor_role='governance_reviewer')).status_code == 200
            r = post(owners['governance_url'], path+'/decide', owner_env, dict(expected_version=2, actor_id='synthetic-reviewer', actor_role='governance_reviewer', outcome='approved_with_conditions', conditions=['pending'], rationale='conditional proof'))
            assert r.status_code == 200
            decision = r.json()
        else:
            decision = approved(owners['governance_url'], owner_env, **fields)
        if invalid == 'revoked':
            r = post(owners['governance_url'], '/'+decision['decision_id']+'/revoke', owner_env, dict(expected_version=3, actor_id='synthetic-reviewer', actor_role='risk_owner'), roles=['risk_owner'])
            assert r.status_code == 200
        command = dict(target_state='approved', expected_artifact_state='candidate',
                       expected_version=candidate['version'], expected_updated_at=candidate['updated_at'],
                       command_key=uuid.uuid4().hex, approval_decision_id=('missing' if invalid == 'missing' else decision['decision_id']))
        rejected = client.post(f'/api/registry/entries/{identity}/advance', json=command)
        assert rejected.status_code == 400, rejected.text
        assert client.get(f'/api/registry/entries/{identity}').json()['entry'] == candidate


def test_registry_original_approval_receipt_and_evidence_after_restart(owner_chain):
    owners = owner_chain
    assert owners['entry']['approval_evidence'] == owners['decision']
    with server(owners['registry_env'], 'services.registry.service:app') as restarted:
        with httpx.Client(base_url=restarted, headers={'Authorization': 'Bearer '+owners['registry_token']}, timeout=10) as client:
            path = '/api/registry/entries/'+owners['entry']['registry_id']
            assert client.get(path).json() == owners['approved_view']
            replay = client.post(path+'/advance', json=owners['approval_command'])
            assert replay.status_code == 200, replay.text
            assert replay.json() == owners['approved_view']
            conflict = client.post(path+'/advance', json={**owners['approval_command'], 'approval_decision_id': 'another-decision'})
            assert conflict.status_code == 409, conflict.text


def test_every_mounted_approval_path_rejects_missing_principal_and_header_escalation(mounted, owner_env):
    decision = approved(mounted, owner_env)
    root = mounted+'/api/governance/approvals'
    paths = [('', 'GET', None), ('/latest-approved?target_type=registry_entry&target_id=synthetic-artifact', 'GET', None),
             ('/'+decision['decision_id'], 'GET', None), ('', 'POST', proposal())]
    for operation in ['review', 'decide', 'revoke']:
        body = dict(expected_version=3, actor_id='synthetic-reviewer', actor_role='risk_owner')
        if operation == 'decide': body.update(outcome='approved', rationale='forged')
        paths.append(('/'+decision['decision_id']+'/'+operation, 'POST', body))
    for suffix, method, body in paths:
        r = httpx.request(method, root+suffix, json=body, headers={'Idempotency-Key': uuid.uuid4().hex, 'X-Actor-Role': 'risk_owner', 'X-Tenant-Id': 'synthetic-tenant'})
        assert r.status_code == 401, (method, suffix, r.text)


# ---------------------------------------------------------------------------
# Operator proposal authority and PROPOSED->decide in one owner CAS callback.
# In-memory store mirroring execute_command (tenant 404, expected_version CAS,
# idempotent replay): needs no database.
# ---------------------------------------------------------------------------
import copy as _copy
import hashlib as _hashlib
import json as _json

from fastapi.testclient import TestClient as _TestClient
from services.governance import main as _gov_main
from services.governance.pg_store import ApprovalCommandConflict, ApprovalCommandNotFound
from approval_decision import ApprovalDecision  # type: ignore

OP_SECRET = "s" * 40
OP_TENANT = "tenant-op"
OP_SUBJECT = {"binding_id": "b1", "persona_id": "p1", "capital_pool_id": "pool1", "risk_direction": "increase"}


class OperatorMemoryStore:
    def __init__(self):
        self.rows, self.receipts = {}, {}

    def get(self, decision_id):
        row = self.rows.get(decision_id)
        return ApprovalDecision.from_dict(_copy.deepcopy(row)) if row else None

    def list_all(
        self,
        *,
        tenant_id=None,
        decision_states=None,
        decision_ids=None,
        target_type=None,
        target_id=None,
        risk_level=None,
    ):
        state_values = (
            {s.value if hasattr(s, "value") else str(s) for s in decision_states}
            if decision_states is not None
            else None
        )
        if state_values is not None and not state_values:
            return []
        id_values = (
            {str(did).strip() for did in decision_ids if str(did).strip()}
            if decision_ids is not None
            else None
        )
        if id_values is not None and not id_values:
            return []
        tt_value = (
            target_type.value if hasattr(target_type, "value") else str(target_type)
        ) if target_type is not None else None
        rl_value = (
            risk_level.value if hasattr(risk_level, "value") else str(risk_level)
        ) if risk_level is not None else None
        out = []
        for key, row in self.rows.items():
            if tenant_id is not None and (row.get("tenant_id") or "pantheon-system") != str(tenant_id):
                continue
            if state_values is not None and str(row.get("decision_state") or "") not in state_values:
                continue
            if id_values is not None and str(row.get("decision_id") or key) not in id_values:
                continue
            if tt_value is not None and str(row.get("target_type") or "") != tt_value:
                continue
            if target_id is not None and str(row.get("target_id") or "") != str(target_id):
                continue
            if rl_value is not None and str(row.get("risk_level") or "") != rl_value:
                continue
            out.append(ApprovalDecision.from_dict(_copy.deepcopy(row)))
        return out

    def find_by_target(self, target_type, target_id):
        return [d for d in self.list_all() if d.target_id == target_id]

    def execute_command(self, *, command, mutate, audit_store):
        digest = _hashlib.sha256(_json.dumps(command, sort_keys=True).encode()).hexdigest()
        key = (command["tenant_id"], command["actor_id"], command["idempotency_key"])
        if key in self.receipts:
            if self.receipts[key][0] != digest:
                raise ApprovalCommandConflict("Idempotency key has different command content")
            return self.receipts[key][1]
        base = self.rows.get(command["decision_id"])
        if base and base["tenant_id"] != command["tenant_id"]:
            raise ApprovalCommandNotFound("Approval decision not found")
        if (base.get("version", 0) if base else 0) != command["expected_version"]:
            raise ApprovalCommandConflict("Approval base version is stale")
        decision = mutate(ApprovalDecision.from_dict(_copy.deepcopy(base)) if base else None)
        decision.version = command["expected_version"] + 1
        decision.event_id = f"evt-{decision.version}"
        self.rows[decision.decision_id] = payload = decision.to_dict()
        self.receipts[key] = (digest, payload)
        return payload


@pytest.fixture()
def op_owner(monkeypatch):
    for name, value in {"JWT_SECRET": OP_SECRET, "JWT_ISSUER": "iss", "JWT_AUDIENCE": "aud"}.items():
        monkeypatch.setenv(f"PANTHEON_GOVERNANCE_{name}", value)
    monkeypatch.setattr(_gov_main, "store", OperatorMemoryStore())
    return _TestClient(_gov_main.app)


def op_auth(sub, role, tenant=OP_TENANT, key=None):
    result = {"Authorization": "Bearer " + token(OP_SECRET, sub=sub, roles=[role], tenant_id=tenant, iss="iss", aud="aud")}
    if key:
        result["Idempotency-Key"] = key
    return result


def op_proposal(**overrides):
    body = dict(target_type="capital_binding_activation", target_id="b1", target_version="1", risk_level="medium",
                tenant_id=OP_TENANT, owner_user_id="op-1", expected_version=0, subject=OP_SUBJECT, decision_id="d1")
    body.update(overrides)
    return body


def op_vote(sub, role, version, outcome="approved", key="k", held=None):
    return {"json": {"expected_version": version, "actor_role": role, "actor_id": sub, "outcome": outcome,
                     "rationale": "reviewed", "expires_at": "2099-01-01T00:00:00Z"},
            "headers": op_auth(sub, held or role, key=key)}


def test_operator_proposes_and_reads_only_within_own_tenant_and_owner(op_owner):
    assert op_owner.post("/api/governance/approvals", json=op_proposal(), headers=op_auth("op-1", "operator", key="p")).status_code == 201
    assert op_owner.get("/api/governance/approvals/d1", headers=op_auth("op-1", "operator")).json()["version"] == 1
    assert op_owner.get("/api/governance/approvals/d1", headers=op_auth("op-2", "operator", tenant="other")).status_code == 404
    assert op_owner.post("/api/governance/approvals", json=op_proposal(decision_id="d2", owner_user_id="op-2"),
                      headers=op_auth("op-1", "operator", key="q")).status_code == 403
    assert op_owner.post("/api/governance/approvals", json=op_proposal(decision_id="d3", tenant_id="other"),
                      headers=op_auth("op-1", "operator", key="r")).status_code == 403


def test_operator_cannot_decide_and_proposer_cannot_vote(op_owner):
    op_owner.post("/api/governance/approvals", json=op_proposal(owner_user_id="rev-1"),
               headers=op_auth("rev-1", "operator", key="p"))
    assert op_owner.post("/api/governance/approvals/d1/decide", **op_vote("op-1", "governance_reviewer", 1, held="operator")).status_code == 403
    denied = op_owner.post("/api/governance/approvals/d1/decide", **op_vote("rev-1", "governance_reviewer", 1))
    assert denied.status_code == 400 and "proposer" in denied.text


def test_two_distinct_voters_complete_target_and_first_vote_stays_under_review(op_owner):
    op_owner.post("/api/governance/approvals", json=op_proposal(), headers=op_auth("op-1", "operator", key="p"))
    first = op_owner.post("/api/governance/approvals/d1/decide", **op_vote("rev-1", "governance_reviewer", 1, key="v1"))
    assert first.status_code == 200, first.text
    assert first.json()["decision_state"] == "under_review" and first.json()["version"] == 2
    stale = op_owner.post("/api/governance/approvals/d1/decide", **op_vote("rk-1", "risk_owner", 1, key="v2"))
    assert stale.status_code == 409
    replay = op_owner.post("/api/governance/approvals/d1/decide", **op_vote("rev-1", "governance_reviewer", 1, key="v1"))
    assert replay.json() == first.json()
    second = op_owner.post("/api/governance/approvals/d1/decide", **op_vote("rk-1", "risk_owner", 2, key="v3"))
    assert second.status_code == 200 and second.json()["decision_state"] == "decided" and second.json()["version"] == 3


@pytest.fixture()
def dual_auth_owner(monkeypatch, tmp_path):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_nums = priv.public_key().public_numbers()
    b64u = lambda b: base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")
    jwk = {
        "kty": "RSA",
        "kid": "gov-dual-kid-1",
        "use": "sig",
        "alg": "RS256",
        "n": b64u(pub_nums.n.to_bytes((pub_nums.n.bit_length() + 7) // 8, "big")),
        "e": b64u(pub_nums.e.to_bytes((pub_nums.e.bit_length() + 7) // 8, "big")),
    }
    jwks_path = tmp_path / "jwks.json"
    jwks_path.write_text(json.dumps({"keys": [jwk]}), encoding="utf-8")
    jwks_uri = f"file://{jwks_path}"
    discovery_path = tmp_path / "openid-configuration.json"
    discovery_path.write_text(
        json.dumps({"issuer": "https://idp.pantheon.internal", "jwks_uri": jwks_uri}),
        encoding="utf-8",
    )
    discovery_uri = f"file://{discovery_path}"

    env_Cfg = {
        "AUTH_MODE": "strict",
        "JWT_SECRET": OP_SECRET,
        "JWT_ISSUER": "https://auth.pantheon.internal",
        "JWT_AUDIENCE": "pantheon-runtime",
        "OIDC_ISSUER": "https://idp.pantheon.internal",
        "OIDC_AUDIENCE": "pantheon-oidc-aud",
        "JWKS_URI": jwks_uri,
        "OIDC_DISCOVERY_URL": discovery_uri,
        "ROLE_CLAIMS": "roles,groups",
        "ROLE_MAP": (
            "pantheon-operator=operator;"
            "pantheon-reviewer=governance_reviewer;"
            "pantheon-risk=risk_owner;"
            "pantheon-viewer=viewer"
        ),
        "ROLE_MAP_MODE": "strict",
        "REQUIRE_EMAIL_VERIFIED": "true",
    }
    for name, value in env_Cfg.items():
        monkeypatch.setenv(f"PANTHEON_GOVERNANCE_{name}", value)
    monkeypatch.setattr(_gov_main, "store", OperatorMemoryStore())

    def sign_rs256(**overrides):
        claims = {
            "iss": "https://idp.pantheon.internal",
            "aud": "pantheon-oidc-aud",
            "sub": "idp-op-1",
            "tenant_id": OP_TENANT,
            "groups": ["pantheon-operator"],
            "email_verified": True,
            "exp": time.time() + 900,
        }
        claims.update(overrides)
        claims = {k: v for k, v in claims.items() if v is not None}
        hdr = b64u(json.dumps({"alg": "RS256", "typ": "JWT", "kid": "gov-dual-kid-1"}, separators=(",", ":")).encode())
        pld = b64u(json.dumps(claims, separators=(",", ":")).encode())
        sig = priv.sign(f"{hdr}.{pld}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        return f"{hdr}.{pld}.{b64u(sig)}"

    def sign_hs256(secret=OP_SECRET, **overrides):
        claims = {
            "iss": "https://auth.pantheon.internal",
            "aud": "pantheon-runtime",
            "sub": "svc-op-1",
            "tenant_id": OP_TENANT,
            "roles": ["operator"],
            "exp": time.time() + 900,
        }
        claims.update(overrides)
        return token(secret, **claims)

    return _TestClient(_gov_main.app), sign_rs256, sign_hs256


def test_dual_auth_idp_rs256_via_jwks_and_discovery_plus_role_map(dual_auth_owner, monkeypatch):
    client, sign_rs256, _ = dual_auth_owner
    op_hdr = lambda key=None, **claims: {
        "Authorization": f"Bearer {sign_rs256(**claims)}",
        **({"Idempotency-Key": key} if key else {}),
    }

    created = client.post(
        "/api/governance/approvals",
        json=op_proposal(decision_id="d-rs256", owner_user_id="idp-op-1"),
        headers=op_hdr("k-prop"),
    )
    assert created.status_code == 201, created.text
    assert client.get("/api/governance/approvals/d-rs256", headers=op_hdr()).status_code == 200
    assert len(client.get("/api/governance/approvals", headers=op_hdr()).json()) == 1

    # Also verify OIDC discovery resolution when JWKS_URI is unset.
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWKS_URI", "")
    v1 = client.post(
        "/api/governance/approvals/d-rs256/decide",
        json={
            "expected_version": 1,
            "actor_role": "governance_reviewer",
            "actor_id": "idp-rev-1",
            "outcome": "approved",
            "rationale": "rs256 review 1",
            "expires_at": "2099-01-01T00:00:00Z",
        },
        headers=op_hdr("k-v1", sub="idp-rev-1", groups=["pantheon-reviewer"]),
    )
    assert v1.status_code == 200 and v1.json()["decision_state"] == "under_review"
    v2 = client.post(
        "/api/governance/approvals/d-rs256/decide",
        json={
            "expected_version": 2,
            "actor_role": "risk_owner",
            "actor_id": "idp-risk-1",
            "outcome": "approved",
            "rationale": "rs256 review 2",
            "expires_at": "2099-01-01T00:00:00Z",
        },
        headers=op_hdr("k-v2", sub="idp-risk-1", groups=["pantheon-risk"]),
    )
    assert v2.status_code == 200 and v2.json()["decision_state"] == "decided"

    # Forwarded PANTHEON_GOVERNANCE_REQUIRE_EMAIL_VERIFIED rejects unverified IdP tokens.
    for unverified in ({'email_verified': False}, {'email_verified': None}):
        r = client.get("/api/governance/approvals/d-rs256", headers=op_hdr(**unverified))
        assert r.status_code == 401, r.text

    # Strict role-map and claim checks remain fail-closed; viewer has no approval read/write role.
    assert client.get("/api/governance/approvals/d-rs256", headers=op_hdr(groups=["unmapped-group"])).status_code == 401
    assert client.get("/api/governance/approvals/d-rs256", headers=op_hdr(groups=["pantheon-viewer"])).status_code == 403
    for bad_claims in (
        {"sub": None},
        {"sub": "  "},
        {"tenant_id": None},
        {"tenant_id": "  "},
        {"groups": []},
        {"iss": "https://wrong.idp.internal"},
        {"aud": "wrong-aud"},
        {"exp": time.time() - 10},
    ):
        r = client.get("/api/governance/approvals/d-rs256", headers=op_hdr(**bad_claims))
        assert r.status_code == 401, (bad_claims, r.text)

    # Body owner/tenant/actor mismatch remains 403; cross-tenant read remains 404.
    assert client.post(
        "/api/governance/approvals",
        json=op_proposal(decision_id="d-bad-owner", owner_user_id="other-op"),
        headers=op_hdr("k-bad-owner"),
    ).status_code == 403
    assert client.get("/api/governance/approvals/d-rs256", headers=op_hdr(tenant_id="other-tenant")).status_code == 404


def test_dual_auth_internal_hs256_accepted_when_jwks_and_discovery_configured(dual_auth_owner, monkeypatch):
    client, _, sign_hs256 = dual_auth_owner
    hs_hdr = lambda key=None, secret=OP_SECRET, **claims: {
        "Authorization": f"Bearer {sign_hs256(secret=secret, **claims)}",
        **({"Idempotency-Key": key} if key else {}),
    }

    # Internal HS256 tokens (without email_verified or external group claims) work alongside JWKS + discovery.
    created = client.post(
        "/api/governance/approvals",
        json=op_proposal(decision_id="d-hs256", owner_user_id="svc-op-1"),
        headers=hs_hdr("k-hs-prop"),
    )
    assert created.status_code == 201, created.text

    read_res = client.get(
        "/api/governance/approvals/d-hs256",
        headers=hs_hdr(sub="svc-reader-1", roles=["approval_reader"]),
    )
    assert read_res.status_code == 200 and read_res.json()["decision_id"] == "d-hs256"

    # Also verify when JWKS_URI is empty and only OIDC_DISCOVERY_URL is set.
    monkeypatch.setenv("PANTHEON_GOVERNANCE_JWKS_URI", "")
    v1 = client.post(
        "/api/governance/approvals/d-hs256/decide",
        json={
            "expected_version": 1,
            "actor_role": "governance_reviewer",
            "actor_id": "svc-rev-1",
            "outcome": "approved",
            "rationale": "internal hs256 vote 1",
            "expires_at": "2099-01-01T00:00:00Z",
        },
        headers=hs_hdr("k-hs-v1", sub="svc-rev-1", roles=["governance_reviewer"]),
    )
    assert v1.status_code == 200 and v1.json()["decision_state"] == "under_review"
    decided = client.post(
        "/api/governance/approvals/d-hs256/decide",
        json={
            "expected_version": 2,
            "actor_role": "risk_owner",
            "actor_id": "svc-risk-1",
            "outcome": "approved",
            "rationale": "internal hs256 vote 2",
            "expires_at": "2099-01-01T00:00:00Z",
        },
        headers=hs_hdr("k-hs-v2", sub="svc-risk-1", roles=["risk_owner"]),
    )
    assert decided.status_code == 200 and decided.json()["decision"] == "approved"

    # Every strict claim and body check is preserved on the internal HS256 path.
    for bad_claims in (
        {"sub": None},
        {"sub": "  "},
        {"tenant_id": None},
        {"tenant_id": "  "},
        {"roles": []},
        {"iss": "https://idp.pantheon.internal"},
        {"aud": "pantheon-oidc-aud"},
        {"exp": time.time() - 10},
    ):
        r = client.get("/api/governance/approvals/d-hs256", headers=hs_hdr(**bad_claims))
        assert r.status_code in (401, 403), (bad_claims, r.text)
    assert client.get(
        "/api/governance/approvals/d-hs256",
        headers=hs_hdr(secret="wrong-secret-" + OP_SECRET),
    ).status_code == 401
    assert client.get(
        "/api/governance/approvals/d-hs256",
        headers=hs_hdr(sub="svc-reader-1", roles=["approval_reader"], tenant_id="other-tenant"),
    ).status_code == 404
    assert client.post(
        "/api/governance/approvals/d-hs256/revoke",
        json={"expected_version": 3, "actor_id": "svc-rev-1", "actor_role": "risk_owner"},
        headers=hs_hdr("k-hs-rev", sub="svc-rev-1", roles=["governance_reviewer"]),
    ).status_code == 403


def test_original_sensitive_lesson_end_to_end_real_postgres_governance_bff_memory(
    mounted, owner_env, monkeypatch, tmp_path
):
    """Full disposable BFF/Memory/Persona + mounted real-PostgreSQL Governance proof (zero mocked approval dicts)."""
    import io
    from urllib.error import HTTPError
    from fastapi.testclient import TestClient
    from services.control_plane.bff import trade_journal
    from services.memory import main as memory_main
    from services.persona.lesson_governance import TradeLessonCandidateStore
    from services.persona.write_owner import CreatePersonaRequest, PersistentPersonaOwner, create_app

    secret = owner_env["PANTHEON_GOVERNANCE_JWT_SECRET"]
    issuer = owner_env["PANTHEON_GOVERNANCE_JWT_ISSUER"]
    audience = owner_env["PANTHEON_GOVERNANCE_JWT_AUDIENCE"]
    tenant = "tenant-pg-lesson"

    for prefix in ("PANTHEON_BFF", "PANTHEON_RUNTIME", "PANTHEON_MEMORY", "PERSONA"):
        monkeypatch.setenv(prefix + "_AUTH_MODE", "strict")
        monkeypatch.setenv(prefix + "_JWT_SECRET", secret)
        monkeypatch.setenv(prefix + "_JWT_ISSUER", issuer)
        monkeypatch.setenv(prefix + "_JWT_AUDIENCE", audience)
    monkeypatch.delenv("PANTHEON_BFF_AUTH_STUB", raising=False)
    monkeypatch.delenv("PANTHEON_TRADE_JOURNAL_COMMAND_OWNER_URL", raising=False)
    monkeypatch.delenv("PANTHEON_GOVERNANCE_AUTH_TOKEN", raising=False)
    # Match hosted dev Memory wiring: ONLY PANTHEON_GOVERNANCE_AUTHZ_URL (no separate API/service URL or static token).
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "remote")
    monkeypatch.setenv("PANTHEON_GOVERNANCE_AUTHZ_URL", mounted)
    monkeypatch.delenv("PANTHEON_GOVERNANCE_API_URL", raising=False)
    monkeypatch.delenv("PANTHEON_GOVERNANCE_SERVICE_URL", raising=False)
    monkeypatch.setenv("PANTHEON_GOVERNANCE_APPROVAL_API_URL", mounted)
    monkeypatch.setenv("PANTHEON_MEMORY_API_URL", "http://test-memory")
    monkeypatch.setenv("PERSONA_URL", "http://test-persona")
    monkeypatch.setenv("PANTHEON_BFF_DATA_DIR", str(tmp_path / "bff"))
    monkeypatch.setenv("RANKING_STORE_DSN", owner_env["GOVERNANCE_STORE_DSN"])
    candidate_path = tmp_path / "trade_lesson_candidates.json"
    monkeypatch.setenv("PANTHEON_TRADE_LESSON_CANDIDATE_STORE", str(candidate_path))
    monkeypatch.setenv("PANTHEON_PERSONA_MEMORY_STORE", str(tmp_path / "persona_memory.json"))
    monkeypatch.setenv("PANTHEON_MEMORY_STORE", str(tmp_path / "institutional_memory.json"))

    def jwt_hdr(sub="op-human", roles=("operator",), tid=tenant, key=None):
        tok = token(secret, sub=sub, roles=list(roles), tenant_id=tid, iss=issuer, aud=audience)
        h = {"Authorization": f"Bearer {tok}", "X-Tenant-Id": tid}
        if key:
            h["Idempotency-Key"] = key
        return h

    persona_path = tmp_path / "personas.json"
    persona_owner = PersistentPersonaOwner.from_json_path(persona_path)
    lesson_specs = [
        ("lesson-sens-1", "position sizing", "Reduce max exposure per trade", "proposed"),
        ("lesson-sens-pre-pending", "pre-trade governance", "Add pre-trade risk check", "pending_review"),
        ("lesson-sens-sibling", "scheduled_pattern/position sizing", "Cap overnight leverage", "proposed"),
        ("lesson-sens-rejected", "risk", "Increase drawdown threshold", "proposed"),
    ]
    reflection = {
        "reflection_id": "refl-pg-1",
        "persona_id": "p-chengchuan",
        "trigger": "scheduled_pattern",
        "environment": "paper",
        "review_state": "proposed",
        "mistakes": [],
        "counterfactuals": [],
        "lesson_candidates": [
            {"lesson_candidate_id": cid, "scope": scope, "proposed_change": change, "confidence": 0.85, "review_state": "proposed"}
            for cid, scope, change, _ in lesson_specs
        ],
    }
    persona_owner.create(CreatePersonaRequest(
        actor_id="fixture", persona_id="p-chengchuan", name="Chengchuan", mandate="Paper",
        tenant_id=tenant, metadata={"trade_reflections": [reflection]},
    ))

    import urllib.request as _urllib_request
    _real_urlopen = _urllib_request.urlopen

    def build_stack():
        p_client = TestClient(create_app(PersistentPersonaOwner.from_json_path(persona_path)))
        m_client = TestClient(memory_main.app)

        def transport(req, timeout=5):
            if req.full_url.startswith("http://127.0.0.1:"):
                return _real_urlopen(req, timeout=timeout)
            if req.full_url.startswith("http://test-memory"):
                resp = m_client.request(req.get_method(), req.full_url.removeprefix("http://test-memory"),
                                        content=req.data, headers=dict(req.header_items()))
            else:
                assert req.full_url.startswith("http://test-persona"), req.full_url
                resp = p_client.request(req.get_method(), req.full_url.removeprefix("http://test-persona"),
                                        content=req.data, headers=dict(req.header_items()))
            if resp.status_code >= 400:
                raise HTTPError(req.full_url, resp.status_code, "owner rejection", {}, io.BytesIO(resp.content))
            out = io.BytesIO(resp.content)
            out.status = resp.status_code
            return out

        monkeypatch.setattr(trade_journal.urllib_request, "urlopen", transport)
        from services.control_plane.bff import main as bff_main
        return TestClient(bff_main.app), m_client

    bff, mem = build_stack()
    for cid, scope, change, initial_state in lesson_specs:
        cand = {
            "lesson_candidate_id": cid, "reflection_id": "refl-pg-1", "persona_id": "p-chengchuan",
            "tenant_id": tenant, "trade_episode_ids": ["ep-1"], "scope": scope, "proposed_change": change,
            "confidence": 0.85, "review_state": initial_state, "created_at": "2026-12-01T00:00:00Z",
            "updated_at": "2026-12-01T00:00:00Z", "expiry": "2099-01-01T00:00:00Z", "reflection_version": "v1",
        }
        r = mem.post("/api/memory/trade-lessons", json=cand, headers=jwt_hdr())
        assert r.status_code == 201, r.text

    base_path = "/bff/personas/p-chengchuan"
    # 1. Pre-submit readback: all 4 candidates show not_requested, 0 Governance records exist.
    pre_rows = {c["id"]: c for c in bff.get(base_path + "/trade-reflections", headers=jwt_hdr()).json()["data"][0]["lesson_candidates"]}
    assert pre_rows["lesson-sens-1"]["governance_review"]["status"] == "not_requested"
    assert pre_rows["lesson-sens-pre-pending"]["review_state"] == "pending_review"
    assert pre_rows["lesson-sens-pre-pending"]["governance_review"]["status"] == "not_requested"

    # 2. English magic words or gov-approval-default cannot endorse without a real Governance approval.
    for extra in ({}, {"facts_snapshot_ref": "gov-approval-default"}):
        denied = bff.post(
            base_path + "/trade-lessons/lesson-sens-1:decide",
            headers=jwt_hdr(key="deny-before-" + uuid.uuid4().hex),
            json={"reason": "Approval app-100 reviewed with deployment plan-200.", "decision": "endorsed", **extra},
        )
        assert denied.status_code == 403, denied.text
        assert "gov-approval-default" not in denied.json()["error"]["message"] or extra.get("facts_snapshot_ref") == "gov-approval-default"

    # 3. Concurrent submit-review on proposed candidate creates exactly ONE pending Governance decision.
    def submit_one(idx):
        return bff.post(
            base_path + "/trade-lessons/lesson-sens-1:submit-review",
            headers=jwt_hdr(sub=f"op-human-{idx}", key=f"sub-conc-{idx}"),
            json={"reason": "請治理審核此次倉位規則調整。"},
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        conc_results = list(pool.map(submit_one, range(3)))
    assert all(r.status_code == 202 for r in conc_results), [r.text for r in conc_results]
    decision_ids = {r.json()["data"]["governance_decision_id"] for r in conc_results}
    assert len(decision_ids) == 1
    dec_id = decision_ids.pop()
    assert dec_id and dec_id.startswith("apv-tlc-")
    assert all(r.json()["data"]["review_state"] == "pending_review" and r.json()["data"]["receipt"] is None for r in conc_results)
    gov_list = httpx.get(
        mounted + "/api/governance/approvals",
        params={"target_type": "trade_lesson_candidate", "target_id": "lesson-sens-1"},
        headers=jwt_hdr(), timeout=5,
    ).json()
    assert len(gov_list) == 1 and gov_list[0]["decision_id"] == dec_id and gov_list[0]["decision_state"] == "proposed"

    # 4. Pre-existing pending_review candidate from before this change also creates its Governance decision.
    pre_pending_sub = bff.post(
        base_path + "/trade-lessons/lesson-sens-pre-pending:submit-review",
        headers=jwt_hdr(key="sub-pre-pending"),
        json={"reason": "補送既有待審核項目至治理系統。"},
    )
    assert pre_pending_sub.status_code == 202, pre_pending_sub.text
    pre_pending_dec_id = pre_pending_sub.json()["data"]["governance_decision_id"]
    assert pre_pending_dec_id and pre_pending_dec_id != dec_id

    # 5. Operator and automated_gate cannot decide in Governance; endorse while pending fails closed.
    assert httpx.post(
        f"{mounted}/api/governance/approvals/{dec_id}/decide",
        headers=jwt_hdr(roles=("operator",), key="op-cannot-decide"),
        json={"expected_version": 1, "actor_role": "governance_reviewer", "actor_id": "op-human", "outcome": "approved", "rationale": "forged"},
        timeout=5,
    ).status_code == 403
    assert httpx.post(
        f"{mounted}/api/governance/approvals/{dec_id}/decide",
        headers=jwt_hdr(sub="bot-1", roles=("automated_gate",), key="bot-cannot-decide"),
        json={"expected_version": 1, "actor_role": "automated_gate", "actor_id": "bot-1", "outcome": "approved", "rationale": "auto"},
        timeout=5,
    ).status_code == 400
    still_pending = bff.post(
        base_path + "/trade-lessons/lesson-sens-1:decide",
        headers=jwt_hdr(key="endorse-while-pending"),
        json={"reason": "Approval app-1 with deployment plan-2", "decision": "endorsed"},
    )
    assert still_pending.status_code == 403 and still_pending.json()["error"]["code"] == "governance_approval_pending"

    # 6. Authorized existing human reviewer decides in Governance; owner re-reads; operator endorses in zh-TW.
    decided_gov = httpx.post(
        f"{mounted}/api/governance/approvals/{dec_id}/decide",
        headers=jwt_hdr(sub="human-rev-1", roles=("governance_reviewer",), key="gov-approve-1"),
        json={"expected_version": 1, "actor_role": "governance_reviewer", "actor_id": "human-rev-1", "outcome": "approved", "rationale": "核准此紙上規則候選。"},
        timeout=5,
    )
    assert decided_gov.status_code == 200, decided_gov.text
    assert decided_gov.json()["decision_state"] == "decided" and decided_gov.json()["decision"] == "approved"

    mid_rows = {c["id"]: c for c in bff.get(base_path + "/trade-reflections", headers=jwt_hdr()).json()["data"][0]["lesson_candidates"]}
    assert mid_rows["lesson-sens-1"]["governance_review"]["status"] == "approved"
    assert mid_rows["lesson-sens-1"]["governance_review"]["endorsement_ready"] is True
    assert mid_rows["lesson-sens-1"]["governance_review"]["decision_id"] == dec_id
    assert mid_rows["lesson-sens-sibling"]["review_state"] == "proposed"
    assert mid_rows["lesson-sens-sibling"]["governance_review"]["status"] == "not_requested"

    endorsed = bff.post(
        base_path + "/trade-lessons/lesson-sens-1:decide",
        headers=jwt_hdr(key="endorse-zh-tw-1"),
        json={"reason": "已確認治理核准紀錄，同意於模擬盤採納此規則調整。", "decision": "endorsed"},
    )
    assert endorsed.status_code == 202, endorsed.text
    endorsed_data = endorsed.json()["data"]
    assert endorsed_data["review_state"] == "endorsed"
    assert endorsed_data["receipt"]["audit_receipt_id"] == dec_id
    assert endorsed_data["governance_decision_id"] == dec_id
    assert endorsed_data["governance_decision"]["status"] == "approved"

    # 7. Untouched sibling stays proposed and cannot borrow lesson-sens-1's decision_id.
    borrow_denied = bff.post(
        base_path + "/trade-lessons/lesson-sens-sibling:decide",
        headers=jwt_hdr(key="borrow-sibling"),
        json={"reason": "試圖借用他筆核准。", "decision": "endorsed", "approval_decision_id": dec_id},
    )
    assert borrow_denied.status_code == 403 and borrow_denied.json()["error"]["code"] == "governance_approval_mismatch"
    assert TradeLessonCandidateStore(candidate_path).get("lesson-sens-sibling")["review_state"] == "proposed"

    # 7b. P1 guard on mounted real-PG stack: canary promotion with nonexistent client deployment_plan_ref fails closed without mutation.
    canary_unverified = bff.post(
        base_path + "/trade-lessons/lesson-sens-1:decide",
        headers=jwt_hdr(key="canary-does-not-exist"),
        json={
            "reason": "試圖以不存在的部署計畫升級金絲雀。",
            "decision": "endorsed",
            "target_env": "canary",
            "deployment_plan_ref": "does-not-exist",
        },
    )
    assert canary_unverified.status_code in (422, 503), canary_unverified.text
    assert TradeLessonCandidateStore(candidate_path).get("lesson-sens-1")["target_env"] == "paper"
    assert TradeLessonCandidateStore(candidate_path).get("lesson-sens-1")["promotion_stage"] == "proposed"

    # 8. Rejected Governance decision: submit-review reuses it without duplicating; endorse is refused.
    sub_rej = bff.post(
        base_path + "/trade-lessons/lesson-sens-rejected:submit-review",
        headers=jwt_hdr(key="sub-rej-1"),
        json={"reason": "請審核。"},
    )
    assert sub_rej.status_code == 202
    rej_dec_id = sub_rej.json()["data"]["governance_decision_id"]
    assert httpx.post(
        f"{mounted}/api/governance/approvals/{rej_dec_id}/decide",
        headers=jwt_hdr(sub="human-rev-1", roles=("governance_reviewer",), key="gov-reject-1"),
        json={"expected_version": 1, "actor_role": "governance_reviewer", "actor_id": "human-rev-1", "outcome": "rejected", "rationale": "風控上限不可放寬。"},
        timeout=5,
    ).status_code == 200
    resub_rej = bff.post(
        base_path + "/trade-lessons/lesson-sens-rejected:submit-review",
        headers=jwt_hdr(key="sub-rej-2"),
        json={"reason": "重複送審。"},
    )
    assert resub_rej.status_code == 202
    assert resub_rej.json()["data"]["governance_decision_id"] == rej_dec_id
    assert resub_rej.json()["data"]["governance_decision"]["status"] == "rejected"
    assert resub_rej.json()["data"]["governance_decision"]["reused"] is True
    endorse_rej = bff.post(
        base_path + "/trade-lessons/lesson-sens-rejected:decide",
        headers=jwt_hdr(key="endorse-rej-1"),
        json={"reason": "嘗試採納已拒絕項目。", "decision": "endorsed"},
    )
    assert endorse_rej.status_code == 403 and endorse_rej.json()["error"]["code"] == "governance_approval_refused"

    # 9. Cross-tenant isolation: another tenant cannot read or act on this tenant's candidate or decision.
    assert httpx.get(f"{mounted}/api/governance/approvals/{dec_id}", headers=jwt_hdr(tid="other-tenant"), timeout=5).status_code == 404
    assert bff.post(
        base_path + "/trade-lessons/lesson-sens-sibling:submit-review",
        headers=jwt_hdr(tid="other-tenant", key="cross-t"),
        json={"reason": "cross tenant"},
    ).status_code == 404

    # 10. Restart Governance against the same PostgreSQL DB + fresh BFF/Memory/Persona + readback + idempotent retry.
    with server(owner_env) as restarted_gov:
        monkeypatch.setenv("PANTHEON_GOVERNANCE_AUTHZ_URL", restarted_gov)
        monkeypatch.setenv("PANTHEON_GOVERNANCE_APPROVAL_API_URL", restarted_gov)
        bff2, _ = build_stack()
        after_restart = {c["id"]: c for c in bff2.get(base_path + "/trade-reflections", headers=jwt_hdr()).json()["data"][0]["lesson_candidates"]}
        assert after_restart["lesson-sens-1"]["review_state"] == "endorsed"
        assert after_restart["lesson-sens-1"]["receipt"] == endorsed_data["receipt"]
        assert after_restart["lesson-sens-1"]["governance_review"]["decision_id"] == dec_id
        assert after_restart["lesson-sens-1"]["governance_review"]["status"] == "approved"
        assert after_restart["lesson-sens-sibling"]["review_state"] == "proposed"
        assert after_restart["lesson-sens-sibling"]["governance_review"]["status"] == "not_requested"
        replay = bff2.post(
            base_path + "/trade-lessons/lesson-sens-1:decide",
            headers=jwt_hdr(key="endorse-zh-tw-1"),
            json={"reason": "已確認治理核准紀錄，同意於模擬盤採納此規則調整。", "decision": "endorsed"},
        )
        assert replay.status_code == 202 and replay.json()["meta"]["idempotent_replay"] is True
        assert replay.json()["data"] == endorsed_data

    # 11. Unavailable Governance upstream fails closed with 503 without changing candidate state.
    monkeypatch.setenv("PANTHEON_GOVERNANCE_AUTHZ_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("PANTHEON_GOVERNANCE_APPROVAL_API_URL", "http://127.0.0.1:1")
    unavail = bff.post(
        base_path + "/trade-lessons/lesson-sens-sibling:submit-review",
        headers=jwt_hdr(key="unavail-sub"),
        json={"reason": "上游斷線測試。"},
    )
    assert unavail.status_code == 503 and unavail.json()["error"]["code"] == "governance_owner_unavailable"
    assert TradeLessonCandidateStore(candidate_path).get("lesson-sens-sibling")["review_state"] == "proposed"
    unavail_read = {c["id"]: c for c in bff.get(base_path + "/trade-reflections", headers=jwt_hdr()).json()["data"][0]["lesson_candidates"]}
    assert unavail_read["lesson-sens-sibling"]["governance_review"]["status"] == "unavailable"


def test_postgres_approvals_list_exact_target_ref_persona_and_limit_truncation(mounted, owner_env):
    """Real PostgreSQL proof: GET /api/governance/approvals bounds rows at SQL layer by exact target_ref/persona/limit and signals truncation."""
    tenant = "tenant-pg-bound-" + uuid.uuid4().hex[:8]
    hdr = headers(owner_env, sub="op-bound", tenant_id=tenant, roles=["operator", "governance_reviewer"])
    other_tenant_hdr = headers(owner_env, sub="op-other", tenant_id=tenant + "-other", roles=["operator"])

    # Create target rows: 4 versions/histories for target A (v1), 2 for target A (v2), 2 for target B (v1),
    # 1 for another persona, and 30 unrelated same-tenant candidates + 1 foreign tenant row.
    def make_tlc(tid, ver, persona, *, t=tenant, h=hdr, i=0):
        body = proposal(
            target_type="trade_lesson_candidate",
            target_id=tid,
            target_version=ver,
            persona_id=persona,
            tenant_id=t,
            owner_user_id="op-bound" if t == tenant else "op-other",
            risk_level="medium",
            subject={"purpose": "trade_lesson_endorsement", "lesson_candidate_id": tid, "reflection_version": ver, "persona_id": persona},
        )
        r = httpx.post(mounted + "/api/governance/approvals", json=body, headers={**h, "Idempotency-Key": f"pg-bnd-{tid}-{ver}-{persona}-{i}-{uuid.uuid4().hex}"}, timeout=10)
        assert r.status_code == 201, r.text
        return r.json()["decision_id"]

    a_v1_ids = [make_tlc("cand-a", "v1", "persona-1", i=i) for i in range(4)]
    make_tlc("cand-a", "v2", "persona-1", i=0)
    b_v1_id = make_tlc("cand-b", "v1", "persona-1", i=0)
    make_tlc("cand-a", "v1", "persona-other", i=0)
    make_tlc("cand-a", "v1", "persona-1", t=tenant + "-other", h=other_tenant_hdr, i=0)
    for idx in range(30):
        make_tlc(f"unrelated-{idx}", "v1", "persona-1", i=idx)

    # 1. Exact target_ref + persona_id query returns ONLY cand-a@v1 + cand-b@v1 for persona-1 (5 rows, NOT v2, NOT persona-other, NOT 30 unrelated, NOT other tenant).
    resp = httpx.get(
        mounted + "/api/governance/approvals",
        params=[
            ("target_type", "trade_lesson_candidate"),
            ("persona_id", "persona-1"),
            ("target_id", "cand-a"),
            ("target_id", "cand-b"),
            ("target_ref", "cand-a@v1"),
            ("target_ref", "cand-b@v1"),
            ("limit", "256"),
        ],
        headers=hdr,
        timeout=10,
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers.get("X-Pantheon-Approvals-Truncated") == "false"
    assert resp.headers.get("X-Pantheon-Approvals-Limit") == "256"
    returned_ids = {row["decision_id"] for row in resp.json()}
    assert returned_ids == set(a_v1_ids) | {b_v1_id}

    # 2. Tight limit=3 over 5 matching rows returns exactly 3 rows and signals X-Pantheon-Approvals-Truncated=true.
    capped = httpx.get(
        mounted + "/api/governance/approvals",
        params=[
            ("target_type", "trade_lesson_candidate"),
            ("persona_id", "persona-1"),
            ("target_ref", "cand-a@v1"),
            ("target_ref", "cand-b@v1"),
            ("limit", "3"),
        ],
        headers=hdr,
        timeout=10,
    )
    assert capped.status_code == 200, capped.text
    assert len(capped.json()) == 3
    assert capped.headers.get("X-Pantheon-Approvals-Truncated") == "true"
    assert capped.headers.get("X-Pantheon-Approvals-Limit") == "3"

    # 3. Malformed target_ref is rejected with 422.
    bad = httpx.get(
        mounted + "/api/governance/approvals",
        params=[("target_type", "trade_lesson_candidate"), ("target_ref", "missing-version-sep")],
        headers=hdr,
        timeout=10,
    )
    assert bad.status_code == 422


def test_trade_lesson_canary_live_promotion_real_deployment_registry_governance_postgres(
    owner_env, tmp_path, monkeypatch
):
    """Full real PostgreSQL E2E: Governance + Registry + Deployment + Memory for canary/live lesson promotion.

    Proves distinct trade_lesson_candidate and registry_entry Governance authorities, real Deployment owner
    plan creation/verification, wrong-link rejections, revocation enforcement, and full canary->live->merge.
    """
    from fastapi.testclient import TestClient
    from services.memory import main as memory_main
    from services.persona.lesson_governance import TradeLessonCandidateStore, utc_now

    tenant = "synthetic-tenant"
    persona = "persona-promo-pg"
    pool_id = "pool-promo-pg"
    secret = owner_env["PANTHEON_GOVERNANCE_JWT_SECRET"]

    with approved_registry_owners(
        owner_env, strategy_id="strategy-promo-pg", capital_pool_id=pool_id, persona_id=persona
    ) as owners:
        gov_url = owners["governance_url"]
        reg_url = owners["registry_url"]
        reg_entry = owners["entry"]
        reg_approval = owners["decision"]

        dep_dir = tmp_path / "dep_pg_e2e"
        dep_dir.mkdir(parents=True, exist_ok=True)
        dep_env = dict(owner_env)
        dep_env.update({
            "CAPITAL_DATA_DIR": str(dep_dir),
            "DEPLOYMENT_DATA_DIR": str(dep_dir),
            "PANTHEON_GOVERNANCE_DATA_DIR": str(dep_dir),
            "PANTHEON_RUNTIME_BINDING_STORE_PATH": str(dep_dir / "runtime_bindings.json"),
            "PANTHEON_DEPLOYMENT_OUTBOX_LEASE_REQUIRED": "false",
            "PANTHEON_DEPLOYMENT_AUTH_MODE": "strict",
            "PANTHEON_DEPLOYMENT_JWT_SECRET": secret,
            "PANTHEON_DEPLOYMENT_JWT_ISSUER": "isolated-governance-test",
            "PANTHEON_DEPLOYMENT_JWT_AUDIENCE": "isolated-governance",
            "DEPLOYMENT_REGISTRY_BASE_URL": reg_url,
            "DEPLOYMENT_REGISTRY_SERVICE_TOKEN": owners["registry_token"],
            "DEPLOYMENT_GOVERNANCE_BASE_URL": gov_url,
            "DEPLOYMENT_GOVERNANCE_SERVICE_TOKEN": owners["governance_token"],
        })

        with server(dep_env, "services.deployment.service:app") as dep_url:
            import urllib.parse
            from services.memory.test_lesson_governance_api import _apply_native_memory_owner_env

            candidate_path = tmp_path / "trade_lesson_candidates.json"
            persona_mem_path = tmp_path / "persona_memory_entries.json"
            inst_mem_path = tmp_path / "institutional_memory_entries.json"

            monkeypatch.setenv("PANTHEON_TRADE_LESSON_CANDIDATE_STORE", str(candidate_path))
            monkeypatch.setenv("PANTHEON_PERSONA_MEMORY_STORE", str(persona_mem_path))
            monkeypatch.setenv("PANTHEON_MEMORY_STORE", str(inst_mem_path))
            monkeypatch.delenv("PANTHEON_MEMORY_AUTHZ_MODE", raising=False)
            monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
            monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", secret)
            monkeypatch.setenv("PANTHEON_MEMORY_JWT_ISSUER", "isolated-governance-test")
            monkeypatch.setenv("PANTHEON_MEMORY_JWT_AUDIENCE", "isolated-governance")

            # Load ONLY Memory's unmodified native docker-compose.yml owner origins (zero Deployment URL env vars).
            repo_root = Path(__file__).resolve().parents[2]
            _apply_native_memory_owner_env(monkeypatch, repo_root)
            assert not any(
                k in os.environ
                for k in (
                    "PANTHEON_DEPLOYMENT_API_URL",
                    "PANTHEON_DEPLOYMENT_SERVICE_URL",
                    "DEPLOYMENT_API_URL",
                    "DEPLOYMENT_URL",
                )
            )
            assert memory_main._governance_base_url() == "http://governance:8082"
            assert memory_main._deployment_base_url() == "http://deployment:8095"

            dep_parsed = urllib.parse.urlsplit(dep_url)
            gov_parsed = urllib.parse.urlsplit(gov_url)
            real_create_connection = socket.create_connection
            compose_dns = {
                ("deployment", 8095): (dep_parsed.hostname or "127.0.0.1", int(dep_parsed.port or 8095)),
                ("governance", 8082): (gov_parsed.hostname or "127.0.0.1", int(gov_parsed.port or 8082)),
            }
            routed_native_origins: list[tuple[str, int]] = []

            def _compose_network_create_connection(address, *args, **kwargs):
                host, port = address[0], int(address[1])
                mapped = compose_dns.get((host, port))
                if mapped is not None:
                    routed_native_origins.append((host, port))
                    return real_create_connection(mapped, *args, **kwargs)
                return real_create_connection(address, *args, **kwargs)

            monkeypatch.setattr(socket, "create_connection", _compose_network_create_connection)

            episodes = [
                {"trade_episode_id": "ep-pg-1", "persona_id": persona, "tenant_id": tenant, "regime": "bull"},
                {"trade_episode_id": "ep-pg-2", "persona_id": persona, "tenant_id": tenant, "regime": "bear"},
                {"trade_episode_id": "ep-pg-3", "persona_id": persona, "tenant_id": tenant, "regime": "bull"},
            ]

            def _seed_candidate(cid: str) -> None:
                TradeLessonCandidateStore(candidate_path).create({
                    "lesson_candidate_id": cid,
                    "reflection_id": f"ref-{cid}",
                    "trade_episode_ids": ["ep-pg-1", "ep-pg-2", "ep-pg-3"],
                    "persona_id": persona,
                    "tenant_id": tenant,
                    "scope": "strategy",
                    "proposed_change": "Tighten risk limit after drawdown spike",
                    "confidence": 0.85,
                    "review_state": "proposed",
                    "created_at": utc_now(),
                    "updated_at": utc_now(),
                    "expiry": "2099-01-01T00:00:00Z",
                    "reflection_version": "v1",
                    "target_env": "paper",
                })

            cand_ok = f"lesson-pg-promo-{uuid.uuid4().hex[:8]}"
            cand_rev = f"lesson-pg-revoke-{uuid.uuid4().hex[:8]}"
            _seed_candidate(cand_ok)
            _seed_candidate(cand_rev)

            op_tok = token(secret, sub="op-promo", tenant_id=tenant, roles=["operator"])
            rev_tok = token(secret, sub="rev-promo", tenant_id=tenant, roles=["governance_reviewer", "risk_owner"])
            mem_client = TestClient(memory_main.app, headers={"Authorization": f"Bearer {op_tok}"})
            dep_headers = {"Authorization": f"Bearer {op_tok}", "X-Tenant-Id": tenant}

            def _submit_and_approve_lesson(cid: str) -> str:
                sub = mem_client.post(
                    f"/api/memory/trade-lessons/{cid}/submit-review",
                    json={"operator_id": "op-promo", "reason": "送交治理覆核。", "actor_roles": ["operator"]},
                    headers={"Idempotency-Key": f"sub-{cid}", "X-Actor-ID": "op-promo", "X-Actor-Roles": "operator"},
                )
                assert sub.status_code == 200, sub.text
                did = sub.json()["governance_decision"]["decision_id"]
                assert did != reg_approval["decision_id"]
                rev_hdr = {"Authorization": f"Bearer {rev_tok}", "Idempotency-Key": f"rev-{cid}"}
                r1 = httpx.post(
                    f"{gov_url}/api/governance/approvals/{did}/review",
                    headers=rev_hdr,
                    json={"expected_version": 1, "actor_id": "rev-promo", "actor_role": "governance_reviewer"},
                    timeout=10,
                )
                assert r1.status_code == 200, r1.text
                r2 = httpx.post(
                    f"{gov_url}/api/governance/approvals/{did}/decide",
                    headers={"Authorization": f"Bearer {rev_tok}", "Idempotency-Key": f"dec-{cid}"},
                    json={
                        "expected_version": 2,
                        "actor_id": "rev-promo",
                        "actor_role": "governance_reviewer",
                        "outcome": "approved",
                        "rationale": "已覆核敏感教訓候選，准予推進。",
                    },
                    timeout=10,
                )
                assert r2.status_code == 200, r2.text
                return did

            lesson_ok_did = _submit_and_approve_lesson(cand_ok)
            lesson_rev_did = _submit_and_approve_lesson(cand_rev)

            rollback_body = {
                "target_artifact_id": reg_entry["registry_id"],
                "target_version": "0.9.0",
                "action_type": "replace",
            }

            # 1. Real Deployment owner rejects using the trade_lesson_candidate decision ID (incompatible target_type).
            bad_dep = httpx.post(
                f"{dep_url}/api/deployment/plans",
                headers=dep_headers,
                json={
                    "plan_id": f"plan-bad-apv-{uuid.uuid4().hex[:8]}",
                    "approval_decision_id": lesson_ok_did,
                    "registry_id": reg_entry["registry_id"],
                    "capital_pool_id": pool_id,
                    "sponsor_persona_id": persona,
                    "current_stage": "paper",
                    "target_stage": "canary",
                    "rollback": rollback_body,
                    "metadata": {"persona_id": persona, "lesson_candidate_id": cand_ok, "reflection_version": "v1"},
                },
                timeout=10,
            )
            assert bad_dep.status_code == 422, bad_dep.text

            # 2. Create real canary, live, wrong-version, and revoke-test plans on the real Deployment owner.
            def _post_plan(pid: str, *, cid: str, ver: str, current_stage: str, target_stage: str, extra_meta: dict | None = None) -> dict:
                meta = {"persona_id": persona, "lesson_candidate_id": cid, "reflection_version": ver}
                if extra_meta:
                    meta.update(extra_meta)
                r = httpx.post(
                    f"{dep_url}/api/deployment/plans",
                    headers=dep_headers,
                    json={
                        "plan_id": pid,
                        "approval_decision_id": reg_approval["decision_id"],
                        "registry_id": reg_entry["registry_id"],
                        "capital_pool_id": pool_id,
                        "sponsor_persona_id": persona,
                        "current_stage": current_stage,
                        "target_stage": target_stage,
                        "rollback": rollback_body,
                        "schedule_window": {"start_at": utc_now(), "end_at": "2099-01-01T00:00:00Z"},
                        "metadata": meta,
                    },
                    timeout=10,
                )
                assert r.status_code == 201, (pid, r.text)
                return r.json()

            canary_pid = f"plan-pg-canary-{uuid.uuid4().hex[:8]}"
            live_pid = f"plan-pg-live-{uuid.uuid4().hex[:8]}"
            wrong_ver_pid = f"plan-pg-wrongver-{uuid.uuid4().hex[:8]}"
            revoke_canary_pid = f"plan-pg-rev-canary-{uuid.uuid4().hex[:8]}"

            _post_plan(canary_pid, cid=cand_ok, ver="v1", current_stage="paper", target_stage="canary")
            _post_plan(
                live_pid, cid=cand_ok, ver="v1", current_stage="canary", target_stage="live",
                extra_meta={"lesson_approval_decision_id": lesson_ok_did},
            )
            _post_plan(wrong_ver_pid, cid=cand_ok, ver="v2", current_stage="paper", target_stage="canary")
            _post_plan(revoke_canary_pid, cid=cand_rev, ver="v1", current_stage="paper", target_stage="canary")

            # 3. Wrong-version real DeploymentPlan is rejected without mutating cand_ok.
            wrong = mem_client.post(
                f"/api/memory/trade-lessons/{cand_ok}/decide",
                json={
                    "action": "endorse",
                    "operator_id": "op-promo",
                    "reason": "錯誤版本測試。",
                    "audit_receipt_id": lesson_ok_did,
                    "deployment_plan_ref": wrong_ver_pid,
                    "actor_roles": ["operator"],
                    "target_env": "canary",
                    "episodes": episodes,
                },
                headers={"X-Actor-ID": "op-promo", "X-Actor-Roles": "operator"},
            )
            assert wrong.status_code == 422, wrong.text
            assert wrong.json()["detail"]["error"] == "deployment_plan_invalid"
            assert TradeLessonCandidateStore(candidate_path).get(cand_ok)["promotion_stage"] == "proposed"

            # 4. Positive canary -> live -> merge using real Deployment owner + distinct real Postgres approvals.
            c_ok = mem_client.post(
                f"/api/memory/trade-lessons/{cand_ok}/decide",
                json={
                    "action": "endorse",
                    "operator_id": "op-promo",
                    "reason": "已確認治理核准與部署計畫，進入金絲雀階段。",
                    "audit_receipt_id": lesson_ok_did,
                    "deployment_plan_ref": canary_pid,
                    "actor_roles": ["operator"],
                    "target_env": "canary",
                    "episodes": episodes,
                },
                headers={"X-Actor-ID": "op-promo", "X-Actor-Roles": "operator"},
            )
            assert c_ok.status_code == 200, c_ok.text
            assert c_ok.json()["target_env"] == "canary" and c_ok.json()["promotion_stage"] == "canary_approved"

            l_ok = mem_client.post(
                f"/api/memory/trade-lessons/{cand_ok}/decide",
                json={
                    "action": "endorse",
                    "operator_id": "op-promo",
                    "reason": "已確認正式部署計畫，進入正式環境。",
                    "audit_receipt_id": lesson_ok_did,
                    "deployment_plan_ref": live_pid,
                    "actor_roles": ["operator"],
                    "target_env": "live",
                    "episodes": episodes,
                },
                headers={"X-Actor-ID": "op-promo", "X-Actor-Roles": "operator"},
            )
            assert l_ok.status_code == 200, l_ok.text
            assert l_ok.json()["target_env"] == "live" and l_ok.json()["promotion_stage"] == "live_approved"

            m_ok = mem_client.post(
                f"/api/memory/trade-lessons/{cand_ok}/merge",
                params={"deployment_plan_ref": live_pid},
                headers={"X-Actor-ID": "op-promo", "X-Actor-Roles": "operator"},
            )
            assert m_ok.status_code == 200, m_ok.text
            assert m_ok.json()["review_state"] == "merged"

            # 5. Revoking the registry_entry Governance approval in real Postgres immediately blocks canary endorse.
            revoked = httpx.post(
                f"{gov_url}/api/governance/approvals/{reg_approval['decision_id']}/revoke",
                headers={"Authorization": f"Bearer {rev_tok}", "Idempotency-Key": f"revoke-reg-{uuid.uuid4().hex}"},
                json={"expected_version": 3, "actor_id": "rev-promo", "actor_role": "risk_owner"},
                timeout=10,
            )
            assert revoked.status_code == 200, revoked.text
            blocked = mem_client.post(
                f"/api/memory/trade-lessons/{cand_rev}/decide",
                json={
                    "action": "endorse",
                    "operator_id": "op-promo",
                    "reason": "撤銷後嘗試推進。",
                    "audit_receipt_id": lesson_rev_did,
                    "deployment_plan_ref": revoke_canary_pid,
                    "actor_roles": ["operator"],
                    "target_env": "canary",
                    "episodes": episodes,
                },
                headers={"X-Actor-ID": "op-promo", "X-Actor-Roles": "operator"},
            )
            assert blocked.status_code == 422, blocked.text
            assert blocked.json()["detail"]["error"] == "deployment_plan_invalid"
            assert TradeLessonCandidateStore(candidate_path).get(cand_rev)["promotion_stage"] == "proposed"
            assert ("deployment", 8095) in routed_native_origins
            assert ("governance", 8082) in routed_native_origins
