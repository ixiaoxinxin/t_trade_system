import unittest

import pandas as pd

from intraday_recovery import recovery_bars, recovery_events


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.bars = pd.DataFrame(
            {"close": [9.99, 10.03, 10.09, 10.02], "low": [9.8, 9.99, 10.03, 10.0], "vwap": [10.0] * 4},
            index=pd.date_range("2026-11-26 09:35", periods=4, freq="5min"),
        )

    def test_v2_rejects_extended_confirmation_then_accepts_retest(self):
        self.assertEqual(recovery_events(self.bars, 1)[0][0], self.bars.index[2])
        self.assertFalse(recovery_events(self.bars.iloc[:3], 2))
        self.assertEqual(recovery_events(self.bars, 2)[0][0], self.bars.index[3])

    def test_retest_below_reclaim_low_is_invalid(self):
        self.bars.loc[self.bars.index[3], "low"] = 9.98
        self.assertFalse(recovery_events(self.bars, 2))

    def test_filters_future_and_incomplete_bars(self):
        minutes = pd.DataFrame({
            "datetime": pd.date_range("2026-11-26 09:31", periods=15, freq="min"),
            "open": 10, "close": 10, "high": 10, "low": 10, "volume": 100,
        })
        end = pd.Timestamp("2026-11-26 09:42")
        self.assertEqual(list(recovery_bars(minutes, end).index.strftime("%H:%M")), ["09:35", "09:40"])
        self.assertTrue(recovery_bars(minutes.drop(index=2), end).empty)
