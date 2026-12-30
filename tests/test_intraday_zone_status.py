import unittest

import pandas as pd

from intraday_zone_status import stamp_zones, upside_watch


class ZoneStatusTests(unittest.TestCase):
    def test_unchanged_buy_keeps_time_and_invalidated_sell_disappears(self):
        old_time, now = "2026-12-28 10:03:00", "2026-12-28 10:04:00"
        previous = {"股票代码": "002213", "买进区间": "18.04-18.06", "卖出区间": "19.03-19.05",
                    "买区更新时间": old_time, "卖区更新时间": old_time}
        row = {**previous, "刷新时间": now, "突破状态": "突破守住，旧卖区失效"}
        stamp_zones([row], pd.DataFrame([previous]))
        self.assertEqual(row["买区更新时间"], old_time)
        self.assertEqual(row["卖出区间"], "-")
        self.assertEqual(row["卖区更新时间"], "")
        row.update(买进区间="18.10-18.12")
        stamp_zones([row], pd.DataFrame([previous]))
        self.assertEqual(row["买区更新时间"], now)

    def test_upside_watch_does_not_depend_on_five_minute_bars(self):
        times = pd.date_range("2026-12-28 09:48", periods=7, freq="min")
        frame = pd.DataFrame({"datetime": times, "high": [17.83] * 6 + [17.95],
                              "close": [17.80] * 6 + [17.95], "volume": [40000] * 6 + [130000]})
        self.assertEqual(upside_watch(frame, times[-1], 17.95)["上攻突破位"], 17.83)
        self.assertFalse(upside_watch(frame, times[-1], 17.80))
        self.assertFalse(upside_watch(frame.drop(index=4), times[-1], 17.95))
