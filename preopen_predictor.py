# -*- coding: utf-8 -*-

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from common import safe_float
from ds_analysis import call_ds_analysis, compact_records


MARKET_ENV_FILE = Path("output/market_environment.csv")
SECTOR_FLOW_FILE = Path("output/sector_fund_flow.csv")
OPENING_LEVELS_FILE = Path("output/opening_levels.csv")
METAL_MACRO_FILE = Path("output/metal_macro_snapshot.csv")
OUTPUT_CSV = Path("output/preopen_prediction.csv")
OUTPUT_MD = Path("output/preopen_prediction.md")


def read_csv(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    return pd.read_csv(path, dtype={"股票代码": str})


def last_row(df: pd.DataFrame) -> pd.Series:
    if df.empty:
        return pd.Series(dtype=object)
    return df.iloc[-1]


def classify_opening(market_env: str, sector_df: pd.DataFrame, metal_df: pd.DataFrame, opening_df: pd.DataFrame) -> dict[str, Any]:
    score = 50
    reasons: list[str] = []

    if market_env in {"正常"}:
        score += 12
        reasons.append("大盘环境正常")
    elif market_env in {"偏弱", "系统风险", "情绪冰点"}:
        score -= 15
        reasons.append("大盘环境偏弱")
    else:
        reasons.append("大盘环境未知")

    if not sector_df.empty and "主力净流入" in sector_df.columns:
        top_inflow = pd.to_numeric(sector_df["主力净流入"], errors="coerce").fillna(0).head(10).sum()
        top_pct = pd.to_numeric(sector_df.get("板块涨跌幅", 0), errors="coerce").fillna(0).head(10).mean()
        if top_inflow > 0 and top_pct >= 0:
            score += 12
            reasons.append("强板块资金流入")
        elif top_inflow > 0 and top_pct < 0:
            score += 4
            reasons.append("资金流入但价格承接一般")
        else:
            score -= 10
            reasons.append("板块资金不足")
    else:
        reasons.append("板块资金缺失")

    if not metal_df.empty:
        metal_state = str(last_row(metal_df).get("金属模块状态", ""))
        if metal_state in {"偏强", "风险偏好修复"}:
            score += 6
            reasons.append(f"金属模块{metal_state}")
        elif metal_state == "偏弱":
            score -= 6
            reasons.append("金属模块偏弱")
    else:
        reasons.append("金属数据缺失")

    if not opening_df.empty and {"集合竞价价", "昨收"}.issubset(opening_df.columns):
        auction = pd.to_numeric(opening_df["集合竞价价"], errors="coerce")
        prev_close = pd.to_numeric(opening_df["昨收"], errors="coerce")
        gap = ((auction / prev_close - 1) * 100).replace([float("inf"), -float("inf")], pd.NA).dropna()
        if not gap.empty:
            avg_gap = float(gap.mean())
            if avg_gap > 1.2:
                score += 8
                reasons.append("固定持仓竞价偏强")
            elif avg_gap < -1.2:
                score -= 10
                reasons.append("固定持仓竞价偏弱")
            else:
                reasons.append("固定持仓竞价平稳")

    score = max(0, min(100, int(round(score))))
    if score >= 72:
        opening_type = "强开"
        strategy = "可进攻"
    elif score >= 58:
        opening_type = "震荡偏强"
        strategy = "只低吸"
    elif score >= 43:
        opening_type = "震荡"
        strategy = "先确认"
    elif score >= 30:
        opening_type = "弱开"
        strategy = "先防守"
    else:
        opening_type = "风险开局"
        strategy = "不做"

    financial_alert = "无"
    if not sector_df.empty and "板块名称" in sector_df.columns:
        financial_mask = sector_df["板块名称"].astype(str).str.contains("证券|银行|保险|多元金融", regex=True, na=False)
        financial_inflow = pd.to_numeric(sector_df.loc[financial_mask, "主力净流入"], errors="coerce").fillna(0).sum()
        theme_inflow = pd.to_numeric(sector_df.loc[~financial_mask, "主力净流入"], errors="coerce").fillna(0).head(20).sum()
        if financial_inflow > 0 and theme_inflow <= 0:
            financial_alert = "指数假强"
            reasons.append("金融拉盘但题材资金未跟")
        elif financial_inflow > 0:
            financial_alert = "金融支持"

    return {
        "生成时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "开盘评分": score,
        "开盘定性": opening_type,
        "金融拉盘预警": financial_alert,
        "固定持仓影响": "有利" if score >= 58 else "不利" if score < 43 else "中性",
        "今日策略": strategy,
        "评分来源": "；".join(reasons),
    }


def fallback_preopen_ds_analysis(
    row: dict[str, Any],
    sector_df: pd.DataFrame,
    metal_df: pd.DataFrame,
    opening_df: pd.DataFrame | None = None,
) -> dict[str, str]:
    strategy = str(row.get("今日策略", "先确认"))
    opening_type = str(row.get("开盘定性", "未知"))
    financial_alert = str(row.get("金融拉盘预警", "无"))
    opening_df = opening_df if opening_df is not None else pd.DataFrame()
    actionable = opening_df.copy()
    if not actionable.empty and "状态" in actionable.columns:
        actionable = actionable[actionable["状态"].astype(str).eq("成功")]

    stock_instruction = "开盘区间数据不足，不新开仓"
    defense = "若金融预警转为指数假强，或持仓跌破系统支撑位，立即减仓止损"
    if not actionable.empty:
        stock = actionable.iloc[0]
        stock_name = str(stock.get("股票名称", "固定持仓")).strip() or "固定持仓"
        buy_range = str(stock.get("买进区间", "")).strip()
        sell_range = str(stock.get("卖出区间", "")).strip()
        support = str(stock.get("支撑位", "")).strip()
        stock_instruction = (
            f"{stock_name}仅在{buy_range or '系统买区'}分两次介入，"
            f"到{sell_range or '系统卖区'}分批卖出"
        )
        defense = f"{stock_name}跌破{support or '系统支撑位'}停止买入并减仓；指数假强时仓位降至三成内"

    if strategy == "可进攻":
        action = f"总仓不超六成；{stock_instruction}。"
    elif strategy == "只低吸":
        action = f"总仓不超四成，不追竞价高开；{stock_instruction}。"
    elif strategy == "先防守":
        action = f"总仓先降至三成内；{stock_instruction}。"
    elif strategy == "不做":
        action = "不开新仓；已有持仓跌破各自支撑位即减仓，反弹到卖出区间分批退出。"
    else:
        action = f"9:40前不下单；9:40后仅执行：{stock_instruction}。"

    sectors: list[str] = []
    sector_name_col = "板块名称" if "板块名称" in sector_df.columns else "所属板块"
    if not sector_df.empty and sector_name_col in sector_df.columns:
        sectors = [
            str(value).strip()
            for value in sector_df[sector_name_col].head(3).tolist()
            if str(value).strip()
        ]
    metal_state = ""
    if not metal_df.empty:
        metal_state = str(metal_df.iloc[-1].get("金属模块状态", ""))
    return {
        "DS操作建议": action,
        "DS重点模块": f"优先级：{'、'.join(sectors) or '暂无有效板块数据'}；只跟踪资金净流入且价格未破支撑的对象。",
        "DS防守条件": defense + "。",
        "DS补充观察": f"金融预警{financial_alert}；金属{metal_state or '暂无'}。",
    }


def build_preopen_ds_analysis(
    row: dict[str, Any],
    sector_df: pd.DataFrame,
    metal_df: pd.DataFrame,
    opening_df: pd.DataFrame,
) -> tuple[dict[str, str], str]:
    fallback = fallback_preopen_ds_analysis(row, sector_df, metal_df, opening_df)
    payload = {
        "任务": "根据开盘前数据给出今天开盘的实盘操作建议",
        "规则结论": row,
        "资金流向": compact_records(
            sector_df,
            ["板块名称", "所属板块", "板块轮动状态", "板块操作建议", "板块涨跌幅", "主力净流入", "板块广度"],
            limit=10,
        ),
        "金属宏观": compact_records(metal_df, ["金属模块状态", "金银比", "金油比", "金美指", "生成时间"], limit=3),
        "开盘区间": compact_records(
            opening_df,
            [
                "股票名称", "股票代码", "状态", "操作", "支撑位", "压力位", "买进区间", "卖出区间",
                "集合竞价价", "当前价", "昨收", "次日上涨概率", "达到1%概率", "止损概率", "实时行情时间",
            ],
            limit=8,
        ),
    }
    system_prompt = (
        "你是A股开盘执行计划员，不是行情评论员。只根据用户提供的数据输出严格JSON，且只能包含："
        "DS操作建议、DS重点模块、DS防守条件、DS补充观察。"
        "DS操作建议必须给出今天先做什么、不做什么、总仓位上限，并最多选择2只输入中存在的股票，"
        "逐只写明买进区间、卖出区间、跌破哪个支撑位停止或退出；没有有效区间就明确写不下单。"
        "DS重点模块必须按优先级写出1至3个输入中存在的板块，并给出可跟踪条件，不能只写强势板块。"
        "DS防守条件必须包含至少2个可核对的触发条件及触发后的动作，例如具体支撑位、金融预警或仓位比例。"
        "DS补充观察只写数据缺口、冲突或需要等待的时间点。"
        "禁止单独使用确认、观察、回踩、轻仓、关注、谨慎等空泛词；每个词后必须有价格、对象、时间或动作。"
        "不得编造输入中没有的股票、板块和价格，不输出分析过程，每个字段控制在120个中文字符以内。"
    )
    return call_ds_analysis(
        prompt_version="v5.01_preopen_prediction_actionable_ds",
        system_prompt=system_prompt,
        payload=payload,
        fallback=fallback,
        max_field_chars=120,
    )


def build_preopen_prediction() -> pd.DataFrame:
    market_df = read_csv(MARKET_ENV_FILE)
    sector_df = read_csv(SECTOR_FLOW_FILE)
    opening_df = read_csv(OPENING_LEVELS_FILE)
    metal_df = read_csv(METAL_MACRO_FILE)
    market_env = str(last_row(market_df).get("市场环境", "未知"))
    row = classify_opening(market_env, sector_df, metal_df, opening_df)
    ds_result, ds_status = build_preopen_ds_analysis(row, sector_df, metal_df, opening_df)
    row.update(ds_result)
    row["DS状态"] = ds_status
    return pd.DataFrame([row])


def write_report(df: pd.DataFrame) -> None:
    lines = [
        "# 开盘前综合预测",
        "",
        f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "- 用途：9:25 后给出当天开盘定性，辅助决定先防守还是只低吸。",
        "",
    ]
    lines.append(df.to_markdown(index=False) if not df.empty else "暂无开盘前预测。")
    if not df.empty:
        row = df.iloc[-1]
        lines.extend([
            "",
            "## DS开盘操作建议",
            "",
            f"- 操作建议：{row.get('DS操作建议', '')}",
            f"- 重点模块：{row.get('DS重点模块', '')}",
            f"- 防守条件：{row.get('DS防守条件', '')}",
            f"- 补充观察：{row.get('DS补充观察', '')}",
            f"- DS状态：{row.get('DS状态', '')}",
        ])
    OUTPUT_MD.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_MD.write_text("\n".join(lines), encoding="utf-8")


def run_preopen_prediction() -> pd.DataFrame:
    df = build_preopen_prediction()
    OUTPUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")
    write_report(df)
    print(f"开盘前综合预测已生成：{OUTPUT_CSV}")
    print(df.to_string(index=False))
    return df


if __name__ == "__main__":
    run_preopen_prediction()
