# Architecture — Hot/Cold Spatiotemporal Engine

```text
                ┌──────────────────────────────────────────┐
                │   GPS Telemetry Stream (GeoLife / App)   │
                └────────────────────┬─────────────────────┘
                                     │
                 ┌───────────────────┴───────────────────┐
                 ▼                                       ▼
┌─────────────────────────────────┐     ┌──────────────────────────────────┐
│  HOT TIER (In-Place UPSERT)     │     │  COLD TIER (Append-Only History) │
│  geolife_live_locations         │     │  geolife_telemetry_history       │
│  driver_live_locations          │     │  driver_locations_history        │
│                                 │     │                                  │
│  • 1 row per active user/driver │     │  • Declarative RANGE Partitioned │
│  • GiST R-tree (8 kB)           │     │    by week on recorded_at        │
│  • Partial GiST (active only)   │     │  • BRIN (912 kB / 38 partitions) │
└────────────────┬────────────────┘     └──────────────────────────────────┘
                 │
                 ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  CONCURRENT DISPATCH QUEUE (PostgreSQL MVCC + Row-Level Locking)         │
│  SELECT ... WHERE status = 'READY' ORDER BY order_id                     │
│  FOR UPDATE SKIP LOCKED LIMIT 1;                                         │
│  -> 60/60 unique orders | 0 double-dispatches | 0 retries | 318.1 tx/sec │
└──────────────────────────────────────────────────────────────────────────┘
```
