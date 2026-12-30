import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from weak_stock import low_rebound_watch, rebuy_net, sell_legs, set_sell_leg, weak_observations


def tianqi_rebound_minutes():
    bars = pd.DataFrame([
        (30.25, 30.20, 30.22, 99800), (30.23, 30.16, 30.18, 168300),
        (30.19, 30.13, 30.14, 111200), (30.13, 30.09, 30.11, 267900),
        (30.11, 30.05, 30.07, 382924), (30.11, 30.02, 30.11, 277714),
        (30.11, 30.05, 30.05, 157499), (30.07, 30.03, 30.04, 126901),
        (30.06, 30.03, 30.06, 315074), (30.07, 29.96, 29.97, 1122800),
        (29.99, 29.94, 29.96, 235326), (29.96, 29.81, 29.81, 497000),
        (29.90, 29.80, 29.89, 459600), (29.95, 29.88, 29.95, 140000),
        (30.04, 29.93, 29.99, 227900), (30.00, 29.90, 29.98, 154500),
        (29.98, 29.86, 29.89, 273100), (30.00, 29.87, 30.00, 101473),
        (30.07, 30.00, 30.07, 126700), (30.11, 30.04, 30.11, 143500),
        (30.14, 30.08, 30.14, 96500),
    ], columns=["high", "low", "close", "volume"])
    return bars.assign(datetime=pd.date_range("2026-12-29 10:09", periods=len(bars), freq="min"))


class WeakStockTest(unittest.TestCase):
    def test_tianqi_rebound_requires_two_closes_without_lookahead(self):
        bars = tianqi_rebound_minutes()
        states = [low_rebound_watch(bars, row.datetime, row.close) for row in bars.itertuples()]
        self.assertFalse(any(states[:-2]))
        self.assertEqual(states[-2], {
            "低位反弹确认时间": "2026-12-29 10:28:00", "低位反弹突破位": 30.04,
            "低位反弹失效线": 29.86, "低位反弹有效至": "2026-12-29 10:53:00",
        })
        self.assertEqual(states[-1], states[-2])

    def test_low_rebound_rejects_new_low_missing_bar_and_no_volume_climax(self):
        bars = tianqi_rebound_minutes()
        now = bars.datetime.iloc[-1]
        self.assertFalse(low_rebound_watch(bars, now, 29.85))
        self.assertFalse(low_rebound_watch(bars.drop(index=17), now, 30.14))
        self.assertFalse(low_rebound_watch(bars.assign(volume=100_000), now, 30.14))
        bars.loc[bars.index[-1], "low"] = 29.85
        self.assertFalse(low_rebound_watch(bars, now, 30.14))

    def test_rebuy_net_accounts_for_minimum_fees_and_slippage(self):
        net, percent = rebuy_net(38.84, 38.72, 100)
        self.assertEqual((net, percent), (-3.81, -0.10))

    def test_record_is_persistent_and_only_used_on_the_same_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite3"
            set_sell_leg("2026-11-27", "002192", ("09:42:00", 38.84, 200), path)
            self.assertEqual(sell_legs("2026-11-27", path)["002192"], ("09:42:00", 38.84, 200))
            self.assertFalse(sell_legs("2026-11-28", path))
            set_sell_leg("2026-11-27", "002192", None, path)
            self.assertFalse(sell_legs("2026-11-27", path))

    def test_weakening_sell_pressure_needs_higher_low_and_rebound_break(self):
        close = [10.3, 10.1, 10.05, 9.95, 10.1, 10.04, 9.98, 10.06, 10.18]
        m = pd.DataFrame({
            "datetime": pd.date_range("2026-11-27 09:31", periods=9, freq="min"),
            "close": close, "low": [p - 0.01 for p in close], "high": [p + 0.01 for p in close],
            "volume": [140, 130, 130, 150, 120, 60, 50, 50, 80],
        })
        now = datetime(2026, 11, 27, 9, 39)
        self.assertIn("二次下探", weak_observations(m, now, {}, 10, [])["下杀衰竭"])
        m.loc[6, "low"] = 9.90
        self.assertEqual(weak_observations(m, now, {}, 10, [])["下杀衰竭"], "未确认")

    @patch("weak_stock.recovery_bars")
    def test_breakout_requires_comparable_sector_samples(self, build):
        times = pd.date_range("2026-11-27 09:35", periods=5, freq="5min")
        build.return_value = pd.DataFrame({
            "high": [10.0, 10.2, 10.1, 10.27, 10.31],
            "low": [9.9, 10.0, 9.99, 10.1, 10.21],
            "close": [9.99, 10.16, 10.03, 10.25, 10.30],
            "vwap": [10.0] * 5,
            "volume": [100, 100, 80, 150, 120],
        }, index=times)
        mins = pd.DataFrame({"datetime": [times[-1]], "high": [10.31], "low": [10.21],
                             "close": [10.30], "volume": [100]})
        now = datetime(2026, 11, 27, 9, 55)
        self.assertIn("待板块", weak_observations(mins, now, {}, 10, [])["弱转强"])
        matched = [(times[2], 1.0), (times[4], 1.5)]
        self.assertIn("相对板块转强", weak_observations(mins, now, {}, 10, matched)["弱转强"])
