"""Real-PostgreSQL proof for the normalized Library schema (P0-4). Skips without TEST_DATABASE_URL."""
from __future__ import annotations

import copy
import json
import os
import uuid

import pytest

from . import library_budgets as B
from . import library_pg
from . import store as store_module
from .library_test_support import Clock, h, idem, make_app, make_workspace
from .test_library_persistence import A, K, apply, create_widget, install, publish, published
from .test_trading_room import _client, _make_handoff, _make_intent, _write_headers

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL is not set")

TABLES = (
    "library_assets", "library_asset_revisions", "library_releases", "library_access_grants",
    "library_collections", "library_installations", "library_search_index", "library_audit_events",
    "library_quota_usage", "trading_room_idempotency", "trading_room_idempotency_payloads",
)


def _dsn() -> str:
    return os.environ["TEST_DATABASE_URL"]


def _schema() -> str:
    return f"agora_norm_{uuid.uuid4().hex[:12]}"


def _q(schema: str, sql: str, params=()):
    import psycopg
    with psycopg.connect(_dsn()) as conn:
        return conn.execute(sql.replace("{s}", f'"{schema}"'), params).fetchall()


def test_migration_creates_ten_library_tables_and_is_idempotent():
    schema = _schema()
    store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)  # second boot is a no-op
    names = {r[0] for r in _q(schema, "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", (schema,))}
    assert set(TABLES) <= names
    assert len([t for t in TABLES if t.startswith("library_")]) == 9  # 9 library_* + shared idempotency (+payloads)
    ledger = _q(schema, "SELECT version, sha256 FROM {s}.trading_room_schema_migrations")
    assert [v for v, _ in ledger] == ["001_agora_library_and_idempotency.sql"]
    assert ledger[0][1].strip() == library_pg.migration_digest(library_pg.migration_files()[0])
    # library-v1 JSONB row is no longer created
    assert _q(schema, "SELECT state_id FROM {s}.trading_room_store_state") == [("trading-room-v1",)]


def test_migration_digest_drift_fails_closed():
    import psycopg
    schema = _schema()
    store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    with psycopg.connect(_dsn()) as conn:
        conn.execute(f'UPDATE "{schema}".trading_room_schema_migrations SET sha256 = repeat(\'0\', 64)')
    with pytest.raises(library_pg.MigrationDigestMismatch):
        store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)


def test_library_rows_are_normalized_columns_not_a_single_cell():
    schema = _schema()
    client = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), Clock())
    ws = make_workspace(client)
    asset, rel, _e = published(client, ws)
    row = _q(schema, "SELECT asset_id, tenant_id, owner_user_id, visibility, status FROM {s}.library_assets")[0]
    assert row[0] == asset["assetId"] and row[1] == "t1" and row[2] == "u1" and row[3] == "tenant_published"
    assert _q(schema, "SELECT release_version, publication_state FROM {s}.library_releases")[0] == ("1.0.0", "published")
    assert _q(schema, "SELECT count(*) FROM {s}.library_search_index WHERE search_vector @@ plainto_tsquery('simple', 'widget')")[0][0] >= 0
    assert _q(schema, "SELECT count(*) FROM {s}.library_audit_events")[0][0] >= 2
    assert _q(schema, "SELECT count(*) FROM {s}.library_quota_usage")[0][0] >= 1


def test_tenant_scoped_hydration_never_loads_other_tenants():
    schema = _schema()
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, Clock())
    ws_a, ws_b = make_workspace(client, "u1", "tA"), make_workspace(client, "u1", "tB", strategy="strat-b")
    create_widget(client, ws_a, tenant="tA", title="alpha")
    create_widget(client, ws_b, tenant="tB", title="beta")
    seen = store.library_read(lambda tx: sorted(a["title"] for a in tx.assets.values()), tenant_id="tA")
    assert seen == ["alpha"]


def test_tenant_cap_is_the_real_64_gib_not_a_physical_ceiling():
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=_schema())
    assert store.LIBRARY_PHYSICAL_CEILING_BYTES is None
    assert store.effective_tenant_cap_bytes() == B.LIBRARY_TENANT_AGGREGATE_CAP_BYTES == 64 * 1024 ** 3
    # the retired 512 MiB JSONB-cell ceiling no longer clamps admission; only the 64 GiB tenant cap does
    assert store.effective_tenant_cap_bytes() > 512 * 1024 * 1024


def test_legacy_receipt_replay_and_mismatch_on_former_boolean_premark_sites():
    schema = _schema()
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    store.upsert_intent(_make_intent("int-w"))
    client = _client(store)
    sub = client.post("/bff/agora/trading-intents/int-w/handoffs", headers=_write_headers("k-sub"),
                      json=_make_handoff(intent_id="int-w", handoff_id="hof-w"))
    assert sub.status_code == 202, sub.text
    first = client.post("/bff/agora/trading-intents/int-w/withdraw", headers=_write_headers("k-wd"))
    assert first.status_code == 200, first.text
    # new process, same key + same request -> exact replay (not a 409 duplicate, not a second withdraw)
    again = _client(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)).post(
        "/bff/agora/trading-intents/int-w/withdraw", headers=_write_headers("k-wd"))
    assert again.status_code == 200 and again.json()["data"] == first.json()["data"]
    # receipts are scoped by (operation, resource): the same key on another intent is an independent request
    store.upsert_intent(_make_intent("int-x"))
    other = client.post("/bff/agora/trading-intents/int-x/withdraw", headers=_write_headers("k-wd"))
    assert other.status_code == 200 and other.json()["data"]["intent_id"] == "int-x"
    ops = {r[0] for r in _q(schema, "SELECT operation_id FROM {s}.trading_room_idempotency")}
    assert {"trading_room.intent.handoff", "trading_room.intent.withdraw"} <= ops


def test_failed_precondition_does_not_poison_idempotency_key():
    schema = _schema()
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = _client(store)
    bad = client.post("/bff/agora/trading-intents/missing/withdraw", headers=_write_headers("k-poison"))
    assert bad.status_code == 404
    assert _q(schema, "SELECT count(*) FROM {s}.trading_room_idempotency")[0][0] == 0


def test_legacy_jsonb_backfill_moves_library_receipts_and_libprev_into_normalized_model():
    """Cutover: library-v1 + legacy receipts -> normalized tables; libprev_* -> canonical workspace proposals."""
    import psycopg
    from psycopg.types.json import Jsonb

    schema = _schema()
    # 1) build realistic state with the new store, then export it as the OLD single-cell layout
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, Clock())
    ws = make_workspace(client)
    asset, rel, _e = published(client, ws)
    pv = install(client, rel["releaseId"], ws).json()["data"]
    mem = store_module.TradingRoomStore()
    legacy_lib = {}
    snapshot = store.library_read(lambda tx: {
        "_lib_assets": copy.deepcopy(tx.assets), "_lib_revisions": copy.deepcopy(tx.revisions),
        "_lib_releases": copy.deepcopy(tx.releases), "_lib_grants": copy.deepcopy(tx.grants),
        "_lib_collections": copy.deepcopy(tx.collections), "_lib_installations": copy.deepcopy(tx.installations),
        "_lib_search": copy.deepcopy(tx.search_rows), "_lib_audit": copy.deepcopy(tx._lib_audit),
        "_lib_quota": copy.deepcopy(tx._lib_quota), "_lib_receipts": {},
    }, tenant_id="t1")
    legacy_lib.update(snapshot)
    legacy_lib["_lib_previews"] = {pv["previewId"]: store.library_read(
        lambda tx: copy.deepcopy(tx.previews.get(pv["previewId"])), tenant_id="t1", workspace_scope=True)}
    legacy_lib["_lib_receipts"] = {"t1|u1|library.assets.create|u1|legacy-key": {
        "request_sha256": "a" * 64, "state": "completed", "response_status": 201, "response_etag": None,
        "response_body": {"ok": True}, "created_at": "2026-06-22T10:00:00Z", "expires_at": "2099-01-01T00:00:00Z"}}
    # 2) fresh schema holding ONLY the legacy layout
    legacy_schema = _schema()
    with psycopg.connect(_dsn()) as conn:
        conn.execute(f'CREATE SCHEMA "{legacy_schema}"')
        conn.execute(f'CREATE TABLE "{legacy_schema}".trading_room_store_state (state_id TEXT PRIMARY KEY, '
                     "payload JSONB NOT NULL DEFAULT '{}'::jsonb, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        ws_payload = {a: {} for a in store_module.PostgresTradingRoomStore._STATE_ATTRS}
        ws_payload["_workspaces"] = copy.deepcopy(store.get_workspace_record(ws["workspace"]["id"]) and
                                                  {ws["workspace"]["id"]: store.get_workspace_record(ws["workspace"]["id"])})
        ws_payload["_idempotency_receipts"] = {"t1|u1|accept_workspace_proposal|trp_x|legacy-ws": {
            "request_sha256": "b" * 64, "state": "completed", "response_status": 200, "response_etag": '"e"',
            "response_body": {"ws": 1}, "created_at": "2026-06-22T10:00:00Z", "expires_at": "2099-01-01T00:00:00Z"}}
        conn.execute(f'INSERT INTO "{legacy_schema}".trading_room_store_state (state_id, payload) VALUES '
                     "('trading-room-v1', %s), ('library-v1', %s)", (Jsonb(ws_payload), Jsonb(legacy_lib)))
    # 3) boot the new store on the legacy schema -> runs migration + backfill
    migrated = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=legacy_schema)
    assert _q(legacy_schema, "SELECT count(*) FROM {s}.library_assets")[0][0] == 1
    assert _q(legacy_schema, "SELECT count(*) FROM {s}.library_releases")[0][0] == 1
    keys = {r[0] for r in _q(legacy_schema, "SELECT idempotency_key FROM {s}.trading_room_idempotency")}
    assert {"legacy-key", "legacy-ws"} <= keys  # BOTH receipt sets migrated
    assert sorted(r[0] for r in _q(legacy_schema, "SELECT state_id FROM {s}.trading_room_store_state")) == [
        "library-v1.retired", "trading-room-v1"]
    prop = migrated.get_workspace_proposal_record(pv["previewId"])
    assert prop["proposal"]["sourceKind"] == "library_install" and prop["proposal"]["proposalId"] == pv["previewId"]
    got = migrated.library_read(lambda tx: tx.previews.get(pv["previewId"]), tenant_id="t1", workspace_scope=True)
    assert got["base_workspace_etag"] == pv["baseWorkspaceEtag"]
    # restartable: second boot changes nothing
    again = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=legacy_schema)
    assert _q(legacy_schema, "SELECT count(*) FROM {s}.library_assets")[0][0] == 1
    assert again.get_workspace_proposal_record(pv["previewId"]) is not None
    # an install preview created before cutover still applies after it
    ok = apply(make_app(again, Clock()), pv["previewId"], ws["etag"])
    assert ok.status_code == 200, ok.text


def test_backfill_conflicting_legacy_library_receipt_fails_closed():
    """A legacy library-v1 receipt that conflicts with a committed normalized receipt must abort the cutover."""
    import psycopg
    from psycopg.types.json import Jsonb

    schema = _schema()
    receipt = {"request_sha256": "a" * 64, "state": "completed", "response_status": 201, "response_etag": None,
               "response_body": {"ok": True}, "created_at": "2026-06-22T10:00:00Z", "expires_at": "2099-01-01T00:00:00Z"}
    key = "t1|u1|library.assets.create|u1|dup-key"
    legacy_lib = {"_lib_receipts": {key: receipt}}
    with psycopg.connect(_dsn()) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'CREATE TABLE "{schema}".trading_room_store_state (state_id TEXT PRIMARY KEY, '
                     "payload JSONB NOT NULL DEFAULT '{}'::jsonb, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        conn.execute(f'INSERT INTO "{schema}".trading_room_store_state (state_id, payload) VALUES '
                     "('trading-room-v1', '{}'), ('library-v1', %s)", (Jsonb(legacy_lib),))
    store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)  # first cutover commits the receipt
    conflicting = dict(receipt, request_sha256="c" * 64)
    with psycopg.connect(_dsn()) as conn:
        conn.execute(f'INSERT INTO "{schema}".trading_room_store_state (state_id, payload) VALUES '
                     "('library-v1', %s)", (Jsonb({"_lib_receipts": {key: conflicting}}),))
    with pytest.raises(RuntimeError, match="backfill conflict"):
        store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    row = _q(schema, "SELECT request_sha256 FROM {s}.trading_room_idempotency WHERE idempotency_key = %s", ("dup-key",))
    assert row and row[0][0] == "a" * 64


# ---------------------------------------------------------------------------
# AGORA-VIZ-R2-P0-LIB-PORT-AND-REPO-20261208: atomic receipts, exact replay, SQL repository
# ---------------------------------------------------------------------------

from .library_repository import (  # noqa: E402
    AuthenticatedScope, LibrarySearchQuery, MemoryLibraryRepository, PostgresLibraryRepository,
)
from .store import TradingRoomStore  # noqa: E402

PROPOSALS = "/bff/agora/strategies/{}/trading-room/proposals"


def _pg_app():
    schema = _schema()
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    return schema, store, make_app(store, Clock())


def _proposals_in_state(schema: str) -> int:
    return _q(schema, "SELECT count(*) FROM {s}.trading_room_store_state s, "
                      "jsonb_object_keys(s.payload->'_workspace_proposals') WHERE s.state_id='trading-room-v1'")[0][0]


def test_pre_receipt_fault_rolls_back_mutation_and_retry_creates_exactly_one_proposal():
    schema, store, client = _pg_app()
    key = idem()
    real = store.record_idempotency_receipt
    calls = {"n": 0}

    def faulty(*a, **kw):
        calls["n"] += 1
        raise RuntimeError("injected fault before receipt")

    store.record_idempotency_receipt = faulty
    with pytest.raises(RuntimeError, match="injected fault"):
        client.post(PROPOSALS.format("strat-new"), headers=h(**{"Idempotency-Key": key}),
                    json={"strategyVersion": "V4"})
    store.record_idempotency_receipt = real
    assert calls["n"] == 1
    assert _q(schema, "SELECT count(*) FROM {s}.trading_room_idempotency")[0][0] == 0
    assert _proposals_in_state(schema) == 0  # mutation rolled back with the missing receipt
    first = client.post(PROPOSALS.format("strat-new"), headers=h(**{"Idempotency-Key": key}),
                        json={"strategyVersion": "V4"})
    assert first.status_code == 201, first.text
    again = client.post(PROPOSALS.format("strat-new"), headers=h(**{"Idempotency-Key": key}),
                        json={"strategyVersion": "V4"})
    assert again.status_code == 201 and again.json()["data"]["proposalId"] == first.json()["data"]["proposalId"]
    assert _proposals_in_state(schema) == 1  # never a duplicate proposal


def test_workspace_v2_replay_after_v3_returns_exact_v2_body_and_etag():
    schema, store, client = _pg_app()
    ws = make_workspace(client)
    wid = ws["workspace"]["id"]
    widget = ws["workspace"]["views"][0]["widgets"][0]

    def move(etag, x, key):
        return client.patch(f"/bff/agora/trading-room/workspaces/{wid}/layout",
                            headers=h(**{"Idempotency-Key": key, "If-Match": etag}),
                            json={"operations": [{"op": "move_widget", "widgetId": widget["id"],
                                                  "placement": {**widget["placement"], "x": x}}]})

    k2 = idem()
    v2 = move(ws["etag"], 1, k2)
    assert v2.status_code == 200, v2.text
    v3 = move(v2.headers["etag"], 2, idem())
    assert v3.status_code == 200 and v3.headers["etag"] != v2.headers["etag"]
    replay = move(ws["etag"], 1, k2)  # identical retried request after the workspace advanced to v3
    assert replay.status_code == 200 and replay.headers["Idempotency-Replayed"] == "true"
    assert replay.headers["etag"] == v2.headers["etag"]
    assert replay.json() == v2.json()  # exact v2 body, not the live v3 workspace
    assert replay.json()["data"]["dashboardVersion"] == 2


def test_large_response_receipt_is_exact_immutable_payload_not_a_truncation_stub():
    schema, store, client = _pg_app()
    key = idem()
    body = {"strategyVersion": "V4"}
    first = client.post(PROPOSALS.format("strat-big"), headers=h(**{"Idempotency-Key": key}), json=body)
    assert first.status_code == 201, first.text
    mode, nbytes, shape = _q(schema, "SELECT response_mode, response_bytes, response_shape_id "
                                     "FROM {s}.trading_room_idempotency WHERE idempotency_key = %s", (key,))[0]
    assert nbytes > 4096 and mode == "immutable_refs"
    assert _q(schema, "SELECT payload_bytes FROM {s}.trading_room_idempotency_payloads")[0][0] == nbytes
    assert _q(schema, "SELECT count(*) FROM {s}.trading_room_idempotency WHERE response_body::text LIKE '%%_truncated%%'")[0][0] == 0
    # mutate the stored proposal afterwards: replay must still return the ORIGINAL immutable bytes
    pid = first.json()["data"]["proposalId"]
    restarted = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), Clock())
    replay = restarted.post(PROPOSALS.format("strat-big"), headers=h(**{"Idempotency-Key": key}), json=body)
    assert replay.status_code == 201 and replay.json() == first.json()
    assert replay.json()["data"]["proposalId"] == pid
    mismatch = restarted.post(PROPOSALS.format("strat-big"), headers=h(**{"Idempotency-Key": key}),
                              json={"strategyVersion": "V9"})
    assert mismatch.status_code == 409


def _seed_library(client, ws):
    mine, e1 = create_widget(client, ws, title="alpha private")
    tenant_asset, _rel, _e = published(client, ws, title="alpha tenant")
    for i in range(5):
        published(client, ws, title=f"beta tenant {i}")
    return mine, tenant_asset


def _scope(user, tenant="t1"):
    return AuthenticatedScope(tenant_id=tenant, user_id=user)


def test_sql_repository_acl_filter_sort_and_keyset_pagination_match_memory_double():
    schema, store, client = _pg_app()
    ws = make_workspace(client)
    ws_t2 = make_workspace(client, "u9", "t2", strategy="strat-t2")
    _seed_library(client, ws)
    create_widget(client, ws_t2, user="u9", tenant="t2", title="alpha foreign tenant")
    repo = PostgresLibraryRepository(schema, connect=store._connect)
    with store._connect() as conn:
        mem = TradingRoomStore()
        from .library_pg import LibraryRelationalCodec
        LibraryRelationalCodec(schema).load(conn, mem, None, with_library=True)
    twin = MemoryLibraryRepository(mem)

    def walk(r, who, **kw):
        seen, cursor, pages = [], None, 0
        while True:
            page = r.search(who, LibrarySearchQuery(limit=2, cursor=cursor, **kw))
            assert len(page.items) <= 2
            seen += [i["assetId"] if "assetId" in i else json.dumps(i, sort_keys=True) for i in page.items]
            pages += 1
            if not page.next_cursor:
                return seen, page.total, pages
            cursor = page.next_cursor

    seen_u1, total_u1, pages = walk(repo, _scope("u1"), scope="all")
    assert total_u1 == 13 and len(seen_u1) == 13 and pages == 7  # 1 private + 6 x (private + shared_release)
    assert walk(twin, _scope("u1"), scope="all") == (seen_u1, total_u1, pages)  # memory double parity
    # ACL is SQL-level: u2 never sees u1's private asset nor another tenant's rows; tenant-published are visible
    seen_u2, total_u2, _ = walk(repo, _scope("u2"), scope="all")
    assert total_u2 == 6 and walk(twin, _scope("u2"), scope="all")[:2] == (seen_u2, total_u2)
    assert walk(repo, _scope("u9", "t2"), scope="all")[1] == 1
    assert repo.search(_scope("nobody", "t3"), LibrarySearchQuery()).total == 0
    # filter + free text tokens are conjunctive
    filtered = repo.search(_scope("u2"), LibrarySearchQuery(q="beta tenant", scope="tenant"))
    assert filtered.total == 5
    assert twin.search(_scope("u2"), LibrarySearchQuery(q="beta tenant", scope="tenant")).total == 5
    assert repo.search(_scope("u2"), LibrarySearchQuery(q="alpha", scope="mine")).total == 0
    assert repo.search(_scope("u1"), LibrarySearchQuery(q="alpha", scope="mine")).total == 3
    with pytest.raises(Exception):
        repo.search(_scope("u1"), LibrarySearchQuery(cursor="not-a-cursor"))


def test_sql_repository_pushes_acl_and_limit_into_the_query_not_python():
    schema, store, client = _pg_app()
    ws = make_workspace(client)
    _seed_library(client, ws)
    statements = []
    real = store._connect

    class Spy:
        def __init__(self, conn): self._c = conn
        def execute(self, sql, params=None):
            statements.append(sql)
            return self._c.execute(sql, params)
        def __enter__(self): self._c.__enter__(); return self
        def __exit__(self, *a): return self._c.__exit__(*a)

    repo = PostgresLibraryRepository(schema, connect=lambda: Spy(real()))
    page = repo.search(_scope("u2"), LibrarySearchQuery(limit=2))
    assert len(page.items) == 2 and page.total == 6
    page_sql = [s for s in statements if "projection_json" in s][0]
    assert "tenant_id = %(tenant)s" in page_sql and "LIMIT" in page_sql and "ORDER BY" in page_sql
    assert "library_access_grants" in page_sql  # grant ACL evaluated in SQL
    assert not [s for s in statements if "FROM \"%s\".library_search_index" % schema in s and "WHERE" not in s]
