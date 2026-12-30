"""Send two decision summaries without holding up the market refresh loop."""
from datetime import datetime, timedelta
import fcntl
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from common import normalize_code, safe_float
from data_provider import get_stock_realtime_quote
from mobile_push import pushplus_config, send_pushplus_message
from report_generator import (FINAL_WATCHLIST_FILE, MAX_TRADE_COUNT, build_plan_row,
                              filter_trade_pool_by_market, rank_plan_candidates)
from sell_signal_engine import CONFIG as SELL_RULES
from sell_signal_engine import MARKET_ENV_FILE, build_sell_signal_row, load_market_environment


CHINA = ZoneInfo("Asia/Shanghai")
HISTORY = Path("history")
STATE = Path("logs")
WINDOWS = {"am": ("09:40", "10:00"), "pm": ("14:35", "15:50")}


def clock() -> datetime:
    return datetime.now(CHINA).replace(tzinfo=None)


def window(now: datetime) -> str:
    hm = now.strftime("%H:%M")
    return next((name for name, (start, stop) in WINDOWS.items() if start <= hm <= stop), "") if now.weekday() < 5 else ""


def already_sent(slot: str, day: str) -> bool:
    marker = STATE / f"daily-plan-push-{slot}.done"
    return marker.exists() and marker.read_text(encoding="utf-8").strip() == day


def read_watchlist(path: Path, day: str) -> pd.DataFrame | None:
    try:
        frame = pd.read_csv(path, dtype={"股票代码": str}, keep_default_na=False)
    except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError):
        return None
    if not {"确认日期", "股票代码", "隔夜建议等级"} <= set(frame):
        return None
    return frame if not frame.empty and frame["确认日期"].eq(day).all() else None


def past_watchlist(now: datetime) -> tuple[str, pd.DataFrame] | None:
    for offset in range(1, 11):
        day = (now.date() - timedelta(days=offset)).isoformat()
        for path in (HISTORY / day / FINAL_WATCHLIST_FILE.name, FINAL_WATCHLIST_FILE):
            frame = read_watchlist(path, day)
            if frame is not None:
                return day, frame
    return None


def quote_time(quote: dict, now: datetime):
    stamp = pd.to_datetime(f"{quote.get('行情日期', '')} {quote.get('行情时间', '')}", errors="coerce")
    if (not quote.get("实时报价有效") or pd.isna(stamp) or stamp.date() != now.date()
            or safe_float(quote.get("最新价")) <= 0 or stamp > now):
        return None
    if now.strftime("%H:%M") >= "15:00" and not "14:57" <= stamp.strftime("%H:%M") <= "15:00":
        return None
    if now.strftime("%H:%M") < "15:00" and now - stamp > timedelta(minutes=3):
        return None
    return stamp


def sell_lines(prior: pd.DataFrame, market: dict) -> list[str]:
    candidates = prior[prior["隔夜建议等级"].isin(["A", "B"])].copy()
    if candidates.empty:
        return ["上一批无 A/B 候选。"]
    if "最终评分" in candidates:
        candidates["最终评分"] = pd.to_numeric(candidates["最终评分"], errors="coerce")
        candidates = candidates.sort_values("最终评分", ascending=False)
    lines = []
    for _, row in candidates.drop_duplicates("股票代码").head(8).iterrows():
        code = normalize_code(row["股票代码"])
        quote = get_stock_realtime_quote(code)
        stamp = quote_time(quote, clock())
        signal = build_sell_signal_row(row, market, quote=quote, quote_as_of=stamp) if stamp is not None else None
        name = row.get("股票名称", code)
        if signal is None:
            lines.append(f"{name} {code}｜行情不足，不给卖出判断")
            continue
        ref = signal["参考价"]
        risk, target_1, target_2 = (SELL_RULES[key] for key in ("stop_loss", "take_profit_1", "take_profit_2"))
        lines.append(f"{name} {code}｜{signal['卖出信号']}｜现价 {signal['当前价']:.2f}（{stamp:%H:%M:%S}）\n"
                     f"计划参考 {ref:.2f}｜风险 {ref * (1 + risk / 100):.2f}｜止盈观察 {ref * (1 + target_1 / 100):.2f}/{ref * (1 + target_2 / 100):.2f}\n"
                     f"{signal['卖出理由']}")
    return lines


def buy_lines(today: pd.DataFrame, market: dict) -> list[str]:
    if market.get("市场环境") in {"", "未知", None}:
        return ["市场环境未确认，不给买入方案。"]
    if market.get("是否允许隔夜") == "否":
        return ["当前市场不允许隔夜，不给新开仓候选。"]
    eligible = filter_trade_pool_by_market(rank_plan_candidates(today), market)
    lines = []
    for _, row in eligible.sort_values("最终评分", ascending=False).drop_duplicates("股票代码").head(MAX_TRADE_COUNT).iterrows():
        plan = build_plan_row(row)
        code = plan["股票代码"]
        quote = get_stock_realtime_quote(code)
        current = clock()
        stamp = quote_time(quote, current)
        prefix = f"{plan['股票名称']} {code}（{plan['隔夜等级']}）"
        if stamp is None:
            lines.append(f"{prefix}｜行情不足，不给买入判断")
            continue
        ask = safe_float(quote.get("卖一"))
        price = safe_float(quote["最新价"])
        # Keep the plan anchor independent of the quote used to test whether it was reached.
        band, stop = plan["参考低吸区间"], plan["止损价"]
        low, _, high = band.partition(" - ")
        if current.strftime("%H:%M") >= "15:00":
            status = "已收盘，区间仅作复盘"
        elif not 0 < safe_float(low) <= safe_float(high) or ask <= 0:
            status = "缺少有效低吸区或卖一，先等"
        elif ask <= safe_float(stop) or ask < safe_float(low):
            status = "低于参考区或风险线，先不接"
        elif ask > safe_float(high):
            status = "高于买区，不追"
        else:
            status = "已入参考区，仍需确认止跌"
        lines.append(f"{prefix}｜{status}\n行情 {stamp:%H:%M:%S}｜现价 {price:.2f}｜低吸参考 {band}｜风险参考 {stop}")
    return lines or ["系统未筛出符合当前市场条件的买入候选。"]


def run() -> None:
    now = clock()
    slot = window(now)
    if not slot:
        return
    marker = STATE / f"daily-plan-push-{slot}.done"
    day = now.date().isoformat()
    if already_sent(slot, day):
        return
    settings = pushplus_config()
    if not settings.get("enabled", True) or not str(settings.get("token") or "").strip():
        return
    if quote_time(get_stock_realtime_quote("600519"), clock()) is None:
        return
    prior = past_watchlist(now)
    market = load_market_environment()
    market_stamp = datetime.fromtimestamp(MARKET_ENV_FILE.stat().st_mtime, CHINA).replace(tzinfo=None) if MARKET_ENV_FILE.exists() else None
    if market_stamp is None or market_stamp.date() != now.date() or market_stamp.strftime("%H:%M") < ("09:25" if slot == "am" else "14:00"):
        return
    today = read_watchlist(FINAL_WATCHLIST_FILE, day) if slot == "pm" else None
    if slot == "pm" and today is None and now.strftime("%H:%M") < "15:45":
        return
    lines = [f"{day}｜候选不等于实际持仓；卖出参考非你的成交成本。", "", "一、隔日T卖出方案"]
    if prior:
        lines.extend([f"筛选批次：{prior[0]}", *sell_lines(prior[1], market)])
    else:
        lines.append("缺少历史筛选快照，不给卖出方案。")
    if today is not None:
        lines.extend(["", "二、当日买入方案（当日筛选区间＋当前行情比价）", *buy_lines(today, market)])
    elif slot == "pm":
        lines.extend(["", "二、当日买入方案", "当日筛选缺失，不拿旧批次补推。"])
    finished = clock()
    if window(finished) != slot or finished.date() != now.date():
        return
    after_close = finished.strftime("%H:%M") >= "15:00"
    if after_close and now.strftime("%H:%M") < "15:00":
        return
    title = "隔日T｜早盘卖出方案" if slot == "am" else "隔日T｜下午卖出与买入方案"
    title += "（盘后复盘）" if after_close else ""
    if send_pushplus_message(title, "\n\n".join(lines) + "\n\n不自动下单。", "txt", timeout=6):
        STATE.mkdir(parents=True, exist_ok=True)
        temp = marker.with_suffix(".tmp")
        temp.write_text(day, encoding="utf-8")
        temp.replace(marker)


if __name__ == "__main__":
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "daily-plan-push.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            run()
