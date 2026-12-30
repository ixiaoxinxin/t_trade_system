import unittest

import pandas as pd

from intraday_recovery import buy_veto, rebound_pressure


class IntradayBuyGuardTests(unittest.TestCase):
    def test_bounce_cannot_override_trend_or_cost_floor(self):
        recovery = {"盘面观察": "1分钟回落至均价下，等待复核", "盘面最近压力": 24.48, "盘面剩余净空间": -0.02}
        self.assertIn("禁止低吸", buy_veto("禁止低吸，等待止跌", recovery))
        self.assertIn("修复未确认", buy_veto("允许低吸确认", recovery))
        recovery["盘面观察"] = "均价回踩守住"
        self.assertIn("24.48", buy_veto("允许低吸确认", recovery))
        recovery["盘面剩余净空间"] = 0.20
        self.assertEqual(buy_veto("允许低吸确认", recovery), "")

    def test_rebound_reports_contact_with_prior_high_not_its_own_high(self):
        times = pd.date_range("2026-12-07 10:52", periods=13, freq="min")
        data = [(25.83,25.66,25.67),(25.79,25.66,25.79),(25.87,25.73,25.73),(25.80,25.73,25.80),
                (25.86,25.80,25.86),(25.90,25.80,25.80),(25.83,25.75,25.83),(25.88,25.83,25.88),
                (25.95,25.85,25.95),(26.02,25.93,25.99),(26.23,25.96,25.97),(26.08,25.93,26.08),(26.20,26.07,26.16)]
        frame = pd.DataFrame(data, columns=["high", "low", "close"]).assign(datetime=times)
        result = rebound_pressure(frame, times[-1] + pd.Timedelta(seconds=15))
        self.assertTrue(result["反弹压力观察区"].endswith("26.23"))
        self.assertEqual(result["反弹压力触及"], "是")
        self.assertFalse(rebound_pressure(frame, times[-1] + pd.Timedelta(minutes=2)))
