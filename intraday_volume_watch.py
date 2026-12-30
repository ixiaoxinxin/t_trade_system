"""Measure short-term volume, direction, and price acceptance without tick assumptions."""
import pandas as pd


def volume_watch(today: pd.DataFrame, as_of, price: float) -> dict:
    if not {"datetime", "high", "low", "close", "volume"} <= set(today) or price <= 0:
        return {}
    now = pd.Timestamp(as_of)
    end = now.floor("min")
    hm = end.strftime("%H:%M")
    if not ("09:30" <= hm <= "11:30" or "13:00" <= hm <= "15:00"):
        return {}
    start_hm = "09:31" if hm <= "11:30" else "13:01"
    rows = today.loc[today["datetime"].between(now.normalize(), end)].drop_duplicates("datetime", keep="last")
    rows = rows.set_index("datetime").sort_index()
    segment = rows.between_time(start_hm, hm).tail(35)
    if segment.empty or now - segment.index[-1] >= pd.Timedelta(minutes=2):
        return {}
    end = segment.index[-1]
    if len(segment) != 35 or not segment.index.equals(pd.date_range(end - pd.Timedelta(minutes=34), end, freq="min")):
        return {}
    if segment[["volume", "close", "high", "low"]].isna().any().any() or (segment["volume"] < 0).any():
        return {}
    volumes = segment["volume"].to_numpy().reshape(7, 5).sum(axis=1)
    baseline = float(pd.Series(volumes[:6]).median())
    if baseline <= 0 or volumes[-1] <= 0:
        return {}
    ratio = volumes[-1] / baseline
    recent = segment.tail(5)
    change = segment["close"].diff().tail(5)
    direction = (recent.loc[change.gt(0), "volume"].sum() - recent.loc[change.lt(0), "volume"].sum()) / volumes[-1]
    daily_vol = rows["volume"].clip(lower=0).cumsum()
    amount = rows["close"] * rows["volume"]
    if "amount" in rows:
        amount = rows["amount"].where(rows["amount"] > 0, amount)
    vwap = amount.cumsum().div(daily_vol).reindex(recent.index)
    above = int(recent["close"].gt(vwap).sum())
    below = int(recent["close"].lt(vwap).sum())
    high, low = recent["high"].max(), recent["low"].min()
    position = (recent["close"].iloc[-1] - low) / (high - low) if high > low else 0.5
    if ratio >= 1.6 and direction >= 0.30 and above >= 4 and position >= 0.70 and price >= vwap.iloc[-1]:
        label, veto = "放量上攻，暂停先卖", "先卖后买"
    elif ratio >= 1.6 and direction <= -0.30 and below >= 4 and position <= 0.30 and price <= vwap.iloc[-1]:
        label, veto = "放量下压，暂停低吸", "先买后卖"
    else:
        label, veto = ("放量但未确认方向" if ratio >= 1.6 else "量价无异常"), ""
    return {"短窗量倍数": round(float(ratio), 2), "方向量差": round(float(direction), 2),
            "均价上方分钟数": above, "量价监控": label, "拦截路径": veto}
