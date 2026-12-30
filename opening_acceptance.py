"""Short-window pullback acceptance for the first 20 completed trading minutes."""
import math

import pandas as pd


OPENING_CAUTION = "回踩有承接，先别急卖"
OPENING_CONFIRMED = "突破前高并守住"


def opening_sell_watch(today: pd.DataFrame, as_of, previous_close: float) -> dict:
    """Price an early rebound observation from prior close, before the first 5m bars."""
    if not {"datetime", "high", "low", "close"} <= set(today) or previous_close <= 0:
        return {}
    now = pd.Timestamp(as_of)
    start = now.normalize() + pd.Timedelta(hours=9, minutes=31)
    if not start <= now < start + pd.Timedelta(minutes=20):
        return {}
    bars = (today[today["datetime"].between(start, now.floor("min"))]
            .drop_duplicates("datetime", keep="last").set_index("datetime").sort_index())
    if len(bars) < 3 or not bars.index.equals(pd.date_range(start, bars.index[-1], freq="min")):
        return {}
    last = bars.iloc[-1]
    expiry = bars.index[-1] + pd.Timedelta(seconds=90)
    if (now >= expiry or bars["low"].iloc[:2].min() > previous_close * 0.99
            or last["close"] < previous_close * 0.995):
        return {}
    anchor = math.ceil(previous_close * 1.01 * 100 - 1e-8) / 100
    # Freeze width from the first three minutes so a price spike cannot move its own target.
    width = min(0.06, max(0.02, round(float((bars.high - bars.low).iloc[:3].median()) * 0.15, 2)))
    return {"早盘卖出观察区": f"{anchor - width:.2f}-{anchor + width:.2f}",
            "早盘卖区分钟时间": str(bars.index[-1]), "早盘卖区有效至": str(expiry)}


def opening_failed_retest(today: pd.DataFrame, as_of, price: float) -> dict:
    if not {"datetime", "high", "close"} <= set(today) or price <= 0:
        return {}
    now = pd.Timestamp(as_of)
    start = now.normalize() + pd.Timedelta(hours=9, minutes=31)
    if not start <= now < start + pd.Timedelta(minutes=20):
        return {}
    bars = (today[today["datetime"].between(start, now.floor("min"))]
            .drop_duplicates("datetime", keep="last").set_index("datetime").sort_index())
    if len(bars) < 5 or not bars.index.equals(pd.date_range(start, bars.index[-1], freq="min")):
        return {}
    for i in range(max(4, len(bars) - 2), len(bars)):
        first = bars.iloc[:i - 1]["high"].idxmax()
        peak = float(bars.at[first, "high"])
        dip = bars.loc[(bars.index > first) & (bars.index < bars.index[i]), "close"]
        stamp = bars.index[i]
        expiry = stamp + pd.Timedelta(seconds=90)
        if now >= expiry or dip.empty or peak <= 0 or price >= peak or dip.min() > peak * 0.995:
            continue
        retest = bars.iloc[i]
        if retest["high"] >= peak * 0.999 and retest["close"] <= peak * 0.997 and not bars.iloc[i + 1:]["close"].ge(peak).any():
            return {"开盘冲高未站稳时间": str(stamp), "开盘前高参考": round(peak, 2),
                    "开盘冲高收价": round(float(retest["close"]), 2), "开盘冲高提醒有效至": str(expiry)}
    return {}


def opening_acceptance(today: pd.DataFrame, as_of, price: float, previous_high: float) -> dict:
    if not {"datetime", "high", "low", "close", "volume"} <= set(today) or min(price, previous_high) <= 0:
        return {}
    now = pd.Timestamp(as_of)
    start = now.normalize() + pd.Timedelta(hours=9, minutes=31)
    cutoff = start + pd.Timedelta(minutes=20)
    if not start <= now < cutoff:
        return {}
    rows = (today.loc[today["datetime"].between(start, now.floor("min"))]
            .drop_duplicates("datetime", keep="last").set_index("datetime").sort_index())
    if len(rows) < 5 or now - rows.index[-1] >= pd.Timedelta(minutes=2):
        return {}
    if not rows.index.equals(pd.date_range(start, rows.index[-1], freq="min")):
        return {}
    if rows[["high", "low", "close", "volume"]].isna().any().any() or not rows["volume"].gt(0).all():
        return {}
    turnover = rows["close"] * rows["volume"]
    if "amount" in rows:
        turnover = rows["amount"].where(rows["amount"].gt(0), turnover)
    rows["vwap"] = turnover.cumsum() / rows["volume"].cumsum()
    prior_volume = rows["volume"].shift().rolling(3).median()
    volume_surge = rows["volume"].ge(prior_volume * 1.5)
    for end in range(len(rows) - 1, 3, -1):
        prior = rows.iloc[:end - 2]
        pullback = rows.iloc[end - 2:end + 1]
        top = float(prior["high"].max())
        key = max(previous_high, float(rows["high"].iloc[0]))
        if not prior["close"].gt(key).any() or top <= pullback["close"].iloc[-1]:
            continue
        if not (pullback["close"].iloc[0] < prior["close"].iloc[-1]
                and pullback["low"].diff().iloc[1:].gt(0).all()
                and pullback["volume"].diff().iloc[1:].lt(0).all()
                and pullback["close"].gt(pullback["vwap"]).all()
                and pullback["low"].iloc[-1] >= pullback["vwap"].iloc[-1]):
            continue
        signal = pullback.index[-1]
        floor = float(pullback["low"].iloc[0])
        later = rows.iloc[end + 1:]
        if (price < max(floor, float(rows["vwap"].iloc[-1])) or later["low"].lt(floor).any()
                or later["close"].lt(later["vwap"]).any()):
            continue
        holds = later["close"].gt(top)
        surge = volume_surge.reindex(later.index)
        pairs = holds & holds.shift(fill_value=False) & (surge | surge.shift(fill_value=False))
        confirmations = pairs[pairs & (pairs.index < signal + pd.Timedelta(minutes=5))].index
        confirmed = len(confirmations) > 0 and holds.iloc[-2:].all() and price > top
        stamp = confirmations[0] if confirmed else signal
        expiry = min(cutoff, stamp + pd.Timedelta(minutes=5))
        if now >= expiry:
            continue
        return {"开盘承接状态": OPENING_CONFIRMED if confirmed else OPENING_CAUTION,
                "开盘承接时间": str(stamp),
                "开盘承接有效至": str(expiry), "开盘承接前高": round(top, 2),
                "开盘承接均价": round(float(rows["vwap"].iloc[-1]), 2)}
    return {}
