# -*- coding: utf-8 -*-

from __future__ import annotations

from typing import Any

import pandas as pd

from common import safe_float


MAP_FREEZE_TIME = "10:00"


def _price_profile(frame: pd.DataFrame, reference: float) -> dict[str, float]:
    if frame.empty or reference <= 0:
        return {"poc": reference, "val": reference, "vah": reference}
    typical = (
        pd.to_numeric(frame.get("high", frame["close"]), errors="coerce").fillna(frame["close"])
        + pd.to_numeric(frame.get("low", frame["close"]), errors="coerce").fillna(frame["close"])
        + pd.to_numeric(frame["close"], errors="coerce")
    ) / 3
    volume = pd.to_numeric(frame.get("volume", 1), errors="coerce").fillna(0)
    if float(volume.sum()) <= 0:
        volume = pd.Series(1.0, index=frame.index)
    tick = max(0.01, round(reference * 0.0008, 2))
    buckets = (typical / tick).round() * tick
    profile = pd.DataFrame({"price": buckets, "volume": volume}).groupby("price")["volume"].sum()
    if profile.empty:
        return {"poc": reference, "val": reference, "vah": reference}
    poc = float(profile.idxmax())
    selected: list[float] = []
    accumulated = 0.0
    target = float(profile.sum()) * 0.70
    for price, size in profile.sort_values(ascending=False).items():
        selected.append(float(price))
        accumulated += float(size)
        if accumulated >= target:
            break
    return {"poc": poc, "val": min(selected), "vah": max(selected)}


def _fmt_zone(low: float, high: float) -> str:
    return f"{low:.2f}-{high:.2f}"


def build_daily_price_map(
    daily_df: pd.DataFrame,
    minute_df: pd.DataFrame,
    quote_date: str,
    current_price: float,
    atr: float,
) -> dict[str, Any]:
    """Build a stable intraday value map from data available by 10:00."""
    empty = {
        "daily_bias": "数据不足",
        "daily_location": "未知",
        "location_score": 50.0,
        "fair_value": current_price,
        "support": current_price,
        "pressure": current_price,
        "buy_low": current_price,
        "buy_high": current_price,
        "sell_low": current_price,
        "sell_high": current_price,
        "chase_line": current_price,
        "break_state": "未确认",
        "map_time": "-",
    }
    if minute_df.empty or "datetime" not in minute_df.columns or current_price <= 0:
        return empty

    work = minute_df.copy()
    work["datetime"] = pd.to_datetime(work["datetime"], errors="coerce")
    for column in ["open", "high", "low", "close", "volume"]:
        if column in work.columns:
            work[column] = pd.to_numeric(work[column], errors="coerce")
    work = work.dropna(subset=["datetime", "close"]).sort_values("datetime")
    requested = pd.to_datetime(quote_date, errors="coerce")
    target_date = requested.date() if pd.notna(requested) else work["datetime"].dt.date.max()
    today = work[work["datetime"].dt.date.eq(target_date)].copy()
    if today.empty:
        return empty

    freeze_clock = pd.Timestamp(f"{target_date} {MAP_FREEZE_TIME}")
    frozen = today[today["datetime"].le(freeze_clock)].copy()
    if len(frozen) < 10:
        frozen = today.copy()
    opening = frozen.head(min(31, len(frozen))).copy()
    open_price = safe_float(opening.iloc[0].get("open", opening.iloc[0].get("close", current_price)))
    high_col = "high" if "high" in opening.columns else "close"
    low_col = "low" if "low" in opening.columns else "close"
    opening_high = safe_float(opening[high_col].max())
    opening_low = safe_float(opening[low_col].min())
    volume = pd.to_numeric(frozen.get("volume", 1), errors="coerce").fillna(0)
    opening_vwap = safe_float(frozen["close"].mean())
    if float(volume.sum()) > 0:
        opening_vwap = safe_float((frozen["close"] * volume).sum() / volume.sum())
    profile = _price_profile(frozen, opening_vwap or current_price)

    daily = daily_df.copy()
    if not daily.empty and "date" in daily.columns:
        daily["date"] = pd.to_datetime(daily["date"], errors="coerce")
        completed = daily[daily["date"].dt.date.lt(target_date)]
    else:
        completed = pd.DataFrame()
    previous = completed.iloc[-1] if not completed.empty else pd.Series(dtype=object)
    previous_close = safe_float(previous.get("close", open_price)) or open_price
    previous_high = safe_float(previous.get("high", previous_close)) or previous_close
    previous_low = safe_float(previous.get("low", previous_close)) or previous_close
    pivot = (previous_high + previous_low + previous_close) / 3

    fair_value = (
        opening_vwap * 0.40
        + pivot * 0.25
        + profile["poc"] * 0.20
        + open_price * 0.15
    )
    reference_range = max(
        opening_high - opening_low,
        previous_high - previous_low,
        atr * 0.45,
        fair_value * 0.010,
    )
    support_candidates = [opening_low, profile["val"], pivot - atr * 0.18, fair_value - reference_range * 0.30]
    pressure_candidates = [opening_high, profile["vah"], pivot + atr * 0.18, fair_value + reference_range * 0.30]
    below = [value for value in support_candidates if 0 < value < fair_value]
    above = [value for value in pressure_candidates if value > fair_value]
    support = max(below) if below else fair_value - reference_range * 0.25
    pressure = min(above) if above else fair_value + reference_range * 0.25

    tick = 0.01
    width = max(tick, min(fair_value * 0.0012, reference_range * 0.08))
    buy_center = max(support, fair_value - reference_range * 0.24)
    sell_center = min(pressure, fair_value + reference_range * 0.24)
    minimum_spread = max(tick, fair_value * 0.0045)
    if sell_center - buy_center < minimum_spread:
        half = minimum_spread / 2
        buy_center = fair_value - half
        sell_center = fair_value + half
    buy_low, buy_high = buy_center - width / 2, buy_center + width / 2
    sell_low, sell_high = sell_center - width / 2, sell_center + width / 2

    opening_change = (safe_float(frozen.iloc[-1].get("close", current_price)) / open_price - 1) * 100 if open_price > 0 else 0.0
    gap = (open_price / previous_close - 1) * 100 if previous_close > 0 else 0.0
    if opening_change >= 0.45 and opening_vwap >= fair_value * 0.998:
        daily_bias = "偏强"
    elif opening_change <= -0.45 and opening_vwap <= fair_value * 1.002:
        daily_bias = "偏弱"
    elif gap >= 1.5 and safe_float(frozen.iloc[-1].get("close", 0)) < opening_vwap:
        daily_bias = "高开回落"
    elif gap <= -1.5 and safe_float(frozen.iloc[-1].get("close", 0)) > opening_vwap:
        daily_bias = "低开修复"
    else:
        daily_bias = "震荡"

    denominator = max(tick, sell_center - buy_center)
    location_score = max(0.0, min(100.0, (current_price - buy_center) / denominator * 100))
    daily_location = "低位" if location_score <= 35 else "高位" if location_score >= 65 else "中位"

    latest_three = today.tail(3)
    above_pressure = len(latest_three) >= 3 and bool((latest_three["close"] > pressure).all())
    below_support = len(latest_three) >= 3 and bool((latest_three["close"] < support).all())
    if above_pressure:
        break_state = "向上突破已确认"
    elif below_support:
        break_state = "向下破位已确认"
    else:
        break_state = "结构未破，不切换角色"

    return {
        "daily_bias": daily_bias,
        "daily_location": daily_location,
        "location_score": round(location_score, 1),
        "fair_value": round(fair_value, 2),
        "support": round(support, 2),
        "pressure": round(pressure, 2),
        "buy_low": round(buy_low, 2),
        "buy_high": round(max(buy_high, buy_low + tick), 2),
        "sell_low": round(sell_low, 2),
        "sell_high": round(max(sell_high, sell_low + tick), 2),
        "chase_line": round(fair_value + reference_range * 0.38, 2),
        "break_state": break_state,
        "map_time": frozen["datetime"].max().strftime("%Y-%m-%d %H:%M:%S"),
        "opening_high": round(opening_high, 2),
        "opening_low": round(opening_low, 2),
        "opening_vwap": round(opening_vwap, 2),
        "buy_zone": _fmt_zone(round(buy_low, 2), round(max(buy_high, buy_low + tick), 2)),
        "sell_zone": _fmt_zone(round(sell_low, 2), round(max(sell_high, sell_low + tick), 2)),
    }


def blend_execution_with_daily_map(
    tactical: dict[str, float],
    daily_map: dict[str, Any],
    current_price: float,
    tactical_weight: float = 0.30,
) -> tuple[dict[str, float], dict[str, Any]]:
    """Keep minute execution zones inside the daily map unless structure breaks."""
    if not daily_map or safe_float(daily_map.get("fair_value", 0)) <= 0:
        return tactical, {"daily_guard": "全天地图不足", "daily_role": "未约束"}
    weight = max(0.0, min(0.45, tactical_weight))
    result = dict(tactical)
    upward_break = daily_map.get("break_state") == "向上突破已确认"
    downward_break = daily_map.get("break_state") == "向下破位已确认"
    daily_buy = (safe_float(daily_map["buy_low"]) + safe_float(daily_map["buy_high"])) / 2
    daily_sell = (safe_float(daily_map["sell_low"]) + safe_float(daily_map["sell_high"])) / 2
    tactical_buy = (safe_float(tactical.get("buy_low", daily_buy)) + safe_float(tactical.get("buy_high", daily_buy))) / 2
    tactical_sell = (safe_float(tactical.get("sell_low", daily_sell)) + safe_float(tactical.get("sell_high", daily_sell))) / 2

    if upward_break:
        daily_buy = max(safe_float(daily_map["pressure"]), safe_float(daily_map["opening_vwap"]))
        role = "突破回踩买，原压力转支撑"
    elif downward_break:
        daily_sell = min(safe_float(daily_map["support"]), safe_float(daily_map["opening_vwap"]))
        role = "破位反抽卖，原支撑转压力"
    else:
        role = "买卖角色保持"

    buy_center = daily_buy * (1 - weight) + tactical_buy * weight
    sell_center = daily_sell * (1 - weight) + tactical_sell * weight
    fair = safe_float(daily_map["fair_value"])
    if not upward_break:
        buy_center = min(buy_center, fair * 0.999)
    if not downward_break:
        sell_center = max(sell_center, fair * 1.001)
    minimum_spread = max(0.01, current_price * 0.0045)
    if sell_center - buy_center < minimum_spread:
        sell_center = buy_center + minimum_spread
    width = max(0.01, min(current_price * 0.0008, abs(sell_center - buy_center) * 0.10))
    result.update({
        "buy_low": round(buy_center - width / 2, 2),
        "buy_high": round(buy_center + width / 2, 2),
        "sell_low": round(sell_center - width / 2, 2),
        "sell_high": round(sell_center + width / 2, 2),
        "support": safe_float(daily_map["support"]),
        "pressure": safe_float(daily_map["pressure"]),
    })
    return result, {
        "daily_guard": f"{daily_map['daily_bias']}·{daily_map['daily_location']}·位置{daily_map['location_score']:.0f}",
        "daily_role": role,
    }
