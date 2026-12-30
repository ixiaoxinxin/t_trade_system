# -*- coding: utf-8 -*-

from __future__ import annotations

import re
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from common import normalize_code, safe_float
from intraday_recovery import record_decisions


OPENING_LEVELS_FILE = Path("output/opening_levels.csv")
FIXED_HOLDINGS_SIGNAL_FILE = Path("output/fixed_holdings_signals.csv")
MARKET_ENV_FILE = Path("output/market_environment.csv")
SECTOR_FLOW_FILE = Path("output/sector_fund_flow.csv")
TRADE_RECORD_FILE = Path("output/trade_records.csv")
OUTPUT_CSV = Path("output/t_mode_decision.csv")
OUTPUT_MD = Path("output/t_mode_decision.md")


def read_csv(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path, dtype={"股票代码": str, "stock_code": str})
    for col in ["股票代码", "stock_code"]:
        if col in df.columns:
            df[col] = df[col].apply(normalize_code)
    return df


def parse_price_range(value: Any) -> tuple[float, float]:
    numbers = [safe_float(item, None) for item in re.findall(r"\d+(?:\.\d+)?", str(value))]
    numbers = [item for item in numbers if item is not None and item > 0]
    if not numbers:
        return 0.0, 0.0
    if len(numbers) == 1:
        return numbers[0], numbers[0]
    low, high = sorted(numbers[:2])
    return low, high


def first_text(row: pd.Series, columns: list[str], default: str = "") -> str:
    for col in columns:
        if col in row.index:
            text = str(row.get(col, "")).strip()
            if text and text.lower() not in {"nan", "none"}:
                return text
    return default


def first_float(row: pd.Series, columns: list[str], default: float = 0.0) -> float:
    for col in columns:
        if col in row.index:
            value = safe_float(row.get(col), None)
            if value is not None and value != 0:
                return value
    return default


def latest_by_code(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty or "股票代码" not in df.columns:
        return pd.DataFrame()
    work = df.copy()
    sort_cols = [col for col in ["刷新时间", "记录时间"] if col in work.columns]
    if sort_cols:
        work = work.sort_values(sort_cols[-1])
    return work.drop_duplicates(subset=["股票代码"], keep="last")


def market_context(market_df: pd.DataFrame, sector_df: pd.DataFrame) -> dict[str, str]:
    if market_df.empty:
        return {"市场环境": "未知", "风险等级": "未知", "资金流入方向": "", "金融预警": "未知"}
    row = market_df.iloc[-1]
    sector_text = str(row.get("资金流入方向", "")).strip()
    financial_alert = "无"
    if not sector_df.empty and "板块名称" in sector_df.columns:
        financial_names = ["证券", "银行", "保险", "多元金融"]
        financial_df = sector_df[
            sector_df["板块名称"].astype(str).apply(lambda name: any(key in name for key in financial_names))
        ].copy()
        if not financial_df.empty:
            inflow = pd.to_numeric(financial_df.get("主力净流入", 0), errors="coerce").fillna(0).sum()
            financial_alert = "金融拉盘" if inflow > 0 else "金融偏弱"
    return {
        "市场环境": str(row.get("市场环境", "未知")),
        "风险等级": str(row.get("风险等级", "未知")),
        "资金流入方向": sector_text,
        "金融预警": financial_alert,
    }


def trade_summary(trade_df: pd.DataFrame, code: str, name: str) -> dict[str, Any]:
    if trade_df.empty:
        return {"历史T次数": 0, "历史T胜率": 0.0, "历史T均收益率": 0.0}
    work = trade_df.copy()
    if "股票代码" in work.columns:
        work["股票代码"] = work["股票代码"].apply(normalize_code)
    name_mask = work.get("股票名称", pd.Series([""] * len(work), index=work.index)).astype(str).str.contains(
        name.replace("A", ""), na=False
    )
    code_mask = work.get("股票代码", pd.Series([""] * len(work), index=work.index)).astype(str).eq(normalize_code(code))
    matched = work[name_mask | code_mask].copy()
    if "交易类型" in matched.columns:
        matched = matched[matched["交易类型"].astype(str).eq("日内T")].copy()
    if matched.empty:
        return {"历史T次数": 0, "历史T胜率": 0.0, "历史T均收益率": 0.0}
    profit = pd.to_numeric(matched.get("到手利润", 0), errors="coerce").fillna(0)
    ret = pd.to_numeric(matched.get("收益率", 0), errors="coerce").fillna(0)
    return {
        "历史T次数": int(len(matched)),
        "历史T胜率": round(float((profit > 0).mean()), 4),
        "历史T均收益率": round(float(ret.mean()), 4),
    }


def decision_from_row(row: pd.Series, context: dict[str, str], history: dict[str, Any]) -> dict[str, Any]:
    buy_low, buy_high = parse_price_range(row.get("买进区间", row.get("买点区间", "")))
    sell_low, sell_high = parse_price_range(row.get("卖出区间", row.get("卖点区间", "")))
    current_price = first_float(row, ["当前价", "参考价", "集合竞价价"])
    support = first_float(row, ["支撑位", "买点下限"], buy_low)
    pressure = first_float(row, ["压力位", "买点上限"], sell_low)
    sell_signal = first_text(row, ["卖点信号", "卖出信号"], "观察")
    buy_status = first_text(row, ["买点状态", "操作"], "观察")
    risk_level = context.get("风险等级", "未知")
    market = context.get("市场环境", "未知")
    rvol = safe_float(row.get("同时段量比", 0))
    vdi = safe_float(row.get("量价方向", 0))
    volume_weight = safe_float(row.get("量能权重", 0))
    volume_label = first_text(row, ["量能结论"], "量能数据不足")
    trend_state = first_text(row, ["分时趋势"], "数据不足")
    trend_gate = first_text(row, ["趋势门槛"], "仅参考")
    vwap_deviation = safe_float(row.get("VWAP偏离", 0))
    minute_impulse = first_text(row, ["1分钟状态"], "数据不足")
    minute_change = safe_float(row.get("1分钟涨跌", 0))
    multi_timeframe = first_text(row, ["多周期结论"], "数据不足")
    timeframe_consistency = first_text(row, ["周期一致性"], "0/3")
    multi_timeframe_hint = first_text(row, ["综合执行提示"], "")
    precise_path = first_text(row, ["日内路径建议"], "")
    precise_status = first_text(row, ["执行状态"], "")
    cycle_probability = safe_float(row.get("闭环概率", 0))
    net_space = safe_float(row.get("预计净空间", 0))
    valid_until = first_text(row, ["有效至"], "-")
    three_minute_confirmation = first_text(row, ["3分钟确认"], "数据不足")

    data_status = "正常"
    if current_price <= 0 or buy_low <= 0 or buy_high <= 0 or sell_low <= 0:
        data_status = "缺少价格区间"
        return {
            "推荐模式": "不做T",
            "推荐强度": "弱",
            "模式短句": "等数据",
            "风险线": round(support, 3) if support else "",
            "触发条件": "先刷新开盘区间和持仓买卖点",
            "一句话理由": "价格或区间不完整，不能给实盘动作。",
            "数据状态": data_status,
            "同时段量比": rvol,
            "量价方向": vdi,
            "量能权重": volume_weight,
            "量能确认分": 50.0,
            "量能结论": volume_label,
            "分时趋势": trend_state,
            "趋势门槛": trend_gate,
            "VWAP偏离": vwap_deviation,
            "1分钟状态": minute_impulse,
            "1分钟涨跌": minute_change,
            "多周期结论": multi_timeframe,
            "周期一致性": timeframe_consistency,
            "综合执行提示": multi_timeframe_hint,
        }

    hard_exit = sell_signal in {"止损", "清仓"}
    if hard_exit:
        mode, strength = "不做T", "强"
        trigger = "先按卖点纪律退出，不补仓摊低成本"
        reason = f"{sell_signal}信号已触发，今天先控风险。"
    elif current_price >= sell_low or sell_signal in {"止盈", "减仓"} or (pressure > 0 and current_price >= pressure * 0.985):
        mode = "先卖再买"
        strength = "强" if current_price >= sell_low else "中"
        trigger = f"{sell_low:.3f}-{sell_high:.3f} 先卖，回落买区且分时止跌后再接"
        reason = "价格靠近卖出区间，先锁利润，再等回落。"
    elif buy_low <= current_price <= buy_high or current_price <= buy_high:
        mode = "先买再卖"
        strength = "中" if risk_level in {"高", "极高"} else "强"
        trigger = f"{buy_low:.3f}-{buy_high:.3f} 分批低吸，反弹到 {sell_low:.3f}-{sell_high:.3f} 卖出"
        reason = "价格进入买入区间，可按低吸节奏做T。"
    elif market in {"情绪冰点", "系统风险", "偏弱"} and current_price > buy_high:
        mode, strength = "不做T", "中"
        trigger = f"只等回落到 {buy_low:.3f}-{buy_high:.3f}，不追高"
        reason = "市场偏弱且价格不在买区，先等确定性。"
    else:
        mode, strength = "不做T", "弱"
        trigger = f"跌近 {buy_high:.3f} 再看低吸，冲近 {sell_low:.3f} 再看卖出"
        reason = "价格在区间中间，赔率不够清楚。"

    near_buy = current_price <= buy_high * 1.005
    near_pressure = pressure > 0 and current_price >= pressure * 0.985
    trend_blocks_buy = near_buy and trend_state in {"下行", "低位修复"}
    timeframe_blocks_buy = near_buy and (minute_impulse == "急跌" or multi_timeframe == "多周期偏弱")
    if not hard_exit and timeframe_blocks_buy:
        mode, strength = "不做T", "强"
        trigger = multi_timeframe_hint or "短周期仍偏弱，等待5分钟止跌确认"
        reason = f"{minute_impulse}/{multi_timeframe}，当前综合买区暂时失效。"
    elif not hard_exit and near_pressure and minute_impulse == "急拉" and multi_timeframe == "多周期偏强":
        mode, strength = "不做T", "中"
        trigger = "急拉时不机械卖出，等5分钟确认能否站稳压力位"
        reason = "1分钟急拉且多周期偏强，先防止按旧压力位卖飞。"
    elif not hard_exit and trend_blocks_buy:
        mode, strength = "不做T", "强"
        trigger = f"分时仍为{trend_state}，等待止跌并重新站稳短线结构"
        reason = f"价格进入买区但分时趋势为{trend_state}，禁止下跌途中低吸。"
    elif not hard_exit and rvol > 0:
        if rvol < 0.7:
            if strength == "强":
                strength = "中"
            reason += " 当前缩量，价位信号降一级。"
        elif near_buy and rvol >= 1.2 and vdi < -0.25:
            mode, strength = "不做T", "强"
            trigger = f"买区出现放量抛压，等待重新站稳 {buy_high:.3f}"
            reason = "价格虽靠近支撑，但主动卖盘占优，暂不低吸。"
        elif near_buy and rvol >= 0.9 and vdi > 0.25:
            mode = "先买再卖"
            strength = "中" if risk_level in {"高", "极高"} else "强"
            trigger = f"{buy_low:.3f}-{buy_high:.3f} 承接确认后低吸，{sell_low:.3f}-{sell_high:.3f} 卖出"
            reason = "价格靠近支撑且量价承接同步，低吸条件得到确认。"
        elif near_pressure and rvol >= 1.2 and vdi > 0.35:
            mode, strength = "不做T", "中"
            trigger = f"放量突破压力时不机械卖出，跌回 {pressure:.3f} 下方再判断"
            reason = "压力位附近主动买盘占优，存在突破可能，避免卖飞。"
        elif near_pressure and rvol >= 0.9 and vdi < -0.25:
            mode, strength = "先卖再买", "强"
            trigger = f"{sell_low:.3f}-{sell_high:.3f} 抛压确认先卖，回落买区且止跌后再接"
            reason = "价格靠近压力且主动卖盘增强，先卖条件得到确认。"

    if history.get("历史T次数", 0) >= 3 and history.get("历史T胜率", 0) < 0.45 and strength == "强":
        strength = "中"
        reason += " 该股历史T胜率偏低，强度下调。"

    if not hard_exit and precise_status:
        if precise_status.startswith("观察区间"):
            mode, strength = "不做T", "弱"
            trigger = reason = precise_status
        elif precise_status.startswith("不做T"):
            mode, strength = "不做T", "强"
            trigger = precise_status
            reason = f"闭环概率{cycle_probability:.1f}%，预计净空间{net_space:.2f}%，当前不满足日内闭环条件。"
        elif precise_path in {"先买后卖", "先卖后买"}:
            mode = precise_path
            strength = "强" if cycle_probability >= 70 else "中"
            trigger = f"{precise_status}；区间有效至{valid_until}"
            reason = f"正确顺序闭环概率{cycle_probability:.1f}%，预计净空间{net_space:.2f}%，{three_minute_confirmation}。"

    action_direction = 1 if mode == "先买再卖" else -1 if mode == "先卖再买" else 0
    volume_confirmation = 50 + 50 * vdi * action_direction if action_direction else 50
    volume_confirmation = round(min(100.0, max(0.0, volume_confirmation)), 1)

    return {
        "推荐模式": mode,
        "推荐强度": strength,
        "模式短句": f"{mode}：{reason}",
        "风险线": round(support, 3) if support else "",
        "触发条件": trigger,
        "一句话理由": reason,
        "数据状态": data_status,
        "同时段量比": rvol,
        "量价方向": vdi,
        "量能权重": volume_weight,
        "量能确认分": volume_confirmation,
        "量能结论": volume_label,
        "分时趋势": trend_state,
        "趋势门槛": trend_gate,
        "VWAP偏离": vwap_deviation,
        "1分钟状态": minute_impulse,
        "1分钟涨跌": minute_change,
        "多周期结论": multi_timeframe,
        "周期一致性": timeframe_consistency,
        "综合执行提示": multi_timeframe_hint,
    }


def build_t_mode_decisions(
    opening_df: pd.DataFrame,
    holding_signal_df: pd.DataFrame,
    market_df: pd.DataFrame,
    sector_df: pd.DataFrame,
    trade_df: pd.DataFrame,
) -> pd.DataFrame:
    opening_latest = latest_by_code(opening_df)
    signal_latest = latest_by_code(holding_signal_df)
    if opening_latest.empty and signal_latest.empty:
        return pd.DataFrame()

    if opening_latest.empty:
        merged = signal_latest.copy()
    elif signal_latest.empty:
        merged = opening_latest.copy()
    else:
        merged = opening_latest.merge(signal_latest, on=["股票代码", "股票名称"], how="outer", suffixes=("", "_信号"))

    context = market_context(market_df, sector_df)
    run_id = f"tmode_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"
    rows = []
    for _, row in merged.iterrows():
        code = normalize_code(row.get("股票代码", ""))
        name = first_text(row, ["股票名称", "股票名称_信号"], code)
        history = trade_summary(trade_df, code, name)
        decision = decision_from_row(row, context, history)
        rows.append({
            "刷新时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "run_id": run_id,
            "区间计算时间": first_text(row, ["刷新时间"], ""),
            "股票代码": code,
            "股票名称": name,
            "推荐模式": decision["推荐模式"],
            "推荐强度": decision["推荐强度"],
            "日内路径": decision["推荐模式"],
            "执行置信度": f"{safe_float(row.get('闭环概率', 0)):.0f}%" if safe_float(row.get("闭环概率", 0)) > 0 else decision["推荐强度"],
            "模式短句": decision["模式短句"],
            "买入区间": row.get("买进区间", row.get("买点区间", "")),
            "卖出区间": row.get("卖出区间", ""),
            "风险线": decision["风险线"],
            "区间口径": first_text(row, ["区间口径"], "历史基准"),
            "触发条件": decision["触发条件"],
            "一句话理由": decision["一句话理由"],
            "同时段量比": decision["同时段量比"],
            "量价方向": decision["量价方向"],
            "量能权重": decision["量能权重"],
            "量能确认分": decision["量能确认分"],
            "量能结论": decision["量能结论"],
            "分时趋势": decision["分时趋势"],
            "趋势门槛": decision["趋势门槛"],
            "VWAP偏离": decision["VWAP偏离"],
            "1分钟状态": decision["1分钟状态"],
            "1分钟涨跌": decision["1分钟涨跌"],
            "多周期结论": decision["多周期结论"],
            "周期一致性": decision["周期一致性"],
            "综合执行提示": decision["综合执行提示"],
            "执行状态": first_text(row, ["执行状态"], ""),
            "闭环概率": safe_float(row.get("闭环概率", 0)),
            "预计净空间": safe_float(row.get("预计净空间", 0)),
            "最低毛价差": safe_float(row.get("最低毛价差", 0)),
            "有效至": first_text(row, ["有效至"], "-"),
            "盘中阶段": first_text(row, ["盘中阶段"], ""),
            "3分钟确认": first_text(row, ["3分钟确认"], ""),
            "成交密集价": first_float(row, ["成交密集价"]),
            "动态VWAP": first_float(row, ["动态VWAP"]),
            "5分钟趋势": first_text(row, ["5分钟趋势"], "数据不足"),
            "15分钟趋势": first_text(row, ["15分钟趋势"], "数据不足"),
            "30分钟趋势": first_text(row, ["30分钟趋势"], "数据不足"),
            "当前价": first_float(row, ["当前价", "参考价", "集合竞价价"]),
            "支撑位": first_float(row, ["支撑位", "买点下限"]),
            "压力位": first_float(row, ["压力位", "买点上限"]),
            "买点状态": first_text(row, ["买点状态", "操作"], ""),
            "卖点信号": first_text(row, ["卖点信号", "卖出信号"], ""),
            "风控行情时间": first_text(row, ["实时行情时间_信号"], ""),
            "风控依据": first_text(row, ["卖点理由", "卖出理由"], ""),
            "市场环境": context["市场环境"],
            "风险等级": context["风险等级"],
            "板块资金方向": context["资金流入方向"],
            "金融预警": context["金融预警"],
            "历史T次数": history["历史T次数"],
            "历史T胜率": history["历史T胜率"],
            "历史T均收益率": history["历史T均收益率"],
            "数据状态": decision["数据状态"],
        })
    return pd.DataFrame(rows)


def write_report(df: pd.DataFrame) -> None:
    lines = [
        "# 日内T执行决策",
        "",
        f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "- 用途：固定持仓先判断日内适合先买再卖、先卖再买、等待，还是不做T。",
        "- 口径：当日T区间 + 分时量价 + 市场环境 + 历史日内T交易；新增T仓默认当日闭环。",
        "",
    ]
    if df.empty:
        lines.append("暂无可计算数据，请先刷新开盘T区间和持仓买卖点。")
    else:
        lines.append(df.to_markdown(index=False))
    OUTPUT_MD.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_MD.write_text("\n".join(lines), encoding="utf-8")


def run_t_mode_decision() -> pd.DataFrame:
    opening_df = read_csv(OPENING_LEVELS_FILE)
    df = build_t_mode_decisions(
        opening_df,
        read_csv(FIXED_HOLDINGS_SIGNAL_FILE),
        read_csv(MARKET_ENV_FILE),
        read_csv(SECTOR_FLOW_FILE),
        read_csv(TRADE_RECORD_FILE),
    )
    OUTPUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    temp_csv = OUTPUT_CSV.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        df.to_csv(temp_csv, index=False, encoding="utf-8-sig")
        temp_csv.replace(OUTPUT_CSV)
    finally:
        temp_csv.unlink(missing_ok=True)
    try:
        opening = latest_by_code(opening_df)
        if not df.empty and not opening.empty:
            observations = opening.set_index("股票代码").to_dict("index")
            keys = ["盘面观察", "盘面截至", "修复确认时间", "盘面最近压力", "盘面剩余净空间", "闭环样本数",
                    "当前走势", "走势确认时间", "分时结构说明", "区间到期时间", "下杀衰竭", "均价修复", "弱转强",
                    "突破状态", "突破分界", "突破量倍数", "突破确认时间", "恢复底仓区间", "突破有效至",
                    "短窗量倍数", "方向量差", "均价上方分钟数", "量价监控",
                    "开盘承接状态", "开盘承接时间", "开盘承接有效至", "开盘承接前高", "开盘承接均价",
                    "开盘冲高未站稳时间", "开盘前高参考", "开盘冲高收价", "开盘冲高提醒有效至",
                    "早盘卖出观察区", "早盘卖区分钟时间", "早盘卖区有效至", "买入拦截依据",
                    "反弹压力观察区", "反弹压力分钟", "反弹压力触及", "反弹压力有效至",
                    "低位反弹确认时间", "低位反弹突破位", "低位反弹失效线", "低位反弹有效至",
                    "大盘分时方向", "上证近5分钟", "个股相对强度", "大盘对照时间", "大盘T门槛",
                    "板块近5分钟", "板块风控", "板块对照时间", "买区更新时间", "卖区更新时间",
                    "上攻观察时间", "上攻突破位", "上攻量倍数"]
            records = []
            for row in df.to_dict("records"):
                code, snapshot = row["股票代码"], row["区间计算时间"]
                observation = observations.get(code, {})
                if snapshot and observation.get("刷新时间") == snapshot:
                    fields = {key: observation[key] for key in keys if key in observation and pd.notna(observation[key])}
                    records.append((snapshot, code, {**row, **fields}))
            record_decisions(records)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"逐股判断留档失败：{exc}")
    write_report(df)
    print(f"做T模式决策已生成：{OUTPUT_CSV}")
    if not df.empty:
        print(df.to_string(index=False))
    return df


if __name__ == "__main__":
    run_t_mode_decision()
