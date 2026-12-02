import unittest
from datetime import datetime, timezone, timedelta

from gedeon_capabilities import (
    Candle, EconomicEvent, SignalRecord, market_intelligence,
    economic_intelligence, statistical_memory, decision_intelligence,
    explain_decision,
)


class GedeonCapabilitiesTests(unittest.TestCase):
    def test_market_intelligence_reports_all_five_timeframes_and_missing_data(self):
        result = market_intelligence({})
        self.assertEqual(set(result["timeframes"]), {"H4", "H1", "M30", "M15", "M5"})
        self.assertEqual(result["agreement"], "INSUFFICIENT_DATA")
        self.assertFalse(result["is_execution_gate"])

    def test_market_intelligence_does_not_use_future_or_unsorted_bars(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        bars = [Candle(now, 1, 2, 0.5, 1.5), Candle(now + timedelta(minutes=1), 1.5, 2, 1, 1.8)]
        with self.assertRaises(ValueError):
            market_intelligence({"M5": list(reversed(bars))})

    def test_unverified_news_is_ignored_and_news_never_blocks(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        events = [EconomicEvent("CPI", "USD", "HIGH", now, verified=False)]
        result = economic_intelligence(events, now)
        self.assertEqual(result["status"], "NO_VERIFIED_EVENT")
        self.assertFalse(result["blocks_signal"])

    def test_verified_news_is_context_only(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        events = [EconomicEvent("CPI", "USD", "HIGH", now, verified=True)]
        result = economic_intelligence(events, now)
        self.assertEqual(len(result["verified_high_impact_events"]), 1)
        self.assertFalse(result["blocks_signal"])

    def test_memory_tracks_signals_even_when_user_did_not_execute(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        records = [
            SignalRecord("a", "M15", "BUY", now, 100, 99, 102, "BULL", "TP", False),
            SignalRecord("b", "M15", "BUY", now, 100, 99, 102, "BULL", "SL", True),
        ]
        result = statistical_memory(records, minimum_sample=2)
        group = result["groups"][0]
        self.assertEqual(result["resolved_signals"], 2)
        self.assertEqual(group["not_executed_by_user"], 1)
        self.assertEqual(group["executed_by_user"], 1)
        self.assertEqual(group["evidence"], "MINIMUM_SAMPLE_REACHED")

    def test_decision_never_chases_crossed_entry_and_news_is_context(self):
        result = decision_intelligence("PREALERT", False, False, True, 2.0, {
            "verified_high_impact_events": [{"title": "CPI"}]
        })
        self.assertEqual(result["verdict"], "CANCELLED")
        self.assertFalse(result["automatic_execution"])
        self.assertFalse(result["news_blocks_signal"])

    def test_wait_state_does_not_mislabel_an_absent_signal_as_cancelled(self):
        result = decision_intelligence("WAIT", False, False, True, None)
        self.assertEqual(result["verdict"], "WAIT")
        self.assertFalse(result["automatic_execution"])

    def test_interactive_explanation_uses_decision_evidence(self):
        explanation = explain_decision({"verdict": "PREALERT", "reasons": ["Falta confirmación M5."]})
        self.assertIn("PREALERT", explanation)
        self.assertIn("confirmación M5", explanation)


if __name__ == "__main__":
    unittest.main()
