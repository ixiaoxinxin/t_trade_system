# -*- coding: utf-8 -*-

from __future__ import annotations

import unittest

from intraday_ds_advisor import ensure_two_sided_price_advice


class IntradayDsAdvisorTest(unittest.TestCase):
    def test_no_trade_wording_still_contains_both_price_zones(self):
        row = {
            "买入区间": "24.72-24.76",
            "卖出区间": "24.94-24.95",
            "全天位置": "中位",
        }

        buy, sell = ensure_two_sided_price_advice(row, "现在不买", "现在不卖")

        self.assertIn("24.72-24.76", buy)
        self.assertIn("24.94-24.95", sell)


if __name__ == "__main__":
    unittest.main()
