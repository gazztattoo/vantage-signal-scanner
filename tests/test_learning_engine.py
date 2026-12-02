from datetime import datetime, timedelta, timezone

from learning_engine import build_learning_summary, evaluate_counterfactual_path


def test_learning_summary_excludes_unverified_outcomes():
    cases = [
        {"decision_type": "PREALERT", "outcome_status": "WIN", "outcome_r": 2,
         "outcome_source": "CANDLE_ESTIMATE", "context": {"regime": "TREND"}},
        {"decision_type": "OBSERVATION", "outcome_status": "PENDING", "context": {}},
    ]
    report = build_learning_summary(cases)
    assert report["cases_studied"] == 2
    assert report["resolved_verified"] == 0
    assert report["win_rate"] is None
    assert report["patterns"] == []
    assert report["automatic_strategy_changes"] is False


def test_learning_summary_discovers_only_repeated_evidence():
    cases = []
    for index in range(20):
        cases.append({
            "decision_type": "VALIDATED",
            "outcome_status": "WIN" if index < 15 else "LOSS",
            "outcome_r": 2 if index < 15 else -1,
            "outcome_source": "USER_CONFIRMED",
            "context": {"regime": "TREND", "score": 6},
        })
    report = build_learning_summary(cases)
    assert report["resolved_verified"] == 20
    assert report["wins"] == 15
    assert report["losses"] == 5
    assert report["patterns"]
    assert all(item["sample_count"] >= 20 for item in report["patterns"])
    assert report["automatic_strategy_changes"] is False


def test_learning_summary_keeps_legacy_results_out_of_current_version():
    cases = [
        {"strategy_version": "legacy-unversioned", "decision_type": "VALIDATED",
         "outcome_status": "LOSS", "outcome_r": -1, "outcome_source": "USER_CONFIRMED",
         "context": {"regime": "TREND"}},
        {"strategy_version": "current-v2", "decision_type": "OBSERVATION",
         "outcome_status": "PENDING", "context": {"regime": "TREND"}},
    ]
    report = build_learning_summary(cases, strategy_version="current-v2")
    assert report["cases_studied"] == 1
    assert report["resolved_verified"] == 0
    assert report["legacy_cases_studied"] == 1
    assert report["legacy_verified_outcomes"] == 1
    assert report["legacy_verified_losses"] == 1


def _bars(rows):
    start = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    return [
        {"time": start + timedelta(minutes=15 * i), "high": high, "low": low, "close": close}
        for i, (high, low, close) in enumerate(rows)
    ]


def test_learning_summary_reports_pre_entry_observations_separately():
    cases = [{
        "strategy_version": "current-v1",
        "decision_type": "VALIDATED",
        "counterfactual": {
            "status": "WATCHING_NO_ENTRY",
            "entry_triggered": False,
            "pre_entry_max_adverse_r": 0.62,
            "is_trade_pnl": False,
        },
        "context": {"regime": "TREND"},
    }]
    report = build_learning_summary(cases, strategy_version="current-v1")
    assert report["counterfactual"]["evaluated"] == 0
    assert report["counterfactual"]["pre_entry_observations"] == 1
    assert report["counterfactual"]["pre_entry_adverse_at_least_half_r"] == 1
    assert report["counterfactual"]["pre_entry_is_not_trade_pnl"] is True


def test_counterfactual_signal_is_no_entry_if_original_stop_entry_never_triggers():
    candles = _bars([(99, 97, 98)] * 24)
    result = evaluate_counterfactual_path(
        "COMPRA", 100, 95, 110, candles, candles[0]["time"], 24
    )
    assert result["status"] == "NO_ENTRY"
    assert result["entry_triggered"] is False
    assert result["result_r"] is None


def test_pre_entry_excursion_is_recorded_without_calling_it_a_trade_loss():
    candles = _bars([
        (99, 97, 98),
        (98, 96, 97),
        (99, 95, 96),
    ])
    result = measure_pre_entry_excursion(
        "COMPRA", 100, 95, candles, candles[0]["time"]
    )
    assert result["status"] == "WATCHING_NO_ENTRY"
    assert result["entry_triggered"] is False
    assert result["pre_entry_max_adverse_distance"] == 5
    assert result["pre_entry_max_adverse_r"] == 1
    assert result["is_trade_pnl"] is False
    assert result["is_stop_out"] is False


def test_pre_entry_excursion_stops_when_original_entry_is_touched():
    candles = _bars([
        (99, 97, 98),
        (101, 98, 100),
    ])
    result = measure_pre_entry_excursion(
        "COMPRA", 100, 95, candles, candles[0]["time"]
    )
    assert result is None


def test_counterfactual_requires_entry_before_target_or_stop():
    candles = _bars([
        (101, 99, 100),  # entry touched, neither TP nor SL
        (111, 100, 109),  # target reached on a later candle
    ])
    result = evaluate_counterfactual_path(
        "COMPRA", 100, 95, 110, candles, candles[0]["time"], 24
    )
    assert result["status"] == "TP"
    assert result["entry_triggered"] is True
    assert result["candles_observed"] == 2


def test_counterfactual_marks_entry_and_exit_same_ohlc_candle_ambiguous():
    candles = _bars([(111, 94, 105)])
    result = evaluate_counterfactual_path(
        "COMPRA", 100, 95, 110, candles, candles[0]["time"], 24
    )
    assert result["status"] == "AMBIGUOUS"
    assert result["result_r"] is None


def test_counterfactual_sell_stop_uses_downward_entry_trigger():
    candles = _bars([
        (102, 101, 101.5),  # sell stop at 100 not reached
        (100, 98, 99),      # entry reached
        (101, 89, 90),      # target at 90 reached later
    ])
    result = evaluate_counterfactual_path(
        "VENTA", 100, 105, 90, candles, candles[0]["time"], 24
    )
    assert result["status"] == "TP"
    assert result["entry_triggered"] is True


def test_learning_summary_separates_counterfactual_results_from_manual_results():
    cases = [{
        "strategy_version": "current-v1",
        "decision_type": "VALIDATED",
        "outcome_status": "PENDING",
        "counterfactual": {
            "status": "TP", "entry_triggered": True, "result_r": 2,
        },
        "context": {"regime": "TREND"},
    }, {
        "strategy_version": "current-v1",
        "decision_type": "VALIDATED",
        "outcome_status": "PENDING",
        "counterfactual": {
            "status": "NO_ENTRY", "entry_triggered": False, "result_r": None,
        },
        "context": {"regime": "TREND"},
    }]
    report = build_learning_summary(cases, strategy_version="current-v1")
    assert report["resolved_verified"] == 0
    assert report["counterfactual"]["evaluated"] == 2
    assert report["counterfactual"]["entry_triggered"] == 1
    assert report["counterfactual"]["wins"] == 1
    assert report["counterfactual"]["no_entry"] == 1



def test_error_diagnostics_only_flags_repeated_weaknesses_with_minimum_evidence():
    from learning_engine import build_error_diagnostics

    cases = []
    for index in range(5):
        cases.append({
            "side": "SELL",
            "context": {"regime": "RANGE", "primary_bias": "BEARISH"},
            "counterfactual": {
                "status": "SL" if index < 4 else "TP",
                "result_r": -1 if index < 4 else 2,
            },
        })
    cases.append({
        "side": "BUY", "context": {"regime": "TREND"},
        "counterfactual": {"status": "NO_ENTRY", "result_r": None},
    })
    report = build_error_diagnostics(cases)
    assert report["evaluated_closed_signals"] == 5
    assert report["no_entry_is_not_a_loss"] == 1
    assert report["recurring_weaknesses"]
    assert all(item["sample_count"] >= 5 for item in report["recurring_weaknesses"])
    assert all(item["stop_out_rate"] >= 0.60 for item in report["recurring_weaknesses"])


def test_similar_case_memory_isolated_by_strategy_version_and_uses_context():
    from learning_engine import find_similar_cases

    cases = [{
        "case_key": "same-version",
        "strategy_version": "gss-test-v1",
        "decision_type": "VALIDATED",
        "side": "SELL",
        "timeframe": "15min",
        "context": {
            "primary_bias": "BEARISH",
            "regime": "TREND",
            "recent_impulse_direction": "BEARISH",
            "structure": {"type": "BOS"},
        },
        "counterfactual": {"status": "SL", "result_r": -1},
    }, {
        "case_key": "legacy",
        "strategy_version": "legacy-unversioned",
        "decision_type": "VALIDATED",
        "side": "SELL",
        "context": {"primary_bias": "BEARISH"},
        "counterfactual": {"status": "TP", "result_r": 2},
    }]
    found = find_similar_cases({
        "side": "SELL",
        "primary_bias": "BEARISH",
        "regime": "TREND",
        "recent_impulse_direction": "BEARISH",
        "structure": {"type": "BOS"},
    }, cases, "gss-test-v1")
    assert len(found) == 1
    assert found[0]["case_key"] == "same-version"
    assert found[0]["similarity"] == 1.0
    assert found[0]["counterfactual_status"] == "SL"


def _shadow_cases():
    from datetime import datetime, timedelta, timezone

    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = []
    # Earlier 70%: RANGE is a repeated weak context; TREND is mixed.
    for index in range(20):
        rows.append(("RANGE", "SL", -1.0))
    for index in range(36):
        rows.append(("TREND", "TP" if index < 18 else "SL", 2.0 if index < 18 else -1.0))
    # Later 30% holdout: removing RANGE improves the held-out results.
    for index in range(12):
        rows.append(("RANGE", "SL", -1.0))
    for index in range(12):
        rows.append(("TREND", "TP", 2.0))
    cases = []
    for index, (regime, status, result_r) in enumerate(rows):
        cases.append({
            "case_key": f"case-{index}",
            "strategy_version": "gss-test-v1",
            "decision_type": "VALIDATED",
            "side": "SELL",
            "created_at": (start + timedelta(minutes=index)).isoformat(),
            "context": {"regime": regime},
            "counterfactual": {"status": status, "result_r": result_r, "entry_triggered": True},
        })
    return cases


def test_shadow_rule_experiment_uses_chronological_holdout_and_never_applies_rule():
    from learning_engine import evaluate_shadow_rule_experiments

    report = evaluate_shadow_rule_experiments(_shadow_cases(), "gss-test-v1")
    assert report["status"] == "READY_FOR_LAB"
    assert report["train_count"] == 56
    assert report["holdout_count"] == 24
    assert report["automatic_strategy_changes"] is False
    assert report["candidate_is_not_applied"] is True
    best = report["experiments"][0]
    assert best["dimension"] == "regime"
    assert best["value"] == "RANGE"
    assert best["status"] == "PROMISING_FOR_LAB"
    assert best["candidate_holdout"]["sample_count"] == 12
    assert best["delta_average_r"] >= 0.15


def test_shadow_rule_experiment_excludes_no_entry_from_loss_metrics():
    from learning_engine import evaluate_shadow_rule_experiments

    cases = _shadow_cases()[:10]
    cases += [{
        "strategy_version": "gss-test-v1",
        "decision_type": "VALIDATED",
        "created_at": "2026-01-02T00:00:00+00:00",
        "side": "BUY",
        "context": {"regime": "RANGE"},
        "counterfactual": {"status": "NO_ENTRY", "entry_triggered": False, "result_r": None},
    }]
    report = evaluate_shadow_rule_experiments(cases, "gss-test-v1")
    assert report["sample_count"] == 10
    assert report["status"] == "NEEDS_MORE_DATA"
    assert report["excluded"]["no_entry"] == 1
    assert report["automatic_strategy_changes"] is False


def test_shadow_rule_experiment_does_not_promote_a_single_loss():
    from learning_engine import evaluate_shadow_rule_experiments

    from datetime import datetime, timedelta, timezone
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cases = []
    for index in range(40):
        status = "SL" if index == 0 else "TP"
        cases.append({
            "strategy_version": "gss-test-v1",
            "decision_type": "VALIDATED",
            "created_at": (start + timedelta(minutes=index)).isoformat(),
            "side": "SELL",
            "context": {"regime": "RANGE" if index == 0 else "TREND"},
            "counterfactual": {"status": status, "result_r": -1 if status == "SL" else 2},
        })
    report = evaluate_shadow_rule_experiments(cases, "gss-test-v1")
    assert report["status"] == "NO_PROMISING_VARIANT"
    assert all(item["status"] != "PROMISING_FOR_LAB" for item in report["experiments"])
    assert report["automatic_strategy_changes"] is False
