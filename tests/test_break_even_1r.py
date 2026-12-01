import unittest

from app import _evaluate_break_even_1r, _evaluate_adverse_trade_risk


class BreakEvenOneRTests(unittest.TestCase):
    def test_buy_triggers_when_bid_reaches_entry_plus_initial_risk(self):
        result = _evaluate_break_even_1r("COMPRA", 100, 90, 110, 110.2)
        self.assertTrue(result["eligible"])
        self.assertTrue(result["reached"])
        self.assertEqual(result["trigger_price"], 110)
        self.assertEqual(result["reference_price"], 110)

    def test_buy_does_not_trigger_before_one_r(self):
        result = _evaluate_break_even_1r("COMPRA", 100, 90, 109.99, 110.1)
        self.assertTrue(result["eligible"])
        self.assertFalse(result["reached"])

    def test_sell_triggers_when_ask_reaches_entry_minus_initial_risk(self):
        result = _evaluate_break_even_1r("VENTA", 100, 110, 89.8, 90)
        self.assertTrue(result["eligible"])
        self.assertTrue(result["reached"])
        self.assertEqual(result["trigger_price"], 90)
        self.assertEqual(result["reference_price"], 90)

    def test_sell_does_not_trigger_before_one_r(self):
        result = _evaluate_break_even_1r("VENTA", 100, 110, 89.7, 90.01)
        self.assertTrue(result["eligible"])
        self.assertFalse(result["reached"])

    def test_rejects_stop_on_wrong_side(self):
        buy = _evaluate_break_even_1r("COMPRA", 100, 101, 110, 110.1)
        sell = _evaluate_break_even_1r("VENTA", 100, 99, 90, 90.1)
        self.assertFalse(buy["eligible"])
        self.assertFalse(sell["eligible"])

    def test_rejects_invalid_quote(self):
        result = _evaluate_break_even_1r("COMPRA", 100, 90, 110.2, 110.1)
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"], "invalid_quote")


    def test_sell_adverse_warning_uses_ask_and_initial_risk(self):
        result = _evaluate_adverse_trade_risk("VENTA", 100, 101, 100.20, 100.25)
        self.assertTrue(result["eligible"])
        self.assertTrue(result["early_warning"])
        self.assertFalse(result["sl_proximity"])
        self.assertAlmostEqual(result["adverse_r"], 0.25)

    def test_sell_sl_proximity_and_crossing_thresholds(self):
        near = _evaluate_adverse_trade_risk("VENTA", 100, 101, 100.70, 100.75)
        crossed = _evaluate_adverse_trade_risk("VENTA", 100, 101, 100.99, 101.00)
        self.assertTrue(near["sl_proximity"])
        self.assertFalse(near["reference_crossed_stop"])
        self.assertTrue(crossed["reference_crossed_stop"])

    def test_buy_adverse_warning_uses_bid_and_initial_risk(self):
        result = _evaluate_adverse_trade_risk("COMPRA", 100, 99, 99.75, 99.80)
        self.assertTrue(result["early_warning"])
        self.assertAlmostEqual(result["adverse_r"], 0.25)

    def test_adverse_monitor_rejects_invalid_quote(self):
        result = _evaluate_adverse_trade_risk("VENTA", 100, 101, 100.5, 100.4)
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"], "invalid_quote")


if __name__ == "__main__":
    unittest.main()
