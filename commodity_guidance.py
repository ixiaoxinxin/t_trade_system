# -*- coding: utf-8 -*-

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from common import normalize_code, safe_float


SECTOR_CACHE = Path("output/sector_cache.csv")
LITHIUM_CODES = {"002192", "002466", "002497"}
GOLD_KEYWORDS = ("黄金", "贵金属", "金矿")
LITHIUM_KEYWORDS = ("锂", "能源金属", "电池")
NONFERROUS_KEYWORDS = ("有色", "金属", "矿业", "资源")


def _first_number(row: pd.Series, names: tuple[str, ...]) -> float:
    for name in names:
        value = safe_float(row.get(name), 0.0)
        if value > 0:
            return value
    return 0.0


def _range_text(low: float, high: float, digits: int) -> str:
    if low <= 0 or high <= 0:
        return ""
    return f"{min(low, high):.{digits}f}-{max(low, high):.{digits}f}"


def classify_price_guide(
    values: pd.Series,
    *,
    current: float,
    display_name: str,
    symbol: str,
    quote_time: str,
    digits: int = 2,
) -> dict[str, Any]:
    numeric = pd.to_numeric(values, errors="coerce").dropna().tail(30)
    if current <= 0 or len(numeric) < 2:
        return {"品种": display_name, "代码": symbol, "当前价": current or "", "趋势": "数据不足", "趋势分": 0}

    short = numeric.tail(min(5, len(numeric)))
    medium = numeric.tail(min(15, len(numeric)))
    short_change = (current / safe_float(short.iloc[0]) - 1) * 100 if safe_float(short.iloc[0]) > 0 else 0.0
    medium_change = (current / safe_float(medium.iloc[0]) - 1) * 100 if safe_float(medium.iloc[0]) > 0 else 0.0
    volatility = safe_float(numeric.pct_change().abs().median()) * 100
    threshold = max(0.08, min(0.5, volatility * 1.5))
    score = int(short_change > threshold) + int(medium_change > threshold)
    score -= int(short_change < -threshold) + int(medium_change < -threshold)
    trend_score = 1 if score >= 1 else -1 if score <= -1 else 0
    trend = "偏强" if trend_score > 0 else "偏弱" if trend_score < 0 else "震荡"
    return {
        "品种": display_name,
        "代码": symbol,
        "当前价": round(current, digits),
        "支撑区间": _range_text(safe_float(numeric.quantile(0.15)), safe_float(numeric.quantile(0.35)), digits),
        "压力区间": _range_text(safe_float(numeric.quantile(0.65)), safe_float(numeric.quantile(0.85)), digits),
        "趋势": trend,
        "趋势分": trend_score,
        "行情时间": quote_time,
    }


def _fetch_london_gold(ak: Any) -> dict[str, Any]:
    realtime = ak.futures_foreign_commodity_realtime(symbol="XAU")
    if realtime is None or realtime.empty:
        return {}
    latest = realtime.iloc[-1]
    current = _first_number(latest, ("最新价", "最新报价", "Latest_Price", "Latest", "price"))
    day_open = _first_number(latest, ("开盘价", "开盘", "open"))
    day_high = _first_number(latest, ("最高价", "最高", "high"))
    day_low = _first_number(latest, ("最低价", "最低", "low"))
    pct_change = safe_float(latest.get("涨跌幅"), 0.0)
    if current <= 0:
        return {}
    trend_score = 1 if pct_change >= 0.2 else -1 if pct_change <= -0.2 else 0
    trend = "偏强" if trend_score > 0 else "偏弱" if trend_score < 0 else "震荡"
    support_high = min(value for value in (day_open, current) if value > 0)
    pressure_low = max(value for value in (day_open, current) if value > 0)
    return {
        "品种": "伦敦金",
        "代码": "XAU",
        "当前价": round(current, 2),
        "支撑区间": _range_text(day_low or support_high, support_high, 2),
        "压力区间": _range_text(pressure_low, day_high or pressure_low, 2),
        "趋势": trend,
        "趋势分": trend_score,
        "行情时间": " ".join(str(latest.get(key, "")).strip() for key in ("日期", "行情时间") if str(latest.get(key, "")).strip()),
    }


def _fetch_lithium_carbonate(ak: Any) -> dict[str, Any]:
    minute = ak.futures_zh_minute_sina(symbol="LC0", period="1")
    if minute is None or minute.empty:
        return {}
    close_column = next((name for name in ("close", "收盘", "最新价") if name in minute.columns), "")
    if not close_column:
        return {}
    latest = minute.iloc[-1]
    return classify_price_guide(
        minute[close_column], current=safe_float(latest.get(close_column)), display_name="碳酸锂期货", symbol="LC0",
        quote_time=str(latest.get("datetime", latest.get("时间", ""))), digits=0,
    )


def load_commodity_guidance() -> dict[str, dict[str, Any]]:
    """Fetch both guides once per refresh; source failures do not block stock levels."""
    try:
        import akshare as ak
    except Exception:
        return {}
    result: dict[str, dict[str, Any]] = {}
    for symbol, fetcher in (("XAU", _fetch_london_gold), ("LC0", _fetch_lithium_carbonate)):
        try:
            item = fetcher(ak)
            if item:
                result[symbol] = item
        except Exception:
            continue
    return result


def load_sector_map() -> dict[str, str]:
    if not SECTOR_CACHE.exists():
        return {}
    try:
        df = pd.read_csv(SECTOR_CACHE, dtype={"股票代码": str})
    except Exception:
        return {}
    if df.empty or not {"股票代码", "所属板块"}.issubset(df.columns):
        return {}
    return {normalize_code(row["股票代码"]): str(row["所属板块"]).strip() for _, row in df.iterrows()}


def linked_symbols(stock_code: str, stock_name: str, sector_name: str = "") -> list[str]:
    code = normalize_code(stock_code)
    text = f"{stock_name} {sector_name}"
    symbols: list[str] = []
    is_lithium = code in LITHIUM_CODES or any(keyword in text for keyword in LITHIUM_KEYWORDS)
    is_metal = is_lithium or any(keyword in text for keyword in GOLD_KEYWORDS + NONFERROUS_KEYWORDS)
    if is_lithium:
        symbols.append("LC0")
    if any(keyword in text for keyword in GOLD_KEYWORDS):
        symbols.append("XAU")
    if is_metal:
        for symbol in ("XAU", "LC0"):
            if symbol not in symbols:
                symbols.append(symbol)
    return symbols


def apply_commodity_guidance(
    levels: dict[str, float], guidance: dict[str, dict[str, Any]], symbols: list[str]
) -> tuple[dict[str, float], dict[str, Any]]:
    available = [guidance[symbol] for symbol in symbols if symbol in guidance]
    if not symbols:
        return levels.copy(), {"关联品种": "无", "外部趋势": "不适用", "外部指导": "非有色关联股票", "外部区间修正": "0.00%"}
    if not available:
        return levels.copy(), {"关联品种": "、".join(symbols), "外部趋势": "数据不足", "外部指导": "外部行情未返回，本次不修正", "外部区间修正": "0.00%"}

    scores = [int(item.get("趋势分", 0)) for item in available]
    score = 0 if max(scores) > 0 and min(scores) < 0 else 1 if sum(scores) > 0 else -1 if sum(scores) < 0 else 0
    buy_shift = 0.001 if score > 0 else -0.002 if score < 0 else 0.0
    sell_shift = 0.002 if score > 0 else -0.001 if score < 0 else 0.0
    adjusted = levels.copy()
    for key in ("buy_low", "buy_high"):
        adjusted[key] = round(safe_float(levels.get(key)) * (1 + buy_shift), 2)
    for key in ("sell_low", "sell_high"):
        adjusted[key] = round(safe_float(levels.get(key)) * (1 + sell_shift), 2)

    if score > 0:
        trend, instruction = "偏强", "外部品种偏强，买区略上移、卖区适度上移"
    elif score < 0:
        trend, instruction = "偏弱", "外部品种偏弱，买区下移并降低接回积极度"
    elif len(available) > 1 and len(set(scores)) > 1:
        trend, instruction = "分歧", "伦敦金与碳酸锂方向分歧，不修正个股区间"
    else:
        trend, instruction = "震荡", "外部品种震荡，不修正个股区间"

    details = "；".join(
        f"{item['品种']} {item.get('当前价', '-')}，支撑{item.get('支撑区间') or '-'}，压力{item.get('压力区间') or '-'}，{item.get('趋势', '-')}"
        for item in available
    )
    return adjusted, {
        "关联品种": "、".join(str(item.get("品种", "")) for item in available),
        "外部趋势": trend,
        "外部价格区间": details,
        "外部指导": instruction,
        "外部区间修正": f"买{buy_shift * 100:+.2f}% / 卖{sell_shift * 100:+.2f}%",
        "外部行情时间": "；".join(str(item.get("行情时间", "")) for item in available),
    }
