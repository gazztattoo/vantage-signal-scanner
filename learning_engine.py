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



def evaluate_counterfactual_path(
    direction: str,
    entry: float,
    stop: float,
    target: float,
    candles: list[dict],
    first_eligible_time,
    max_lifetime_candles: int = 24,
) -> dict | None:
    """Replay a validated stop-entry signal without assuming the user traded it.

    Entry must be touched first. If entry and an exit level occur in the same
    OHLC candle, order is unknowable and the result is AMBIGUOUS.
    """
    if direction not in ("COMPRA", "VENTA") or entry <= 0 or stop <= 0 or target <= 0:
        raise ValueError("Invalid counterfactual signal levels.")
    risk = abs(entry - stop)
    if risk <= 0:
        raise ValueError("Invalid counterfactual risk.")
    activated = False
    entry_candle = None
    elapsed = 0
    last_eligible = None

    for candle in candles:
        candle_time = candle["time"]
        if candle_time < first_eligible_time:
            continue
        elapsed += 1
        last_eligible = candle
        high = float(candle["high"])
        low = float(candle["low"])
        close = float(candle["close"])
        if direction == "COMPRA":
            entry_touched = high >= entry
            hit_sl = low <= stop
            hit_tp = high >= target
        else:
            entry_touched = low <= entry
            hit_sl = high >= stop
            hit_tp = low <= target

        if not activated:
            if not entry_touched:
                if elapsed >= max_lifetime_candles:
                    return {
                        "status": "NO_ENTRY", "entry_triggered": False,
                        "candles_observed": elapsed, "result_r": None,
                        "entry_candle_time": None, "resolution_candle_time": candle_time,
                        "exit_price": None,
                    }
                continue
            activated = True
            entry_candle = candle_time
            if hit_sl or hit_tp:
                return {
                    "status": "AMBIGUOUS", "entry_triggered": True,
                    "candles_observed": elapsed, "result_r": None,
                    "entry_candle_time": entry_candle,
                    "resolution_candle_time": candle_time, "exit_price": None,
                }
            if elapsed >= max_lifetime_candles:
                result_r = ((close-entry) if direction == "COMPRA" else (entry-close)) / risk
                return {
                    "status": "EXPIRED", "entry_triggered": True,
                    "candles_observed": elapsed, "result_r": round(result_r, 6),
                    "entry_candle_time": entry_candle,
                    "resolution_candle_time": candle_time, "exit_price": close,
                }
            continue

        if hit_sl and hit_tp:
            status, result_r, exit_price = "AMBIGUOUS", None, None
        elif hit_sl:
            status, result_r, exit_price = "SL", -1.0, stop
        elif hit_tp:
            status, result_r, exit_price = "TP", abs(target-entry)/risk, target
        else:
            status, result_r, exit_price = None, None, None

        if status:
            return {
                "status": status, "entry_triggered": True,
                "candles_observed": elapsed, "result_r": result_r,
                "entry_candle_time": entry_candle,
                "resolution_candle_time": candle_time, "exit_price": exit_price,
            }
        if elapsed >= max_lifetime_candles:
            result_r = ((close-entry) if direction == "COMPRA" else (entry-close)) / risk
            return {
                "status": "EXPIRED", "entry_triggered": True,
                "candles_observed": elapsed, "result_r": round(result_r, 6),
                "entry_candle_time": entry_candle,
                "resolution_candle_time": candle_time, "exit_price": close,
            }
    return None

def measure_pre_entry_excursion(
    direction: str,
    entry: float,
    stop: float,
    candles: list[dict],
    first_eligible_time,
) -> dict | None:
    """Measure adverse movement while a validated stop-entry remains untriggered.

    This is a market-path diagnostic, not trade P/L or a simulated stop-out.
    It is intentionally separate from TP/SL counterfactual outcomes.
    """
    if direction not in ("COMPRA", "VENTA") or entry <= 0 or stop <= 0:
        raise ValueError("Invalid pre-entry observation levels.")
    risk = abs(entry - stop)
    if risk <= 0:
        raise ValueError("Invalid pre-entry risk.")
    eligible = [
        candle for candle in (candles or [])
        if candle["time"] >= first_eligible_time
    ]
    if not eligible:
        return None

    max_adverse_distance = 0.0
    worst_price = None
    latest_close = None
    latest_time = None
    for candle in eligible:
        high, low = float(candle["high"]), float(candle["low"])
        close = float(candle["close"])
        entry_touched = high >= entry if direction == "COMPRA" else low <= entry
        if entry_touched:
            return None
        adverse_distance = (
            max(0.0, entry - low) if direction == "COMPRA"
            else max(0.0, high - entry)
        )
        if adverse_distance > max_adverse_distance:
            max_adverse_distance = adverse_distance
            worst_price = low if direction == "COMPRA" else high
        latest_close = close
        latest_time = candle["time"]

    close_distance = (
        latest_close - entry if direction == "COMPRA"
        else entry - latest_close
    )
    return {
        "status": "WATCHING_NO_ENTRY",
        "entry_triggered": False,
        "candles_observed": len(eligible),
        "pre_entry_max_adverse_distance": round(max_adverse_distance, 6),
        "pre_entry_max_adverse_r": round(max_adverse_distance / risk, 6),
        "pre_entry_worst_price": worst_price,
        "pre_entry_close_distance": round(close_distance, 6),
        "pre_entry_close_distance_r": round(close_distance / risk, 6),
        "last_observed_candle_time": latest_time,
        "is_trade_pnl": False,
        "is_stop_out": False,
    }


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

    pre_entry_observations = [
        row for row in active_cases
        if row.get("decision_type") == "VALIDATED"
        and isinstance(row.get("counterfactual"), dict)
        and (
            row["counterfactual"].get("status") == "WATCHING_NO_ENTRY"
            or row["counterfactual"].get("pre_entry_max_adverse_r") is not None
        )
    ]
    pre_entry_adverse_values = [
        float(row["counterfactual"]["pre_entry_max_adverse_r"])
        for row in pre_entry_observations
        if row["counterfactual"].get("pre_entry_max_adverse_r") is not None
    ]
    counterfactual_cases = [
        row for row in active_cases
        if row.get("decision_type") == "VALIDATED"
        and isinstance(row.get("counterfactual"), dict)
        and row["counterfactual"].get("status") in ("TP", "SL", "NO_ENTRY", "EXPIRED", "AMBIGUOUS")
    ]
    counterfactual_filled = [
        row for row in counterfactual_cases
        if row["counterfactual"].get("entry_triggered") is True
    ]
    counterfactual_closed = [
        row for row in counterfactual_filled
        if row["counterfactual"].get("status") in ("TP", "SL")
    ]
    cf_wins = sum(row["counterfactual"].get("status") == "TP" for row in counterfactual_closed)
    cf_losses = sum(row["counterfactual"].get("status") == "SL" for row in counterfactual_closed)
    cf_r = [
        float(row["counterfactual"]["result_r"])
        for row in counterfactual_closed
        if row["counterfactual"].get("result_r") is not None
    ]
    cf_buckets: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for case in counterfactual_closed:
        for dimension, getter in dimensions:
            value = getter(case)
            if value is not None and str(value) not in ("", "None", "INSUFFICIENT"):
                cf_buckets[(dimension, str(value))].append(case)
    cf_patterns = []
    for (dimension, value), rows in cf_buckets.items():
        n = len(rows)
        if n < MIN_PATTERN_SAMPLE:
            continue
        w = sum(row["counterfactual"].get("status") == "TP" for row in rows)
        rs = [float(row["counterfactual"]["result_r"]) for row in rows
              if row["counterfactual"].get("result_r") is not None]
        p = w / n
        z = 1.96
        denom = 1 + z*z/n
        center = p + z*z/(2*n)
        margin = z * sqrt((p*(1-p) + z*z/(4*n))/n)
        lower = (center - margin) / denom
        cf_patterns.append({
            "dimension": dimension, "value": value, "sample_count": n,
            "wins": w, "losses": n-w, "win_rate": round(p, 4),
            "wilson_95_lower": round(lower, 4),
            "average_r": round(sum(rs)/len(rs), 4) if rs else None,
            "status": "CANDIDATE" if lower >= 0.35 else "OBSERVING",
        })

    error_diagnostics = build_error_diagnostics(counterfactual_cases)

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
        "counterfactual": {
            "validated_signals": sum(row.get("decision_type") == "VALIDATED" for row in active_cases),
            "evaluated": len(counterfactual_cases),
            "awaiting_outcome": max(0, sum(row.get("decision_type") == "VALIDATED" for row in active_cases) - len(counterfactual_cases)),
            "entry_triggered": len(counterfactual_filled),
            "pre_entry_observations": len(pre_entry_observations),
            "pre_entry_adverse_at_least_half_r": sum(value >= 0.5 for value in pre_entry_adverse_values),
            "max_pre_entry_adverse_r": round(max(pre_entry_adverse_values), 4) if pre_entry_adverse_values else None,
            "pre_entry_is_not_trade_pnl": True,
            "manual_trade_registered": sum(row["counterfactual"].get("manual_trade_tracking") == "REGISTERED" for row in counterfactual_cases),
            "manual_trade_not_registered": sum(row["counterfactual"].get("manual_trade_tracking") == "NOT_REGISTERED" for row in counterfactual_cases),
            "manual_trade_tracking_unknown": sum(row["counterfactual"].get("manual_trade_tracking") == "UNKNOWN" for row in counterfactual_cases),
            "no_entry": sum(row["counterfactual"].get("status") == "NO_ENTRY" for row in counterfactual_cases),
            "ambiguous": sum(row["counterfactual"].get("status") == "AMBIGUOUS" for row in counterfactual_cases),
            "expired": sum(row["counterfactual"].get("status") == "EXPIRED" for row in counterfactual_cases),
            "wins": cf_wins,
            "losses": cf_losses,
            "win_rate": round(cf_wins / len(counterfactual_closed), 4) if counterfactual_closed else None,
            "average_r": round(sum(cf_r) / len(cf_r), 4) if cf_r else None,
            "patterns": sorted(cf_patterns, key=lambda x: (x["sample_count"], x["average_r"] or -999), reverse=True)[:12],
            "label": "ESTIMACIÓN CONTRAFACTUAL POR VELAS · NO ES RESULTADO DE UNA OPERACIÓN REAL",
        },
        "patterns": sorted(discovered, key=lambda x: (x["sample_count"], x["average_r"] or -999), reverse=True)[:12],
        "error_diagnostics": error_diagnostics,
        "stored_patterns": patterns[:12],
        "minimum_pattern_sample": MIN_PATTERN_SAMPLE,
        "learning_mode": "OBSERVATION_ONLY",
        "automatic_strategy_changes": False,
    }



def build_error_diagnostics(counterfactual_cases: list[dict], min_sample: int = 5) -> dict:
    """Describe recurring weak contexts from replayed signals; never creates rules."""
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
        ("side", lambda c: c.get("side")),
    )
    closed = [
        row for row in (counterfactual_cases or [])
        if row.get("counterfactual", {}).get("status") in ("TP", "SL")
        and row.get("counterfactual", {}).get("result_r") is not None
    ]
    buckets: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for case in closed:
        for dimension, getter in dimensions:
            value = getter(case)
            if value is not None and str(value) not in ("", "None", "INSUFFICIENT"):
                buckets[(dimension, str(value))].append(case)

    recurring = []
    for (dimension, value), rows in buckets.items():
        n = len(rows)
        losses = sum(row["counterfactual"]["status"] == "SL" for row in rows)
        if n < min_sample or losses < 3 or losses / n < 0.60:
            continue
        r_values = [float(row["counterfactual"]["result_r"]) for row in rows]
        recurring.append({
            "dimension": dimension,
            "value": value,
            "sample_count": n,
            "stop_outs": losses,
            "targets": n - losses,
            "stop_out_rate": round(losses / n, 4),
            "average_r": round(sum(r_values) / len(r_values), 4),
            "status": "REPEATED_WEAKNESS_TO_REVIEW",
        })
    no_entry = sum(
        row.get("counterfactual", {}).get("status") == "NO_ENTRY"
        for row in (counterfactual_cases or [])
    )
    ambiguous = sum(
        row.get("counterfactual", {}).get("status") == "AMBIGUOUS"
        for row in (counterfactual_cases or [])
    )
    return {
        "evaluated_closed_signals": len(closed),
        "no_entry_is_not_a_loss": no_entry,
        "ambiguous_excluded": ambiguous,
        "minimum_sample": min_sample,
        "recurring_weaknesses": sorted(
            recurring, key=lambda x: (x["stop_out_rate"], x["sample_count"]), reverse=True
        )[:10],
        "mode": "DESCRIPTIVE_ONLY_NO_STRATEGY_CHANGES",
    }


def find_similar_cases(
    current_context: dict,
    cases: list[dict],
    strategy_version: str,
    limit: int = 5,
) -> list[dict]:
    """Find prior validated cases with comparable market context, same strategy version."""
    dimensions = (
        ("primary_bias", lambda c: _nested(c, "context", "primary_bias"), 2.0),
        ("regime", lambda c: _nested(c, "context", "regime"), 2.0),
        ("recent_impulse_direction", lambda c: _nested(c, "context", "recent_impulse_direction"), 1.5),
        ("structure_type", lambda c: _nested(c, "context", "structure", "type"), 1.5),
        ("side", lambda c: c.get("side"), 2.0),
    )
    scored = []
    for case in (cases or []):
        if case.get("strategy_version") != strategy_version or case.get("decision_type") != "VALIDATED":
            continue
        outcome = case.get("counterfactual")
        if not isinstance(outcome, dict) or outcome.get("status") not in ("TP", "SL", "NO_ENTRY", "EXPIRED"):
            continue
        points = total = 0.0
        matches = []
        context = case.get("context") or {}
        for name, getter, weight in dimensions:
            current_value = (
                current_context.get("side") if name == "side"
                else _nested(current_context, "structure", "type") if name == "structure_type"
                else current_context.get(name)
            )
            prior_value = getter(case)
            if current_value is None or prior_value is None:
                continue
            total += weight
            if str(current_value) == str(prior_value):
                points += weight
                matches.append(name)
        if total <= 0:
            continue
        similarity = points / total
        scored.append({
            "case_key": case.get("case_key"),
            "side": case.get("side"),
            "similarity": round(similarity, 4),
            "matching_dimensions": matches,
            "counterfactual_status": outcome.get("status"),
            "counterfactual_r": outcome.get("result_r"),
            "timeframe": case.get("timeframe"),
            "created_at": case.get("created_at"),
        })
    return sorted(scored, key=lambda x: (x["similarity"], x.get("created_at") or ""), reverse=True)[:max(1, min(limit, 10))]


def evaluate_shadow_rule_experiments(
    cases: list[dict],
    strategy_version: str,
    *,
    minimum_total: int = 30,
    minimum_train_bucket: int = 10,
    minimum_holdout_bucket: int = 10,
    minimum_improvement_r: float = 0.15,
) -> dict:
    """Compare diagnostic exclusion variants on a chronological holdout only.

    This is an offline research experiment over persisted BiQuote counterfactual
    outcomes. It never changes the active strategy. NO_ENTRY, EXPIRED and
    AMBIGUOUS paths are excluded from TP/SL performance metrics.
    """
    from math import isfinite

    closed = []
    excluded = {"no_entry": 0, "expired": 0, "ambiguous": 0, "unresolved": 0}
    for case in (cases or []):
        if (
            case.get("strategy_version") != strategy_version
            or case.get("decision_type") != "VALIDATED"
        ):
            continue
        outcome = case.get("counterfactual")
        if not isinstance(outcome, dict):
            excluded["unresolved"] += 1
            continue
        status = str(outcome.get("status") or "").upper()
        if status == "NO_ENTRY":
            excluded["no_entry"] += 1
            continue
        if status == "EXPIRED":
            excluded["expired"] += 1
            continue
        if status == "AMBIGUOUS":
            excluded["ambiguous"] += 1
            continue
        if status not in ("TP", "SL"):
            excluded["unresolved"] += 1
            continue
        try:
            result_r = float(outcome.get("result_r"))
        except (TypeError, ValueError):
            excluded["unresolved"] += 1
            continue
        if not isfinite(result_r):
            excluded["unresolved"] += 1
            continue
        closed.append({
            **case,
            "_status": status,
            "_result_r": result_r,
        })

    closed.sort(key=lambda row: str(row.get("created_at") or ""))
    total = len(closed)
    if total < minimum_total:
        return {
            "status": "NEEDS_MORE_DATA",
            "sample_count": total,
            "train_count": 0,
            "holdout_count": 0,
            "excluded": excluded,
            "experiments": [],
            "split_policy": "Chronological 70/30; earlier observations train, later observations hold out.",
            "automatic_strategy_changes": False,
            "candidate_is_not_applied": True,
        }

    split = int(total * 0.70)
    train = closed[:split]
    holdout = closed[split:]
    if len(holdout) < minimum_holdout_bucket:
        return {
            "status": "NEEDS_MORE_DATA",
            "sample_count": total,
            "train_count": len(train),
            "holdout_count": len(holdout),
            "excluded": excluded,
            "experiments": [],
            "split_policy": "Chronological 70/30; earlier observations train, later observations hold out.",
            "automatic_strategy_changes": False,
            "candidate_is_not_applied": True,
        }

    dimensions = (
        ("primary_bias", lambda row: _nested(row, "context", "primary_bias")),
        ("regime", lambda row: _nested(row, "context", "regime")),
        ("recent_impulse_direction", lambda row: _nested(row, "context", "recent_impulse_direction")),
        ("structure_type", lambda row: _nested(row, "context", "structure", "type")),
        ("side", lambda row: row.get("side")),
        ("score_band", lambda row: (
            "6-7" if (_nested(row, "context", "score", default=0) or 0) >= 6
            else "4-5" if (_nested(row, "context", "score", default=0) or 0) >= 4
            else "0-3"
        )),
    )

    def value_for(row, dimension, getter):
        return row.get("side") if dimension == "side" else getter(row)

    def metrics(rows):
        if not rows:
            return {"sample_count": 0, "wins": 0, "losses": 0, "win_rate": None, "average_r": None}
        wins = sum(row["_status"] == "TP" for row in rows)
        rs = [row["_result_r"] for row in rows]
        return {
            "sample_count": len(rows),
            "wins": wins,
            "losses": len(rows) - wins,
            "win_rate": round(wins / len(rows), 4),
            "average_r": round(sum(rs) / len(rs), 4),
        }

    baseline = metrics(holdout)
    experiments = []
    for dimension, getter in dimensions:
        buckets = {}
        for row in train:
            value = value_for(row, dimension, getter)
            if value is not None and str(value) not in ("", "None", "INSUFFICIENT"):
                buckets.setdefault(str(value), []).append(row)
        for value, rows in buckets.items():
            n = len(rows)
            losses = sum(row["_status"] == "SL" for row in rows)
            stop_rate = losses / n if n else 0
            if n < minimum_train_bucket or losses < 6 or stop_rate < 0.60:
                continue
            candidate_holdout = [
                row for row in holdout
                if str(value_for(row, dimension, getter)) != value
            ]
            if len(candidate_holdout) < minimum_holdout_bucket:
                continue
            candidate = metrics(candidate_holdout)
            delta_r = round(candidate["average_r"] - baseline["average_r"], 4)
            delta_win_rate = round(candidate["win_rate"] - baseline["win_rate"], 4)
            promising = delta_r >= minimum_improvement_r and delta_win_rate >= 0.05
            experiments.append({
                "rule": "EXCLUDE_CONTEXT",
                "dimension": dimension,
                "value": value,
                "training_sample": n,
                "training_stop_rate": round(stop_rate, 4),
                "baseline_holdout": baseline,
                "candidate_holdout": candidate,
                "delta_average_r": delta_r,
                "delta_win_rate": delta_win_rate,
                "status": "PROMISING_FOR_LAB" if promising else "NO_HOLDOUT_IMPROVEMENT",
                "not_applied": True,
            })

    experiments.sort(
        key=lambda item: (item["status"] == "PROMISING_FOR_LAB", item["delta_average_r"], item["training_sample"]),
        reverse=True,
    )
    promising = [item for item in experiments if item["status"] == "PROMISING_FOR_LAB"]
    return {
        "status": "READY_FOR_LAB" if promising else "NO_PROMISING_VARIANT",
        "sample_count": total,
        "train_count": len(train),
        "holdout_count": len(holdout),
        "baseline_holdout": baseline,
        "excluded": excluded,
        "experiments": experiments[:10],
        "split_policy": "Chronological 70/30; earlier observations train, later observations hold out.",
        "minimum_improvement_r": minimum_improvement_r,
        "automatic_strategy_changes": False,
        "candidate_is_not_applied": True,
        "interpretation": "Historical holdout research only; not a future guarantee or a live trading rule.",
    }
