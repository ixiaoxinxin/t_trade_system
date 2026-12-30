import io
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import pandas as pd

from intraday_push_alerts import find_alerts, is_zone_push, overlay_quote, ticket_alert
from opening_acceptance import OPENING_CAUTION
from mobile_push import send_pushplus_message
from scheduled_refresh import record_price_refresh


class IntradayPushTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 27, 10, 6, 20)
        self.code = "002192"
        self.level = {
            "股票代码": self.code, "价格来源": "实时行情", "当前价": "38.84",
            "实时行情时间": "2026-11-27 10:06:18", "区间到期时间": "2026-11-27 10:08:00",
            "买进区间": "38.56-38.60", "卖出区间": "38.82-38.86", "入区参考买一": "38.83",
            "回补参考卖一": "38.85", "刷新时间": "2026-11-27 10:06:19",
        }
        self.decision = {
            "股票代码": self.code, "区间计算时间": self.level["刷新时间"], "推荐模式": "先卖后买",
            "执行状态": "可执行：先卖后买", "卖点信号": "持有", "3分钟确认": "冲高转弱",
        }
        self.notified = {}

    def find(self, legs=None):
        return find_alerts(pd.DataFrame([self.level]), pd.DataFrame([self.decision]), legs or {},
                           self.notified, self.now, {self.code: "融捷股份"})

    def test_order_book_side_and_both_legs_context(self):
        self.level["入区参考买一"] = "38.81"
        self.assertFalse(self.find())
        self.level["入区参考买一"] = "38.82"
        alert = self.find()[0]
        self.assertIn("买一：38.82", alert[4])
        self.assertIn("38.56-38.60", alert[4])
        self.decision.update(推荐模式="先买后卖", 执行状态="可执行：先买后卖")
        self.level.update(回补参考卖一="38.60", 入区参考买一="38.55")
        self.assertIn("卖一：38.60", self.find()[0][4])

    def test_rejects_stale_preview_mismatched_and_hard_risk(self):
        for target, key, bad in (
            (self.level, "实时行情时间", "2026-11-27 10:00:00"),
            (self.level, "区间到期时间", "2026-11-27 10:06:19"),
            (self.level, "区间类型", "观察区间"),
            (self.decision, "区间计算时间", "2026-11-27 10:05:19"),
            (self.decision, "卖点信号", "清仓"),
        ):
            with self.subTest(key=key), patch.dict(target, {key: bad}):
                self.assertFalse(self.find())

    def test_dedup_rearms_only_on_exit_and_later_reentry(self):
        key, marker, *_ = self.find()[0]
        self.assertNotIn(key, self.notified)
        self.notified[key] = marker
        self.assertFalse(self.find())
        self.level.update(入区参考买一="38.88", 实时行情时间="2026-11-27 10:06:20")
        self.assertFalse(self.find())
        self.level["卖出区间"] = "38.86-38.90"
        self.assertFalse(self.find())
        self.now += timedelta(seconds=15)
        self.level["实时行情时间"] = "2026-11-27 10:06:30"
        self.assertEqual(self.find()[0][0], key)

    def test_recorded_sell_requires_repair_and_positive_net_spread(self):
        legs = {self.code: ("10:02:00", 38.84, 900)}
        self.assertFalse(self.find(legs))
        self.level.update(回补参考卖一="38.56", 修复确认时间="10:01")
        self.assertFalse(self.find(legs))
        self.level.update(回补参考卖一="38.80", 修复确认时间="10:05")
        self.assertFalse(self.find(legs))
        self.level["回补参考卖一"] = "38.56"
        self.assertIn("进入回补买区", self.find(legs)[0][3])

    def test_wechat_delivers_only_two_stocks_and_live_zone_kinds(self):
        for code in ("002497", "002655", "002213"):
            for side in ("买", "卖", "早盘卖区"):
                self.assertTrue(is_zone_push(f"{code}:{side}", {}))
            self.assertFalse(is_zone_push(f"{code}:买区失效", {}))
            self.assertFalse(is_zone_push(f"{code}:反弹压力", {"live_zone": False}))
            self.assertTrue(is_zone_push(f"{code}:回补", {"live_zone": True}))
        self.assertFalse(is_zone_push("601899:买", {}))

    def test_fast_quote_and_frozen_ticket(self):
        quote = {"行情日期": "2026-11-27", "行情时间": "10:06:19", "实时报价有效": True,
                 "最新价": 39.0, "买一": 39.0, "卖一": 39.01}
        row = overlay_quote(self.level, quote, self.now)
        self.assertEqual(row["入区参考买一"], 39.0)
        self.assertIsNone(overlay_quote(self.level, quote, self.now + timedelta(seconds=20)))
        ticket = {"target": 39.0, "floor": 38.5, "sellable": 600, "stamp": "2026-11-27 10:03:00"}
        self.assertIsNotNone(ticket_alert("002655", "共达电声", ticket, row, {}, self.now))
        state = {}
        self.assertIsNone(ticket_alert("002655", "共达电声", ticket, {**row, "当前价": 38.4}, state, self.now))
        self.assertIsNone(ticket_alert("002655", "共达电声", ticket, row, state, self.now))
        self.assertIsNone(ticket_alert("002655", "共达电声", {**ticket, "sellable": 0}, row, {}, self.now))

    def test_waiting_price_can_notify_only_with_confirmation(self):
        self.decision.update(执行状态="等待价格进入卖区", **{"3分钟确认": "等待滞涨确认"})
        self.assertFalse(self.find())
        self.decision["3分钟确认"] = "滞涨确认"
        self.assertTrue(self.find())

    def test_scheduler_dispatches_only_after_successful_pair(self):
        with patch("scheduled_refresh.start_intraday_alerts") as dispatch:
            record_price_refresh({}, "minute", [{"success": True}, {"success": False}])
            dispatch.assert_not_called()
            record_price_refresh({}, "minute", [{"success": True}, {"success": True}])
            dispatch.assert_called_once()

    def test_opening_caution_is_deduplicated_and_cannot_override_risk(self):
        self.now = datetime(2026, 11, 27, 9, 38, 20)
        self.level.update(实时行情时间="2026-11-27 09:38:18", 区间到期时间="2026-11-27 09:40:00",
                          开盘承接状态=OPENING_CAUTION, 开盘承接时间="2026-11-27 09:38:00",
                          开盘承接有效至="2026-11-27 09:43:00")
        self.decision["执行状态"] = f"不先卖：{OPENING_CAUTION}"
        key, marker, _, title, _ = self.find()[0]
        self.assertIn(OPENING_CAUTION, title)
        self.notified[key] = marker
        self.assertFalse(self.find())
        self.notified.clear()
        self.decision["卖点信号"] = "止损"
        self.assertFalse(self.find())

    def test_early_quote_alert_does_not_wait_for_formal_zone(self):
        self.now = datetime(2026, 11, 27, 9, 36, 30)
        self.level.update(实时行情时间="2026-11-27 09:36:05", 区间到期时间="",
                          早盘卖区分钟时间="2026-11-27 09:36:00", 早盘卖区有效至="2026-11-27 09:37:30",
                          早盘卖出观察区="38.80-38.90")
        self.decision["执行状态"] = "正式做T未确认"
        key, marker, *_ = self.find()[0]
        self.notified[key] = marker
        self.assertFalse(self.find())
        self.level.update(实时行情时间="2026-11-27 09:36:06", 入区参考买一="38.78")
        self.assertFalse(self.find())
        self.level.update(实时行情时间="2026-11-27 09:36:07", 入区参考买一="38.83")
        self.assertEqual(self.find()[0][0], key)

    def test_restoration_watches_above_cap_and_alerts_on_reentry(self):
        legs = {self.code: ("10:02:00", 38.84, 900)}
        self.level.update(突破确认时间="2026-11-27 10:05:00", 突破有效至="2026-11-27 10:15:00",
                          突破分界="38.87", 恢复参考上限="38.95", 回补参考卖一="39.02")
        watch = self.find(legs)[0]
        self.assertIn("旧卖区失效", watch[3])
        self.notified[watch[0]] = watch[1]
        self.assertFalse(self.find(legs))
        self.level["回补参考卖一"] = "38.94"
        alert = self.find(legs)[0]
        self.assertIn("恢复底仓观察", alert[3])
        self.assertIn("不是低价回补", alert[4])
        self.decision["卖点信号"] = "清仓"
        self.assertFalse(self.find(legs))

    def test_invalidated_buy_is_announced_without_an_executable_zone(self):
        self.notified[f"{self.code}:买"] = {"low": 38.56, "high": 38.6, "quote": "2026-11-27 10:01:00"}
        self.level.update(当前价="38.54", 区间到期时间="")
        key, marker, _, title, _ = self.find()[0]
        self.assertIn("原买区失效", title)
        self.notified[key] = marker
        self.assertFalse(self.find())

    def test_conflicting_buy_is_blocked_and_rebound_can_be_observed(self):
        self.level.update(回补参考卖一="38.59", 买入拦截依据="分时修复未确认")
        self.decision.update(推荐模式="先买后卖", 执行状态="可执行：先买后卖")
        self.assertFalse(self.find())
        self.level.update(反弹压力观察区="38.86-38.90", 反弹压力分钟="2026-11-27 10:06:00",
                          反弹压力有效至="2026-11-27 10:07:30", 反弹压力触及="是")
        self.decision["卖点信号"] = "止损"
        alert = self.find()[0]
        self.assertIn("反弹压力观察", alert[3])
        self.assertIn("分钟线触及", alert[4])

    def test_http_success_without_api_acceptance_is_not_delivered(self):
        with patch("mobile_push.pushplus_config", return_value={"token": "test"}), patch("mobile_push.urlopen") as send:
            send.return_value = io.BytesIO(b'{"code": 500}')
            self.assertFalse(send_pushplus_message("test", "test", "txt"))
            send.return_value = io.BytesIO(b'{"code": 200}')
            self.assertTrue(send_pushplus_message("test", "test", "txt"))
