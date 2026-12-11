-- 002_agora_plugin_runtime_records.sql
-- SD_FREEZE_PLUGIN_RUNTIME v2.3 §5.1 (D1 BE governance): canonical plugin
-- proposal, review, release-state, audit, and daily ordinary-mutation quota tables.
-- Applied by trading_room/library_pg.run_migrations(); ${AGORA_SCHEMA} is replaced
-- with the validated schema name. Fully idempotent (IF NOT EXISTS everywhere).
-- Never modifies Library-owned 001_agora_library_and_idempotency.sql.

CREATE SCHEMA IF NOT EXISTS "${AGORA_SCHEMA}";

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."widget_plugin_proposals" (
    proposal_id TEXT PRIMARY KEY CHECK (char_length(proposal_id) BETWEEN 1 AND 128),
    plugin_id TEXT NOT NULL CHECK (plugin_id ~ '^[a-z][a-z0-9_.-]{0,63}$'),
    plugin_version TEXT NOT NULL CHECK (plugin_version ~ '^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$'),
    widget_type TEXT NOT NULL CHECK (char_length(widget_type) BETWEEN 1 AND 128),
    host_api_version TEXT NOT NULL CHECK (char_length(host_api_version) BETWEEN 1 AND 64),
    source_repo TEXT NOT NULL CHECK (char_length(source_repo) BETWEEN 1 AND 256),
    source_pr_ref TEXT NOT NULL CHECK (char_length(source_pr_ref) BETWEEN 1 AND 256),
    source_commit_sha CHAR(40) NOT NULL CHECK (source_commit_sha ~ '^[a-f0-9]{40}$'),
    source_digest TEXT NOT NULL CHECK (source_digest ~ '^sha256:[a-f0-9]{64}$'),
    build_recipe_digest TEXT NOT NULL CHECK (build_recipe_digest ~ '^sha256:[a-f0-9]{64}$'),
    artifact_digest TEXT NOT NULL CHECK (artifact_digest ~ '^sha256:[a-f0-9]{64}$'),
    artifact_manifest JSONB NOT NULL CHECK (octet_length(artifact_manifest::text) <= 131072),
    required_data_sources TEXT[] NOT NULL DEFAULT '{}',
    allowed_interactions TEXT[] NOT NULL DEFAULT '{}',
    sensitivity TEXT NOT NULL CHECK (sensitivity IN ('public_market', 'user_private', 'broker_sensitive', 'restricted')),
    proposer_id TEXT NOT NULL CHECK (char_length(proposer_id) BETWEEN 1 AND 128),
    review_status TEXT NOT NULL CHECK (review_status IN ('submitted', 'in_review', 'approved', 'rejected', 'superseded')),
    reviewer_id TEXT CHECK (reviewer_id IS NULL OR char_length(reviewer_id) BETWEEN 1 AND 128),
    review_decision_ref TEXT CHECK (review_decision_ref IS NULL OR char_length(review_decision_ref) BETWEEN 1 AND 256),
    ci_evidence_refs TEXT[] NOT NULL DEFAULT '{}' CHECK (cardinality(ci_evidence_refs) <= 8),
    review_notes TEXT NOT NULL DEFAULT '' CHECK (char_length(review_notes) <= 2000),
    metadata_bytes INTEGER NOT NULL CHECK (metadata_bytes BETWEEN 1 AND 16384),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    reviewed_at TIMESTAMPTZ,
    prunable_after TIMESTAMPTZ,
    CHECK (source_digest <> artifact_digest),
    CHECK ((review_status IN ('approved', 'rejected') AND reviewer_id IS NOT NULL AND reviewed_at IS NOT NULL)
        OR (review_status NOT IN ('approved', 'rejected'))),
    UNIQUE (plugin_id, plugin_version, artifact_digest)
);
CREATE INDEX IF NOT EXISTS idx_wpp_plugin_ver ON "${AGORA_SCHEMA}"."widget_plugin_proposals" (plugin_id, plugin_version);
CREATE INDEX IF NOT EXISTS idx_wpp_status_updated ON "${AGORA_SCHEMA}"."widget_plugin_proposals" (review_status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_wpp_prunable ON "${AGORA_SCHEMA}"."widget_plugin_proposals" (prunable_after) WHERE prunable_after IS NOT NULL;

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."widget_plugin_release_state" (
    plugin_id TEXT NOT NULL CHECK (plugin_id ~ '^[a-z][a-z0-9_.-]{0,63}$'),
    plugin_version TEXT NOT NULL CHECK (plugin_version ~ '^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$'),
    widget_type TEXT NOT NULL CHECK (char_length(widget_type) BETWEEN 1 AND 128),
    artifact_digest TEXT NOT NULL CHECK (artifact_digest ~ '^sha256:[a-f0-9]{64}$'),
    source_digest TEXT NOT NULL CHECK (source_digest ~ '^sha256:[a-f0-9]{64}$'),
    build_recipe_digest TEXT NOT NULL CHECK (build_recipe_digest ~ '^sha256:[a-f0-9]{64}$'),
    host_api_version TEXT NOT NULL CHECK (char_length(host_api_version) BETWEEN 1 AND 64),
    registry_version TEXT NOT NULL CHECK (registry_version ~ '^widget_registry\.v[1-9][0-9]*$'),
    registry_checksum TEXT NOT NULL CHECK (registry_checksum ~ '^sha256:[a-f0-9]{64}$'),
    artifact_manifest JSONB NOT NULL CHECK (octet_length(artifact_manifest::text) <= 131072),
    proposal_id TEXT REFERENCES "${AGORA_SCHEMA}"."widget_plugin_proposals"(proposal_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    evidence_refs TEXT[] NOT NULL DEFAULT '{}' CHECK (cardinality(evidence_refs) <= 8),
    state TEXT NOT NULL CHECK (state IN ('reviewed', 'active', 'deprecated', 'revoked')),
    state_revision BIGINT NOT NULL DEFAULT 1 CHECK (state_revision >= 1),
    reason_code TEXT CHECK (reason_code IS NULL OR char_length(reason_code) BETWEEN 1 AND 64),
    revocation_reason TEXT CHECK (revocation_reason IS NULL OR char_length(revocation_reason) <= 512),
    revoked_at TIMESTAMPTZ,
    revoked_by TEXT CHECK (revoked_by IS NULL OR char_length(revoked_by) BETWEEN 1 AND 128),
    updated_by TEXT NOT NULL CHECK (char_length(updated_by) BETWEEN 1 AND 128),
    record_bytes INTEGER NOT NULL CHECK (record_bytes BETWEEN 1 AND 16384),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (plugin_id, plugin_version),
    CHECK (source_digest <> artifact_digest),
    CHECK ((state = 'revoked' AND revoked_at IS NOT NULL AND revoked_by IS NOT NULL)
        OR (state <> 'revoked' AND revoked_at IS NULL AND revoked_by IS NULL))
);
CREATE INDEX IF NOT EXISTS idx_wprs_state ON "${AGORA_SCHEMA}"."widget_plugin_release_state" (state, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_wprs_registry ON "${AGORA_SCHEMA}"."widget_plugin_release_state" (registry_version, plugin_id, plugin_version);
CREATE INDEX IF NOT EXISTS idx_wprs_revoked ON "${AGORA_SCHEMA}"."widget_plugin_release_state" (plugin_id, plugin_version) WHERE state = 'revoked';

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."widget_plugin_release_audit" (
    audit_id TEXT PRIMARY KEY CHECK (char_length(audit_id) BETWEEN 1 AND 128),
    plugin_id TEXT NOT NULL CHECK (plugin_id ~ '^[a-z][a-z0-9_.-]{0,63}$'),
    plugin_version TEXT NOT NULL CHECK (plugin_version ~ '^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$'),
    action TEXT NOT NULL CHECK (action IN (
        'proposal_submitted',
        'proposal_reviewed',
        'release_created',
        'release_activated',
        'release_deprecated',
        'release_revoked'
    )),
    from_state TEXT CHECK (from_state IS NULL OR char_length(from_state) BETWEEN 1 AND 64),
    to_state TEXT NOT NULL CHECK (char_length(to_state) BETWEEN 1 AND 64),
    state_revision BIGINT NOT NULL CHECK (state_revision >= 0),
    actor_id TEXT NOT NULL CHECK (char_length(actor_id) BETWEEN 1 AND 128),
    reason_code TEXT CHECK (reason_code IS NULL OR char_length(reason_code) BETWEEN 1 AND 64),
    evidence_refs TEXT[] NOT NULL DEFAULT '{}' CHECK (cardinality(evidence_refs) <= 8),
    summary_json JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (octet_length(summary_json::text) <= 2048),
    record_bytes INTEGER NOT NULL CHECK (record_bytes BETWEEN 1 AND 2048),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_wpra_plugin ON "${AGORA_SCHEMA}"."widget_plugin_release_audit" (plugin_id, plugin_version, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_wpra_action_day ON "${AGORA_SCHEMA}"."widget_plugin_release_audit" (action, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_wpra_expires ON "${AGORA_SCHEMA}"."widget_plugin_release_audit" (expires_at) WHERE expires_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS "${AGORA_SCHEMA}"."widget_plugin_mutation_quota" (
    utc_day DATE PRIMARY KEY,
    ordinary_mutations_count INTEGER NOT NULL DEFAULT 0 CHECK (ordinary_mutations_count BETWEEN 0 AND 100),
    revocation_transitions_count INTEGER NOT NULL DEFAULT 0 CHECK (revocation_transitions_count >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
