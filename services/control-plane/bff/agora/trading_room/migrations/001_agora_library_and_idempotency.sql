-- 001_agora_library_and_idempotency.sql
-- SD_FREEZE_LIBRARY_PERSISTENCE v2.3 §2.2: normalized Library + shared idempotency tables.
-- Applied by library_pg.run_migrations(); ${AGORA_SCHEMA} is replaced with the validated schema name.
-- Fully idempotent (IF NOT EXISTS everywhere). All FKs are DEFERRABLE INITIALLY DEFERRED so a single
-- UoW can write circular references (asset <-> revision <-> release) in any order.
-- Each JSONB column holds ONE bounded record; "extra" carries only record keys with no frozen column.

CREATE SCHEMA IF NOT EXISTS "${AGORA_SCHEMA}";

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."trading_room_idempotency_payloads" (
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    payload_sha256 CHAR(64) NOT NULL,
    response_shape_id TEXT NOT NULL,
    serializer_version TEXT NOT NULL,
    payload BYTEA NOT NULL,
    payload_bytes INTEGER NOT NULL CHECK (payload_bytes BETWEEN 1 AND 262144),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, user_id, payload_sha256, response_shape_id, serializer_version),
    CHECK (payload_bytes = octet_length(payload))
);

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."trading_room_idempotency" (
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    resource_scope_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL CHECK (char_length(idempotency_key) BETWEEN 1 AND 128),
    request_sha256 CHAR(64) NOT NULL,
    state TEXT NOT NULL CHECK (state = 'completed'),
    response_status INTEGER NOT NULL,
    response_etag TEXT,
    response_mode TEXT NOT NULL CHECK (response_mode IN ('inline', 'immutable_refs')),
    response_body JSONB,
    replay_descriptor JSONB,
    response_sha256 CHAR(64) NOT NULL,
    response_bytes BIGINT NOT NULL CHECK (response_bytes > 0),
    response_shape_id TEXT NOT NULL,
    serializer_version TEXT NOT NULL,
    replay_payload_sha256 CHAR(64),
    replay_payload_shape_id TEXT,
    replay_payload_serializer_version TEXT,
    receipt_bytes INTEGER NOT NULL CHECK (receipt_bytes BETWEEN 1 AND 4096),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, user_id, operation_id, resource_scope_id, idempotency_key),
    CHECK ((response_mode = 'inline' AND response_body IS NOT NULL AND replay_descriptor IS NULL)
        OR (response_mode = 'immutable_refs' AND response_body IS NULL AND replay_descriptor IS NOT NULL)),
    CHECK ((replay_payload_sha256 IS NULL AND replay_payload_shape_id IS NULL AND replay_payload_serializer_version IS NULL)
        OR (replay_payload_sha256 IS NOT NULL AND replay_payload_shape_id IS NOT NULL AND replay_payload_serializer_version IS NOT NULL)),
    FOREIGN KEY (tenant_id, user_id, replay_payload_sha256, replay_payload_shape_id, replay_payload_serializer_version)
        REFERENCES "${AGORA_SCHEMA}"."trading_room_idempotency_payloads"
        (tenant_id, user_id, payload_sha256, response_shape_id, serializer_version)
        ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX IF NOT EXISTS idx_tr_idem_user_created ON "${AGORA_SCHEMA}"."trading_room_idempotency" (tenant_id, user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tr_idem_expires ON "${AGORA_SCHEMA}"."trading_room_idempotency" (expires_at) WHERE state = 'completed';
CREATE INDEX IF NOT EXISTS idx_tr_idem_descriptor ON "${AGORA_SCHEMA}"."trading_room_idempotency" USING GIN (replay_descriptor);

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."library_assets" (
    asset_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    asset_kind TEXT NOT NULL CHECK (asset_kind IN ('widget', 'workspace_template')),
    visibility TEXT NOT NULL CHECK (visibility IN ('private', 'shared', 'tenant_published')),
    status TEXT NOT NULL CHECK (status IN ('draft', 'active', 'deleted_tombstone')),
    title TEXT NOT NULL CHECK (char_length(title) BETWEEN 1 AND 160),
    description TEXT NOT NULL DEFAULT '' CHECK (char_length(description) <= 2000),
    categories TEXT[] NOT NULL DEFAULT '{}',
    tags TEXT[] NOT NULL DEFAULT '{}',
    current_draft_revision_id TEXT,
    latest_release_id TEXT,
    latest_release_number INTEGER NOT NULL DEFAULT 0 CHECK (latest_release_number >= 0),
    sensitivity TEXT NOT NULL CHECK (sensitivity IN ('public_market', 'user_private', 'broker_sensitive', 'restricted')),
    can_export BOOLEAN NOT NULL DEFAULT FALSE,
    origin_type TEXT NOT NULL CHECK (origin_type IN ('authored', 'imported', 'copied')),
    origin_ref TEXT,
    attribution_verified BOOLEAN NOT NULL DEFAULT FALSE,
    metadata_bytes INTEGER NOT NULL CHECK (metadata_bytes <= 4096),
    etag TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    deleted_at TIMESTAMPTZ,
    extra JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_lib_assets_owner ON "${AGORA_SCHEMA}"."library_assets" (tenant_id, owner_user_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_lib_assets_tenant_vis ON "${AGORA_SCHEMA}"."library_assets" (tenant_id, visibility, status, asset_kind);

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."library_asset_revisions" (
    revision_id TEXT PRIMARY KEY,
    asset_id TEXT NOT NULL REFERENCES "${AGORA_SCHEMA}"."library_assets"(asset_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    tenant_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    revision_number INTEGER NOT NULL CHECK (revision_number >= 1),
    revision_kind TEXT NOT NULL CHECK (revision_kind IN ('private_draft', 'sanitized_publication')),
    canonical_schema_id TEXT NOT NULL,
    canonical_payload JSONB NOT NULL,
    content_sha256 CHAR(64) NOT NULL,
    dependency_lock JSONB NOT NULL,
    parameter_slots JSONB NOT NULL DEFAULT '[]'::jsonb,
    required_sources TEXT[] NOT NULL DEFAULT '{}',
    sensitivity TEXT NOT NULL CHECK (sensitivity IN ('public_market', 'user_private', 'broker_sensitive', 'restricted')),
    can_export BOOLEAN NOT NULL DEFAULT FALSE,
    payload_bytes INTEGER NOT NULL CHECK (payload_bytes BETWEEN 2 AND 262144),
    created_at TIMESTAMPTZ NOT NULL,
    prunable_after TIMESTAMPTZ,
    extra JSONB NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (asset_id, revision_number) DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX IF NOT EXISTS idx_lib_revs_asset_rev ON "${AGORA_SCHEMA}"."library_asset_revisions" (asset_id, revision_number DESC);
CREATE INDEX IF NOT EXISTS idx_lib_revs_owner_bytes ON "${AGORA_SCHEMA}"."library_asset_revisions" (tenant_id, owner_user_id, payload_bytes);
CREATE INDEX IF NOT EXISTS idx_lib_revs_prunable ON "${AGORA_SCHEMA}"."library_asset_revisions" (prunable_after) WHERE prunable_after IS NOT NULL;

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."library_releases" (
    release_id TEXT PRIMARY KEY,
    asset_id TEXT NOT NULL REFERENCES "${AGORA_SCHEMA}"."library_assets"(asset_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    tenant_id TEXT NOT NULL,
    publisher_user_id TEXT NOT NULL,
    release_number INTEGER NOT NULL CHECK (release_number >= 1),
    release_version TEXT NOT NULL CHECK (release_version ~ '^[0-9]+\.[0-9]+\.[0-9]+$'),
    compatibility_class TEXT NOT NULL CHECK (compatibility_class IN ('patch', 'minor', 'major')),
    revision_id TEXT NOT NULL REFERENCES "${AGORA_SCHEMA}"."library_asset_revisions"(revision_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    content_sha256 CHAR(64) NOT NULL,
    dependency_lock JSONB NOT NULL,
    publication_state TEXT NOT NULL CHECK (publication_state IN ('published', 'deprecated', 'unlisted', 'revoked', 'retired_tombstone')),
    visibility TEXT NOT NULL CHECK (visibility IN ('shared', 'tenant_published')),
    listing_title TEXT NOT NULL CHECK (char_length(listing_title) BETWEEN 1 AND 160),
    listing_summary TEXT NOT NULL DEFAULT '' CHECK (char_length(listing_summary) <= 2000),
    categories TEXT[] NOT NULL DEFAULT '{}',
    tags TEXT[] NOT NULL DEFAULT '{}',
    thumbnail_ref TEXT,
    replacement_release_id TEXT REFERENCES "${AGORA_SCHEMA}"."library_releases"(release_id) DEFERRABLE INITIALLY DEFERRED,
    deprecation_reason TEXT,
    revocation_reason TEXT,
    revoked_at TIMESTAMPTZ,
    revoked_by TEXT,
    unlisted_at TIMESTAMPTZ,
    listing_bytes INTEGER NOT NULL CHECK (listing_bytes <= 8192),
    published_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    retired_prunable_after TIMESTAMPTZ,
    extra JSONB NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (asset_id, release_number) DEFERRABLE INITIALLY DEFERRED,
    UNIQUE (asset_id, release_version) DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX IF NOT EXISTS idx_lib_rel_tenant_state ON "${AGORA_SCHEMA}"."library_releases" (tenant_id, publication_state, visibility, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_lib_rel_asset_num ON "${AGORA_SCHEMA}"."library_releases" (asset_id, release_number DESC);
CREATE INDEX IF NOT EXISTS idx_lib_rel_revoked ON "${AGORA_SCHEMA}"."library_releases" (tenant_id, publication_state) WHERE publication_state = 'revoked';

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."library_access_grants" (
    grant_id TEXT PRIMARY KEY,
    asset_id TEXT NOT NULL REFERENCES "${AGORA_SCHEMA}"."library_assets"(asset_id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED,
    tenant_id TEXT NOT NULL,
    principal_type TEXT NOT NULL CHECK (principal_type IN ('user', 'role', 'group')),
    principal_id TEXT NOT NULL CHECK (char_length(principal_id) BETWEEN 1 AND 128),
    permission TEXT NOT NULL CHECK (permission IN ('view', 'install', 'export')),
    granted_by_user_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    extra JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_lib_grant_active ON "${AGORA_SCHEMA}"."library_access_grants" (asset_id, principal_type, principal_id) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_lib_grant_principal ON "${AGORA_SCHEMA}"."library_access_grants" (tenant_id, principal_type, principal_id) WHERE revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."library_collections" (
    collection_entry_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    asset_id TEXT NOT NULL REFERENCES "${AGORA_SCHEMA}"."library_assets"(asset_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    pinned_release_id TEXT REFERENCES "${AGORA_SCHEMA}"."library_releases"(release_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    folder_name TEXT NOT NULL DEFAULT 'default' CHECK (char_length(folder_name) BETWEEN 1 AND 64),
    personal_tags TEXT[] NOT NULL DEFAULT '{}',
    follow_updates BOOLEAN NOT NULL DEFAULT FALSE,
    record_bytes INTEGER NOT NULL CHECK (record_bytes <= 4096),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    extra JSONB NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (tenant_id, user_id, asset_id) DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX IF NOT EXISTS idx_lib_col_user ON "${AGORA_SCHEMA}"."library_collections" (tenant_id, user_id, folder_name, updated_at DESC);

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."library_installations" (
    installation_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    recipient_user_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    workspace_version_id TEXT NOT NULL,
    asset_id TEXT NOT NULL REFERENCES "${AGORA_SCHEMA}"."library_assets"(asset_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    release_id TEXT NOT NULL REFERENCES "${AGORA_SCHEMA}"."library_releases"(release_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    installed_revision_id TEXT NOT NULL REFERENCES "${AGORA_SCHEMA}"."library_asset_revisions"(revision_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    asset_kind TEXT NOT NULL CHECK (asset_kind IN ('widget', 'workspace_template')),
    pinned_release_number INTEGER NOT NULL CHECK (pinned_release_number >= 1),
    pinned_release_version TEXT NOT NULL CHECK (pinned_release_version ~ '^[0-9]+\.[0-9]+\.[0-9]+$'),
    dependency_lock JSONB NOT NULL,
    recipient_bindings JSONB NOT NULL,
    installed_view_ids TEXT[] NOT NULL DEFAULT '{}',
    installed_widget_ids TEXT[] NOT NULL DEFAULT '{}',
    status TEXT NOT NULL CHECK (status IN ('active', 'upgraded', 'rolled_back', 'uninstalled', 'revoked_blocked', 'retired')),
    previous_installation_id TEXT REFERENCES "${AGORA_SCHEMA}"."library_installations"(installation_id) DEFERRABLE INITIALLY DEFERRED,
    source_proposal_id TEXT NOT NULL,
    record_bytes INTEGER NOT NULL CHECK (record_bytes <= 4096),
    installed_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    uninstalled_at TIMESTAMPTZ,
    extra JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_lib_ins_user_status ON "${AGORA_SCHEMA}"."library_installations" (tenant_id, recipient_user_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_lib_ins_workspace ON "${AGORA_SCHEMA}"."library_installations" (tenant_id, recipient_user_id, workspace_id, status);
CREATE INDEX IF NOT EXISTS idx_lib_ins_release ON "${AGORA_SCHEMA}"."library_installations" (release_id, status);

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."library_search_index" (
    search_row_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    entry_kind TEXT NOT NULL CHECK (entry_kind IN ('private_asset', 'shared_release', 'collection_entry')),
    owner_scope_user_id TEXT,
    asset_id TEXT NOT NULL,
    release_id TEXT,
    visibility TEXT NOT NULL CHECK (visibility IN ('private', 'shared', 'tenant_published')),
    asset_kind TEXT NOT NULL CHECK (asset_kind IN ('widget', 'workspace_template')),
    renderer_modes TEXT[] NOT NULL DEFAULT '{}',
    required_data_sources TEXT[] NOT NULL DEFAULT '{}',
    publisher_user_id TEXT NOT NULL,
    categories TEXT[] NOT NULL DEFAULT '{}',
    tags TEXT[] NOT NULL DEFAULT '{}',
    compatibility_status TEXT NOT NULL CHECK (compatibility_status IN ('compatible', 'deprecated', 'requires_upgrade', 'incompatible')),
    search_vector TSVECTOR NOT NULL,
    projection_json JSONB NOT NULL CHECK (octet_length(projection_json::text) <= 3072),
    updated_at TIMESTAMPTZ NOT NULL,
    extra JSONB NOT NULL DEFAULT '{}'::jsonb,
    CHECK ((entry_kind = 'shared_release' AND owner_scope_user_id IS NULL)
        OR (entry_kind <> 'shared_release' AND owner_scope_user_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_lib_search_tsv ON "${AGORA_SCHEMA}"."library_search_index" USING GIN (search_vector);
CREATE INDEX IF NOT EXISTS idx_lib_search_scope ON "${AGORA_SCHEMA}"."library_search_index" (tenant_id, entry_kind, visibility, asset_kind, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_lib_search_owner ON "${AGORA_SCHEMA}"."library_search_index" (tenant_id, owner_scope_user_id, entry_kind) WHERE owner_scope_user_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."library_audit_events" (
    audit_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    actor_user_id TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    operation_type TEXT NOT NULL,
    asset_id TEXT,
    release_id TEXT,
    revision_id TEXT,
    installation_id TEXT,
    workspace_id TEXT,
    workspace_version_id TEXT,
    outcome TEXT NOT NULL CHECK (outcome IN ('succeeded', 'denied', 'conflict', 'failed')),
    error_category TEXT,
    metadata_bytes_delta INTEGER NOT NULL DEFAULT 0,
    payload_bytes_delta INTEGER NOT NULL DEFAULT 0,
    summary_json JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (octet_length(summary_json::text) <= 2304),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    extra JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_lib_audit_actor_day ON "${AGORA_SCHEMA}"."library_audit_events" (tenant_id, actor_user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_lib_audit_expires ON "${AGORA_SCHEMA}"."library_audit_events" (expires_at);

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."library_quota_usage" (
    scope_key TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    user_id TEXT,
    utc_day DATE NOT NULL,
    daily_mutations_count INTEGER NOT NULL DEFAULT 0,
    daily_payload_writes_count INTEGER NOT NULL DEFAULT 0,
    retained_assets_count INTEGER NOT NULL DEFAULT 0,
    retained_collections_count INTEGER NOT NULL DEFAULT 0,
    retained_installations_count INTEGER NOT NULL DEFAULT 0,
    retained_releases_count INTEGER NOT NULL DEFAULT 0,
    retained_payload_bytes BIGINT NOT NULL DEFAULT 0,
    retained_total_bytes BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    extra JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_lib_quota_tenant ON "${AGORA_SCHEMA}"."library_quota_usage" (tenant_id);
