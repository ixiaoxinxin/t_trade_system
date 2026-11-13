# -*- coding: utf-8 -*-

from __future__ import annotations

import unittest

import pandas as pd

from opening_levels import (
    action_text,
    build_intraday_levels,
    build_levels,
    calculate_intraday_trend,
    calculate_volume_indicators,
    resolve_stock,
    today_minute_stats,
)


class OpeningLevelsTest(unittest.TestCase):
    def test_build_levels_returns_ordered_ranges(self):
        levels = build_levels(
            previous_close=20,
            previous_high=21,
            previous_low=19,
            auction_price=20.2,
            current_price=20.1,
            atr=1.2,
        )

        self.assertLess(levels["buy_low"], levels["buy_high"])
        self.assertLess(levels["buy_high"], levels["sell_low"])
        self.assertLess(levels["support"], levels["pressure"])

    def test_action_text_marks_buy_zone(self):
        levels = {
            "buy_low": 19.5,
            "buy_high": 20.0,
            "sell_low": 21.0,
        }

        self.assertEqual(action_text(19.8, levels), "可低吸")
        self.assertEqual(action_text(21.1, levels), "看卖出")

    def test_intraday_levels_follow_current_day_price(self):
        levels = build_intraday_levels(
            current_price=52.0,
            day_high=53.2,
            day_low=50.8,
            recent_high=52.4,
            recent_low=51.6,
            minute_vwap=51.9,
            atr=3.0,
        )

        self.assertGreater(levels["buy_low"], 50.8)
        self.assertLessEqual(levels["buy_high"], 52.0)
        self.assertGreater(levels["sell_low"], 52.0)
        self.assertLess(levels["buy_high"], levels["sell_low"])
        self.assertGreaterEqual(levels["sell_low"] - levels["buy_high"], 0.31)
        for value in levels.values():
            self.assertEqual(value, round(value, 2))

    def test_minute_stats_reject_previous_trading_day(self):
        minute_df = pd.DataFrame({
            "datetime": pd.to_datetime(["2026-11-04 14:59:00"]),
            "close": [51.0],
            "high": [51.2],
            "low": [50.8],
        })

        stats = today_minute_stats(minute_df, "2026-11-05")

        self.assertEqual(stats["minute_rows"], 0)
        self.assertEqual(stats["day_low"], 0.0)

    def test_resolve_fixed_holding_name(self):
        code, name = resolve_stock("京东方A")

        self.assertEqual(code, "000725")
        self.assertEqual(name, "京东方A")

    def test_volume_indicators_compare_same_time_and_direction(self):
        minute_df = pd.DataFrame({
            "datetime": pd.to_datetime([
                "2026-11-10 09:31:00", "2026-11-10 09:32:00", "2026-11-10 09:33:00",
                "2026-11-11 09:31:00", "2026-11-11 09:32:00", "2026-11-11 09:33:00",
            ]),
            "close": [10.0, 10.0, 10.0, 10.0, 10.1, 10.2],
            "volume": [100, 100, 100, 150, 150, 150],
        })

        result = calculate_volume_indicators(minute_df, pd.DataFrame(), "2026-11-11")

        self.assertEqual(result["rvol"], 1.5)
        self.assertGreater(result["vdi"], 0.25)
        self.assertEqual(result["volume_label"], "放量承接偏强")

    def test_intraday_trend_blocks_falling_price(self):
        minute_df = pd.DataFrame({
            "datetime": pd.date_range("2026-11-12 09:31:00", periods=20, freq="min"),
            "close": [10.20 - index * 0.01 for index in range(20)],
            "volume": [100] * 20,
        })

        result = calculate_intraday_trend(minute_df, "2026-11-12")

        self.assertEqual(result["trend_state"], "下行")
        self.assertEqual(result["trend_gate"], "禁止低吸，等待止跌")


if __name__ == "__main__":
    unittest.main()

