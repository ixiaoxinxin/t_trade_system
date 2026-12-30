# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from breakout_reentry import breakout_factor
from intraday_zone_status import stamp_zones, upside_watch
from opening_acceptance import opening_acceptance, opening_failed_retest, opening_sell_watch
from intraday_volume_watch import volume_watch
from common import load_yaml_config, normalize_code, safe_float
from commodity_guidance import apply_commodity_guidance, linked_symbols, load_commodity_guidance, load_sector_map
from daily_price_map import blend_execution_with_daily_map, build_daily_price_map
from data_provider import get_all_stocks, get_stock_daily, get_stock_minute, get_stock_minute_sina, get_stock_realtime_quote
from intraday_market_gate import SECTOR_CODES, market_t_gate, sector_minutes, sector_pressure
from fixed_holdings import FIXED_HOLDINGS
from intraday_recovery import buy_veto, rebound_pressure, recovery_snapshot
from intraday_structure import current_structure
from weak_stock import low_rebound_watch, sector_ticks, weak_observations
from llm_labeler import load_local_env
from opening_repair import load_opening_repair, opening_repair, record_opening_repair
from personal_t_calibration import apply_personal_calibration, load_personal_profile


OUTPUT_CSV = Path("output/opening_levels.csv")
OUTPUT_MD = Path("output/opening_levels.md")
API_USAGE_CSV = Path("output/opening_levels_api_usage.csv")

DEFAULT_CONFIG = {
    "llm_labeling": {
        "enabled": False,
        "provider_priority": ["deepseek"],
        "request_timeout_seconds": 20,
        "providers": {
            "deepseek": {
                "api_key_env": "DEEPSEEK_API_KEY",
                "base_url": "https://api.deepseek.com/chat/completions",
                "model": "deepseek-chat",
                "input_price_cny_per_million": 1.95,
                "output_price_cny_per_million": 7.95,
            }
        },
    },
    "opening_levels": {
        "ai_enabled": True,
        "provider": "deepseek",
        "prompt_version": "opening-levels-v2.0",
        "max_ai_stocks": 4,
    },
}


def read_csv(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    return pd.read_csv(path, dtype={"股票代码": str, "stock_code": str})


def standardize_daily(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    result = df.rename(columns={
        "日期": "date",
        "开盘": "open",
        "最高": "high",
        "最低": "low",
        "收盘": "close",
        "成交量": "volume",
        "成交额": "amount",
    }).copy()
    for col in ["open", "high", "low", "close", "volume", "amount"]:
        if col in result.columns:
            result[col] = pd.to_numeric(result[col], errors="coerce")
    if "date" in result.columns:
        result["date"] = pd.to_datetime(result["date"], errors="coerce")
    return result.dropna(subset=["date", "open", "high", "low", "close"]).sort_values("date").reset_index(drop=True)


def standardize_minute(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    result = df.rename(columns={
        "时间": "datetime",
        "日期": "datetime",
        "收盘": "close",
        "最新价": "close",
        "最高": "high",
        "最低": "low",
        "开盘": "open",
        "成交量": "volume",
        "成交额": "amount",
    }).copy()
    for col in ["open", "high", "low", "close", "volume", "amount"]:
        if col in result.columns:
            result[col] = pd.to_numeric(result[col], errors="coerce")
    if "datetime" in result.columns:
        result["datetime"] = pd.to_datetime(result["datetime"], errors="coerce")
    return result.dropna(subset=["datetime", "close"]).sort_values("datetime").reset_index(drop=True)


def latest_completed_daily(daily_df: pd.DataFrame, quote_date: str = "") -> pd.Series | None:
    if daily_df.empty:
        return None
    if quote_date:
        current_date = pd.to_datetime(quote_date, errors="coerce")
        if pd.notna(current_date):
            prior = daily_df[daily_df["date"].dt.date < current_date.date()].copy()
            if not prior.empty:
                return prior.iloc[-1]
    return daily_df.iloc[-1]


def calculate_atr(daily_df: pd.DataFrame, window: int = 14) -> float:
    if daily_df.empty:
        return 0.0
    df = daily_df.copy()
    df["prev_close"] = df["close"].shift(1)
    ranges = pd.concat([
        df["high"] - df["low"],
        (df["high"] - df["prev_close"]).abs(),
        (df["low"] - df["prev_close"]).abs(),
    ], axis=1).max(axis=1)
    value = ranges.tail(window).mean()
    return safe_float(value)


def first_minute_open(minute_df: pd.DataFrame) -> float:
    if minute_df.empty:
        return 0.0
    latest_date = minute_df["datetime"].dt.date.max()
    today_df = minute_df[minute_df["datetime"].dt.date.eq(latest_date)].copy()
    if today_df.empty:
        return 0.0
    return safe_float(today_df.iloc[0].get("open", today_df.iloc[0].get("close", 0)))


def today_minute_stats(minute_df: pd.DataFrame, quote_date: str = "") -> dict[str, Any]:
    empty = {
        "morning_high": 0.0,
        "morning_low": 0.0,
        "day_high": 0.0,
        "day_low": 0.0,
        "recent_high": 0.0,
        "recent_low": 0.0,
        "minute_vwap": 0.0,
        "latest_minute": "",
        "minute_rows": 0,
    }
    if minute_df.empty:
        return empty

    target_date = pd.to_datetime(quote_date, errors="coerce")
    latest_date = minute_df["datetime"].dt.date.max()
    if pd.notna(target_date):
        latest_date = target_date.date()
    today_df = minute_df[minute_df["datetime"].dt.date.eq(latest_date)].copy()
    if today_df.empty:
        return empty

    first_15 = today_df.head(15)
    recent = today_df.tail(20)
    high_col = "high" if "high" in today_df.columns else "close"
    low_col = "low" if "low" in today_df.columns else "close"
    minute_vwap = safe_float(today_df["close"].mean())
    if "volume" in today_df.columns:
        volume = pd.to_numeric(today_df["volume"], errors="coerce").fillna(0)
        if volume.sum() > 0:
            minute_vwap = safe_float((today_df["close"] * volume).sum() / volume.sum())

    return {
        "morning_high": safe_float(first_15[high_col].max()),
        "morning_low": safe_float(first_15[low_col].min()),
        "day_high": safe_float(today_df[high_col].max()),
        "day_low": safe_float(today_df[low_col].min()),
        "recent_high": safe_float(recent[high_col].max()),
        "recent_low": safe_float(recent[low_col].min()),
        "minute_vwap": minute_vwap,
        "latest_minute": str(today_df["datetime"].max()),
        "minute_rows": len(today_df),
    }


def trading_progress(current: pd.Timestamp) -> float:
    """Return elapsed A-share trading-session progress in the range (0, 1]."""
    minute = current.hour * 60 + current.minute
    morning_start = 9 * 60 + 30
    morning_end = 11 * 60 + 30
    afternoon_start = 13 * 60
    afternoon_end = 15 * 60
    if minute <= morning_start:
        elapsed = 1
    elif minute <= morning_end:
        elapsed = minute - morning_start
    elif minute < afternoon_start:
        elapsed = 120
    elif minute <= afternoon_end:
        elapsed = 120 + minute - afternoon_start
    else:
        elapsed = 240
    return min(1.0, max(1 / 240, elapsed / 240))


def calculate_volume_indicators(
    minute_df: pd.DataFrame,
    daily_df: pd.DataFrame,
    quote_date: str = "",
) -> dict[str, Any]:
    """Compare price location, same-time volume and volume-weighted direction."""
    result = {
        "rvol": 0.0,
        "vdi": 0.0,
        "volume_weight": 0.0,
        "volume_label": "量能基准不足，方向仅参考",
        "volume_basis": "无可用量能基准",
        "volume_samples": 0,
    }
    if minute_df.empty or "datetime" not in minute_df.columns or "volume" not in minute_df.columns:
        return result

    work = minute_df.copy()
    work["datetime"] = pd.to_datetime(work["datetime"], errors="coerce")
    work["volume"] = pd.to_numeric(work["volume"], errors="coerce").fillna(0)
    work["close"] = pd.to_numeric(work.get("close", 0), errors="coerce")
    work = work.dropna(subset=["datetime", "close"]).sort_values("datetime")
    if work.empty:
        return result

    requested_date = pd.to_datetime(quote_date, errors="coerce")
    target_date = requested_date.date() if pd.notna(requested_date) else work["datetime"].dt.date.max()
    today = work[work["datetime"].dt.date.eq(target_date)].copy()
    if today.empty:
        return result

    latest_time = today["datetime"].max().time()
    current_volume = float(today["volume"].sum())
    historical = work[work["datetime"].dt.date.lt(target_date)].copy()
    historical = historical[historical["datetime"].dt.time.le(latest_time)]
    samples = historical.groupby(historical["datetime"].dt.date)["volume"].sum().tail(20)
    baseline = float(samples.mean()) if not samples.empty else 0.0
    basis = f"近{len(samples)}日同时段均量" if baseline > 0 else ""

    if baseline <= 0 and not daily_df.empty and "volume" in daily_df.columns:
        daily = daily_df.copy()
        daily["date"] = pd.to_datetime(daily.get("date"), errors="coerce")
        daily["volume"] = pd.to_numeric(daily["volume"], errors="coerce").fillna(0)
        completed = daily[daily["date"].dt.date.lt(target_date)]["volume"].tail(20)
        completed = completed[completed.gt(0)]
        if not completed.empty:
            baseline = float(completed.mean()) * trading_progress(today["datetime"].max())
            samples = completed
            basis = f"近{len(completed)}日均量按交易进度折算"

    rvol = current_volume / baseline if baseline > 0 else 0.0
    if rvol > 10:
        rvol = 0.0
        basis = "量能单位不一致，暂不参与判断"

    recent = today.tail(20)
    returns = recent["close"].pct_change().fillna(0)
    weighted_move = returns * recent["volume"]
    denominator = float((returns.abs() * recent["volume"]).sum())
    vdi = float(weighted_move.sum() / denominator) if denominator > 0 else 0.0
    vdi = min(1.0, max(-1.0, vdi))
    volume_weight = 0.10 + 0.25 * min(rvol / 1.5, 1.0) if rvol > 0 else 0.0

    if rvol <= 0:
        label = "量能基准不足，方向仅参考"
    elif rvol < 0.7:
        label = "缩量，区间可信度下调"
    elif rvol >= 1.2 and vdi > 0.25:
        label = "放量承接偏强"
    elif rvol >= 1.2 and vdi < -0.25:
        label = "放量抛压偏强"
    elif vdi > 0.25:
        label = "承接偏强"
    elif vdi < -0.25:
        label = "抛压偏强"
    else:
        label = "量价方向均衡"

    return {
        "rvol": round(rvol, 2),
        "vdi": round(vdi, 2),
        "volume_weight": round(volume_weight, 3),
        "volume_label": label,
        "volume_basis": basis or "无可用量能基准",
        "volume_samples": int(len(samples)),
    }


def calculate_intraday_trend(minute_df: pd.DataFrame, quote_date: str = "") -> dict[str, Any]:
    """Classify whether intraday price has stopped falling before a T buyback."""
    empty = {
        "trend_state": "数据不足",
        "slope_pct": 0.0,
        "vwap_deviation_pct": 0.0,
        "lower_low": False,
        "trend_gate": "仅参考",
    }
    if minute_df.empty or "datetime" not in minute_df.columns or "close" not in minute_df.columns:
        return empty

    work = minute_df.copy()
    work["datetime"] = pd.to_datetime(work["datetime"], errors="coerce")
    work["close"] = pd.to_numeric(work["close"], errors="coerce")
    if "volume" in work.columns:
        work["volume"] = pd.to_numeric(work["volume"], errors="coerce").fillna(0)
    else:
        work["volume"] = 0
    work = work.dropna(subset=["datetime", "close"]).sort_values("datetime")
    if work.empty:
        return empty

    requested_date = pd.to_datetime(quote_date, errors="coerce")
    target_date = requested_date.date() if pd.notna(requested_date) else work["datetime"].dt.date.max()
    today = work[work["datetime"].dt.date.eq(target_date)].copy()
    if len(today) < 10:
        return empty

    recent = today.tail(20)
    closes = recent["close"].astype(float).tolist()
    x_mean = (len(closes) - 1) / 2
    y_mean = sum(closes) / len(closes)
    denominator = sum((index - x_mean) ** 2 for index in range(len(closes)))
    slope = sum((index - x_mean) * (value - y_mean) for index, value in enumerate(closes)) / denominator
    slope_pct = slope / y_mean * 100 if y_mean > 0 else 0.0

    total_volume = float(today["volume"].sum())
    vwap = float((today["close"] * today["volume"]).sum() / total_volume) if total_volume > 0 else float(today["close"].mean())
    current = float(today.iloc[-1]["close"])
    vwap_deviation = (current / vwap - 1) * 100 if vwap > 0 else 0.0
    previous_low = float(recent.iloc[-10:-5]["close"].min())
    latest_low = float(recent.iloc[-5:]["close"].min())
    lower_low = latest_low < previous_low * 0.999

    if current < vwap * 0.995:
        state = "低位修复" if slope_pct > 0.01 and not lower_low else "下行"
    elif current >= vwap * 0.998 and slope_pct > 0.01 and not lower_low:
        state = "回升"
    elif slope_pct >= -0.005 and not lower_low:
        state = "止跌"
    else:
        state = "震荡"

    gate = "允许低吸确认" if state in {"止跌", "回升"} else "禁止低吸，等待止跌"
    return {
        "trend_state": state,
        "slope_pct": round(slope_pct, 3),
        "vwap_deviation_pct": round(vwap_deviation, 2),
        "lower_low": lower_low,
        "trend_gate": gate,
    }


def build_intraday_levels(
    *,
    current_price: float,
    day_high: float,
    day_low: float,
    recent_high: float,
    recent_low: float,
    minute_vwap: float,
    atr: float = 0.0,
    minimum_range_pct: float = 0.008,
    atr_weight: float = 0.12,
) -> dict[str, float]:
    if current_price <= 0 or day_high <= 0 or day_low <= 0:
        return {key: 0.0 for key in ["support", "pressure", "buy_low", "buy_high", "sell_low", "sell_high"]}

    intraday_range = max(
        day_high - day_low,
        current_price * minimum_range_pct,
        atr * atr_weight,
    )
    support_candidates = [
        value for value in [day_low, recent_low, minute_vwap - intraday_range * 0.12]
        if 0 < value <= current_price
    ]
    support = max(day_low, max(support_candidates) if support_candidates else current_price * 0.994)
    support = min(support, current_price * 0.998)

    pressure_candidates = [
        value for value in [day_high, recent_high, minute_vwap + intraday_range * 0.15]
        if value >= current_price
    ]
    pressure = min(pressure_candidates) if pressure_candidates else current_price + intraday_range * 0.35
    pressure = max(pressure, current_price * 1.003)

    buy_low = max(day_low, support - intraday_range * 0.08)
    buy_high = min(current_price * 0.998, support + intraday_range * 0.08)
    minimum_t_spread = max(0.01, current_price * 0.006)
    sell_low = max(current_price * 1.002, pressure - intraday_range * 0.06, buy_high + minimum_t_spread)
    sell_high = max(pressure + intraday_range * 0.06, sell_low + intraday_range * 0.08)

    buy_low = round(buy_low, 2)
    buy_high = max(round(buy_high, 2), buy_low + 0.01)
    sell_low = max(round(sell_low, 2), round(buy_high + minimum_t_spread, 2))
    sell_high = max(round(sell_high, 2), sell_low + 0.01)

    return {
        "support": round(support, 2),
        "pressure": round(pressure, 2),
        "buy_low": round(min(buy_low, buy_high), 2),
        "buy_high": round(max(buy_low, buy_high), 2),
        "sell_low": round(min(sell_low, sell_high), 2),
        "sell_high": round(max(sell_low, sell_high), 2),
    }


def calculate_multi_timeframe_levels(
    minute_df: pd.DataFrame,
    quote_date: str,
    current_price: float,
    atr: float,
    day_levels: dict[str, float],
) -> dict[str, Any]:
    """Build 1-minute impulse plus 5/15/30-minute execution zones."""
    empty = {
        "1分钟涨跌": 0.0,
        "1分钟状态": "数据不足",
        "5分钟趋势": "数据不足",
        "5分钟买进区间": "",
        "5分钟卖出区间": "",
        "15分钟趋势": "数据不足",
        "15分钟买进区间": "",
        "15分钟卖出区间": "",
        "30分钟趋势": "数据不足",
        "30分钟买进区间": "",
        "30分钟卖出区间": "",
        "周期一致性": "0/3",
        "多周期结论": "数据不足",
        "综合执行提示": "等待分钟行情",
        "分钟最新时间": "",
        "levels": day_levels,
    }
    if minute_df.empty or "datetime" not in minute_df.columns or "close" not in minute_df.columns:
        return empty

    work = minute_df.copy()
    work["datetime"] = pd.to_datetime(work["datetime"], errors="coerce")
    for column in ["open", "high", "low", "close", "volume"]:
        if column in work.columns:
            work[column] = pd.to_numeric(work[column], errors="coerce")
    work = work.dropna(subset=["datetime", "close"]).sort_values("datetime")
    if work.empty:
        return empty

    requested_date = pd.to_datetime(quote_date, errors="coerce")
    target_date = requested_date.date() if pd.notna(requested_date) else work["datetime"].dt.date.max()
    today = work[work["datetime"].dt.date.eq(target_date)].copy()
    if today.empty:
        return empty

    current = current_price if current_price > 0 else safe_float(today.iloc[-1].get("close", 0))
    if current <= 0:
        return empty

    one_minute_change = 0.0
    if len(today) >= 2:
        previous = safe_float(today.iloc[-2].get("close", 0))
        one_minute_change = (current / previous - 1) * 100 if previous > 0 else 0.0
    recent_returns = today["close"].pct_change().abs().dropna().tail(30) * 100
    typical_move = safe_float(recent_returns.median()) if not recent_returns.empty else 0.0
    impulse_threshold = max(0.12, min(0.45, typical_move * 1.8))
    if one_minute_change >= impulse_threshold:
        impulse = "急拉"
    elif one_minute_change <= -impulse_threshold:
        impulse = "急跌"
    else:
        impulse = "平稳"

    specs = [
        ("5分钟", 5, 0.35, 0.0025, 0.03, 0.12),
        ("15分钟", 15, 0.30, 0.0040, 0.05, 0.20),
        ("30分钟", 30, 0.20, 0.0060, 0.08, 0.30),
    ]
    horizon_rows: list[dict[str, Any]] = []
    for label, rows, weight, min_range, horizon_atr_weight, direction_threshold in specs:
        window = today.tail(min(rows, len(today))).copy()
        if len(window) < 2:
            continue
        high_col = "high" if "high" in window.columns else "close"
        low_col = "low" if "low" in window.columns else "close"
        high = safe_float(window[high_col].max())
        low = safe_float(window[low_col].min())
        volume = (
            pd.to_numeric(window["volume"], errors="coerce").fillna(0)
            if "volume" in window.columns
            else pd.Series(0.0, index=window.index)
        )
        vwap = safe_float(window["close"].mean())
        if float(volume.sum()) > 0:
            vwap = safe_float((window["close"] * volume).sum() / volume.sum())
        first_price = safe_float(window.iloc[0].get("close", 0))
        change_pct = (current / first_price - 1) * 100 if first_price > 0 else 0.0
        if change_pct >= direction_threshold:
            direction = "偏强"
        elif change_pct <= -direction_threshold:
            direction = "偏弱"
        else:
            direction = "震荡"
        levels = build_intraday_levels(
            current_price=current,
            day_high=max(high, current),
            day_low=min(low, current),
            recent_high=high,
            recent_low=low,
            minute_vwap=vwap or current,
            atr=atr,
            minimum_range_pct=min_range,
            atr_weight=horizon_atr_weight,
        )
        horizon_rows.append({
            "label": label,
            "weight": weight,
            "direction": direction,
            "change_pct": round(change_pct, 2),
            "levels": levels,
        })

    if not horizon_rows:
        empty["1分钟涨跌"] = round(one_minute_change, 2)
        empty["1分钟状态"] = impulse
        empty["分钟最新时间"] = str(today["datetime"].max())
        return empty

    weighted_rows = horizon_rows + [{"weight": 0.15, "levels": day_levels}]
    composite: dict[str, float] = {}
    for key in ["support", "pressure"]:
        values = [
            (safe_float(item["levels"].get(key, 0)), safe_float(item.get("weight", 0)))
            for item in weighted_rows
            if safe_float(item["levels"].get(key, 0)) > 0
        ]
        total_weight = sum(weight for _, weight in values)
        composite[key] = round(sum(value * weight for value, weight in values) / total_weight, 2) if total_weight else 0.0

    # Execution zones use the median of 5/15/30-minute ranges. This keeps one
    # outlier timeframe from dragging the actionable zone away from consensus.
    for key in ["buy_low", "buy_high", "sell_low", "sell_high"]:
        values = [
            safe_float(item["levels"].get(key, 0))
            for item in horizon_rows
            if safe_float(item["levels"].get(key, 0)) > 0
        ]
        composite[key] = round(float(pd.Series(values).median()), 2) if values else safe_float(day_levels.get(key, 0))

    minimum_spread = max(0.01, current * 0.004)
    if composite["sell_low"] <= composite["buy_high"]:
        composite["sell_low"] = round(composite["buy_high"] + minimum_spread, 2)
    if composite["sell_high"] <= composite["sell_low"]:
        composite["sell_high"] = round(composite["sell_low"] + 0.01, 2)

    strong_count = sum(item["direction"] == "偏强" for item in horizon_rows)
    weak_count = sum(item["direction"] == "偏弱" for item in horizon_rows)
    dominant_count = max(strong_count, weak_count)
    if strong_count >= 2:
        conclusion = "多周期偏强"
    elif weak_count >= 2:
        conclusion = "多周期偏弱"
    else:
        conclusion = "周期分歧"

    if impulse == "急跌":
        execution = "1分钟急跌，原买区暂缓，等待5分钟止跌确认"
    elif impulse == "急拉":
        execution = "1分钟急拉，不追价；观察5分钟能否站稳压力位"
    elif conclusion == "多周期偏弱":
        execution = "5/15/30分钟偏弱，买区仅观察，不提前接"
    elif conclusion == "多周期偏强":
        execution = "多周期偏强，回踩综合买区且1分钟不急跌再执行"
    else:
        execution = "各周期方向分歧，只按综合区间边缘小仓确认"

    result = empty.copy()
    result.update({
        "1分钟涨跌": round(one_minute_change, 2),
        "1分钟状态": impulse,
        "周期一致性": f"{dominant_count}/3",
        "多周期结论": conclusion,
        "综合执行提示": execution,
        "分钟最新时间": str(today["datetime"].max()),
        "levels": composite,
    })
    for item in horizon_rows:
        label = item["label"]
        levels = item["levels"]
        result[f"{label}趋势"] = f"{item['direction']} {item['change_pct']:+.2f}%"
        result[f"{label}买进区间"] = f"{levels['buy_low']}-{levels['buy_high']}"
        result[f"{label}卖出区间"] = f"{levels['sell_low']}-{levels['sell_high']}"
    return result


def _quantile(values: list[float], q: float, default: float = 0.0) -> float:
    clean = sorted(float(value) for value in values if pd.notna(value) and float(value) >= 0)
    if not clean:
        return default
    position = (len(clean) - 1) * min(1.0, max(0.0, q))
    lower = int(position)
    upper = min(lower + 1, len(clean) - 1)
    fraction = position - lower
    return clean[lower] * (1 - fraction) + clean[upper] * fraction


def _session_plan(latest: pd.Timestamp) -> dict[str, Any]:
    minute = latest.hour * 60 + latest.minute
    if minute < 10 * 60:
        return {"name": "开盘确认", "windows": [3, 5, 10], "cycle_minutes": 20}
    if minute < 11 * 60 + 30:
        return {"name": "上午盘中", "windows": [5, 10, 20], "cycle_minutes": 30}
    if minute < 14 * 60 + 30:
        return {"name": "午后盘中", "windows": [5, 15, 30], "cycle_minutes": 30}
    return {"name": "尾盘闭环", "windows": [3, 5, 10], "cycle_minutes": 15}


def _volume_profile(window: pd.DataFrame, current_price: float) -> dict[str, float]:
    if window.empty or current_price <= 0:
        return {"poc": current_price, "val": current_price, "vah": current_price}
    typical = (
        pd.to_numeric(window.get("high", window["close"]), errors="coerce").fillna(window["close"])
        + pd.to_numeric(window.get("low", window["close"]), errors="coerce").fillna(window["close"])
        + pd.to_numeric(window["close"], errors="coerce")
    ) / 3
    volume_source = window["volume"] if "volume" in window.columns else pd.Series(1.0, index=window.index)
    volume = pd.to_numeric(volume_source, errors="coerce").fillna(0)
    if float(volume.sum()) <= 0:
        volume = pd.Series(1.0, index=window.index)
    bin_size = max(0.01, round(current_price * 0.0005, 2))
    bins = (typical / bin_size).round() * bin_size
    profile = pd.DataFrame({"price": bins, "volume": volume}).groupby("price")["volume"].sum().sort_index()
    if profile.empty:
        return {"poc": current_price, "val": current_price, "vah": current_price}
    poc = float(profile.idxmax())
    selected: list[float] = []
    accumulated = 0.0
    target = float(profile.sum()) * 0.70
    for price, size in profile.sort_values(ascending=False).items():
        selected.append(float(price))
        accumulated += float(size)
        if accumulated >= target:
            break
    return {"poc": round(poc, 2), "val": round(min(selected), 2), "vah": round(max(selected), 2)}


def _three_minute_confirmation(today: pd.DataFrame) -> dict[str, bool | str]:
    if len(today) < 3:
        return {"buy": False, "sell": False, "label": "分钟数据不足"}
    recent = today.tail(3)
    close = pd.to_numeric(recent["close"], errors="coerce").tolist()
    high = pd.to_numeric(recent.get("high", recent["close"]), errors="coerce").tolist()
    low = pd.to_numeric(recent.get("low", recent["close"]), errors="coerce").tolist()
    buy = close[-1] > close[-2] and low[-1] >= min(low[:-1])
    sell = close[-1] < close[-2] and high[-1] <= max(high[:-1])
    label = "止跌确认" if buy else "滞涨确认" if sell else "等待3分钟确认"
    return {"buy": buy, "sell": sell, "label": label}


def _historical_cycle_probability(
    work: pd.DataFrame,
    target_date: Any,
    latest: pd.Timestamp,
    path: str,
    target_spread_pct: float,
    horizon: int,
) -> tuple[float, int]:
    if work.empty or target_spread_pct <= 0:
        return 0.0, 0
    successes: list[bool] = []
    target_clock = latest.hour * 60 + latest.minute
    for day, group in work.groupby(work["datetime"].dt.date):
        if day >= target_date:
            continue
        group = group.sort_values("datetime").reset_index(drop=True)
        clocks = group["datetime"].dt.hour * 60 + group["datetime"].dt.minute
        eligible = group[(clocks - target_clock).abs().le(20)]
        if eligible.empty:
            continue
        start_idx = int((clocks - target_clock).abs().idxmin())
        window = group.iloc[start_idx:start_idx + horizon + 1].copy()
        if len(window) < max(5, horizon // 2):
            continue
        start = safe_float(window.iloc[0].get("close", 0))
        highs = pd.to_numeric(window.get("high", window["close"]), errors="coerce").tolist()
        lows = pd.to_numeric(window.get("low", window["close"]), errors="coerce").tolist()
        best = 0.0
        if start > 0:
            if path == "先卖后买":
                for index in range(len(window) - 1):
                    best = max(best, (highs[index] - min(lows[index + 1:])) / start * 100)
            else:
                for index in range(len(window) - 1):
                    best = max(best, (max(highs[index + 1:]) - lows[index]) / start * 100)
        successes.append(best >= target_spread_pct)
    if not successes:
        return 0.0, 0
    return sum(successes) / len(successes), len(successes)


def calculate_precise_intraday_plan(
    minute_df: pd.DataFrame,
    quote_date: str,
    current_price: float,
    levels: dict[str, float],
    volume_indicators: dict[str, Any],
    intraday_trend: dict[str, Any],
    multi_timeframe: dict[str, Any],
    trade_summary: dict[str, Any],
    daily_map: dict[str, Any] | None = None,
    market_as_of: datetime | None = None,
    previous_high: float = 0.0,
    previous_close: float = 0.0,
) -> tuple[dict[str, float], dict[str, Any]]:
    """Convert broad technical levels into a short-lived, cost-aware intraday T plan."""
    fallback = {
        "日内路径建议": "不做T",
        "执行状态": "不做T：分钟数据不足",
        "闭环概率": 0.0,
        "预计净空间": 0.0,
        "最低毛价差": 0.0,
        "有效至": "-",
        "有效分钟": 2,
        "盘中阶段": "等待行情",
        "3分钟确认": "分钟数据不足",
        "成交密集价": "-",
        "成交密集下沿": "-",
        "成交密集上沿": "-",
        "动态VWAP": "-",
        "闭环样本数": 0,
    }
    if minute_df.empty or current_price <= 0 or "datetime" not in minute_df.columns:
        return levels, fallback

    work = minute_df.copy()
    work["datetime"] = pd.to_datetime(work["datetime"], errors="coerce")
    for column in ["open", "high", "low", "close", "volume"]:
        if column in work.columns:
            work[column] = pd.to_numeric(work[column], errors="coerce")
    work = work.dropna(subset=["datetime", "close"]).sort_values("datetime")
    requested = pd.to_datetime(quote_date, errors="coerce")
    target_date = requested.date() if pd.notna(requested) else work["datetime"].dt.date.max()
    today = work[work["datetime"].dt.date.eq(target_date)].copy()
    if market_as_of is not None:
        today = today[today["datetime"].le(pd.Timestamp(market_as_of).floor("min"))]
        work = work[work["datetime"].le(pd.Timestamp(market_as_of).floor("min"))]
    if len(today) < 3:
        return levels, fallback

    latest = today["datetime"].max()
    session = _session_plan(latest)
    recent = today.tail(30).copy()
    volume = pd.to_numeric(recent.get("volume", 1), errors="coerce").fillna(0)
    rolling_vwap = safe_float((recent["close"] * volume).sum() / volume.sum()) if float(volume.sum()) > 0 else safe_float(recent["close"].mean())
    sigma_pct = safe_float(recent["close"].pct_change().dropna().std() * 100)
    profile = _volume_profile(recent, current_price)
    confirmation = _three_minute_confirmation(today)
    multi_state = str(multi_timeframe.get("多周期结论", "周期分歧"))
    trend_state = str(intraday_trend.get("trend_state", "数据不足"))
    vdi = safe_float(volume_indicators.get("vdi", 0))

    daily_map = daily_map or {}
    location_score = safe_float(daily_map.get("location_score", 50), 50)
    daily_bias = str(daily_map.get("daily_bias", "数据不足"))
    break_state = daily_map.get("break_state")
    downward_break = break_state == "向下破位已确认"
    structure = current_structure(today, market_as_of, current_price) if market_as_of is not None else {}
    phase = structure.get("state")
    if phase == "偏强":
        path = "先买后卖"
    elif phase == "偏弱":
        path = "先卖后买"
    elif phase == "震荡" and "support" in structure:
        path = "先买后卖" if current_price - structure["support"] <= structure["pressure"] - current_price else "先卖后买"
    elif downward_break:
        path = "先卖后买"
    elif location_score <= 35 and daily_bias not in {"偏弱", "高开回落"}:
        path = "先买后卖"
    elif location_score >= 65 or daily_bias in {"偏弱", "高开回落"}:
        path = "先卖后买"
    elif multi_state == "多周期偏强" and trend_state not in {"下行", "低位修复"}:
        path = "先买后卖"
    elif multi_state == "多周期偏弱" or trend_state == "下行":
        path = "先卖后买"
    else:
        path = "先卖后买" if current_price >= rolling_vwap or vdi < 0 else "先买后卖"

    high_col = "high" if "high" in recent.columns else "close"
    low_col = "low" if "low" in recent.columns else "close"
    recent_high = safe_float(recent[high_col].tail(10).max())
    recent_low = safe_float(recent[low_col].tail(10).min())
    band = max(0.01, current_price * max(0.0008, min(0.004, sigma_pct / 100 * 1.25)))
    buy_center = 0.40 * profile["val"] + 0.35 * (rolling_vwap - band) + 0.25 * recent_low
    sell_center = 0.40 * profile["vah"] + 0.35 * (rolling_vwap + band) + 0.25 * recent_high

    cost_pct = max(0.0, safe_float(trade_summary.get("median_cost_pct", 0.21), 0.21))
    minimum_gross_pct = cost_pct + 0.25
    historical_moves: list[float] = []
    cycle_horizon = int(session["cycle_minutes"])
    for _, group in work.groupby(work["datetime"].dt.date):
        group = group.sort_values("datetime").reset_index(drop=True)
        if len(group) < 5:
            continue
        for start in range(0, max(0, len(group) - cycle_horizon), max(1, cycle_horizon // 3)):
            window = group.iloc[start:start + cycle_horizon + 1]
            base = safe_float(window.iloc[0].get("close", 0))
            if base > 0:
                high = safe_float(window.get("high", window["close"]).max())
                low = safe_float(window.get("low", window["close"]).min())
                historical_moves.append(max(0.0, (high - low) / base * 100))
    reachable_pct = _quantile(historical_moves, 0.35, default=max(minimum_gross_pct, sigma_pct * 3.0))
    raw_spread_pct = max(0.0, (sell_center - buy_center) / current_price * 100)
    target_spread_pct = max(minimum_gross_pct, min(raw_spread_pct, reachable_pct))

    short_move_pct = max(0.08, sigma_pct * max(session["windows"][0], 3) ** 0.5)
    if path == "先卖后买":
        sell_center = max(current_price, min(sell_center, current_price * (1 + short_move_pct / 100)))
        buy_center = sell_center / (1 + target_spread_pct / 100)
    else:
        buy_center = min(current_price, max(buy_center, current_price * (1 - short_move_pct / 100)))
        sell_center = buy_center * (1 + target_spread_pct / 100)

    tick = 0.01
    total_width = max(tick, min(current_price * 0.0008, max(tick, current_price * sigma_pct / 100 * 0.15)))
    buy_low = round(buy_center - total_width / 2, 2)
    buy_high = round(buy_center + total_width / 2, 2)
    sell_low = round(sell_center - total_width / 2, 2)
    sell_high = round(sell_center + total_width / 2, 2)
    if buy_high >= sell_low:
        sell_low = round(buy_high * (1 + minimum_gross_pct / 100), 2)
        sell_high = round(sell_low + tick, 2)

    guarded, guard_meta = blend_execution_with_daily_map(
        {
            "support": safe_float(levels.get("support", buy_low)),
            "pressure": safe_float(levels.get("pressure", sell_high)),
            "buy_low": buy_low,
            "buy_high": buy_high,
            "sell_low": sell_low,
            "sell_high": sell_high,
        },
        daily_map,
        current_price,
    )
    if structure:
        guarded = {key: structure.get(key, 0.0) for key in ("support", "pressure", "buy_low", "buy_high", "sell_low", "sell_high")}
        guard_meta = {"daily_guard": "早盘定性仅供参考", "daily_role": structure["reason"]}
    elif downward_break:
        # Use observed post-break trading levels, not a synthetic minimum spread.
        local_pressure = min(
            (price for price in (recent_high, rolling_vwap) if price > current_price),
            default=0.0,
        )
        local_support = recent_low if 0 < recent_low <= current_price else 0.0
        guarded = {
            "support": round(local_support, 2), "pressure": round(local_pressure, 2),
            "buy_low": round(local_support, 2), "buy_high": round(min(current_price, local_support + total_width), 2),
            "sell_low": round(max(current_price, local_pressure - total_width), 2),
            "sell_high": round(local_pressure, 2),
        }
        guard_meta = {"daily_guard": "跌破全天支撑，改用近期分时", "daily_role": "等待反抽，原支撑仅作参考"}
    buy_low = safe_float(guarded.get("buy_low", buy_low))
    buy_high = safe_float(guarded.get("buy_high", buy_high))
    sell_low = safe_float(guarded.get("sell_low", sell_low))
    sell_high = safe_float(guarded.get("sell_high", sell_high))

    usable_zone = 0 < buy_low <= buy_high < sell_low <= sell_high
    gross_space_pct = (sell_low / buy_high - 1) * 100 if usable_zone else 0.0
    net_space_pct = max(0.0, gross_space_pct - cost_pct)
    probability, sample_count = 0.0, 0
    if usable_zone:
        scoring_spread = gross_space_pct if structure or downward_break else target_spread_pct
        probability, sample_count = _historical_cycle_probability(
            work, target_date, latest, path, scoring_spread, cycle_horizon,
        )
        if sample_count < 3:
            ratio = reachable_pct / scoring_spread if scoring_spread > 0 else 0
            probability = 0.50 + (ratio - 1) * 0.25
            probability = min(0.80, max(0.20, probability))
        probability -= 0.08 if safe_float(volume_indicators.get("rvol", 0)) < 0.7 else 0
        if (path == "先买后卖" and vdi < -0.25) or (path == "先卖后买" and vdi > 0.35):
            probability -= 0.10
        probability = min(0.95, max(0.05, probability))
    enough_space = reachable_pct >= minimum_gross_pct and net_space_pct >= 0.20
    breakout = breakout_factor(today, market_as_of, current_price) if market_as_of is not None else {}
    volume_state = volume_watch(today, market_as_of, current_price) if market_as_of is not None else {}
    opening_state = opening_acceptance(today, market_as_of, current_price, previous_high) if market_as_of is not None else {}
    opening_retest = opening_failed_retest(today, market_as_of, current_price) if market_as_of is not None else {}
    early_sell = opening_sell_watch(today, market_as_of, previous_close) if market_as_of is not None else {}
    confirmed = bool(confirmation["sell"] if path == "先卖后买" else confirmation["buy"])
    strong_day_sell_block = (
        not structure and path == "先卖后买"
        and daily_bias == "偏强"
        and str(daily_map.get("break_state", "")) != "向下破位已确认"
    )
    weak_day_buy_block = (
        not structure and path == "先买后卖"
        and daily_bias in {"偏弱", "高开回落"}
        and str(daily_map.get("break_state", "")) != "向上突破已确认"
    )
    required_confirmation = (
        "滞涨确认" if path == "先卖后买" and confirmed
        else "等待滞涨确认" if path == "先卖后买"
        else "止跌确认" if confirmed
        else "等待止跌确认"
    )
    if opening_state and path == "先卖后买":
        execution = f"不先卖：{opening_state['开盘承接状态']}"
    elif breakout and path == "先卖后买":
        execution = f"不先卖：{breakout['突破状态']}"
    elif volume_state.get("拦截路径") == path:
        execution = f"不做T：{volume_state['量价监控']}"
    elif early_sell and (not usable_zone or structure.get("preview")):
        execution = "早盘卖区仅观察，正式做T未确认"
    elif structure and not usable_zone:
        execution = f"不做T：{structure['reason']}" if "support" not in structure else "不做T：分时区间太窄"
    elif not usable_zone:
        execution = "不做T：近期分时尚未形成有效区间"
    elif structure.get("preview"):
        execution = "观察区间：方向未确认，不放行"
    elif not enough_space:
        execution = "不做T：可达空间不足以覆盖成本和目标收益"
    elif probability < 0.55:
        execution = "不做T：正确顺序闭环概率不足55%"
    elif strong_day_sell_block:
        execution = "不做T：强势日未确认转弱，避免卖飞"
    elif weak_day_buy_block:
        execution = "不做T：弱势日未确认转强，避免买贵"
    elif structure and not (buy_low <= current_price <= buy_high if path == "先买后卖" else sell_low <= current_price <= sell_high):
        execution = "等待价格进入买区" if path == "先买后卖" else "等待价格进入卖区"
    elif not confirmed:
        execution = required_confirmation
    else:
        execution = f"可执行：{path}"

    adjusted = dict(levels)
    adjusted.update({
        "support": round(safe_float(guarded.get("support", levels.get("support", buy_low))), 2),
        "pressure": round(safe_float(guarded.get("pressure", levels.get("pressure", sell_high))), 2),
        "buy_low": buy_low if usable_zone else 0.0,
        "buy_high": buy_high if usable_zone else 0.0,
        "sell_low": sell_low if usable_zone else 0.0,
        "sell_high": sell_high if usable_zone else 0.0,
    })
    meta = {
        **breakout,
        **volume_state,
        **opening_state,
        **opening_retest,
        **early_sell,
        "日内路径建议": path,
        "执行状态": execution,
        "闭环概率": round(probability * 100, 1),
        "预计净空间": round(net_space_pct, 2),
        "最低毛价差": round(minimum_gross_pct, 2),
        "有效至": (latest + timedelta(minutes=2)).strftime("%H:%M"),
        "区间到期时间": (latest + timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S"),
        "当前走势": phase or "",
        "区间类型": "观察区间" if structure.get("preview") else "",
        "走势确认时间": structure.get("time", ""),
        "分时结构说明": structure.get("reason", ""),
        "有效分钟": 2,
        "盘中阶段": session["name"],
        "3分钟确认": required_confirmation,
        "成交密集价": profile["poc"],
        "成交密集下沿": profile["val"],
        "成交密集上沿": profile["vah"],
        "动态VWAP": round(rolling_vwap, 2),
        "闭环样本数": sample_count,
        "全天约束": guard_meta.get("daily_guard", "全天地图不足"),
        "买卖角色": guard_meta.get("daily_role", "未约束"),
    }
    return adjusted, meta


def historical_trade_summary(code: str, name: str) -> dict[str, Any]:
    df = read_csv(Path("output/trade_records.csv"))
    if df.empty:
        return {"trade_count": 0, "win_rate": 0.0, "avg_return_pct": 0.0, "avg_profit": 0.0, "median_cost_pct": 0.21}

    if "交易类型" in df.columns:
        df = df[df["交易类型"].astype(str).eq("日内T")].copy()

    if "股票代码" in df.columns:
        df["股票代码"] = df["股票代码"].apply(normalize_code)
    name_mask = df.get("股票名称", pd.Series([""] * len(df))).astype(str).str.contains(name.replace("A", ""), na=False)
    code_mask = df.get("股票代码", pd.Series([""] * len(df))).astype(str).eq(normalize_code(code))
    matched = df[name_mask | code_mask].copy()
    if matched.empty:
        return {"trade_count": 0, "win_rate": 0.0, "avg_return_pct": 0.0, "avg_profit": 0.0, "median_cost_pct": 0.21}

    profit = pd.to_numeric(matched.get("到手利润", 0), errors="coerce").fillna(0)
    ret = pd.to_numeric(matched.get("收益率", 0), errors="coerce").fillna(0)
    buy = pd.to_numeric(matched.get("买入价格", 0), errors="coerce").fillna(0)
    quantity = pd.to_numeric(matched.get("数量", 0), errors="coerce").fillna(0)
    fees = pd.to_numeric(matched.get("手续费合计", 0), errors="coerce").fillna(0)
    principal = buy * quantity
    cost_pct = (fees / principal.where(principal.gt(0))) * 100
    median_cost_pct = safe_float(cost_pct.dropna().median(), 0.21)
    return {
        "trade_count": len(matched),
        "win_rate": round(float((profit > 0).mean()), 4),
        "avg_return_pct": round(float(ret.mean()), 4),
        "avg_profit": round(float(profit.mean()), 2),
        "median_cost_pct": round(median_cost_pct, 3),
    }


def latest_model_row(code: str) -> dict[str, Any]:
    rows: dict[str, Any] = {}
    for path in [Path("output/model_predictions_v2.6.csv"), Path("output/profit_probabilities_v2.7.csv")]:
        df = read_csv(path)
        if df.empty:
            continue
        code_col = "股票代码" if "股票代码" in df.columns else "stock_code"
        if code_col not in df.columns:
            continue
        df[code_col] = df[code_col].apply(normalize_code)
        matched = df[df[code_col].eq(normalize_code(code))]
        if matched.empty:
            continue
        rows.update(matched.iloc[-1].to_dict())
    return rows


def build_levels(
    *,
    previous_close: float,
    previous_high: float,
    previous_low: float,
    auction_price: float,
    current_price: float,
    atr: float,
    personal_avg_return_pct: float = 0.0,
) -> dict[str, float]:
    if previous_close <= 0:
        return {key: 0.0 for key in ["support", "pressure", "buy_low", "buy_high", "sell_low", "sell_high"]}

    active_price = current_price if current_price > 0 else auction_price if auction_price > 0 else previous_close
    base_range = max(previous_high - previous_low, atr, previous_close * 0.012)
    pivot = (previous_high + previous_low + previous_close) / 3
    gap_pct = (auction_price / previous_close - 1) if auction_price > 0 else 0
    personal_adjust = -0.002 if personal_avg_return_pct < 0 else 0.0

    support = min(pivot, previous_low + base_range * 0.18, active_price * 0.985)
    pressure = max(pivot, previous_high - base_range * 0.08, active_price * 1.012)

    if gap_pct > 0.018:
        support = min(support, previous_close * 1.005)
        pressure = max(pressure, auction_price + base_range * 0.35)
    elif gap_pct < -0.018:
        support = min(support, auction_price - base_range * 0.18)
        pressure = min(max(pressure, previous_close), previous_close + base_range * 0.45)

    buy_high = min(support + base_range * 0.22, active_price * (0.997 + personal_adjust))
    buy_low = buy_high - base_range * 0.22
    sell_low = max(pressure - base_range * 0.12, previous_close * 1.008)
    sell_high = sell_low + base_range * 0.25

    return {
        "support": round(max(support, previous_close * 0.9), 3),
        "pressure": round(min(pressure, previous_close * 1.12), 3),
        "buy_low": round(max(buy_low, previous_close * 0.9), 3),
        "buy_high": round(max(buy_high, previous_close * 0.9), 3),
        "sell_low": round(min(sell_low, previous_close * 1.12), 3),
        "sell_high": round(min(sell_high, previous_close * 1.14), 3),
    }


def action_text(current_price: float, levels: dict[str, float]) -> str:
    if current_price <= 0:
        return "等行情"
    if levels["buy_low"] <= current_price <= levels["buy_high"]:
        return "可低吸"
    if current_price < levels["buy_low"]:
        return "等止跌"
    if current_price >= levels["sell_low"]:
        return "看卖出"
    return "先观察"


def reason_text(row: dict[str, Any]) -> str:
    commodity = ""
    if str(row.get("关联品种", "")) not in {"", "无"}:
        commodity = f" 外部参考：{row.get('外部价格区间', '')}；{row.get('外部指导', '')}。"
    return (
        f"昨收{row['昨收']}，竞价/开盘{row['集合竞价价']}，当前{row['当前价']}；"
        f"买区{row['买进区间']}，卖区{row['卖出区间']}。"
        f"{commodity}"
    )


def provider_config(config: dict) -> tuple[str, dict[str, Any]]:
    opening_config = config.get("opening_levels", {})
    llm_config = config.get("llm_labeling", {})
    provider = str(opening_config.get("provider") or "deepseek")
    providers = llm_config.get("providers", {})
    return provider, providers.get(provider, DEFAULT_CONFIG["llm_labeling"]["providers"]["deepseek"])


def call_ai(config: dict, rows: list[dict[str, Any]]) -> tuple[dict[str, str], list[dict[str, Any]]]:
    opening_config = config.get("opening_levels", {})
    if not opening_config.get("ai_enabled", True):
        return {}, []

    load_local_env()
    provider, current_provider_config = provider_config(config)
    api_key_env = str(current_provider_config.get("api_key_env", "DEEPSEEK_API_KEY"))
    api_key = os.environ.get(api_key_env, "").strip()
    model = str(current_provider_config.get("model", "deepseek-chat"))
    prompt_version = str(opening_config.get("prompt_version", "opening-levels-v2.0"))
    if not api_key:
        return {}, [usage_row(provider, model, prompt_version, 0, 0, 0.0, f"missing_api_key:{api_key_env}")]

    messages = [
        {
            "role": "system",
            "content": (
                "你是A股日内T辅助风控助手。必须交叉核对当前价所处买卖区间、同时段量比RVOL、"
                "量价方向VDI、1/5/15/30分钟多周期结论、分时趋势门槛和支撑压力，只基于给定JSON输出JSON对象。"
                "若有关联品种，还必须核对伦敦金或碳酸锂期货的趋势、支撑压力区间和外部指导；"
                "1分钟急跌或多周期偏弱时不得建议低吸；周期分歧时必须提示等待。key为股票代码，value为"
                "不超过36个汉字的具体动作与否决条件；量价冲突时优先提示等待，不要编造行情。"
            ),
        },
        {
            "role": "user",
            "content": json.dumps(rows, ensure_ascii=False),
        },
    ]
    body = {
        "model": model,
        "messages": messages,
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        str(current_provider_config.get("base_url", "https://api.deepseek.com/chat/completions")),
        data=data,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    started = time.time()
    try:
        with urllib.request.urlopen(request, timeout=int(config.get("llm_labeling", {}).get("request_timeout_seconds", 20))) as response:
            payload = json.loads(response.read().decode("utf-8"))
        parsed = json.loads(payload["choices"][0]["message"]["content"])
        usage = payload.get("usage", {})
        prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
        completion_tokens = int(usage.get("completion_tokens", 0) or 0)
        cost = estimate_cost(current_provider_config, prompt_tokens, completion_tokens)
        return {normalize_code(k): str(v) for k, v in parsed.items()}, [
            usage_row(provider, model, prompt_version, prompt_tokens, completion_tokens, cost, "success")
        ]
    except Exception as exc:
        return {}, [usage_row(provider, model, prompt_version, 0, 0, 0.0, f"failed:{type(exc).__name__}")]
    finally:
        _ = started


def estimate_cost(config: dict[str, Any], input_tokens: int, output_tokens: int) -> float:
    input_price = safe_float(config.get("input_price_cny_per_million", 0))
    output_price = safe_float(config.get("output_price_cny_per_million", 0))
    return round(input_tokens / 1_000_000 * input_price + output_tokens / 1_000_000 * output_price, 6)


def usage_row(provider: str, model: str, prompt_version: str, input_tokens: int, output_tokens: int, cost: float, status: str) -> dict[str, Any]:
    return {
        "usage_id": f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}",
        "provider": provider,
        "model": model,
        "prompt_version": prompt_version,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_estimate_cny": cost,
        "status": status,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def resolve_stock(stock_text: str) -> tuple[str, str]:
    text = str(stock_text).strip()
    if not text:
        return "", ""
    fixed_by_name = {item["股票名称"].replace("A", ""): item for item in FIXED_HOLDINGS}
    fixed_by_code = {normalize_code(item["股票代码"]): item for item in FIXED_HOLDINGS}
    code_match = re.search(r"\d{6}", text)
    if code_match:
        code = normalize_code(code_match.group(0))
        return code, fixed_by_code.get(code, {}).get("股票名称", text.replace(code, "").strip() or code)
    for name, item in fixed_by_name.items():
        if name in text:
            return normalize_code(item["股票代码"]), item["股票名称"]

    for path in [
        Path("output/final_watchlist.csv"),
        Path("output/final_decision_v3.0.csv"),
        Path("output/trade_records.csv"),
        Path("output/sell_signal.csv"),
    ]:
        df = read_csv(path)
        if df.empty or "股票名称" not in df.columns or "股票代码" not in df.columns:
            continue
        matched = df[df["股票名称"].astype(str).str.contains(text.replace("A", ""), na=False)].copy()
        if not matched.empty:
            row = matched.iloc[-1]
            return normalize_code(row.get("股票代码", "")), str(row.get("股票名称", text))

    try:
        stock_df = get_all_stocks()
        if not stock_df.empty and "名称" in stock_df.columns and "代码" in stock_df.columns:
            matched = stock_df[stock_df["名称"].astype(str).str.contains(text.replace("A", ""), na=False)].copy()
            if not matched.empty:
                row = matched.iloc[0]
                return normalize_code(row.get("代码", "")), str(row.get("名称", text))
    except Exception:
        pass

    return "", text


def select_intraday_price(quote: dict, minutes: pd.DataFrame, now: datetime) -> tuple[float, str, str]:
    quote_time = pd.to_datetime(f"{quote.get('行情日期', '')} {quote.get('行情时间', '')}", errors="coerce")
    quote_price = safe_float(quote.get("最新价", 0))
    has_quote = quote.get("实时报价有效", True) and quote_price > 0 and pd.notna(quote_time) and quote_time <= now
    close_time = pd.Timestamp(f"{now.date()} 15:00")
    if has_quote and now < close_time and now - quote_time <= timedelta(minutes=2):
        return quote_price, quote_time.strftime("%Y-%m-%d %H:%M:%S"), "实时行情"
    if not minutes.empty and {"datetime", "close"} <= set(minutes):
        visible = minutes[minutes["datetime"].between(pd.Timestamp(now.date()), min(pd.Timestamp(now), close_time))]
        visible = visible[visible["close"].gt(0)].sort_values("datetime")
        if now >= close_time and not visible.empty and visible.iloc[-1]["datetime"] == close_time:
            return float(visible.iloc[-1]["close"]), close_time.strftime("%Y-%m-%d %H:%M:%S"), "收盘价"
        if not visible.empty and (not has_quote or visible.iloc[-1]["datetime"] > quote_time):
            latest = visible.iloc[-1]
            return float(latest["close"]), latest["datetime"].strftime("%Y-%m-%d %H:%M:%S"), "分钟价参考"
    if has_quote:
        return quote_price, quote_time.strftime("%Y-%m-%d %H:%M:%S"), "上次报价"
    return 0.0, "", "行情未返回"


def build_stock_rows(stock_code: str = "", stock_name: str = "") -> list[dict[str, Any]]:
    targets = []
    if stock_code or stock_name:
        code, name = resolve_stock(stock_code or stock_name)
        targets.append({"股票代码": code, "股票名称": name or stock_name or code})
    else:
        targets = FIXED_HOLDINGS

    rows = []
    commodity_guidance = load_commodity_guidance()
    sector_map = load_sector_map()
    personal_profile = load_personal_profile()
    sector_frames = {}
    try:
        index_minutes = standardize_minute(get_stock_minute_sina("sh000001", exchange_index=True))
    except (OSError, ValueError):
        index_minutes = pd.DataFrame()
    try:
        sector_history = sector_ticks(
            read_csv(Path("output/sector_rotation.csv")),
            datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None),
        )
    except (OSError, sqlite3.Error, ValueError):
        sector_history = {}
    for item in targets:
        code = normalize_code(item.get("股票代码", ""))
        name = str(item.get("股票名称", ""))
        if not code:
            rows.append({"股票代码": "", "股票名称": name, "状态": "未匹配代码"})
            continue

        quote = get_stock_realtime_quote(code)
        daily_df = standardize_daily(get_stock_daily(code))
        minute_df = standardize_minute(get_stock_minute(code, period="1"))
        china_now = datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
        current_price, price_time, price_source = select_intraday_price(quote, minute_df, china_now)
        quote_date = price_time[:10] or china_now.date().isoformat()
        prev = latest_completed_daily(daily_df, quote_date)
        if prev is None:
            rows.append({"股票代码": code, "股票名称": name, "状态": "日线不足"})
            continue

        trade = historical_trade_summary(code, name)
        model = latest_model_row(code)
        prev_close = safe_float(prev.get("close", 0))
        prev_high = safe_float(prev.get("high", 0))
        prev_low = safe_float(prev.get("low", 0))
        auction_price = safe_float(quote.get("今开", 0)) or first_minute_open(minute_df)
        atr = calculate_atr(daily_df)
        minute_stats = today_minute_stats(minute_df, quote_date)
        volume_indicators = calculate_volume_indicators(minute_df, daily_df, quote_date)
        intraday_trend = calculate_intraday_trend(minute_df, quote_date)
        daily_map = build_daily_price_map(daily_df, minute_df, quote_date, current_price, atr)
        if current_price > 0:
            quote_high = safe_float(quote.get("最高", 0))
            quote_low = safe_float(quote.get("最低", 0))
            day_high = max(
                value for value in [current_price, quote_high, minute_stats["day_high"]]
                if value > 0
            )
            day_low = min(
                value for value in [current_price, quote_low, minute_stats["day_low"]]
                if value > 0
            )
            recent_high = minute_stats["recent_high"] or day_high
            recent_low = minute_stats["recent_low"] or day_low
            minute_vwap = minute_stats["minute_vwap"] or safe_float(quote.get("今开", 0)) or current_price
            day_levels = build_intraday_levels(
                current_price=current_price,
                day_high=day_high,
                day_low=day_low,
                recent_high=recent_high,
                recent_low=recent_low,
                minute_vwap=minute_vwap,
                atr=atr,
            )
            multi_timeframe = calculate_multi_timeframe_levels(
                minute_df,
                quote_date,
                current_price,
                atr,
                day_levels,
            )
            levels = multi_timeframe["levels"]
            if minute_stats["minute_rows"] >= 3:
                level_basis = "1/5/15/30分钟多周期综合"
            elif quote_high > 0 or quote_low > 0:
                level_basis = "当日实时行情动态"
            else:
                level_basis = "当日集合竞价动态"
        else:
            levels = {key: 0.0 for key in ["support", "pressure", "buy_low", "buy_high", "sell_low", "sell_high"]}
            day_levels = levels.copy()
            multi_timeframe = calculate_multi_timeframe_levels(
                minute_df,
                quote_date,
                current_price,
                atr,
                day_levels,
            )
            level_basis = "等待当日行情"
        sector_name = sector_map.get(code, "")
        commodity_symbols = linked_symbols(code, name, sector_name)
        levels, commodity_meta = apply_commodity_guidance(levels, commodity_guidance, commodity_symbols)
        levels, personal_meta = apply_personal_calibration(levels, personal_profile)
        levels, precise_meta = calculate_precise_intraday_plan(
            minute_df,
            quote_date,
            current_price,
            levels,
            volume_indicators,
            intraday_trend,
            multi_timeframe,
            trade,
            daily_map,
            market_as_of=pd.Timestamp(price_time) if price_source == "收盘价" else china_now,
            previous_high=prev_high,
            previous_close=prev_close,
        )
        multi_timeframe["levels"] = levels
        if commodity_symbols:
            level_basis = f"{level_basis} + 外部商品小幅校正"
        if precise_meta.get("当前走势"):
            level_basis = "本时段5分钟结构 + 最新价位置 + 闭环可达率"
        else:
            level_basis = f"{level_basis} + 成交密集区/VWAP/闭环可达率"
        if price_source != "实时行情":
            precise_meta["执行状态"] = "已收盘，区间仅作参考" if price_source == "收盘价" else f"等待实时行情：{price_source}"
        quote_stamp = pd.to_datetime(price_time, errors="coerce")
        repair = {}
        recovery = {}
        weakness = {}
        rebound = {}
        fresh_price = 0.0
        if pd.notna(quote_stamp) and quote_stamp.date() == china_now.date():
            fresh_price = current_price if price_source == "实时行情" else 0
            if not timedelta(0) <= china_now - quote_stamp <= timedelta(minutes=2):
                fresh_price = 0
            if fresh_price > 0:
                ask = safe_float(quote.get("卖一", 0))
                recovery = recovery_snapshot(minute_df, china_now, ask or fresh_price, trade["median_cost_pct"])
                weakness = weak_observations(minute_df, china_now, recovery, prev_close, sector_history.get(sector_name, []))
                weakness.update(low_rebound_watch(minute_df, min(china_now, quote_stamp), fresh_price))
                rebound = rebound_pressure(minute_df, china_now)
            repair = opening_repair(
                minute_df, china_now, prev_close, safe_float(quote.get("今开", 0)),
                fresh_price, levels["pressure"], trade["median_cost_pct"],
            )
            try:
                if repair["首次观察时间"] or repair["首次修复时间"]:
                    record_opening_repair(quote_date, code, repair)
                elif china_now.hour >= 10 and repair["修复行情截至"] != "10:00":
                    repair = load_opening_repair(quote_date, code) or repair
            except (OSError, sqlite3.Error) as exc:
                print(f"{code} 开盘修复存档失败：{exc}")
        buy_block = buy_veto(intraday_trend["trend_gate"], recovery)
        market_gate = market_t_gate(minute_df, index_minutes, min(china_now, quote_stamp)) if pd.notna(quote_stamp) and fresh_price > 0 else {}
        market_reason = market_gate.get("大盘T门槛", "")
        sector_gate = {}
        if fresh_price > 0 and sector_name in SECTOR_CODES:
            if sector_name not in sector_frames:
                sector_frames[sector_name] = sector_minutes(sector_name)
            sector_gate = sector_pressure(minute_df, sector_frames[sector_name], min(china_now, quote_stamp))
        board_reason = sector_gate.get("板块风控", "")
        if board_reason:
            buy_block = board_reason
        if market_reason.startswith("大盘走弱"):
            buy_block = buy_block or market_reason
        if market_reason.startswith("大盘回升") and precise_meta.get("执行状态") == "可执行：先卖后买":
            precise_meta["执行状态"] = f"卖区仅观察：{market_reason}"
        if buy_block and precise_meta.get("执行状态") == "可执行：先买后卖":
            precise_meta["执行状态"] = f"买区仅观察：{buy_block}"
        row = {
            "刷新时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "股票代码": code,
            "股票名称": name,
            "状态": "成功" if price_source == "实时行情" else price_source,
            "操作": precise_meta.get("执行状态", action_text(current_price, levels)),
            "支撑位": levels["support"],
            "压力位": levels["pressure"],
            "买进区间": f"{levels['buy_low']}-{levels['buy_high']}" if levels["buy_low"] > 0 else "-",
            "卖出区间": f"{levels['sell_low']}-{levels['sell_high']}" if levels["sell_low"] > 0 else "-",
            "昨收": round(prev_close, 3),
            "昨高": round(prev_high, 3),
            "昨低": round(prev_low, 3),
            "集合竞价价": round(auction_price, 2) if auction_price else "",
            "当前价": round(current_price, 2) if current_price else "",
            "实时行情时间": price_time,
            "价格来源": price_source,
            "回补参考卖一": quote.get("卖一", "") if price_source == "实时行情" else "",
            "入区参考买一": quote.get("买一", "") if price_source == "实时行情" else "",
            "区间口径": level_basis,
            "所属板块": sector_name,
            **commodity_meta,
            **personal_meta,
            **precise_meta,
            **repair,
            **recovery,
            **rebound,
            **(upside_watch(minute_df, china_now, current_price) if fresh_price > 0 else {}),
            **market_gate,
            **sector_gate,
            "买入拦截依据": buy_block,
            **weakness,
            "全天定性": daily_map["daily_bias"],
            "全天位置": daily_map["daily_location"],
            "全天位置分": daily_map["location_score"],
            "全天中枢": daily_map["fair_value"],
            "全天合理买区": daily_map["buy_zone"],
            "全天合理卖区": daily_map["sell_zone"],
            "全天追高线": daily_map["chase_line"],
            "结构状态": daily_map["break_state"],
            "全天地图时间": daily_map["map_time"],
            "全天锚定支撑": daily_map["support"],
            "全天锚定压力": daily_map["pressure"],
            "1分钟涨跌": multi_timeframe["1分钟涨跌"],
            "1分钟状态": multi_timeframe["1分钟状态"],
            "5分钟趋势": multi_timeframe["5分钟趋势"],
            "5分钟买进区间": multi_timeframe["5分钟买进区间"],
            "5分钟卖出区间": multi_timeframe["5分钟卖出区间"],
            "15分钟趋势": multi_timeframe["15分钟趋势"],
            "15分钟买进区间": multi_timeframe["15分钟买进区间"],
            "15分钟卖出区间": multi_timeframe["15分钟卖出区间"],
            "30分钟趋势": multi_timeframe["30分钟趋势"],
            "30分钟买进区间": multi_timeframe["30分钟买进区间"],
            "30分钟卖出区间": multi_timeframe["30分钟卖出区间"],
            "周期一致性": multi_timeframe["周期一致性"],
            "多周期结论": multi_timeframe["多周期结论"],
            "综合执行提示": multi_timeframe["综合执行提示"],
            "分钟最新时间": multi_timeframe["分钟最新时间"],
            "同时段量比": volume_indicators["rvol"],
            "量价方向": volume_indicators["vdi"],
            "量能权重": round(volume_indicators["volume_weight"] * 100, 1),
            "量能结论": volume_indicators["volume_label"],
            "量能口径": volume_indicators["volume_basis"],
            "量能样本数": volume_indicators["volume_samples"],
            "分时趋势": intraday_trend["trend_state"],
            "趋势斜率": intraday_trend["slope_pct"],
            "VWAP偏离": intraday_trend["vwap_deviation_pct"],
            "低点下移": "是" if intraday_trend["lower_low"] else "否",
            "趋势门槛": intraday_trend["trend_gate"],
            "ATR": round(atr, 3) if atr else "",
            "前15分钟高": round(minute_stats["morning_high"], 3) if minute_stats["morning_high"] else "",
            "前15分钟低": round(minute_stats["morning_low"], 3) if minute_stats["morning_low"] else "",
            "历史T次数": trade["trade_count"],
            "历史T胜率": trade["win_rate"],
            "历史T均收益率": trade["avg_return_pct"],
            "历史T均利润": trade["avg_profit"],
            "次日上涨概率": safe_float(model.get("next_day_up_probability", model.get("次日上涨概率", 0))),
            "达到1%概率": safe_float(model.get("hit_1pct_probability", model.get("达到1%概率", 0))),
            "达到2%概率": safe_float(model.get("hit_2pct_probability", model.get("达到2%概率", 0))),
            "止损概率": safe_float(model.get("stop_2pct_probability", model.get("止损概率", 0))),
        }
        row["算法依据"] = reason_text(row)
        row["AI辅助"] = "待生成"
        rows.append(row)

    return rows


def write_report(df: pd.DataFrame, api_usage: list[dict[str, Any]]) -> None:
    lines = [
        "# 开盘支撑压力与T区间",
        "",
        f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "- 用途：开盘后先看支撑/压力，再决定是否低吸、止盈或等待。",
        "- 口径：支撑压力 + 当前价位置 + 同时段量比RVOL + 量价方向VDI + 历史T交易 + 模型概率；AI只做辅助解释。",
        "",
    ]
    if not df.empty:
        lines.append(df.to_markdown(index=False))
    if api_usage:
        lines.extend(["", "## AI调用", "", pd.DataFrame(api_usage).to_markdown(index=False)])
    OUTPUT_MD.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_MD.write_text("\n".join(lines), encoding="utf-8")


def run_opening_levels(
    stock_code: str | None = None,
    stock_name: str | None = None,
    use_ai: bool = True,
) -> pd.DataFrame:
    config = load_yaml_config("config.yaml", DEFAULT_CONFIG)
    rows = build_stock_rows(stock_code or "", stock_name or "")
    try:
        previous = read_csv(OUTPUT_CSV)
    except (OSError, ValueError):
        previous = pd.DataFrame()
    stamp_zones(rows, previous)
    ok_rows = [row for row in rows if row.get("状态") == "成功"]
    api_usage: list[dict[str, Any]] = []
    if use_ai and ok_rows:
        max_ai = int(config.get("opening_levels", {}).get("max_ai_stocks", 4) or 4)
        ai_result, api_usage = call_ai(config, ok_rows[:max_ai])
        for row in rows:
            code = normalize_code(row.get("股票代码", ""))
            if code in ai_result:
                row["AI辅助"] = ai_result[code]
            elif row.get("状态") == "成功":
                row["AI辅助"] = "AI未返回，按算法区间"

    df = pd.DataFrame(rows)
    OUTPUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    temp_csv = OUTPUT_CSV.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        df.to_csv(temp_csv, index=False, encoding="utf-8-sig")
        temp_csv.replace(OUTPUT_CSV)
    finally:
        temp_csv.unlink(missing_ok=True)
    if api_usage:
        pd.DataFrame(api_usage).to_csv(API_USAGE_CSV, index=False, encoding="utf-8-sig")
    write_report(df, api_usage)
    print(f"开盘支撑压力已生成：{OUTPUT_CSV}")
    print(df.to_string(index=False))
    for row in rows:
        print(f"行情检查 {row.get('股票名称', '')}：{row.get('价格来源', row.get('状态', ''))} "
              f"{row.get('实时行情时间', '')}；{row.get('分时结构说明', row.get('执行状态', ''))}")
    return df


def run_opening_levels_live(stock_code: str | None = None) -> pd.DataFrame:
    """Refresh minute-level zones without DS calls or mobile push."""
    return run_opening_levels(stock_code=stock_code, use_ai=False)


if __name__ == "__main__":
    run_opening_levels()
