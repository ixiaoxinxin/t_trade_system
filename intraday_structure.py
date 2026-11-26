"""Current-session structure and observed price bands, independent of opening bias."""
from __future__ import annotations

from datetime import datetime

import pandas as pd

from intraday_recovery import recovery_bars


def observed_bands(low: float, high: float, price: float) -> dict:
    if not 0 < low <= price <= high or round(high - low, 2) < 0.02:
        return {}
    width = max(0.01, round(min((high - low) * 0.15, price * 0.0012), 2))
    return {
        "support": low, "pressure": high,
        "buy_low": low, "buy_high": round(min(price, low + width), 2),
        "sell_low": round(max(price, high - width), 2), "sell_high": high,
    }


def recent_preview(minutes: pd.DataFrame, now: pd.Timestamp, price: float, edge: float = 0,
                   side: int = 0, after: pd.Timestamp | None = None) -> dict:
    if minutes.empty or not {"datetime", "low", "high", "close"} <= set(minutes):
        return {}
    start = now.normalize() + (pd.Timedelta(hours=13, minutes=1) if now.hour >= 13 else pd.Timedelta(hours=9, minutes=31))
    if after is not None:
        start = max(start, after + pd.Timedelta(minutes=1))
    end = now.floor("min")
    start = max(start, end - pd.Timedelta(minutes=9))
    window = minutes.loc[minutes["datetime"].between(start, end)].drop_duplicates("datetime", keep="last")
    window = window.set_index("datetime").reindex(pd.date_range(start, end, freq="min"))
    valid = window[["low", "high", "close"]].notna().all(axis=1)
    if side:
        valid &= (window["close"] - edge).mul(side).gt(0)
    tail = window.loc[valid.iloc[::-1].cummin().iloc[::-1]]
    if len(tail) < 3:
        return {}
    bands = observed_bands(round(float(tail.low.min()), 2), round(float(tail.high.max()), 2), price)
    return {**bands, "time": tail.index[-1].strftime("%Y-%m-%d %H:%M")} if bands else {}


def current_structure(minutes: pd.DataFrame, as_of: datetime, price: float) -> dict:
    bars = recovery_bars(minutes, as_of)
    now = pd.Timestamp(as_of.replace(tzinfo=None))
    afternoon = now.strftime("%H:%M") >= "13:00"
    if not bars.empty:
        bars = bars.loc[(bars.index.hour >= 13) if afternoon else (bars.index.hour < 12)]
    local_basis = len(bars) < 3 or now - bars.index[-1] >= pd.Timedelta(minutes=6)
    if local_basis:
        bars = recovery_bars(minutes, as_of, latest_segment=True)
    if len(bars) < 3 or now - bars.index[-1] >= pd.Timedelta(minutes=6) or price <= 0:
        preview = recent_preview(minutes, now, price)
        if preview:
            return {"state": "分时观察", "reason": "按近期连续1分钟线给出参考区间，方向待确认",
                    "preview": True, **preview}
        return {"state": "等待完整分时", "time": "", "reason": "最近连续完整5分钟线不足三根，暂不生成区间"}

    previous, last = bars.iloc[-2], bars.iloc[-1]
    two = bars.iloc[-2:]
    offset = two["close"] / two["vwap"] - 1
    # Separate the reference zone from the bars that are testing it.
    base = bars.iloc[:-2].tail(6)
    upper, lower = float(base.high.max()), float(base.low.min())
    up = offset.ge(0.001).all() and last.close >= previous.close and last.low >= previous.low
    down = offset.le(-0.001).all() and last.close <= previous.close and last.high <= previous.high
    if two.close.gt(upper).all() or up:
        state, reason = "偏强", "连续两根5分钟线站稳，分时结构偏强"
    elif two.close.lt(lower).all() or down:
        state, reason = "偏弱", "连续两根5分钟线走弱，分时结构偏弱"
    elif offset.abs().le(0.001).any() or offset.iloc[0] * offset.iloc[1] <= 0:
        state, reason = "震荡", "价格围绕均价波动"
    else:
        state, reason = "过渡待确认", "分时方向尚未确认"
    if local_basis:
        reason += "；全天分钟有缺口，使用近期连续分时"
    stamp = bars.index[-1].strftime("%Y-%m-%d %H:%M")

    # An intrabar break invalidates the zone immediately, but cannot confirm a new trend.
    observed = bars.tail(2 if state in {"偏强", "偏弱"} else 4)
    low, high = round(float(observed.low.min()), 2), round(float(observed.high.max()), 2)
    if not low <= price <= high:
        side = "向上突破" if price > high else "向下跌破"
        preview = recent_preview(minutes, now, price, high if price > high else low,
                                 1 if price > high else -1, bars.index[-1])
        if preview:
            return {"state": "分时观察", "reason": f"{side}后形成新观察区，旧区间不再使用",
                    "preview": True, **preview}
        return {"state": "过渡待确认", "time": stamp, "reason": f"现价{side}分时区间，旧区间已撤销"}
    bands = observed_bands(low, high, price)
    if not bands:
        return {"state": state, "time": stamp, "reason": "分时区间太窄，暂不列买卖价"}
    if state == "过渡待确认":
        return {"state": "分时观察", "time": stamp, "reason": f"{reason}，区间仅作参考",
                "preview": True, **bands}
    return {
        "state": state, "time": stamp, "reason": reason, **bands,
    }
