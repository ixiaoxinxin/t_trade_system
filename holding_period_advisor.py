# -*- coding: utf-8 -*-

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from common import normalize_code, safe_float
from ds_analysis import append_usage, get_provider, load_config
from fixed_holdings import FIXED_HOLDINGS
from llm_labeler import call_chat_completion, estimate_cost, load_local_env, usage_row


T_MODE_FILE = Path("output/t_mode_decision.csv")
LEVELS_FILE = Path("output/opening_levels.csv")
MODEL_FILE = Path("output/model_predictions_v2.6.csv")
CALIBRATED_FILE = Path("output/calibrated_probabilities_v2.8.csv")
SCORECARD_FILE = Path("output/model_scorecard_v2.9.csv")
TRADE_FILE = Path("output/trade_records.csv")
OUTPUT_CSV = Path("output/holding_period_advice.csv")
OUTPUT_MD = Path("output/holding_period_advice.md")


def read_csv(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    try:
        return pd.read_csv(path, dtype={"股票代码": str, "stock_code": str})
    except Exception:
        return pd.DataFrame()


def latest_by_code(df: pd.DataFrame) -> dict[str, dict[str, Any]]:
    if df.empty:
        return {}
    code_col = "股票代码" if "股票代码" in df.columns else "stock_code" if "stock_code" in df.columns else ""
    if not code_col:
        return {}
    work = df.copy()
    work[code_col] = work[code_col].apply(normalize_code)
    for column in ["刷新时间", "created_at", "predict_date"]:
        if column in work.columns:
            work = work.sort_values(column)
    return {normalize_code(row[code_col]): row.to_dict() for _, row in work.drop_duplicates(code_col, keep="last").iterrows()}


def model_quality(scorecard: pd.DataFrame) -> tuple[str, float, int]:
    if scorecard.empty:
        return "样本不足", 0.0, 0
    rows = scorecard[scorecard.get("metric_name", pd.Series(dtype=str)).astype(str).eq("direction_hit_rate")]
    rows = rows[rows.get("segment_type", pd.Series(index=rows.index, dtype=str)).astype(str).eq("all")]
    if rows.empty:
        return "样本不足", 0.0, 0
    row = rows.iloc[-1]
    score = safe_float(row.get("score"), 0.0)
    count = int(safe_float(row.get("sample_count"), 0))
    quality = "可参考" if count >= 30 and score >= 0.55 else "仅观察"
    return quality, score, count


def long_cycle_samples(trades: pd.DataFrame) -> int:
    if trades.empty or "交易类型" not in trades.columns:
        return 0
    return int(trades["交易类型"].astype(str).eq("长周期T").sum())


def build_rule_rows() -> list[dict[str, Any]]:
    t_rows = latest_by_code(read_csv(T_MODE_FILE))
    level_rows = latest_by_code(read_csv(LEVELS_FILE))
    model_rows = latest_by_code(read_csv(MODEL_FILE))
    calibrated_rows = latest_by_code(read_csv(CALIBRATED_FILE))
    quality, direction_score, quality_samples = model_quality(read_csv(SCORECARD_FILE))
    long_samples = long_cycle_samples(read_csv(TRADE_FILE))
    rows = []
    for item in FIXED_HOLDINGS:
        code = normalize_code(item["股票代码"])
        name = item["股票名称"]
        t_row = t_rows.get(code, {})
        level_row = level_rows.get(code, {})
        model = model_rows.get(code, {})
        calibrated = calibrated_rows.get(code, {})
        up_probability = safe_float(model.get("next_day_up_probability"), 0.0)
        hit_probability = safe_float(calibrated.get("calibrated_hit_1pct_probability"), 0.0)
        stop_probability = safe_float(calibrated.get("calibrated_stop_2pct_probability"), 1.0)
        trend = str(t_row.get("多周期结论", "数据不足"))
        intraday = str(t_row.get("分时趋势", "数据不足"))
        risk_signal = str(t_row.get("卖点信号", ""))
        data_status = str(t_row.get("数据状态", "数据不足"))
        gate_reasons = []
        if quality != "可参考":
            gate_reasons.append("预测模型暂不具备强排序能力")
        if up_probability < 0.60:
            gate_reasons.append("次日上涨概率不足60%")
        if hit_probability < 0.55:
            gate_reasons.append("校准后+1%概率不足55%")
        if stop_probability > 0.20:
            gate_reasons.append("校准后止损概率高于20%")
        if trend != "多周期偏强" or intraday not in {"回升", "止跌"}:
            gate_reasons.append("尾盘分时结构未达到偏强标准")
        if risk_signal in {"止损", "清仓"}:
            gate_reasons.append(f"{risk_signal}信号否决留仓")
        if data_status != "正常":
            gate_reasons.append("数据状态异常")
        allow_overnight = not gate_reasons
        rows.append({
            "生成时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "股票代码": code,
            "股票名称": name,
            "日内路径": t_row.get("日内路径", t_row.get("推荐模式", "等待")),
            "执行置信度": t_row.get("执行置信度", t_row.get("推荐强度", "低")),
            "当前价": t_row.get("当前价", level_row.get("当前价", "")),
            "买入区间": t_row.get("买入区间", level_row.get("买进区间", "")),
            "卖出区间": t_row.get("卖出区间", level_row.get("卖出区间", "")),
            "支撑位": t_row.get("支撑位", level_row.get("支撑位", "")),
            "压力位": t_row.get("压力位", level_row.get("压力位", "")),
            "执行状态": t_row.get("执行状态", ""),
            "闭环概率": t_row.get("闭环概率", 0),
            "预计净空间": t_row.get("预计净空间", 0),
            "3分钟确认": t_row.get("3分钟确认", ""),
            "1分钟状态": t_row.get("1分钟状态", ""),
            "5分钟趋势": t_row.get("5分钟趋势", ""),
            "15分钟趋势": t_row.get("15分钟趋势", ""),
            "30分钟趋势": t_row.get("30分钟趋势", ""),
            "同时段量比": t_row.get("同时段量比", 0),
            "量价方向": t_row.get("量价方向", 0),
            "VWAP偏离": t_row.get("VWAP偏离", 0),
            "市场环境": t_row.get("市场环境", ""),
            "风险等级": t_row.get("风险等级", ""),
            "金融预警": t_row.get("金融预警", ""),
            "关联品种": level_row.get("关联品种", "无"),
            "外部趋势": level_row.get("外部趋势", "不适用"),
            "外部指导": level_row.get("外部指导", ""),
            "规则允许隔日": "是" if allow_overnight else "否",
            "规则收盘意见": "允许隔日观察" if allow_overnight else "日内闭环",
            "次日上涨概率": up_probability,
            "校准后1%概率": hit_probability,
            "校准后止损概率": stop_probability,
            "多周期结论": trend,
            "分时趋势": intraday,
            "模型质量": quality,
            "模型方向命中率": direction_score,
            "模型质量样本": quality_samples,
            "长周期样本": long_samples,
            "规则否决条件": "；".join(gate_reasons) if gate_reasons else "无硬性否决",
        })
    return rows


def call_deepseek(rows: list[dict[str, Any]]) -> tuple[dict[str, dict[str, str]], str]:
    config = load_config()
    llm_config = config.get("llm_labeling", {})
    provider, provider_config, timeout_seconds = get_provider(config)
    if not rows or not bool(llm_config.get("enabled", False)):
        return {}, "disabled"
    prompt = (
        "你是A股固定持仓的收盘去留复核助手。用户默认所有新增T仓必须日内闭环。"
        "你只能对底仓给观察意见，不能把亏损的日内T仓被动转为隔日或长周期。"
        "必须综合当前价与支撑压力、日内闭环状态、3分钟确认、1/5/15/30分钟趋势、量价、市场风险、"
        "模型概率，以及有色股票的伦敦金和碳酸锂指导；尾盘数据冲突时优先日内闭环。"
        "输出严格JSON：{\"建议\":[{\"股票代码\":\"六位代码\",\"意见\":\"日内闭环|允许隔日观察|长周期观察\","
        "\"置信度\":\"高|中|低\",\"理由\":\"不超过45字\",\"最晚退出\":\"当日|下一交易日14:00|5个交易日内\"}]}。"
        "规则允许隔日为否时只能输出日内闭环；长周期样本少于10时不得输出长周期观察。"
    )
    load_local_env()
    try:
        result, input_tokens, output_tokens = call_chat_completion(
            provider_config,
            [{"role": "system", "content": prompt}, {"role": "user", "content": json.dumps(rows, ensure_ascii=False)}],
            timeout_seconds=timeout_seconds,
        )
        append_usage([usage_row(
            provider=provider,
            model=str(provider_config.get("model", "deepseek-chat")),
            prompt_version="v5_intraday_close_advice_1.0",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_estimate_cny=estimate_cost(provider_config, input_tokens, output_tokens),
            status="success",
        )])
        advice = result.get("建议", []) if isinstance(result, dict) else []
        return {
            normalize_code(item.get("股票代码", "")): {key: str(value) for key, value in item.items()}
            for item in advice if isinstance(item, dict) and normalize_code(item.get("股票代码", ""))
        }, "success"
    except Exception as exc:
        return {}, f"failed:{type(exc).__name__}"


def build_advice_frame(
    rows: list[dict[str, Any]],
    ds_rows: dict[str, dict[str, str]],
    ds_status: str,
) -> pd.DataFrame:
    result = []
    for row in rows:
        ds = ds_rows.get(row["股票代码"], {})
        opinion = ds.get("意见", row["规则收盘意见"])
        if row["规则允许隔日"] != "是":
            opinion = "日内闭环"
        if opinion == "长周期观察" and int(row["长周期样本"]) < 10:
            opinion = "日内闭环"
        result.append({
            **row,
            "收盘去留意见": opinion,
            "DS置信度": ds.get("置信度", "规则" if ds_status == "规则先行" else "低"),
            "DS理由": ds.get("理由", row["规则否决条件"]),
            "最晚退出": ds.get("最晚退出", "当日" if opinion == "日内闭环" else "下一交易日14:00"),
            "DS状态": ds_status,
        })
    return pd.DataFrame(result)


def write_advice_report(df: pd.DataFrame) -> None:
    OUTPUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")
    lines = [
        "# 固定持仓收盘去留意见",
        "",
        f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "- 默认：新增T仓日内闭环；隔日和长周期仅针对底仓提供观察意见。",
        "",
        df.to_markdown(index=False) if not df.empty else "暂无数据。",
    ]
    OUTPUT_MD.write_text("\n".join(lines), encoding="utf-8")


def run_holding_period_advice() -> pd.DataFrame:
    rows = build_rule_rows()
    # First persist the deterministic close decision. If the DS request stalls,
    # the page still has a timely 14:30 answer instead of showing "waiting".
    write_advice_report(build_advice_frame(rows, {}, "规则先行"))
    ds_rows, ds_status = call_deepseek(rows)
    df = build_advice_frame(rows, ds_rows, ds_status)
    write_advice_report(df)
    print(f"收盘去留意见已生成：{OUTPUT_CSV}")
    return df


if __name__ == "__main__":
    run_holding_period_advice()
