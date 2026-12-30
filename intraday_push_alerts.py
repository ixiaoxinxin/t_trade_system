"""Send stateful alerts from the fixed-holdings price/decision batch."""
from __future__ import annotations

import fcntl
from intraday_zone_status import sell_zone_void
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from breakout_reentry import restoration_zone
from opening_acceptance import OPENING_CAUTION, OPENING_CONFIRMED
from common import safe_float
from fixed_holdings import fixed_holding_name_map
from mobile_push import pushplus_config, send_pushplus_message
from weak_stock import buy_tickets, rebuy_net, sell_legs
from data_provider import parse_sina_realtime_quote_text, request_get, to_sina_symbol


STATE = Path("output/intraday_push_state.json")
LOCK = Path("logs/intraday_push.lock")
ZONE_PUSH_CODES = {"002497", "002655", "002213"}


def is_zone_push(key: str, marker: dict) -> bool:
    code, _, kind = key.partition(":")
    return code in ZONE_PUSH_CODES and (kind in {"买", "卖", "早盘卖区", "已买退出卖区"}
                                      or kind in {"反弹压力", "回补"} and marker.get("live_zone") is True)


def load_notified(day: str) -> dict:
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state.get("notified", {}) if state.get("day") == day else {}


def old_buy_break(row: dict, marker: dict, now) -> bool:
    stamp = pd.to_datetime(marker.get("broken_at"), errors="coerce")
    structure = pd.to_datetime(row.get("走势确认时间"), errors="coerce")
    return bool(pd.notna(stamp) and timedelta(0) <= now - stamp < timedelta(minutes=20)
                and not (row.get("当前走势") == "偏弱" and pd.notna(structure)
                         and structure >= stamp + timedelta(minutes=5)))


def clock() -> datetime:
    return datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)


def is_alert_session(now: datetime) -> bool:
    hm = now.strftime("%H:%M")
    return now.weekday() < 5 and ("09:30" <= hm < "11:30" or "13:00" <= hm < "15:00")


def bounds(text: str) -> tuple[float, float]:
    low, _, high = str(text).partition("-")
    return safe_float(low), safe_float(high)


def find_alerts(levels: pd.DataFrame, decisions: pd.DataFrame, legs: dict, notified: dict,
                now: datetime, names: dict) -> list:
    if not is_alert_session(now) or "股票代码" not in levels or "股票代码" not in decisions:
        return []
    modes = decisions.drop_duplicates("股票代码", keep="last").set_index("股票代码").to_dict("index")
    alerts = []
    for row in levels.drop_duplicates("股票代码", keep="last").to_dict("records"):
        code = row["股票代码"]
        if code not in names or row.get("价格来源") != "实时行情":
            continue
        quote = pd.to_datetime(row.get("实时行情时间"), errors="coerce")
        expiry = pd.to_datetime(row.get("区间到期时间"), errors="coerce")
        if pd.isna(quote) or not timedelta(0) <= now - quote <= timedelta(minutes=2):
            continue
        bid, ask = safe_float(row.get("入区参考买一")), safe_float(row.get("回补参考卖一"))
        prices = {"买": ask, "卖": bid}
        quote_text = str(quote)
        for side, price in prices.items():
            key = f"{code}:{side}"
            seen = notified.get(key)
            active_band = bounds(row.get("买进区间" if side == "买" else "卖出区间", ""))
            if (seen and price > 0 and quote_text > seen["quote"]
                    and not seen["low"] <= price <= seen["high"] and not active_band[0] <= price <= active_band[1]):
                seen.setdefault("left_at", quote_text)
        leg = legs.get(code)
        rebuy_key = f"{code}:回补"
        net = None
        if leg and ask > 0 and f"{quote:%H:%M:%S}" >= leg[0]:
            net = rebuy_net(leg[1], ask, leg[2])
            seen = notified.get(rebuy_key)
            if seen and (seen["leg"] != list(leg) or quote_text > seen["quote"] and net[1] < 0.20):
                notified.pop(rebuy_key)
        if not leg:
            notified.pop(rebuy_key, None)
        decision = modes.get(code, {})
        paired = bool(row.get("刷新时间") and row["刷新时间"] == decision.get("区间计算时间"))
        buy_seen = notified.get(f"{code}:买", {})
        sent_buy = pd.to_datetime(buy_seen.get("quote"), errors="coerce")
        last_price = safe_float(row.get("当前价"))
        if (paired and pd.notna(sent_buy) and timedelta(0) < quote - sent_buy <= timedelta(minutes=20)
                and (0 < last_price < buy_seen.get("low", 0) or "失效" in str(row.get("板块风控", "")))
                and not buy_seen.get("broken_at")):
            buy_seen["broken_at"] = quote_text
        void_key = f"{code}:买区失效"
        broken = buy_seen.get("broken_at")
        if paired and old_buy_break(row, buy_seen, now) and notified.get(void_key, {}).get("broken_at") != broken:
            alerts.append((void_key, {"broken_at": broken}, quote + timedelta(minutes=2),
                           f"【原买区失效】{names[code]} {code}",
                           f"原推送买区 {buy_seen['low']:.2f}–{buy_seen['high']:.2f} 的条件已失效（{broken[-8:]}）。"
                           "旧计划停止参考；已成交与未成交请分开判断。新反弹压力不等于卖点，未下单。"))
        rebound = pd.to_datetime(row.get("反弹压力分钟"), errors="coerce")
        rebound_expiry = pd.to_datetime(row.get("反弹压力有效至"), errors="coerce")
        low, high = bounds(row.get("反弹压力观察区", ""))
        rebound_key = f"{code}:反弹压力"
        previous_rebound = notified.get(rebound_key, {})
        last_rebound = pd.to_datetime(previous_rebound.get("stamp"), errors="coerce")
        book_in = 0 < low <= bid <= high
        if (paired and 0 < low <= high and pd.notna(rebound) and pd.notna(rebound_expiry)
                and rebound <= quote and now < rebound_expiry and 0 < last_price <= high
                and (book_in or row.get("反弹压力触及") == "是")
                and (pd.isna(last_rebound) or rebound - last_rebound >= timedelta(minutes=3))):
            wording = f"买一 {bid:.2f} 进入观察区" if book_in else f"{rebound:%H:%M} 分钟线触及，当前买一未确认在区内"
            alerts.append((rebound_key, {"stamp": str(rebound), "live_zone": book_in}, min(rebound_expiry, quote + timedelta(minutes=2)),
                           f"【反弹压力观察】{names[code]} {code}",
                           f"观察区 {low:.2f}–{high:.2f}｜{wording}。不等于卖出信号，未下单。"))
        early_key = f"{code}:早盘卖区"
        early_seen = notified.get(early_key)
        early_stamp = pd.to_datetime(row.get("早盘卖区分钟时间"), errors="coerce")
        early_expiry = pd.to_datetime(row.get("早盘卖区有效至"), errors="coerce")
        low, high = bounds(row.get("早盘卖出观察区", ""))
        if paired and 0 < low <= high and bid > 0 and pd.notna(early_stamp) and pd.notna(early_expiry) and early_stamp <= quote and now < early_expiry:
            inside = low <= bid <= high
            if early_seen and not inside and quote_text > early_seen["quote"]:
                early_seen.setdefault("left_at", quote_text)
            if inside and not leg and (not early_seen or early_seen.get("left_at", quote_text) < quote_text):
                alerts.append((early_key, {"quote": quote_text}, early_expiry,
                               f"【早盘卖出观察】{names[code]} {code}｜买一进入观察区",
                               f"买一 {bid:.2f}｜自动观察区 {low:.2f}–{high:.2f}｜行情 {quote:%H:%M:%S}\n"
                               "开盘反弹到价，不代表反弹结束，未下单。"))
        retest_stamp = pd.to_datetime(row.get("开盘冲高未站稳时间"), errors="coerce")
        retest_expiry = pd.to_datetime(row.get("开盘冲高提醒有效至"), errors="coerce")
        retest_key = f"{code}:开盘二次冲高未站稳"
        if (paired and retest_key not in notified and pd.notna(retest_stamp) and pd.notna(retest_expiry)
                and retest_stamp.date() == now.date() and retest_stamp <= quote and now < retest_expiry):
            limit = min(retest_expiry, quote + timedelta(minutes=2))
            alerts.append((retest_key, {"quote": quote_text}, limit,
                           f"【开盘观察】{names[code]} {code}｜二次冲高未站稳",
                           f"{retest_stamp:%H:%M}｜前高 {safe_float(row.get('开盘前高参考')):.2f}"
                           f"｜当分钟收 {safe_float(row.get('开盘冲高收价')):.2f}\n仅提示回落，不是卖出或回补指令。"))
        if (not paired
                or pd.isna(expiry) or now >= expiry or decision.get("卖点信号") in {"止损", "清仓"}):
            continue
        timeframe = f"行情：{quote:%H:%M:%S}｜有效至：{expiry:%H:%M:%S}"
        send_until = min(expiry, quote + timedelta(minutes=2))
        opening_state = row.get("开盘承接状态")
        if opening_state in {OPENING_CAUTION, OPENING_CONFIRMED}:
            stamp = pd.to_datetime(row.get("开盘承接时间"), errors="coerce")
            until = pd.to_datetime(row.get("开盘承接有效至"), errors="coerce")
            key = f"{code}:开盘:{opening_state}"
            if pd.notna(stamp) and pd.notna(until) and stamp.date() == now.date() and stamp <= quote and now < until and key not in notified:
                limit = min(until, send_until)
                context = "已登记卖出：回落预期要重看，不是追回指令。" if leg else "尚未卖出：暂停机械执行旧卖区。"
                alerts.append((key, {"quote": quote_text}, limit,
                               f"【开盘观察】{names[code]} {code}｜{opening_state}",
                               f"确认时间 {stamp:%H:%M}｜前高 {safe_float(row.get('开盘承接前高')):.2f}"
                               f"｜分时均价 {safe_float(row.get('开盘承接均价')):.2f}\n"
                               f"{context}\n行情 {quote:%H:%M:%S}｜有效至 {limit:%H:%M:%S}，未下单。"))
        if leg:
            repair = pd.to_datetime(f"{now.date()} {row.get('修复确认时间', '')}", errors="coerce") if row.get("修复确认时间") else pd.NaT
            sold = pd.Timestamp(f"{now.date()} {leg[0]}")
            regular_rebuy = (net and net[1] >= 0.20 and pd.notna(repair) and sold <= repair <= quote
                             and now - repair < timedelta(minutes=15))
            if regular_rebuy and rebuy_key not in notified:
                buy_low, buy_high = bounds(row.get("买进区间", ""))
                live_zone = (0 < buy_low <= ask <= buy_high and not row.get("买入拦截依据")
                             and decision.get("卖点信号") != "减仓" and row.get("区间类型") != "观察区间")
                label = "进入回补买区" if live_zone else "回补观察"
                band_text = f"｜买区 {buy_low:.2f}–{buy_high:.2f}" if live_zone else ""
                alerts.append((rebuy_key, {"quote": quote_text, "leg": list(leg), "live_zone": live_zone}, send_until,
                               f"【日内T｜{label}】{names[code]} {code}",
                               f"卖一：{ask:.2f} 元{band_text}｜回踩守住：{repair:%H:%M}\n"
                               f"扣费及估算滑点后净价差：{net[1]:+.2f}%\n{timeframe}\n仅提醒，未下单。"))
            restore = restoration_zone(row, leg[0], now, quote, ask) if net and not regular_rebuy else None
            restore_key = f"{code}:恢复底仓"
            if restore and ask <= restore[1] and notified.get(restore_key, {}).get("leg") != list(leg):
                low, cap, restore_expiry = restore
                alerts.append((restore_key, {"leg": list(leg)}, min(send_until, restore_expiry),
                               f"【日内T｜恢复底仓观察】{names[code]} {code}",
                               f"突破后守住 {low:.2f}｜恢复参考 {low:.2f}–{cap:.2f}｜卖一 {ask:.2f} 元\n"
                               f"按登记股数估算，扣费及滑点后净价差 {net[1]:+.2f}%\n"
                               f"{timeframe}\n这不是低价回补；超上限不追。仅提醒，未下单。"))
            watch_key = f"{code}:旧卖区失效"
            if (restore and ask > restore[1] and notified.get(watch_key, {}).get("leg") != list(leg)
                    and notified.get(restore_key, {}).get("leg") != list(leg)):
                low, cap, restore_expiry = restore
                alerts.append((watch_key, {"leg": list(leg)}, min(send_until, restore_expiry),
                               f"【日内T｜旧卖区失效】{names[code]} {code}",
                               f"突破后守住 {low:.2f}｜旧卖区失效，卖一 {ask:.2f} 已超 {cap:.2f}，不追。\n"
                               f"若回踩至 {low:.2f}–{cap:.2f} 且仍有效，再提醒。\n{timeframe}\n仅提醒，未下单。"))
            continue
        path = decision.get("推荐模式")
        if path not in {"先买后卖", "先卖后买"} or row.get("区间类型") == "观察区间":
            continue
        side = "买" if path == "先买后卖" else "卖"
        waiting = decision.get("执行状态") == f"等待价格进入{side}区" and decision.get("3分钟确认") == ("止跌确认" if side == "买" else "滞涨确认")
        if decision.get("执行状态") != f"可执行：{path}" and not waiting:
            continue
        if side == "买" and (str(row.get("买入拦截依据") or "").strip() or decision.get("卖点信号") == "减仓"):
            continue
        if side == "卖" and (sell_zone_void(row) or old_buy_break(row, buy_seen, now)):
            continue
        band = row.get("买进区间" if side == "买" else "卖出区间", "")
        low, high = bounds(band)
        price = prices[side]
        key = f"{code}:{side}"
        seen = notified.get(key)
        if (seen and (not seen.get("left_at") or quote_text <= seen["left_at"])) or not 0 < low <= price <= high:
            continue
        other = row.get("卖出区间" if side == "买" else "买进区间", "-")
        follow = f"到 {other} 再确认卖出" if side == "买" else f"回落至 {other} 后重新确认，不视为自动买回"
        alerts.append((key, {"low": low, "high": high, "quote": quote_text}, send_until,
                       f"【日内T｜进入确认{side}区】{names[code]} {code}",
                       f"{'卖一' if side == '买' else '买一'}：{price:.2f} 元｜确认{side}区：{low:.2f}–{high:.2f} 元\n"
                       f"当前路径：{path}｜确认依据：{decision.get('3分钟确认', '')}\n{timeframe}\n"
                       f"后续观察：{follow}。\n仅提醒，未下单。"))
    return alerts


def save_state(day: str, notified: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps({"day": day, "notified": notified}, ensure_ascii=False), encoding="utf-8")
    temp.replace(STATE)


def fast_quotes() -> dict:
    symbols = {to_sina_symbol(code): code for code in ZONE_PUSH_CODES}
    response = request_get("https://hq.sinajs.cn/list=" + ",".join(symbols), timeout=3)
    quotes = {}
    for line in response.text.splitlines():
        code = symbols.get(line.split("=", 1)[0].strip().removeprefix("var hq_str_"))
        if code:
            try:
                quotes[code] = parse_sina_realtime_quote_text(line, code)
            except ValueError:
                continue
    return quotes


def overlay_quote(row: dict, quote: dict, now) -> dict | None:
    original = pd.to_datetime(row.get("实时行情时间"), errors="coerce")
    stamp = pd.to_datetime(f"{quote.get('行情日期', '')} {quote.get('行情时间', '')}", errors="coerce")
    if (not quote.get("实时报价有效") or pd.isna(stamp) or pd.isna(original)
            or stamp.date() != original.date() or stamp < original or not timedelta(0) <= now - stamp <= timedelta(seconds=12)):
        return None
    return {**row, "实时行情时间": str(stamp), "当前价": quote.get("最新价"),
            "入区参考买一": quote.get("买一"), "回补参考卖一": quote.get("卖一")}


def ticket_alert(code, name, ticket, row, notified, now):
    key = f"{code}:已买退出卖区"
    target, bid = safe_float(ticket.get("target")), safe_float(row.get("入区参考买一"))
    stamp = pd.to_datetime(row.get("实时行情时间"), errors="coerce")
    entered = pd.to_datetime(ticket.get("stamp"), errors="coerce")
    if (pd.notna(stamp) and pd.notna(entered) and stamp >= entered
            and (0 < safe_float(row.get("当前价")) < safe_float(ticket.get("floor")) or "失效" in str(row.get("板块风控", "")))):
        notified[f"{code}:跟踪失效"] = {"ticket": ticket["stamp"]}
    if notified.get(f"{code}:跟踪失效", {}).get("ticket") == ticket.get("stamp"):
        return None
    if (not 0 < target <= bid or not ticket.get("sellable") or pd.isna(stamp) or pd.isna(entered)
            or stamp < entered or not timedelta(0) <= now - stamp <= timedelta(seconds=12)
            or notified.get(key, {}).get("ticket") == ticket.get("stamp")):
        return None
    return (key, {"ticket": ticket["stamp"]}, stamp + timedelta(seconds=12),
            f"【跟踪卖区到价】{name} {code}",
            f"买一 {bid:.2f}｜登记时退出观察 {target:.2f}｜你登记的可卖数量 {ticket['sellable']} 股。未下单。")


def run(*, fast: bool = False) -> None:
    now = clock()
    if not is_alert_session(now):
        return
    settings = pushplus_config()
    if not settings.get("enabled", True) or not str(settings.get("token") or "").strip():
        return
    quotes = fast_quotes() if fast else {}
    now = clock()
    if not is_alert_session(now):
        return
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        day = now.date().isoformat()
        notified = load_notified(day)
        levels = pd.read_csv("output/opening_levels.csv", dtype={"股票代码": str}, keep_default_na=False)
        decisions = pd.read_csv("output/t_mode_decision.csv", dtype={"股票代码": str}, keep_default_na=False)
        names = fixed_holding_name_map()
        tickets = buy_tickets(day)
        if fast:
            rows = [updated for row in levels.to_dict("records") if row.get("股票代码") in quotes
                    if (updated := overlay_quote(row, quotes[row["股票代码"]], now)) is not None]
            levels = pd.DataFrame(rows)
            if not rows:
                return
        alerts = find_alerts(levels, decisions, sell_legs(day), notified, now, names)
        def replaced_by_ticket(key):
            code, _, kind = key.partition(":")
            ticket = tickets.get(code)
            return ticket and (kind in {"买", "回补"} or ticket.get("target") and kind in {"卖", "早盘卖区", "反弹压力"})

        alerts = [alert for alert in alerts if not replaced_by_ticket(alert[0])]
        if fast:
            for row in rows:
                code = row["股票代码"]
                if code in tickets:
                    alert = ticket_alert(code, names[code], tickets[code], row, notified, now)
                    if alert:
                        alerts.append(alert)
        save_state(day, notified)
        for key, marker, expiry, title, body in alerts:
            if not is_zone_push(key, marker):
                continue
            if fast:
                code = key.split(":", 1)[0]
                item = quotes[code]
                stamp = pd.Timestamp(f"{item['行情日期']} {item['行情时间']}")
                expiry = min(expiry, stamp + timedelta(seconds=12))
            current = clock()
            if current >= expiry or not is_alert_session(current):
                continue
            if send_pushplus_message(title, body, "txt", timeout=4):
                notified[key] = marker
                save_state(day, notified)


if __name__ == "__main__":
    if "--fast" not in sys.argv:
        run()
    else:
        parent = os.getppid()
        while parent > 1 and os.getppid() == parent:
            started = time.monotonic()
            try:
                run(fast=True)
            except (OSError, ValueError, sqlite3.Error) as exc:
                print(f"快速报价暂不可用：{type(exc).__name__}")
            time.sleep(max(0.5, 6 - (time.monotonic() - started)))
