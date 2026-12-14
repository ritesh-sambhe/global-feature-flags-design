# Global Feature Flag Evaluation System — Design Document

## 1. Executive Summary & Goals

### 1.1 Executive Summary

Modern software delivery requires decoupling code deployments from feature releases. A **Global Feature Flag Evaluation System** enables engineering and product teams to safely roll out features, execute targeted percentage rollouts, run controlled experiments, and trigger global kill-switches in real time without redeploying application binaries.

At global scale—serving **1,000,000 evaluations per second** across **50,000 SDK instances** behind **200 regional edge relays**—naive request-response evaluation architectures break down due to cross-network tail latency, central control-plane bottlenecks, and regional blast-radius risk. This document establishes the system requirements, back-of-the-envelope capacity bounds, and (in subsequent sections) the distributed architecture required to deliver ultra-low-latency local evaluation, sub-2-second global configuration propagation, and zero regional downtime under full cloud-region failure.

### 1.2 Quantitative Goals & SLOs

| Dimension | Target / Constraint | Design Envelope & Notes |
| :--- | :--- | :--- |
| **Global Evaluation Throughput** | **1,000,000 evals/sec** (steady state) | **3,000,000 evals/sec** with 3x burst headroom |
| **Evaluation Latency** | **< 10 ms p99** | Measured end-to-end at SDK call site (`evaluate(flag, context)`) |
| **Global Config Propagation** | **< 2 s p99** | Measured from control-plane commit to ruleset activation across all connected SDKs globally |
| **Regional Fault Tolerance** | **Zero regional downtime** | Must survive the sudden, complete loss of an entire cloud region without evaluation errors or service interruption |
| **Active Ruleset Scale** | **2,000 feature flags** | Includes targeting rules, segments, percentage rollouts, prerequisites, and variations |
| **Distribution Topology** | **200 regional edge relays** → **50,000 SDK instances** | Two-tier fan-out separating origin control plane from application fleet |

### 1.3 Functional & Non-Functional Requirements

**Functional Requirements**
1. **Deterministic Flag Evaluation:** Support boolean and multivariate flags with attribute-based targeting rules, reusable user/account segments, prerequisites, and consistent percentage bucketing (deterministic hashing so identical `(flag, salt, entityKey)` inputs yield identical results everywhere).
2. **Real-Time Configuration Updates:** Propagate flag creations, targeting edits, and emergency kill-switches globally within the `<2s p99` SLO.
3. **Versioned State & Bootstrap:** Support both full ruleset bootstrapping for newly started SDK instances and monotonic, ordered incremental updates for connected instances.
4. **Evaluation Telemetry & Auditability:** Collect evaluation counts per `(flag, version, variation)` for rollout monitoring, stale-flag detection, and optional sampled exposure events for experimentation—without adding synchronous latency to the evaluation path.

**Non-Functional Requirements**
1. **Zero-Downtime Regional Resiliency:** Local evaluations must continue uninterrupted even if all network connectivity to regional relays or the control plane is severed (fail-open to last known good ruleset; deterministic fallback defaults on cold-start failure). Surviving regions must seamlessly absorb displaced SDK connections during a full region outage.
2. **Sub-10ms Tail Latency Independence:** Evaluation latency must be decoupled from network RTT, garbage-collection pauses in remote services, and control-plane write spikes.
3. **Bounded SDK Resource Overhead:** Memory, CPU, and network usage inside host application processes must remain minimal and predictable (e.g., tens of MB of RAM, negligible CPU per evaluation, lock-free reads during ruleset swaps).
4. **Integrity & Security:** All ruleset payloads and deltas must be authenticated and integrity-verified (e.g., TLS + cryptographic signatures/checksums) to prevent tampered evaluations.

### 1.4 Non-Goals (Scope Boundaries)

- **Full Experimentation Analytics Engine:** Statistical significance testing, causal inference, and warehouse BI dashboards are downstream consumers of our telemetry stream, not core responsibilities of the flag evaluation plane.
- **Persistent User Profile Store:** The system evaluates rules against caller-supplied evaluation contexts; it does not serve as a general-purpose user database.
- **Control-Plane UI/UX Design:** Administrative web workflows and RBAC approval UIs are treated as upstream clients of the Control Plane API.

---

## 2. Back-of-the-Envelope Capacity Estimation

Before designing the architecture, we quantify throughput, payload sizes, fan-out bandwidth, and telemetry ingestion bounds. These numbers directly constrain the protocol, compression, caching, and topology choices.

### 2.1 Conventions & Baseline Assumptions

- **Units:** Decimal SI units are used consistently for storage and networking: `1 KB = 1,000 B`, `1 MB = 1,000 KB`, `1 GB = 1,000 MB`, and `1 Byte = 8 bits` (`1 MB/s = 8 Mbps`).
- **Regional Distribution:** Assume **4 active cloud regions** with **50 regional edge relays per region** (`200 relays` total). Under an **N-1 full region failure**, 1 region (50 relays, 25% of capacity) is lost, leaving **150 surviving relays** to absorb all **50,000 SDK instances** (+33.3% load per surviving relay). *(Sensitivity note: in a 3-region deployment, losing 1 region leaves ~133 relays, a +50% load shift.)*
- **Flag Composition:** Each of the **2,000 flags** represents a production flag with metadata, variations, targeting clauses, percentage rollouts, and target/segment references.
- **Telemetry Flush Cadence:** SDKs aggregate evaluation metrics in memory and flush every **60 seconds** with random jitter to prevent synchronized bursts.

---

### 2.2 Read QPS & 3x Burst Headroom

#### Global & Per-Instance Evaluation QPS

| Metric | Steady State (1x) | Burst Headroom (3x) | Notes |
| :--- | ---: | ---: | :--- |
| **Global Evaluation QPS** | 1,000,000 evals/sec | **3,000,000 evals/sec** | Total `evaluate()` calls across fleet |
| **Daily Evaluation Volume** | 86.4 billion / day | 259.2 billion / day | `1M × 86,400 s/day` |
| **Monthly Evaluation Volume (30d)** | 2.59 trillion / month | 7.78 trillion / month | Long-term audit/capacity reference |
| **Mean QPS per SDK Instance (50,000 SDKs)** | 20 evals/sec | **60 evals/sec** | `Global QPS / 50,000` |
| **Hot-Spot SDK Instance (10x skew)** | 200 evals/sec | **600 evals/sec** | High-traffic gateway/API pods |

**Key Implication for `<10ms p99` Latency:**
Making a remote network RPC for `3,000,000 evals/sec` is both latency-prohibitive (cross-AZ/regional RTT + serialization + queuing routinely breaches 10ms at p99) and cost-prohibitive. By contrast, evaluating a flag locally inside the SDK against an in-memory ruleset takes **~10–100 µs** (0.01–0.1 ms). Even a skewed hot-spot SDK handling `600 evals/sec` consumes `<6%` of a single CPU core and easily meets `<10ms p99` with two orders of magnitude of safety margin.

#### Relay Connection Density & Failover Read QPS

Because evaluations execute locally inside SDKs, **edge relays do not serve per-evaluation read QPS**; instead, they maintain persistent streaming connections and serve bootstrap/catch-up config reads:

| Metric | Normal (200 Relays) | N-1 Region Failure (150 Relays) |
| :--- | ---: | ---: |
| **Concurrent SDK Streams per Relay** | 250 SDKs / relay | **334 SDKs / relay** (+33.3%) |
| **Steady Pod Churn Bootstrap Rate** *(4h avg pod TTL)* | 3.5 cold starts/sec globally (~0.02/s per relay) | 3.5 cold starts/sec globally (~0.02/s per relay) |
| **Failover Reconnect Rate** *(12,500 displaced SDKs, 10s jitter)* | N/A | **1,250 req/sec globally** (~8.3 req/sec per relay) |

---

### 2.3 Ruleset Payload Sizes (2,000 Flags: Uncompressed vs. Brotli)

#### Per-Flag Uncompressed JSON Breakdown

A representative feature flag definition in JSON contains:

| Component | Est. Size (Bytes) | Contents |
| :--- | ---: | :--- |
| Metadata & Control Fields | 300 B | `key`, `version`, `enabled`, `salt`, `prerequisites`, `fallthrough`, `offVariation`, timestamps |
| Variations | 250 B | Avg 3 variations (boolean, string, or small JSON payloads) |
| Targeting Rules | 1,000 B | Avg 4 rules × ~250 B (clauses, attribute names, operators, value arrays, rollout weights) |
| Explicit Targets & Segment Refs | 450 B | Individual entity overrides and referenced segment keys |
| **Total per Flag (Uncompressed)** | **2,000 B (2.0 KB)** | Representative production average *(typical range: 1.5–2.5 KB)* |

#### Full Ruleset Snapshot vs. Single-Flag Incremental Delta

Structured JSON rulesets exhibit high structural repetition (`"clauses"`, `"attribute"`, `"op"`, `"values"`, `"variation"`, `"rollout"`). Because a snapshot is **compressed once at publish time** and fanned out to 50,000 consumers, the control plane can use high-effort **Brotli (levels 9–11)** (~50–150 ms one-time CPU cost), routinely achieving **~8:1 compression** (87.5% reduction) on repetitive JSON. For high-entropy targeting payloads or fast dynamic compression (levels 4–6), **~5:1** (80% reduction) provides a conservative upper bound.

| Payload Type | Uncompressed Size | Brotli (Optimized, L9–11) | Brotli (Conservative, L4–6) | Notes |
| :--- | ---: | ---: | ---: | :--- |
| **Full Ruleset (2,000 flags)** | **4.0 MB** (`4,000 KB`) | **500 KB** (`0.5 MB`, 8:1) | **800 KB** (`0.8 MB`, 5:1) | Includes ~5–10 KB manifest envelope |
| **Single-Flag Delta (1 flag)** | **2.2 KB** | **1.0 KB** (~2.2:1) | **1.2 KB** (~1.8:1) | Lower ratio on small payloads; ~0.75 KB with shared Brotli dict |

#### SDK In-Memory Footprint

Parsed JSON structs/ASTs typically expand **3x–4x** in managed runtimes (JVM, Node.js, Python, Go):
- Active ruleset in RAM: `4.0 MB × 3 ≈ 12 MB` (up to `~16 MB`).
- With **double-buffering** (building the new ruleset version before an atomic pointer swap so concurrent readers never block): **~24–32 MB peak RAM** per SDK instance—well within acceptable microservice memory overhead.

---

### 2.4 Global Fan-Out Bandwidth (200 Edge Relays & 50,000 SDKs)

To meet the **`<2s p99` global propagation** SLO, we budget **≤ 1.0 second** for wire transfer across both fan-out tiers (reserving the remaining ~1.0s for control-plane DB commit, ruleset compilation/Brotli compression, inter-region WAN RTT of ~100–250 ms, and SDK atomic swap).

#### Scenario A: Naive Full-Snapshot Fan-Out (Single Config Publish, 1s Transfer Window)

| Tier | Fan-Out Count | Uncompressed (`4.0 MB`) | Brotli (`0.5 MB` @ 8:1) | Brotli Conservative (`0.8 MB` @ 5:1) |
| :--- | ---: | ---: | ---: | ---: |
| **Tier 1: Origin → Edge Relays** | 200 relays | 800 MB (**6.4 Gbps**) | 100 MB (**800 Mbps**) | 160 MB (**1.28 Gbps**) |
| **Tier 2: Global Edge Egress** | 50,000 SDKs | 200 GB (**1.6 Tbps**) | 25 GB (**200 Gbps**) | 40 GB (**320 Gbps**) |
| **Tier 2: Per Edge Relay (Normal)** | 250 SDKs | 1.0 GB (**8.0 Gbps/relay**) | 125 MB (**1.0 Gbps/relay**) | 200 MB (**1.6 Gbps/relay**) |
| **Tier 2: Per Edge Relay (N-1 Failover)** | 334 SDKs | 1.34 GB (**10.7 Gbps/relay**) | 167 MB (**1.34 Gbps/relay**) | 267 MB (**2.14 Gbps/relay**) |

> **Verdict on Full-Snapshot Broadcast:** Pushing full snapshots on every config change is untenable. Uncompressed pushes immediately saturate 10 Gbps NICs on a single flag toggle. Even with 8:1 Brotli, a burst of 10 flag publishes/sec demands **10–13.4 Gbps per relay** and **2.0 Tbps globally**, violating the `<2s` propagation budget due to TCP queue buildup. **Full Brotli snapshots must be reserved strictly for cold-start bootstrapping and out-of-sync recovery.**

#### Scenario B: Incremental Delta Fan-Out (Single-Flag Change over Persistent Streams)

| Tier | Fan-Out Count | Uncompressed (`2.2 KB`) | Brotli (`1.0 KB`) | Burst: 10 Publishes/sec (Brotli) |
| :--- | ---: | ---: | ---: | ---: |
| **Tier 1: Origin → Edge Relays** | 200 relays | 440 KB (**3.52 Mb**) | 200 KB (**1.6 Mb**) | **16 Mbps** |
| **Tier 2: Global Edge Egress** | 50,000 SDKs | 110 MB (**880 Mb**) | 50 MB (**400 Mb**) | **4.0 Gbps** |
| **Tier 2: Per Edge Relay (Normal)** | 250 SDKs | 550 KB (**4.4 Mb**) | 250 KB (**2.0 Mb**) | **20 Mbps/relay** |
| **Tier 2: Per Edge Relay (N-1 Failover)** | 334 SDKs | 735 KB (**5.88 Mb**) | 334 KB (**2.67 Mb**) | **26.7 Mbps/relay** |

> **Verdict on Delta Streaming:** Switching steady-state propagation to Brotli-compressed incremental deltas reduces fan-out bandwidth by **500x** compared to compressed full snapshots (and **4,000x** compared to uncompressed snapshots). Even under a **10 publishes/sec burst during an N-1 regional outage**, each relay uses only **26.7 Mbps** (<0.3% of a 10 Gbps NIC).

#### Scenario C: Cold-Start Churn & N-1 Regional Failover Reconnect Storm

| Event | Displaced / Cold SDKs | Payload | Total Transfer | Bandwidth (Global) | Bandwidth (Per Surviving Relay) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **Steady Pod Churn** *(50k pods, 4h avg lifetime)* | 3.5 SDKs/sec | 500 KB Brotli snapshot | 1.75 MB/sec | **14 Mbps** | **70 Kbps** (200 relays) |
| **N-1 Failover — Warm Reconnect** *(SDK has version `V`, fetches missed deltas)* | 12,500 SDKs | ~5 KB Brotli deltas | 62.5 MB (500 Mb) | **50 Mbps** *(over 10s)* | **333 Kbps** (150 relays) |
| **N-1 Failover — Worst-Case Cold Storm** *(10s jittered window)* | 12,500 SDKs | 500 KB Brotli snapshot | 6.25 GB (50 Gb) | **5.0 Gbps** *(over 10s)* | **33.3 Mbps** (150 relays) |
| **N-1 Failover — Unjittered Spike** *(1s burst)* | 12,500 SDKs | 500 KB Brotli snapshot | 6.25 GB (50 Gb) | **50 Gbps** *(over 1s)* | **333.3 Mbps** (150 relays) |

> **Verdict on Failover Bandwidth:** Even in the worst-case scenario where 12,500 SDKs lose local state simultaneously during a full cloud-region outage and reconnect within a 1-second unjittered burst, surviving relays absorb **333.3 Mbps each** from RAM/CDN—well within standard 1–10 Gbps relay capacity. Supporting version-aware warm reconnects (`since_version=V`) cuts this by **100x** to `<1 Mbps/relay`.

---

### 2.5 Aggregated Telemetry Ingestion Rates & Storage

#### Why Raw Per-Evaluation Telemetry Fails

Streaming every individual evaluation event (~250 B JSON/Protobuf containing timestamp, flag key, version, variation, rule ID, and hashed context key) is prohibitively expensive:
- **Steady State (1M evals/sec):** `1,000,000 × 250 B = 250 MB/sec` (**2.0 Gbps**), generating **21.6 TB/day** (~648 TB/month).
- **3x Burst (3M evals/sec):** `750 MB/sec` (**6.0 Gbps**).

Instead, we apply **two-tier aggregation**: SDK-side summary counters flushed every 60s, followed by edge-relay roll-up aggregation before central ingestion.

#### Tier 1: SDK-Side Pre-Aggregated Summary Flushes (SDK → Edge Relays)

Assumptions per 60-second flush window:
- Each SDK instance evaluates an average of **200 distinct active flags** (out of 2,000 global flags) across **2.5 active variations/rules per flag** = **500 counter buckets/flush**.
- Compact bucket representation: `~60 B` uncompressed JSON (`flagKey`, `version`, `variation`, `count`), compressing **~3:1** to `~20 B` with Brotli/gzip → **30 KB uncompressed / 10 KB compressed** per SDK flush.

| Metric | Steady State (1x) | 3x Burst Headroom | Notes |
| :--- | ---: | ---: | :--- |
| **Global Flush Request Rate** | **833.3 req/sec** | **2,500 req/sec** | `50,000 SDKs / 60 s` (3x covers autoscaling or 20s flush) |
| **Flush Rate per Edge Relay** | 4.2 req/sec (5.6 N-1) | 12.5 req/sec (16.7 N-1) | Trivial HTTP/gRPC request rate |
| **Counter Updates/sec (at Edge)** | 416,667 buckets/sec | 1,250,000 buckets/sec | `833.3 × 500` |
| **Global Edge Ingress (Uncompressed)** | 25.0 MB/sec (200 Mbps) | 75.0 MB/sec (600 Mbps) | **10x** smaller than raw telemetry |
| **Global Edge Ingress (Compressed)** | **8.33 MB/sec (66.7 Mbps)** | **25.0 MB/sec (200 Mbps)** | **30x** smaller than raw uncompressed telemetry |
| **Per-Relay Ingress (Compressed)** | 41.7 KB/sec (333 Kbps) | 125 KB/sec (1.0 Mbps) | Negligible NIC utilization |

#### Tier 2: Edge-Relay Roll-Up Aggregation (Edge Relays → Central Telemetry Pipeline)

Each edge relay aggregates counter buckets from its ~250 SDKs in memory over a 60-second window before forwarding a single summary batch upstream:
- **Upstream Flush Rate:** `200 relays / 60 s = 3.33 req/sec` globally.
- **Cardinality per Relay Flush:** Up to `2,000 flags × 2.5 variations = 5,000 buckets/relay`.
- **Central Counter Ingestion Rate:** `3.33 × 5,000 = 16,667 rows/sec` (steady) — a **60x row reduction** vs. 1M raw evaluations/sec (`~1.44 billion rows/day`).
- **Central Summary Bandwidth:** `3.33 × (5,000 × 60 B) = 1.0 MB/sec (8.0 Mbps)` uncompressed, or **~0.33 MB/sec (2.67 Mbps)** compressed (**~1.0 MB/sec / 8.0 Mbps** at 3x burst headroom).

#### Optional Sampled Experimentation / Debug Exposure Stream

If **5%** of evaluations belong to active A/B experiments requiring user-level exposure logging (`50,000 evals/sec` steady; `150,000/sec` burst), SDK-side deduplication per `(userKey, flagKey, variation)` within the 60s flush window (conservative **5:1 deduplication**) yields:
- **Unique Exposure Rate:** `10,000 events/sec` steady (**30,000 events/sec** at 3x burst).
- **Bandwidth** (`200 B` uncompressed / `60 B` compressed in batch):
  - Steady: `2.0 MB/sec (16 Mbps)` uncompressed / **0.6 MB/sec (4.8 Mbps)** compressed.
  - 3x Burst: `6.0 MB/sec (48 Mbps)` uncompressed / **1.8 MB/sec (14.4 Mbps)** compressed.

#### Daily & Monthly Telemetry Storage Footprint

| Telemetry Stream | Steady Row Rate | Daily Rows | Est. Columnar Size/Row | Daily Storage (1x) | Daily Storage (3x) | Monthly Storage (1x) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| **Tier-2 Aggregated Summaries** | 16,667 rows/sec | 1.44 B | ~30 B | **43.2 GB/day** | 129.6 GB/day | ~1.30 TB/mo |
| **Deduplicated Experiment Exposures** *(5% flags)* | 10,000 rows/sec | 0.86 B | ~60 B | **51.8 GB/day** | 155.5 GB/day | ~1.55 TB/mo |
| **Total Central Telemetry Storage** | **26,667 rows/sec** | **2.30 B** | — | **~95 GB/day** | **~285 GB/day** | **~2.85 TB/mo** |

---

### 2.6 Capacity Summary & Architectural Implications

| Dimension | Steady State | Peak / Burst / Failover Bound | Architectural Implication |
| :--- | :--- | :--- | :--- |
| **Evaluation QPS** | 1,000,000 / sec | 3,000,000 / sec (3x) | **Local in-SDK evaluation** is mandatory to guarantee `<10ms p99` and zero regional downtime. |
| **Full Ruleset (2,000 flags)** | 4.0 MB raw / **500 KB Brotli** | 800 KB Brotli (conservative) | Pre-compress snapshots at publish time (Brotli L9–11); keep ~24–32 MB SDK RAM budget for double-buffered atomic swaps. |
| **Config Fan-Out (Steady)** | **1.6 Mb** origin / **2.0 Mb/relay** per delta | **16 Mbps** origin / **26.7 Mbps/relay** (10 writes/s, N-1) | Use **persistent delta streaming** (SSE/gRPC) for updates; never broadcast full snapshots on every edit. |
| **Config Fan-Out (Failover)** | 14 Mbps global churn | **33.3 Mbps/relay** (10s jitter) / **333 Mbps/relay** (1s cold spike) | Serve Brotli snapshots from relay RAM/CDN; support versioned `since_version` warm reconnects + client jitter. |
| **Telemetry Ingestion** | **8.33 MB/s** edge (66.7 Mbps) → **0.93 MB/s** central (7.5 Mbps) | **25 MB/s** edge → **2.8 MB/s** central (3x) | **Two-tier aggregation** (SDK 60s counters + relay 60s roll-up) cuts raw 250 MB/s stream by >250x and keeps storage under ~100 GB/day. |


---

## 3. High-Level System Architecture

To satisfy **`<10 ms p99` evaluation latency**, **`<2 s p99` global propagation**, and **zero regional downtime under full cloud-region failure**, the system is strictly decomposed into three decoupled planes:

1. **Control Plane** — Strongly consistent authoring, validation, audit logging, monotonic revisioning, compilation, and cryptographic signing.
2. **Distribution Plane** — Change Data Capture (CDC), low-latency multi-region event replication, multi-region object snapshot storage + CDN, and 200 regional Edge Relays that fan out incremental deltas and roll up telemetry.
3. **Data Plane** — 50,000 in-process application SDKs executing deterministic evaluations locally in RAM against verified, double-buffered rulesets.

Crucially, **Control Plane and Distribution Plane outages never impact Data Plane availability**: SDKs evaluate exclusively from local memory and only communicate asynchronously with Edge Relays for updates and telemetry.

### 3.1 Three-Plane System Diagram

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

### 3.2 Plane-by-Plane Architectural Responsibilities

#### A. Control Plane (Authoring, Auditability & Monotonic Versioning)
- **Flag Authoring API:** Exposes authenticated CRUD/kill-switch endpoints with RBAC, optimistic concurrency checks (`If-Match: revision`), schema validation, regex safety checks (preventing ReDoS in SDKs), and DAG cycle detection across flag `prerequisites`.
- **Primary Transactional Store (Multi-Region Replicated RDBMS):** Stores normalized flags, segments, an **append-only immutable audit log** (capturing actor, diff, reason, timestamp, and revision), a **strictly monotonic 64-bit `revision` sequence** per environment, and a **Transactional Outbox** table. Writing flag state, audit record, incremented `revision`, and outbox event in a **single ACID transaction** guarantees zero lost updates and strict total ordering without distributed lock contention.
- **Ruleset Compiler & Ed25519 Signer:** Consumes outbox commits in strict `revision` order and performs two lightweight publish-time operations once per commit:
  1. Emits a **signed, Brotli-compressed incremental delta (`~1.0 KB`)** carrying `base_revision = N-1` and `revision = N` immediately onto the Global Event Bus (hot path for `<2s` propagation).
  2. Builds, canonicalizes (RFC 8785 JCS), signs with **Ed25519** (backed by HSM/KMS with rotatable `key_id`), and pre-compresses (**Brotli L9–11**, `~500 KB`, ~50–150 ms) the full snapshot for upload to the Multi-Region Snapshot Store (asynchronously off the delta critical path, or coalesced during burst writes).

#### B. Distribution Plane (Global Replication & Regional Edge Relays)
- **CDC & Global Multi-Region Event Bus:** Tailing the transactional outbox eliminates dual-write anomalies between DB and event stream. A geo-replicated pub/sub mesh (e.g., Kafka with MirrorMaker 2, Apache Pulsar Geo-Replication, or NATS JetStream Leaf Clusters) fans out each `1.0 KB` signed delta (`1.6 Mb` total across 200 relays) to all 4 cloud regions over persistent inter-region links in **~100–250 ms**.
- **Multi-Region Snapshot Store & CDN:** Stores immutable, content-addressed, pre-compressed Brotli snapshots (`snapshots/{env}/rev-{N}.json.br`) in active-active multi-region object storage fronted by an edge CDN. Cold-starting SDKs and N-1 failover storms pull `500 KB` snapshots from nearby CDN/relay RAM without ever touching the Control Plane.
- **Regional Edge Relays (200 Relays Across 4 Regions; 50/Region):**
  - Lightweight, stateless/soft-state fan-out servers (written in Go/Rust for low memory per connection) holding **~250 persistent HTTP/2 SSE or gRPC streams** each (`334` under N-1 failure).
  - Keep the **latest signed Brotli snapshot (`500 KB`)** and a **ring buffer of the last 1,000 signed deltas (`~1 MB`)** in RAM.
  - When an SDK reconnects with `since_revision=V`:
    - If `N - V <= 1,000` and all intermediate deltas exist in the ring buffer, the relay streams only the missed deltas (**warm reconnect**, `<5 KB`, completing in milliseconds).
    - Otherwise, the relay serves the latest `500 KB` Brotli snapshot from RAM (or redirects to CDN).
  - **Tier-2 Telemetry Roll-Up:** Ingests SDK 60-second summary flushes (`~4.2 req/sec`, `41.7 KB/sec` per relay), merges counter maps in RAM per 60-second window, and emits a single compressed roll-up batch upstream (`3.33 req/sec`, `0.33 MB/sec` globally) to the Central Telemetry Pipeline.

#### C. Data Plane (50,000 In-Memory Application SDKs)
- **Zero-Network Hot Path:** All `evaluate(flag_key, context, default_value)` calls execute synchronously in memory against an immutable compiled ruleset AST (`~10–100 µs`), delivering `<10 ms p99` even under `3,000,000 evals/sec` burst traffic.
- **Lock-Free Atomic Swaps:** Upon receiving a delta or snapshot, a background SDK thread:
  1. Verifies the **Ed25519 signature** and checks **strict monotonic progress** (`incoming.revision > current.revision`, rejecting replayed or downgraded payloads).
  2. Applies the delta to a copy-on-write / double-buffered compiled ruleset (`~24–32 MB` peak RAM).
  3. Atomically swaps the read pointer (`atomic.Pointer` / `ArcSwap` / `AtomicReference`), guaranteeing zero lock contention for reader threads.
- **Local Disk LKG Cache & Resilient Boot:** Periodically persists the latest verified snapshot to local ephemeral disk / sidecar volume. If an application restarts during a regional network partition, the SDK boots immediately from the verified LKG file and streams deltas once connectivity returns.
- **Async Tier-1 Telemetry:** Evaluation calls increment lock-free thread-local/sharded counter maps (and optional bounded ring buffers for deduplicated experiment exposures). A background worker flushes compressed summaries every 60s with jitter, dropping telemetry cleanly under backpressure rather than ever blocking evaluation.

---

### 3.3 End-to-End `<2s p99` Global Config Propagation Budget

Grounded in the Section 2 wire-transfer math (`1.0 KB` Brotli delta → `1.6 Mb` origin egress, `2.0 Mb` per relay):

| Stage | Operation | Typical (p50) | Tail Budget (p99) |
| :--- | :--- | ---: | ---: |
| 1 | Control Plane API validation + ACID DB commit (state + audit + outbox) | 25 ms | 120 ms |
| 2 | CDC outbox tailing + delta compilation + Ed25519 signing + Brotli compression | 15 ms | 80 ms |
| 3 | Global Event Bus inter-region replication (primary → farthest cloud region) | 120 ms | 350 ms |
| 4 | Regional Edge Relay receive + fan-out write to 250–334 active SSE/gRPC streams | 30 ms | 250 ms |
| 5 | Regional network RTT (Relay → SDK) + TCP/HTTP2 delivery (`1.0 KB` payload) | 20 ms | 150 ms |
| 6 | SDK Ed25519 verify + compile patch + atomic pointer swap | 5 ms | 50 ms |
| **Total** | **End-to-End Global Propagation** | **~215 ms** | **~1,000 ms** *(1,000 ms headroom under 2,000 ms SLO)* |

### 3.4 Zero Regional Downtime Under Full Cloud-Region Failure

1. **Immediate Evaluation Continuity (0 ms Downtime):** If an entire cloud region (e.g., `us-east-1` with 50 relays) fails suddenly, SDKs running in surviving regions continue evaluating locally with zero impact; any surviving local workloads experiencing relay disconnects continue evaluating against their in-memory ruleset.
2. **Automatic Cross-Region Relay Failover:** SDKs detect broken SSE/gRPC streams via HTTP/2 keepalives (e.g., 5s timeout) and reconnect using latency-based Anycast / GeoDNS with **exponential backoff + full jitter (0–10s)** to surviving regions (`150 relays`, `334 SDKs/relay`, well within our `33.3 Mbps/relay` worst-case failover capacity). Because SDKs send `since_revision=V`, warm reconnects transfer `<5 KB` each (`333 Kbps/relay`).
3. **Control Plane Region Loss:** If the region hosting the primary Control Plane writer fails, **Data Plane evaluations and Edge Relay fan-out continue unaffected** while the transactional DB promotes a synchronous/hot standby in another region (RPO = 0 with synchronous cross-region quorum or consensus store like Spanner/CockroachDB; write pause is confined solely to authoring new flag edits during leader election).

---

## 4. Data Model & Deterministic Evaluation Engine

### 4.1 Control Plane Storage Entities

The Control Plane maintains five core relational tables per environment:

| Table | Primary Key | Key Columns & Invariants |
| :--- | :--- | :--- |
| `flags` | `(env_id, flag_key)` | `version`, `enabled`, `salt`, `definition_json`, `updated_at`, `deleted_at` (soft delete for delta tombstones) |
| `segments` | `(env_id, segment_key)` | `version`, `definition_json`, `updated_at`, `deleted_at` |
| `env_revisions` | `env_id` | `current_revision BIGINT NOT NULL` — strictly monotonic counter incremented under row lock on every committed mutation |
| `audit_log` | `(env_id, revision)` | Immutable append-only log: `revision`, `actor_id`, `action`, `target_key`, `before_json`, `after_json`, `reason`, `committed_at` |
| `outbox_events` | `(env_id, revision)` | `revision`, `base_revision`, `event_type` (`FLAG_UPSERT`, `FLAG_DELETE`, `SEGMENT_UPSERT`), `payload_json`, `published_at` |

Every mutation executes in one transaction: increment `env_revisions.current_revision` → update `flags`/`segments` → insert `audit_log` → insert `outbox_events`. This guarantees that every `revision` number maps 1:1 to a deterministic, auditable global state transition.

---

### 4.2 Concrete JSON Ruleset Schema

#### Full Signed Ruleset Snapshot (`rev-482910.json.br`)

The canonical payload (`environment`, `revision`, `published_at`, `segments`, `flags`) is serialized using **RFC 8785 JSON Canonicalization Scheme (JCS)**, hashed with SHA-256, and signed with **Ed25519**. SDKs verify `signature.sig` against pinned/rotated public keys indexed by `signature.key_id` **before** parsing rules into the active evaluator.

```json
{
  "schema_version": "1.0",
  "type": "snapshot",
  "environment": "production",
  "revision": 482910,
  "published_at": "2026-12-14T05:30:00.142Z",
  "ttl_seconds": 86400,
  "signature": {
    "algorithm": "Ed25519",
    "key_id": "prod-ed25519-2026-q4",
    "canonicalization": "RFC8785-JCS",
    "payload_sha256": "7f3c9a2e41d8b5f6019a8c3d72e45f109b8c7d6e5f4a3b2c1d0e9f8a7b6c5d4e",
    "sig": "mQENBF9xYzABCADk3J8vT1nP2qR7wX4yZ0aB5cD6eF8gH9iJ0kL1mN2oP3qR4sT5uV6wX7yZ8aB9cD0eF1gH2=="
  },
  "segments": {
    "enterprise-beta-orgs": {
      "version": 14,
      "salt": "seg-9a8b7c6d",
      "included_keys": ["org_acme_001", "org_globex_042"],
      "excluded_keys": ["org_blocked_999"],
      "rules": [
        {
          "clauses": [
            { "attribute": "plan_tier", "op": "in", "values": ["enterprise", "strategic"], "negate": false },
            { "attribute": "beta_opt_in", "op": "eq", "values": [true], "negate": false }
          ]
        }
      ]
    }
  },
  "flags": {
    "payments-gateway-v2-enabled": {
      "key": "payments-gateway-v2-enabled",
      "version": 8,
      "enabled": true,
      "salt": "f91c2e804b3a",
      "track_events": false,
      "variations": [false, true],
      "off_variation": 0,
      "prerequisites": [],
      "targets": [],
      "rules": [],
      "fallthrough": { "variation": 1 }
    },
    "checkout-v2-flow": {
      "key": "checkout-v2-flow",
      "version": 42,
      "enabled": true,
      "salt": "8d4e1f7a9c2b",
      "track_events": true,
      "variations": ["legacy", "streamlined", "one_click"],
      "off_variation": 0,
      "prerequisites": [
        { "flag_key": "payments-gateway-v2-enabled", "required_variation": 1 }
      ],
      "targets": [
        { "variation": 2, "keys": ["usr_qa_001", "usr_internal_777"] }
      ],
      "rules": [
        {
          "id": "rule-enterprise-beta",
          "clauses": [
            { "attribute": "org_id", "op": "segment_match", "values": ["enterprise-beta-orgs"], "negate": false },
            { "attribute": "app_version", "op": "semver_gte", "values": ["4.2.0"], "negate": false }
          ],
          "variation": 2
        },
        {
          "id": "rule-us-canary-rollout",
          "clauses": [
            { "attribute": "country", "op": "in", "values": ["US", "CA"], "negate": false }
          ],
          "rollout": {
            "bucket_by": "user_id",
            "variations": [
              { "variation": 1, "weight": 2500 },
              { "variation": 2, "weight": 500 },
              { "variation": 0, "weight": 7000 }
            ]
          }
        }
      ],
      "fallthrough": {
        "rollout": {
          "bucket_by": "user_id",
          "variations": [
            { "variation": 1, "weight": 1000 },
            { "variation": 0, "weight": 9000 }
          ]
        }
      }
    }
  }
}
```

#### Incremental Delta Envelope (`~1.0 KB` Brotli-Compressed over SSE/gRPC)

To support `<2s` fan-out without resending all 2,000 flags, steady-state updates stream signed delta envelopes linked by `base_revision → revision`:

```json
{
  "schema_version": "1.0",
  "type": "delta",
  "environment": "production",
  "base_revision": 482910,
  "revision": 482911,
  "published_at": "2026-12-14T05:31:12.008Z",
  "signature": {
    "algorithm": "Ed25519",
    "key_id": "prod-ed25519-2026-q4",
    "canonicalization": "RFC8785-JCS",
    "payload_sha256": "1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7f809",
    "sig": "rT9vW2xY4zA6bC8dE0fG1hI3jK5lM7nO9pQ1rS3tU5vW7xY9zA1bC3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3=="
  },
  "upserts": {
    "flags": {
      "checkout-v2-flow": {
        "key": "checkout-v2-flow",
        "version": 43,
        "enabled": false,
        "salt": "8d4e1f7a9c2b",
        "track_events": true,
        "variations": ["legacy", "streamlined", "one_click"],
        "off_variation": 0,
        "prerequisites": [],
        "targets": [],
        "rules": [],
        "fallthrough": { "variation": 0 }
      }
    },
    "segments": {}
  },
  "deletes": {
    "flags": [],
    "segments": []
  }
}
```

**Monotonic Revision & Anti-Rollback Rules (Enforced by SDKs):**
- If `delta.revision <= current_revision`: drop silently (duplicate or stale replay).
- If `delta.base_revision == current_revision`: verify Ed25519 signature, apply upserts/deletes to cloned ruleset index, and atomically swap.
- If `delta.base_revision > current_revision`: a gap occurred; immediately request missed revisions (`since_revision=current_revision`) or fall back to fetching the latest signed full snapshot.

---

### 4.3 Deterministic Evaluation Engine & MurmurHash3 Bucketing

#### Deterministic Evaluation Pipeline

Every SDK language (Go, Java, Rust, Python, TypeScript, C#) implements the exact same short-circuiting evaluation state machine against an immutable ruleset pointer:

1. **Snapshot Acquisition:** Load current immutable ruleset via a single atomic pointer read (lock-free). If uninitialized or `flag_key` is absent, return `(default_value, reason=FLAG_NOT_FOUND)`.
2. **Global Kill-Switch Check:** If `flag.enabled == false`, immediately return `(variations[off_variation], reason=OFF)`.
3. **Prerequisites Check:** Evaluate each prerequisite flag recursively (cycle-free by publish-time DAG validation, plus a runtime max-depth guard of 10). If any prerequisite is disabled or evaluates to a variation other than `required_variation`, return `(variations[off_variation], reason=PREREQUISITE_FAILED)`.
4. **Explicit Individual Targets:** Perform an O(1) hash-set lookup of `context.key` across `flag.targets`. On match, return `(variations[target.variation], reason=TARGET_MATCH)`.
5. **Ordered Targeting Rules:** Iterate `flag.rules` in array order. A rule matches if **all** of its `clauses` evaluate to `true` (logical AND; clause `values` are logical OR; `negate: true` inverts the clause result). Supported operators include `eq`, `in`, `gt`, `gte`, `lt`, `lte`, `starts_with`, `ends_with`, `regex` (pre-compiled RE2), `semver_eq/gte/lt`, and `segment_match`. On first matching rule, resolve either its fixed `variation` or its `rollout` bucket (`reason=RULE_MATCH`).
6. **Fallthrough:** If no targeting rule matches, resolve `flag.fallthrough` (fixed `variation` or `rollout`, `reason=FALLTHROUGH`).

#### Cross-Node Consistent Percentage Bucketing (MurmurHash3)

To guarantee that any SDK instance in any region assigns the exact same user to the exact same variation **without any cross-node coordination or shared state**, percentage rollouts compute a deterministic bucket in `[0, 9999]` (0.01% granularity, summing to `10,000` basis points) using **MurmurHash3 (`x86_32`, seed = `0`)**:

$$\text{bucket} = \text{MurmurHash3\_x86\_32}\!\left(\text{UTF8}\!\left(\text{flag\_key} \mathbin{\Vert} \text{":"} \mathbin{\Vert} \text{salt} \mathbin{\Vert} \text{":"} \mathbin{\Vert} \text{user\_id}\right),\, \text{seed}=0\right) \bmod 10000$$

*(The `:` delimiter separates `flag_key`, `salt`, and `user_id` to prevent boundary-collision ambiguity—e.g., `("ab", "c", "d")` vs. `("a", "bc", "d")`—while strictly hashing the `(flag_key, salt, user_id)` triple.)*

**Properties of this Bucketing Scheme:**
- **Uniform Distribution & Negligible Modulo Bias:** MurmurHash3 provides strong avalanche dispersion over 32-bit unsigned integers (`[0, 2^32 - 1]`). Because $2^{32} \bmod 10000 = 7296$, the theoretical worst-case skew between buckets is $< 1 / 429{,}496$ ($\approx 0.00023\%$), which is negligible for rollouts and experiments.
- **Monotonic Ramp-Up Stability:** Cumulative weight ranges map `[0, w_0)`, `[w_0, w_0 + w_1)`, etc. When ramping variation `1` from `10%` (`weight: 1000`, buckets `0–999`) to `25%` (`weight: 2500`, buckets `0–2499`), every user already receiving variation `1` stays on variation `1`—zero user flicker.
- **Cross-Flag Independence & Re-Randomization:** Each flag carries a unique random `salt` (e.g., `8d4e1f7a9c2b`), ensuring two unrelated 10% rollouts do not target the exact same 10% of users. Rotating a flag's `salt` cleanly re-randomizes its cohort on demand.
- **Cross-Language Bit-Exactness:** All SDKs must encode inputs as UTF-8, treat the 32-bit MurmurHash3 output as an **unsigned** 32-bit integer (`uint32` in Go/Rust, `>>> 0` in JS/TS, `Integer.toUnsignedLong` in Java) prior to `% 10000`, and pass a shared cross-language golden test vector suite in CI.

#### Reference Evaluation Pseudocode

```python
def compute_bucket(flag_key: str, salt: str, bucket_value: str) -> int:
    # UTF-8 encode with unambiguous delimiter; unsigned 32-bit MurmurHash3_x86_32 (seed=0)
    hash_input = f"{flag_key}:{salt}:{bucket_value}".encode("utf-8")
    hash_u32 = murmurhash3_x86_32_unsigned(hash_input, seed=0)
    return hash_u32 % 10000  # 0..9999 (0.01% precision)


def select_rollout_variation(flag, rollout, context) -> int:
    bucket_attr = rollout.bucket_by or "user_id"
    bucket_value = str(context.get(bucket_attr) or context.key)
    bucket = compute_bucket(flag.key, flag.salt, bucket_value)

    cumulative = 0
    for weighted in rollout.variations:  # weights validated to sum to 10,000
        cumulative += weighted.weight
        if bucket < cumulative:
            return weighted.variation
    return rollout.variations[-1].variation


def evaluate_flag(ruleset, flag_key: str, context, default_value, depth: int = 0):
    flag = ruleset.flags.get(flag_key)
    if flag is None:
        return default_value, "FLAG_NOT_FOUND"
    if not flag.enabled:
        return flag.variations[flag.off_variation], "OFF"
    if depth > 10:
        return flag.variations[flag.off_variation], "PREREQUISITE_DEPTH_EXCEEDED"

    # 1. Prerequisites
    for prereq in flag.prerequisites:
        prereq_val, _ = evaluate_flag(ruleset, prereq.flag_key, context, None, depth + 1)
        prereq_flag = ruleset.flags.get(prereq.flag_key)
        if prereq_flag is None or prereq_val != prereq_flag.variations[prereq.required_variation]:
            return flag.variations[flag.off_variation], "PREREQUISITE_FAILED"

    # 2. Explicit Targets (pre-indexed O(1) hash map: user_key -> variation_index)
    if context.key in flag.target_index:
        return flag.variations[flag.target_index[context.key]], "TARGET_MATCH"

    # 3. Ordered Targeting Rules
    for rule in flag.rules:
        if all(match_clause(clause, context, ruleset.segments) for clause in rule.clauses):
            var_idx = (
                select_rollout_variation(flag, rule.rollout, context)
                if rule.rollout is not None
                else rule.variation
            )
            return flag.variations[var_idx], f"RULE_MATCH:{rule.id}"

    # 4. Fallthrough
    var_idx = (
        select_rollout_variation(flag, flag.fallthrough.rollout, context)
        if flag.fallthrough.rollout is not None
        else flag.fallthrough.variation
    )
    return flag.variations[var_idx], "FALLTHROUGH"
```

#### Hot-Path Performance Optimizations (Enabling `<10ms p99`)
When an SDK ingests a snapshot or delta on its background thread, it **pre-compiles** the JSON into read-optimized native structures before the atomic swap:
- `targets` arrays are flattened into `O(1)` hash maps (`entity_key -> variation_idx`).
- `in` clause value arrays and segment `included_keys`/`excluded_keys` are converted into hash sets.
- `regex` clauses are pre-compiled with linear-time engines (RE2) and `semver_*` values are pre-parsed into `(major, minor, patch, pre)` tuples.

As a result, hot-path evaluations perform only hash lookups, integer comparisons, and a single ~50 ns MurmurHash3 call—executing in **10–100 µs** with near-zero GC pressure.


---

## 5. Read Path & Write Propagation Sequence

This section traces the two critical runtime paths side by side: the **sub-1ms local read path** serving `1,000,000–3,000,000 evals/sec`, and the **sub-2s global delta-push write path** propagating updates from the Control Plane to `50,000 SDKs` via `200 Regional Edge Relays`, including graceful degradation to **ETag conditional polling** when persistent streams are blocked.

### 5.1 End-to-End Read & Write Propagation Sequence Diagram

```mermaid
sequenceDiagram
    autonumber
    participant App as Host App
    participant SDK as In-Memory SDK (50k)
    participant Relay as Regional Edge Relay (200)
    participant Bus as Global Event Bus & CDN
    participant CP as Control Plane (API + DB + Signer)
    participant Op as Operator / CI-CD

    Note over App,SDK: Path A — Local Read Path (sub-1ms p99, Zero Network I/O)
    App->>SDK: evaluate("checkout-v2-flow", ctx, default)
    SDK->>SDK: Lock-free atomic pointer load of compiled ruleset (rev 482910)
    SDK->>SDK: Evaluate prereqs, targets, rules, MurmurHash3 % 10000 (~10-100 us)
    SDK-->>App: Return variation + reason (sub-1ms total)
    SDK->>SDK: Async increment Tier-1 lock-free telemetry counter

    Note over Op,SDK: Path B — Write Propagation Path (sub-2s p99 via Delta Push)
    Op->>CP: PATCH /v1/flags/checkout-v2-flow (enabled=false, If-Match: 482910)
    CP->>CP: ACID Txn: update flag + audit_log + revision=482911 + outbox (25-120ms)
    CP-->>Op: 200 OK (revision: 482911)
    CP->>CP: CDC tail + compile & Ed25519 sign 1 KB Brotli delta (15-80ms)

    par Delta Hot Path
        CP->>Bus: Publish signed 1 KB delta (rev 482910 to 482911)
        Bus->>Relay: Geo-replicate to 200 relays across 4 regions (100-350ms)
        Relay->>Relay: Verify monotonic sequence & append to 1,000-rev RAM ring buffer
    and Async Snapshot Refresh
        CP->>Bus: Upload signed 500 KB Brotli snapshot (rev-482911.json.br) to Multi-Region CDN
    end

    alt Primary: Persistent gRPC / SSE Stream Healthy
        Relay->>SDK: Push signed 1 KB delta over HTTP/2 stream (2.0 Mb/relay)
        SDK->>SDK: Verify Ed25519 sig + monotonic check (rev 482911 strictly newer)
        SDK->>SDK: Patch shadow ruleset + lock-free atomic pointer swap (5-50ms)
        SDK->>SDK: Async persist LKG snapshot to local disk
    else Fallback: Stream Blocked or Disconnected (ETag Conditional Polling)
        SDK->>Relay: GET /v1/rulesets/delta?since_revision=482910 (If-None-Match: "rev-482910")
        alt No Changes Since Last Poll
            Relay-->>SDK: 304 Not Modified (0-byte body)
        else Revision Advanced
            Relay-->>SDK: 200 OK (ETag: "rev-482911", signed delta or 500 KB Brotli snapshot)
            SDK->>SDK: Verify Ed25519 sig + compile + atomic pointer swap
        end
        SDK->>Relay: Retry gRPC/SSE stream upgrade (exponential backoff + jitter)
    end
```

### 5.2 Stream Mechanics, Gap Self-Healing & Backpressure Protection

1. **Zero-Blocking Local Read Path:** Application threads never wait on network sockets, mutexes, or ruleset compilation. Each `evaluate()` call loads an immutable ruleset reference via a single atomic read (`memory_order_acquire`), executes in `10–100 µs`, and returns well below `<1 ms p99` (leaving >9 ms of safety margin under the `<10 ms p99` SLO even during host GC pauses).
2. **Delta Stream Protocol & Slow-Consumer Isolation:** Edge Relays maintain per-SDK bounded outbound queues (e.g., 32 frames) on HTTP/2 gRPC/SSE streams. If a single stalled or partition-hung SDK fills its outbound buffer, the relay **evicts that stream immediately** rather than letting TCP backpressure delay fan-out to the other 249 SDKs. When the evicted SDK reconnects, it self-heals via `since_revision`.
3. **Automatic Sequence Gap Detection:** Because every delta carries `(base_revision, revision)`, an SDK immediately detects dropped frames whenever `delta.base_revision > current_revision`:
   - If `revision - current_revision <= 1,000`, the SDK issues a single catch-up request (`GET /v1/rulesets/delta?since_revision={V}`) served directly from the relay's in-RAM ring buffer.
   - If the gap exceeds 1,000 revisions (e.g., an SDK woke from a multi-hour network partition), the relay returns a `302` redirect (or inline response) for the latest signed `500 KB` Brotli full snapshot from CDN/RAM.
4. **ETag Conditional Polling Fallback:** In restricted egress environments (corporate HTTP/1.1 proxies or L7 firewalls that buffer or drop long-lived streams), the SDK seamlessly downgrades after 3 consecutive stream handshake failures to **ETag conditional polling** (`If-None-Match: "rev-{N}"`, default 5–10s jittered interval). Unchanged polls return `304 Not Modified` with a zero-byte body, while periodically probing for gRPC/SSE stream restoration.

---

## 6. Multi-Region Resilience & Disaster Recovery

To stress-test the **zero regional downtime** requirement, we walk through a sudden, total AWS cloud-region blackout: **`us-east-1` goes completely dark** (power/network isolation taking out all 50 `us-east-1` Edge Relays, any `us-east-1` Control Plane nodes, and `us-east-1` local infrastructure simultaneously).

### 6.1 Blackout Scenario Baseline

- **Normal Topology:** 4 active regions (`us-east-1`, `us-west-2`, `eu-west-1`, `ap-southeast-1`) × 50 Edge Relays/region = **200 relays**, serving **50,000 SDK instances** (`250 SDKs/relay`).
- **Displaced Fleet:** `12,500 SDK instances` previously streamed from `us-east-1` Edge Relays (comprising edge/external/cross-region clients routed to `us-east-1` plus replacement application pods autoscaling in `us-west-2` and `eu-west-1` as upstream traffic fails over out of `us-east-1`).

### 6.2 Timeline Walkthrough: `us-east-1` Total Blackout (`T+0s` → `T+Recovery`)

#### Phase 1: `T+0s` — Immediate Blackout (0 ms Evaluation Downtime)
- **Stale-While-Revalidate (SWR) SDK Caching:** Every running SDK continues serving `evaluate()` calls from its in-memory compiled ruleset at `~10–100 µs` with **0% evaluation error rate**.
- **No Hard TTL Expiration:** The snapshot's `ttl_seconds` field is strictly an **observability/staleness alert threshold** (emitting a `flag_ruleset_stale_seconds` metric), never a cache eviction trigger. SDKs intentionally serve last-known-good (LKG) rules indefinitely while disconnected rather than failing closed or throwing errors.

#### Phase 2: `T+0s` to `T+15s` — Detection & GeoDNS / Anycast Failover to Neighboring Relays
- **Edge Routing Withdrawal:**
  - **Primary (BGP Anycast / Global Accelerator):** Edge POPs detect `us-east-1` relay health-check failures within **~3–5 seconds** and withdraw `us-east-1` routes, transparently steering new TCP/TLS handshakes to the nearest healthy regions (`us-west-2` and `eu-west-1`) without waiting for client DNS cache expiry.
  - **Secondary (Latency-Based GeoDNS / Route 53):** Health checks (10s interval, 2 failures = ~20s, 30s DNS TTL) remove `us-east-1` endpoints for non-Anycast fallback endpoints.
- **Stream Tear-Down & Decorrelated Jitter Reconnect:**
  - Connected SDKs detect the dead `us-east-1` stream within **≤ 8 seconds** via HTTP/2 `PING` keepalives (5s interval + 3s ack timeout) or TCP timeout.
  - To prevent a synchronous thundering herd, SDKs reconnect using **decorrelated jitter over a 0–10 second window**, landing across the **150 surviving relays** (`250 → 334 SDKs/relay`, +33.3% load).
- **Warm Reconnect Fast-Path:**
  - Surviving SDKs already hold `revision = V` in RAM and open their new stream with `since_revision=V`.
  - Surviving relays serve missed deltas directly from their 1,000-revision RAM ring buffer (`<5 KB` per SDK → **333 Kbps/relay** over 10s). Global `<2s p99` propagation is fully restored for warm SDKs within ~15 seconds.

#### Phase 3: `T+5s` to `T+60s` — Cold-Start Bootstrap Surge in Surviving Regions
As application workloads autoscale replacement pods in `us-west-2` and `eu-west-1` to absorb traffic evacuated from `us-east-1`, thousands of brand-new SDK processes start cold simultaneously. Every SDK executes a **four-tier fail-safe bootstrap chain**:

| Priority | Bootstrap Source | Latency | Behavior During `us-east-1` Blackout |
| :--- | :--- | ---: | :--- |
| **Tier 0** | **Local Disk / Sidecar PVC LKG Cache** *(persisted signed snapshot on host/node/baked AMI)* | `< 5 ms` | Verifies Ed25519 signature immediately; serves traffic on boot, then catches up asynchronously via `since_revision` stream. |
| **Tier 1** | **Multi-Region CDN & Active-Active Object Store** (`snapshots/prod/latest.json.br`, `500 KB` Brotli) | `20–80 ms` | Edge CDN POPs serve the immutable signed snapshot from edge cache with near-zero origin hit rate (multi-region S3/GCS replication ensures `us-east-1` loss does not break bucket reads). |
| **Tier 2** | **Surviving Regional Edge Relay RAM Snapshot** | `30–120 ms` | Direct fallback if CDN is impaired. Even if all `12,500` SDKs pulled full `500 KB` snapshots from the `150` surviving relays over 10s, each relay handles only **33.3 Mbps / 8.3 req/sec** (Section 2.4). |
| **Tier 3** | **Static Code Defaults (Fail-Safe)** | `< 1 µs` | If a brand-new pod is completely air-gapped with no disk cache and no network, the SDK never blocks app startup—it returns caller-provided safe defaults (`reason=NOT_READY`) and retries bootstrap in background. |

#### Phase 4: Control Plane Failover (If `us-east-1` Hosted the Primary Writer)
- **Consensus / Multi-Region DB Promotion:** Because the Control Plane DB runs on a cross-region consensus store (e.g., CockroachDB/Spanner across `us-east-1`, `us-west-2`, `eu-west-1`) or synchronously replicated primary/standby with quorum fencing:
  - **RPO = 0:** No committed flag edits or audit logs are lost.
  - **Monotonicity Preserved:** Raft/Paxos lease fencing guarantees the old `us-east-1` leader cannot commit stale revisions if partitioned; the newly elected leader in `us-west-2` strictly increments `env_revisions.current_revision` from the last quorum-committed value (`482911 → 482912`).
  - **Write RTO = 30–60 seconds:** Only *new* flag authoring/kill-switch writes pause briefly during leader election and CDC publisher failover; Data Plane evaluations experience **0 ms downtime**.
- **Telemetry Buffering:** During the ~10–15s relay reconnect window, SDKs retain Tier-1 summary counters in a bounded 5-minute RAM ring buffer and flush once reconnected to surviving relays. Under prolonged outage (>5 min), oldest telemetry buckets are dropped gracefully to strictly protect host app memory.

#### Phase 5: `T+Recovery` — Graceful Region Restoration & Rebalancing
1. **Pre-Warm Gate:** When `us-east-1` recovers, its 50 Edge Relays **must** hydrate the latest signed snapshot and delta ring buffer from the Multi-Region Snapshot Store / Event Bus **before** marking `/healthz` ready. This guarantees no SDK connects to an empty relay.
2. **Weighted Traffic Shift & Smooth Rebalance:** BGP Anycast / GeoDNS gradually re-introduces `us-east-1`. Because persistent streams are long-lived, SDKs enforce a **jittered max stream age (e.g., 30–60 minutes)** and gracefully rotate streams over time—rebalancing load smoothly from `334 → 250 SDKs/relay` without causing a post-recovery reconnect spike.

### 6.3 Disaster Recovery Failure-Mode Matrix

| Failure Mode | Evaluation Impact | Propagation Impact | Write / Authoring Impact | RTO / RPO | Primary Mitigation |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Single Edge Relay Crash** | None (0 ms) | `< 10s` for 250 SDKs | None | RTO `< 10s` / RPO `0` | HTTP/2 keepalive + jittered reconnect to sibling relay (`since_revision`) |
| **Full Region Blackout (`us-east-1`, Non-Leader)** | None (0 ms) | `< 15s` for 12.5k SDKs | None | Eval RTO `0` / Prop RTO `< 15s` | Anycast/GeoDNS failover to 150 surviving relays + SWR cache + CDN bootstrap |
| **Full Region Blackout (`us-east-1`, Control Plane Leader)** | None (0 ms) | `< 15s` (existing) / `< 60s` (new edits) | `30–60s` write pause | Eval RTO `0` / Write RTO `< 60s` / RPO `0` | Multi-region consensus DB leader promotion + fenced monotonic revisioning |
| **Global Event Bus Partition** | None (0 ms) | Degrades to 5–10s polling | None | Eval RTO `0` / Prop degraded | Relays & SDKs fall back to ETag polling against Multi-Region CDN snapshots |
| **Total Network Isolation of App Pod** | None (0 ms, SWR) | Frozen at LKG revision | None | Eval RTO `0` | In-memory SWR cache + local disk LKG snapshot + safe code defaults |

---

## 7. Trade-offs & Alternative Designs

### 7.1 Config Delivery: Persistent Push (gRPC / SSE) vs. Short Polling

| Dimension | Persistent Push (gRPC / SSE) + ETag Fallback *(Chosen)* | Short Polling (`GET` every 1–2s) |
| :--- | :--- | :--- |
| **Propagation Latency** | **~215 ms p50 / ~1.0 s p99** (event-driven; easily meets `<2s p99`) | Bounded by poll interval; hitting `<2s p99` requires polling every **~1.0 s** |
| **Idle Request Rate (50k SDKs)** | **~0 req/sec** (only lightweight HTTP/2 `PING` keepalives) | **50,000 req/sec** constant baseline (`250 req/s/relay`; `334/s` in N-1) even when zero flags change |
| **Bandwidth Efficiency** | Sends `1.0 KB` Brotli delta **only on change** (`2.0 Mb/relay` per edit) | High header/TLS/HTTP churn on `304 Not Modified` responses (~200–400 B/req → `10–20 MB/s` wasted globally) |
| **Connection & Infra Complexity** | Stateful long-lived TCP/HTTP2 streams; requires relay connection management, keepalives, and jittered failover | Stateless HTTP requests; trivially cacheable behind standard L7 CDNs |
| **Proxy / Firewall Compatibility** | Occasional enterprise proxy interference with long-lived streams (mitigated by our ETag fallback) | Works everywhere over plain HTTP/1.1 |

- **Why We Chose Persistent Push (with ETag Fallback):** Meeting `<2s p99` global propagation via short polling would burn **50,000 req/sec** of idle polling traffic continuously just to wait for infrequent flag changes. Persistent HTTP/2 gRPC/SSE streams deliver sub-second updates at near-zero idle cost while keeping Edge Relay egress at `20 Mbps/relay` even under a 10 writes/sec burst. Pairing push with an automatic **ETag conditional polling fallback** eliminates the corporate-proxy weakness.
- **When to Reconsider Pure Polling:** Only if the propagation SLO were relaxed to `30–60 seconds` (reducing 50k SDK polling to `833–1,667 req/sec` globally, trivially absorbed by a pure CDN with zero Edge Relays).

---

### 7.2 Data Plane Topology: In-Memory SDK vs. Sidecar Proxy

| Dimension | In-Memory SDK *(Chosen Primary)* | Sidecar Proxy (e.g., Local Relay Daemon on `localhost`) |
| :--- | :--- | :--- |
| **Evaluation Latency** | **10–100 µs** (in-process pointer read; zero IPC/serialization) | **0.5–2.0 ms** (localhost TCP/UDS IPC + JSON/Protobuf marshal per eval; riskier at 600+ evals/sec hot-spot pods) |
| **Memory Footprint** | `~24–32 MB` per application process (50,000 copies across fleet) | Shared `~32 MB` once per pod/node (saves RAM on high-density hosts with many containers) |
| **Upstream Connection Count** | 50,000 streams (`250/relay`, easily handled by 200 relays) | Reduced by 5x–20x if deployed as a node-level DaemonSet |
| **Polyglot Maintenance** | Must implement & test evaluation engine + MurmurHash3 + Ed25519 across every language (Go, Java, Python, TS, Rust, etc.) | Single evaluation binary (e.g., Go/Rust); thin client SDKs only perform local RPC |
| **Operational & Deployment Complexity** | Zero extra containers; works identically in Kubernetes, VMs, and serverless (AWS Lambda / Cloud Run) | Requires sidecar injection, startup ordering (`initContainer` races), sidecar upgrades, and extra failure modes |

- **Why We Chose In-Memory SDK:** Our capacity math shows 200 Edge Relays easily handle 50,000 SDK streams (`250–334/relay`), and `24–32 MB` RAM per process is negligible for modern services. Eliminating localhost IPC delivers **10–50x lower tail latency**, removes sidecar lifecycle/startup-ordering outages, and works seamlessly in serverless environments. Cross-language consistency is strictly enforced via a shared **golden test vector suite** (covering MurmurHash3, JCS/Ed25519 verification, and rule evaluation).
- **Hybrid Escape Hatch (When to Use a Sidecar/DaemonSet):** Our architecture naturally supports an **optional local Edge Relay DaemonSet/Sidecar** for ultra-dense Kubernetes nodes (hundreds of tiny containers per host) or niche languages without a native SDK—the application simply points its SDK/thin-client endpoint to `localhost` using the exact same protocol.

---

### 7.3 Consistency Model: Eventual Consistency with Monotonic Revisions vs. Strong Consensus

| Dimension | Bounded Eventual Consistency + Monotonic Revisions *(Chosen for Data Plane)* | Strong Consensus / Linearizable Reads (e.g., Cross-Region Raft Quorum per Eval) |
| :--- | :--- | :--- |
| **Evaluation Latency** | **10–100 µs** local RAM read (`<10 ms p99` easily met) | **50–250 ms** cross-region quorum RTT (**violates `<10 ms p99` by 5–25x**) |
| **Throughput Scalability** | Scales linearly to **3,000,000+ evals/sec** with zero coordination | Quorum leader / lease read bottlenecks collapse well before 3M global QPS |
| **Regional Blackout Behavior (CAP)** | **AP on Reads:** Zero regional downtime; partitioned regions evaluate uninterrupted from RAM | **CP on Reads:** Partitioned minority regions **must reject reads** to preserve linearizability (**violates zero regional downtime**) |
| **Cross-Instance Skew** | Brief `<2s` convergence window where Instance A sees `rev 482911` while Instance B still sees `rev 482910` | Zero skew—global instantaneous cutover across all nodes |
| **Version Regression Safety** | **Guaranteed Monotonic:** SDKs reject any `revision <= current_revision`, preventing rollbacks across relay failovers | Guaranteed linearizable |

- **Why We Chose a Hybrid Split (Strong Consensus in Control Plane, Monotonic Eventual Consistency in Data Plane):** By the CAP/PACELC theorem, linearizable global reads are physically incompatible with both `<10 ms p99` latency and zero regional downtime under full region failure. Conversely, feature flag authoring *does* require strong consistency so concurrent operators never overwrite edits or emit forked revision numbers. Separating the planes gives us **strong consensus + strict total ordering on writes** (Control Plane) and **lock-free, AP, monotonically advancing reads** (Data Plane) that converge globally in `<2s p99`.
- **Mitigating `<2s` Cross-Service Skew (When Strict Session Consistency Matters):** For sensitive multi-service user flows where Service A (on `rev 482911`) calls Service B (briefly on `rev 482910`), callers can propagate evaluated flag decisions in request context headers (or pass `min_revision` to wait/hint) without sacrificing the system's global availability or sub-millisecond hot path.


---

## 8. Observability, Security & Operational Runbook

### 8.1 Key SLIs, SLOs & Alerting Thresholds

Observability spans all three planes via OpenTelemetry/Prometheus metrics on Edge Relays and Control Plane services, SDK-reported heartbeat metadata piggybacked on Tier-1 60s telemetry flushes, and **synthetic canary SDK probes** deployed in all 4 cloud regions that toggle a canary flag every 60 seconds to continuously measure real end-to-end propagation.

| SLI | Definition & Measurement Source | Target SLO | Warn Alert | Page (Sev-1/2) Alert |
| :--- | :--- | :--- | :--- | :--- |
| **Propagation Lag (p99)** | `sdk_applied_at - control_plane_published_at` across all 4 regions (synthetic canary SDKs + fleet telemetry histograms) | **`< 2,000 ms` p99** (`< 500 ms` p50) | `> 1,200 ms` for 2m | **`> 2,000 ms`** for 2m (SLO burn) |
| **Stale SDK Percentage** | `%` of active reporting SDKs whose `current_revision < latest_revision` for `> 10 seconds` (or `> 3` revisions behind) | **`< 0.1%`** of fleet (`< 50` of 50,000 SDKs) | `> 0.5%` for 3m | **`> 2.0%`** for 2m |
| **Stream Reconnect Rate** | Global & per-region SDK stream handshakes/sec (`edge_relay_stream_connects_total`); normal baseline `~20–30/s` (4h pod churn + 30–60m jittered rotation) | **`< 50 req/sec`** steady global | `> 200 req/sec` for 1m | **`> 1,000 req/sec`** (failover storm or relay crash loop) |
| **SDK Evaluation Latency (p99)** | In-process `evaluate()` duration histogram sampled inside SDKs | **`< 10 ms` p99** (`< 1 ms` internal target) | `> 2 ms` p99 for 5m | **`> 8 ms` p99** for 2m |
| **Signature Verification Failures** | Total count of rejected snapshots/deltas/LKG files failing Ed25519 or SHA-256 checks (`sdk_sig_verify_failures_total`) | **`0`** | Any `>= 1` event | **`>= 1` event** (immediate Sev-1 security page) |
| **Relay Delta Ring Buffer Miss Rate** | `%` of warm `since_revision` reconnects falling back to full `500 KB` snapshot | **`< 1%`** of reconnects | `> 5%` for 5m | `> 20%` for 5m (risk of egress spike) |
| **Telemetry Drop Rate** | `%` of Tier-1 SDK summary buckets evicted from the 5-minute RAM ring buffer due to upstream backpressure | **`< 0.5%`** | `> 2%` for 5m | `> 10%` for 10m |

**Key Operational Dashboards:**
- **Global Propagation Heatmap:** Per-region p50/p95/p99 lag segmented by stage (DB commit → CDC → Event Bus → Edge Relay fan-out → SDK swap) so operators immediately isolate whether lag is in the Control Plane, WAN replication, or Edge Relays.
- **Fleet Revision Convergence Histogram:** Live distribution of `latest_revision - sdk_revision` across all 50,000 SDKs, highlighting stuck pods or regions degrading to ETag polling fallback.
- **Edge Relay Saturation Panel:** Active streams per relay (tracking N-1 ceiling of `334 SDKs/relay`), outbound queue evictions (slow consumers), and egress Mbps.

---

### 8.2 Security Architecture & Ed25519 Payload Verification

Because a compromised ruleset could disable authentication gates, bypass billing checks, or trigger global outages across 50,000 services, **every ruleset artifact is cryptographically signed at origin and verified end-to-end inside every SDK**—treating Edge Relays, CDNs, and local disk caches as untrusted distribution intermediaries.

#### Ed25519 Verification Pipeline (Executed Before Every Atomic Swap)

1. **Envelope Parsing:** Extract the `signature` object (`algorithm: "Ed25519"`, `key_id`, `canonicalization: "RFC8785-JCS"`, `payload_sha256`, `sig`). Reject immediately if `algorithm != "Ed25519"`.
2. **Public Key Lookup:** Resolve `key_id` against the SDK's pinned trusted public keyset (bundled in SDK builds and refreshable via a root-signed key manifest). Reject unknown or expired `key_id` values.
3. **Canonical Digest Check:** Serialize the unsigned payload fields (`environment`, `revision`, `published_at`, and `segments`/`flags` or `upserts`/`deletes`) via **RFC 8785 JCS**, compute `SHA-256`, and verify constant-time equality with `signature.payload_sha256`.
4. **Signature Verification:** Verify the 64-byte **Ed25519** signature `sig` over the canonical payload bytes using the resolved 32-byte public key (`~50–150 µs` CPU cost in Go/Rust/Java—negligible on background update threads).
5. **Monotonic Anti-Rollback Enforcement:**
   - Live stream/poll updates must satisfy `incoming.revision > current_revision` (preventing replay of older valid signed payloads to re-enable a killed feature).
   - Local disk LKG reloads on cold boot must pass the exact same Ed25519 verification before activation.
6. **Fail-Safe Rejection:** On any verification failure, the SDK **discards the payload, retains its active verified ruleset untouched, logs the rejected `key_id`/`revision`**, and increments `sdk_sig_verify_failures_total` to trigger an immediate Sev-1 security alert.

#### Zero-Downtime Signing Key Rotation
- Private signing keys reside exclusively inside **HSM / Cloud KMS** (never exported to disk or CI environments).
- **Quarterly Rotation Protocol:**
  1. Generate `key_id: N+1` in KMS and publish its public key to the root-signed SDK key manifest (`T - 14 days`).
  2. Confirm `> 99.99%` of fleet telemetry reports trust for `key_id: N+1`.
  3. Switch the Ruleset Signer to sign new revisions with `key_id: N+1` while keeping `key_id: N` trusted for LKG cache validation (`T + 0`).
  4. Retire `key_id: N` after all active snapshots and disk LKG caches have rolled forward (`T + 30 days`).

#### Defense in Depth
- **Scoped Authentication & Transport:** All SDK ↔ Relay and Relay ↔ Origin links enforce TLS 1.3 (mTLS internally between Control Plane, Event Bus, and Edge Relays). SDK credentials are strictly read-only, environment-scoped tokens (`sdk-prod-...`) that cannot invoke Control Plane write APIs.
- **Authoring Governance:** Production flag mutations enforce RBAC, mandatory change reason strings, and optional two-person approval for high-risk flags (with an audited break-glass override for emergency kill-switches).
- **Publish-Time Safety & PII Minimization:** Control Plane validation rejects non-linear/catastrophic regexes (enforcing RE2-compatible grammar) and prerequisite cycles before signing. Telemetry streams never emit raw user PII (emails, IPs, names); optional experiment exposure events hash `user_id` with a salted one-way digest inside the SDK before flushing.

---

### 8.3 Operational Runbook: Instant Kill-Switch & Rollback Workflow

When a newly deployed feature (e.g., `checkout-v2-flow`) triggers an elevated error rate, latency spike, or revenue drop, on-call operators execute the following deterministic mitigation workflow.

#### Path 1: Single-Flag Instant Kill-Switch (`< 2s` Global Mitigation)

1. **Trigger Kill-Switch (UI, CLI, or Automated Canary Alert):**
   ```bash
   ffctl kill checkout-v2-flow \
     --env production \
     --reason "INC-412: checkout 5xx spike (>2%)"
   ```
2. **Control Plane Fast-Path:**
   - Sets `enabled: false` (forcing immediate short-circuit evaluation to `off_variation`), bypasses non-emergency approval queues under audited break-glass RBAC, appends the immutable `audit_log` entry, and commits monotonic revision `N → N+1` (`~25–120 ms`).
   - Compiler emits a `1.0 KB` signed Brotli delta directly to the Global Event Bus (`~15–80 ms`).
3. **Global Fan-Out (`~215 ms` p50 / `~1.0 s` p99):**
   - Delta replicates across all 4 regions → 200 Edge Relays → 50,000 SDKs over persistent gRPC/SSE streams.
   - Each SDK verifies Ed25519 signature, swaps the atomic pointer, and immediately evaluates `checkout-v2-flow` to `off_variation` (`"legacy"`).
4. **Verify Fleet Convergence (`T + 5s`):**
   - Check the **Fleet Revision Convergence** dashboard: confirm `stale_sdk_percentage < 0.1%` for `revision >= N+1`.
   - Confirm Tier-2 telemetry counters show `checkout-v2-flow` evaluating 100% to `off_variation` and application 5xx alerts recovering.

#### Path 2: Multi-Flag Full Revision Rollback ("Roll Forward" Monotonically)

If a bulk deployment or segment edit broke multiple flags simultaneously, **never decrement `revision`** (SDK anti-rollback checks would reject any payload with `revision <= current_revision`). Instead, **roll back forward**:

1. **Inspect Audit History:**
   ```bash
   ffctl audit list --env production --limit 10
   ```
2. **Publish Target Historical State as a New Forward Revision:**
   ```bash
   ffctl rollback \
     --env production \
     --to-revision 482909 \
     --reason "INC-412: revert bulk rollout batch"
   ```
   - The Control Plane loads the verified snapshot at `revision 482909`, computes the minimal upsert/delete diff against `current_revision` (`482911`), commits it as a **new strictly higher revision (`482912`)** in the DB + `audit_log`, signs the delta with Ed25519, and fans it out globally in `< 2s`.

#### Path 3: Break-Glass Mitigation (If Control Plane DB/API Is Simultaneously Degraded)

If a severe incident coincides with a Control Plane authoring outage:
1. Run the offline/KMS-authorized break-glass tool (`ffctl break-glass-kill`) from the emergency bastion, referencing the latest CDN snapshot (`rev-482911.json.br`).
2. The tool flips `enabled: false` on the target flag, assigns an emergency forward revision (`482912`), signs the artifact via the KMS break-glass Ed25519 key, and uploads directly to the Multi-Region Snapshot Store / Event Bus.
3. Once the Control Plane recovers, reconcile `env_revisions.current_revision` to `>= 482912` and backfill the `audit_log` before re-enabling normal authoring writes.

#### Post-Incident Verification Checklist
- [ ] Confirm `stale_sdk_percentage < 0.1%` and zero `sdk_sig_verify_failures_total`.
- [ ] Identify any isolated pods stuck on ETag polling or old revisions (`> 60s` behind) and inspect local network/proxy logs.
- [ ] Verify the immutable `audit_log` entry links cleanly to the incident ticket (`INC-412`).
- [ ] Schedule cleanup of stale flag rules/kill-switches after the underlying application bug is patched.
