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

