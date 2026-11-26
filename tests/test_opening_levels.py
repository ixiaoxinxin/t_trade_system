# -*- coding: utf-8 -*-

from __future__ import annotations

import unittest
from datetime import datetime

import pandas as pd

from commodity_guidance import apply_commodity_guidance, linked_symbols
from opening_levels import (
    select_intraday_price,
    action_text,
    build_intraday_levels,
    build_levels,
    calculate_intraday_trend,
    calculate_multi_timeframe_levels,
    calculate_precise_intraday_plan,
    calculate_volume_indicators,
    resolve_stock,
    today_minute_stats,
)


class IntradayPriceSourceTest(unittest.TestCase):
    def test_uses_current_minute_when_quote_is_stale(self):
        now = datetime(2026, 11, 26, 14, 58, 5)
        quote = {"最新价": 5.52, "行情日期": "2026-11-26", "行情时间": "14:52:00"}
        minute = pd.DataFrame({"datetime": pd.to_datetime(["2026-11-26 14:58", "2026-11-26 14:59"]),
                               "close": [5.58, 5.59]})
        self.assertEqual(select_intraday_price(quote, minute, now), (5.58, "2026-11-26 14:58:00", "分钟价参考"))

    def test_zero_raw_quote_is_not_promoted_to_live_previous_close(self):
        now = datetime(2026, 11, 26, 14, 58, 5)
        quote = {"最新价": 5.52, "行情日期": "2026-11-26", "行情时间": "14:58:00", "实时报价有效": False}
        self.assertEqual(select_intraday_price(quote, pd.DataFrame(), now), (0.0, "", "行情未返回"))

    def test_after_close_uses_last_minute_not_refreshed_quote_timestamp(self):
        quote = {"最新价": 5.59, "行情日期": "2026-11-26", "行情时间": "15:12:00"}
        minute = pd.DataFrame({"datetime": pd.to_datetime(["2026-11-26 15:00"]), "close": [5.59]})
        result = select_intraday_price(quote, minute, datetime(2026, 11, 26, 15, 12, 5))
        self.assertEqual(result, (5.59, "2026-11-26 15:00:00", "收盘价"))


class OpeningLevelsTest(unittest.TestCase):
    def test_lithium_holdings_use_lithium_futures(self):
        self.assertEqual(linked_symbols("002192", "融捷股份", "能源金属"), ["LC0", "XAU"])
        self.assertEqual(linked_symbols("002497", "雅化集团", "化学制品"), ["LC0", "XAU"])
        self.assertEqual(linked_symbols("600198", "大唐电信", "通信设备"), [])

    def test_bullish_commodity_only_nudges_stock_zones(self):
        levels = {"support": 10.0, "pressure": 11.0, "buy_low": 10.0, "buy_high": 10.2, "sell_low": 10.8, "sell_high": 11.0}
        guidance = {
            "LC0": {
                "品种": "碳酸锂期货", "当前价": 90000, "支撑区间": "88000-89000",
                "压力区间": "90000-91000", "趋势": "偏强", "趋势分": 1, "行情时间": "2026-11-17 10:00:00",
            }
        }

        adjusted, meta = apply_commodity_guidance(levels, guidance, ["LC0"])

        self.assertGreater(adjusted["buy_low"], levels["buy_low"])
        self.assertGreater(adjusted["sell_low"], levels["sell_low"])
        self.assertEqual(adjusted["support"], levels["support"])
        self.assertEqual(meta["外部趋势"], "偏强")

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

        code, name = resolve_stock("华友钴业")
        self.assertEqual(code, "603799")
        self.assertEqual(name, "华友钴业")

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

    def test_multi_timeframe_levels_combine_short_and_structural_windows(self):
        closes = [10.00 + index * 0.01 for index in range(30)]
        minute_df = pd.DataFrame({
            "datetime": pd.date_range("2026-11-17 09:31:00", periods=30, freq="min"),
            "close": closes,
            "high": [value + 0.01 for value in closes],
            "low": [value - 0.01 for value in closes],
            "volume": [100 + index * 2 for index in range(30)],
        })
        day_levels = build_intraday_levels(
            current_price=closes[-1],
            day_high=max(closes) + 0.01,
            day_low=min(closes) - 0.01,
            recent_high=max(closes[-20:]) + 0.01,
            recent_low=min(closes[-20:]) - 0.01,
            minute_vwap=sum(closes) / len(closes),
            atr=0.4,
        )

        result = calculate_multi_timeframe_levels(
            minute_df,
            "2026-11-17",
            closes[-1],
            0.4,
            day_levels,
        )

        self.assertEqual(result["多周期结论"], "多周期偏强")
        self.assertEqual(result["周期一致性"], "3/3")
        self.assertIn("-", result["5分钟买进区间"])
        self.assertLess(result["levels"]["buy_high"], result["levels"]["sell_low"])

    def test_precise_plan_returns_short_lived_ordered_zones(self):
        closes = [10.00 + (index % 8) * 0.01 for index in range(40)]
        minute_df = pd.DataFrame({
            "datetime": pd.date_range("2026-11-23 09:31:00", periods=40, freq="min"),
            "close": closes,
            "high": [value + 0.02 for value in closes],
            "low": [value - 0.02 for value in closes],
            "volume": [100 + (index % 5) * 20 for index in range(40)],
        })
        levels = {
            "support": 9.95, "pressure": 10.15,
            "buy_low": 9.96, "buy_high": 9.99,
            "sell_low": 10.12, "sell_high": 10.16,
        }
        adjusted, meta = calculate_precise_intraday_plan(
            minute_df, "2026-11-23", closes[-1], levels,
            {"rvol": 1.0, "vdi": 0.0},
            {"trend_state": "震荡"},
            {"多周期结论": "周期分歧"},
            {"median_cost_pct": 0.20},
        )

        self.assertLess(adjusted["buy_high"], adjusted["sell_low"])
        self.assertEqual(meta["有效分钟"], 2)
        self.assertIn(meta["日内路径建议"], {"先买后卖", "先卖后买"})
        self.assertIn("%", f"{meta['闭环概率']}%")

    def test_precise_plan_rejects_space_below_cost(self):
        closes = [5.00 + (index % 2) * 0.01 for index in range(20)]
        minute_df = pd.DataFrame({
            "datetime": pd.date_range("2026-11-23 10:00:00", periods=20, freq="min"),
            "close": closes,
            "high": [value + 0.005 for value in closes],
            "low": [value - 0.005 for value in closes],
            "volume": [100] * 20,
        })
        levels = {
            "support": 4.99, "pressure": 5.02,
            "buy_low": 4.99, "buy_high": 5.00,
            "sell_low": 5.01, "sell_high": 5.02,
        }
        _, meta = calculate_precise_intraday_plan(
            minute_df, "2026-11-23", closes[-1], levels,
            {"rvol": 1.0, "vdi": 0.0},
            {"trend_state": "震荡"},
            {"多周期结论": "周期分歧"},
            {"median_cost_pct": 0.80},
        )

        self.assertTrue(meta["执行状态"].startswith("不做T"))

    def test_confirmed_break_uses_observed_levels_instead_of_old_buy_zone(self):
        prices = [39.55, 39.49, 39.61, 39.65, 39.56] * 6
        minute_df = pd.DataFrame({
            "datetime": pd.date_range("2026-11-25 13:01", periods=30, freq="min"),
            "close": prices, "low": [p - 0.02 for p in prices],
            "high": [p + 0.02 for p in prices], "volume": [100] * 30,
        })
        old = {"support": 40.30, "pressure": 40.96, "buy_low": 40.15, "buy_high": 40.17,
               "sell_low": 40.33, "sell_high": 40.35}
        daily = {**old, "break_state": "向下破位已确认", "fair_value": 40.87,
                 "opening_vwap": 40.50, "daily_bias": "低开修复", "daily_location": "低位",
                 "location_score": 0}
        levels, meta = calculate_precise_intraday_plan(
            minute_df, "2026-11-25", 39.56, old, {"rvol": 1.0}, {}, {},
            {"median_cost_pct": 0.21}, daily,
        )
        self.assertLessEqual(levels["buy_high"], 39.56)
        self.assertLess(levels["buy_high"], levels["sell_low"])
        self.assertLess(levels["pressure"], 40.30)
        self.assertEqual(meta["日内路径建议"], "先卖后买")


if __name__ == "__main__":
    unittest.main()

