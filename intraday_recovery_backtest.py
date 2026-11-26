"""Replay the three review symbols with next-minute entry and ordered barriers."""
from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from data_provider import get_stock_minute
from intraday_recovery import NET_TARGET, SLIPPAGE, recovery_bars, recovery_events
from opening_levels import historical_trade_summary, standardize_minute


SYMBOLS = {"002192": "融捷股份", "300623": "捷捷微电", "002213": "大为股份"}


def replay(minute: pd.DataFrame, bars: pd.DataFrame, version: int, fee: float) -> list[tuple]:
    rows = []
    for stamp, _ in recovery_events(bars, version):
        next_bars = minute[minute["datetime"].gt(stamp)].head(20)
        if len(next_bars) < 20 or next_bars.iloc[-1]["datetime"] != stamp + pd.Timedelta(minutes=20):
            rows.append((stamp.strftime("%H:%M"), "-", "-", "-", "未满20分钟"))
            continue
        entry = next_bars.iloc[0]["open"]
        up = entry * (1 + (NET_TARGET + SLIPPAGE + fee) / 100)
        down = entry * 0.995
        outcome = "均未触及"
        for bar in next_bars.itertuples(index=False):
            hit_up, hit_down = bar.high >= up, bar.low <= down
            if hit_up or hit_down:
                label = "同分钟顺序不明" if hit_up and hit_down else "先达目标" if hit_up else "先触风险"
                outcome = f"{label} {bar.datetime:%H:%M}"
                break
        rows.append((stamp.strftime("%H:%M"), f"{entry:.2f}",
                     f"{(next_bars.high.max() / entry - 1) * 100:.2f}%",
                     f"{(next_bars.low.min() / entry - 1) * 100:.2f}%", outcome))
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("date")
    parser.add_argument("--versions", nargs="+", type=int, choices=[1, 2], default=[1, 2])
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    end = pd.Timestamp(f"{args.date} 11:30")
    now = pd.Timestamp(datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)).floor("min")
    cutoff_time = min(end, now)
    outputs = []
    for code, name in SYMBOLS.items():
        minute = standardize_minute(get_stock_minute(code, period="1"))
        minute = minute.loc[minute["datetime"].between(end.normalize(), cutoff_time)].reset_index(drop=True)
        bars = recovery_bars(minute, cutoff_time)
        cutoff = f"{minute.datetime.max():%H:%M}" if not minute.empty else "缺数据"
        fee = historical_trade_summary(code, name)["median_cost_pct"]
        for version in args.versions:
            summaries = replay(minute, bars, version, fee)
            if not summaries:
                summaries = [("-", "-", "-", "-", "无信号" if not bars.empty else "缺数据")]
            for row in summaries:
                outputs.append([name, f"V{version}", cutoff, *row])
    table = pd.DataFrame(outputs, columns=["标的", "版本", "数据截至", "确认", "下一分钟开盘", "最高毛空间", "最大逆向波动", "20分钟首触结果"])
    report = (
        f"# {args.date} 早盘修复指标回放\n\n"
        "V1：收回均价后连续两根五分钟线站稳且低点不降低。V2：收回后15分钟内回踩均价附近并守住，"
        "收盘距均价超过0.50%不确认。V2按本日样本迭代，不是样本外验证。\n\n"
        "下一分钟开盘作为模拟参考；目标为历史中位费用＋0.10%假设滑点＋0.20%净空间，风险线为−0.50%。"
        "同分钟双触不猜顺序；未满20分钟不计结果。不模拟成交、风控放行或真实收益。\n\n"
        + table.to_markdown(index=False) + "\n"
    )
    print(report)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(report, encoding="utf-8")


if __name__ == "__main__":
    main()
