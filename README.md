# Global Feature Flag Evaluation System

A high-throughput, globally distributed feature flag evaluation architecture engineered to serve **1,000,000 evaluations/sec** (3M/sec burst) at **`<10 ms p99` evaluation latency**, **`<2 s p99` global configuration propagation**, and **zero regional downtime** under a complete cloud-region blackout.

> **Full Design Specification:** Read the complete engineering design, capacity math, schemas, failure walkthroughs, and runbooks in **[DESIGN.md](./DESIGN.md)**.

---

## Architecture at a Glance

- **Three Decoupled Planes for Zero-Downtime Isolation:** Separates the strongly consistent **Control Plane** (authoring, immutable audit log, monotonic versioning, Ed25519 signing), the geo-replicated **Distribution Plane** (CDC/outbox, multi-region event bus, CDN snapshot store, and 200 regional Edge Relays), and the **Data Plane** (50,000 in-memory SDKs)—ensuring Control Plane or regional network outages never interrupt flag evaluation.
- **In-Process Local Evaluation (`<1 ms p99`) with Deterministic Bucketing:** Application SDKs evaluate rules locally against a pre-compiled, double-buffered in-memory ruleset (`~24–32 MB` RAM) swapped via lock-free atomic pointers in `10–100 µs`, using cross-language **MurmurHash3** percentage bucketing (`hash(flag_key + ":" + salt + ":" + user_id) % 10000`) for globally consistent rollouts without cross-node coordination.
- **Sub-2s Global Propagation via Signed Incremental Deltas:** Instead of broadcasting `4.0 MB` uncompressed (`500 KB` Brotli L9–11) snapshots on every edit, the system streams **Ed25519-signed `1.0 KB` Brotli deltas** over persistent HTTP/2 gRPC/SSE streams (`2.0 Mb/relay` per edit; `~215 ms` p50 / `~1.0 s` p99 globally), with automatic ETag conditional polling (`304 Not Modified`) fallback for restricted proxies.
- **Multi-Region Failover & Stale-While-Revalidate Resilience:** During a full cloud-region blackout (e.g., `us-east-1` dark), SDKs continue serving uninterrupted from local memory while failing over via BGP Anycast/GeoDNS with 0–10s jitter onto the 150 surviving Edge Relays (`250 → 334 SDKs/relay`, `333 Kbps/relay` warm `since_revision` catch-up) and bootstrapping cold pods from local disk LKG cache or multi-region CDN snapshots (`33.3 Mbps/relay` worst-case).
- **Two-Tier Aggregated Telemetry Pipeline:** Replaces prohibitive raw event logging (`250 MB/s`, `21.6 TB/day`) with 60-second SDK counter flushes (`8.33 MB/s` compressed at edge) rolled up across the 200 Edge Relays (`16,667 rows/sec`, `0.33 MB/s` compressed centrally), reducing telemetry volume by `>250x` to `~95 GB/day`.

---

## System Architecture Diagram

```mermaid
flowchart TD
    subgraph CP ["Control Plane (Authoring, Versioning & Signing)"]
        UI["Admin UI / CLI / Terraform"]
        API["Flag Authoring API (RBAC, Schema & Cycle Validation)"]
        DB["Primary Transactional DB (Flags, Segments, Audit Log, Monotonic Revision, Outbox)"]
        COMP["Ruleset Compiler & Ed25519 Signer (Brotli L9-11 Snapshot 500 KB + Delta 1 KB)"]
    end

    subgraph DP ["Distribution Plane (Global Replication & Edge Fan-Out)"]
        CDC["CDC / Transactional Outbox Publisher"]
        BUS["Global Multi-Region Event Bus (Geo-Replicated Streams)"]
        OBJ["Multi-Region Snapshot Store & CDN (Signed Brotli Snapshots 500 KB)"]
        subgraph REG ["4 Active Cloud Regions (50 Relays/Region = 200 Edge Relays)"]
            RELAY["Regional Edge Relays (RAM Snapshot + Delta Ring Buffer, 250 SDKs/Relay)"]
        end
        TEL["Central Telemetry Pipeline (ClickHouse / BigQuery ~95 GB/day)"]
    end

    subgraph DATA ["Data Plane (50,000 Application SDK Instances)"]
        SDK["In-Memory SDK (Ed25519 Verify, Atomic Double-Buffer, Local Evaluator ~10-100 us)"]
        LKG["Local Disk LKG Snapshot Cache (Cold-Start & Outage Fallback)"]
        APP["Host Application Service (1M-3M evals/sec, sub-10ms p99)"]
    end

    UI -->|"Flag / Kill-Switch Edit"| API
    API -->|"ACID Txn: State + Audit + Outbox"| DB
    DB -->|"Ordered Outbox Stream"| CDC
    CDC -->|"Compile & Sign Revision N"| COMP
    COMP -->|"Signed 1 KB Delta"| BUS
    COMP -->|"Signed 500 KB Brotli Snapshot"| OBJ
    BUS -->|"Inter-Region Push (100-250 ms)"| RELAY
    OBJ -.->|"Bootstrap / Gap Recovery"| RELAY
    OBJ -.->|"Cold-Start Bootstrap (CDN)"| SDK
    RELAY -->|"Persistent SSE/gRPC Delta Stream (2 Mb/relay)"| SDK
    SDK <-->|"Persist / Reload LKG"| LKG
    APP -->|"In-Process evaluate(flag, ctx)"| SDK
    SDK -->|"Tier-1 60s Summary Flush (8.3 MB/s)"| RELAY
    RELAY -->|"Tier-2 60s Roll-Up (0.93 MB/s)"| TEL
```

---

## Core Targets & Capacity Envelope

| Metric | Target / Steady State | Burst / Failover Bound |
| :--- | :--- | :--- |
| **Global Evaluation Throughput** | 1,000,000 evals/sec | 3,000,000 evals/sec (3x burst) |
| **Evaluation Latency** | `< 10 ms` p99 (`~10–100 µs` actual) | `< 1 ms` p99 at 600 evals/sec hot-spot SDK |
| **Global Config Propagation** | `< 2 s` p99 (`~215 ms` p50, `~1.0 s` p99) | `26.7 Mbps/relay` at 10 writes/sec (N-1) |
| **Ruleset Payload (2,000 flags)** | `4.0 MB` raw / `500 KB` Brotli (8:1) | `1.0 KB` Brotli per incremental delta |
| **Fleet & Edge Topology** | 200 relays → 50,000 SDKs (`250/relay`) | 150 relays (`334/relay`) under full region loss |
| **Central Telemetry Storage** | `~95 GB/day` (`~2.85 TB/month`) | `~285 GB/day` at 3x headroom |

---

## Design Document Contents ([DESIGN.md](./DESIGN.md))

1. [Executive Summary & Goals](./DESIGN.md#1-executive-summary--goals)
2. [Back-of-the-Envelope Capacity Estimation](./DESIGN.md#2-back-of-the-envelope-capacity-estimation)
3. [High-Level System Architecture](./DESIGN.md#3-high-level-system-architecture)
4. [Data Model & Deterministic Evaluation Engine](./DESIGN.md#4-data-model--deterministic-evaluation-engine)
5. [Read Path & Write Propagation Sequence](./DESIGN.md#5-read-path--write-propagation-sequence)
6. [Multi-Region Resilience & Disaster Recovery](./DESIGN.md#6-multi-region-resilience--disaster-recovery)
7. [Trade-offs & Alternative Designs](./DESIGN.md#7-trade-offs--alternative-designs)
8. [Observability, Security & Operational Runbook](./DESIGN.md#8-observability-security--operational-runbook)


---

## Local Evaluation PoC Benchmark (`poc/benchmark.py`)

[poc/benchmark.py](./poc/benchmark.py) is a **zero-dependency Python 3.9+ benchmark** that validates our in-memory local evaluation engine and `<10 ms p99` latency design:

- Generates and compiles a **2,000-flag JSON ruleset** (`~4.08 MB` uncompressed, `~2.04 KB/flag`) into read-optimized native indexes (`O(1)` target maps, clause sets, parsed SemVer tuples).
- Executes **100,000 evaluations** across prerequisites, explicit targets, segment matching, attribute rules, and a pure-Python **MurmurHash3 (`x86_32`, seed `0`)** bucketing implementation (`hash(flag_key + ":" + salt + ":" + user_id) % 10000`).
- Verifies MurmurHash3 reference test vectors, cross-run determinism, 25% rollout uniformity, and reports `p50` / `p95` / `p99` / `p99.9` latency in microseconds.

### How to Run

```bash
# Default: 2,000 flags, 100,000 evaluations (requires Python 3.9+, no pip installs)
python3 poc/benchmark.py

# Optional custom parameters
python3 poc/benchmark.py --flags 2000 --evals 100000 --seed 42
```

### Sample Output

```text
========================================================================
Global Feature Flag Local Evaluation PoC Benchmark (Zero Dependencies)
========================================================================
Ruleset Flags        : 2,000
Uncompressed JSON    : 4.08 MB (2.04 KB/flag)
Parse + Compile Time : 44.82 ms (background thread, off read path)
------------------------------------------------------------------------
Evaluations Executed : 100,000 in 0.641 s (156,053 evals/sec, 1 thread)
Latency Mean         : 6.20 us
Latency p50          : 6.83 us
Latency p95          : 7.71 us
Latency p99          : 13.96 us  (0.0140 ms)
Latency p99.9        : 18.46 us  (0.0185 ms)
Latency Max          : 90.62 us
------------------------------------------------------------------------
Determinism Check    : PASS (1,000/1,000 identical repeat evaluations)
Bucketing Uniformity : 25.00% target -> 24.97% observed across 100,000 users
SLO Validation       : PASS (p99 13.96 us << 10,000 us / 10 ms target)
========================================================================
```
