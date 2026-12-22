# Interview Notes — Spatiotemporal Logistics Engine

Key database-internals answers backed by verified benchmarks from `1.SQL/15_partitioning_hot_cold.sql` and `benchmarks/concurrency_dispatch_bench.py`.

## 1. Why GiST (R-tree) beats B-Tree for 2D spatial queries (`ST_DWithin`, `ST_Contains`)
Standard B-Trees impose a strict 1D total ordering, so indexing `(longitude, latitude)` only narrows one axis efficiently and degrades on bounding-box containment or nearest-neighbor (`<->`) searches. PostgreSQL's **GiST** builds a balanced 2D R-tree over Minimum Bounding Rectangles (MBRs), allowing `ST_Contains`, `ST_DWithin`, and KNN dispatch lookups to prune entire spatial subtrees in logarithmic steps instead of scanning every driver coordinate.

## 2. Why BRIN beats B-Tree for append-only GPS telemetry
Because `driver_locations_history` is written chronologically, `recorded_at` is naturally correlated with physical heap order. **BRIN** stores only the min/max timestamp summary per block range (`pages_per_range = 128`) rather than one index entry per row. Across the 4 weekly partitions (`80,000` seeded GPS rows):
- **BRIN:** `96 kB` across 4 partition indexes
- **B-Tree:** `4352 kB` across 8 indexes (PK + secondary)

That minimal footprint keeps telemetry indexes resident in RAM with negligible write amplification during continuous GPS ingestion.

## 3. How declarative weekly range partitioning + pruning keeps time queries fast
`driver_locations_history` is declaratively range-partitioned by week on `recorded_at` (`w1`–`w4`, with `20,160` rows in `w1`/`w2`/`w3` and `19,520` in `w4`). When a query filters to a specific day inside Week 3 (Dec 16–17), PostgreSQL's planner skips `w1`, `w2`, and `w4` entirely:
- **Plan:** `Index Scan using driver_locations_history_w3_recorded_at_idx1 on driver_locations_history_w3`
- **Rows returned:** `2880`
- **Buffer reads:** `shared hit=41` (planning: `shared hit=30`)
- **Timing:** `0.104 ms` planning / **`0.533 ms`** execution

## 4. Why `FOR UPDATE SKIP LOCKED` beat Optimistic Locking and `SERIALIZABLE`
Under high contention (**60 concurrent dispatcher workers** competing for **60 `READY` orders** in `campus_delivery`):

| Strategy | Unique Orders | Total Claims | Double-Dispatches | Conflicts/Retries | Throughput (tx/sec) | Avg Latency (ms) | p95 Latency (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|
| Naive `SELECT+UPDATE` | 4 | 60 | **56** | 0 | 157.3 | 129.5 | 226.6 |
| Optimistic Locking | 25 | 25 | **0** | 695 | 44.9 | 338.3 | 453.1 |
| `SERIALIZABLE` | 19 | 19 | **0** | 743 | 42.6 | 282.6 | 365.8 |
| **`FOR UPDATE SKIP LOCKED`** | **60** | **60** | **0** | **0** | **318.1** | **50.8** | **69.5** |

- **Naive `SELECT+UPDATE`** reads stale rows and overwrites concurrently, producing **56 double-dispatches**.
- **Optimistic Locking** and **`SERIALIZABLE`** prevent double-dispatches, but every worker tries to grab the *same* top `READY` order—triggering **695** missed-version retries and **743** `40001` serialization aborts, respectively, collapsing throughput below `45 tx/sec`.
- **`FOR UPDATE SKIP LOCKED`** turns the table into a lock-free work queue: if row 1 is already locked by another worker, PostgreSQL immediately skips to row 2 with zero blocking, zero retries, `60/60` unique assignments, and roughly **7x higher throughput** (`318.1 tx/sec`).

## 5. How hot/cold tiering prevents index bloat and vacuum churn
Mixing frequent in-place driver coordinate updates with append-only GPS history in one table forces autovacuum to churn over massive historical indexes and bloats the GiST R-tree used for real-time dispatch. Splitting the workload fixes both:
- **Hot table (`driver_live_locations`):** One row per active driver updated via `UPSERT`, keeping the **GiST spatial R-tree** (`8192 bytes`) and **partial GiST available-rider index** (`8192 bytes`) tiny and memory-resident.
- **Cold table (`driver_locations_history`):** Strictly append-only, partitioned weekly, and indexed with **BRIN** (`96 kB`), so old partitions become immutable, easy to archive/drop, and free from repeated vacuum overhead.
