from learning_engine import build_learning_summary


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
