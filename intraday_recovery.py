"""Independent VWAP recovery observation; never overrides execution risk gates."""
from __future__ import annotations

from datetime import datetime
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd
from common import safe_float


NET_TARGET = 0.20
SLIPPAGE = 0.10


def buy_veto(trend_gate: str, recovery: dict) -> str:
    phase = recovery.get("盘面观察", "")
    if str(trend_gate).startswith("禁止低吸"):
        return "趋势未止跌，禁止低吸"
    if not phase or (not recovery.get("修复确认时间") and ("均价下" in phase or "等待5分钟确认" in phase)):
        return "分时修复未确认"
    net = safe_float(recovery.get("盘面剩余净空间"), None)
    if net is None or safe_float(recovery.get("盘面最近压力")) <= 0:
        return "缺少最近压力，无法验证净空间"
    if net < NET_TARGET:
        return f"到最近压力 {safe_float(recovery['盘面最近压力']):.2f} 净空间 {net:.2f}%，不足 {NET_TARGET:.2f}%"
    return ""


def rebound_pressure(minutes: pd.DataFrame, as_of) -> dict:
    """Prior minute highs provide an observed ceiling, not an execution signal."""
    if not {"datetime", "high", "low", "close"} <= set(minutes):
        return {}
    now = pd.Timestamp(as_of)
    hm = now.strftime("%H:%M")
    if not ("09:50" <= hm < "11:30" or "13:12" <= hm < "14:57"):
        return {}
    start = now.normalize() + pd.Timedelta(hours=9 if now.hour < 12 else 13, minutes=31 if now.hour < 12 else 1)
    bars = (minutes[minutes["datetime"].between(start, now.floor("min"))]
            .drop_duplicates("datetime", keep="last").set_index("datetime").sort_index().tail(13))
    if (len(bars) < 9 or now - bars.index[-1] >= pd.Timedelta(seconds=90)
            or not bars.index.equals(pd.date_range(bars.index[0], bars.index[-1], freq="min"))):
        return {}
    prior, last = bars.iloc[:-1], bars.iloc[-1]
    ceiling, floor = float(prior.high.max()), float(prior.low.min())
    if not 0 < floor < ceiling or ceiling / floor < 1.006 or prior.close.iloc[-1] < floor * 1.003:
        return {}
    width = min(0.05, max(0.02, round(float((prior.high - prior.low).median()) * 0.5, 2)))
    low = round(ceiling - width, 2)
    return {"反弹压力观察区": f"{low:.2f}-{ceiling:.2f}", "反弹压力分钟": str(bars.index[-1]),
            "反弹压力触及": "是" if last.high >= low and last.low <= ceiling else "否",
            "反弹压力有效至": str(bars.index[-1] + pd.Timedelta(seconds=90))}


def recovery_bars(minutes: pd.DataFrame, as_of: datetime, *, latest_segment: bool = False) -> pd.DataFrame:
    if minutes.empty or not {"datetime", "open", "high", "low", "close", "volume"} <= set(minutes):
        return pd.DataFrame()
    end = pd.Timestamp(as_of.replace(tzinfo=None)).floor("min")
    m = minutes.loc[minutes["datetime"].between(end.normalize(), end)].copy()
    m = m.drop_duplicates("datetime", keep="last").sort_values("datetime").set_index("datetime")
    clock = m.index.strftime("%H:%M")
    m = m.loc[((clock >= "09:31") & (clock <= "11:30")) | ((clock >= "13:01") & (clock <= "15:00"))]
    if m.empty or (not latest_segment and m.index[0].strftime("%H:%M") != "09:31"):
        return pd.DataFrame()
    amount = m.get("amount", m["close"] * m["volume"])
    m = m.assign(amount=amount)
    m["vwap"] = amount.cumsum() / m["volume"].cumsum().where(lambda v: v.gt(0))
    bars = m.resample("5min", label="right", closed="right").agg(
        high=("high", "max"), low=("low", "min"), close=("close", "last"),
        vwap=("vwap", "last"), count=("close", "count"), amount=("amount", "sum"), volume=("volume", "sum"),
    )
    bars = bars.loc[(bars.index <= end) & bars["count"].eq(5)].dropna()
    # Missing bars must not be bridged or treated as a valid session VWAP.
    expected = pd.date_range(end.normalize() + pd.Timedelta(hours=9, minutes=35), end, freq="5min")
    times = expected.strftime("%H:%M")
    expected = expected[(times <= "11:30") | ((times >= "13:05") & (times <= "15:00"))]
    if latest_segment:
        expected = expected[expected.hour >= 13] if end.hour >= 13 else expected[expected.hour < 12]
    aligned = bars.reindex(expected)
    if latest_segment:
        # Rebase VWAP on the contiguous tail; do not invent volume across gaps.
        tail = aligned.loc[aligned["count"].notna().iloc[::-1].cummin().iloc[::-1]].copy()
        tail["vwap"] = tail["amount"].cumsum() / tail["volume"].cumsum().replace(0, float("nan"))
        return tail.dropna(subset=["vwap"])
    return aligned.loc[aligned["count"].notna().cummin()]


def recovery_events(bars: pd.DataFrame, version: int = 1) -> list[tuple[pd.Timestamp, str]]:
    events = []
    reclaim = None
    for i in range(2, len(bars)):
        a, b, c = (bars.iloc[j] for j in (i - 2, i - 1, i))
        t = bars.index[i]
        if t - bars.index[i - 2] != pd.Timedelta(minutes=10):
            reclaim = None
            continue
        crossed = a.close <= a.vwap and b.close > b.vwap
        if version == 1:
            if crossed and c.close > c.vwap and c.low >= b.low:
                events.append((t, "修复确认"))
            continue
        if crossed:
            reclaim = (bars.index[i - 1], b.low)
        if reclaim is None:
            continue
        started, floor = reclaim
        if c.close <= c.vwap or c.low < floor or t - started > pd.Timedelta(minutes=15):
            reclaim = None
        elif c.low <= c.vwap * 1.0012 and c.close <= c.vwap * 1.005:
            events.append((t, "均价回踩守住"))
            reclaim = None
    return events


def recovery_snapshot(minutes: pd.DataFrame, as_of: datetime, price: float, fee: float) -> dict:
    bars = recovery_bars(minutes, as_of)
    if bars.empty:
        return {}
    latest = bars.iloc[-1]
    stamp = bars.index[-1]
    now = as_of.replace(tzinfo=None)
    if not pd.Timedelta(0) <= now - stamp < pd.Timedelta(minutes=6):
        return {}
    events = recovery_events(bars, version=2)
    levels = bars.high.tail(6)
    above = levels[levels.gt(price)]
    pressure = float(above.min()) if not above.empty and price > 0 else None
    net = round((pressure / price - 1) * 100 - fee - SLIPPAGE, 2) if pressure else None
    event_time = events[-1][0] if events else None
    phase = "均价下方，修复未确认"
    confirmed_at = None
    if latest.close > latest.vwap:
        phase = "均价上方，等待回踩确认"
        if latest.close > latest.vwap * 1.005:
            phase = "离均价较远，等待回踩"
        elif event_time is not None and now - event_time < pd.Timedelta(minutes=15):
            since = bars.loc[event_time:]
            retest_low = since.iloc[0].low
            if since.close.gt(since.vwap).all() and since.low.ge(retest_low).all():
                confirmed_at = event_time
                phase = "均价回踩守住"
    recent = minutes.loc[minutes.datetime.between(stamp, pd.Timestamp(now))].sort_values("datetime")
    if len(recent) >= 2:
        closes = recent.close.iloc[-2:]
        if closes.iloc[-2] <= latest.vwap < closes.iloc[-1] and confirmed_at is None:
            phase = "1分钟收回均价，等待5分钟确认"
        elif closes.iloc[-1] <= latest.vwap and latest.close > latest.vwap:
            phase = "1分钟回落至均价下，等待复核"
            confirmed_at = None
    return {
        "盘面观察": phase, "盘面截至": stamp.strftime("%Y-%m-%d %H:%M"),
        "修复确认时间": confirmed_at.strftime("%H:%M") if confirmed_at is not None else "",
        "盘面最近压力": pressure, "盘面剩余净空间": net,
    }


def record_decisions(rows: list[tuple], path: Path = Path("output/intraday_recovery.sqlite3")) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS recovery_decisions (
            snapshot TEXT, code TEXT, result TEXT, PRIMARY KEY (snapshot, code)
        )""")
        db.executemany("INSERT OR IGNORE INTO recovery_decisions VALUES (?, ?, ?)", [
            (snapshot, code, json.dumps(result, ensure_ascii=False, default=str))
            for snapshot, code, result in rows
        ])
