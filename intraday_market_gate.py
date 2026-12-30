"""Time-aligned index direction and stock relative strength."""
import pandas as pd
from data_provider import request_get


SECTOR_CODES = {"消费电子": "BK1037", "化学制品": "BK0538"}


def sector_minutes(name: str) -> pd.DataFrame:
    url = (f"https://push2.eastmoney.com/api/qt/stock/trends2/get?secid=90.{SECTOR_CODES[name]}"
           "&fields1=f1,f2,f3,f4,f5,f6,f7,f8&fields2=f51,f52,f53,f54,f55,f56,f57,f58&ndays=1&iscr=0")
    try:
        rows = request_get(url, timeout=3).json()["data"]["trends"]
        frame = pd.DataFrame([(row.split(",")[0], row.split(",")[2]) for row in rows], columns=["datetime", "close"])
        return frame.assign(datetime=pd.to_datetime(frame.datetime), close=pd.to_numeric(frame.close))
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return pd.DataFrame()


def sector_pressure(stock: pd.DataFrame, sector: pd.DataFrame, as_of) -> dict:
    if not {"datetime", "close", "low", "volume"} <= set(stock) or not {"datetime", "close"} <= set(sector):
        return {}
    now = pd.Timestamp(as_of)
    end = min(now.floor("min"), stock.datetime.max(), sector.datetime.max())
    if pd.isna(end) or now - end >= pd.Timedelta(minutes=2) or end.date() != now.date():
        return {}
    index = pd.date_range(end - pd.Timedelta(minutes=8), end, freq="min")
    today = stock[stock.datetime.between(now.normalize(), end)].drop_duplicates("datetime").set_index("datetime").sort_index()
    bars = today.reindex(index)
    board = sector.drop_duplicates("datetime").set_index("datetime").close.reindex(index[-6:])
    volume = today.volume.sum()
    if bars[["close", "low", "volume"]].isna().any().any() or board.isna().any() or volume <= 0 or min(board.iloc[0], bars.close.iloc[-2]) <= 0:
        return {}
    vwap = (today.close * today.volume).sum() / volume
    move = (board.iloc[-1] / board.iloc[0] - 1) * 100
    relative = (bars.close.iloc[-1] / bars.close.iloc[-6] - 1) * 100 - move
    baseline = bars.volume.iloc[-7:-1].median()
    current = bars.iloc[-1]
    status = ""
    if current.close < vwap and move <= -0.20:
        status = "板块走弱且个股失守均价，买区仅观察"
        if baseline > 0 and current.volume / baseline >= 2 and current.close < bars.low.iloc[:-1].min() and relative < -0.20:
            status = "放量破前低且跑输弱板块，旧买区失效"
    return {"板块近5分钟": round(float(move), 3), "板块风控": status, "板块对照时间": str(end)}


def market_t_gate(stock: pd.DataFrame, index: pd.DataFrame, as_of) -> dict:
    if not {"datetime", "close", "high"} <= set(stock) or not {"datetime", "close"} <= set(index):
        return {}
    now = pd.Timestamp(as_of)
    start = now.normalize() + (pd.Timedelta(hours=9, minutes=31) if now.hour < 12 else pd.Timedelta(hours=13, minutes=1))

    def session(frame):
        return frame.loc[frame.datetime.between(start, now.floor("min"))].drop_duplicates("datetime").set_index("datetime").sort_index()

    s, m = session(stock), session(index)
    if s.empty or m.empty:
        return {}
    end = min(s.index[-1], m.index[-1])
    if now - end >= pd.Timedelta(minutes=2):
        return {}
    times = pd.date_range(end - pd.Timedelta(minutes=5), end, freq="min")
    stocks, market = s.reindex(times), m["close"].reindex(times)
    if market.isna().any() or stocks[["close", "high"]].isna().any().any() or min(market.iloc[0], stocks.close.iloc[0]) <= 0:
        return {}
    move = (market.iloc[-1] / market.iloc[0] - 1) * 100
    relative = (stocks.close.iloc[-1] / stocks.close.iloc[0] - 1) * 100 - move
    direction = "偏弱" if move <= -0.12 else "回升" if move >= 0.12 else "震荡"
    guard = ""
    if direction == "偏弱" and relative <= 0.05:
        guard = "大盘走弱，个股未显示相对强势，买区仅观察"
    elif direction == "回升" and relative >= 0.25 and stocks.close.iloc[-1] > stocks.high.iloc[:-1].max():
        guard = "大盘回升且个股突破，暂停按旧区先卖"
    return {"大盘分时方向": direction, "上证近5分钟": round(float(move), 3),
            "个股相对强度": round(float(relative), 3), "大盘对照时间": str(end), "大盘T门槛": guard}
