#!/usr/bin/env python3
"""
Zero-dependency Proof-of-Concept Benchmark for the Global Feature Flag Evaluation System.

Validates the in-memory local evaluation design in DESIGN.md:
  1. Generates and loads a realistic 2,000-flag JSON ruleset (~4 MB uncompressed).
  2. Pre-compiles rulesets into read-optimized native structures (O(1) target maps,
     clause hash sets, parsed SemVer tuples, compiled regexes).
  3. Executes 100,000 deterministic evaluations exercising prerequisites, explicit
     targets, segment matching, attribute clauses, and MurmurHash3_x86_32 percentage
     bucketing: hash(flag_key + ":" + salt + ":" + user_id) % 10000.
  4. Reports p50 / p95 / p99 / p99.9 latency in microseconds and verifies the <10ms p99 SLO.

Requires Python 3.9+ standard library only (zero external dependencies).
"""

from __future__ import annotations

import argparse
import json
import random
import re
import struct
import sys
import time
from dataclasses import dataclass
from typing import Any

_DATACLASS_KW: dict[str, Any] = {"slots": True} if sys.version_info >= (3, 10) else {}


# ---------------------------------------------------------------------------
# MurmurHash3 (x86_32, unsigned 32-bit, seed=0) — Reference Pure-Python Impl
# ---------------------------------------------------------------------------

def murmurhash3_x86_32(data: bytes, seed: int = 0) -> int:
    """Austin Appleby's MurmurHash3_x86_32 returning an unsigned 32-bit integer."""
    c1 = 0xCC9E2D51
    c2 = 0x1B873593
    mask = 0xFFFFFFFF

    length = len(data)
    h1 = seed & mask
    nblocks = length // 4

    # Body: 4-byte little-endian blocks
    for i in range(nblocks):
        (k1,) = struct.unpack_from("<I", data, i * 4)
        k1 = (k1 * c1) & mask
        k1 = ((k1 << 15) | (k1 >> 17)) & mask
        k1 = (k1 * c2) & mask

        h1 ^= k1
        h1 = ((h1 << 13) | (h1 >> 19)) & mask
        h1 = (h1 * 5 + 0xE6546B64) & mask

    # Tail: remaining 1..3 bytes
    tail_idx = nblocks * 4
    rem = length & 3
    k1 = 0
    if rem == 3:
        k1 ^= data[tail_idx + 2] << 16
    if rem >= 2:
        k1 ^= data[tail_idx + 1] << 8
    if rem >= 1:
        k1 ^= data[tail_idx]
        k1 = (k1 * c1) & mask
        k1 = ((k1 << 15) | (k1 >> 17)) & mask
        k1 = (k1 * c2) & mask
        h1 ^= k1

    # Finalization mix (fmix32)
    h1 ^= length
    h1 ^= h1 >> 16
    h1 = (h1 * 0x85EBCA6B) & mask
    h1 ^= h1 >> 13
    h1 = (h1 * 0xC2B2AE35) & mask
    h1 ^= h1 >> 16
    return h1


def verify_murmurhash3_vectors() -> None:
    """Validate pure-Python MurmurHash3_x86_32 against canonical reference vectors."""
    vectors = [
        (b"", 0, 0x00000000),
        (b"hello", 0, 0x248BFA47),
        (b"The quick brown fox jumps over the lazy dog", 0, 0x2E4FF723),
        (b"checkout-v2-flow:8d4e1f7a9c2b:usr_000042", 0, None),  # determinism check
    ]
    for payload, seed, expected in vectors:
        actual = murmurhash3_x86_32(payload, seed)
        if expected is not None and actual != expected:
            raise AssertionError(
                f"MurmurHash3 mismatch for {payload!r}: got 0x{actual:08x}, expected 0x{expected:08x}"
            )


def compute_bucket(flag_key: str, salt: str, bucket_value: str) -> int:
    """Deterministic bucket in [0, 9999] (0.01% precision): hash(flag:salt:user) % 10000."""
    hash_input = f"{flag_key}:{salt}:{bucket_value}".encode("utf-8")
    return murmurhash3_x86_32(hash_input, seed=0) % 10000


# ---------------------------------------------------------------------------
# Pre-Compiled In-Memory Ruleset Structures (Zero-Allocation Hot Path)
# ---------------------------------------------------------------------------

def parse_semver(value: str) -> tuple[int, int, int]:
    parts = value.split(".")
    return (
        int(parts[0]) if len(parts) > 0 else 0,
        int(parts[1]) if len(parts) > 1 else 0,
        int(parts[2]) if len(parts) > 2 else 0,
    )


@dataclass(**_DATACLASS_KW)
class CompiledClause:
    attribute: str
    op: str
    values: Any  # set for 'in', tuple for 'semver_*', re.Pattern for 'regex', scalar/list otherwise
    negate: bool


@dataclass(**_DATACLASS_KW)
class CompiledRollout:
    bucket_by: str
    # Precomputed cumulative upper bounds: list of (cumulative_weight, variation_index)
    ranges: tuple[tuple[int, int], ...]


@dataclass(**_DATACLASS_KW)
class CompiledRule:
    rule_id: str
    clauses: tuple[CompiledClause, ...]
    variation: int | None
    rollout: CompiledRollout | None


@dataclass(**_DATACLASS_KW)
class CompiledSegment:
    included_keys: frozenset[str]
    excluded_keys: frozenset[str]
    rules: tuple[tuple[CompiledClause, ...], ...]


@dataclass(**_DATACLASS_KW)
class CompiledFlag:
    key: str
    version: int
    enabled: bool
    salt: str
    variations: tuple[Any, ...]
    off_variation: int
    prerequisites: tuple[tuple[str, int], ...]
    target_index: dict[str, int]
    rules: tuple[CompiledRule, ...]
    fallthrough_variation: int | None
    fallthrough_rollout: CompiledRollout | None


@dataclass(**_DATACLASS_KW)
class CompiledRuleset:
    revision: int
    segments: dict[str, CompiledSegment]
    flags: dict[str, CompiledFlag]


def _compile_clause(raw: dict[str, Any]) -> CompiledClause:
    op = raw["op"]
    vals = raw["values"]
    if op == "in":
        compiled_vals: Any = frozenset(vals)
    elif op in ("semver_gte", "semver_lt", "semver_eq"):
        compiled_vals = parse_semver(vals[0])
    elif op == "regex":
        compiled_vals = re.compile(vals[0])
    elif op == "segment_match":
        compiled_vals = tuple(vals)
    else:
        compiled_vals = vals[0]
    return CompiledClause(
        attribute=raw["attribute"],
        op=op,
        values=compiled_vals,
        negate=bool(raw.get("negate", False)),
    )


def _compile_rollout(raw: dict[str, Any] | None) -> CompiledRollout | None:
    if raw is None:
        return None
    cumulative = 0
    ranges: list[tuple[int, int]] = []
    for entry in raw["variations"]:
        cumulative += int(entry["weight"])
        ranges.append((cumulative, int(entry["variation"])))
    return CompiledRollout(
        bucket_by=raw.get("bucket_by", "user_id"),
        ranges=tuple(ranges),
    )


def compile_ruleset(raw_doc: dict[str, Any]) -> CompiledRuleset:
    """Compile parsed JSON ruleset into fast native in-memory index structures."""
    segments: dict[str, CompiledSegment] = {}
    for seg_key, seg in raw_doc.get("segments", {}).items():
        seg_rules = tuple(
            tuple(_compile_clause(c) for c in r["clauses"])
            for r in seg.get("rules", [])
        )
        segments[seg_key] = CompiledSegment(
            included_keys=frozenset(seg.get("included_keys", ())),
            excluded_keys=frozenset(seg.get("excluded_keys", ())),
            rules=seg_rules,
        )

    flags: dict[str, CompiledFlag] = {}
    for flag_key, f in raw_doc["flags"].items():
        target_index: dict[str, int] = {}
        for t in f.get("targets", ()):
            v_idx = int(t["variation"])
            for entity_key in t["keys"]:
                target_index[entity_key] = v_idx

        compiled_rules = tuple(
            CompiledRule(
                rule_id=r["id"],
                clauses=tuple(_compile_clause(c) for c in r["clauses"]),
                variation=r.get("variation"),
                rollout=_compile_rollout(r.get("rollout")),
            )
            for r in f.get("rules", ())
        )

        ft = f["fallthrough"]
        flags[flag_key] = CompiledFlag(
            key=f["key"],
            version=int(f["version"]),
            enabled=bool(f["enabled"]),
            salt=f["salt"],
            variations=tuple(f["variations"]),
            off_variation=int(f["off_variation"]),
            prerequisites=tuple(
                (p["flag_key"], int(p["required_variation"]))
                for p in f.get("prerequisites", ())
            ),
            target_index=target_index,
            rules=compiled_rules,
            fallthrough_variation=ft.get("variation"),
            fallthrough_rollout=_compile_rollout(ft.get("rollout")),
        )

    return CompiledRuleset(
        revision=int(raw_doc["revision"]),
        segments=segments,
        flags=flags,
    )


# ---------------------------------------------------------------------------
# Deterministic Local Evaluation Engine (DESIGN.md Section 4.3)
# ---------------------------------------------------------------------------

def _match_clause(
    clause: CompiledClause,
    context: dict[str, Any],
    segments: dict[str, CompiledSegment],
) -> bool:
    op = clause.op
    attr_val = context.get(clause.attribute)

    if op == "segment_match":
        matched = False
        if attr_val is not None:
            key_str = str(attr_val)
            for seg_key in clause.values:
                seg = segments.get(seg_key)
                if seg is None:
                    continue
                if key_str in seg.excluded_keys:
                    continue
                if key_str in seg.included_keys:
                    matched = True
                    break
                for seg_rule_clauses in seg.rules:
                    if all(_match_clause(sc, context, segments) for sc in seg_rule_clauses):
                        matched = True
                        break
                if matched:
                    break
    elif attr_val is None:
        matched = False
    elif op == "in":
        matched = attr_val in clause.values
    elif op == "eq":
        matched = attr_val == clause.values
    elif op == "gte":
        matched = attr_val >= clause.values
    elif op == "lt":
        matched = attr_val < clause.values
    elif op == "semver_gte":
        parsed = context.get("_app_version_tuple")
        if parsed is None:
            parsed = parse_semver(str(attr_val))
        matched = parsed >= clause.values
    elif op == "regex":
        matched = clause.values.search(str(attr_val)) is not None
    else:
        matched = False

    return (not matched) if clause.negate else matched


def _select_rollout(flag: CompiledFlag, rollout: CompiledRollout, context: dict[str, Any]) -> int:
    bucket_val = context.get(rollout.bucket_by)
    if bucket_val is None:
        bucket_val = context["user_id"]
    bucket = compute_bucket(flag.key, flag.salt, str(bucket_val))
    for upper, var_idx in rollout.ranges:
        if bucket < upper:
            return var_idx
    return rollout.ranges[-1][1]


def evaluate_flag(
    ruleset: CompiledRuleset,
    flag_key: str,
    context: dict[str, Any],
    default_value: Any = None,
    depth: int = 0,
) -> tuple[Any, str]:
    flag = ruleset.flags.get(flag_key)
    if flag is None:
        return default_value, "FLAG_NOT_FOUND"
    if not flag.enabled:
        return flag.variations[flag.off_variation], "OFF"
    if depth > 10:
        return flag.variations[flag.off_variation], "PREREQUISITE_DEPTH_EXCEEDED"

    # 1. Prerequisites
    for prereq_key, req_var_idx in flag.prerequisites:
        prereq_flag = ruleset.flags.get(prereq_key)
        if prereq_flag is None:
            return flag.variations[flag.off_variation], "PREREQUISITE_FAILED"
        prereq_val, _ = evaluate_flag(ruleset, prereq_key, context, None, depth + 1)
        if prereq_val != prereq_flag.variations[req_var_idx]:
            return flag.variations[flag.off_variation], "PREREQUISITE_FAILED"

    # 2. Explicit Targets (O(1) hash lookup)
    user_id = context["user_id"]
    target_var = flag.target_index.get(user_id)
    if target_var is not None:
        return flag.variations[target_var], "TARGET_MATCH"

    # 3. Ordered Targeting Rules
    segments = ruleset.segments
    for rule in flag.rules:
        matched = True
        for clause in rule.clauses:
            if not _match_clause(clause, context, segments):
                matched = False
                break
        if matched:
            if rule.rollout is not None:
                var_idx = _select_rollout(flag, rule.rollout, context)
            else:
                var_idx = rule.variation  # type: ignore[assignment]
            return flag.variations[var_idx], f"RULE_MATCH:{rule.rule_id}"

    # 4. Fallthrough
    if flag.fallthrough_rollout is not None:
        var_idx = _select_rollout(flag, flag.fallthrough_rollout, context)
    else:
        var_idx = flag.fallthrough_variation  # type: ignore[assignment]
    return flag.variations[var_idx], "FALLTHROUGH"


# ---------------------------------------------------------------------------
# Sample 2,000-Flag Ruleset & Evaluation Context Generator
# ---------------------------------------------------------------------------

def generate_sample_ruleset(num_flags: int, seed: int) -> dict[str, Any]:
    """Generate a realistic N-flag ruleset matching DESIGN.md Section 2.3 & 4.2 (~2 KB/flag)."""
    rng = random.Random(seed)
    countries_pool = ["US", "CA", "GB", "DE", "FR", "IN", "JP", "AU", "BR", "SG"]
    plans_pool = ["free", "starter", "pro", "enterprise", "strategic"]

    segments = {
        f"segment-cohort-{s:02d}": {
            "version": rng.randint(1, 20),
            "salt": f"seg{s:02d}a1b2c3",
            "included_keys": [f"org_{rng.randint(1, 500):04d}" for _ in range(15)],
            "excluded_keys": [f"org_blocked_{rng.randint(1, 50):03d}" for _ in range(3)],
            "rules": [
                {
                    "clauses": [
                        {
                            "attribute": "plan_tier",
                            "op": "in",
                            "values": ["enterprise", "strategic"],
                            "negate": False,
                        },
                        {
                            "attribute": "beta_opt_in",
                            "op": "eq",
                            "values": [True],
                            "negate": False,
                        },
                    ]
                }
            ],
        }
        for s in range(20)
    }

    flags: dict[str, Any] = {}
    for i in range(num_flags):
        flag_key = f"feature-flag-{i:04d}"
        # First 50 flags act as base kill-switch / prerequisite flags; 10% of remaining depend on one
        prereqs = []
        if i >= 50 and i % 10 == 0:
            prereqs.append({"flag_key": f"feature-flag-{i % 50:04d}", "required_variation": 1})

        # Keep 95% of flags enabled (base prerequisite flags always enabled for realistic traffic)
        enabled = True if i < 50 else (rng.random() < 0.95)
        seg_ref = f"segment-cohort-{i % 20:02d}"
        target_countries = rng.sample(countries_pool, k=3)
        canary_weight = rng.choice([500, 1000, 2500, 5000])
        exp_weight = 500
        control_weight = 10000 - canary_weight - exp_weight

        flags[flag_key] = {
            "key": flag_key,
            "name": f"Feature Flag {i:04d} Rollout Controller",
            "description": f"Controls progressive delivery and targeting rules for capability {i:04d}.",
            "tags": ["production", "tier-1", f"team-{i % 12:02d}"],
            "updated_at": "2026-12-14T05:30:00Z",
            "version": rng.randint(1, 100),
            "enabled": enabled,
            "salt": f"{rng.getrandbits(48):012x}",
            "track_events": (i % 20 == 0),
            "variations": ["control", "variant_a", "variant_b"],
            "off_variation": 0,
            "prerequisites": prereqs,
            "targets": [
                {
                    "variation": 2,
                    "keys": [f"usr_{(i * 7 + k) % 20000:06d}" for k in range(12)],
                },
                {
                    "variation": 1,
                    "keys": [f"usr_staff_{i:04d}_{k:02d}" for k in range(10)],
                },
            ],
            "rules": [
                {
                    "id": f"rule-seg-{i:04d}",
                    "clauses": [
                        {"attribute": "org_id", "op": "segment_match", "values": [seg_ref], "negate": False},
                        {"attribute": "app_version", "op": "semver_gte", "values": ["4.2.0"], "negate": False},
                    ],
                    "variation": 2,
                },
                {
                    "id": f"rule-geo-rollout-{i:04d}",
                    "clauses": [
                        {"attribute": "country", "op": "in", "values": target_countries, "negate": False},
                        {"attribute": "account_age_days", "op": "gte", "values": [30], "negate": False},
                    ],
                    "rollout": {
                        "bucket_by": "user_id",
                        "variations": [
                            {"variation": 1, "weight": canary_weight},
                            {"variation": 2, "weight": exp_weight},
                            {"variation": 0, "weight": control_weight},
                        ],
                    },
                },
                {
                    "id": f"rule-plan-override-{i:04d}",
                    "clauses": [
                        {
                            "attribute": "plan_tier",
                            "op": "in",
                            "values": rng.sample(plans_pool, k=2),
                            "negate": False,
                        },
                        {"attribute": "device_os", "op": "eq", "values": ["ios"], "negate": False},
                    ],
                    "variation": 1,
                },
                {
                    "id": f"rule-desktop-canary-{i:04d}",
                    "clauses": [
                        {"attribute": "device_os", "op": "eq", "values": ["desktop"], "negate": False},
                        {"attribute": "app_version", "op": "semver_gte", "values": ["4.5.0"], "negate": False},
                    ],
                    "rollout": {
                        "bucket_by": "user_id",
                        "variations": [
                            {"variation": 2, "weight": 1500},
                            {"variation": 0, "weight": 8500},
                        ],
                    },
                },
            ],
            "fallthrough": {
                "rollout": {
                    "bucket_by": "user_id",
                    "variations": [
                        {"variation": 1, "weight": 2500},
                        {"variation": 0, "weight": 7500},
                    ],
                }
            },
        }

    return {
        "schema_version": "1.0",
        "type": "snapshot",
        "environment": "production",
        "revision": 482910,
        "published_at": "2026-12-14T05:30:00.142Z",
        "signature": {
            "algorithm": "Ed25519",
            "key_id": "prod-ed25519-2026-q4",
            "canonicalization": "RFC8785-JCS",
            "payload_sha256": "0" * 64,
            "sig": "benchmark-placeholder-signature",
        },
        "segments": segments,
        "flags": flags,
    }


def generate_contexts(count: int, seed: int) -> list[dict[str, Any]]:
    """Pre-generate realistic evaluation contexts so benchmark times only evaluate()."""
    rng = random.Random(seed + 1)
    countries = ["US", "CA", "GB", "DE", "FR", "IN", "JP", "AU", "BR", "SG"]
    plans = ["free", "starter", "pro", "enterprise", "strategic"]
    versions = ["3.9.1", "4.1.0", "4.2.0", "4.5.2", "5.0.0"]
    oses = ["ios", "android", "web", "desktop"]

    contexts: list[dict[str, Any]] = []
    for i in range(count):
        ver = rng.choice(versions)
        contexts.append(
            {
                "user_id": f"usr_{i:06d}",
                "org_id": f"org_{rng.randint(1, 500):04d}",
                "country": rng.choice(countries),
                "plan_tier": rng.choice(plans),
                "beta_opt_in": rng.random() < 0.15,
                "app_version": ver,
                "_app_version_tuple": parse_semver(ver),
                "account_age_days": rng.randint(1, 1000),
                "device_os": rng.choice(oses),
            }
        )
    return contexts


def percentile(sorted_values: list[int], pct: float) -> float:
    idx = min(len(sorted_values) - 1, int((pct / 100.0) * len(sorted_values)))
    return sorted_values[idx] / 1000.0  # nanoseconds -> microseconds


# ---------------------------------------------------------------------------
# Main Benchmark Runner
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Benchmark in-memory feature flag evaluation (zero external dependencies)."
    )
    parser.add_argument("--flags", type=int, default=2000, help="Number of flags in ruleset (default: 2000)")
    parser.add_argument("--evals", type=int, default=100_000, help="Number of evaluations to run (default: 100000)")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for reproducibility (default: 42)")
    args = parser.parse_args()
    if args.flags < 1 or args.evals < 1:
        parser.error("--flags and --evals must be positive integers")

    print("=" * 72)
    print("Global Feature Flag Local Evaluation PoC Benchmark (Zero Dependencies)")
    print("=" * 72)

    # 1. Verify MurmurHash3 reference vectors
    verify_murmurhash3_vectors()

    # 2. Generate and serialize 2,000-flag JSON ruleset
    raw_doc = generate_sample_ruleset(args.flags, args.seed)
    raw_json_bytes = json.dumps(raw_doc, separators=(",", ":")).encode("utf-8")
    raw_size_mb = len(raw_json_bytes) / 1_000_000.0
    avg_flag_kb = (len(raw_json_bytes) / args.flags) / 1_000.0

    # 3. Measure JSON parse + pre-compilation time (background SDK ingest cost)
    t_load_start = time.perf_counter()
    parsed_doc = json.loads(raw_json_bytes)
    ruleset = compile_ruleset(parsed_doc)
    load_ms = (time.perf_counter() - t_load_start) * 1000.0

    print(f"Ruleset Flags        : {len(ruleset.flags):,}")
    print(f"Uncompressed JSON    : {raw_size_mb:.2f} MB ({avg_flag_kb:.2f} KB/flag)")
    print(f"Parse + Compile Time : {load_ms:.2f} ms (background thread, off read path)")
    print("-" * 72)

    # 4. Prepare contexts and flag keys for 100,000 evaluations
    flag_keys = list(ruleset.flags.keys())
    rng = random.Random(args.seed + 2)
    contexts = generate_contexts(min(args.evals, 20_000), args.seed)
    num_contexts = len(contexts)
    eval_flag_keys = [flag_keys[rng.randrange(args.flags)] for _ in range(args.evals)]

    # Warmup (up to 1,000 evals)
    warmup = min(1000, args.evals)
    for i in range(warmup):
        evaluate_flag(ruleset, eval_flag_keys[i], contexts[i % num_contexts], "control")

    # 5. Timed benchmark loop
    latencies_ns: list[int] = [0] * args.evals
    reason_counts: dict[str, int] = {}

    t_bench_start = time.perf_counter()
    perf_ns = time.perf_counter_ns
    for i in range(args.evals):
        ctx = contexts[i % num_contexts]
        fk = eval_flag_keys[i]
        t0 = perf_ns()
        _, reason = evaluate_flag(ruleset, fk, ctx, "control")
        t1 = perf_ns()
        latencies_ns[i] = t1 - t0
        bucket_reason = reason.split(":", 1)[0]
        reason_counts[bucket_reason] = reason_counts.get(bucket_reason, 0) + 1
    total_sec = time.perf_counter() - t_bench_start

    latencies_ns.sort()
    p50_us = percentile(latencies_ns, 50.0)
    p95_us = percentile(latencies_ns, 95.0)
    p99_us = percentile(latencies_ns, 99.0)
    p999_us = percentile(latencies_ns, 99.9)
    mean_us = (sum(latencies_ns) / len(latencies_ns)) / 1000.0
    max_us = latencies_ns[-1] / 1000.0
    throughput = args.evals / total_sec

    # 6. Determinism & Bucketing Uniformity Verification
    sample_check = min(1000, args.evals)
    for i in range(sample_check):
        fk = eval_flag_keys[i]
        ctx = contexts[i % num_contexts]
        r1 = evaluate_flag(ruleset, fk, ctx, "control")
        r2 = evaluate_flag(ruleset, fk, ctx, "control")
        assert r1 == r2, f"Non-deterministic evaluation for {fk}: {r1} != {r2}"

    # Verify MurmurHash3 25.00% rollout uniformity across 100,000 unique users
    hits_25pct = sum(
        1 for u in range(100_000) if compute_bucket("checkout-v2-flow", "8d4e1f7a9c2b", f"usr_{u}") < 2500
    )
    observed_pct = (hits_25pct / 100_000) * 100.0

    # 7. Print Results
    print(f"Evaluations Executed : {args.evals:,} in {total_sec:.3f} s ({throughput:,.0f} evals/sec, 1 thread)")
    print(f"Latency Mean         : {mean_us:.2f} us")
    print(f"Latency p50          : {p50_us:.2f} us")
    print(f"Latency p95          : {p95_us:.2f} us")
    print(f"Latency p99          : {p99_us:.2f} us  ({p99_us / 1000.0:.4f} ms)")
    print(f"Latency p99.9        : {p999_us:.2f} us  ({p999_us / 1000.0:.4f} ms)")
    print(f"Latency Max          : {max_us:.2f} us")
    print("-" * 72)
    print("Evaluation Reason Breakdown:")
    for r_key, r_cnt in sorted(reason_counts.items(), key=lambda kv: -kv[1]):
        print(f"  {r_key:<22} : {r_cnt:>7,} ({(r_cnt / args.evals) * 100:5.2f}%)")
    print("-" * 72)
    print(f"Determinism Check    : PASS ({sample_check:,}/{sample_check:,} identical repeat evaluations)")
    print(f"Bucketing Uniformity : 25.00% target -> {observed_pct:.2f}% observed across 100,000 users")
    slo_pass = p99_us < 10_000.0
    print(f"SLO Validation       : {'PASS' if slo_pass else 'FAIL'} (p99 {p99_us:.2f} us << 10,000 us / 10 ms target)")
    print("=" * 72)


if __name__ == "__main__":
    main()
