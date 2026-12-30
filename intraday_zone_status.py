"""Keep zone identity separate from each new calculation and trend observation."""
import pandas as pd


ZONE_TIMES = {"买进区间": "买区更新时间", "卖出区间": "卖区更新时间"}


def sell_zone_void(row: dict) -> bool:
    return "旧卖区失效" in str(row.get("突破状态", ""))


def stamp_zones(rows: list[dict], previous: pd.DataFrame) -> None:
    old = (previous.drop_duplicates("股票代码", keep="last").set_index("股票代码").to_dict("index")
           if "股票代码" in previous else {})
    for row in rows:
        stamp = row.get("刷新时间", "")
        before = old.get(row.get("股票代码"), {})
        if sell_zone_void(row):
            row["卖出区间"] = "-"
        for zone, key in ZONE_TIMES.items():
            band = row.get(zone, "-")
            previous_stamp = before.get(key, "")
            if not stamp or band in {"", "-"}:
                row[key] = ""
            elif band == before.get(zone) and isinstance(previous_stamp, str) and previous_stamp[:10] == stamp[:10] and previous_stamp <= stamp:
                row[key] = previous_stamp
            else:
                row[key] = stamp


def upside_watch(minutes: pd.DataFrame, as_of, price: float) -> dict:
    if not {"datetime", "high", "close", "volume"} <= set(minutes):
        return {}
    now = pd.Timestamp(as_of)
    hm = now.strftime("%H:%M")
    if not ("09:31" <= hm < "11:30" or "13:01" <= hm < "14:57"):
        return {}
    bars = (minutes[minutes.datetime.between(now.normalize(), now.floor("min"))]
            .drop_duplicates("datetime", keep="last").set_index("datetime").sort_index().tail(11))
    if len(bars) < 7 or now - bars.index[-1] >= pd.Timedelta(seconds=90):
        return {}
    if not bars.index.equals(pd.date_range(bars.index[0], bars.index[-1], freq="min")) or bars[["high", "close", "volume"]].isna().any().any():
        return {}
    for i in range(len(bars) - 1, max(5, len(bars) - 4), -1):
        base, impulse = bars.iloc[max(0, i-8):i], bars.iloc[i]
        ceiling, typical = float(base.high.max()), float(base.volume.tail(6).median())
        if (typical > 0 and impulse.close >= ceiling + 0.0099 and impulse.volume >= typical * 1.6
                and price >= ceiling and not bars.iloc[i+1:].close.lt(ceiling).any()):
            return {"上攻观察时间": str(bars.index[i]), "上攻突破位": round(ceiling, 2),
                    "上攻量倍数": round(float(impulse.volume / typical), 2)}
    return {}
