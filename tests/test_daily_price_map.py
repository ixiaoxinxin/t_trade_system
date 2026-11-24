# -*- coding: utf-8 -*-

from __future__ import annotations

import unittest

import pandas as pd

from daily_price_map import blend_execution_with_daily_map, build_daily_price_map


class DailyPriceMapTest(unittest.TestCase):
    def setUp(self):
        self.daily = pd.DataFrame({
            "date": pd.to_datetime(["2026-11-20", "2026-11-23"]),
            "open": [9.8, 10.0],
            "high": [10.2, 10.4],
            "low": [9.6, 9.8],
            "close": [10.0, 10.2],
        })
        times = pd.date_range("2026-11-24 09:30:00", periods=31, freq="min")
        closes = [10.20 + index * 0.005 for index in range(len(times))]
        self.opening = pd.DataFrame({
            "datetime": times,
            "open": closes,
            "high": [value + 0.02 for value in closes],
            "low": [value - 0.02 for value in closes],
            "close": closes,
            "volume": [100 + index * 5 for index in range(len(times))],
        })

    def test_price_map_keeps_structural_levels_after_ten(self):
        first = build_daily_price_map(self.daily, self.opening, "2026-11-24", 10.35, 0.60)
        later = pd.DataFrame({
            "datetime": pd.date_range("2026-11-24 10:01:00", periods=20, freq="min"),
            "open": [10.45] * 20,
            "high": [10.50] * 20,
            "low": [10.40] * 20,
            "close": [10.46] * 20,
            "volume": [300] * 20,
        })
        second = build_daily_price_map(
            self.daily,
            pd.concat([self.opening, later], ignore_index=True),
            "2026-11-24",
            10.46,
            0.60,
        )

        for field in ["fair_value", "support", "pressure", "buy_low", "buy_high", "sell_low", "sell_high"]:
            self.assertEqual(first[field], second[field])

    def test_unbroken_map_keeps_buy_below_fair_and_sell_above_fair(self):
        daily_map = {
            "daily_bias": "震荡", "daily_location": "中位", "location_score": 50.0,
            "fair_value": 10.0, "support": 9.8, "pressure": 10.2,
            "buy_low": 9.82, "buy_high": 9.86, "sell_low": 10.14, "sell_high": 10.18,
            "opening_vwap": 10.0, "break_state": "结构未破，不切换角色",
        }
        tactical = {
            "support": 10.02, "pressure": 10.08,
            "buy_low": 10.04, "buy_high": 10.06,
            "sell_low": 9.94, "sell_high": 9.96,
        }

        result, meta = blend_execution_with_daily_map(tactical, daily_map, 10.0)

        self.assertLess(result["buy_high"], 10.0)
        self.assertGreater(result["sell_low"], 10.0)
        self.assertLess(result["buy_high"], result["sell_low"])
        self.assertEqual(meta["daily_role"], "买卖角色保持")

    def test_confirmed_break_is_required_to_switch_role(self):
        daily_map = {
            "daily_bias": "偏强", "daily_location": "高位", "location_score": 80.0,
            "fair_value": 10.0, "support": 9.8, "pressure": 10.2,
            "buy_low": 9.82, "buy_high": 9.86, "sell_low": 10.14, "sell_high": 10.18,
            "opening_vwap": 10.0, "break_state": "向上突破已确认",
        }
        result, meta = blend_execution_with_daily_map({}, daily_map, 10.25)

        self.assertGreaterEqual((result["buy_low"] + result["buy_high"]) / 2, 10.0)
        self.assertIn("原压力转支撑", meta["daily_role"])


if __name__ == "__main__":
    unittest.main()
