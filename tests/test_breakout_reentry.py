import unittest

import pandas as pd

from breakout_reentry import breakout_factor, restoration_zone


class BreakoutReentryTests(unittest.TestCase):
    def setUp(self):
        stamps = pd.date_range("2026-11-27 09:31", periods=45, freq="min")
        self.minutes = pd.DataFrame({"datetime": stamps, "high": 20.00, "low": 19.80,
                                     "close": 19.95, "volume": 100})
        self.minutes.loc[30:34, ["high", "low", "close", "volume"]] = [20.14, 19.97, 20.12, 200]
        self.minutes.loc[35:, ["high", "low", "close"]] = [20.13, 20.01, 20.04]

    def evaluate(self, minute, price=20.04):
        return breakout_factor(self.minutes, pd.Timestamp(f"2026-11-27 {minute}"), price)

    def test_pending_then_confirmed_with_capped_zone(self):
        self.assertNotIn("突破确认时间", self.evaluate("10:05", 20.12))
        confirmed = self.evaluate("10:10")
        self.assertEqual(confirmed["恢复底仓区间"], "20.00-20.07")
        self.assertEqual(confirmed["突破确认时间"], "2026-11-27 10:10:00")
        now = pd.Timestamp("2026-11-27 10:10:10")
        self.assertIsNotNone(restoration_zone(confirmed, "10:04:00", now, now, 20.05))
        self.assertIsNone(restoration_zone(confirmed, "10:10:01", now, now, 20.05))
        self.assertIsNone(restoration_zone(confirmed, "10:04:00", now, now, 19.99))
        later = now + pd.Timedelta(minutes=10)
        self.assertIsNone(restoration_zone(confirmed, "10:04:00", later, later, 20.05))

    def test_fake_break_stale_or_partial_data_cannot_confirm(self):
        self.assertFalse(self.evaluate("10:18"))
        self.minutes.loc[38, "low"] = 19.94
        self.assertNotIn("突破确认时间", self.evaluate("10:10"))
        self.minutes = self.minutes.drop(index=38)
        self.assertNotIn("突破确认时间", self.evaluate("10:10"))
