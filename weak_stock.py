"""Weak-stock observations and an explicitly recorded sell-first leg."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path

import pandas as pd

from intraday_recovery import SLIPPAGE, recovery_bars
from trade_journal import calculate_commission, calculate_sell_stamp_tax


STATE = Path("output/weak_stock.sqlite3")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=2)
    db.execute("""CREATE TABLE IF NOT EXISTS sell_legs (
        day TEXT, code TEXT, time TEXT, price REAL, shares INTEGER, PRIMARY KEY (day, code)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS sector_ticks (
        name TEXT, time TEXT, change REAL, PRIMARY KEY (name, time)
    )""")
    return db


def buy_tickets(day: str, path: Path = STATE) -> dict:
    if not path.exists():
        return {}
    with closing(sqlite3.connect(path, timeout=1)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='buy_tickets'").fetchone():
            return {}
        return {code: json.loads(raw) for code, raw in db.execute("SELECT code, data FROM buy_tickets WHERE day=?", (day,))}


def save_buy_ticket(day: str, code: str, ticket: dict | None, path: Path = STATE) -> None:
    with closing(connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS buy_tickets (day TEXT, code TEXT, data TEXT, PRIMARY KEY(day, code))")
        if ticket is None:
            db.execute("DELETE FROM buy_tickets WHERE day=? AND code=?", (day, code))
        else:
            db.execute("INSERT OR REPLACE INTO buy_tickets VALUES (?, ?, ?)", (day, code, json.dumps(ticket)))


def sell_legs(day: str, path: Path = STATE) -> dict:
    if not path.exists():
        return {}
    with closing(connect(path)) as db:
        return {code: (time, price, shares) for code, time, price, shares in db.execute(
            "SELECT code,time,price,shares FROM sell_legs WHERE day=?", (day,),
        )}


def set_sell_leg(day: str, code: str, leg: tuple | None, path: Path = STATE) -> None:
    with closing(connect(path)) as db, db:
        if leg is None:
            db.execute("DELETE FROM sell_legs WHERE day=? AND code=?", (day, code))
        else:
            db.execute("INSERT OR REPLACE INTO sell_legs VALUES (?,?,?,?,?)", (day, code, *leg))


def rebuy_net(sold: float, ask: float, shares: int) -> tuple[float, float]:
    sale, purchase = sold * shares, ask * shares
    fees = calculate_commission(sale) + calculate_sell_stamp_tax(sale) + calculate_commission(purchase)
    net = sale - purchase - fees - purchase * SLIPPAGE / 100
    return round(net, 2), round(net / sale * 100, 2)


def sector_ticks(snapshot: pd.DataFrame, now: datetime, path: Path = STATE) -> dict[str, list]:
    if not {"所属板块", "板块涨跌幅", "生成时间"} <= set(snapshot):
        return {}
    values = snapshot[["所属板块", "生成时间", "板块涨跌幅"]].copy()
    values["生成时间"] = pd.to_datetime(values["生成时间"], errors="coerce")
    values["板块涨跌幅"] = pd.to_numeric(values["板块涨跌幅"], errors="coerce")
    cutoff = pd.Timestamp(now) - pd.Timedelta(minutes=30)
    values = values[values["生成时间"].between(cutoff, now)].dropna()
    with closing(connect(path)) as db, db:
        db.executemany("INSERT OR IGNORE INTO sector_ticks VALUES (?,?,?)",
                       [(name, f"{stamp:%Y-%m-%d %H:%M:%S}", change)
                        for name, stamp, change in values.itertuples(index=False, name=None)])
        history: dict[str, list] = {}
        for name, stamp, change in db.execute("SELECT name,time,change FROM sector_ticks WHERE time BETWEEN ? AND ? ORDER BY time",
                                              (str(cutoff), str(now))):
            history.setdefault(name, []).append((pd.Timestamp(stamp), change))
    return history


def low_rebound_watch(minutes: pd.DataFrame, as_of: datetime, price: float) -> dict:
    """Detect a local rebound without clearing a stop or authorizing a trade."""
    columns = ["datetime", "high", "low", "close", "volume"]
    if not set(columns) <= set(minutes) or not price > 0:
        return {}
    now = pd.Timestamp(as_of)
    clock = now.strftime("%H:%M")
    if not ("09:31" <= clock < "11:30" or "13:01" <= clock < "15:00"):
        return {}
    start = now.normalize() + pd.Timedelta(hours=9 if now.hour < 12 else 13, minutes=31 if now.hour < 12 else 1)
    end = now.floor("min")
    bars = (minutes.loc[minutes.datetime.between(max(start, end - pd.Timedelta(minutes=45)), end), columns]
            .drop_duplicates("datetime", keep="last").set_index("datetime"))
    bars = bars.reindex(pd.date_range(max(start, end - pd.Timedelta(minutes=45)), end, freq="min"))
    valid = bars.notna().all(axis=1) & bars.gt(0).all(axis=1)
    bars = bars.loc[valid.iloc[::-1].cummin().iloc[::-1]]
    if len(bars) < 11:
        return {}
    high, low, close, volume = (bars[k].to_numpy() for k in ("high", "low", "close", "volume"))
    surge = (bars.volume / bars.volume.shift().rolling(6).median()).to_numpy()
    pivots = [i for i in range(1, len(bars) - 1) if low[i] <= low[i-1] and low[i] < low[i+1]]
    best = {}
    best_at = None
    for bottom in pivots:
        if not any(surge[i] >= 2 and close[i] < close[i-1] for i in range(max(6, bottom-4), bottom+1)):
            continue
        if max(high[max(0, bottom-12):bottom]) < low[bottom] * 1.01:
            continue
        for retest in pivots:
            if not 3 <= retest - bottom <= 8 or low[retest] <= low[bottom] or min(low[bottom+1:retest]) < low[bottom]:
                continue
            level = max(high[bottom+1:retest])
            floor = low[retest]
            if level < low[bottom] * 1.004 or price < floor or min(low[retest+1:]) < floor:
                continue
            for j in range(retest+2, min(retest+7, len(bars))):
                if min(close[j-1:j+1]) <= level:
                    continue
                stamp = bars.index[j]
                expires = stamp + pd.Timedelta(minutes=25)
                if now < expires and (best_at is None or stamp > best_at):
                    best_at = stamp
                    best = {"低位反弹确认时间": str(stamp), "低位反弹突破位": float(level),
                            "低位反弹失效线": float(floor), "低位反弹有效至": str(expires)}
                break
    return best


def weak_observations(minutes: pd.DataFrame, now: datetime, repair: dict, prev_close: float, sector: list) -> dict:
    result = {"下杀衰竭": "未确认", "均价修复": "未确认", "弱转强": "未确认"}
    if minutes.empty or not {"datetime", "low", "high", "close", "volume"} <= set(minutes):
        return {key: "分时不足" for key in result}
    end = pd.Timestamp(now).floor("min")
    recent = minutes[minutes.datetime.between(end - pd.Timedelta(minutes=24), end)].sort_values("datetime")
    recent = recent.drop_duplicates("datetime", keep="last").set_index("datetime")
    recent = recent.reindex(pd.date_range(end - pd.Timedelta(minutes=24), end, freq="min"))
    valid = recent[["low", "high", "close", "volume"]].notna().all(axis=1)
    recent = recent.loc[valid.iloc[::-1].cummin().iloc[::-1]]
    pivots = [i for i in range(1, len(recent) - 1)
              if recent.low.iloc[i] < recent.low.iloc[i - 1] and recent.low.iloc[i] <= recent.low.iloc[i + 1]]
    if len(pivots) >= 2:
        a, b = pivots[-2:]
        if b - a >= 2 and a >= 2:
            down_volume = recent.volume.where(recent.close.diff().lt(0))
            first = down_volume.iloc[a-2:a+1].mean()
            second = down_volume.iloc[max(a+1, b-2):b+1].mean()
            rebound = recent.high.iloc[a+1:b].max()
            if (recent.low.iloc[b] >= recent.low.iloc[a] and 0 < second < first
                    and recent.close.iloc[-1] > rebound and recent.low.iloc[b+1:].min() >= recent.low.iloc[b]):
                result["下杀衰竭"] = "二次下探守低且缩量，已收过小反弹高点"
    repair_time = repair.get("修复确认时间")
    if repair_time:
        result["均价修复"] = f"回踩守住 · {repair_time}"

    bars = recovery_bars(minutes, now)
    if len(bars) < 5 or end - bars.index[-1] >= pd.Timedelta(minutes=6):
        return result
    last = bars.tail(5)
    if last.index[-1] - last.index[0] != pd.Timedelta(minutes=20):
        return result
    earlier, pullback, breakout, hold = (last.iloc[i] for i in (1, 2, 3, 4))
    # A local rebound high must predate the pullback and breakout.
    level = earlier.high
    if not (earlier.high >= last.iloc[0].high and pullback.high < level
            and breakout.close > level and hold.close > level and hold.low >= level
            and hold.close > hold.vwap and breakout.volume > pullback.volume):
        return result
    result["弱转强"] = "突破守住，待板块相对强弱验证"
    start, finish = last.index[2], last.index[4]
    if prev_close > 0:
        old = [(t, x) for t, x in sector if start - pd.Timedelta(minutes=5) <= t <= start]
        new = [(t, x) for t, x in sector if finish - pd.Timedelta(minutes=5) <= t <= finish]
        if old and new:
            before = (pullback.close / prev_close - 1) * 100 - old[-1][1]
            after = (hold.close / prev_close - 1) * 100 - new[-1][1]
            result["弱转强"] = (f"放量突破且相对板块转强 · {finish:%H:%M}"
                            if before <= 0 < after else "突破守住，未证实相对板块由弱转强")
    return result
