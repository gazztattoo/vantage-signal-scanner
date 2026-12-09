import unittest
from datetime import datetime, timedelta, timezone

from signal_lifecycle import (
    build_m15_prealert_context,
    encode_m15_prealert_context,
    restore_m15_prealert_context,
    restore_expirable_m15_prealert_context,
    evaluate_m15_confirmation,
    prealert_entry_not_crossed,
    prealert_invalidation_reason,
    same_m15_plan,
    prealert_minimum_lead_elapsed,
)


NOW = datetime.now(timezone.utc)
BASE = {
    "pre_signal": True, "pre_signal_side": "SELL",
    "planned_entry": 3613.0, "planned_stop_loss": 3620.0,
    "planned_take_profit": 3599.0, "atr14": 3.0,
    "candle_time": (NOW - timedelta(minutes=15)).isoformat(),
}
M5 = {"signal": "VENTA", "structure_trigger": "BREAKOUT", "primary_bias": "BEAR", "recent_impulse_direction": "BEAR", "candle_age_minutes": 1, "candle_time": (NOW - timedelta(minutes=5)).isoformat()}
M5_EARLY = {
    "signal": "PRESEÑAL", "pre_signal": True, "pre_signal_side": "SELL",
    "primary_bias": "BEAR", "recent_impulse_direction": "BEAR", "score": 5, "candle_age_minutes": 1, "candle_time": (NOW - timedelta(minutes=5)).isoformat(),
    "structure": {"near_direction": "SELL", "distance_atr": 0.18},
}
M30 = {"primary_bias": "BEAR", "candle_age_minutes": 5}
QUOTE = {"accepted": True, "quote_age_seconds": 5, "bid": 3612.9, "ask": 3613.1}


class M15LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.context = build_m15_prealert_context(BASE)

    def test_prealert_cannot_validate_in_the_same_scan_that_created_it(self):
        created = NOW.isoformat()
        same_scan = (NOW + timedelta(seconds=12)).isoformat()
        next_scan = (NOW + timedelta(minutes=5)).isoformat()
        self.assertFalse(prealert_minimum_lead_elapsed(created, same_scan))
        self.assertTrue(prealert_minimum_lead_elapsed(created, next_scan))

    def test_prealert_lead_gate_fails_closed_when_timestamps_are_missing(self):
        self.assertFalse(prealert_minimum_lead_elapsed(None, NOW.isoformat()))
        self.assertFalse(prealert_minimum_lead_elapsed(NOW.isoformat(), None))

    def test_same_m15_plan_requires_exact_original_levels(self):
        self.assertTrue(same_m15_plan(self.context, dict(self.context)))
        self.assertEqual(self.context["entry_type"], "SELL_STOP")
        changed_entry = {**self.context, "entry": 3608.0}
        changed_stop = {**self.context, "stop_loss": 3621.0}
        changed_target = {**self.context, "take_profit": 3600.0}
        changed_atr = {**self.context, "atr": 3.1}
        changed_side = {**self.context, "side": "BUY"}
        changed_candle = {**self.context, "candle_time": (NOW - timedelta(minutes=10)).isoformat()}
        for changed in (changed_entry, changed_stop, changed_target, changed_atr, changed_side, changed_candle):
            self.assertFalse(same_m15_plan(self.context, changed))

    def test_active_sell_prealert_is_cancelled_by_bullish_m15_impulse(self):
        reason = prealert_invalidation_reason(
            self.context,
            {"primary_bias": "BEAR", "recent_impulse_direction": "BULL"},
        )
        self.assertIsNotNone(reason)
        self.assertIn("impulso reciente", reason)

    def test_active_sell_prealert_is_cancelled_when_m15_bias_turns_bullish(self):
        reason = prealert_invalidation_reason(
            self.context,
            {"primary_bias": "BULL", "recent_impulse_direction": "NEUTRAL"},
        )
        self.assertIsNotNone(reason)
        self.assertIn("sesgo M15", reason)

    def test_active_prealert_survives_when_bias_and_impulse_still_support_it(self):
        self.assertIsNone(prealert_invalidation_reason(
            self.context,
            {"primary_bias": "BEAR", "recent_impulse_direction": "BEAR"},
        ))

    def test_prealert_is_persistable_and_restorable(self):
        fingerprint = encode_m15_prealert_context(self.context)
        restored = restore_m15_prealert_context(
            fingerprint, "PREPARAR_VENTA", now=NOW
        )
        self.assertEqual(restored["entry"], 3613.0)
        self.assertEqual(restored["entry_type"], "SELL_STOP")
        self.assertEqual(restored["stop_loss"], 3620.0)

    def test_prealert_is_blocked_if_sell_trigger_already_crossed(self):
        crossed_quote = {**QUOTE, "bid": 3608.0, "ask": 3608.2}
        self.assertFalse(prealert_entry_not_crossed(self.context, crossed_quote))

    def test_prealert_is_allowed_while_sell_trigger_is_still_ahead(self):
        ahead_quote = {**QUOTE, "bid": 3614.0, "ask": 3614.2}
        self.assertTrue(prealert_entry_not_crossed(self.context, ahead_quote))

    def test_validation_keeps_original_m15_entry(self):
        quote = {**QUOTE, "bid": 3613.1, "ask": 3613.3}
        result = evaluate_m15_confirmation(self.context, M5, M30, quote, now=NOW)
        self.assertTrue(result["valid"])
        self.assertEqual(result["entry"], 3613.0)
        self.assertEqual(result["entry_type"], "SELL_STOP")

    def test_m5_candle_must_close_at_or_after_m15_close(self):
        ahead_quote = {**QUOTE, "bid": 3614.0, "ask": 3614.2}
        stale_m5 = {
            **M5,
            "candle_time": (NOW - timedelta(minutes=10)).isoformat(),
        }
        result = evaluate_m15_confirmation(
            self.context, stale_m5, M30, ahead_quote, now=NOW
        )
        self.assertFalse(result["valid"])
        self.assertIn("anterior al cierre de M15", result["reason"])

    def test_m5_timestamp_is_required_for_temporal_confirmation(self):
        ahead_quote = {**QUOTE, "bid": 3614.0, "ask": 3614.2}
        missing_time = {key: value for key, value in M5.items() if key != "candle_time"}
        result = evaluate_m15_confirmation(
            self.context, missing_time, M30, ahead_quote, now=NOW
        )
        self.assertFalse(result["valid"])
        self.assertIn("hora de cierre", result["reason"])

    def test_neutral_m5_bias_cannot_validate(self):
        quote = {**QUOTE, "bid": 3613.1, "ask": 3613.3}
        result = evaluate_m15_confirmation(self.context, {**M5, "primary_bias": "NEUTRAL"}, M30, quote, now=NOW)
        self.assertFalse(result["valid"])
        self.assertIn("no confirma", result["reason"])

    def test_opposing_recent_m5_impulse_blocks_sell_validation(self):
        quote = {**QUOTE, "bid": 3613.1, "ask": 3613.3}
        result = evaluate_m15_confirmation(self.context, {**M5, "recent_impulse_direction": "BULL"}, M30, quote, now=NOW)
        self.assertFalse(result["valid"])
        self.assertIn("impulso reciente", result["reason"])

    def test_early_m5_structure_can_validate_before_entry_crosses(self):
        quote = {**QUOTE, "bid": 3613.1, "ask": 3613.3}
        result = evaluate_m15_confirmation(self.context, M5_EARLY, M30, quote, now=NOW)
        self.assertTrue(result["valid"])
        self.assertEqual(result["entry"], 3613.0)

    def test_early_m5_structure_requires_strong_confluence(self):
        weak = {**M5_EARLY, "score": 3}
        quote = {**QUOTE, "bid": 3613.1, "ask": 3613.3}
        result = evaluate_m15_confirmation(self.context, weak, M30, quote, now=NOW)
        self.assertFalse(result["valid"])

    def test_late_sell_at_3608_is_rejected_instead_of_repriced(self):
        quote = {**QUOTE, "bid": 3608.0, "ask": 3608.2}
        result = evaluate_m15_confirmation(self.context, M5, M30, quote, now=NOW)
        self.assertFalse(result["valid"])
        self.assertIn("cruzó", result["reason"])

    def test_price_that_has_crossed_even_slightly_is_rejected(self):
        crossed_quote = {**QUOTE, "bid": 3612.9, "ask": 3613.1}
        result = evaluate_m15_confirmation(self.context, M5, M30, crossed_quote, now=NOW)
        self.assertFalse(result["valid"])
        self.assertIn("cruzó", result["reason"])

    def test_m5_can_validate_early_while_original_entry_is_still_ahead(self):
        far_quote = {**QUOTE, "bid": 3615.0, "ask": 3615.2}
        result = evaluate_m15_confirmation(self.context, M5, M30, far_quote, now=NOW)
        self.assertTrue(result["valid"])
        self.assertEqual(result["entry"], 3613.0)
        self.assertIn("original", result["reason"])

    def test_early_m5_structure_uses_same_075_atr_prealert_window(self):
        near_limit = {**M5_EARLY, "structure": {"near_direction": "SELL", "distance_atr": 0.70}}
        ahead_quote = {**QUOTE, "bid": 3614.0, "ask": 3614.2}
        accepted = evaluate_m15_confirmation(self.context, near_limit, M30, ahead_quote, now=NOW)
        self.assertTrue(accepted["valid"])
        outside_limit = {**M5_EARLY, "structure": {"near_direction": "SELL", "distance_atr": 0.80}}
        rejected = evaluate_m15_confirmation(self.context, outside_limit, M30, ahead_quote, now=NOW)
        self.assertFalse(rejected["valid"])
        self.assertIn("0,75 ATR", rejected["reason"])

    def test_opposing_m30_is_context_only_and_does_not_block_m5(self):
        ahead_quote = {**QUOTE, "bid": 3613.1, "ask": 3613.3}
        result = evaluate_m15_confirmation(
            self.context, M5, {**M30, "primary_bias": "BULL"}, ahead_quote, now=NOW
        )
        self.assertTrue(result["valid"])
        self.assertEqual(result["m30_context_bias"], "BULL")
        self.assertIn("no como veto", result["m30_context_warning"])

    def test_missing_or_stale_m30_does_not_block_valid_m5(self):
        ahead_quote = {**QUOTE, "bid": 3613.1, "ask": 3613.3}
        missing = evaluate_m15_confirmation(
            self.context, M5, None, ahead_quote, now=NOW
        )
        stale = evaluate_m15_confirmation(
            self.context, M5, {**M30, "candle_age_minutes": 40}, ahead_quote, now=NOW
        )
        self.assertTrue(missing["valid"])
        self.assertTrue(stale["valid"])
        self.assertIn("no bloquea", missing["m30_context_warning"])
        self.assertIn("no bloquea", stale["m30_context_warning"])

    def test_m5_wrong_side_blocks_confirmation(self):
        result = evaluate_m15_confirmation(
            self.context, {**M5, "signal": "COMPRA"}, M30, QUOTE, now=NOW
        )
        self.assertFalse(result["valid"])

    def test_prealert_expires_after_ten_minutes_from_m15_close(self):
        plan = {**self.context, "candle_time": (NOW - timedelta(minutes=25)).isoformat()}
        fingerprint = encode_m15_prealert_context(plan)
        restored_at_limit = restore_m15_prealert_context(
            fingerprint, "PREPARAR_VENTA", now=NOW, max_age_minutes=10
        )
        self.assertIsNotNone(restored_at_limit)
        plan_after_limit = {**plan, "candle_time": (NOW - timedelta(minutes=26)).isoformat()}
        expired = encode_m15_prealert_context(plan_after_limit)
        self.assertIsNone(restore_m15_prealert_context(
            expired, "PREPARAR_VENTA", now=NOW, max_age_minutes=10
        ))

    def test_validation_rejects_m15_context_older_than_ten_minutes(self):
        stale = {
            **self.context,
            "candle_time": (NOW - timedelta(minutes=26)).isoformat(),
        }
        ahead_quote = {**QUOTE, "bid": 3614.0, "ask": 3614.2}
        result = evaluate_m15_confirmation(stale, M5, M30, ahead_quote, now=NOW)
        self.assertFalse(result["valid"])
        self.assertIn("10 minutos", result["reason"])

    def test_validation_accepts_m15_context_at_ten_minute_limit(self):
        at_limit = {
            **self.context,
            "candle_time": (NOW - timedelta(minutes=25)).isoformat(),
        }
        ahead_quote = {**QUOTE, "bid": 3614.0, "ask": 3614.2}
        result = evaluate_m15_confirmation(at_limit, M5, M30, ahead_quote, now=NOW)
        self.assertTrue(result["valid"])

    def test_prealert_context_expires_after_ten_minutes_from_close(self):
        plan = {**BASE, "candle_time": (NOW - timedelta(minutes=26)).isoformat()}
        self.assertIsNone(build_m15_prealert_context(plan))

    def test_expired_prealert_is_rejected(self):
        stale = {
            **self.context,
            "candle_time": (NOW - timedelta(minutes=36)).isoformat(),
        }
        result = evaluate_m15_confirmation(stale, M5, M30, QUOTE, now=NOW)
        self.assertFalse(result["valid"])

    def test_buy_confirmation_uses_same_m15_level_from_below(self):
        buy_plan = {
            "side": "BUY", "entry": 3613.0, "stop_loss": 3606.0,
            "take_profit": 3627.0, "atr": 3.0,
            "candle_time": (NOW - timedelta(minutes=15)).isoformat(),
        }
        buy_m5 = {
            "signal": "PRESEÑAL", "pre_signal": True, "pre_signal_side": "BUY",
            "primary_bias": "BULL", "recent_impulse_direction": "BULL", "score": 5, "candle_age_minutes": 1,
            "candle_time": (NOW - timedelta(minutes=5)).isoformat(),
            "structure": {"near_direction": "BUY", "distance_atr": 0.18},
        }
        buy_m30 = {"primary_bias": "BULL", "candle_age_minutes": 5}
        quote = {"accepted": True, "quote_age_seconds": 5, "bid": 3612.7, "ask": 3612.9}
        result = evaluate_m15_confirmation(buy_plan, buy_m5, buy_m30, quote, now=NOW)
        self.assertTrue(result["valid"])
        self.assertEqual(result["entry"], 3613.0)
        self.assertEqual(result["entry_type"], "BUY_STOP")

    def test_buy_price_already_above_entry_is_rejected(self):
        buy_plan = {
            "side": "BUY", "entry": 3613.0, "stop_loss": 3606.0,
            "take_profit": 3627.0, "atr": 3.0,
            "candle_time": (NOW - timedelta(minutes=15)).isoformat(),
        }
        buy_m5 = {
            "signal": "PRESEÑAL", "pre_signal": True, "pre_signal_side": "BUY",
            "primary_bias": "BULL", "score": 5, "candle_age_minutes": 1,
            "candle_time": (NOW - timedelta(minutes=5)).isoformat(),
            "structure": {"near_direction": "BUY", "distance_atr": 0.18},
        }
        buy_m30 = {"primary_bias": "BULL", "candle_age_minutes": 5}
        quote = {"accepted": True, "quote_age_seconds": 5, "bid": 3613.1, "ask": 3613.3}
        result = evaluate_m15_confirmation(buy_plan, buy_m5, buy_m30, quote, now=NOW)
        self.assertFalse(result["valid"])
        self.assertIn("cruzó", result["reason"])

    def test_stale_reference_quote_blocks_validation(self):
        stale_quote = {**QUOTE, "bid": 3613.1, "ask": 3613.3, "quote_age_seconds": 90}
        result = evaluate_m15_confirmation(self.context, M5, M30, stale_quote, now=NOW)
        self.assertFalse(result["valid"])
        self.assertIn("antigua", result["reason"])

    def test_stale_m30_context_is_context_only_and_does_not_block_validation(self):
        stale_context = {**M30, "candle_age_minutes": 40}
        result = evaluate_m15_confirmation(
            self.context, M5, stale_context,
            {**QUOTE, "bid": 3613.1, "ask": 3613.3}, now=NOW
        )
        self.assertTrue(result["valid"])
        self.assertNotIn("desactualizado", result["reason"])

    def test_invalid_stop_target_order_is_rejected(self):
        invalid = {**BASE, "planned_stop_loss": 3590.0, "planned_take_profit": 3620.0}
        self.assertIsNone(build_m15_prealert_context(invalid))

    def test_expiry_restore_only_allows_matching_prealert_within_grace_window(self):
        fingerprint = encode_m15_prealert_context(self.context)
        at_expiry = restore_expirable_m15_prealert_context(
            fingerprint, "PREPARAR_VENTA", now=NOW + timedelta(minutes=10),
        )
        self.assertIsNotNone(at_expiry)
        self.assertEqual(at_expiry["candle_time"], self.context["candle_time"])
        stale = restore_expirable_m15_prealert_context(
            fingerprint, "PREPARAR_VENTA", now=NOW + timedelta(minutes=31),
        )
        self.assertIsNone(stale)

    def test_expiry_restore_rejects_non_prealert_or_wrong_side(self):
        fingerprint = encode_m15_prealert_context(self.context)
        self.assertIsNone(restore_expirable_m15_prealert_context(
            fingerprint, "PREALERTA_EXPIRADA", now=NOW + timedelta(minutes=10),
        ))
        self.assertIsNone(restore_expirable_m15_prealert_context(
            fingerprint, "PREPARAR_COMPRA", now=NOW + timedelta(minutes=10),
        ))


if __name__ == "__main__":
    unittest.main()
