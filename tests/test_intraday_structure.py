import unittest

import pandas as pd

from intraday_structure import current_structure
from opening_levels import calculate_precise_intraday_plan


def minute_frame(start, prices):
    return pd.DataFrame({
        "datetime": pd.date_range(start, periods=len(prices), freq="min"),
        "open": prices, "close": prices, "high": [p + 0.03 for p in prices],
        "low": [p - 0.03 for p in prices], "volume": 100,
    })


class IntradayStructureTest(unittest.TestCase):
    def classify(self, prices, price):
        minutes = minute_frame("2026-11-26 09:31", prices)
        return current_structure(minutes, pd.Timestamp("2026-11-26 09:50"), price)

    def test_falling_and_rising_structures(self):
        for closes, expected in [([10.3, 10.15, 10.0, 9.9], "偏弱"),
                                 ([9.7, 9.85, 10.0, 10.1], "偏强")]:
            with self.subTest(expected=expected):
                current = closes[-1]
                result = self.classify([p for p in closes for _ in range(5)], current)
                self.assertEqual(result["state"], expected)
                self.assertLessEqual(result["buy_high"], current)
                self.assertGreaterEqual(result["sell_low"], current)

    def test_box_is_withdrawn_on_live_breach_without_calling_it_a_trend(self):
        prices = [10.0, 10.01, 9.99, 10.01, 10.0] * 4
        self.assertEqual(self.classify(prices, 10.0)["state"], "震荡")
        for current in [9.8, 10.2]:
            result = self.classify(prices, current)
            self.assertEqual(result["state"], "过渡待确认")
            self.assertIn("旧区间已撤销", result["reason"])
            self.assertNotIn("buy_low", result)

    def test_afternoon_can_reverse_morning_bias(self):
        morning = minute_frame("2026-11-26 09:31", [10.2] * 120)
        afternoon = minute_frame("2026-11-26 13:01", [p for p in [10.12, 10.0, 9.9] for _ in range(5)])
        minutes = pd.concat([morning, afternoon], ignore_index=True)
        early = current_structure(minutes, pd.Timestamp("2026-11-26 13:10"), 10.0)
        self.assertTrue(early["preview"])
        levels, meta = calculate_precise_intraday_plan(
            minutes, "2026-11-26", 9.9, {}, {}, {}, {}, {"median_cost_pct": 0.21},
            {"daily_bias": "偏强"}, market_as_of=pd.Timestamp("2026-11-26 13:15"),
        )
        self.assertEqual(meta["当前走势"], "偏弱")
        self.assertEqual(meta["日内路径建议"], "先卖后买")
        self.assertLess(levels["pressure"], 10.2)
        self.assertEqual(meta["区间到期时间"], "2026-11-26 13:17:00")

    def test_missing_minutes_do_not_create_a_structure(self):
        self.assertEqual(current_structure(pd.DataFrame(), pd.Timestamp("2026-11-26 13:15"), 10)["state"],
                         "等待完整分时")

    def test_missing_morning_minute_does_not_block_complete_afternoon(self):
        morning = minute_frame("2026-11-26 09:31", [10.2] * 120).drop(index=103)
        afternoon = minute_frame("2026-11-26 13:01", [p for p in [10.12, 10.0, 9.9] for _ in range(5)])
        result = current_structure(pd.concat([morning, afternoon]), pd.Timestamp("2026-11-26 13:15"), 9.90)
        self.assertEqual(result["state"], "偏弱")
        self.assertIn("使用近期连续分时", result["reason"])
        self.assertGreater(result["pressure"], 9.90)

    def test_gap_in_latest_segment_does_not_generate_range(self):
        afternoon = minute_frame("2026-11-26 13:01", [10.0] * 20).drop(index=17)
        result = current_structure(afternoon, pd.Timestamp("2026-11-26 13:20"), 10)
        self.assertEqual(result["state"], "等待完整分时")

    def test_opening_bands_are_visible_but_not_executable_with_three_minutes(self):
        minutes = minute_frame("2026-11-26 09:31", [10.0, 10.06, 10.03])
        levels, meta = calculate_precise_intraday_plan(
            minutes, "2026-11-26", 10.03, {}, {}, {}, {}, {"median_cost_pct": 0.21},
            market_as_of=pd.Timestamp("2026-11-26 09:33"),
        )
        self.assertEqual(meta["区间类型"], "观察区间")
        self.assertEqual(meta["执行状态"], "观察区间：方向未确认，不放行")
        self.assertLess(levels["buy_high"], levels["sell_low"])
