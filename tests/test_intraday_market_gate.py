import unittest

import pandas as pd

from intraday_market_gate import market_t_gate, sector_pressure


class MarketGateTests(unittest.TestCase):
    def test_board_weakness_and_volume_break_are_distinct(self):
        times = pd.date_range("2026-12-09 10:01", periods=9, freq="min")
        stock = pd.DataFrame({"datetime": times, "close": [26] * 8 + [25.7],
                              "low": [25.95] * 8 + [25.68], "volume": [100] * 9})
        board = pd.DataFrame({"datetime": times, "close": [1700] * 8 + [1695]})
        self.assertIn("买区仅观察", sector_pressure(stock, board, times[-1])["板块风控"])
        stock.loc[8, "volume"] = 250
        self.assertIn("旧买区失效", sector_pressure(stock, board, times[-1])["板块风控"])
        self.assertFalse(sector_pressure(stock, board.drop(index=6), times[-1]))

    def test_alignment_and_direction_guard(self):
        times = pd.date_range("2026-12-08 10:00", periods=6, freq="min")
        index = pd.DataFrame({"datetime": times, "close": [3600, 3601, 3602, 3603, 3604, 3606]})
        stock = pd.DataFrame({"datetime": times, "close": [25, 25, 25, 25, 25.03, 25.20],
                              "high": [25.02, 25.01, 25.02, 25.02, 25.04, 25.22]})
        now = times[-1]
        self.assertIn("暂停按旧区先卖", market_t_gate(stock, index, now)["大盘T门槛"])
        self.assertFalse(market_t_gate(stock, index.drop(index=2), now))
        self.assertFalse(market_t_gate(stock, index, now + pd.Timedelta(minutes=2)))
        index["close"] = [3600, 3599, 3598, 3596, 3595, 3593]
        stock["close"] = [25, 25, 25, 25, 25, 24.91]
        self.assertIn("买区仅观察", market_t_gate(stock, index, now)["大盘T门槛"])
