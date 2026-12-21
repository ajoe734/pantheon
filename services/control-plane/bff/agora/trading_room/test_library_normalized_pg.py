"""Real-PostgreSQL proof for the normalized Library schema (P0-4). Skips without TEST_DATABASE_URL."""
from __future__ import annotations

import copy
import json
import os
import uuid

import pytest

from . import library_budgets as B
from . import library_pg
from .library_repository import SearchChanges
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
    expected_files = library_pg.migration_files()
    assert expected_files and expected_files[0].name == "001_agora_library_and_idempotency.sql"
    ledger = _q(schema, "SELECT version, sha256 FROM {s}.trading_room_schema_migrations ORDER BY version")
    assert [(v, s.strip()) for v, s in ledger] == [(p.name, library_pg.migration_digest(p)) for p in expected_files]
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


def test_tenant_scoped_repository_queries_never_leak_other_tenants():
    schema = _schema()
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, Clock())
    ws_a, ws_b = make_workspace(client, "u1", "tA"), make_workspace(client, "u1", "tB", strategy="strat-b")
    a_asset, _ = create_widget(client, ws_a, tenant="tA", title="alpha")
    b_asset, _ = create_widget(client, ws_b, tenant="tB", title="beta")
    repo = PostgresLibraryRepository(schema, connect=store._connect)
    page_a = repo.search(AuthenticatedScope(tenant_id="tA", user_id="u1"), LibrarySearchQuery(scope="mine"))
    assert [i["title"] for i in page_a.items] == ["alpha"]
    assert client.get(f"{A}/assets/{b_asset['assetId']}", headers=h("u1", "tA")).status_code == 404
    assert client.get(f"{A}/assets/{a_asset['assetId']}", headers=h("u1", "tB")).status_code == 404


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
    # 1) build realistic state with the new store, then export it as the OLD single-cell layout via direct SQL
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, Clock())
    ws = make_workspace(client)
    asset, rel, _e = published(client, ws)
    pv = install(client, rel["releaseId"], ws).json()["data"]
    legacy_lib: dict = {}
    with store._connect() as conn:
        for attr, tbl in library_pg._BACKFILL_TABLE_MAP:
            spec = library_pg.TABLE_SPECS[tbl]
            recs = conn.execute(f'SELECT {spec.select_list()} FROM "{schema}"."{tbl}" WHERE tenant_id = %s', ("t1",)).fetchall()
            bucket = {}
            for rec in recs:
                row = library_pg.row_from_record(spec, rec)
                key = row[spec.pk[0]]
                if spec.key_outside_row:
                    del row[spec.pk[0]]
                bucket[key] = row
            legacy_lib[attr] = bucket
    repo = PostgresLibraryRepository(schema, connect=store._connect)
    legacy_lib["_lib_audit"] = repo.list_audit("t1")
    legacy_lib["_lib_previews"] = {pv["previewId"]: store.get_library_preview(pv["previewId"])}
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
    assert len(prop["proposal"]["views"]) >= 1
    assert prop["proposal"]["dataAvailability"]["status"] in ("full", "partial", "missing")
    got = migrated.get_library_preview(pv["previewId"])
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
    mem = TradingRoomStore()
    with store._connect() as conn:
        for attr, tbl in library_pg._BACKFILL_TABLE_MAP:
            spec = library_pg.TABLE_SPECS[tbl]
            recs = conn.execute(f'SELECT {spec.select_list()} FROM "{schema}"."{tbl}"').fetchall()
            bucket = {}
            for rec in recs:
                row = library_pg.row_from_record(spec, rec)
                key = row[spec.pk[0]]
                if spec.key_outside_row:
                    del row[spec.pk[0]]
                bucket[key] = row
            setattr(mem, attr, bucket)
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


# ---------------------------------------------------------------------------
# AGORA-VIZ-R2-P0-LIB-CODEC-RETIRE-AND-PG16-AUDIT-BE-20261208:
# All 8 evening-audit Library & Workspace PG16 + HTTP failure cases,
# >4 KiB replay caller permission re-check, zero-fanout revoke, DI boundary
# ---------------------------------------------------------------------------

WS_URL = "/bff/agora/trading-room/workspaces"


def _layout_body(ws: dict, x: int = 1) -> dict:
    w = ws["views"][0]["widgets"][0]
    return {"operations": [{"op": "move_widget", "widgetId": w["id"], "placement": {**w["placement"], "x": x}}]}


def test_pg16_library_service_uses_injected_ports_and_never_touches_workspace_row():
    from .library_repository import PostgresLibraryRepository
    from .routes.common import TradingRoomRouteContext
    from .routes.library import build_library_router
    from .workspace_revision_port import StoreWorkspaceRevisionPort

    schema, store, client = _pg_app()
    ctx = TradingRoomRouteContext(
        extract_identity=lambda *a, **k: {}, require_read_role=lambda _i: None,
        bff_error=lambda *a, **k: RuntimeError("err"), utc_now=Clock(), trading_room_store=store,
    )
    build_library_router(ctx)
    assert isinstance(ctx.library.repo, PostgresLibraryRepository)
    assert isinstance(ctx.library.workspace_port, StoreWorkspaceRevisionPort)
    assert not hasattr(ctx.library, "store") and not hasattr(ctx.library, "trs")

    ws = make_workspace(client)
    ws_updated_before = _q(schema, "SELECT updated_at FROM {s}.trading_room_store_state WHERE state_id='trading-room-v1'")[0][0]
    asset, rel, _etag = published(client, ws, title="lib only op")
    s = client.get(f"{A}/search", headers=h(), params={"q": "lib only op"})
    assert s.status_code == 200 and s.json()["data"]["total"] >= 1
    ws_updated_after = _q(schema, "SELECT updated_at FROM {s}.trading_room_store_state WHERE state_id='trading-room-v1'")[0][0]
    assert ws_updated_after == ws_updated_before  # Library-only ops never lock/rewrite trading-room-v1


def test_pg16_large_export_replay_rechecks_caller_permissions_and_serves_immutable_bytes():
    from .library_test_support import sample_widget

    schema, store, client = _pg_app()
    ws = make_workspace(client)
    big_widget = sample_widget(ws["workspace"])
    big_widget["purpose"] = "pg16 large export " + ("z" * 4500)
    asset, etag = create_widget(client, ws, canExport=True, payload=big_widget, title="large exportable")
    rel = publish(client, asset, etag, "shared").json()["data"]["release"]
    e2 = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    g = client.put(f"{A}/assets/{asset['assetId']}/grants", headers=h(**{**K(), "If-Match": e2}),
                   json={"principalType": "user", "principalId": "u2", "permission": "export"}).json()["data"]["grant"]

    key = idem()
    first = client.post(f"{A}/releases/{rel['releaseId']}/export", headers=h("u2", **{"Idempotency-Key": key}))
    assert first.status_code == 200, first.text
    mode, nbytes = _q(
        schema,
        "SELECT response_mode, response_bytes FROM {s}.trading_room_idempotency WHERE idempotency_key = %s",
        (key,),
    )[0]
    assert mode == "immutable_refs" and nbytes > 4096
    assert _q(schema, "SELECT count(*) FROM {s}.trading_room_idempotency_payloads WHERE user_id = 'u2'")[0][0] >= 1

    # Mutate asset afterwards; fresh PG store instance replays exact original >4 KiB bytes while grant holds
    e3 = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    assert client.patch(f"{A}/assets/{asset['assetId']}", headers=h(**{**K(), "If-Match": e3}),
                        json={"title": "mutated title"}).status_code == 200
    fresh = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), Clock())
    replay = fresh.post(f"{A}/releases/{rel['releaseId']}/export", headers=h("u2", **{"Idempotency-Key": key}))
    assert replay.status_code == 200 and replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json()["data"] == first.json()["data"]
    assert replay.json()["data"]["package"]["title"] == "large exportable"

    # Downgrade grant to view -> replay denied 403, 0 new audit rows
    e4 = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    client.put(f"{A}/assets/{asset['assetId']}/grants", headers=h(**{**K(), "If-Match": e4}),
               json={"principalType": "user", "principalId": "u2", "permission": "view"})
    audits_before = _q(schema, "SELECT count(*) FROM {s}.library_audit_events")[0][0]
    denied = fresh.post(f"{A}/releases/{rel['releaseId']}/export", headers=h("u2", **{"Idempotency-Key": key}))
    assert denied.status_code == 403 and denied.json()["detail"]["reason"] == "library_export_permission_required"
    assert _q(schema, "SELECT count(*) FROM {s}.library_audit_events")[0][0] == audits_before

    # Revoke grant -> replay masked 404, 0 new audit rows
    client.delete(f"{A}/assets/{asset['assetId']}/grants/{g['grantId']}", headers=h(**K()))
    audits_before2 = _q(schema, "SELECT count(*) FROM {s}.library_audit_events")[0][0]
    masked = fresh.post(f"{A}/releases/{rel['releaseId']}/export", headers=h("u2", **{"Idempotency-Key": key}))
    assert masked.status_code == 404 and masked.json()["detail"]["reason"] == "library_resource_not_found"
    assert _q(schema, "SELECT count(*) FROM {s}.library_audit_events")[0][0] == audits_before2


def test_pg16_revoke_derives_revoked_blocked_without_installation_fanout_writes():
    schema, store, client = _pg_app()
    ws = make_workspace(client)
    _asset, rel, _etag = published(client, ws, title="multi-install widget")
    cur_etag = ws["etag"]
    ins_ids = []
    for _ in range(5):
        pv = install(client, rel["releaseId"], ws).json()["data"]
        applied = apply(client, pv["previewId"], cur_etag)
        assert applied.status_code == 200, applied.text
        cur_etag = applied.headers["etag"]
        ins_ids.append(applied.json()["data"]["installation"]["installationId"])
    ins_updated_before = _q(schema, "SELECT installation_id, status, updated_at FROM {s}.library_installations ORDER BY 1")
    rv = client.post(f"{A}/releases/{rel['releaseId']}/revoke", headers=h("sec1", roles="security", **K()),
                     json={"reason": "safety"})
    assert rv.status_code == 200, rv.text
    # Zero fan-out writes to library_installations table
    assert _q(schema, "SELECT installation_id, status, updated_at FROM {s}.library_installations ORDER BY 1") == ins_updated_before
    # Read-time effective status immediately reflects revoked_blocked for every installation
    for iid in ins_ids:
        got = client.get(f"{A}/installations/{iid}", headers=h()).json()["data"]["installation"]
        assert got["status"] == "revoked_blocked"


# ---- 8 Evening-Audit Library & Workspace PG16 + HTTP Failure Cases (SD §1.4) ----


def test_pg16_audit_case_1_crash_before_commit_rolls_back_workspace_and_library(monkeypatch):
    """Audit Case 1: Mid-TX fault before COMMIT rolls back Workspace + Library rows; retry succeeds cleanly."""
    from .library_test_support import sample_widget

    schema, store, client = _pg_app()
    ws = make_workspace(client)

    # 1a. Library create_asset mid-commit fault (during append_audit) rolls back asset/revision/quota/receipt
    key_lib = idem()
    real_audit = PostgresLibraryRepository.append_audit
    calls = {"n": 0}

    def boom_audit(self, row):
        calls["n"] += 1
        raise RuntimeError("injected PG16 audit failure before commit")

    monkeypatch.setattr(PostgresLibraryRepository, "append_audit", boom_audit)
    with pytest.raises(RuntimeError, match="injected PG16 audit failure"):
        client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": key_lib}),
                    json={"assetKind": "widget", "title": "rollback-me", "payload": sample_widget(ws["workspace"])})
    monkeypatch.setattr(PostgresLibraryRepository, "append_audit", real_audit)
    assert calls["n"] == 1
    assert _q(schema, "SELECT count(*) FROM {s}.library_assets")[0][0] == 0
    assert _q(schema, "SELECT count(*) FROM {s}.library_asset_revisions")[0][0] == 0
    assert _q(schema, "SELECT count(*) FROM {s}.library_audit_events")[0][0] == 0
    assert _q(schema, "SELECT count(*) FROM {s}.trading_room_idempotency WHERE idempotency_key=%s", (key_lib,))[0][0] == 0
    # Retry with same Idempotency-Key succeeds cleanly
    ok = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": key_lib}),
                     json={"assetKind": "widget", "title": "rollback-me", "payload": sample_widget(ws["workspace"])})
    assert ok.status_code == 201 and "Idempotency-Replayed" not in ok.headers
    assert _q(schema, "SELECT count(*) FROM {s}.library_assets")[0][0] == 1

    # 1b. Library install-apply mid-commit fault rolls back BOTH Workspace version AND library_installations
    asset, rel, _e = published(client, ws, title="apply-rollback")
    pv = install(client, rel["releaseId"], ws).json()["data"]
    key_apply = idem()
    ws_before = store.get_workspace_record(ws["workspace"]["id"])["workspace"]["dashboardVersion"]
    monkeypatch.setattr(PostgresLibraryRepository, "append_audit", boom_audit)
    with pytest.raises(RuntimeError, match="injected PG16 audit failure"):
        apply(client, pv["previewId"], ws["etag"], key=key_apply)
    monkeypatch.setattr(PostgresLibraryRepository, "append_audit", real_audit)
    assert store.get_workspace_record(ws["workspace"]["id"])["workspace"]["dashboardVersion"] == ws_before
    assert _q(schema, "SELECT count(*) FROM {s}.library_installations")[0][0] == 0
    assert _q(schema, "SELECT count(*) FROM {s}.trading_room_idempotency WHERE idempotency_key=%s", (key_apply,))[0][0] == 0
    retry_apply = apply(client, pv["previewId"], ws["etag"], key=key_apply)
    assert retry_apply.status_code == 200 and "Idempotency-Replayed" not in retry_apply.headers
    assert _q(schema, "SELECT count(*) FROM {s}.library_installations")[0][0] == 1


def test_pg16_audit_case_2_crash_after_commit_replays_exact_immutable_response_across_restart():
    """Audit Case 2: Lost HTTP response after COMMIT replays exact status/ETag/body on a fresh process with 0 new rows."""
    schema, store, client = _pg_app()
    ws = make_workspace(client)
    _a, rel, _e = published(client, ws, title="replay-after-commit")
    pv = install(client, rel["releaseId"], ws).json()["data"]
    key = idem()
    first = apply(client, pv["previewId"], ws["etag"], key=key)
    assert first.status_code == 200 and "Idempotency-Replayed" not in first.headers
    # Advance workspace further to v3 so live state differs from v2
    v3 = client.patch(f"{WS_URL}/{ws['workspace']['id']}/layout",
                      headers=h(**{"Idempotency-Key": idem(), "If-Match": first.headers["etag"]}),
                      json=_layout_body(first.json()["data"]["workspace"], x=2))
    assert v3.status_code == 200 and v3.headers["etag"] != first.headers["etag"]
    audits_before = _q(schema, "SELECT count(*) FROM {s}.library_audit_events")[0][0]
    ins_before = _q(schema, "SELECT count(*) FROM {s}.library_installations")[0][0]
    muts_before = _q(schema, "SELECT daily_mutations_count FROM {s}.library_quota_usage WHERE scope_key='user:t1:u1'")[0][0]
    # Fresh process retries identical apply request
    restarted = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), Clock())
    replay = apply(restarted, pv["previewId"], ws["etag"], key=key)
    assert replay.status_code == 200 and replay.headers["Idempotency-Replayed"] == "true"
    assert replay.headers["etag"] == first.headers["etag"]
    assert replay.json()["data"] == first.json()["data"]
    assert _q(schema, "SELECT count(*) FROM {s}.library_audit_events")[0][0] == audits_before
    assert _q(schema, "SELECT count(*) FROM {s}.library_installations")[0][0] == ins_before
    assert _q(schema, "SELECT daily_mutations_count FROM {s}.library_quota_usage WHERE scope_key='user:t1:u1'")[0][0] == muts_before


def test_pg16_audit_case_3_concurrent_identical_retries_serialize_and_execute_once():
    """Audit Case 3: Concurrent identical retries serialize on PG16 advisory lock and execute exactly once."""
    import threading
    from .library_test_support import sample_widget

    schema, store1, c1 = _pg_app()
    c2 = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), Clock())
    ws = make_workspace(c1)

    # 3a. Concurrent identical Library create_asset
    key_lib = idem()
    body = {"assetKind": "widget", "title": "concurrent-once", "payload": sample_widget(ws["workspace"])}
    barrier = threading.Barrier(2, timeout=10)
    results_lib = [None, None]

    def call_lib(idx, cli):
        barrier.wait()
        results_lib[idx] = cli.post(f"{A}/assets", headers=h(**{"Idempotency-Key": key_lib}), json=body)

    ts = [threading.Thread(target=call_lib, args=(0, c1)), threading.Thread(target=call_lib, args=(1, c2))]
    [t.start() for t in ts]
    [t.join(timeout=20) for t in ts]
    assert sorted(r.status_code for r in results_lib) == [201, 201]
    assert sorted("Idempotency-Replayed" in r.headers for r in results_lib) == [False, True]
    assert results_lib[0].json()["data"]["asset"]["assetId"] == results_lib[1].json()["data"]["asset"]["assetId"]
    assert _q(schema, "SELECT count(*) FROM {s}.library_assets")[0][0] == 1

    # 3b. Concurrent identical Workspace layout PATCH
    key_ws = idem()
    lbody = _layout_body(ws["workspace"], x=1)
    barrier2 = threading.Barrier(2, timeout=10)
    results_ws = [None, None]

    def call_ws(idx, cli):
        barrier2.wait()
        results_ws[idx] = cli.patch(
            f"{WS_URL}/{ws['workspace']['id']}/layout",
            headers=h(**{"Idempotency-Key": key_ws, "If-Match": ws["etag"]}), json=lbody,
        )

    ts2 = [threading.Thread(target=call_ws, args=(0, c1)), threading.Thread(target=call_ws, args=(1, c2))]
    [t.start() for t in ts2]
    [t.join(timeout=20) for t in ts2]
    assert sorted(r.status_code for r in results_ws) == [200, 200]
    assert sorted("Idempotency-Replayed" in r.headers for r in results_ws) == [False, True]
    assert results_ws[0].headers["etag"] == results_ws[1].headers["etag"]
    assert len(store1.list_workspace_version_records(ws["workspace"]["id"], tenant_id="t1", user_id="u1")) == 2


def test_pg16_audit_case_4_idempotency_key_reuse_with_different_payload_or_if_match_returns_409():
    """Audit Case 4: Same Idempotency-Key with different payload or If-Match fails 409 on both Workspace & Library."""
    from .library_test_support import sample_widget

    schema, _store, client = _pg_app()
    ws = make_workspace(client)
    w = ws["workspace"]

    # 4a. Library mismatch
    k_lib = idem()
    b1 = {"assetKind": "widget", "title": "orig", "payload": sample_widget(w)}
    assert client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k_lib}), json=b1).status_code == 201
    c_lib = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k_lib}), json={**b1, "title": "drift"})
    assert c_lib.status_code == 409 and c_lib.json()["detail"]["reason"] == "idempotency_payload_mismatch"
    assert _q(schema, "SELECT count(*) FROM {s}.library_assets")[0][0] == 1

    # 4b. Workspace mismatch (body and If-Match)
    k_ws = idem()
    assert client.patch(f"{WS_URL}/{w['id']}/layout",
                        headers=h(**{"Idempotency-Key": k_ws, "If-Match": ws["etag"]}),
                        json=_layout_body(w, x=1)).status_code == 200
    c_ws_body = client.patch(f"{WS_URL}/{w['id']}/layout",
                             headers=h(**{"Idempotency-Key": k_ws, "If-Match": ws["etag"]}),
                             json=_layout_body(w, x=3))
    assert c_ws_body.status_code == 409 and c_ws_body.json()["detail"]["reason"] == "idempotency_payload_mismatch"
    c_ws_etag = client.patch(f"{WS_URL}/{w['id']}/layout",
                             headers=h(**{"Idempotency-Key": k_ws, "If-Match": '"tr-workspace:other"'}),
                             json=_layout_body(w, x=1))
    assert c_ws_etag.status_code == 409 and c_ws_etag.json()["detail"]["reason"] == "idempotency_payload_mismatch"


def test_pg16_audit_case_5_concurrent_workspace_edits_same_if_match_one_wins_one_412():
    """Audit Case 5: Two concurrent writers with same If-Match (different keys) -> [200, 412] on PG16."""
    import threading

    schema, store1, c1 = _pg_app()
    c2 = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), Clock())
    ws = make_workspace(c1)
    _a, rel, _e = published(c1, ws, title="cas-race")
    pv1 = install(c1, rel["releaseId"], ws).json()["data"]
    pv2 = install(c2, rel["releaseId"], ws).json()["data"]

    barrier = threading.Barrier(2, timeout=10)
    out = [None, None]

    def run_apply(idx, cli, pid):
        barrier.wait()
        out[idx] = apply(cli, pid, ws["etag"], key=idem())

    ts = [threading.Thread(target=run_apply, args=(0, c1, pv1["previewId"])),
          threading.Thread(target=run_apply, args=(1, c2, pv2["previewId"]))]
    [t.start() for t in ts]
    [t.join(timeout=20) for t in ts]
    assert sorted(r.status_code for r in out) == [200, 412]
    loser = out[0] if out[0].status_code == 412 else out[1]
    assert loser.json()["detail"]["reason"] == "workspace_etag_mismatch"
    assert loser.json()["detail"]["details_extra"]["current_version"] == 2
    assert _q(schema, "SELECT count(*) FROM {s}.library_installations")[0][0] == 1
    assert store1.get_workspace_record(ws["workspace"]["id"])["workspace"]["dashboardVersion"] == 2


def test_pg16_audit_case_6_concurrent_initial_create_accepts_one_workspace_one_412():
    """Audit Case 6: Two concurrent initial-create accepts (If-Match: tr-workspace:none) -> [200, 412] on PG16."""
    import psycopg
    import threading
    from psycopg.types.json import Jsonb
    from .library_test_support import NONE_ETAG

    schema, store1, c1 = _pg_app()
    store2 = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    c2 = make_app(store2, Clock())
    p1 = c1.post(PROPOSALS.format("strat-init-race"), headers=h(**K()), json={"strategyVersion": "V4"}).json()["data"]
    rec = store1.get_workspace_proposal_record(p1["proposalId"])
    p2 = copy.deepcopy(rec["proposal"])
    p2["proposalId"] = "trp_pg16_second_init"
    store1.upsert_workspace_proposal(p2, tenant_id="t1", user_id="u1", generation_meta=rec["generation_meta"])
    # Keep both previews pending simultaneously (cross-device race before either accepts)
    with psycopg.connect(_dsn()) as conn:
        row = conn.execute(f'SELECT payload FROM "{schema}".trading_room_store_state WHERE state_id=%s', ("trading-room-v1",)).fetchone()
        payload = row[0] if isinstance(row[0], dict) else json.loads(row[0])
        payload["_workspace_proposals"][p1["proposalId"]]["proposal"]["status"] = "preview"
        payload["_workspace_proposals"]["trp_pg16_second_init"]["proposal"]["status"] = "preview"
        conn.execute(f'UPDATE "{schema}".trading_room_store_state SET payload=%s WHERE state_id=%s', (Jsonb(payload), "trading-room-v1"))

    # Barrier inside commit_workspace_mutation so both threads pass pre-reads and collide on PG16 FOR UPDATE
    barrier = threading.Barrier(2, timeout=10)
    for st in (store1, store2):
        orig = st.commit_workspace_mutation

        def gated(*a, _orig=orig, **kw):
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return _orig(*a, **kw)

        st.commit_workspace_mutation = gated

    url1 = f"/bff/agora/strategies/strat-init-race/trading-room/proposals/{p1['proposalId']}/accept"
    url2 = "/bff/agora/strategies/strat-init-race/trading-room/proposals/trp_pg16_second_init/accept"
    out = [None, None]

    def accept(idx, cli, url):
        out[idx] = cli.post(url, headers=h(**{"Idempotency-Key": idem(), "If-Match": NONE_ETAG}), json={})

    ts = [threading.Thread(target=accept, args=(0, c1, url1)),
          threading.Thread(target=accept, args=(1, c2, url2))]
    [t.start() for t in ts]
    [t.join(timeout=20) for t in ts]
    assert sorted(r.status_code for r in out) == [200, 412], [r.text for r in out]
    loser = out[0] if out[0].status_code == 412 else out[1]
    assert loser.json()["detail"]["reason"] == "workspace_already_exists"
    assert loser.json()["detail"]["details_extra"]["current_workspace_id"]
    mine = [w for w in store1.list_workspaces(tenant_id="t1", user_id="u1") if w["strategyId"] == "strat-init-race"]
    assert len(mine) == 1 and mine[0]["dashboardVersion"] == 1


def test_pg16_audit_case_7_validation_auth_cas_failure_never_poisons_idempotency_key():
    """Audit Case 7: 400/403/409/412/422/428 failures write 0 receipts; subsequent valid call with same key succeeds."""
    from .library_test_support import sample_widget

    schema, _store, client = _pg_app()
    ws = make_workspace(client)
    w = ws["workspace"]

    # 7a. Library validation (422) does not poison key
    k_lib = idem()
    bad_lib = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k_lib}),
                          json={"assetKind": "widget", "title": "t", "payload": {"bad": True}})
    assert bad_lib.status_code == 422
    assert _q(schema, "SELECT count(*) FROM {s}.trading_room_idempotency WHERE idempotency_key=%s", (k_lib,))[0][0] == 0
    ok_lib = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k_lib}),
                         json={"assetKind": "widget", "title": "valid", "payload": sample_widget(w)})
    assert ok_lib.status_code == 201 and "Idempotency-Replayed" not in ok_lib.headers

    # 7b. Library CAS (412) + missing If-Match (428) do not poison key
    asset = ok_lib.json()["data"]["asset"]
    k_upd = idem()
    assert client.patch(f"{A}/assets/{asset['assetId']}", headers=h(**{"Idempotency-Key": k_upd}),
                        json={"title": "x"}).status_code == 428
    assert client.patch(f"{A}/assets/{asset['assetId']}",
                        headers=h(**{"Idempotency-Key": k_upd, "If-Match": '"stale"'}),
                        json={"title": "x"}).status_code == 412
    assert _q(schema, "SELECT count(*) FROM {s}.trading_room_idempotency WHERE idempotency_key=%s", (k_upd,))[0][0] == 0
    ok_upd = client.patch(f"{A}/assets/{asset['assetId']}",
                          headers=h(**{"Idempotency-Key": k_upd, "If-Match": ok_lib.headers["etag"]}),
                          json={"title": "updated"})
    assert ok_upd.status_code == 200 and "Idempotency-Replayed" not in ok_upd.headers

    # 7c. Workspace 400 + 412 do not poison key
    k_ws = idem()
    assert client.patch(f"{WS_URL}/{w['id']}/layout",
                        headers=h(**{"Idempotency-Key": k_ws, "If-Match": ws["etag"]}),
                        json={"operations": []}).status_code == 400
    assert client.patch(f"{WS_URL}/{w['id']}/layout",
                        headers=h(**{"Idempotency-Key": k_ws, "If-Match": '"tr-workspace:stale"'}),
                        json=_layout_body(w, x=1)).status_code == 412
    assert _q(schema, "SELECT count(*) FROM {s}.trading_room_idempotency WHERE idempotency_key=%s", (k_ws,))[0][0] == 0
    ok_ws = client.patch(f"{WS_URL}/{w['id']}/layout",
                         headers=h(**{"Idempotency-Key": k_ws, "If-Match": ws["etag"]}),
                         json=_layout_body(w, x=1))
    assert ok_ws.status_code == 200 and "Idempotency-Replayed" not in ok_ws.headers


def test_pg16_audit_case_8_cross_tenant_and_cross_user_isolation_zero_writes():
    """Audit Case 8: Cross-user/cross-tenant Workspace mutation -> 403; Library private -> 404 masked; 0 writes."""
    schema, store, client = _pg_app()
    ws = make_workspace(client, user="u1", tenant="t1")
    w = ws["workspace"]
    priv_asset, etag = create_widget(client, ws, user="u1", tenant="t1", title="u1 secret")
    _pub_asset, rel, _e = published(client, ws, visibility="shared", user="u1", tenant="t1", title="shared secret")
    pv = install(client, rel["releaseId"], ws, user="u1").json()["data"]

    audits_before = _q(schema, "SELECT count(*) FROM {s}.library_audit_events")[0][0]
    receipts_before = _q(schema, "SELECT count(*) FROM {s}.trading_room_idempotency")[0][0]
    ws_ver_before = store.get_workspace_record(w["id"])["workspace"]["dashboardVersion"]

    # Cross-user & cross-tenant Workspace mutation -> 403 FORBIDDEN
    for user, tenant in (("u2", "t1"), ("u1", "t2")):
        r_ws = client.patch(f"{WS_URL}/{w['id']}/layout",
                            headers=h(user, tenant, **{"Idempotency-Key": idem(), "If-Match": ws["etag"]}),
                            json=_layout_body(w, x=2))
        assert r_ws.status_code == 403 and r_ws.json()["detail"]["reason"] == "cross_user_workspace_access_forbidden"

        # Cross-user & cross-tenant Library private asset/release/preview -> 404 masked
        r_get = client.get(f"{A}/assets/{priv_asset['assetId']}", headers=h(user, tenant))
        assert r_get.status_code == 404 and r_get.json()["detail"]["reason"] == "library_resource_not_found"
        r_patch = client.patch(f"{A}/assets/{priv_asset['assetId']}",
                               headers=h(user, tenant, **{"Idempotency-Key": idem(), "If-Match": etag}),
                               json={"title": "hijack"})
        assert r_patch.status_code == 404 and r_patch.json()["detail"]["reason"] == "library_resource_not_found"
        r_rel = client.get(f"{A}/releases/{rel['releaseId']}", headers=h(user, tenant))
        assert r_rel.status_code == 404 and r_rel.json()["detail"]["reason"] == "library_resource_not_found"
        r_apply = client.post(
            f"{A}/installations/apply",
            headers=h(user, tenant, **{"Idempotency-Key": idem(), "If-Match": ws["etag"]}),
            json={"previewId": pv["previewId"]},
        )
        assert r_apply.status_code == 404 and r_apply.json()["detail"]["reason"] == "library_resource_not_found"
        r_search = client.get(f"{A}/search", headers=h(user, tenant), params={"q": "secret"})
        assert r_search.status_code == 200 and r_search.json()["data"]["total"] == 0

    # Zero writes across Workspace, Library audit, and idempotency receipts
    assert store.get_workspace_record(w["id"])["workspace"]["dashboardVersion"] == ws_ver_before
    assert _q(schema, "SELECT count(*) FROM {s}.library_audit_events")[0][0] == audits_before
    assert _q(schema, "SELECT count(*) FROM {s}.trading_room_idempotency")[0][0] == receipts_before


# ---------------------------------------------------------------------------
# AGORA-VIZ-R2-LIB-INSTALL-REPLAY-BE-20261212:
# Install/upgrade/rollback quota enforcement + threshold edges + clock-advance
# replay metadata/headers/ETag + 4 KiB rule + negative controls on real PG16
# ---------------------------------------------------------------------------


def _pg_state_snapshot(schema: str):
    tables = (
        "trading_room_store_state",
        "library_assets",
        "library_search_index",
        "library_collections",
        "library_access_grants",
        "library_asset_revisions",
        "library_releases",
        "library_installations",
        "library_quota_usage",
        "library_audit_events",
        "trading_room_idempotency",
        "trading_room_idempotency_payloads",
    )
    return {t: _q(schema, f"SELECT * FROM {{s}}.{t} ORDER BY 1") for t in tables}


def test_pg16_install_upgrade_rollback_quota_limits_thresholds_and_atomic_rollback(monkeypatch):
    """Real HTTP install/upgrade/rollback on PG16: user/tenant/day byte limits, exact thresholds, fault rollback, replay once."""
    from .library_test_support import sample_widget

    schema = _schema()
    clock = Clock("2026-06-22T10:00:00Z")
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, clock)
    ws = make_workspace(client)
    w = ws["workspace"]

    # Publish v1.0.0 and v1.0.1 of a widget asset
    asset, e1 = create_widget(client, ws, title="quota-gated widget")
    r_rel1 = publish(client, asset, e1, "tenant_published", releaseVersion="1.0.0")
    assert r_rel1.status_code == 201, r_rel1.text
    rel1 = r_rel1.json()["data"]["release"]
    w2_payload = {**sample_widget(w), "title": "quota-gated widget v2"}
    upd = client.patch(f"{A}/assets/{asset['assetId']}",
                       headers=h(**{**K(), "If-Match": r_rel1.headers["etag"]}),
                       json={"payload": w2_payload})
    assert upd.status_code == 200, upd.text
    r_rel2 = publish(client, upd.json()["data"]["asset"], upd.headers["etag"], "tenant_published", releaseVersion="1.0.1")
    assert r_rel2.status_code == 201, r_rel2.text
    rel2 = r_rel2.json()["data"]["release"]

    # --- 1) installations/apply: per-user byte limit refusal + exact threshold edge ---
    pv1 = install(client, rel1["releaseId"], ws).json()["data"]
    user_before = store.user_retained_payload_bytes("t1", "u1")
    snap_before = _pg_state_snapshot(schema)
    quota_before = store.library_quota_snapshot("t1", "u1", clock.iso)
    key_install = idem()

    # Probe refusal at tiny limit (1 byte over baseline) -> 429 & zero DB changes
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", user_before + 1)
    refused = apply(client, pv1["previewId"], ws["etag"], key=key_install)
    assert refused.status_code == 429 and refused.json()["detail"]["reason"] == "library_quota_reached"
    assert _pg_state_snapshot(schema) == snap_before

    # Measure exact added user bytes on a twin schema (with normal cap) to prove exact N-1 vs N threshold edge
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)
    twin_schema = _schema()
    twin_store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=twin_schema)
    twin_client = make_app(twin_store, Clock(clock.iso))
    twin_ws = make_workspace(twin_client)
    _ta, twin_rel1, _te = published(twin_client, twin_ws, title="quota-gated widget")
    twin_pv1 = install(twin_client, twin_rel1["releaseId"], twin_ws).json()["data"]
    twin_user_before = twin_store.user_retained_payload_bytes("t1", "u1")
    twin_ok = apply(twin_client, twin_pv1["previewId"], twin_ws["etag"], key=idem())
    assert twin_ok.status_code == 200, twin_ok.text
    exact_install_user_delta = twin_store.user_retained_payload_bytes("t1", "u1") - twin_user_before
    assert exact_install_user_delta > library_pg.INLINE_RECEIPT_BODY_BYTES

    # 1 byte below exact threshold -> 429 & unchanged DB; exact threshold -> 200 (key never poisoned)
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", user_before + exact_install_user_delta - 1)
    edge_refused = apply(client, pv1["previewId"], ws["etag"], key=key_install)
    assert edge_refused.status_code == 429 and edge_refused.json()["detail"]["reason"] == "library_quota_reached"
    assert _pg_state_snapshot(schema) == snap_before

    # Allow 16 bytes slack only if dynamic UUID/title length differs by a few chars, or exact cap check:
    # compute exact bytes from twin + len diff of workspace/asset/release ids (same fixed hex lengths -> exact!)
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", user_before + exact_install_user_delta)
    ins_ok = apply(client, pv1["previewId"], ws["etag"], key=key_install)
    assert ins_ok.status_code == 200, ins_ok.text
    assert "Idempotency-Replayed" not in ins_ok.headers
    assert store.user_retained_payload_bytes("t1", "u1") == user_before + exact_install_user_delta
    quota_after_install = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert quota_after_install["dailyMutations"] == quota_before["dailyMutations"] + 1
    assert quota_after_install["dailyPayloadWrites"] == quota_before["dailyPayloadWrites"] + 1

    # Replay charges exactly once (0 additional mutations, payload writes, or bytes)
    ins_replay = apply(client, pv1["previewId"], ws["etag"], key=key_install)
    assert ins_replay.status_code == 200 and ins_replay.headers["Idempotency-Replayed"] == "true"
    assert store.library_quota_snapshot("t1", "u1", clock.iso) == quota_after_install
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)

    # --- 2) upgrade-apply: per-tenant aggregate byte limit refusal + exact edge ---
    ins1_id = ins_ok.json()["data"]["installation"]["installationId"]
    up_pv = client.post(f"{A}/installations/{ins1_id}/upgrade-preview", headers=h(**K()),
                        json={"targetReleaseId": rel2["releaseId"]})
    assert up_pv.status_code == 201, up_pv.text
    up_pid = up_pv.json()["data"]["previewId"]
    tenant_before = store.tenant_retained_bytes("t1")
    snap_before_up = _pg_state_snapshot(schema)
    quota_before_up = store.library_quota_snapshot("t1", "u1", clock.iso)
    key_up = idem()

    monkeypatch.setattr(B, "LIBRARY_TENANT_AGGREGATE_CAP_BYTES", tenant_before + 10)
    up_refused = client.post(f"{A}/installations/{ins1_id}/upgrade-apply",
                             headers=h(**{"Idempotency-Key": key_up, "If-Match": ins_ok.headers["etag"]}),
                             json={"previewId": up_pid})
    assert up_refused.status_code == 429 and "tenant aggregate" in up_refused.json()["detail"]["message"]
    assert _pg_state_snapshot(schema) == snap_before_up

    # Restore tenant cap -> retry with SAME key succeeds once, replay charges 0
    monkeypatch.setattr(B, "LIBRARY_TENANT_AGGREGATE_CAP_BYTES", 64 * 1024 ** 3)
    up_ok = client.post(f"{A}/installations/{ins1_id}/upgrade-apply",
                        headers=h(**{"Idempotency-Key": key_up, "If-Match": ins_ok.headers["etag"]}),
                        json={"previewId": up_pid})
    assert up_ok.status_code == 200, up_ok.text
    assert "Idempotency-Replayed" not in up_ok.headers
    quota_after_up = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert quota_after_up["dailyMutations"] == quota_before_up["dailyMutations"] + 1
    assert quota_after_up["dailyPayloadWrites"] == quota_before_up["dailyPayloadWrites"] + 1
    assert quota_after_up["tenantRetainedBytes"] > tenant_before
    up_replay = client.post(f"{A}/installations/{ins1_id}/upgrade-apply",
                            headers=h(**{"Idempotency-Key": key_up, "If-Match": ins_ok.headers["etag"]}),
                            json={"previewId": up_pid})
    assert up_replay.status_code == 200 and up_replay.headers["Idempotency-Replayed"] == "true"
    assert store.library_quota_snapshot("t1", "u1", clock.iso) == quota_after_up

    # --- 3) rollback-apply: daily payload-write limit + mid-TX fault rollback ---
    ins2_id = up_ok.json()["data"]["installation"]["installationId"]
    rb_pv = client.post(f"{A}/installations/{ins2_id}/rollback-preview", headers=h(**K()), json={})
    assert rb_pv.status_code == 201, rb_pv.text
    rb_pid = rb_pv.json()["data"]["previewId"]
    snap_before_rb = _pg_state_snapshot(schema)
    quota_before_rb = store.library_quota_snapshot("t1", "u1", clock.iso)
    key_rb = idem()

    # Daily payload-write limit exhausted -> 429 & zero DB changes
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", quota_before_rb["dailyPayloadWrites"])
    rb_refused = client.post(f"{A}/installations/{ins2_id}/rollback-apply",
                             headers=h(**{"Idempotency-Key": key_rb, "If-Match": up_ok.headers["etag"]}),
                             json={"previewId": rb_pid})
    assert rb_refused.status_code == 429 and rb_refused.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    assert _pg_state_snapshot(schema) == snap_before_rb

    # Exact daily payload-write edge (limit == current + 1), inject mid-TX fault at record_receipt -> full rollback
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", quota_before_rb["dailyPayloadWrites"] + 1)
    real_record = PostgresLibraryRepository.record_receipt

    def boom_receipt(self, *a, **kw):
        raise RuntimeError("injected PG16 receipt fault")

    monkeypatch.setattr(PostgresLibraryRepository, "record_receipt", boom_receipt)
    with pytest.raises(RuntimeError, match="injected PG16 receipt fault"):
        client.post(f"{A}/installations/{ins2_id}/rollback-apply",
                    headers=h(**{"Idempotency-Key": key_rb, "If-Match": up_ok.headers["etag"]}),
                    json={"previewId": rb_pid})
    monkeypatch.setattr(PostgresLibraryRepository, "record_receipt", real_record)
    assert _pg_state_snapshot(schema) == snap_before_rb

    # Retry with SAME key at exact daily payload-write edge -> 200 OK; replay charges 0
    rb_ok = client.post(f"{A}/installations/{ins2_id}/rollback-apply",
                        headers=h(**{"Idempotency-Key": key_rb, "If-Match": up_ok.headers["etag"]}),
                        json={"previewId": rb_pid})
    assert rb_ok.status_code == 200, rb_ok.text
    assert "Idempotency-Replayed" not in rb_ok.headers
    quota_after_rb = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert quota_after_rb["dailyPayloadWrites"] == quota_before_rb["dailyPayloadWrites"] + 1
    assert quota_after_rb["dailyMutations"] == quota_before_rb["dailyMutations"] + 1
    rb_replay = client.post(f"{A}/installations/{ins2_id}/rollback-apply",
                            headers=h(**{"Idempotency-Key": key_rb, "If-Match": up_ok.headers["etag"]}),
                            json={"previewId": rb_pid})
    assert rb_replay.status_code == 200 and rb_replay.headers["Idempotency-Replayed"] == "true"
    assert store.library_quota_snapshot("t1", "u1", clock.iso) == quota_after_rb


def test_pg16_clock_advance_replay_preserves_metadata_body_etag_and_4kib_rule(monkeypatch):
    """Advance clock + restart PG16 store: verify exact body, meta.snapshot_at, ETag, Idempotency-Replayed, and 4 KiB split."""
    from .library_test_support import NONE_ETAG, sample_widget

    schema = _schema()
    clock = Clock("2026-06-22T10:00:00Z")
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, clock)

    # 1. Workspace proposal create (large > 4 KiB) + accept (large > 4 KiB) + reject
    k_prop = idem()
    prop_first = client.post(PROPOSALS.format("strat-clk"), headers=h(**{"Idempotency-Key": k_prop}),
                             json={"strategyVersion": "V4"})
    assert prop_first.status_code == 201 and "Idempotency-Replayed" not in prop_first.headers
    pid = prop_first.json()["data"]["proposalId"]

    k_acc = idem()
    acc_first = client.post(f"{PROPOSALS.format('strat-clk')}/{pid}/accept",
                            headers=h(**{"Idempotency-Key": k_acc, "If-Match": NONE_ETAG}),
                            json={"expectedStatus": "preview"})
    assert acc_first.status_code == 200 and "Idempotency-Replayed" not in acc_first.headers
    ws = acc_first.json()["data"]["workspace"]
    wid = ws["id"]

    # Second proposal to reject
    prop2 = client.post(PROPOSALS.format("strat-clk"), headers=h(**K()), json={"strategyVersion": "V5"})
    assert prop2.status_code == 201
    pid2 = prop2.json()["data"]["proposalId"]
    k_rej = idem()
    rej_first = client.post(f"{PROPOSALS.format('strat-clk')}/{pid2}/reject",
                            headers=h(**{"Idempotency-Key": k_rej}), json={"reason": "not now"})
    assert rej_first.status_code == 200 and "Idempotency-Replayed" not in rej_first.headers

    # 2. Inline Library create (<= 3500 B) + Large Library export (> 4 KiB) + install-apply (> 4 KiB)
    k_small = idem()
    small_body = {"assetKind": "widget", "title": "small-inline", "payload": sample_widget(ws)}
    small_first = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k_small}), json=small_body)
    assert small_first.status_code == 201 and "Idempotency-Replayed" not in small_first.headers

    big_widget = {**sample_widget(ws), "purpose": "large-artifact " + ("q" * 4500)}
    big_asset, big_etag = create_widget(client, {"workspace": ws}, canExport=True, payload=big_widget, title="big-export")
    big_rel = publish(client, big_asset, big_etag, "tenant_published").json()["data"]["release"]
    k_exp = idem()
    exp_first = client.post(f"{A}/releases/{big_rel['releaseId']}/export", headers=h(**{"Idempotency-Key": k_exp}))
    assert exp_first.status_code == 200 and "Idempotency-Replayed" not in exp_first.headers

    pv = install(client, big_rel["releaseId"], {"workspace": ws}).json()["data"]
    k_ins = idem()
    ins_first = apply(client, pv["previewId"], acc_first.headers["etag"], key=k_ins)
    assert ins_first.status_code == 200 and "Idempotency-Replayed" not in ins_first.headers

    # 3. Workspace layout PATCH + widget revision proposal create/accept + workspace rollback
    k_lay = idem()
    lay_body = _layout_body(ins_first.json()["data"]["workspace"], x=1)
    lay_first = client.patch(f"{WS_URL}/{wid}/layout",
                             headers=h(**{"Idempotency-Key": k_lay, "If-Match": ins_first.headers["etag"]}),
                             json=lay_body)
    assert lay_first.status_code == 200 and "Idempotency-Replayed" not in lay_first.headers

    target_widget = lay_first.json()["data"]["views"][0]["widgets"][0]
    k_wrev = idem()
    wrev_body = {
        "instruction": "update title",
        "proposedSpec": {**target_widget, "title": "revised-title"},
        "rationale": "clearer widget heading",
        "warnings": [],
        "dataAvailability": "full",
    }
    wrev_first = client.post(f"{WS_URL}/{wid}/widgets/{target_widget['id']}/revision-proposals",
                             headers=h(**{"Idempotency-Key": k_wrev}), json=wrev_body)
    assert wrev_first.status_code == 201 and "Idempotency-Replayed" not in wrev_first.headers, wrev_first.text
    wrp_id = wrev_first.json()["data"]["id"]

    k_wacc = idem()
    wacc_first = client.post(f"/bff/agora/trading-room/widget-revision-proposals/{wrp_id}/accept",
                             headers=h(**{"Idempotency-Key": k_wacc, "If-Match": lay_first.headers["etag"]}),
                             json={"acceptanceAction": "apply"})
    assert wacc_first.status_code == 200 and "Idempotency-Replayed" not in wacc_first.headers

    k_wrb = idem()
    wrb_first = client.post(f"{WS_URL}/{wid}/versions/trdv_{wid}_v1/rollback",
                            headers=h(**{"Idempotency-Key": k_wrb, "If-Match": wacc_first.headers["etag"]}),
                            json={"reason": "restore v1"})
    assert wrb_first.status_code == 200 and "Idempotency-Replayed" not in wrb_first.headers

    # Verify 4 KiB storage split in PostgreSQL
    small_row = _q(schema, "SELECT response_mode, receipt_bytes, replay_payload_sha256 "
                           "FROM {s}.trading_room_idempotency WHERE idempotency_key=%s", (k_small,))[0]
    assert small_row[0] == "inline" and small_row[1] <= 4096 and small_row[2] is None
    for big_key in (k_prop, k_acc, k_exp, k_ins, k_lay, k_wacc, k_wrb):
        row = _q(schema, "SELECT response_mode, receipt_bytes, response_bytes, replay_payload_sha256 "
                         "FROM {s}.trading_room_idempotency WHERE idempotency_key=%s", (big_key,))[0]
        assert row[0] == "immutable_refs" and row[1] <= 4096 and row[2] > library_pg.INLINE_RECEIPT_BODY_BYTES
        assert row[3] is not None

    # Mutate workspace and asset further, then ADVANCE CLOCK by +3h15m and restart store
    v_next = client.patch(f"{WS_URL}/{wid}/layout",
                          headers=h(**{"Idempotency-Key": idem(), "If-Match": wrb_first.headers["etag"]}),
                          json=_layout_body(wrb_first.json()["data"]["workspace"], x=2))
    assert v_next.status_code == 200
    e_cur = client.get(f"{A}/assets/{big_asset['assetId']}", headers=h()).headers["etag"]
    assert client.patch(f"{A}/assets/{big_asset['assetId']}", headers=h(**{**K(), "If-Match": e_cur}),
                        json={"title": "mutated-after-export"}).status_code == 200

    later_clock = Clock("2026-06-22T13:15:00Z")
    restarted = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), later_clock)

    replay_pairs = [
        (prop_first, restarted.post(PROPOSALS.format("strat-clk"), headers=h(**{"Idempotency-Key": k_prop}),
                                    json={"strategyVersion": "V4"})),
        (acc_first, restarted.post(f"{PROPOSALS.format('strat-clk')}/{pid}/accept",
                                   headers=h(**{"Idempotency-Key": k_acc, "If-Match": NONE_ETAG}),
                                   json={"expectedStatus": "preview"})),
        (rej_first, restarted.post(f"{PROPOSALS.format('strat-clk')}/{pid2}/reject",
                                   headers=h(**{"Idempotency-Key": k_rej}), json={"reason": "not now"})),
        (small_first, restarted.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k_small}), json=small_body)),
        (exp_first, restarted.post(f"{A}/releases/{big_rel['releaseId']}/export", headers=h(**{"Idempotency-Key": k_exp}))),
        (ins_first, apply(restarted, pv["previewId"], acc_first.headers["etag"], key=k_ins)),
        (lay_first, restarted.patch(f"{WS_URL}/{wid}/layout",
                                    headers=h(**{"Idempotency-Key": k_lay, "If-Match": ins_first.headers["etag"]}),
                                    json=lay_body)),
        (wrev_first, restarted.post(f"{WS_URL}/{wid}/widgets/{target_widget['id']}/revision-proposals",
                                    headers=h(**{"Idempotency-Key": k_wrev}), json=wrev_body)),
        (wacc_first, restarted.post(f"/bff/agora/trading-room/widget-revision-proposals/{wrp_id}/accept",
                                    headers=h(**{"Idempotency-Key": k_wacc, "If-Match": lay_first.headers["etag"]}),
                                    json={"acceptanceAction": "apply"})),
        (wrb_first, restarted.post(f"{WS_URL}/{wid}/versions/trdv_{wid}_v1/rollback",
                                   headers=h(**{"Idempotency-Key": k_wrb, "If-Match": wacc_first.headers["etag"]}),
                                   json={"reason": "restore v1"})),
    ]
    for orig, rep in replay_pairs:
        assert rep.status_code == orig.status_code
        assert rep.headers.get("Idempotency-Replayed") == "true"
        assert rep.headers.get("etag") == orig.headers.get("etag")
        assert rep.json() == orig.json()
        assert rep.json()["meta"]["snapshot_at"] == "2026-06-22T10:00:00Z"

    # Oversize (> 256 KiB cap) response fails pre-commit with 413 and rolls back cleanly
    snap_before_413 = _pg_state_snapshot(schema)
    monkeypatch.setattr(B, "IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES", 512)
    over = restarted.post(PROPOSALS.format("strat-over"), headers=h(**K()), json={"strategyVersion": "V4"})
    assert over.status_code == 413 and over.json()["detail"]["reason"] == "idempotency_response_too_large"
    assert _pg_state_snapshot(schema) == snap_before_413


def test_pg16_replay_negative_controls_stale_conflict_revoked_pins_and_concurrent_cas(monkeypatch):
    """Exact pins across install/upgrade/rollback, stale version, key conflict, revoked access, concurrent CAS, legacy _truncated."""
    import psycopg
    import threading
    from fastapi import HTTPException
    from psycopg.types.json import Jsonb
    from .library_test_support import sample_widget

    schema = _schema()
    clock = Clock("2026-06-22T10:00:00Z")
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    write_allowed = [True]

    def gate_write(ident):
        if not write_allowed[0]:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "reason": "write_role_revoked"})

    client = make_app(store, clock, require_write_role=gate_write)
    ws = make_workspace(client)
    w = ws["workspace"]

    # Build a canonical WidgetSpec 2.2 + ChartSpec 2.1 widget with exact vega & registry pins
    from .test_library_entitlement import _widget22

    pinned_w1 = _widget22()
    pinned_w1["chartSpec"]["interactions"][0]["params"] = {"note": "v1"}
    a_r = client.post(f"{A}/assets", headers=h(**K()), json={
        "assetKind": "widget", "title": "pinned-vega22", "canExport": True, "payload": pinned_w1,
    })
    assert a_r.status_code == 201, a_r.text
    asset = a_r.json()["data"]["asset"]
    rel1 = publish(client, asset, a_r.headers["etag"], "shared", releaseVersion="1.0.0").json()["data"]["release"]
    e2 = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    g = client.put(f"{A}/assets/{asset['assetId']}/grants", headers=h(**{**K(), "If-Match": e2}),
                   json={"principalType": "user", "principalId": "u2", "permission": "install"}).json()["data"]["grant"]

    # u2 installs rel1 (exact pins preserved!)
    ws2 = make_workspace(client, user="u2", strategy="strat-u2")
    k_pv = idem()
    pv_u2 = client.post(f"{A}/installations/preview", headers=h("u2", **{"Idempotency-Key": k_pv}),
                        json={"releaseId": rel1["releaseId"], "workspaceId": ws2["workspace"]["id"]})
    assert pv_u2.status_code == 201, pv_u2.text
    k_ins = idem()
    ins_u2 = apply(client, pv_u2.json()["data"]["previewId"], ws2["etag"], user="u2", key=k_ins)
    assert ins_u2.status_code == 200, ins_u2.text
    lock = ins_u2.json()["data"]["installation"]["dependencyLock"]
    assert lock["registry"]["registry_version"] == pinned_w1["registryVersion"]
    assert lock["widget_definitions"][0]["widget_spec_version"] == "2.2"
    assert lock["widget_definitions"][0]["chart_spec_version"] == "2.1"
    assert lock["vega_runtime"]["release_build_manifest_ref"] == (
        f"vega-lite@{pinned_w1['dependency_pins']['vega']['vega_lite']}+vega@{pinned_w1['dependency_pins']['vega']['vega']}"
    )

    # Publish v2.0.0 with updated ChartSpec 2.1 params
    e3 = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    pinned_w2 = copy.deepcopy(pinned_w1)
    pinned_w2["chartSpec"]["interactions"][0]["params"] = {"note": "v2"}
    u2_patch = client.patch(f"{A}/assets/{asset['assetId']}", headers=h(**{**K(), "If-Match": e3}),
                            json={"payload": pinned_w2})
    assert u2_patch.status_code == 200, u2_patch.text
    rel2 = publish(client, u2_patch.json()["data"]["asset"], u2_patch.headers["etag"], "shared",
                   releaseVersion="2.0.0").json()["data"]["release"]

    # Concurrent CAS on upgrade-apply: two previews racing on the same If-Match -> [200, 412]
    ins1_id = ins_u2.json()["data"]["installation"]["installationId"]
    up_pv1 = client.post(f"{A}/installations/{ins1_id}/upgrade-preview", headers=h("u2", **K()),
                         json={"targetReleaseId": rel2["releaseId"]}).json()["data"]
    up_pv2 = client.post(f"{A}/installations/{ins1_id}/upgrade-preview", headers=h("u2", **K()),
                         json={"targetReleaseId": rel2["releaseId"]}).json()["data"]
    c_a = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), clock)
    c_b = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), clock)
    barrier = threading.Barrier(2, timeout=10)
    race_out = [None, None]
    pw_before_race = store.library_quota_snapshot("t1", "u2", clock.iso)["dailyPayloadWrites"]

    def run_up(idx, cli, pid):
        barrier.wait()
        race_out[idx] = cli.post(
            f"{A}/installations/{ins1_id}/upgrade-apply",
            headers=h("u2", **{"Idempotency-Key": idem(), "If-Match": ins_u2.headers["etag"]}),
            json={"previewId": pid},
        )

    threads = [threading.Thread(target=run_up, args=(0, c_a, up_pv1["previewId"])),
               threading.Thread(target=run_up, args=(1, c_b, up_pv2["previewId"]))]
    [t.start() for t in threads]
    [t.join(timeout=20) for t in threads]
    assert sorted(r.status_code for r in race_out) == [200, 412]
    winner = race_out[0] if race_out[0].status_code == 200 else race_out[1]
    loser = race_out[0] if race_out[0].status_code == 412 else race_out[1]
    assert loser.json()["detail"]["reason"] == "workspace_etag_mismatch"
    assert winner.json()["data"]["installation"]["pinnedReleaseVersion"] == "2.0.0"
    assert winner.json()["data"]["installation"]["dependencyLock"]["widget_definitions"][0]["widget_spec_version"] == "2.2"
    assert store.library_quota_snapshot("t1", "u2", clock.iso)["dailyPayloadWrites"] == pw_before_race + 1

    # Negative: changed body / changed If-Match on same key -> 409 idempotency_payload_mismatch
    clash_body = apply(client, pv_u2.json()["data"]["previewId"], ws2["etag"], user="u2", key=k_ins,
                       acknowledgeDeprecation=True)
    assert clash_body.status_code == 409 and clash_body.json()["detail"]["reason"] == "idempotency_payload_mismatch"
    clash_etag = apply(client, pv_u2.json()["data"]["previewId"], '"tr-workspace:wrong"', user="u2", key=k_ins)
    assert clash_etag.status_code == 409 and clash_etag.json()["detail"]["reason"] == "idempotency_payload_mismatch"

    # Negative: per-request write-role revocation blocks replay with 403 (0 writes)
    snap_rev = _pg_state_snapshot(schema)
    write_allowed[0] = False
    clock.iso = "2026-06-22T14:00:00Z"
    denied_role = apply(client, pv_u2.json()["data"]["previewId"], ws2["etag"], user="u2", key=k_ins)
    assert denied_role.status_code == 403 and denied_role.json()["detail"]["reason"] == "write_role_revoked"
    assert _pg_state_snapshot(schema) == snap_rev
    write_allowed[0] = True

    # Negative: revoking share grant blocks install-preview replay with 404 (0 writes)
    assert client.delete(f"{A}/assets/{asset['assetId']}/grants/{g['grantId']}", headers=h(**K())).status_code == 200
    snap_after_revoke = _pg_state_snapshot(schema)
    denied_pv = client.post(f"{A}/installations/preview", headers=h("u2", **{"Idempotency-Key": k_pv}),
                            json={"releaseId": rel1["releaseId"], "workspaceId": ws2["workspace"]["id"]})
    assert denied_pv.status_code == 404 and denied_pv.json()["detail"]["reason"] == "library_resource_not_found"
    assert _pg_state_snapshot(schema) == snap_after_revoke

    # Negative: revoked workspace access (workspace removed from store) blocks install-apply replay with 404
    with psycopg.connect(_dsn()) as conn:
        row = conn.execute(f'SELECT payload FROM "{schema}".trading_room_store_state WHERE state_id=%s',
                           ("trading-room-v1",)).fetchone()
        payload = row[0] if isinstance(row[0], dict) else json.loads(row[0])
        payload["_workspaces"].pop(ws2["workspace"]["id"], None)
        conn.execute(f'UPDATE "{schema}".trading_room_store_state SET payload=%s WHERE state_id=%s',
                     (Jsonb(payload), "trading-room-v1"))
    lost_ws = apply(client, pv_u2.json()["data"]["previewId"], ws2["etag"], user="u2", key=k_ins)
    assert lost_ws.status_code == 404

    # Negative: legacy _truncated receipt stub fails closed with 409 library_replay_snapshot_missing
    k_trunc = idem()
    req_body = {"strategyVersion": "V4"}
    from .library_models import request_sha256
    rsha = request_sha256(method="POST", path=PROPOSALS.format("strat-trunc"), if_match=None, body=req_body)
    stub = {"_truncated": True, "_ref": {"proposalId": "trp_legacy"}}
    with psycopg.connect(_dsn()) as conn:
        library_pg.save_receipt(
            conn, schema, "t1", "u1",
            library_pg.IdempotencyContext("trading_room.workspace_proposal.create", "strat-trunc", k_trunc, rsha),
            status=201, etag='"tr-proposal:legacy"', body=stub, now=clock.iso,
        )
    fail_closed = client.post(PROPOSALS.format("strat-trunc"), headers=h(**{"Idempotency-Key": k_trunc}), json=req_body)
    assert fail_closed.status_code == 409 and fail_closed.json()["detail"]["reason"] == "library_replay_snapshot_missing"


def test_pg16_ticking_clock_nested_trigger_and_replay_match_db_created_at():
    """Real PG16 + ticking clock (+1s per read): nested keyless create_workspace_proposal must not drift snapshot_at."""
    from .library_test_support import TickingClock, sample_widget

    schema = _schema()
    clock = TickingClock("2026-06-22T10:00:00Z", step_seconds=1)
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, clock)
    ws = make_workspace(client, strategy="strat-tick-pg")
    wid = ws["workspace"]["id"]

    # 1) Nested keyless create_workspace_proposal inside POST /workspaces/{wid}/revision-proposals/triggers (V6)
    k_trig = idem()
    trig_body = {"trigger": "strategy_version_selected", "strategyVersion": "V6"}
    trig_first = client.post(f"{WS_URL}/{wid}/revision-proposals/triggers",
                             headers=h(**{"Idempotency-Key": k_trig}), json=trig_body)
    assert trig_first.status_code == 200 and "Idempotency-Replayed" not in trig_first.headers, trig_first.text
    db_trig_ts = _q(
        schema,
        "SELECT to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') "
        "FROM {s}.trading_room_idempotency WHERE idempotency_key=%s",
        (k_trig,),
    )[0][0]
    assert trig_first.json()["meta"]["snapshot_at"] == db_trig_ts

    # 2) Workspace PATCH /layout + Library POST /assets under the same ticking clock
    k_lay = idem()
    lay_body = _layout_body(ws["workspace"], x=2)
    lay_first = client.patch(f"{WS_URL}/{wid}/layout",
                             headers=h(**{"Idempotency-Key": k_lay, "If-Match": ws["etag"]}), json=lay_body)
    assert lay_first.status_code == 200 and "Idempotency-Replayed" not in lay_first.headers, lay_first.text
    db_lay_ts = _q(
        schema,
        "SELECT to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') "
        "FROM {s}.trading_room_idempotency WHERE idempotency_key=%s",
        (k_lay,),
    )[0][0]
    assert lay_first.json()["meta"]["snapshot_at"] == db_lay_ts

    k_asset = idem()
    asset_body = {"assetKind": "widget", "title": "tick-widget", "payload": sample_widget(ws["workspace"])}
    asset_first = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k_asset}), json=asset_body)
    assert asset_first.status_code == 201 and "Idempotency-Replayed" not in asset_first.headers, asset_first.text
    db_asset_ts = _q(
        schema,
        "SELECT to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') "
        "FROM {s}.trading_room_idempotency WHERE idempotency_key=%s",
        (k_asset,),
    )[0][0]
    assert asset_first.json()["meta"]["snapshot_at"] == db_asset_ts

    # Restart store with a continuing ticking clock and verify exact replay metadata & bodies
    restarted = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), clock)
    for orig, expected_ts, rep in (
        (
            trig_first,
            db_trig_ts,
            restarted.post(f"{WS_URL}/{wid}/revision-proposals/triggers",
                           headers=h(**{"Idempotency-Key": k_trig}), json=trig_body),
        ),
        (
            lay_first,
            db_lay_ts,
            restarted.patch(f"{WS_URL}/{wid}/layout",
                            headers=h(**{"Idempotency-Key": k_lay, "If-Match": ws["etag"]}), json=lay_body),
        ),
        (
            asset_first,
            db_asset_ts,
            restarted.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k_asset}), json=asset_body),
        ),
    ):
        assert rep.status_code == orig.status_code
        assert rep.headers.get("Idempotency-Replayed") == "true"
        assert rep.headers.get("etag") == orig.headers.get("etag")
        assert rep.json() == orig.json()
        assert rep.json()["meta"]["snapshot_at"] == expected_ts


def test_pg16_workspace_receipt_quota_inline_asset_thresholds_and_concurrent_lock_order(monkeypatch):
    """Real PG16: inline POST /assets cap, Workspace receipt SD §1.6 admission + CAS + zero replay charge, lock order."""
    import threading
    from .library_models import json_bytes
    from .library_test_support import sample_widget

    schema = _schema()
    clock = Clock("2026-06-22T10:00:00Z")
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, clock)
    ws = make_workspace(client, strategy="strat-ws-q")
    wid = ws["workspace"]["id"]

    # --- A) Inline receipt reservation on POST /assets (sample_widget) ---
    widget = sample_widget(ws["workspace"])
    asset_body = {"assetKind": "widget", "title": "inline-pg16", "payload": widget}
    baseline_a = store.user_retained_payload_bytes("t1", "u1")
    snap_a = _pg_state_snapshot(schema)
    quota_a = store.library_quota_snapshot("t1", "u1", clock.iso)
    k_asset = idem()

    # Cap baseline + json_bytes(widget) + 10 refuses because inline receipt bytes are counted in retained payload bytes.
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", baseline_a + json_bytes(widget) + 10)
    r_inline = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k_asset}), json=asset_body)
    assert r_inline.status_code == 429 and r_inline.json()["detail"]["reason"] == "library_quota_reached"
    assert _pg_state_snapshot(schema) == snap_a
    assert store.user_retained_payload_bytes("t1", "u1") == baseline_a

    # Measure exact inline POST /assets delta on a twin PG16 schema -> prove exact N-1 vs N threshold edge
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)
    twin_s = _schema()
    twin_st = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=twin_s)
    twin_cli = make_app(twin_st, Clock(clock.iso))
    twin_ws = make_workspace(twin_cli, strategy="strat-ws-q")
    twin_base = twin_st.user_retained_payload_bytes("t1", "u1")
    twin_res = twin_cli.post(f"{A}/assets", headers=h(**K()),
                             json={"assetKind": "widget", "title": "inline-pg16",
                                   "payload": sample_widget(twin_ws["workspace"])})
    assert twin_res.status_code == 201, twin_res.text
    exact_asset_delta = twin_st.user_retained_payload_bytes("t1", "u1") - twin_base
    assert exact_asset_delta > json_bytes(widget)

    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", baseline_a + exact_asset_delta - 1)
    r_edge_no = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k_asset}), json=asset_body)
    assert r_edge_no.status_code == 429 and r_edge_no.json()["detail"]["reason"] == "library_quota_reached"
    assert _pg_state_snapshot(schema) == snap_a

    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", baseline_a + exact_asset_delta)
    r_edge_ok = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k_asset}), json=asset_body)
    assert r_edge_ok.status_code == 201 and "Idempotency-Replayed" not in r_edge_ok.headers
    assert store.user_retained_payload_bytes("t1", "u1") == baseline_a + exact_asset_delta
    quota_after_a = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert quota_after_a["dailyMutations"] == quota_a["dailyMutations"] + 1
    assert quota_after_a["dailyPayloadWrites"] == quota_a["dailyPayloadWrites"] + 1
    r_edge_rep = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k_asset}), json=asset_body)
    assert r_edge_rep.status_code == 201 and r_edge_rep.headers["Idempotency-Replayed"] == "true"
    assert store.library_quota_snapshot("t1", "u1", clock.iso) == quota_after_a
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)

    # --- B) Workspace POST /strategies/{sid}/trading-room/proposals V4 (@idempotent_receipt_call) ---
    snap_p = _pg_state_snapshot(schema)
    quota_p = store.library_quota_snapshot("t1", "u1", clock.iso)
    k_prop = idem()

    # Daily payload writes exhausted -> 429 & zero PG16 state changes
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", quota_p["dailyPayloadWrites"])
    p_day = client.post(PROPOSALS.format("strat-ws-p1"), headers=h(**{"Idempotency-Key": k_prop}),
                        json={"strategyVersion": "V4"})
    assert p_day.status_code == 429 and p_day.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    assert _pg_state_snapshot(schema) == snap_p
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", 20)

    # 1 byte remaining user cap -> 429 & zero PG16 state changes
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", quota_p["retainedPayloadBytes"] + 1)
    p_1b = client.post(PROPOSALS.format("strat-ws-p1"), headers=h(**{"Idempotency-Key": k_prop}),
                       json={"strategyVersion": "V4"})
    assert p_1b.status_code == 429 and p_1b.json()["detail"]["reason"] == "library_quota_reached"
    assert _pg_state_snapshot(schema) == snap_p
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)

    # Measure exact proposal delta on twin schema -> verify N-1 vs N edge
    twin_p_before = twin_st.user_retained_payload_bytes("t1", "u1")
    twin_p_ok = twin_cli.post(PROPOSALS.format("strat-ws-p1"), headers=h(**K()), json={"strategyVersion": "V4"})
    assert twin_p_ok.status_code == 201, twin_p_ok.text
    exact_prop_delta = twin_st.user_retained_payload_bytes("t1", "u1") - twin_p_before
    assert exact_prop_delta > library_pg.INLINE_RECEIPT_BODY_BYTES

    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", quota_p["retainedPayloadBytes"] + exact_prop_delta - 1)
    p_edge_no = client.post(PROPOSALS.format("strat-ws-p1"), headers=h(**{"Idempotency-Key": k_prop}),
                            json={"strategyVersion": "V4"})
    assert p_edge_no.status_code == 429 and p_edge_no.json()["detail"]["reason"] == "library_quota_reached"
    assert _pg_state_snapshot(schema) == snap_p

    # Exact tenant cap refusal -> 429 & unchanged DB
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)
    monkeypatch.setattr(B, "LIBRARY_TENANT_AGGREGATE_CAP_BYTES", quota_p["tenantRetainedBytes"] + 10)
    p_ten = client.post(PROPOSALS.format("strat-ws-p1"), headers=h(**{"Idempotency-Key": k_prop}),
                        json={"strategyVersion": "V4"})
    assert p_ten.status_code == 429 and "tenant aggregate" in p_ten.json()["detail"]["message"]
    assert _pg_state_snapshot(schema) == snap_p
    monkeypatch.setattr(B, "LIBRARY_TENANT_AGGREGATE_CAP_BYTES", 64 * 1024 ** 3)

    # Exact N threshold succeeds (same key!) -> +1 dailyMutations, +1 dailyPayloadWrites; replay at 0 quota charges 0
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", quota_p["retainedPayloadBytes"] + exact_prop_delta)
    p_ok = client.post(PROPOSALS.format("strat-ws-p1"), headers=h(**{"Idempotency-Key": k_prop}),
                       json={"strategyVersion": "V4"})
    assert p_ok.status_code == 201 and "Idempotency-Replayed" not in p_ok.headers
    quota_after_p = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert quota_after_p["dailyMutations"] == quota_p["dailyMutations"] + 1
    assert quota_after_p["dailyPayloadWrites"] == quota_p["dailyPayloadWrites"] + 1
    assert quota_after_p["retainedPayloadBytes"] == quota_p["retainedPayloadBytes"] + exact_prop_delta

    def _usage(s):
        return {k: s[k] for k in ("dailyMutations", "dailyPayloadWrites", "retainedPayloadBytes", "tenantRetainedBytes")}

    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", quota_after_p["dailyPayloadWrites"])
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", quota_after_p["retainedPayloadBytes"])
    p_rep = client.post(PROPOSALS.format("strat-ws-p1"), headers=h(**{"Idempotency-Key": k_prop}),
                        json={"strategyVersion": "V4"})
    assert p_rep.status_code == 201 and p_rep.headers["Idempotency-Replayed"] == "true"
    assert p_rep.json() == p_ok.json()
    assert _usage(store.library_quota_snapshot("t1", "u1", clock.iso)) == _usage(quota_after_p)

    # --- C) Workspace PATCH /layout (commit_workspace_mutation): CAS 412 before quota + quota rollback + replay 0 ---
    lay_body = _layout_body(ws["workspace"], x=1)
    k_lay = idem()
    snap_lay = _pg_state_snapshot(schema)
    stale_lay = client.patch(f"{WS_URL}/{wid}/layout",
                             headers=h(**{"Idempotency-Key": k_lay, "If-Match": '"tr-workspace:stale"'}),
                             json=lay_body)
    assert stale_lay.status_code == 412 and stale_lay.json()["detail"]["reason"] == "workspace_etag_mismatch"
    assert _pg_state_snapshot(schema) == snap_lay

    # Valid If-Match at exhausted daily payload writes -> 429 & full PG16 rollback
    lay_day = client.patch(f"{WS_URL}/{wid}/layout",
                           headers=h(**{"Idempotency-Key": k_lay, "If-Match": ws["etag"]}), json=lay_body)
    assert lay_day.status_code == 429 and lay_day.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    assert _pg_state_snapshot(schema) == snap_lay

    # Restore limits -> same key succeeds once; replay at exhausted limits charges 0
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", 20)
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)
    lay_ok = client.patch(f"{WS_URL}/{wid}/layout",
                          headers=h(**{"Idempotency-Key": k_lay, "If-Match": ws["etag"]}), json=lay_body)
    assert lay_ok.status_code == 200 and "Idempotency-Replayed" not in lay_ok.headers
    quota_after_lay = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert quota_after_lay["dailyMutations"] == quota_after_p["dailyMutations"] + 1
    assert quota_after_lay["dailyPayloadWrites"] == quota_after_p["dailyPayloadWrites"] + 1
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", quota_after_lay["dailyPayloadWrites"])
    lay_rep = client.patch(f"{WS_URL}/{wid}/layout",
                           headers=h(**{"Idempotency-Key": k_lay, "If-Match": ws["etag"]}), json=lay_body)
    assert lay_rep.status_code == 200 and lay_rep.headers["Idempotency-Replayed"] == "true"
    assert lay_rep.json() == lay_ok.json()
    assert _usage(store.library_quota_snapshot("t1", "u1", clock.iso)) == _usage(quota_after_lay)
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", 20)

    # --- D) Concurrent PG16 lock-order check: Library install/apply + Workspace proposal for same (tenant, user) ---
    rel_pub = publish(client, r_edge_ok.json()["data"]["asset"], r_edge_ok.headers["etag"], "tenant_published").json()["data"]["release"]
    pv_conc = install(client, rel_pub["releaseId"], {"workspace": lay_ok.json()["data"]}).json()["data"]
    c1 = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), clock)
    c2 = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), clock)
    pw_before_conc = store.library_quota_snapshot("t1", "u1", clock.iso)["dailyPayloadWrites"]
    barrier = threading.Barrier(2, timeout=10)
    out = [None, None]

    def run_lib_apply():
        barrier.wait()
        out[0] = apply(c1, pv_conc["previewId"], lay_ok.headers["etag"], key=idem())

    def run_ws_prop():
        barrier.wait()
        out[1] = c2.post(PROPOSALS.format("strat-ws-conc"), headers=h(**K()), json={"strategyVersion": "V4"})

    ts = [threading.Thread(target=run_lib_apply), threading.Thread(target=run_ws_prop)]
    [t.start() for t in ts]
    [t.join(timeout=20) for t in ts]
    assert out[0].status_code == 200, out[0].text
    assert out[1].status_code == 201, out[1].text
    assert store.library_quota_snapshot("t1", "u1", clock.iso)["dailyPayloadWrites"] == pw_before_conc + 2


def test_pg16_reject_replay_reauthorizes_workspace_and_scope():
    """Real PG16: widget revision reject replay enforces 403/404 on workspace scope/removal with zero writes."""
    import psycopg
    from psycopg.types.json import Jsonb

    schema = _schema()
    clock = Clock("2026-06-22T10:00:00Z")
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, clock)
    ws = make_workspace(client, strategy="strat-wrp-rej")
    wid = ws["workspace"]["id"]
    w0 = ws["workspace"]["views"][0]["widgets"][0]

    wrp = client.post(
        f"{WS_URL}/{wid}/widgets/{w0['id']}/revision-proposals",
        headers=h(**K()),
        json={
            "instruction": "update heading",
            "proposedSpec": {**w0, "title": "updated-heading"},
            "rationale": "clearer heading",
            "warnings": [],
            "dataAvailability": "full",
        },
    )
    assert wrp.status_code == 201, wrp.text
    wrp_id = wrp.json()["data"]["id"]

    k_rej = idem()
    rej_body = {"reason": "no longer needed"}
    rej_url = f"/bff/agora/trading-room/widget-revision-proposals/{wrp_id}/reject"
    rej = client.post(rej_url, headers=h(**{"Idempotency-Key": k_rej}), json=rej_body)
    assert rej.status_code == 200 and "Idempotency-Replayed" not in rej.headers, rej.text

    # Normal replay succeeds before workspace scope change/removal.
    rep = client.post(rej_url, headers=h(**{"Idempotency-Key": k_rej}), json=rej_body)
    assert rep.status_code == 200 and rep.headers["Idempotency-Replayed"] == "true"
    assert rep.json() == rej.json()

    # Reassign workspace to another user -> 403 cross_user_workspace_access_forbidden, zero writes.
    with psycopg.connect(_dsn()) as conn:
        row = conn.execute(
            f'SELECT payload FROM "{schema}".trading_room_store_state WHERE state_id=%s',
            ("trading-room-v1",),
        ).fetchone()
        payload = row[0] if isinstance(row[0], dict) else json.loads(row[0])
        payload["_workspaces"][wid]["user_id"] = "u2"
        conn.execute(
            f'UPDATE "{schema}".trading_room_store_state SET payload=%s WHERE state_id=%s',
            (Jsonb(payload), "trading-room-v1"),
        )
    snap_403 = _pg_state_snapshot(schema)
    denied_403 = client.post(rej_url, headers=h(**{"Idempotency-Key": k_rej}), json=rej_body)
    assert denied_403.status_code == 403
    assert denied_403.json()["detail"]["reason"] == "cross_user_workspace_access_forbidden"
    assert "Idempotency-Replayed" not in denied_403.headers
    assert _pg_state_snapshot(schema) == snap_403

    # Remove workspace -> GET returns 404 and reject replay returns 404 with zero writes.
    with psycopg.connect(_dsn()) as conn:
        row = conn.execute(
            f'SELECT payload FROM "{schema}".trading_room_store_state WHERE state_id=%s',
            ("trading-room-v1",),
        ).fetchone()
        payload = row[0] if isinstance(row[0], dict) else json.loads(row[0])
        payload["_workspaces"].pop(wid, None)
        conn.execute(
            f'UPDATE "{schema}".trading_room_store_state SET payload=%s WHERE state_id=%s',
            (Jsonb(payload), "trading-room-v1"),
        )
    assert client.get(f"{WS_URL}/{wid}", headers=h()).status_code == 404
    snap_404 = _pg_state_snapshot(schema)
    denied_404 = client.post(rej_url, headers=h(**{"Idempotency-Key": k_rej}), json=rej_body)
    assert denied_404.status_code == 404
    assert denied_404.json()["detail"]["reason"] == "workspace_not_found"
    assert "Idempotency-Replayed" not in denied_404.headers
    assert _pg_state_snapshot(schema) == snap_404


def test_pg16_daily_mutations_cap_enforced_on_inline_and_dedup_receipts(monkeypatch):
    """Real PG16: inline & deduplicated receipts admit dailyMutations once; replay=0; Library no double charge."""
    from .library_test_support import sample_widget

    schema = _schema()
    clock = Clock("2026-06-22T10:00:00Z")
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, clock)
    ws = make_workspace(client, strategy="strat-mut-cap")
    wid = ws["workspace"]["id"]
    trig_url = f"{WS_URL}/{wid}/revision-proposals/triggers"
    inline_body = {"trigger": "repeated_trader_edits"}

    # make_workspace used 2 mutations (proposal create + accept).
    q0 = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert q0["dailyMutations"] == 2
    snap0 = _pg_state_snapshot(schema)

    # At dailyMutations == 2/2, inline trigger receipt is refused with 429 and zero PG writes.
    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", 2)
    k_in1 = idem()
    refused_at_2 = client.post(trig_url, headers=h(**{"Idempotency-Key": k_in1}), json=inline_body)
    assert refused_at_2.status_code == 429
    assert refused_at_2.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    assert _pg_state_snapshot(schema) == snap0

    # At cap=3, first fresh inline receipt succeeds (dailyMutations 2->3, dailyPayloadWrites unchanged).
    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", 3)
    ok_in1 = client.post(trig_url, headers=h(**{"Idempotency-Key": k_in1}), json=inline_body)
    assert ok_in1.status_code == 200 and "Idempotency-Replayed" not in ok_in1.headers
    row_in1 = _q(schema, "SELECT response_mode, receipt_bytes FROM {s}.trading_room_idempotency WHERE idempotency_key=%s", (k_in1,))[0]
    assert row_in1[0] == "inline" and row_in1[1] <= 4096
    q1 = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert q1["dailyMutations"] == 3 and q1["dailyPayloadWrites"] == q0["dailyPayloadWrites"]

    # Distinct key at cap=3/3 is refused 429 with full rollback; replay of k_in1 at 3/3 succeeds with 0 charge.
    snap1 = _pg_state_snapshot(schema)
    refused_at_3 = client.post(trig_url, headers=h(**K()), json=inline_body)
    assert refused_at_3.status_code == 429
    assert refused_at_3.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    assert _pg_state_snapshot(schema) == snap1

    rep_in1 = client.post(trig_url, headers=h(**{"Idempotency-Key": k_in1}), json=inline_body)
    assert rep_in1.status_code == 200 and rep_in1.headers["Idempotency-Replayed"] == "true"
    assert rep_in1.json() == ok_in1.json()
    assert store.library_quota_snapshot("t1", "u1", clock.iso) == q1

    # Create a pending proposal (>3500 B), then test deduplicated >3500 B receipts on triggers.
    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", 200)
    seed_p = client.post(
        trig_url, headers=h(**K()), json={"trigger": "strategy_version_selected", "strategyVersion": "V5"},
    )
    assert seed_p.status_code == 200

    q_pre_dedup = store.library_quota_snapshot("t1", "u1", clock.iso)
    k_d1 = idem()
    d1 = client.post(trig_url, headers=h(**{"Idempotency-Key": k_d1}), json=inline_body)
    assert d1.status_code == 200
    q_d1 = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert q_d1["dailyMutations"] == q_pre_dedup["dailyMutations"] + 1
    assert q_d1["dailyPayloadWrites"] == q_pre_dedup["dailyPayloadWrites"] + 1

    # Second distinct key produces identical >3500 B payload (deduplicated: writes_new_payload=False) -> +1 dailyMutations, +0 dailyPayloadWrites.
    k_d2 = idem()
    d2 = client.post(trig_url, headers=h(**{"Idempotency-Key": k_d2}), json=inline_body)
    assert d2.status_code == 200 and "Idempotency-Replayed" not in d2.headers
    q_d2 = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert q_d2["dailyMutations"] == q_d1["dailyMutations"] + 1
    assert q_d2["dailyPayloadWrites"] == q_d1["dailyPayloadWrites"]

    def _usage(s):
        return {k: s[k] for k in ("dailyMutations", "dailyPayloadWrites", "retainedPayloadBytes", "tenantRetainedBytes")}

    # At exact cap == q_d2["dailyMutations"], another deduplicated receipt is refused 429 & rolled back.
    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", q_d2["dailyMutations"])
    snap_d2 = _pg_state_snapshot(schema)
    d3_refused = client.post(trig_url, headers=h(**K()), json=inline_body)
    assert d3_refused.status_code == 429 and d3_refused.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    assert _pg_state_snapshot(schema) == snap_d2

    d2_rep = client.post(trig_url, headers=h(**{"Idempotency-Key": k_d2}), json=inline_body)
    assert d2_rep.status_code == 200 and d2_rep.headers["Idempotency-Replayed"] == "true"
    assert _usage(store.library_quota_snapshot("t1", "u1", clock.iso)) == _usage(q_d2)

    # Library POST /assets (inline) and POST /installations/apply do not double-charge dailyMutations.
    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", 200)
    q_lib0 = store.library_quota_snapshot("t1", "u1", clock.iso)
    a_r = client.post(f"{A}/assets", headers=h(**K()),
                      json={"assetKind": "widget", "title": "no-dbl", "payload": sample_widget(ws["workspace"])})
    assert a_r.status_code == 201
    q_lib1 = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert q_lib1["dailyMutations"] == q_lib0["dailyMutations"] + 1

    rel = publish(client, a_r.json()["data"]["asset"], a_r.headers["etag"], "tenant_published").json()["data"]["release"]
    pv = install(client, rel["releaseId"], ws).json()["data"]
    q_lib2 = store.library_quota_snapshot("t1", "u1", clock.iso)
    ins = apply(client, pv["previewId"], ws["etag"], key=idem())
    assert ins.status_code == 200
    assert store.library_quota_snapshot("t1", "u1", clock.iso)["dailyMutations"] == q_lib2["dailyMutations"] + 1


def test_pg16_legacy_cas_without_snapshot_and_missing_refs_fail_closed():
    """Real PG16: legacy CAS receipt without workspaceSnapshot and missing snapshot refs return 409 fail-closed."""
    import psycopg
    from .library_models import request_sha256

    schema = _schema()
    clock = Clock("2026-06-22T10:00:00Z")
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, clock)
    ws = make_workspace(client, strategy="strat-leg-cas")
    wid = ws["workspace"]["id"]

    # Advance v1 -> v2 -> v3
    k_v2 = idem()
    lay_v2_body = _layout_body(ws["workspace"], x=1)
    r_v2 = client.patch(f"{WS_URL}/{wid}/layout",
                        headers=h(**{"Idempotency-Key": k_v2, "If-Match": ws["etag"]}), json=lay_v2_body)
    assert r_v2.status_code == 200 and r_v2.json()["data"]["dashboardVersion"] == 2
    v2_etag = r_v2.headers["etag"]
    v2_ws = r_v2.json()["data"]

    r_v3 = client.patch(f"{WS_URL}/{wid}/layout",
                        headers=h(**{"Idempotency-Key": idem(), "If-Match": v2_etag}),
                        json=_layout_body(v2_ws, x=2))
    assert r_v3.status_code == 200 and r_v3.json()["data"]["dashboardVersion"] == 3

    # Seed pre-da74b4ad1 layout v2 receipt with workspaceId/versionId/dashboardVersion/etag ONLY (no workspaceSnapshot).
    rsha_v2 = request_sha256(
        method="PATCH", path=f"{WS_URL}/{wid}/layout", if_match=ws["etag"], body=lay_v2_body,
    )
    with psycopg.connect(_dsn()) as conn:
        library_pg.save_receipt(
            conn, schema, "t1", "u1",
            library_pg.IdempotencyContext("update_workspace_layout", wid, k_v2, rsha_v2),
            status=200, etag=v2_etag,
            body={"workspaceId": wid, "versionId": f"trdv_{wid}_v2", "dashboardVersion": 2, "etag": v2_etag},
            now=clock.iso,
        )
    snap_before = _pg_state_snapshot(schema)
    retry_v2 = client.patch(f"{WS_URL}/{wid}/layout",
                            headers=h(**{"Idempotency-Key": k_v2, "If-Match": ws["etag"]}), json=lay_v2_body)
    assert retry_v2.status_code == 409
    assert retry_v2.json()["detail"]["reason"] == "library_replay_snapshot_missing"
    assert "Idempotency-Replayed" not in retry_v2.headers
    assert _pg_state_snapshot(schema) == snap_before

    # Missing version ref (workspaceSnapshot present, versionSnapshot absent, versionId missing) -> 409
    k_miss_ver = idem()
    with psycopg.connect(_dsn()) as conn:
        library_pg.save_receipt(
            conn, schema, "t1", "u1",
            library_pg.IdempotencyContext("update_workspace_layout", wid, k_miss_ver, rsha_v2),
            status=200, etag=v2_etag,
            body={"workspaceId": wid, "versionId": f"trdv_{wid}_missing", "dashboardVersion": 2,
                  "etag": v2_etag, "workspaceSnapshot": v2_ws},
            now=clock.iso,
        )
    miss_ver = client.patch(f"{WS_URL}/{wid}/layout",
                            headers=h(**{"Idempotency-Key": k_miss_ver, "If-Match": ws["etag"]}), json=lay_v2_body)
    assert miss_ver.status_code == 409 and miss_ver.json()["detail"]["reason"] == "library_replay_snapshot_missing"

    # Missing rollback target ref -> 409
    k_miss_rb = idem()
    rb_url = f"{WS_URL}/{wid}/versions/trdv_{wid}_v1/rollback"
    rsha_rb = request_sha256(method="POST", path=rb_url, if_match=v2_etag, body={"reason": "undo"})
    v2_ver = store.get_workspace_version_record(wid, f"trdv_{wid}_v2", tenant_id="t1", user_id="u1")
    with psycopg.connect(_dsn()) as conn:
        library_pg.save_receipt(
            conn, schema, "t1", "u1",
            library_pg.IdempotencyContext("rollback_workspace_version", wid, k_miss_rb, rsha_rb),
            status=200, etag=v2_etag,
            body={"workspaceId": wid, "versionId": f"trdv_{wid}_v2", "dashboardVersion": 2, "etag": v2_etag,
                  "workspaceSnapshot": v2_ws, "versionSnapshot": v2_ver, "rollbackOfVersionId": f"trdv_{wid}_missing"},
            now=clock.iso,
        )
    miss_rb = client.post(rb_url, headers=h(**{"Idempotency-Key": k_miss_rb, "If-Match": v2_etag}),
                          json={"reason": "undo"})
    assert miss_rb.status_code == 409 and miss_rb.json()["detail"]["reason"] == "library_replay_snapshot_missing"

    # Missing widget revision proposal ref -> 409
    k_miss_wrp = idem()
    wrp_url = "/bff/agora/trading-room/widget-revision-proposals/wrp_missing/accept"
    rsha_wrp = request_sha256(method="POST", path=wrp_url, if_match=v2_etag, body={"acceptanceAction": "apply"})
    with psycopg.connect(_dsn()) as conn:
        library_pg.save_receipt(
            conn, schema, "t1", "u1",
            library_pg.IdempotencyContext("accept_widget_revision_proposal", "wrp_missing", k_miss_wrp, rsha_wrp),
            status=200, etag=v2_etag,
            body={"workspaceId": wid, "versionId": f"trdv_{wid}_v2", "dashboardVersion": 2, "etag": v2_etag,
                  "workspaceSnapshot": v2_ws, "versionSnapshot": v2_ver, "proposalId": "wrp_missing"},
            now=clock.iso,
        )
    miss_wrp = client.post(wrp_url, headers=h(**{"Idempotency-Key": k_miss_wrp, "If-Match": v2_etag}),
                           json={"acceptanceAction": "apply"})
    assert miss_wrp.status_code == 409 and miss_wrp.json()["detail"]["reason"] == "library_replay_snapshot_missing"


def test_pg16_sse_revision_proposed_deferred_until_commit(monkeypatch):
    """Real PG16: trading_room.workspace.revision_proposed is not emitted on 429 refusal, fault, or replay; 1 on commit."""
    from .service import _tr_buffer, _tr_scope_key

    schema = _schema()
    clock = Clock("2026-06-22T10:00:00Z")
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, clock)
    ws = make_workspace(client, strategy="strat-sse-defer")
    wid = ws["workspace"]["id"]
    scope_key = _tr_scope_key({"tenant_id": "t1", "user_id": "u1"})
    trig_url = f"{WS_URL}/{wid}/revision-proposals/triggers"
    trig_body = {"trigger": "strategy_version_selected", "strategyVersion": "V6"}
    k_trig = idem()

    def _new_events(seen_ids):
        return [ev for eid, ev in _tr_buffer(scope_key) if eid not in seen_ids]

    # 1) Quota refusal (429) -> unchanged PG state and 0 SSE events
    quota_now = store.library_quota_snapshot("t1", "u1", clock.iso)
    snap_before = _pg_state_snapshot(schema)
    seen_refusal = {eid for eid, _ in _tr_buffer(scope_key)}
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", quota_now["dailyPayloadWrites"])
    r_429 = client.post(trig_url, headers=h(**{"Idempotency-Key": k_trig}), json=trig_body)
    assert r_429.status_code == 429 and r_429.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    assert _pg_state_snapshot(schema) == snap_before
    assert _new_events(seen_refusal) == []
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", 20)

    # 2) Injected TX fault before commit -> unchanged PG state and 0 SSE events
    seen_fault = {eid for eid, _ in _tr_buffer(scope_key)}
    real_rec = store.record_idempotency_receipt

    def boom(*_a, **_k):
        raise RuntimeError("injected_sse_fault")

    monkeypatch.setattr(store, "record_idempotency_receipt", boom)
    with pytest.raises(RuntimeError, match="injected_sse_fault"):
        client.post(trig_url, headers=h(**{"Idempotency-Key": k_trig}), json=trig_body)
    monkeypatch.setattr(store, "record_idempotency_receipt", real_rec)
    assert _pg_state_snapshot(schema) == snap_before
    assert _new_events(seen_fault) == []

    # 3) Successful commit with same key -> 200 and exactly 1 SSE event
    seen_ok = {eid for eid, _ in _tr_buffer(scope_key)}
    r_ok = client.post(trig_url, headers=h(**{"Idempotency-Key": k_trig}), json=trig_body)
    assert r_ok.status_code == 200 and "Idempotency-Replayed" not in r_ok.headers
    ev_ok = _new_events(seen_ok)
    assert len(ev_ok) == 1
    assert ev_ok[0]["type"] == "trading_room.workspace.revision_proposed"
    assert ev_ok[0]["data"]["proposal_id"] == r_ok.json()["data"]["proposal"]["proposalId"]

    # 4) Replay -> 200 Idempotency-Replayed and 0 extra SSE events
    seen_rep = {eid for eid, _ in _tr_buffer(scope_key)}
    r_rep = client.post(trig_url, headers=h(**{"Idempotency-Key": k_trig}), json=trig_body)
    assert r_rep.status_code == 200 and r_rep.headers["Idempotency-Replayed"] == "true"
    assert r_rep.json() == r_ok.json()
    assert _new_events(seen_rep) == []


def test_pg16_large_widget_rollback_and_widget_revision_accept_dedup_replay_and_genuine_oversize():
    """Real PG16: 60 KiB widget rollback & widget revision accept stay <= 256 KiB via dedup; genuine oversize -> 413."""
    from .library_models import json_bytes
    from .library_test_support import sample_widget

    assert B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES == 262_144
    schema = _schema()
    clock = Clock("2026-06-22T10:00:00Z")
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, clock)

    def _quota():
        s = store.library_quota_snapshot("t1", "u1", clock.iso)
        return {k: s[k] for k in ("dailyMutations", "dailyPayloadWrites", "retainedPayloadBytes")}

    # 1) Large (~61 KiB) widget installed into ws1 -> PATCH layout v3 -> rollback to v2 with Idempotency-Key
    ws1 = make_workspace(client, strategy="strat-big-rb")
    wid1 = ws1["workspace"]["id"]
    big_widget = sample_widget(ws1["workspace"])
    big_widget["purpose"] = "q" * 60_000
    assert json_bytes(big_widget) > 60_000
    asset1, e_asset1 = create_widget(client, ws1, title="big-60k-widget", payload=big_widget)
    r_rel1 = publish(client, asset1, e_asset1, "tenant_published", releaseVersion="1.0.0")
    assert r_rel1.status_code == 201, r_rel1.text
    rel1 = r_rel1.json()["data"]["release"]

    pv1 = install(client, rel1["releaseId"], ws1).json()["data"]
    ins1 = apply(client, pv1["previewId"], ws1["etag"], key=idem())
    assert ins1.status_code == 200, ins1.text
    v2_ws = ins1.json()["data"]["workspace"]
    v2_etag = ins1.headers["etag"]

    v3 = client.patch(f"{WS_URL}/{wid1}/layout",
                      headers=h(**{"Idempotency-Key": idem(), "If-Match": v2_etag}),
                      json=_layout_body(v2_ws, x=1))
    assert v3.status_code == 200 and v3.json()["data"]["dashboardVersion"] == 3
    v3_etag = v3.headers["etag"]

    q_pre_rb = _quota()
    k_rb = idem()
    rb_url = f"{WS_URL}/{wid1}/versions/trdv_{wid1}_v2/rollback"
    rb1 = client.post(rb_url, headers=h(**{"Idempotency-Key": k_rb, "If-Match": v3_etag}), json={"reason": "undo"})
    assert rb1.status_code == 200, rb1.text
    assert "Idempotency-Replayed" not in rb1.headers
    rb1_data = rb1.json()["data"]
    assert rb1_data["rollbackOfVersion"]["id"] == f"trdv_{wid1}_v2"
    assert rb1_data["workspace"]["views"] == rb1_data["version"]["views"] == rb1_data["rollbackOfVersion"]["views"]
    rb_row = _q(
        schema,
        "SELECT r.response_mode, p.payload_bytes FROM {s}.trading_room_idempotency r "
        "JOIN {s}.trading_room_idempotency_payloads p ON p.payload_sha256=r.replay_payload_sha256 "
        "WHERE r.idempotency_key=%s",
        (k_rb,),
    )[0]
    assert rb_row[0] == "immutable_refs" and rb_row[1] < 150_000 <= B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES
    q_post_rb = _quota()
    assert q_post_rb["dailyMutations"] == q_pre_rb["dailyMutations"] + 1
    assert q_post_rb["dailyPayloadWrites"] == q_pre_rb["dailyPayloadWrites"] + 1

    # Advance clock +5h, restart store on same PG schema, replay rollback -> exact match & 0 extra quota charge
    clock.iso = "2026-06-22T15:00:00Z"
    restarted_rb = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), clock)
    rb_rep = restarted_rb.post(rb_url, headers=h(**{"Idempotency-Key": k_rb, "If-Match": v3_etag}), json={"reason": "undo"})
    assert rb_rep.status_code == 200 and rb_rep.headers.get("Idempotency-Replayed") == "true"
    assert rb_rep.headers["etag"] == rb1.headers["etag"]
    assert rb_rep.json()["data"] == rb1_data
    assert rb_rep.json()["meta"]["snapshot_at"] == rb1.json()["meta"]["snapshot_at"]
    assert rb_rep.json()["meta"]["rollback_of_version_etag"] == rb1.json()["meta"]["rollback_of_version_etag"]
    assert _quota() == q_post_rb

    # 2) Separate workspace with same 61 KiB widget: title-only widget revision accept (apply & keep-copy)
    ws2 = make_workspace(client, strategy="strat-big-wrp")
    wid2 = ws2["workspace"]["id"]
    pv2 = install(client, rel1["releaseId"], ws2).json()["data"]
    ins2 = apply(client, pv2["previewId"], ws2["etag"], key=idem())
    assert ins2.status_code == 200, ins2.text
    ws2_v2 = ins2.json()["data"]["workspace"]
    ws2_v2_etag = ins2.headers["etag"]
    installed_wid_id = ins2.json()["data"]["installation"]["installedWidgetIds"][0]
    installed_widget = next(w for v in ws2_v2["views"] for w in v["widgets"] if w["id"] == installed_wid_id)

    wrp1 = client.post(
        f"{WS_URL}/{wid2}/widgets/{installed_wid_id}/revision-proposals",
        headers=h(**K()),
        json={
            "instruction": "rename big widget",
            "proposedSpec": {**installed_widget, "title": "big-60k-title-v2"},
            "rationale": "title clarity",
            "warnings": [],
            "dataAvailability": "full",
        },
    )
    assert wrp1.status_code == 201, wrp1.text
    wrp1_id = wrp1.json()["data"]["id"]

    q_pre_acc = _quota()
    k_acc1 = idem()
    acc1_url = f"/bff/agora/trading-room/widget-revision-proposals/{wrp1_id}/accept"
    acc1 = client.post(
        acc1_url,
        headers=h(**{"Idempotency-Key": k_acc1, "If-Match": ws2_v2_etag}),
        json={"acceptanceAction": "apply"},
    )
    assert acc1.status_code == 200, acc1.text
    assert "Idempotency-Replayed" not in acc1.headers
    acc1_data = acc1.json()["data"]
    assert acc1_data["proposal"]["status"] == "accepted"
    assert acc1_data["proposal"]["beforeSpec"]["title"] == installed_widget["title"]
    assert acc1_data["proposal"]["proposedSpec"]["title"] == "big-60k-title-v2"
    assert acc1_data["proposal"]["beforeSpec"]["purpose"] == "q" * 60_000
    assert acc1_data["proposal"]["proposedSpec"]["purpose"] == "q" * 60_000
    acc1_row = _q(
        schema,
        "SELECT r.response_mode, p.payload_bytes FROM {s}.trading_room_idempotency r "
        "JOIN {s}.trading_room_idempotency_payloads p ON p.payload_sha256=r.replay_payload_sha256 "
        "WHERE r.idempotency_key=%s",
        (k_acc1,),
    )[0]
    assert acc1_row[0] == "immutable_refs" and acc1_row[1] < 150_000 <= B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES
    q_post_acc = _quota()
    assert q_post_acc["dailyMutations"] == q_pre_acc["dailyMutations"] + 1
    assert q_post_acc["dailyPayloadWrites"] == q_pre_acc["dailyPayloadWrites"] + 1

    # Advance clock +5h, restart store on same PG schema, replay apply -> exact reconstruction & 0 extra quota
    clock.iso = "2026-06-22T20:00:00Z"
    restarted_acc = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), clock)
    acc1_rep = restarted_acc.post(
        acc1_url,
        headers=h(**{"Idempotency-Key": k_acc1, "If-Match": ws2_v2_etag}),
        json={"acceptanceAction": "apply"},
    )
    assert acc1_rep.status_code == 200 and acc1_rep.headers.get("Idempotency-Replayed") == "true"
    assert acc1_rep.headers["etag"] == acc1.headers["etag"]
    assert acc1_rep.json()["data"] == acc1_data
    assert acc1_rep.json()["meta"]["snapshot_at"] == acc1.json()["meta"]["snapshot_at"]
    assert acc1_rep.json()["meta"]["revision_proposal_etag"] == acc1.json()["meta"]["revision_proposal_etag"]
    assert _quota() == q_post_acc

    # Also verify keep_original_add_modified_copy dedup & replay on the same 61 KiB widget
    ws2_v3_etag = acc1.headers["etag"]
    cur_widget = next(w for v in acc1_data["workspace"]["views"] for w in v["widgets"] if w["id"] == installed_wid_id)
    wrp2 = client.post(
        f"{WS_URL}/{wid2}/widgets/{installed_wid_id}/revision-proposals",
        headers=h(**K()),
        json={
            "instruction": "copy with new title",
            "proposedSpec": {**cur_widget, "title": "big-60k-copy-v3"},
            "rationale": "keep original",
            "warnings": [],
            "dataAvailability": "full",
        },
    )
    assert wrp2.status_code == 201, wrp2.text
    wrp2_id = wrp2.json()["data"]["id"]
    k_acc2 = idem()
    acc2_url = f"/bff/agora/trading-room/widget-revision-proposals/{wrp2_id}/accept"
    acc2_body = {"acceptanceAction": "keep_original_add_modified_copy", "copyWidgetId": "big_copy_w"}
    acc2 = client.post(acc2_url, headers=h(**{"Idempotency-Key": k_acc2, "If-Match": ws2_v3_etag}), json=acc2_body)
    assert acc2.status_code == 200, acc2.text
    acc2_rep = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), clock).post(
        acc2_url, headers=h(**{"Idempotency-Key": k_acc2, "If-Match": ws2_v3_etag}), json=acc2_body,
    )
    assert acc2_rep.status_code == 200 and acc2_rep.headers.get("Idempotency-Replayed") == "true"
    assert acc2_rep.json()["data"] == acc2.json()["data"]

    # 3) Genuine oversize rollback (> 262,144 B even for a single workspaceSnapshot) -> 413 & unchanged PG DB
    ws3 = make_workspace(client, strategy="strat-genuine-413")
    wid3 = ws3["workspace"]["id"]
    cur_ws3 = ws3["workspace"]
    cur_etag3 = ws3["etag"]
    view3_id = cur_ws3["views"][0]["id"]
    tmpl = sample_widget(cur_ws3)
    for idx in range(5):
        w_spec = {**copy.deepcopy(tmpl), "id": f"oversize_w_{idx}", "purpose": "x" * 55_000}
        add_r = client.post(
            f"{WS_URL}/{wid3}/widgets",
            headers=h(**{"If-Match": cur_etag3}),
            json={"viewId": view3_id, "widgetSpec": w_spec},
        )
        assert add_r.status_code == 201, add_r.text
        cur_ws3 = add_r.json()["data"]
        cur_etag3 = add_r.headers["etag"]
    assert json_bytes(cur_ws3) > B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES
    prev_ver_id = f"trdv_{wid3}_v{cur_ws3['dashboardVersion']}"
    bump = client.patch(
        f"{WS_URL}/{wid3}/layout",
        headers=h(**{"If-Match": cur_etag3}),
        json=_layout_body(cur_ws3, x=2),
    )
    assert bump.status_code == 200
    bump_etag = bump.headers["etag"]
    snap_before_413 = _pg_state_snapshot(schema)
    over_rb = client.post(
        f"{WS_URL}/{wid3}/versions/{prev_ver_id}/rollback",
        headers=h(**{"Idempotency-Key": idem(), "If-Match": bump_etag}),
        json={"reason": "genuine oversize"},
    )
    assert over_rb.status_code == 413
    assert over_rb.json()["detail"]["reason"] == "idempotency_response_too_large"
    assert _pg_state_snapshot(schema) == snap_before_413


def test_pg16_legacy_rollback_recovers_provable_status_or_fails_closed():
    """Real PG16: legacy rollbackOfVersion recovers active/superseded provably or fails closed 409."""
    import psycopg
    from psycopg.types.json import Jsonb
    from .library_models import request_sha256

    schema = _schema()
    clock = Clock("2026-06-22T10:00:00Z")
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    client = make_app(store, clock)

    # 1) Exact Codex probe: create v1 -> rollback to current v1 -> first rollbackOfVersion.status == "active"
    ws1 = make_workspace(client, strategy="strat-leg-rb1")
    wid1 = ws1["workspace"]["id"]
    k_rb1 = idem()
    rb1_url = f"{WS_URL}/{wid1}/versions/trdv_{wid1}_v1/rollback"
    rb1_body = {"reason": "undo v1"}
    rb1 = client.post(rb1_url, headers=h(**{"Idempotency-Key": k_rb1, "If-Match": ws1["etag"]}), json=rb1_body)
    assert rb1.status_code == 200, rb1.text
    rb1_data = rb1.json()["data"]
    assert rb1_data["rollbackOfVersion"]["status"] == "active"
    assert rb1_data["version"]["dashboardVersion"] == 2

    # Rewrite stored receipt to base-format legacy receipt (lacking rollbackOfVersionSnapshot)
    rsha_rb1 = request_sha256(method="POST", path=rb1_url, if_match=ws1["etag"], body=rb1_body)
    with psycopg.connect(_dsn()) as conn:
        library_pg.save_receipt(
            conn, schema, "t1", "u1",
            library_pg.IdempotencyContext("rollback_workspace_version", wid1, k_rb1, rsha_rb1),
            status=200, etag=rb1.headers["etag"],
            body={
                "workspaceId": wid1,
                "versionId": rb1_data["version"]["id"],
                "dashboardVersion": 2,
                "etag": rb1.headers["etag"],
                "workspaceSnapshot": rb1_data["workspace"],
                "versionSnapshot": rb1_data["version"],
                "rollbackOfVersionId": f"trdv_{wid1}_v1",
            },
            now=clock.iso,
        )

    # Restart store 5h later on same PG schema and retry -> recovers status == "active", DB unchanged
    clock.iso = "2026-06-22T15:00:00Z"
    restarted = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), clock)
    snap1 = _pg_state_snapshot(schema)
    rep1 = restarted.post(rb1_url, headers=h(**{"Idempotency-Key": k_rb1, "If-Match": ws1["etag"]}), json=rb1_body)
    assert rep1.status_code == 200 and rep1.headers.get("Idempotency-Replayed") == "true"
    assert rep1.headers["etag"] == rb1.headers["etag"]
    assert rep1.json()["data"]["rollbackOfVersion"]["status"] == "active"
    assert rep1.json()["data"] == rb1_data
    assert rep1.json()["meta"]["rollback_of_version_etag"] == rb1.json()["meta"]["rollback_of_version_etag"]
    assert rep1.json()["meta"]["snapshot_at"] == rb1.json()["meta"]["snapshot_at"]
    assert _pg_state_snapshot(schema) == snap1

    # 2) Legacy rollback to already-superseded v1 (v1 -> PATCH v2 -> rollback to v1) -> recovers "superseded"
    ws2 = make_workspace(client, strategy="strat-leg-rb2")
    wid2 = ws2["workspace"]["id"]
    v2 = client.patch(f"{WS_URL}/{wid2}/layout",
                      headers=h(**{"Idempotency-Key": idem(), "If-Match": ws2["etag"]}),
                      json=_layout_body(ws2["workspace"], x=1))
    assert v2.status_code == 200
    k_rb2 = idem()
    rb2_url = f"{WS_URL}/{wid2}/versions/trdv_{wid2}_v1/rollback"
    rb2_body = {"reason": "undo to v1"}
    rb2 = client.post(rb2_url, headers=h(**{"Idempotency-Key": k_rb2, "If-Match": v2.headers["etag"]}), json=rb2_body)
    assert rb2.status_code == 200 and rb2.json()["data"]["rollbackOfVersion"]["status"] == "superseded"
    rb2_data = rb2.json()["data"]
    rsha_rb2 = request_sha256(method="POST", path=rb2_url, if_match=v2.headers["etag"], body=rb2_body)
    with psycopg.connect(_dsn()) as conn:
        library_pg.save_receipt(
            conn, schema, "t1", "u1",
            library_pg.IdempotencyContext("rollback_workspace_version", wid2, k_rb2, rsha_rb2),
            status=200, etag=rb2.headers["etag"],
            body={
                "workspaceId": wid2,
                "versionId": rb2_data["version"]["id"],
                "dashboardVersion": 3,
                "etag": rb2.headers["etag"],
                "workspaceSnapshot": rb2_data["workspace"],
                "versionSnapshot": rb2_data["version"],
                "rollbackOfVersionId": f"trdv_{wid2}_v1",
            },
            now=clock.iso,
        )
    clock.iso = "2026-06-22T20:00:00Z"
    snap2 = _pg_state_snapshot(schema)
    rep2 = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), clock).post(
        rb2_url, headers=h(**{"Idempotency-Key": k_rb2, "If-Match": v2.headers["etag"]}), json=rb2_body,
    )
    assert rep2.status_code == 200 and rep2.headers.get("Idempotency-Replayed") == "true"
    assert rep2.json()["data"]["rollbackOfVersion"]["status"] == "superseded"
    assert rep2.json()["data"] == rb2_data
    assert _pg_state_snapshot(schema) == snap2

    # 3) Unrecoverable legacy receipts fail closed 409 library_replay_snapshot_missing
    # (a) versionSnapshot lacks previousVersionId
    k_no_prev = idem()
    ver_no_prev = {**copy.deepcopy(rb1_data["version"]), "previousVersionId": None}
    with psycopg.connect(_dsn()) as conn:
        library_pg.save_receipt(
            conn, schema, "t1", "u1",
            library_pg.IdempotencyContext("rollback_workspace_version", wid1, k_no_prev, rsha_rb1),
            status=200, etag=rb1.headers["etag"],
            body={
                "workspaceId": wid1,
                "versionId": rb1_data["version"]["id"],
                "dashboardVersion": 2,
                "etag": rb1.headers["etag"],
                "workspaceSnapshot": rb1_data["workspace"],
                "versionSnapshot": ver_no_prev,
                "rollbackOfVersionId": f"trdv_{wid1}_v1",
            },
            now=clock.iso,
        )
    snap_a = _pg_state_snapshot(schema)
    r_no_prev = client.post(rb1_url, headers=h(**{"Idempotency-Key": k_no_prev, "If-Match": ws1["etag"]}), json=rb1_body)
    assert r_no_prev.status_code == 409
    assert r_no_prev.json()["detail"]["reason"] == "library_replay_snapshot_missing"
    assert "Idempotency-Replayed" not in r_no_prev.headers
    assert _pg_state_snapshot(schema) == snap_a

    # (b) Stored target version status in trading-room-v1 tampered to non-superseded -> 409 fail closed
    with psycopg.connect(_dsn()) as conn:
        row = conn.execute(
            f'SELECT payload FROM "{schema}".trading_room_store_state WHERE state_id=%s', ("trading-room-v1",)
        ).fetchone()
        payload = row[0] if isinstance(row[0], dict) else json.loads(row[0])
        payload["_workspace_versions"][wid1][0]["status"] = "corrupted"
        conn.execute(
            f'UPDATE "{schema}".trading_room_store_state SET payload=%s WHERE state_id=%s',
            (Jsonb(payload), "trading-room-v1"),
        )
    snap_b = _pg_state_snapshot(schema)
    r_tampered = client.post(rb1_url, headers=h(**{"Idempotency-Key": k_rb1, "If-Match": ws1["etag"]}), json=rb1_body)
    assert r_tampered.status_code == 409
    assert r_tampered.json()["detail"]["reason"] == "library_replay_snapshot_missing"
    assert _pg_state_snapshot(schema) == snap_b

    # (c) Legacy widget_revision receipt without proposalSnapshot where stored proposal status != accepted -> 409
    w0 = ws2["workspace"]["views"][0]["widgets"][0]
    wrp = client.post(
        f"{WS_URL}/{wid2}/widgets/{w0['id']}/revision-proposals",
        headers=h(**K()),
        json={
            "instruction": "rename",
            "proposedSpec": {**w0, "title": "legacy-check"},
            "rationale": "clarity",
            "warnings": [],
            "dataAvailability": "full",
        },
    )
    assert wrp.status_code == 201
    wrp_id = wrp.json()["data"]["id"]
    wrp_url = f"/bff/agora/trading-room/widget-revision-proposals/{wrp_id}/accept"
    k_wrp = idem()
    acc_wrp = client.post(
        wrp_url,
        headers=h(**{"Idempotency-Key": k_wrp, "If-Match": rb2.headers["etag"]}),
        json={"acceptanceAction": "apply"},
    )
    assert acc_wrp.status_code == 200
    acc_wrp_data = acc_wrp.json()["data"]
    rsha_wrp = request_sha256(method="POST", path=wrp_url, if_match=rb2.headers["etag"], body={"acceptanceAction": "apply"})
    with psycopg.connect(_dsn()) as conn:
        library_pg.save_receipt(
            conn, schema, "t1", "u1",
            library_pg.IdempotencyContext("accept_widget_revision_proposal", wrp_id, k_wrp, rsha_wrp),
            status=200, etag=acc_wrp.headers["etag"],
            body={
                "workspaceId": wid2,
                "versionId": acc_wrp_data["version"]["id"],
                "dashboardVersion": acc_wrp_data["workspace"]["dashboardVersion"],
                "etag": acc_wrp.headers["etag"],
                "workspaceSnapshot": acc_wrp_data["workspace"],
                "versionSnapshot": acc_wrp_data["version"],
                "proposalId": wrp_id,
                "appliedAction": "apply",
                "copiedWidgetId": None,
            },
            now=clock.iso,
        )
        row = conn.execute(
            f'SELECT payload FROM "{schema}".trading_room_store_state WHERE state_id=%s', ("trading-room-v1",)
        ).fetchone()
        payload = row[0] if isinstance(row[0], dict) else json.loads(row[0])
        payload["_widget_revision_proposals"][wrp_id]["proposal"]["status"] = "superseded"
        conn.execute(
            f'UPDATE "{schema}".trading_room_store_state SET payload=%s WHERE state_id=%s',
            (Jsonb(payload), "trading-room-v1"),
        )
    snap_c = _pg_state_snapshot(schema)
    r_wrp_fail = client.post(
        wrp_url,
        headers=h(**{"Idempotency-Key": k_wrp, "If-Match": rb2.headers["etag"]}),
        json={"acceptanceAction": "apply"},
    )
    assert r_wrp_fail.status_code == 409
    assert r_wrp_fail.json()["detail"]["reason"] == "library_replay_snapshot_missing"
    assert _pg_state_snapshot(schema) == snap_c


def test_pg16_decision_and_shadow_handoff_preserve_owner_boundary_and_retry_under_exhausted_library_quota(
    monkeypatch,
):
    from .test_trading_room import _make_event

    schema = _schema()
    store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
    store.upsert_decision_event(_make_event(event_id="evt-dec-001"))
    store.upsert_decision_event(_make_event(event_id="evt-001"))
    store.upsert_intent(_make_intent("int-shadow"))
    store.upsert_intent(_make_intent("int-wd"))
    client = _client(store)

    # Seed 1 Workspace proposal so PG library_quota_usage has daily_mutations_count = 1.
    seed_prop = client.post(
        "/bff/agora/strategies/strat-pg-seed/trading-room/proposals",
        headers=_write_headers("k-pg-seed-prop"),
        json={"strategyVersion": "V4"},
    )
    assert seed_prop.status_code == 201, seed_prop.text
    assert _q(
        schema,
        "SELECT daily_mutations_count FROM {s}.library_quota_usage WHERE tenant_id=%s AND user_id=%s",
        ("tenant-001", "user-001"),
    ) == [(1,)]

    # Probe 1 (PG16): daily mutations 1/1 -> Workspace proposal refuses 429, decision reject succeeds 201,
    # lock goes 404 -> 200, receipt persists, and restoring cap + retrying identical key replays 201 (no 409).
    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", 1)
    ws_refused = client.post(
        "/bff/agora/strategies/strat-pg-neg/trading-room/proposals",
        headers=_write_headers("k-pg-ws-neg-daily"),
        json={"strategyVersion": "V4"},
    )
    assert ws_refused.status_code == 429
    assert ws_refused.json()["detail"]["reason"] == "library_daily_quota_exceeded"

    lock_url = "/bff/agora/trading-room/decision-events/evt-dec-001/decision-lock"
    assert client.get(lock_url, headers=_write_headers("k-pg-lock-before")).status_code == 404

    dec_url = "/bff/agora/trading-room/decision-events/evt-dec-001/decisions"
    dec_body = {"decision": "reject", "rationale": "pg16 reject under exhausted lib quota"}
    dec1 = client.post(dec_url, headers=_write_headers("k-pg-dec-reject"), json=dec_body)
    assert dec1.status_code == 201, dec1.text
    assert client.get(lock_url, headers=_write_headers("k-pg-lock-after")).json()["data"]["human_decision_id"] == (
        dec1.json()["data"]["human_decision_id"]
    )
    assert store.get_decision_event("evt-dec-001")["state"] == "decided"
    assert _q(
        schema,
        "SELECT count(*) FROM {s}.trading_room_idempotency WHERE operation_id=%s AND resource_scope_id=%s",
        ("trading_room.decision.record", "evt-dec-001"),
    ) == [(1,)]
    assert _q(
        schema,
        "SELECT daily_mutations_count FROM {s}.library_quota_usage WHERE tenant_id=%s AND user_id=%s",
        ("tenant-001", "user-001"),
    ) == [(1,)]

    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", 200)
    dec2 = client.post(dec_url, headers=_write_headers("k-pg-dec-reject"), json=dec_body)
    assert dec2.status_code == 201, dec2.text
    assert dec2.json()["data"] == dec1.json()["data"]
    assert _q(
        schema,
        "SELECT count(*) FROM {s}.trading_room_idempotency WHERE operation_id=%s AND resource_scope_id=%s",
        ("trading_room.decision.record", "evt-dec-001"),
    ) == [(1,)]

    # Probe 2 (PG16): user retained bytes cap = 1 -> Workspace proposal refuses 429, shadow handoff succeeds 202
    # with evt-001, receipt persists, and restoring cap + retrying identical key replays 202 (no duplicate lock).
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 1)
    ws_bytes_refused = client.post(
        "/bff/agora/strategies/strat-pg-neg2/trading-room/proposals",
        headers=_write_headers("k-pg-ws-neg-bytes"),
        json={"strategyVersion": "V4"},
    )
    assert ws_bytes_refused.status_code == 429
    assert ws_bytes_refused.json()["detail"]["reason"] == "library_quota_reached"

    handoff_url = "/bff/agora/trading-intents/int-shadow/handoffs"
    handoff_body = _make_handoff(
        intent_id="int-shadow",
        handoff_id="hof-shadow",
        requested_stage="shadow",
        handoff_type="shadow_start",
    )
    sh1 = client.post(handoff_url, headers=_write_headers("k-pg-shadow-1"), json=handoff_body)
    assert sh1.status_code == 202, sh1.text
    assert sh1.json()["data"]["decision_event_id"] == "evt-001"
    assert store.get_intent_state("int-shadow") == "converted"
    assert client.get(
        "/bff/agora/trading-room/decision-events/evt-001/decision-lock",
        headers=_write_headers("k-pg-read-evt1"),
    ).json()["data"]["human_decision_id"] == sh1.json()["data"]["human_decision_id"]
    assert client.get(
        "/bff/agora/trading-room/decision-events/evt-001:shadow:int-shadow/decision-lock",
        headers=_write_headers("k-pg-read-dup"),
    ).status_code == 404
    assert _q(
        schema,
        "SELECT count(*) FROM {s}.trading_room_idempotency WHERE operation_id=%s AND resource_scope_id=%s",
        ("trading_room.intent.handoff", "int-shadow"),
    ) == [(1,)]

    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)
    sh2 = client.post(handoff_url, headers=_write_headers("k-pg-shadow-1"), json=handoff_body)
    assert sh2.status_code == 202, sh2.text
    assert sh2.json()["data"] == sh1.json()["data"]
    assert client.get(
        "/bff/agora/trading-room/decision-events/evt-001:shadow:int-shadow/decision-lock",
        headers=_write_headers("k-pg-read-dup-after"),
    ).status_code == 404
    assert _q(
        schema,
        "SELECT count(*) FROM {s}.trading_room_idempotency WHERE operation_id=%s AND resource_scope_id=%s",
        ("trading_room.intent.handoff", "int-shadow"),
    ) == [(1,)]

    # Withdraw also succeeds & replays under both exhausted Library caps.
    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", 1)
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 1)
    wd1 = client.post("/bff/agora/trading-intents/int-wd/withdraw", headers=_write_headers("k-pg-wd-1"))
    assert wd1.status_code == 200, wd1.text
    wd2 = client.post("/bff/agora/trading-intents/int-wd/withdraw", headers=_write_headers("k-pg-wd-1"))
    assert wd2.status_code == 200, wd2.text
    assert wd2.json()["data"] == wd1.json()["data"]


# ---------------------------------------------------------------------------
# AGORA-VIZ-R2-LIB-SEARCH-RESTORE-BE-20261212:
# 260k-row selective GIN search plans, ACL/multilingual/cursor parity,
# upgrade backfill compatibility, and isolated pg_dump -> pg_restore verification
# ---------------------------------------------------------------------------


def _pg_dump_and_restore(source_dsn: str, schema: str, restore_db: str, dump_path) -> tuple[int, str]:
    import hashlib
    import shutil
    import subprocess
    import urllib.parse
    from scripts.disposable_container import label_args

    parsed = urllib.parse.urlparse(source_dsn)
    host = parsed.hostname or "127.0.0.1"
    port = str(parsed.port or 5432)
    user = parsed.username or "postgres"
    db_name = parsed.path.lstrip("/") or "postgres"
    password = parsed.password or ""

    if shutil.which("pg_dump") and shutil.which("pg_restore"):
        env = {**os.environ, "PGPASSWORD": password} if password else dict(os.environ)
        subprocess.run(
            ["pg_dump", "-h", host, "-p", port, "-U", user, "-d", db_name, "-n", schema, "-Fc", "-f", str(dump_path)],
            env=env, capture_output=True, check=True,
        )
        subprocess.run(
            ["pg_restore", "-h", host, "-p", port, "-U", user, "-d", restore_db, "--clean", "--if-exists", "--no-owner", str(dump_path)],
            env=env, capture_output=True, check=True,
        )
    else:
        dump_res = subprocess.run(
            [
                "docker", "run", "--rm", "--network", "host", *label_args("agora-pg-dump", 1),
                "-e", f"PGPASSWORD={password}", "postgres:16-alpine",
                "pg_dump", "-h", host, "-p", port, "-U", user, "-d", db_name, "-n", schema, "-Fc",
            ],
            capture_output=True, check=True,
        )
        dump_path.write_bytes(dump_res.stdout)
        subprocess.run(
            [
                "docker", "run", "--rm", "-i", "--network", "host", *label_args("agora-pg-restore", 1),
                "-e", f"PGPASSWORD={password}", "postgres:16-alpine",
                "pg_restore", "-h", host, "-p", port, "-U", user, "-d", restore_db, "--clean", "--if-exists", "--no-owner",
            ],
            input=dump_path.read_bytes(), capture_output=True, check=True,
        )

    raw = dump_path.read_bytes()
    assert len(raw) > 0
    return len(raw), hashlib.sha256(raw).hexdigest()


def test_pg16_selective_260k_search_uses_gin_for_count_and_page_and_preserves_substring_semantics():
    """Reproduce 260,000 thin rows / 52 selective matches on PG16: GIN idx_lib_search_tsv for count + page."""
    import psycopg

    schema = _schema()
    try:
        store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
        with psycopg.connect(_dsn()) as conn:
            conn.execute(f"""
                WITH src AS (
                    SELECT
                        g,
                        CASE
                            WHEN g <= 40 THEN 'rareneedle momentum alpha widget ' || g
                            WHEN g <= 52 THEN 'rareneedle 台積電均線策略 btc-usd_v2.1 widget ' || g
                            WHEN g > 250000 AND g <= 250020 THEN 'rareneedle foreign tenant decoy ' || g
                            ELSE 'common desk panel monitor widget ' || g
                        END AS stext
                    FROM generate_series(1, 260000) AS g
                )
                INSERT INTO "{schema}"."library_search_index" (
                    search_row_id, tenant_id, entry_kind, owner_scope_user_id, asset_id, release_id,
                    visibility, asset_kind, renderer_modes, required_data_sources, publisher_user_id,
                    categories, tags, compatibility_status, search_vector, projection_json, updated_at, extra
                )
                SELECT
                    'rel:librel_' || lpad(g::text, 12, '0'),
                    CASE WHEN g <= 250000 THEN 't1' ELSE 't2' END,
                    'shared_release',
                    NULL,
                    'libast_' || lpad(g::text, 12, '0'),
                    'librel_' || lpad(g::text, 12, '0'),
                    'tenant_published',
                    'widget',
                    ARRAY['builtin']::text[],
                    ARRAY['agora.strategy.summary']::text[],
                    'u_pub_' || (g % 50),
                    ARRAY['quant']::text[],
                    ARRAY['general']::text[],
                    'compatible',
                    {library_pg._search_vector_sql_expr("stext")},
                    jsonb_build_object(
                        'assetId', 'libast_' || lpad(g::text, 12, '0'),
                        'releaseId', 'librel_' || lpad(g::text, 12, '0'),
                        'title', CASE WHEN g <= 52 THEN 'rareneedle ' || g ELSE 'panel ' || g END,
                        'assetKind', 'widget',
                        'visibility', 'tenant_published'
                    ),
                    TIMESTAMP WITH TIME ZONE '2026-06-01 00:00:00+00' + (g || ' seconds')::interval,
                    jsonb_build_object('search_text', stext)
                FROM src
            """)
            conn.commit()
            conn.execute(f'ANALYZE "{schema}"."library_search_index"')
            conn.commit()

            # Verify normal planner settings (never forced via enable_seqscan=off)
            assert conn.execute("SHOW enable_seqscan").fetchone()[0] == "on"
            assert conn.execute("SHOW enable_bitmapscan").fetchone()[0] == "on"
            assert conn.execute("SHOW enable_indexscan").fetchone()[0] == "on"

            repo = PostgresLibraryRepository(schema, connect=lambda: psycopg.connect(_dsn()))
            scope = AuthenticatedScope(tenant_id="t1", user_id="u2")
            for q_text, expected_count in (
                ("rareneedle", 52),
                ("eedle", 52),
                ("均線", 12),
                ("usd_v2", 12),
                ("eedle momen", 40),
            ):
                where, params = repo._where(scope, LibrarySearchQuery(scope="all", q=q_text, limit=20))
                tbl = repo._t("library_search_index")
                count_sql = f"SELECT count(*) FROM {tbl} s WHERE {where}"
                page_sql = (
                    "SELECT s.projection_json, to_char(s.updated_at AT TIME ZONE 'UTC', "
                    "'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"'), s.search_row_id "
                    f"FROM {tbl} s WHERE {where} ORDER BY s.updated_at DESC, s.search_row_id DESC LIMIT %(lim)s"
                )
                count_plan = "\n".join(r[0] for r in conn.execute("EXPLAIN (ANALYZE, BUFFERS) " + count_sql, params).fetchall())
                page_plan = "\n".join(
                    r[0] for r in conn.execute("EXPLAIN (ANALYZE, BUFFERS) " + page_sql, {**params, "lim": 21}).fetchall()
                )
                assert "idx_lib_search_tsv" in count_plan, count_plan
                assert "idx_lib_search_tsv" in page_plan, page_plan
                assert "Rows Removed by Filter: 249" not in count_plan, count_plan
                assert "Rows Removed by Filter: 249" not in page_plan, page_plan
                assert conn.execute(count_sql, params).fetchone()[0] == expected_count

            # Walk all 52 selective matches across 3 pages with cursor continuity (t2 decoys excluded)
            seen, cursor, pages = [], None, 0
            while True:
                res = repo.search(scope, LibrarySearchQuery(scope="all", q="rareneedle", limit=20, cursor=cursor))
                assert res.total == 52
                seen.extend(item["assetId"] for item in res.items)
                pages += 1
                cursor = res.next_cursor
                if not cursor:
                    break
            assert pages == 3
            assert len(seen) == 52 and len(set(seen)) == 52
            assert all(int(aid.split("_")[1]) <= 52 for aid in seen)
    finally:
        with psycopg.connect(_dsn()) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_pg16_search_acl_revoked_grants_partial_multilingual_and_cursor_parity():
    """Verify PG vs Memory parity across tenants, role/group/user grants, revocations, multilingual/punctuation, and tie cursors."""
    schema = _schema()
    try:
        clock = Clock("2026-06-22T10:00:00Z")
        store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
        client = make_app(store, clock)
        ws_t1_u1 = make_workspace(client, "u1", "t1", strategy="s-t1-u1")
        ws_t1_u2 = make_workspace(client, "u2", "t1", strategy="s-t1-u2")
        ws_t2_u9 = make_workspace(client, "u9", "t2", strategy="s-t2-u9")

        # Private asset for u1 (invisible to u2)
        a_priv, _ = create_widget(client, ws_t1_u1, user="u1", tenant="t1", title="Needle Secret Private")
        # Shared release with user grant to u2 (later revoked) + role grant to analyst + group grant to desk_alpha
        a_sh, e_sh = create_widget(client, ws_t1_u1, user="u1", tenant="t1", title="Needle Shared Alpha", tags=["btc-usd_v2.1"])
        rel_sh = publish(client, a_sh, e_sh, "shared").json()["data"]["release"]
        e_sh = client.get(f"{A}/assets/{a_sh['assetId']}", headers=h("u1", "t1")).headers["etag"]
        g_user = client.put(
            f"{A}/assets/{a_sh['assetId']}/grants",
            headers=h("u1", "t1", **{**K(), "If-Match": e_sh}),
            json={"principalType": "user", "principalId": "u2", "permission": "view"},
        ).json()["data"]["grant"]
        e_sh = client.get(f"{A}/assets/{a_sh['assetId']}", headers=h("u1", "t1")).headers["etag"]
        client.put(
            f"{A}/assets/{a_sh['assetId']}/grants",
            headers=h("u1", "t1", **{**K(), "If-Match": e_sh}),
            json={"principalType": "role", "principalId": "analyst", "permission": "view"},
        )
        e_sh = client.get(f"{A}/assets/{a_sh['assetId']}", headers=h("u1", "t1")).headers["etag"]
        client.put(
            f"{A}/assets/{a_sh['assetId']}/grants",
            headers=h("u1", "t1", **{**K(), "If-Match": e_sh}),
            json={"principalType": "group", "principalId": "desk_alpha", "permission": "view"},
        )
        # u2 bookmarks shared asset in collection
        assert client.post(
            f"{A}/collections",
            headers=h("u2", "t1", **K()),
            json={"assetId": a_sh["assetId"], "releaseId": rel_sh["releaseId"]},
        ).status_code == 201

        # Multilingual + punctuation tenant_published assets at same timestamp (tests tie cursor continuity)
        a_cjk, e_cjk = create_widget(client, ws_t1_u1, user="u1", tenant="t1", title="台積電均線策略 Needle", tags=["a'b\\c:*&"])
        publish(client, a_cjk, e_cjk, "tenant_published")
        a_acc, e_acc = create_widget(client, ws_t1_u2, user="u2", tenant="t1", title="Café Naïve Résumé 日本語テスト")
        publish(client, a_acc, e_acc, "tenant_published", user="u2")
        # Foreign tenant decoy
        create_widget(client, ws_t2_u9, user="u9", tenant="t2", title="Needle Foreign 台積電均線策略")

        def build_twin():
            mem = TradingRoomStore()
            with store._connect() as conn:
                for attr, tbl in library_pg._BACKFILL_TABLE_MAP:
                    spec = library_pg.TABLE_SPECS[tbl]
                    recs = conn.execute(f'SELECT {spec.select_list()} FROM "{schema}"."{tbl}"').fetchall()
                    bucket = {}
                    for rec in recs:
                        row = library_pg.row_from_record(spec, rec)
                        key = row[spec.pk[0]]
                        if spec.key_outside_row:
                            del row[spec.pk[0]]
                        bucket[key] = row
                    setattr(mem, attr, bucket)
            return MemoryLibraryRepository(mem)

        repo = PostgresLibraryRepository(schema, connect=store._connect)

        def walk_ids(r, sc, **kw):
            out, cursor = [], None
            while True:
                p = r.search(sc, LibrarySearchQuery(limit=2, cursor=cursor, **kw))
                out.extend(i["assetId"] for i in p.items)
                if not p.next_cursor:
                    return out, p.total
                cursor = p.next_cursor

        def assert_parity(sc, **kw):
            twin = build_twin()
            pg_res = walk_ids(repo, sc, **kw)
            mem_res = walk_ids(twin, sc, **kw)
            assert pg_res == mem_res, f"Mismatch for {sc} {kw}: PG={pg_res} MEM={mem_res}"
            return pg_res

        sc_u2 = AuthenticatedScope(tenant_id="t1", user_id="u2")
        sc_role = AuthenticatedScope(tenant_id="t1", user_id="u3", roles=("analyst",))
        sc_group = AuthenticatedScope(tenant_id="t1", user_id="u4", groups=("desk_alpha",))
        sc_t2 = AuthenticatedScope(tenant_id="t2", user_id="u9")

        assert assert_parity(sc_u2, scope="all", q="eedle")[1] == 2  # a_sh + a_cjk (never a_priv or t2)
        assert assert_parity(sc_u2, scope="shared", q="usd_v2")[1] == 1
        assert assert_parity(sc_u2, scope="tenant", q="均線")[1] == 1
        assert assert_parity(sc_u2, scope="tenant", q="a'b\\c:*&")[1] == 1
        assert assert_parity(sc_u2, scope="tenant", q="naïv 日本語")[1] == 1
        assert assert_parity(sc_u2, scope="collection", q="eedle")[1] == 1
        assert assert_parity(sc_u2, scope="mine", q="café")[1] == 2  # private_asset + published shared_release
        assert assert_parity(sc_u2, scope="all")[1] == 4  # u2 private/drafts (a_acc priv + rel) + a_sh + a_cjk
        assert assert_parity(sc_role, scope="shared", q="eedle")[1] == 1
        assert assert_parity(sc_group, scope="shared", q="eedle")[1] == 1
        assert assert_parity(sc_t2, scope="all", q="均線")[1] == 1

        # Revoke u2's direct grant -> u2 loses shared + collection visibility immediately; role/group users keep access
        assert client.delete(f"{A}/assets/{a_sh['assetId']}/grants/{g_user['grantId']}", headers=h("u1", "t1", **K())).status_code == 200
        assert assert_parity(sc_u2, scope="shared", q="eedle")[1] == 0
        assert assert_parity(sc_u2, scope="collection", q="eedle")[1] == 0
        assert assert_parity(sc_u2, scope="all", q="eedle")[1] == 1  # only a_cjk remains
        assert assert_parity(sc_role, scope="shared", q="eedle")[1] == 1
        assert assert_parity(sc_group, scope="shared", q="eedle")[1] == 1
        # Negative control: invalid cursor fails 422 over HTTP
        bad_cur = client.get(f"{A}/search", headers=h("u2", "t1"), params={"cursor": "bad-cursor"})
        assert bad_cur.status_code == 422
    finally:
        import psycopg
        with psycopg.connect(_dsn()) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_pg16_search_vector_upgrade_compatibility_without_rewriting_001():
    """Pre-upgrade rows lacking ^ng1 backfill idempotently on boot without altering 001_agora_library_and_idempotency.sql."""
    import psycopg

    schema = _schema()
    try:
        store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
        client = make_app(store, Clock())
        ws = make_workspace(client)
        a1, e1 = create_widget(client, ws, title="RareNeedle 台積電均線策略", tags=["btc-usd_v2.1"])
        publish(client, a1, e1, "tenant_published")

        expected_001 = library_pg.migration_digest(library_pg.migration_files()[0])
        ledger_001 = _q(schema, "SELECT sha256 FROM {s}.trading_room_schema_migrations WHERE version='001_agora_library_and_idempotency.sql'")[0][0].strip()
        assert ledger_001 == expected_001

        # Drop trigger before simulating pre-upgrade legacy search_vector (otherwise trigger re-enriches immediately)
        with psycopg.connect(_dsn()) as conn:
            conn.execute(f'DROP TRIGGER IF EXISTS "{library_pg.SEARCH_VECTOR_NGRAM_TRIGGER_NAME}" ON "{schema}"."library_search_index"')
            conn.execute(
                f"UPDATE \"{schema}\".library_search_index SET search_vector = to_tsvector('simple', coalesce(extra->>'search_text', ''))"
            )
            conn.commit()
            assert conn.execute(
                f"SELECT count(*) FROM \"{schema}\".library_search_index WHERE search_vector @@ '''^ng1'''::tsquery"
            ).fetchone()[0] == 0

        # Rebooting store triggers run_migrations -> trigger install + backfill without MigrationDigestMismatch
        upgraded = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), Clock())
        assert _q(
            schema,
            "SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = %s AND c.relname = 'library_search_index' AND t.tgname = %s AND NOT t.tgisinternal",
            (schema, library_pg.SEARCH_VECTOR_NGRAM_TRIGGER_NAME),
        )[0][0] == 1
        assert _q(schema, "SELECT count(*) FROM {s}.library_search_index WHERE NOT (search_vector @@ '''^ng1'''::tsquery)")[0][0] == 0
        # Existing simple tsvector queries still work
        assert _q(schema, "SELECT count(*) FROM {s}.library_search_index WHERE search_vector @@ plainto_tsquery('simple', 'widget')")[0][0] >= 1
        # Idempotent second backfill updates 0 rows
        with psycopg.connect(_dsn()) as conn:
            assert library_pg.backfill_search_vector_ngrams(conn, schema) == 0
        # HTTP search finds infix, CJK, and punctuation tokens after upgrade
        for q_val in ("eedle", "均線", "usd_v2"):
            r = upgraded.get(f"{A}/search", headers=h(), params={"q": q_val, "scope": "tenant"})
            assert r.status_code == 200 and r.json()["data"]["total"] == 1

        # Exact lexeme-set parity between Python search_vector_grams() and PG16 trigger/backfill across all 29 Python whitespace code points
        all_ws_chars = [chr(i) for i in range(0x110000) if chr(i).isspace()]
        assert len(all_ws_chars) == 29
        ws_sample = (
            "".join(f"t{idx}{ch}" for idx, ch in enumerate(all_ws_chars))
            + "tend a\x0eb\x1bc\x21d\u200be 台積電\u00a0均線\u2007策略\u202falpha\u1680beta\u001cgamma"
        )
        expected_grams = set(library_pg.search_vector_grams(ws_sample))
        with psycopg.connect(_dsn()) as conn:
            conn.execute(
                f"""
                INSERT INTO "{schema}"."library_search_index" (
                    search_row_id, tenant_id, entry_kind, owner_scope_user_id, asset_id, release_id,
                    visibility, asset_kind, renderer_modes, required_data_sources, publisher_user_id,
                    categories, tags, compatibility_status, search_vector, projection_json, updated_at, extra
                ) VALUES (
                    'ws_parity_row', 't_ws', 'shared_release', NULL, 'ast_ws', 'rel_ws',
                    'tenant_published', 'widget', ARRAY[]::text[], ARRAY[]::text[], 'u_ws',
                    ARRAY[]::text[], ARRAY[]::text[], 'compatible', to_tsvector('simple', %s),
                    '{{}}'::jsonb, now(), jsonb_build_object('search_text', %s::text)
                )
                """,
                (ws_sample, ws_sample),
            )
            pg_grams = {
                r[0]
                for r in conn.execute(
                    f"""
                    SELECT lex FROM "{schema}"."library_search_index",
                    LATERAL unnest(tsvector_to_array(search_vector)) AS lex
                    WHERE search_row_id = 'ws_parity_row' AND (lex = '^ng1' OR lex LIKE '~%%')
                    """
                ).fetchall()
            }
            assert pg_grams == expected_grams
    finally:
        with psycopg.connect(_dsn()) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_pg16_mixed_version_old_writer_insert_and_update_after_backfill_no_reboot():
    """Blue/green mixed-version cutover: old-shape INSERT and ON CONFLICT UPDATE after backfill stay searchable without reboot."""
    import psycopg

    schema = _schema()
    try:
        # 1. Seed pre-upgrade row without trigger or ^ng1 (exact aaa87b710 writer shape)
        store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
        with psycopg.connect(_dsn()) as conn:
            conn.execute(f'DROP TRIGGER IF EXISTS "{library_pg.SEARCH_VECTOR_NGRAM_TRIGGER_NAME}" ON "{schema}"."library_search_index"')
            pre_text = "precutoverneedle alpha widget"
            conn.execute(
                f"""
                INSERT INTO "{schema}"."library_search_index" (
                    search_row_id, tenant_id, entry_kind, owner_scope_user_id, asset_id, release_id,
                    visibility, asset_kind, renderer_modes, required_data_sources, publisher_user_id,
                    categories, tags, compatibility_status, search_vector, projection_json, updated_at, extra
                ) VALUES (
                    'rel:librel_pre', 't1', 'shared_release', NULL, 'libast_pre', 'librel_pre',
                    'tenant_published', 'widget', ARRAY[]::text[], ARRAY[]::text[], 'u1',
                    ARRAY[]::text[], ARRAY[]::text[], 'compatible', to_tsvector('simple', %s),
                    '{{"assetId":"libast_pre","releaseId":"librel_pre","title":"PreCutoverNeedle"}}'::jsonb,
                    TIMESTAMPTZ '2026-06-22T10:00:00Z', jsonb_build_object('search_text', %s::text)
                )
                """,
                (pre_text, pre_text),
            )
            conn.commit()

        # 2. Boot new color (installs BEFORE INSERT OR UPDATE trigger + runs one-time backfill)
        new_store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
        new_client = make_app(new_store, Clock())
        assert new_client.get(f"{A}/search", headers=h("u2", "t1"), params={"q": "precutover"}).json()["data"]["total"] == 1

        # 3. Old writer (no ^ng1) inserts DuringCutoverNeedle AFTER backfill, with NO reboot
        during_text = "duringcutoverneedle beta widget"
        with psycopg.connect(_dsn()) as conn:
            conn.execute(
                f"""
                INSERT INTO "{schema}"."library_search_index" (
                    search_row_id, tenant_id, entry_kind, owner_scope_user_id, asset_id, release_id,
                    visibility, asset_kind, renderer_modes, required_data_sources, publisher_user_id,
                    categories, tags, compatibility_status, search_vector, projection_json, updated_at, extra
                ) VALUES (
                    'rel:librel_during', 't1', 'shared_release', NULL, 'libast_during', 'librel_during',
                    'tenant_published', 'widget', ARRAY[]::text[], ARRAY[]::text[], 'u1',
                    ARRAY[]::text[], ARRAY[]::text[], 'compatible', to_tsvector('simple', %s),
                    '{{"assetId":"libast_during","releaseId":"librel_during","title":"DuringCutoverNeedle"}}'::jsonb,
                    TIMESTAMPTZ '2026-06-22T10:01:00Z', jsonb_build_object('search_text', %s::text)
                )
                """,
                (during_text, during_text),
            )
            conn.commit()

        assert new_client.get(f"{A}/search", headers=h("u2", "t1"), params={"q": "duringcutover"}).json()["data"]["total"] == 1
        assert new_client.get(f"{A}/search", headers=h("u2", "t1"), params={"q": "needle"}).json()["data"]["total"] == 2
        assert new_client.get(f"{A}/search", headers=h("u2", "t1")).json()["data"]["total"] == 2

        # 4. Old writer re-upserts existing row without grams (publish/update during blue/green), NO reboot
        updated_text = "updatedcutoverlabel 台積電均線 widget"
        with psycopg.connect(_dsn()) as conn:
            conn.execute(
                f"""
                INSERT INTO "{schema}"."library_search_index" (
                    search_row_id, tenant_id, entry_kind, owner_scope_user_id, asset_id, release_id,
                    visibility, asset_kind, renderer_modes, required_data_sources, publisher_user_id,
                    categories, tags, compatibility_status, search_vector, projection_json, updated_at, extra
                ) VALUES (
                    'rel:librel_pre', 't1', 'shared_release', NULL, 'libast_pre', 'librel_pre',
                    'tenant_published', 'widget', ARRAY[]::text[], ARRAY[]::text[], 'u1',
                    ARRAY[]::text[], ARRAY[]::text[], 'compatible', to_tsvector('simple', %s),
                    '{{"assetId":"libast_pre","releaseId":"librel_pre","title":"UpdatedCutoverLabel"}}'::jsonb,
                    TIMESTAMPTZ '2026-06-22T10:02:00Z', jsonb_build_object('search_text', %s::text)
                )
                ON CONFLICT (search_row_id) DO UPDATE SET
                    search_vector = EXCLUDED.search_vector,
                    projection_json = EXCLUDED.projection_json,
                    updated_at = EXCLUDED.updated_at,
                    extra = EXCLUDED.extra
                """,
                (updated_text, updated_text),
            )
            conn.commit()

        assert new_client.get(f"{A}/search", headers=h("u2", "t1"), params={"q": "updatedcutover"}).json()["data"]["total"] == 1
        assert new_client.get(f"{A}/search", headers=h("u2", "t1"), params={"q": "均線"}).json()["data"]["total"] == 1
        assert new_client.get(f"{A}/search", headers=h("u2", "t1"), params={"q": "precutover"}).json()["data"]["total"] == 0
        assert new_client.get(f"{A}/search", headers=h("u2", "t1"), params={"q": "duringcutover"}).json()["data"]["total"] == 1
        assert _q(schema, "SELECT count(*) FROM {s}.library_search_index WHERE NOT (search_vector @@ '''^ng1'''::tsquery)")[0][0] == 0
        assert _q(schema, "SELECT count(*) FROM {s}.library_search_index WHERE search_vector @@ plainto_tsquery('simple', 'widget')")[0][0] == 2
    finally:
        with psycopg.connect(_dsn()) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_pg16_real_backup_restore_into_empty_db_verifies_pins_receipts_grants_cleanup_and_migrations(tmp_path):
    """Real pg_dump -Fc -> CREATE DATABASE -> pg_restore into an empty local DB; verify all state, replay, cleanup, and clean teardown."""
    import psycopg
    from .library_test_support import sample_widget

    schema = _schema()
    restore_db = f"agora_restore_{uuid.uuid4().hex[:10]}"
    dump_path = tmp_path / f"{schema}.dump"
    base_clock = Clock("2026-06-22T10:00:00Z")
    try:
        store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
        client = make_app(store, base_clock)
        ws1 = make_workspace(client, "u1", "t1", strategy="strat-br-1")
        ws2 = make_workspace(client, "u2", "t1", strategy="strat-br-2")

        # 1. Inline asset create receipt + draft update (creates prunable superseded revision)
        k_inline = idem()
        w_body = {"assetKind": "widget", "title": "BackupRestore 台積電均線", "tags": ["btc-usd_v2.1"], "payload": sample_widget(ws1["workspace"])}
        r_inline = client.post(f"{A}/assets", headers=h("u1", "t1", **{"Idempotency-Key": k_inline}), json=w_body)
        assert r_inline.status_code == 201
        asset1 = r_inline.json()["data"]["asset"]
        upd = client.patch(
            f"{A}/assets/{asset1['assetId']}",
            headers=h("u1", "t1", **{**K(), "If-Match": r_inline.headers["etag"]}),
            json={"payload": {**sample_widget(ws1["workspace"]), "title": "BackupRestore v2", "purpose": "br export " + ("z" * 4500)}},
        )
        assert upd.status_code == 200

        # Publish v1.0.0 and v1.0.1 (shared, canExport=True via asset update or new exportable asset)
        e_a = upd.headers["etag"]
        upd2 = client.patch(
            f"{A}/assets/{asset1['assetId']}",
            headers=h("u1", "t1", **{**K(), "If-Match": e_a}),
            json={"canExport": True},
        )
        assert upd2.status_code == 200
        rel1 = publish(client, upd2.json()["data"]["asset"], upd2.headers["etag"], "shared", releaseVersion="1.0.0").json()["data"]["release"]
        e_a = client.get(f"{A}/assets/{asset1['assetId']}", headers=h("u1", "t1")).headers["etag"]
        rel2 = publish(client, upd.json()["data"]["asset"], e_a, "shared", releaseVersion="1.0.1").json()["data"]["release"]
        e_a = client.get(f"{A}/assets/{asset1['assetId']}", headers=h("u1", "t1")).headers["etag"]
        client.put(
            f"{A}/assets/{asset1['assetId']}/grants",
            headers=h("u1", "t1", **{**K(), "If-Match": e_a}),
            json={"principalType": "user", "principalId": "u2", "permission": "export"},
        )
        e_a = client.get(f"{A}/assets/{asset1['assetId']}", headers=h("u1", "t1")).headers["etag"]
        g_rev = client.put(
            f"{A}/assets/{asset1['assetId']}/grants",
            headers=h("u1", "t1", **{**K(), "If-Match": e_a}),
            json={"principalType": "user", "principalId": "u3", "permission": "view"},
        ).json()["data"]["grant"]
        assert client.delete(f"{A}/assets/{asset1['assetId']}/grants/{g_rev['grantId']}", headers=h("u1", "t1", **K())).status_code == 200

        # Collection bookmark + >4 KiB export receipt + install v1.0.0 + upgrade to v1.0.1 (keeps ins1 as rollback target)
        assert client.post(
            f"{A}/collections",
            headers=h("u2", "t1", **K()),
            json={"assetId": asset1["assetId"], "releaseId": rel1["releaseId"]},
        ).status_code == 201
        k_exp = idem()
        r_exp = client.post(f"{A}/releases/{rel1['releaseId']}/export", headers=h("u2", "t1", **{"Idempotency-Key": k_exp}))
        assert r_exp.status_code == 200

        pv_ins = install(client, rel1["releaseId"], ws2, user="u2").json()["data"]
        k_ins = idem()
        r_ins = apply(client, pv_ins["previewId"], ws2["etag"], user="u2", key=k_ins)
        assert r_ins.status_code == 200
        ins1 = r_ins.json()["data"]["installation"]
        up_pv = client.post(f"{A}/installations/{ins1['installationId']}/upgrade-preview", headers=h("u2", "t1", **K()), json={"targetReleaseId": rel2["releaseId"]}).json()["data"]
        r_up = client.post(
            f"{A}/installations/{ins1['installationId']}/upgrade-apply",
            headers=h("u2", "t1", **{**K(), "If-Match": r_ins.headers["etag"]}),
            json={"previewId": up_pv["previewId"]},
        )
        assert r_up.status_code == 200
        ins2 = r_up.json()["data"]["installation"]

        # Workspace layout >4 KiB receipt
        k_ws = idem()
        ws2_latest = r_up.json()["data"]["workspace"]
        r_ws = client.patch(
            f"{WS_URL}/{ws2_latest['id']}/layout",
            headers=h("u2", "t1", **{"Idempotency-Key": k_ws, "If-Match": r_up.headers["etag"]}),
            json=_layout_body(ws2_latest, x=3),
        )
        assert r_ws.status_code == 200

        # Revoked release tombstone + uninstalled non-rollback-target installation (to verify tombstone kept & uninstalled pruned)
        a_rev, rel_rev, _ = published(client, ws1, visibility="tenant_published", title="Revoked Asset")
        ins_rev_pv = install(client, rel_rev["releaseId"], ws1, user="u1").json()["data"]
        ins_rev_ap = apply(client, ins_rev_pv["previewId"], ws1["etag"], user="u1")
        assert ins_rev_ap.status_code == 200
        ins_rev_id = ins_rev_ap.json()["data"]["installation"]["installationId"]
        assert client.post(f"{A}/releases/{rel_rev['releaseId']}/revoke", headers=h("sec1", "t1", roles="security", **K()), json={"reason": "safety"}).status_code == 200

        a_un, rel_un, _ = published(client, ws1, visibility="tenant_published", title="Uninstallable Asset")
        ins_un_pv = install(client, rel_un["releaseId"], ws1, user="u1").json()["data"]
        ins_un_ap = apply(client, ins_un_pv["previewId"], ins_rev_ap.headers["etag"], user="u1")
        assert ins_un_ap.status_code == 200
        ins_un_id = ins_un_ap.json()["data"]["installation"]["installationId"]
        un_pv = client.post(f"{A}/installations/{ins_un_id}/uninstall-preview", headers=h("u1", "t1", **K()), json={}).json()["data"]
        assert client.post(
            f"{A}/installations/{ins_un_id}/uninstall-apply",
            headers=h("u1", "t1", **{**K(), "If-Match": ins_un_ap.headers["etag"]}),
            json={"previewId": un_pv["previewId"]},
        ).status_code == 200

        all_tables = (*TABLES, "trading_room_store_state", "trading_room_schema_migrations")
        pre_counts = {t: _q(schema, f"SELECT count(*) FROM {{s}}.{t}")[0][0] for t in all_tables}
        assert pre_counts["trading_room_idempotency_payloads"] >= 2

        # 2. Create empty local DB and perform real pg_dump -> pg_restore
        with psycopg.connect(_dsn(), autocommit=True) as aconn:
            aconn.execute(f'DROP DATABASE IF EXISTS "{restore_db}" WITH (FORCE)')
            aconn.execute(f'CREATE DATABASE "{restore_db}"')
        dump_bytes, dump_sha = _pg_dump_and_restore(_dsn(), schema, restore_db, dump_path)
        assert dump_bytes > 0 and len(dump_sha) == 64

        restore_dsn = _dsn().rsplit("/", 1)[0] + f"/{restore_db}"
        restored_store = store_module.PostgresTradingRoomStore(dsn=restore_dsn, schema=schema)
        with psycopg.connect(restore_dsn) as rconn:
            assert library_pg.run_migrations(rconn, schema) == []
            assert rconn.execute(
                "SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = %s AND c.relname = 'library_search_index' AND t.tgname = %s AND NOT t.tgisinternal",
                (schema, library_pg.SEARCH_VECTOR_NGRAM_TRIGGER_NAME),
            ).fetchone()[0] == 1
            post_counts = {t: rconn.execute(f'SELECT count(*) FROM "{schema}".{t}').fetchone()[0] for t in all_tables}
            assert post_counts == pre_counts
            ledger = rconn.execute(f'SELECT version, sha256 FROM "{schema}".trading_room_schema_migrations ORDER BY version').fetchall()
            assert [(v, s.strip()) for v, s in ledger] == [(p.name, library_pg.migration_digest(p)) for p in library_pg.migration_files()]

        # 3. Verify pins, grants, authorized search, restored trigger, and clock-advance replay on restored DB
        restored_client = make_app(restored_store, Clock("2026-06-22T13:15:00Z"))
        # Restored trigger enriches an old-shape insert without ^ng1 immediately
        with psycopg.connect(restore_dsn) as rconn:
            rconn.execute(
                f"""
                INSERT INTO "{schema}"."library_search_index" (
                    search_row_id, tenant_id, entry_kind, owner_scope_user_id, asset_id, release_id,
                    visibility, asset_kind, renderer_modes, required_data_sources, publisher_user_id,
                    categories, tags, compatibility_status, search_vector, projection_json, updated_at, extra
                ) VALUES (
                    'rel:restore_probe', 't1', 'shared_release', NULL, 'ast_restore_probe', 'rel_restore_probe',
                    'tenant_published', 'widget', ARRAY[]::text[], ARRAY[]::text[], 'u1',
                    ARRAY[]::text[], ARRAY[]::text[], 'compatible', to_tsvector('simple', 'restoredtriggerneedle'),
                    '{{"assetId":"ast_restore_probe","releaseId":"rel_restore_probe","title":"RestoredTriggerNeedle"}}'::jsonb,
                    now(), jsonb_build_object('search_text', 'restoredtriggerneedle')
                )
                """
            )
            rconn.commit()
        assert restored_client.get(f"{A}/search", headers=h("u2", "t1"), params={"q": "triggerneedle"}).json()["data"]["total"] == 1
        with psycopg.connect(restore_dsn) as rconn:
            rconn.execute(f'DELETE FROM "{schema}"."library_search_index" WHERE search_row_id = %s', ("rel:restore_probe",))
            rconn.commit()
        got_ins2 = restored_client.get(f"{A}/installations/{ins2['installationId']}", headers=h("u2", "t1")).json()["data"]["installation"]
        assert got_ins2["pinnedReleaseVersion"] == "1.0.1"
        assert got_ins2["dependencyLock"] == ins2["dependencyLock"]
        assert restored_client.get(f"{A}/installations/{ins_rev_id}", headers=h("u1", "t1")).json()["data"]["installation"]["status"] == "revoked_blocked"
        assert restored_client.get(f"{A}/search", headers=h("u2", "t1"), params={"q": "均線", "scope": "shared"}).json()["data"]["total"] == 2
        assert restored_client.get(f"{A}/search", headers=h("u3", "t1"), params={"q": "均線", "scope": "shared"}).json()["data"]["total"] == 0
        assert restored_client.get(f"{A}/search", headers=h("u2", "t2"), params={"q": "均線"}).json()["data"]["total"] == 0

        for first_resp, replay_call in (
            (r_inline, restored_client.post(f"{A}/assets", headers=h("u1", "t1", **{"Idempotency-Key": k_inline}), json=w_body)),
            (r_exp, restored_client.post(f"{A}/releases/{rel1['releaseId']}/export", headers=h("u2", "t1", **{"Idempotency-Key": k_exp}))),
            (r_ins, apply(restored_client, pv_ins["previewId"], ws2["etag"], user="u2", key=k_ins)),
            (r_ws, restored_client.patch(f"{WS_URL}/{ws2_latest['id']}/layout", headers=h("u2", "t1", **{"Idempotency-Key": k_ws, "If-Match": r_up.headers["etag"]}), json=_layout_body(ws2_latest, x=3))),
        ):
            assert replay_call.status_code == first_resp.status_code
            assert replay_call.headers["Idempotency-Replayed"] == "true"
            assert replay_call.headers.get("etag") == first_resp.headers.get("etag")
            assert replay_call.json() == first_resp.json()

        # Negative control: reused key with altered payload -> 409 mismatch on restored DB
        mismatch = restored_client.post(f"{A}/assets", headers=h("u1", "t1", **{"Idempotency-Key": k_inline}), json={**w_body, "title": "tampered"})
        assert mismatch.status_code == 409 and mismatch.json()["detail"]["reason"] == "idempotency_payload_mismatch"

        # 4. Verify retention & cleanup on restored DB
        repo = PostgresLibraryRepository(schema, connect=restored_store._connect)
        pruned = repo.prune("2026-08-01T00:00:00Z")
        assert pruned["revisions"] >= 1
        assert pruned["grants"] >= 1
        assert pruned["installations"] >= 1
        assert pruned["audit"] >= 1
        assert pruned["receipts"] >= 4
        with psycopg.connect(restore_dsn) as rconn:
            assert rconn.execute(f'SELECT count(*) FROM "{schema}".trading_room_idempotency').fetchone()[0] == 0
            assert rconn.execute(f'SELECT count(*) FROM "{schema}".trading_room_idempotency_payloads').fetchone()[0] == 0
            # Protected rows survive cleanup: ins1 (rollback target of active ins2), ins2 (active), rel_rev (revoked tombstone)
            assert rconn.execute(f'SELECT status FROM "{schema}".library_installations WHERE installation_id=%s', (ins1["installationId"],)).fetchone() == ("upgraded",)
            assert rconn.execute(f'SELECT status FROM "{schema}".library_installations WHERE installation_id=%s', (ins2["installationId"],)).fetchone() == ("active",)
            assert rconn.execute(f'SELECT count(*) FROM "{schema}".library_installations WHERE installation_id=%s', (ins_un_id,)).fetchone()[0] == 0
            assert rconn.execute(f'SELECT publication_state FROM "{schema}".library_releases WHERE release_id=%s', (rel_rev["releaseId"],)).fetchone() == ("revoked",)
            # Negative migration check on restored DB: ledger drift fails closed
            rconn.execute(f'UPDATE "{schema}".trading_room_schema_migrations SET sha256 = repeat(\'0\', 64)')
        with pytest.raises(library_pg.MigrationDigestMismatch):
            store_module.PostgresTradingRoomStore(dsn=restore_dsn, schema=schema)
    finally:
        if dump_path.exists():
            dump_path.unlink()
        with psycopg.connect(_dsn(), autocommit=True) as aconn:
            aconn.execute(f'DROP DATABASE IF EXISTS "{restore_db}" WITH (FORCE)')
            aconn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_pg16_unicode_lowercase_expansion_regression_and_tsvector_bounds():
    """Post-lowercase U+0130 expansion + compound simple hword regression: 201 publish, bounds, untruncated search, budget split."""
    import psycopg
    from .library_models import json_bytes

    schema = _schema()
    try:
        store = store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema)
        client = make_app(store, Clock("2026-06-22T10:00:00Z"))
        ws = make_workspace(client, "u1", "t1", strategy="strat-u0130")
        repo = PostgresLibraryRepository(schema, connect=store._connect)

        # 1. Exact Codex reproducer: pre-lowercase field limits + 8 KiB listing cap allow 1,560 x ('İ' + CJK)
        s = "".join("\u0130" + chr(0x4E00 + i) for i in range(1560))
        listing_title = s[:160]
        listing_summary = s[160:2160]
        chunks = [s[2160:][i : i + 48] for i in range(0, len(s[2160:]), 48)]
        cats, tags = chunks[:8], chunks[8:]
        assert len(cats) == 8 and len(tags) == 12
        assert json_bytes({"t": listing_title, "s": listing_summary, "c": cats, "g": tags}) == 7887 <= B.LIBRARY_MAX_RELEASE_LISTING_BYTES

        asset1, etag1 = create_widget(client, ws, title="base-u0130")
        pub1 = publish(
            client,
            asset1,
            etag1,
            "tenant_published",
            listingTitle=listing_title,
            listingSummary=listing_summary,
            categories=cats,
            tags=tags,
        )
        assert pub1.status_code == 201, pub1.text
        rel1 = pub1.json()["data"]["release"]
        row_id1 = f"rel:{rel1['releaseId']}"

        with psycopg.connect(_dsn()) as conn:
            stext, stored_b, detoast_b, proj_b, n_simple = conn.execute(
                f"""
                SELECT
                    extra->>'search_text',
                    pg_column_size(search_vector),
                    pg_column_size(search_vector || ''::tsvector),
                    octet_length(projection_json::text),
                    COALESCE(array_length(tsvector_to_array(to_tsvector('simple', coalesce(extra->>'search_text', ''))), 1), 0)
                FROM "{schema}"."library_search_index"
                WHERE search_row_id = %s
                """,
                (row_id1,),
            ).fetchone()
            pg_grams = {
                r[0]
                for r in conn.execute(
                    f"""
                    SELECT lex FROM "{schema}"."library_search_index",
                    LATERAL unnest(tsvector_to_array(search_vector)) AS lex
                    WHERE search_row_id = %s AND (lex = '^ng1' OR lex LIKE '~%%')
                    """,
                    (row_id1,),
                ).fetchall()
            }

        # U+0130 -> 'i\u0307' expands search_text to 4,686 non-space chars and 4,687 grams (> 3,331), within 6,643 / 154,324 B bounds
        assert sum(len(w) for w in stext.split()) == 4686
        py_grams = library_pg.search_vector_grams(stext)
        assert len(py_grams) == 4687 <= 6643
        assert pg_grams == set(py_grams)
        assert n_simple >= 20
        assert stored_b <= detoast_b <= 154_324
        assert detoast_b < 1_048_575
        assert proj_b <= 3072 and proj_b < stored_b

        # Untruncated substring semantics across title start, mid-summary, and final tag (plus decomposed lowercase form)
        for q in (
            "\u0130" + chr(0x4E00),
            "\u0130" + chr(0x4E00 + 700),
            "\u0130" + chr(0x4E00 + 1559),
            "i\u0307" + chr(0x4E00 + 1559),
        ):
            res = client.get(f"{A}/search", headers=h("u2", "t1"), params={"scope": "tenant", "q": q})
            assert res.status_code == 200 and res.json()["data"]["total"] == 1
        assert _q(schema, f"SELECT count(*) FROM {{s}}.library_search_index WHERE search_row_id = %s AND search_vector @@ plainto_tsquery('simple', 'widget')", (row_id1,))[0][0] == 1

        # 2. Adversarial compound hword + U+0130 listing (> 1,000 simple lexemes + > 3,330 post-lowercase grams inside 8 KiB)
        h_groups = [
            "-".join("\u0130" + chr(0x6000 + g * 5 + j) for j in range(5))
            for g in range(212)
        ]
        h_title = " ".join(h_groups[:10])
        h_summary = " ".join(h_groups[10:140])
        h_cats = [" ".join(h_groups[140 + i * 3 : 140 + (i + 1) * 3]) for i in range(8)]
        h_tags = [" ".join(h_groups[164 + i * 3 : 164 + (i + 1) * 3]) for i in range(16)]
        assert json_bytes({"t": h_title, "s": h_summary, "c": h_cats, "g": h_tags}) <= B.LIBRARY_MAX_RELEASE_LISTING_BYTES

        asset2, etag2 = create_widget(client, ws, title="base-hword")
        pub2 = publish(
            client,
            asset2,
            etag2,
            "tenant_published",
            listingTitle=h_title,
            listingSummary=h_summary,
            categories=h_cats,
            tags=h_tags,
        )
        assert pub2.status_code == 201, pub2.text
        rel2 = pub2.json()["data"]["release"]
        row_id2 = f"rel:{rel2['releaseId']}"

        with psycopg.connect(_dsn()) as conn:
            h_stext, h_stored_b, h_detoast_b, h_proj_b, h_simple = conn.execute(
                f"""
                SELECT
                    extra->>'search_text',
                    pg_column_size(search_vector),
                    pg_column_size(search_vector || ''::tsvector),
                    octet_length(projection_json::text),
                    COALESCE(array_length(tsvector_to_array(to_tsvector('simple', coalesce(extra->>'search_text', ''))), 1), 0)
                FROM "{schema}"."library_search_index"
                WHERE search_row_id = %s
                """,
                (row_id2,),
            ).fetchone()
        assert sum(len(w) for w in h_stext.split()) > 3330
        assert len(library_pg.search_vector_grams(h_stext)) <= 6643
        assert h_simple > 1000
        assert h_stored_b <= h_detoast_b <= 154_324
        assert h_proj_b <= 3072 and h_proj_b < h_stored_b
        for q in (h_groups[0], h_groups[-1]):
            res = client.get(f"{A}/search", headers=h("u2", "t1"), params={"scope": "tenant", "q": q})
            assert res.status_code == 200 and res.json()["data"]["total"] == 1

        # 3. Prove tenant_retained_bytes counts projection_json only (library_repository.py:358), not search_vector/index overhead
        retained_with = repo.tenant_retained_bytes("t1")
        repo.delete_search_row(row_id1, SearchChanges())
        retained_without = repo.tenant_retained_bytes("t1")
        assert retained_with - retained_without == proj_b
    finally:
        with psycopg.connect(_dsn(), autocommit=True) as aconn:
            aconn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')



def _search_versions(schema):
    return {key: (xmin, size) for key, xmin, size in _q(
        schema, "SELECT search_row_id, xmin::text, octet_length(projection_json::text) FROM {s}.library_search_index"
    )}


def test_pg16_search_diff_at_twenty_revisions_and_hosted_budget_sql():
    """Compare the audit with physical tuple changes, including old bytes on DELETE."""
    from pathlib import Path

    schema = _schema()
    clock = Clock()
    client = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), clock)
    ws = make_workspace(client)
    previous, seen, sizes = {}, set(), []

    def check(*keys):
        nonlocal previous
        current = _search_versions(schema)
        changed = {k for k in previous.keys() | current.keys() if current.get(k) != previous.get(k)}
        assert changed == set(keys)
        size = sum((current.get(k) or previous[k])[1] for k in changed)
        audits = dict(_q(schema, "SELECT audit_id, summary_json FROM {s}.library_audit_events"))
        new, = audits.keys() - seen
        assert audits[new]["search_changed_rows"] == len(changed) <= 8
        assert audits[new]["search_changed_bytes"] == size <= 16384
        assert all(n <= 2048 for _, n in current.values())
        seen.add(new)
        sizes.append(size)
        previous = current

    asset, etag = create_widget(client, ws, title="testbudget")
    aid = asset["assetId"]
    url = f"{A}/assets/{aid}"
    check(f"priv:{aid}")
    releases = []
    # Workspace setup can also charge the shared daily replay payload allowance.
    clock.iso = "2026-06-23T10:00:00Z"
    for i in range(19):
        result = publish(client, asset, etag, "shared" if i % 2 == 0 else "tenant_published",
                         listingTitle="中" * 150, listingSummary="文" * 400)
        assert result.status_code == 201, result.text
        releases.append(result.json()["data"]["release"]["releaseId"])
        etag = result.headers["etag"]
        check(f"rel:{releases[-1]}")
    assert len(previous) == 20
    assert _q(schema, "SELECT count(*) FROM {s}.library_asset_revisions") == [(20,)]
    clock.iso = "2026-06-24T10:00:00Z"
    assert publish(client, asset, etag).json()["detail"]["reason"] == "library_quota_reached"
    for title, keys in [("changed", [f"priv:{aid}"]), ("changed", [])]:
        result = client.patch(url, headers=h(**{**K(), "If-Match": etag}), json={"title": title})
        assert result.status_code == 200
        etag = result.headers["etag"]
        check(*keys)

    def total(scope, tenant="t1"):
        return client.get(f"{A}/search", headers=h("u2", tenant), params={"scope": scope}).json()["data"]["total"]

    assert total("all") == 9 and total("shared") == 0
    grant = client.put(f"{url}/grants", headers=h(**{**K(), "If-Match": etag}),
                       json={"principalType": "user", "principalId": "u2", "permission": "view"})
    gid = grant.json()["data"]["grant"]["grantId"]
    check()
    assert total("all") == 19 and total("all", "t2") == 0
    assert client.post(f"{A}/collections", headers=h("u2", **K()),
                       json={"assetId": aid, "releaseId": releases[0]}).status_code == 201
    check(f"col:t1:u2:{aid}")
    assert total("collection") == 1
    assert client.delete(f"{url}/grants/{gid}", headers=h(**K())).status_code == 200
    check()
    assert total("collection") == total("shared") == 0 and total("tenant") == 9
    assert client.get(f"{A}/releases/{releases[0]}", headers=h("u2")).status_code == 404

    fixture = json.loads((Path(__file__).parents[5] / "docs/deployment/evidence"
                          / "AGORA-VIZ-R2-HOSTED-PROOF-RUNNER-20261209/fixtures.json").read_text())
    rows_sql = fixture["writer_budget_sql"]["search_row_changes_per_mutation"]
    bytes_check = next(c for c in fixture["pg_checks"] if c["id"] == "library-search-changed-bytes-per-mutation")
    assert len(previous) == 21
    assert _q(schema, rows_sql.replace("agora.", "{s}.")) == [(1,)]
    assert _q(schema, bytes_check["sql"].replace("agora.", "{s}.")) == [(max(sizes),)]
    assert bytes_check["lte"] == 16384
    etag = client.get(url, headers=h()).headers["etag"]
    deleted = client.delete(url, headers=h(**{**K(), "If-Match": etag}))
    assert deleted.json()["data"]["result"] == "tombstoned"
    check(f"priv:{aid}")
    assert total("tenant") == 9
    for action, idx in [("deprecate", 1), ("unlist", 1), ("revoke", 1), ("revoke", 3)]:
        result = client.post(f"{A}/releases/{releases[idx]}/{action}", headers=h("admin", roles="admin", **K()))
        assert result.status_code == 200, result.text
        if action == "revoke" and idx == 1:
            check()  # Already unlisted
        else:
            check(f"rel:{releases[idx]}")
    assert total("tenant") == 7
    print("PG16 search bytes in operation order", sizes)


def test_pg16_search_diff_hard_delete_limits_and_rollback(monkeypatch):
    schema, _, client = _pg_app()
    asset, etag = create_widget(client, make_workspace(client))
    aid = asset["assetId"]
    assert client.post(f"{A}/collections", headers=h(**K()), json={"assetId": aid}).status_code == 201
    before = _pg_state_snapshot(schema)
    rows = _search_versions(schema)
    size = sum(n for _, n in rows.values())
    assert len(rows) == 2
    headers = h(**{**K(), "If-Match": etag})

    def remove():
        return client.delete(f"{A}/assets/{aid}", headers=headers)

    for limit, value in [("LIBRARY_MAX_SEARCH_ROW_CHANGES_PER_MUTATION", 1),
                         ("LIBRARY_MAX_SEARCH_BYTES_PER_MUTATION", size - 1)]:
        with monkeypatch.context() as patch:
            patch.setattr(B, limit, value)
            refused = remove()
            assert refused.status_code == 429 and refused.json()["detail"]["reason"] == "library_quota_reached"
            assert _pg_state_snapshot(schema) == before
    monkeypatch.setattr(B, "LIBRARY_MAX_SEARCH_BYTES_PER_MUTATION", size)
    assert remove().json()["data"]["result"] == "deleted"
    assert _search_versions(schema) == {}
    summary, = _q(schema, "SELECT summary_json FROM {s}.library_audit_events WHERE operation_type='asset_delete'")[0]
    assert (summary["search_changed_rows"], summary["search_changed_bytes"]) == (2, size)
    committed = _pg_state_snapshot(schema)
    assert remove().headers["Idempotency-Replayed"] == "true"
    assert _pg_state_snapshot(schema) == committed
    print("PG16 hard delete bytes", size)


def test_pg16_search_diff_concurrent_etags_and_identical_retries():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    schema, _, first = _pg_app()
    second = make_app(store_module.PostgresTradingRoomStore(dsn=_dsn(), schema=schema), Clock())
    asset, etag = create_widget(first, make_workspace(first))
    url = f"{A}/assets/{asset['assetId']}"
    for identical in (False, True):
        barrier = Barrier(2, timeout=10)
        common = K()
        old = _search_versions(schema)
        before = _pg_state_snapshot(schema)

        def edit(i):
            barrier.wait()
            return (first, second)[i].patch(
                url, headers=h(**{**(common if identical else K()), "If-Match": etag}),
                json={"title": "retry" if identical else f"edit-{i}"},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(edit, range(2)))
        assert sorted(r.status_code for r in results) == ([200, 200] if identical else [200, 412])
        assert sum("Idempotency-Replayed" in r.headers for r in results) == int(identical)
        winner = next(r for r in results if r.status_code == 200)
        etag = winner.headers["etag"]
        title = winner.json()["data"]["asset"]["title"]
        assert _q(schema, "SELECT projection_json->>'title' FROM {s}.library_search_index") == [(title,)]
        assert _search_versions(schema) != old
        after = _pg_state_snapshot(schema)
        for table in ("library_audit_events", "trading_room_idempotency"):
            assert len(after[table]) == len(before[table]) + 1


def test_pg16_search_diff_import_and_partial_install_copy(monkeypatch):
    from .test_library_persistence import _template

    schema, _, client = _pg_app()
    ws = make_workspace(client)
    asset, _ = create_widget(client, ws, canExport=True)
    pkg = client.post(f"{A}/assets/{asset['assetId']}/export", headers=h(**K())).json()["data"]["package"]
    imported = client.post(f"{A}/import", headers=h("u2", **K()), json={"package": pkg})
    imported_id = imported.json()["data"]["asset"]["assetId"]
    view, rel = _template(client, ws)
    ws2 = make_workspace(client, "u2", strategy="copy")
    preview = client.post(f"{A}/installations/preview", headers=h("u2", **K()), json={
        "releaseId": rel["releaseId"], "workspaceId": ws2["workspace"]["id"],
        "deselectedOptionalWidgetIds": [view["widgets"][0]["id"]],
    }).json()["data"]
    before = _pg_state_snapshot(schema)
    key = idem()
    with monkeypatch.context() as patch:
        patch.setattr(B, "LIBRARY_MAX_SEARCH_BYTES_PER_MUTATION", 1)
        assert apply(client, preview["previewId"], ws2["etag"], "u2", key=key).status_code == 429
        assert _pg_state_snapshot(schema) == before
    copied = apply(client, preview["previewId"], ws2["etag"], "u2", key=key)
    copied_id = copied.json()["data"]["draftAssetId"]
    rows = _search_versions(schema)
    assert {f"priv:{imported_id}", f"priv:{copied_id}"} <= rows.keys()
    observed = _q(schema, "SELECT summary_json FROM {s}.library_audit_events WHERE actor_user_id='u2'")
    assert sorted((s["search_changed_rows"], s["search_changed_bytes"]) for s, in observed) == [
        (0, 0), *sorted((1, rows[f"priv:{i}"][1]) for i in (imported_id, copied_id))
    ]


def test_pg16_search_diff_legacy_revoke_charges_old_bytes_and_rolls_back(monkeypatch):
    schema, _, client = _pg_app()
    _, rel, _ = published(client, make_workspace(client))
    rid = rel["releaseId"]
    # Old writers used compact JSON for admission. JSONB spacing can put those rows over 2 KiB.
    size, = _q(schema, "UPDATE {s}.library_search_index SET projection_json = "
               "projection_json || jsonb_build_object('summary', repeat('x', 1770)) "
               "WHERE release_id = %s RETURNING octet_length(projection_json::text)", (rid,))[0]
    assert 2048 < size < 3072
    before = _pg_state_snapshot(schema)
    headers = h("admin", roles="admin", **K())
    with monkeypatch.context() as patch:
        patch.setattr(B, "LIBRARY_MAX_SEARCH_BYTES_PER_MUTATION", size - 1)
        refused = client.post(f"{A}/releases/{rid}/revoke", headers=headers)
        assert refused.status_code == 429
        assert _pg_state_snapshot(schema) == before
    assert client.post(f"{A}/releases/{rid}/revoke", headers=headers).status_code == 200
    assert f"rel:{rid}" not in _search_versions(schema)
    assert _q(schema, "SELECT (summary_json->>'search_changed_bytes')::int FROM {s}.library_audit_events "
                      "WHERE operation_type='release_revoke'") == [(size,)]
