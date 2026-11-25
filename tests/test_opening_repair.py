import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import pandas as pd

from opening_repair import load_opening_repair, opening_repair, record_opening_repair


class OpeningRepairTest(unittest.TestCase):
    def setUp(self):
        self.minutes = pd.DataFrame({
            "datetime": pd.date_range("2026-11-25 09:31", periods=30, freq="min"),
            "open": [10.00] * 30, "high": [10.12] * 30,
            "low": [9.88] * 30, "close": [9.96] * 5 + [10.04] * 25,
            "volume": [100] * 30,
        })

    def at(self, clock, pressure=10.08):
        return opening_repair(self.minutes, datetime.fromisoformat(f"2026-11-25T{clock}"),
                              10.15, 10, 10.04, pressure, 0.20)

    def test_auction_and_incomplete_bar_cannot_confirm(self):
        self.assertEqual(self.at("09:25")["开盘修复"], "低开待观察")
        self.assertFalse(self.at("09:39")["首次修复时间"])
        self.assertEqual(self.at("09:40")["首次修复时间"], "09:40")
        self.assertIn("剩余空间不足", self.at("09:40")["开盘修复"])

    def test_early_break_blocks_confirmation(self):
        self.minutes.loc[7, "low"] = 9.86
        result = self.at("09:45")
        self.assertFalse(result["首次修复时间"])
        self.assertIn("已破", result["开盘修复"])

    def test_later_break_revokes_and_persists(self):
        self.minutes.loc[12, "low"] = 9.86
        result = self.at("10:00")
        self.assertEqual(result["首次修复时间"], "09:40")
        self.assertEqual(result["修复撤销时间"], "09:43")
        self.assertIsNone(result["修复剩余净空间"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "repair.sqlite3"
            record_opening_repair("2026-11-25", "002192", result, path)
            record_opening_repair("2026-11-25", "002192", self.at("09:40"), path)
            self.assertEqual(load_opening_repair("2026-11-25", "002192", path), result)

    def test_missing_opening_minute_blocks_signal(self):
        self.minutes = self.minutes.drop(index=3)
        self.assertFalse(self.at("09:45")["首次修复时间"])

    def test_same_minute_target_and_risk_is_ambiguous(self):
        self.assertEqual(self.at("10:00")["修复回放结果"], "同分钟先后不明")
