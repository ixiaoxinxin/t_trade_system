# -*- coding: utf-8 -*-

from __future__ import annotations

import unittest

from holding_period_advisor import build_advice_frame


class HoldingPeriodAdvisorTest(unittest.TestCase):
    def test_rule_first_frame_has_immediate_close_decision(self):
        rows = [{
            "股票代码": "002213",
            "股票名称": "大为股份",
            "规则允许隔日": "否",
            "规则收盘意见": "日内闭环",
            "规则否决条件": "尾盘分时偏弱",
            "长周期样本": 0,
        }]

        result = build_advice_frame(rows, {}, "规则先行")

        self.assertEqual(result.iloc[0]["收盘去留意见"], "日内闭环")
        self.assertEqual(result.iloc[0]["DS状态"], "规则先行")
        self.assertEqual(result.iloc[0]["最晚退出"], "当日")


if __name__ == "__main__":
    unittest.main()
