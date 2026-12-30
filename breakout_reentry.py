"""Causal five-minute breakout guard and capped restoration reference."""
from __future__ import annotations

import math

import pandas as pd

from common import safe_float


def breakout_factor(today: pd.DataFrame, as_of, price: float) -> dict:
    if not {"datetime", "high", "low", "close", "volume"} <= set(today) or price <= 0:
        return {}
    now = pd.Timestamp(as_of)
    minutes = today[today["datetime"].between(now.normalize(), now.floor("min"))]
    minutes = minutes.drop_duplicates("datetime", keep="last").set_index("datetime")
    if minutes.empty or now - minutes.index.max() >= pd.Timedelta(minutes=2):
        return {}
    hm = now.strftime("%H:%M")
    if not ("09:30" <= hm <= "11:30" or "13:00" <= hm <= "15:00"):
        return {}
    # Provider bars are end-stamped; discard partial or gapped five-minute buckets.
    minutes = minutes.between_time("09:31", "15:00")
    minutes = minutes[(minutes.index.strftime("%H:%M") <= "11:30") | (minutes.index.strftime("%H:%M") >= "13:01")]
    turnover = minutes["amount"] if "amount" in minutes else minutes["close"] * minutes["volume"]
    minutes = minutes.assign(vwap=turnover.cumsum().div(minutes["volume"].cumsum()))
    bars = minutes.resample("5min", closed="right", label="right").agg(
        high=("high", "max"), low=("low", "min"), close=("close", "last"),
        volume=("volume", "sum"), vwap=("vwap", "last"), count=("close", "count"),
    )
    start = "09:35" if hm <= "11:30" else "13:05"
    bars = bars.between_time(start, hm)
    if len(bars) < 7 or bars.iloc[-1]["count"] != 5:
        return {}
    pending = {}
    confirmed = {}
    for i in range(max(6, len(bars) - 4), len(bars)):
        stamp = bars.index[i]
        prior, impulse = bars.iloc[i-6:i], bars.iloc[i]
        if not prior["count"].eq(5).all() or impulse["count"] != 5:
            continue
        pivot = prior["high"].max()
        baseline = prior["volume"].median()
        recent_range = (prior["high"] - prior["low"]).median()
        if baseline <= 0 or not impulse["close"] >= max(pivot + 0.0099, impulse["vwap"]):
            continue
        ratio = impulse["volume"] / baseline
        if ratio < 1.6 or price < pivot or price < bars.iloc[-1]["vwap"]:
            continue
        candidate = {"突破分界": round(pivot, 2), "突破量倍数": round(ratio, 2), "突破时间": str(stamp)}
        if i == len(bars) - 1:
            pending = {**candidate, "突破状态": "放量突破，等待守住"}
            continue
        follow = bars.iloc[i+1:]
        tolerance = max(0.01, pivot * 0.001)
        if (not follow["count"].eq(5).all() or (follow["close"] < pivot).any()
                or (follow["low"] < pivot - tolerance).any()):
            continue
        accepted = follow.index[0]
        if now >= accepted + pd.Timedelta(minutes=10):
            continue
        cap = math.floor((pivot + min(pivot * 0.0035, max(0.01, recent_range / 2))) * 100 + 1e-8) / 100
        confirmed = {**candidate, "突破状态": "突破守住，旧卖区失效", "突破确认时间": str(accepted),
                     "恢复底仓区间": f"{pivot:.2f}-{cap:.2f}", "恢复参考上限": cap,
                     "突破有效至": str(accepted + pd.Timedelta(minutes=10))}
        break
    return confirmed or pending


def restoration_zone(row: dict, sold_time: str, now, quote, ask: float) -> tuple[float, float, pd.Timestamp] | None:
    confirmed = pd.to_datetime(row.get("突破确认时间"), errors="coerce")
    expiry = pd.to_datetime(row.get("突破有效至"), errors="coerce")
    sold = pd.to_datetime(f"{now.date()} {sold_time}", errors="coerce")
    low, cap = safe_float(row.get("突破分界")), safe_float(row.get("恢复参考上限"))
    if (pd.isna(confirmed) or pd.isna(expiry) or pd.isna(sold) or not sold <= confirmed <= quote
            or now >= expiry or not 0 < low <= cap or ask < low):
        return None
    return low, cap, expiry
