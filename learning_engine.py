"""Low-cost, evidence-first learning summaries for Gedeon TEST.

This module never changes trading rules. It summarizes persisted observations and
only promotes a pattern to CANDIDATE when the sample is large enough.
"""
from __future__ import annotations

from collections import defaultdict
from math import sqrt
from typing import Any

MIN_PATTERN_SAMPLE = 20
MIN_RESOLVED_SAMPLE = 20


def _nested(data: dict, *keys: str, default: Any = None) -> Any:
    value: Any = data
    for key in keys:
        if not isinstance(value, dict):
            return default
        value = value.get(key)
    return default if value is None else value


def build_learning_summary(
    cases: list[dict],
    patterns: list[dict] | None = None,
    strategy_version: str | None = None,
) -> dict:
    """Return version-isolated metrics; exclude unknown and unverified outcomes."""
    cases = cases or []
    patterns = patterns or []
    active_cases = (
        [row for row in cases if row.get("strategy_version") == strategy_version]
        if strategy_version else cases
    )
    legacy_cases = (
        [row for row in cases if row.get("strategy_version") != strategy_version]
        if strategy_version else []
    )
    legacy_verified = [
        row for row in legacy_cases
        if row.get("outcome_status") in ("WIN", "LOSS")
        and row.get("outcome_source") in ("USER_CONFIRMED", "BROKER_CONFIRMED")
    ]
    resolved = [
        row for row in active_cases
        if row.get("outcome_status") in ("WIN", "LOSS")
        and row.get("outcome_source") in ("USER_CONFIRMED", "BROKER_CONFIRMED")
    ]
    wins = sum(row.get("outcome_status") == "WIN" for row in resolved)
    losses = len(resolved) - wins
    r_values = [
        float(row["outcome_r"]) for row in resolved
        if row.get("outcome_r") is not None
    ]
    avg_r = sum(r_values) / len(r_values) if r_values else None

    decision_counts: dict[str, int] = defaultdict(int)
    for row in active_cases:
        decision_counts[str(row.get("decision_type") or "UNKNOWN")] += 1

    # Pattern discovery is descriptive only. A single loss can never create a rule.
    dimensions = (
        ("primary_bias", lambda c: _nested(c, "context", "primary_bias")),
        ("regime", lambda c: _nested(c, "context", "regime")),
        ("recent_impulse", lambda c: _nested(c, "context", "recent_impulse_direction")),
        ("structure", lambda c: _nested(c, "context", "structure", "type")),
        ("score_band", lambda c: (
            "6-7" if (_nested(c, "context", "score", default=0) or 0) >= 6
            else "4-5" if (_nested(c, "context", "score", default=0) or 0) >= 4
            else "0-3"
        )),
    )
    buckets: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for case in resolved:
        context = case.get("context") or {}
        for dimension, getter in dimensions:
            value = getter(case)
            if value is not None and str(value) not in ("", "None", "INSUFFICIENT"):
                buckets[(dimension, str(value))].append(case)

    discovered = []
    for (dimension, value), rows in buckets.items():
        n = len(rows)
        if n < MIN_PATTERN_SAMPLE:
            continue
        w = sum(row.get("outcome_status") == "WIN" for row in rows)
        rs = [float(row["outcome_r"]) for row in rows if row.get("outcome_r") is not None]
        mean_r = sum(rs) / len(rs) if rs else None
        # Wilson lower bound: avoid treating a noisy win-rate as strong evidence.
        p = w / n
        z = 1.96
        denom = 1 + z*z/n
        center = p + z*z/(2*n)
        margin = z * sqrt((p*(1-p) + z*z/(4*n))/n)
        lower = (center - margin) / denom
        discovered.append({
            "dimension": dimension,
            "value": value,
            "sample_count": n,
            "wins": w,
            "losses": n-w,
            "win_rate": round(p, 4),
            "wilson_95_lower": round(lower, 4),
            "average_r": round(mean_r, 4) if mean_r is not None else None,
            "status": "CANDIDATE" if n >= MIN_PATTERN_SAMPLE and lower >= 0.35 else "OBSERVING",
        })

    return {
        "cases_studied": len(active_cases),
        "legacy_cases_studied": len(legacy_cases),
        "legacy_verified_outcomes": len(legacy_verified),
        "legacy_verified_losses": sum(row.get("outcome_status") == "LOSS" for row in legacy_verified),
        "resolved_verified": len(resolved),
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / len(resolved), 4) if resolved else None,
        "average_r": round(avg_r, 4) if avg_r is not None else None,
        "decision_counts": dict(decision_counts),
        "patterns": sorted(discovered, key=lambda x: (x["sample_count"], x["average_r"] or -999), reverse=True)[:12],
        "stored_patterns": patterns[:12],
        "minimum_pattern_sample": MIN_PATTERN_SAMPLE,
        "learning_mode": "OBSERVATION_ONLY",
        "automatic_strategy_changes": False,
    }
