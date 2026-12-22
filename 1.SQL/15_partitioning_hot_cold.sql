-- ============================================================================
-- 15_partitioning_hot_cold.sql
-- Phase 2: Declarative Range Partitioning & Hot/Cold Storage Tiering
-- ============================================================================
-- Separates:
--   HOT  : driver_live_locations (1 row per driver, updated in place, GiST + partial index)
--   COLD : driver_locations_history (append-only, RANGE partitioned by week on recorded_at, BRIN index)
-- ============================================================================

-- 1. HOT TABLE: driver_live_locations (small, in-place UPSERT for real-time KNN dispatch)
CREATE TABLE IF NOT EXISTS driver_live_locations (
    driver_id INT PRIMARY KEY REFERENCES driver(driver_id) ON DELETE CASCADE,
    location geometry(Point, 4326) NOT NULL,
    speed_kmh NUMERIC(5,2) NOT NULL DEFAULT 0.00,
    is_available BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- GiST spatial R-tree index on live geometry
CREATE INDEX IF NOT EXISTS idx_driver_live_geom_gist
    ON driver_live_locations USING GIST (location);

-- Partial hot-path index covering only available riders
CREATE INDEX IF NOT EXISTS idx_driver_live_available_gist
    ON driver_live_locations USING GIST (location)
    WHERE is_available = TRUE;

-- Sync hot table from latest location_trace per driver
INSERT INTO driver_live_locations (driver_id, location, is_available, updated_at)
SELECT DISTINCT ON (lt.driver_id)
    lt.driver_id,
    lt.location,
    (d.status = 'AVAILABLE') AS is_available,
    lt.recorded_at
FROM location_trace lt
JOIN driver d ON d.driver_id = lt.driver_id
ORDER BY lt.driver_id, lt.recorded_at DESC
ON CONFLICT (driver_id) DO UPDATE SET
    location = EXCLUDED.location,
    is_available = EXCLUDED.is_available,
    updated_at = EXCLUDED.updated_at;

-- 2. COLD TABLE: driver_locations_history (declarative RANGE partitioning by week)
DROP TABLE IF EXISTS driver_locations_history CASCADE;
CREATE TABLE driver_locations_history (
    trace_id BIGINT GENERATED ALWAYS AS IDENTITY,
    driver_id INT NOT NULL,
    location geometry(Point, 4326) NOT NULL,
    speed_kmh NUMERIC(5,2) NOT NULL DEFAULT 0.00,
    recorded_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (trace_id, recorded_at)
) PARTITION BY RANGE (recorded_at);

-- Create 4 weekly partitions (covering 4 weeks of campus telemetry)
CREATE TABLE driver_locations_history_w1 PARTITION OF driver_locations_history
    FOR VALUES FROM ('2026-12-01 00:00:00+00') TO ('2026-12-08 00:00:00+00');
CREATE TABLE driver_locations_history_w2 PARTITION OF driver_locations_history
    FOR VALUES FROM ('2026-12-08 00:00:00+00') TO ('2026-12-15 00:00:00+00');
CREATE TABLE driver_locations_history_w3 PARTITION OF driver_locations_history
    FOR VALUES FROM ('2026-12-15 00:00:00+00') TO ('2026-12-22 00:00:00+00');
CREATE TABLE driver_locations_history_w4 PARTITION OF driver_locations_history
    FOR VALUES FROM ('2026-12-22 00:00:00+00') TO ('2026-12-29 00:00:00+00');

-- BRIN index on recorded_at (automatically propagated to every partition)
CREATE INDEX idx_hist_brin_recorded_at
    ON driver_locations_history USING BRIN (recorded_at) WITH (pages_per_range = 128);

-- Standard B-Tree index for direct disk-footprint comparison
CREATE INDEX idx_hist_btree_recorded_at
    ON driver_locations_history USING BTREE (recorded_at);

-- 3. Seed 80,000 append-only GPS pings evenly across the 4 weekly partitions
INSERT INTO driver_locations_history (driver_id, location, speed_kmh, recorded_at)
SELECT
    (g % 10) + 1,
    ST_SetSRID(ST_MakePoint(78.5370 + (random() * 0.013), 17.5200 + (random() * 0.006)), 4326),
    ROUND((random() * 25)::numeric, 2),
    TIMESTAMPTZ '2026-12-01 00:00:00+00' + ((g - 1) * INTERVAL '30 seconds')
FROM generate_series(1, 80000) AS g;

ANALYZE driver_live_locations;
ANALYZE driver_locations_history;

-- 4. Partition row distribution check
SELECT
    tableoid::regclass AS partition_name,
    COUNT(*) AS row_count,
    MIN(recorded_at) AS min_ts,
    MAX(recorded_at) AS max_ts
FROM driver_locations_history
GROUP BY tableoid
ORDER BY partition_name;

-- 5. Index size comparison (pg_size_pretty) across Hot/Cold tiers
SELECT
    'driver_locations_history (BRIN, all partitions)' AS index_target,
    pg_size_pretty(SUM(pg_relation_size(c.oid))) AS total_size
FROM pg_class c
JOIN pg_index i ON i.indexrelid = c.oid
JOIN pg_class t ON t.oid = i.indrelid
WHERE t.relname LIKE 'driver_locations_history_w%' AND c.relname LIKE '%brin%'
UNION ALL
SELECT
    'driver_locations_history (B-Tree, all partitions)',
    pg_size_pretty(SUM(pg_relation_size(c.oid)))
FROM pg_class c
JOIN pg_index i ON i.indexrelid = c.oid
JOIN pg_class t ON t.oid = i.indrelid
WHERE t.relname LIKE 'driver_locations_history_w%' AND c.relname LIKE '%btree%'
UNION ALL
SELECT
    'driver_live_locations (GiST spatial R-tree)',
    pg_size_pretty(pg_relation_size('idx_driver_live_geom_gist'))
UNION ALL
SELECT
    'driver_live_locations (Partial GiST available only)',
    pg_size_pretty(pg_relation_size('idx_driver_live_available_gist'));

-- 6. EXPLAIN (ANALYZE, BUFFERS): Prove Partition Pruning on Week 3 only
EXPLAIN (ANALYZE, BUFFERS)
SELECT driver_id, speed_kmh, recorded_at
FROM driver_locations_history
WHERE recorded_at >= '2026-12-16 00:00:00+00'
  AND recorded_at <  '2026-12-17 00:00:00+00';
