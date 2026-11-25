from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pandas as pd


REPAIR_DB = Path("output/opening_repair.sqlite3")
NET_TARGET_PCT = 0.20
SLIPPAGE_PCT = 0.10


def opening_repair(
    minutes: pd.DataFrame, now: datetime, previous_close: float, open_price: float,
    reference_price: float, pressure: float, fee_pct: float,
) -> dict:
    clock = now.strftime("%H:%M")
    result = {"开盘修复": "", "首次观察时间": "", "首次修复时间": "", "修复撤销时间": "",
              "修复回放结果": "", "修复剩余净空间": None, "修复行情截至": ""}
    if clock < "09:25" or min(previous_close, open_price) <= 0 or open_price > previous_close * 0.992:
        return result
    result["开盘修复"] = "低开待观察"
    if clock < "09:31" or minutes.empty:
        return result

    start = pd.Timestamp(now.date()) + pd.Timedelta(hours=9, minutes=31)
    end = min(pd.Timestamp(now.replace(tzinfo=None)).floor("min"), start + pd.Timedelta(minutes=29))
    fields = ["open", "high", "low", "close", "volume"]
    if not {"datetime", *fields}.issubset(minutes.columns):
        return result
    bars = minutes.loc[minutes["datetime"].between(start, end), ["datetime", *fields]]
    bars = bars.drop_duplicates("datetime", keep="last").set_index("datetime")
    bars = bars.reindex(pd.date_range(start, end, freq="min"))
    valid = bars[fields].apply(pd.to_numeric, errors="coerce")
    usable = valid.notna().all(axis=1) & valid[fields[:4]].gt(0).all(axis=1) & valid["volume"].ge(0)
    bars = valid.loc[usable.cummin()]
    if bars.empty:
        return result
    result["修复行情截至"] = bars.index[-1].strftime("%H:%M")
    if len(bars) >= 4:
        held_low = bars["low"].cummin().ge(bars.iloc[:3]["low"].min())
        watch = (held_low & bars["close"].diff().gt(0)).iloc[3:]
        if watch.any():
            result["首次观察时间"] = watch[watch].index[0].strftime("%H:%M")
        if watch.iloc[-1]:
            result["开盘修复"] = "低点守住，观察修复"
    if len(bars) < 5:
        return result

    # Use completed five-minute bars and the same VWAP proxy as the historical replay.
    five = bars.resample("5min", closed="right", label="right").agg(
        high=("high", "max"), low=("low", "min"), close=("close", "last"), volume=("volume", "sum"),
    ).iloc[:len(bars) // 5]
    opening = five.iloc[0]
    vwap = (five["close"] * five["volume"]).cumsum() / five["volume"].cumsum()
    first_signal = None
    breach = bars.iloc[5:][bars.iloc[5:]["low"].lt(opening.low)]
    invalidated = breach.index[0] if not breach.empty else None
    for index in (1, 2):
        if index >= len(five):
            break
        moment, bar = five.index[index], five.iloc[index]
        if invalidated is not None and invalidated <= moment:
            break
        if (bar.close > vwap.iloc[index] and bar.close > five.iloc[index - 1].close
                and bar.close >= (opening.high + opening.low) / 2):
            first_signal = moment
            break
    if first_signal is not None:
        result["首次修复时间"] = first_signal.strftime("%H:%M")
        following = bars.loc[bars.index > first_signal]
        result["修复回放结果"] = "待验证" if len(bars) < 30 else "窗口内未触及"
        cost = max(0.0, fee_pct) + SLIPPAGE_PCT
        if not following.empty:
            entry = following.iloc[0].open
            for bar in following.itertuples():
                up = bar.high >= entry * (1 + (cost + NET_TARGET_PCT) / 100)
                down = bar.low <= entry * 0.995
                if up or down:
                    result["修复回放结果"] = "同分钟先后不明" if up and down else "先达净空间目标" if up else "先触风险线"
                    break
        result["开盘修复"] = "开盘修复确认"
        active_five = five if invalidated is None else five.loc[five.index < invalidated]
        if active_five.loc[active_five.index >= first_signal, "close"].gt(opening.high).any():
            result["开盘修复"] = "开盘修复，已收过开盘高点"
        if invalidated is not None:
            result["开盘修复"] = "跌破开盘低点，修复已撤销"
            result["修复撤销时间"] = invalidated.strftime("%H:%M")
        elif clock < "10:00" and bars.index[-1] == end and reference_price > 0 and pressure > 0:
            net_space = round((pressure / reference_price - 1) * 100 - cost, 2)
            result["修复剩余净空间"] = net_space
            if net_space < NET_TARGET_PCT:
                result["开盘修复"] += "，剩余空间不足"
    elif invalidated is not None:
        result["开盘修复"] = "开盘低点已破，未确认修复"
    elif clock >= "09:45":
        result["开盘修复"] = "开盘修复未确认"
    return result


def record_opening_repair(day: str, code: str, result: dict, path: Path = REPAIR_DB) -> None:
    if not (result["首次观察时间"] or result["首次修复时间"]):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS opening_repair (
            day TEXT, code TEXT, through TEXT, result TEXT, PRIMARY KEY (day, code)
        )""")
        db.execute("""INSERT INTO opening_repair VALUES (?, ?, ?, ?)
            ON CONFLICT(day, code) DO UPDATE SET through=excluded.through, result=excluded.result
            WHERE excluded.through >= opening_repair.through""",
            (day, code, result["修复行情截至"],
             json.dumps(result, ensure_ascii=False, allow_nan=False)),
        )


def load_opening_repair(day: str, code: str, path: Path = REPAIR_DB) -> dict:
    if not path.exists():
        return {}
    with closing(sqlite3.connect(path, timeout=2)) as db:
        row = db.execute(
            "SELECT result FROM opening_repair WHERE day = ? AND code = ?", (day, code),
        ).fetchone()
    return json.loads(row[0]) if row else {}
