-- Created-time list order follows the first business event, independently of write time.
-- Additive and retry-safe. The migration runner executes these outside a transaction.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_journeys_tenant_env_first_occurred_journey
    ON trade_journey_projection.journeys (tenant_id, environment, first_occurred_at DESC, journey_id DESC);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_journeys_tenant_env_status_first_occurred_journey
    ON trade_journey_projection.journeys (tenant_id, environment, status, first_occurred_at DESC, journey_id DESC);
