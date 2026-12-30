import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import daily_plan_push as push
from intraday_volume_watch import volume_watch


class DailyPlanPushTests(unittest.TestCase):
    def test_windows_and_quote_dates(self):
        for hm, expected in (("09:39", ""), ("09:40", "am"), ("10:00", "am"), ("10:01", ""),
                             ("14:34", ""), ("14:35", "pm"), ("15:50", "pm"), ("15:51", "")):
            self.assertEqual(push.window(datetime.fromisoformat(f"2026-11-30 {hm}:00")), expected)
        self.assertFalse(push.window(datetime(2026, 11, 29, 14, 45)))
        quote = {"行情日期": "2026-11-30", "行情时间": "15:00:00", "最新价": 10, "实时报价有效": True}
        self.assertIsNotNone(push.quote_time(quote, datetime(2026, 11, 30, 15, 30)))
        self.assertIsNone(push.quote_time(quote, datetime(2026, 12, 1, 9, 45)))

    def test_success_is_deduplicated_but_failed_send_can_retry(self):
        now = datetime(2026, 11, 30, 9, 45)
        quote = {"行情日期": str(now.date()), "行情时间": "09:44:58", "最新价": 10, "实时报价有效": True}
        with tempfile.TemporaryDirectory() as tmp, patch.multiple(
            push, STATE=Path(tmp), MARKET_ENV_FILE=Path(tmp) / "market.json",
        ):
            push.MARKET_ENV_FILE.touch()
            stat = int(now.replace(tzinfo=push.CHINA).timestamp())
            os.utime(push.MARKET_ENV_FILE, (stat, stat))
            with (patch.object(push, "clock", return_value=now), patch.object(push, "pushplus_config", return_value={"token": "test"}),
                  patch.object(push, "get_stock_realtime_quote", return_value=quote), patch.object(push, "past_watchlist", return_value=None),
                  patch.object(push, "send_pushplus_message", side_effect=[False, True]) as send):
                push.run()
                push.run()
                push.run()
                self.assertEqual(send.call_count, 2)
                self.assertIn("缺少历史筛选快照", send.call_args.args[1])

    def test_afternoon_message_has_two_sections_and_is_marked_after_close(self):
        now = datetime(2026, 11, 30, 15, 35)
        quote = {"行情日期": str(now.date()), "行情时间": "15:00:00", "最新价": 10, "实时报价有效": True}
        with tempfile.TemporaryDirectory() as tmp, patch.multiple(
            push, STATE=Path(tmp), MARKET_ENV_FILE=Path(tmp) / "market.json",
        ):
            push.MARKET_ENV_FILE.touch()
            tick = now.replace(tzinfo=push.CHINA).timestamp()
            os.utime(push.MARKET_ENV_FILE, (tick, tick))
            with (patch.object(push, "clock", return_value=now), patch.object(push, "pushplus_config", return_value={"token": "test"}),
                  patch.object(push, "get_stock_realtime_quote", return_value=quote),
                  patch.object(push, "past_watchlist", return_value=("2026-11-27", pd.DataFrame())),
                  patch.object(push, "read_watchlist", return_value=pd.DataFrame()),
                  patch.object(push, "sell_lines", return_value=["卖出意见"]),
                  patch.object(push, "buy_lines", return_value=["买入意见"]),
                  patch.object(push, "send_pushplus_message", return_value=True) as send):
                push.run()
                title, body, _ = send.call_args.args
                self.assertIn("盘后复盘", title)
                self.assertIn("2026-11-27", body)
                self.assertIn("卖出意见", body)
                self.assertIn("买入意见", body)

    def test_rejects_mixed_watchlist_batches(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "watch.csv"
            pd.DataFrame({"确认日期": ["2026-11-27", "2026-11-30"], "股票代码": ["002213", "002192"],
                          "隔夜建议等级": ["A", "B"]}).to_csv(path, index=False)
            self.assertIsNone(push.read_watchlist(path, "2026-11-30"))


class IntradayVolumeWatchTests(unittest.TestCase):
    def test_up_down_and_flat_volume_are_distinct(self):
        times = pd.date_range("2026-11-27 09:31", periods=35, freq="min")
        for move, expected in ((0.02, "先卖后买"), (-0.02, "先买后卖"), (0, "")):
            with self.subTest(move=move):
                close = [20] * 30 + [20 + i * move for i in range(1, 6)]
                frame = pd.DataFrame({"datetime": times, "close": close, "high": [x + 0.005 for x in close],
                                      "low": [x - 0.005 for x in close], "volume": [100] * 30 + [200] * 5})
                factor = volume_watch(frame, times[-1], close[-1])
                self.assertEqual(factor["短窗量倍数"], 2)
                self.assertEqual(factor["拦截路径"], expected)
                self.assertFalse(volume_watch(frame.drop(index=18), times[-1], close[-1]))
                self.assertFalse(volume_watch(frame, times[-1] + pd.Timedelta(minutes=3), close[-1]))
