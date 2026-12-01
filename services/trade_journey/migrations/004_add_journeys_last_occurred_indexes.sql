-- List order follows business events, independently of projector replay/write time.
-- Additive and retry-safe. The existing migration runner executes these outside a transaction.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_journeys_tenant_env_last_occurred_journey
    ON trade_journey_projection.journeys (tenant_id, environment, last_occurred_at DESC, journey_id DESC);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_journeys_tenant_env_status_last_occurred_journey
    ON trade_journey_projection.journeys (tenant_id, environment, status, last_occurred_at DESC, journey_id DESC);
