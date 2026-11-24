# -*- coding: utf-8 -*-

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from common import safe_float
from daily_price_map import build_daily_price_map
from data_provider import get_stock_daily, get_stock_minute
from fixed_holdings import FIXED_HOLDINGS
from opening_levels import (
    build_intraday_levels,
    calculate_atr,
    calculate_intraday_trend,
    calculate_multi_timeframe_levels,
    calculate_precise_intraday_plan,
    calculate_volume_indicators,
    historical_trade_summary,
    standardize_daily,
    standardize_minute,
    today_minute_stats,
)
from personal_t_calibration import apply_personal_calibration, load_personal_profile


OUTPUT_DIR = Path("output/backtests")
OUTPUT_CSV = OUTPUT_DIR / "morning_daily_map_backtest.csv"
OUTPUT_MD = OUTPUT_DIR / "morning_daily_map_backtest.md"
SNAPSHOT_DIR = OUTPUT_DIR / "minute_snapshots"
TARGET_NET_RETURN_PCT = 0.20
TARGET_COMPLETION_RATE = 55.0


def _path(daily_map: dict[str, Any]) -> str:
    score = safe_float(daily_map.get("location_score", 50), 50)
    bias = str(daily_map.get("daily_bias", "震荡"))
    if score >= 65 or bias in {"偏弱", "高开回落"}:
        return "先卖后买"
    return "先买后卖"


def _evaluate(
    future: pd.DataFrame,
    path: str,
    buy_low: float,
    buy_high: float,
    sell_low: float,
    sell_high: float,
    cost_pct: float,
) -> dict[str, Any]:
    if future.empty:
        return {"状态": "无后续数据", "毛收益率": 0.0, "净收益率": 0.0, "第一腿时间": "", "闭环时间": ""}
    high = pd.to_numeric(future.get("high", future["close"]), errors="coerce")
    low = pd.to_numeric(future.get("low", future["close"]), errors="coerce")
    first_index = None
    second_index = None
    if path == "先卖后买":
        candidates = future.index[high.ge(sell_low)]
        if len(candidates):
            first_index = candidates[0]
            remainder = future.loc[first_index:].iloc[1:]
            if not remainder.empty:
                remainder_low = pd.to_numeric(remainder.get("low", remainder["close"]), errors="coerce")
                matches = remainder.index[remainder_low.le(buy_high)]
                if len(matches):
                    second_index = matches[0]
        gross = (sell_low / buy_high - 1) * 100 if buy_high > 0 else 0.0
    else:
        candidates = future.index[low.le(buy_high)]
        if len(candidates):
            first_index = candidates[0]
            remainder = future.loc[first_index:].iloc[1:]
            if not remainder.empty:
                remainder_high = pd.to_numeric(remainder.get("high", remainder["close"]), errors="coerce")
                matches = remainder.index[remainder_high.ge(sell_low)]
                if len(matches):
                    second_index = matches[0]
        gross = (sell_low / buy_high - 1) * 100 if buy_high > 0 else 0.0

    if first_index is None:
        status = "未触发"
    elif second_index is None:
        status = "只成交第一腿"
    else:
        status = "完成闭环"
    return {
        "状态": status,
        "毛收益率": round(gross, 3) if status == "完成闭环" else 0.0,
        "净收益率": round(max(0.0, gross - cost_pct), 3) if status == "完成闭环" else 0.0,
        "第一腿时间": future.loc[first_index, "datetime"].strftime("%H:%M") if first_index is not None else "",
        "闭环时间": future.loc[second_index, "datetime"].strftime("%H:%M") if second_index is not None else "",
    }


def _v2_plan(
    code: str,
    name: str,
    daily: pd.DataFrame,
    replay: pd.DataFrame,
    target_date: str,
    current_price: float,
    daily_map: dict[str, Any],
) -> tuple[dict[str, float], dict[str, Any]]:
    atr = calculate_atr(daily)
    stats = today_minute_stats(replay, target_date)
    day_levels = build_intraday_levels(
        current_price=current_price,
        day_high=stats["day_high"],
        day_low=stats["day_low"],
        recent_high=stats["recent_high"],
        recent_low=stats["recent_low"],
        minute_vwap=stats["minute_vwap"],
        atr=atr,
    )
    multi = calculate_multi_timeframe_levels(replay, target_date, current_price, atr, day_levels)
    levels = multi["levels"]
    levels, _ = apply_personal_calibration(levels, load_personal_profile())
    volume = calculate_volume_indicators(replay, daily, target_date)
    trend = calculate_intraday_trend(replay, target_date)
    return calculate_precise_intraday_plan(
        replay,
        target_date,
        current_price,
        levels,
        volume,
        trend,
        multi,
        historical_trade_summary(code, name),
        daily_map,
    )


def _summary(rows: pd.DataFrame, version: str) -> dict[str, Any]:
    part = rows[rows["版本"].eq(version)]
    completed = part[part["状态"].eq("完成闭环")]
    triggered = part[part["状态"].isin(["完成闭环", "只成交第一腿"])]
    completion = len(completed) / len(triggered) * 100 if len(triggered) else 0.0
    average = safe_float(completed["净收益率"].mean()) if not completed.empty else 0.0
    return {
        "版本": version,
        "样本数": len(part),
        "触发交易": len(triggered),
        "完成闭环": len(completed),
        "触发后完成率": round(completion, 1),
        "平均净收益率": round(average, 3),
        "全样本收益率": round(safe_float(part["净收益率"].sum()) / len(part), 3) if len(part) else 0.0,
        "达标": completion >= TARGET_COMPLETION_RATE and average >= TARGET_NET_RETURN_PCT,
    }


def _simulate_confirmed_v2(
    code: str,
    name: str,
    daily: pd.DataFrame,
    minute: pd.DataFrame,
    morning: pd.DataFrame,
    target_date: str,
    stable_path: str,
    cost_pct: float,
) -> tuple[dict[str, float], dict[str, Any], dict[str, Any], str]:
    historical = minute[minute["datetime"].dt.date.lt(pd.Timestamp(target_date).date())]
    checkpoints = morning[
        morning["datetime"].dt.time.ge(pd.Timestamp("10:00").time())
        & morning["datetime"].dt.time.le(pd.Timestamp("11:25").time())
    ]
    last_levels: dict[str, float] = {}
    last_meta: dict[str, Any] = {"执行状态": "上午未出现确认信号"}
    for _, checkpoint in checkpoints.iterrows():
        moment = checkpoint["datetime"]
        visible_today = morning[morning["datetime"].le(moment)]
        replay = pd.concat([historical, visible_today], ignore_index=True)
        current = safe_float(checkpoint.get("close", 0))
        daily_map = build_daily_price_map(daily, replay, target_date, current, calculate_atr(daily))
        levels, meta = _v2_plan(code, name, daily, replay, target_date, current, daily_map)
        last_levels, last_meta = levels, meta
        if not str(meta.get("执行状态", "")).startswith("可执行"):
            continue
        future = morning[morning["datetime"].gt(moment)].copy().reset_index(drop=True)
        result = _evaluate(
            future,
            stable_path,
            safe_float(levels["buy_low"]), safe_float(levels["buy_high"]),
            safe_float(levels["sell_low"]), safe_float(levels["sell_high"]),
            cost_pct,
        )
        if result["状态"] != "未触发":
            return levels, meta, result, moment.strftime("%H:%M")
    return last_levels, last_meta, {
        "状态": "未触发", "毛收益率": 0.0, "净收益率": 0.0,
        "第一腿时间": "", "闭环时间": "",
    }, ""


def run_morning_daily_map_backtest(target_date: str | None = None) -> pd.DataFrame:
    target_date = target_date or datetime.now().strftime("%Y-%m-%d")
    rows: list[dict[str, Any]] = []
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)

    for item in FIXED_HOLDINGS:
        code, name = item["股票代码"], item["股票名称"]
        minute = standardize_minute(get_stock_minute(code, period="1"))
        daily = standardize_daily(get_stock_daily(code))
        today = minute[minute["datetime"].dt.strftime("%Y-%m-%d").eq(target_date)].copy()
        morning = today[today["datetime"].dt.time.le(pd.Timestamp("11:30").time())].copy()
        cutoff = morning[morning["datetime"].dt.time.le(pd.Timestamp("10:00").time())].copy()
        if len(cutoff) < 10:
            continue
        minute.to_csv(SNAPSHOT_DIR / f"{target_date}_{code}_1m.csv", index=False, encoding="utf-8-sig")
        replay = pd.concat([minute[minute["datetime"].dt.date.lt(pd.Timestamp(target_date).date())], cutoff], ignore_index=True)
        current = safe_float(cutoff.iloc[-1].get("close", 0))
        atr = calculate_atr(daily)
        daily_map = build_daily_price_map(daily, replay, target_date, current, atr)
        future = morning[morning["datetime"].gt(cutoff["datetime"].max())].copy().reset_index(drop=True)
        cost_pct = max(0.0, safe_float(historical_trade_summary(code, name).get("median_cost_pct", 0.21), 0.21))
        path = _path(daily_map)

        versions = [{
            "版本": "v1_全天地图",
            "levels": {
                "buy_low": daily_map["buy_low"], "buy_high": daily_map["buy_high"],
                "sell_low": daily_map["sell_low"], "sell_high": daily_map["sell_high"],
            },
            "meta": {"执行状态": "全天地图观察"},
        }]
        v2_levels, v2_meta, v2_result, signal_time = _simulate_confirmed_v2(
            code, name, daily, minute, morning, target_date, path, cost_pct,
        )
        versions.append({
            "版本": "v2_全天约束+分时确认", "levels": v2_levels, "meta": v2_meta,
            "result": v2_result, "signal_time": signal_time,
        })

        for version in versions:
            levels = version["levels"]
            result = version.get("result") or _evaluate(
                future, path,
                safe_float(levels["buy_low"]), safe_float(levels["buy_high"]),
                safe_float(levels["sell_low"]), safe_float(levels["sell_high"]),
                cost_pct,
            )
            rows.append({
                "回测日期": target_date,
                "版本": version["版本"],
                "股票代码": code,
                "股票名称": name,
                "10点价格": round(current, 2),
                "全天定性": daily_map["daily_bias"],
                "10点位置": daily_map["daily_location"],
                "位置分": daily_map["location_score"],
                "日内路径": path,
                "买入区间": f"{levels['buy_low']:.2f}-{levels['buy_high']:.2f}",
                "卖出区间": f"{levels['sell_low']:.2f}-{levels['sell_high']:.2f}",
                "执行状态": version["meta"].get("执行状态", ""),
                "确认时间": version.get("signal_time", "10:00"),
                **result,
            })

    result_df = pd.DataFrame(rows)
    result_df.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")
    summaries = [_summary(result_df, version) for version in ["v1_全天地图", "v2_全天约束+分时确认"]]
    lines = [
        f"# {target_date} 固定持仓上午回测",
        "",
        "口径：10:00前生成区间，使用10:01-11:30分钟线验证；仅统计正确顺序闭环，净收益扣除个股历史中位交易成本。",
        "",
        "## 汇总",
        "",
        pd.DataFrame(summaries).to_markdown(index=False),
        "",
        "## 明细",
        "",
        result_df.to_markdown(index=False) if not result_df.empty else "无可用分钟数据。",
    ]
    OUTPUT_MD.write_text("\n".join(lines), encoding="utf-8")
    print(pd.DataFrame(summaries).to_string(index=False))
    print(f"回测明细：{OUTPUT_CSV}")
    return result_df


if __name__ == "__main__":
    run_morning_daily_map_backtest()
