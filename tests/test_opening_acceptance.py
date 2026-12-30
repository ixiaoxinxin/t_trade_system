import unittest

import pandas as pd

from opening_acceptance import (OPENING_CAUTION, OPENING_CONFIRMED, opening_acceptance,
                                opening_failed_retest, opening_sell_watch)


class OpeningAcceptanceTests(unittest.TestCase):
    def test_december_7_rebound_has_early_band_and_failed_retest(self):
        bars = pd.DataFrame([
            (25.89, 25.52, 25.84), (26.36, 25.64, 26.16), (26.43, 26.24, 26.38),
            (26.44, 26.30, 26.38), (26.72, 26.35, 26.71), (26.77, 26.56, 26.76),
            (26.75, 26.49, 26.52), (26.64, 26.46, 26.53), (26.66, 26.45, 26.61),
            (26.79, 26.60, 26.68),
        ], columns=["high", "low", "close"])
        bars["datetime"] = pd.date_range("2026-12-07 09:31", periods=len(bars), freq="min")
        at = lambda hm: pd.Timestamp(f"2026-12-07 {hm}")
        self.assertEqual(opening_sell_watch(bars, at("09:34"), 26.45)["早盘卖出观察区"], "26.66-26.78")
        self.assertFalse(opening_sell_watch(bars, at("09:32"), 26.45))
        self.assertFalse(opening_failed_retest(bars, at("09:36"), 26.76))
        self.assertEqual(opening_failed_retest(bars, at("09:40"), 26.68)["开盘前高参考"], 26.77)
        self.assertFalse(opening_failed_retest(bars, at("09:40"), 26.79))

    def setUp(self):
        self.rows = pd.DataFrame([
            (29.20, 28.42, 28.92, 532400), (29.07, 28.72, 28.99, 237100),
            (29.30, 28.95, 29.24, 593700), (29.32, 29.13, 29.29, 465100),
            (29.50, 29.28, 29.49, 337800), (29.50, 29.06, 29.23, 323400),
            (29.32, 29.14, 29.30, 252800), (29.37, 29.24, 29.34, 150900),
            (29.60, 29.33, 29.50, 547500), (29.50, 29.31, 29.38, 116400),
            (29.56, 29.37, 29.51, 295500), (29.51, 29.44, 29.45, 109100),
        ], columns=["high", "low", "close", "volume"])
        self.rows["datetime"] = pd.date_range("2026-12-04 09:31", periods=len(self.rows), freq="min")

    def evaluate(self, minute, quote):
        return opening_acceptance(self.rows, pd.Timestamp(f"2026-12-04 {minute}"), quote, 29.23)

    def test_case_warns_at_0938_but_does_not_confirm_false_break(self):
        self.assertEqual(self.evaluate("09:37", 29.30), {})
        self.assertEqual(self.evaluate("09:38", 29.34)["开盘承接状态"], OPENING_CAUTION)
        self.assertEqual(self.evaluate("09:39", 29.50)["开盘承接状态"], OPENING_CAUTION)
        self.assertEqual(self.evaluate("09:42", 29.45)["开盘承接状态"], OPENING_CAUTION)

    def test_two_closes_confirm_and_live_price_or_missing_bars_invalidate(self):
        self.rows.loc[[8, 9], "close"] = [29.55, 29.52]
        self.rows.loc[9, "high"] = 29.55
        self.assertEqual(self.evaluate("09:40", 29.52)["开盘承接状态"], OPENING_CONFIRMED)
        self.assertEqual(self.evaluate("09:40", 29.10), {})
        self.assertEqual(self.evaluate("09:51", 29.55), {})
        self.rows = self.rows.drop(index=6)
        self.assertEqual(self.evaluate("09:40", 29.52), {})
