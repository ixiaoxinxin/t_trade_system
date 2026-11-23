# -*- coding: utf-8 -*-

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from common import normalize_code, safe_float
from ds_analysis import call_ds_analysis


TRADE_RECORD_FILE = Path("output/trade_records.csv")
PROFILE_FILE = Path("output/personal_t_calibration.json")


def _clamp(value: Any, low: float, high: float, fallback: float) -> float:
    parsed = safe_float(value, fallback)
    return round(min(high, max(low, parsed)), 4)


def _file_fingerprint(path: Path) -> str:
    if not path.exists():
        return "missing"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _trade_summary(df: pd.DataFrame) -> dict[str, Any]:
    work = df.copy()
    if "闭环状态" in work.columns:
        work = work[work["闭环状态"].astype(str).eq("已闭环")]
    for column in ["买入价格", "卖出价格", "到手利润", "收益率"]:
        work[column] = pd.to_numeric(work.get(column), errors="coerce")
    work["价差率"] = (work["卖出价格"] / work["买入价格"] - 1) * 100
    if "交易日期" in work.columns:
        work["交易日期"] = pd.to_datetime(work["交易日期"], errors="coerce")
        work = work.sort_values(["交易日期", "记录时间"] if "记录时间" in work.columns else ["交易日期"])

    def metrics(part: pd.DataFrame) -> dict[str, Any]:
        if part.empty:
            return {"样本数": 0}
        profit = pd.to_numeric(part["到手利润"], errors="coerce").fillna(0)
        returns = pd.to_numeric(part["收益率"], errors="coerce").dropna()
        spreads = pd.to_numeric(part["价差率"], errors="coerce").dropna()
        return {
            "样本数": int(len(part)),
            "胜率": round(float((profit > 0).mean() * 100), 2),
            "平均收益率": round(float(returns.mean()), 3) if not returns.empty else 0.0,
            "收益率中位数": round(float(returns.median()), 3) if not returns.empty else 0.0,
            "价差率中位数": round(float(spreads.median()), 3) if not spreads.empty else 0.0,
            "累计到手利润": round(float(profit.sum()), 2),
            "按计划执行率": round(float(part.get("是否按计划执行", pd.Series(index=part.index, dtype=str)).astype(str).eq("是").mean() * 100), 2),
        }

    by_type: dict[str, Any] = {}
    if "交易类型" in work.columns:
        for trade_type, part in work.groupby("交易类型"):
            by_type[str(trade_type)] = metrics(part)

    by_stock: list[dict[str, Any]] = []
    if {"股票名称", "股票代码"}.issubset(work.columns):
        for (name, code), part in work.groupby(["股票名称", "股票代码"]):
            item = {"股票名称": str(name), "股票代码": normalize_code(code), **metrics(part)}
            by_stock.append(item)
        by_stock = sorted(by_stock, key=lambda item: item.get("样本数", 0), reverse=True)[:12]

    return {
        "全部闭环": metrics(work),
        "最近30笔": metrics(work.tail(30)),
        "按交易类型": by_type,
        "主要个股": by_stock,
    }


def _fallback_weights(summary: dict[str, Any]) -> dict[str, str]:
    overall = summary.get("按交易类型", {}).get("日内T", {})
    intraday = summary.get("按交易类型", {}).get("日内T", {})
    sample_count = int(overall.get("样本数", 0) or 0)
    intraday_median = safe_float(intraday.get("收益率中位数"), 0.0)
    plan_rate = safe_float(overall.get("按计划执行率"), 0.0)
    influence = 0.25 if sample_count >= 100 else 0.18 if sample_count >= 30 else 0.08
    sell_shift = 0.22 if intraday_median >= 0.8 else 0.12
    buy_shift = -0.16 if plan_rate >= 80 else -0.08
    return {
        "买区中心修正_pct": f"{buy_shift:.3f}",
        "卖区中心修正_pct": f"{sell_shift:.3f}",
        "区间宽度倍数": "1.080",
        "个性化权重": f"{influence:.3f}",
        "交易水平": "纪律稳定",
        "校准结论": "高胜率且执行稳定，买点略等回落，卖点保留更充分空间。",
    }


def build_personal_profile(use_ds: bool = True) -> dict[str, Any]:
    if not TRADE_RECORD_FILE.exists():
        summary = {"全部闭环": {"样本数": 0}, "最近30笔": {"样本数": 0}, "按交易类型": {}, "主要个股": []}
    else:
        summary = _trade_summary(pd.read_csv(TRADE_RECORD_FILE, dtype={"股票代码": str}))
    fallback = _fallback_weights(summary)
    system_prompt = (
        "你是A股日内做T风控校准器。只根据用户的日内T闭环交易画像输出严格JSON，字段为："
        "买区中心修正_pct、卖区中心修正_pct、区间宽度倍数、个性化权重、交易水平、校准结论。"
        "买区中心修正_pct范围-0.25到0.10，负数表示等待更深回落；卖区中心修正_pct范围-0.10到0.30；"
        "区间宽度倍数范围0.90到1.15；个性化权重范围0到0.30。"
        "权重只用于小幅修正实时技术区间，不能替代支撑压力；不要编造最优买卖点，不展示计算过程。"
    )
    result, status = call_ds_analysis(
        prompt_version="v5_personal_t_calibration_1.0",
        system_prompt=system_prompt,
        payload={
            "任务": "只评估日内T习惯和水平，给出受限的当日买卖区间校准权重",
            "日内T画像": summary.get("按交易类型", {}).get("日内T", {}),
            "最近交易仅作质量参考": summary.get("最近30笔", {}),
        },
        fallback=fallback,
        enabled=use_ds,
        max_field_chars=80,
    )
    profile = {
        "生成时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "数据指纹": _file_fingerprint(TRADE_RECORD_FILE),
        "DS状态": status,
        "样本摘要": summary,
        "校准样本口径": "仅日内T",
        "买区中心修正_pct": _clamp(result.get("买区中心修正_pct"), -0.25, 0.10, safe_float(fallback["买区中心修正_pct"])),
        "卖区中心修正_pct": _clamp(result.get("卖区中心修正_pct"), -0.10, 0.30, safe_float(fallback["卖区中心修正_pct"])),
        "区间宽度倍数": _clamp(result.get("区间宽度倍数"), 0.90, 1.15, safe_float(fallback["区间宽度倍数"])),
        "个性化权重": _clamp(result.get("个性化权重"), 0.0, 0.30, safe_float(fallback["个性化权重"])),
        "交易水平": str(result.get("交易水平", fallback["交易水平"])),
        "校准结论": str(result.get("校准结论", fallback["校准结论"])),
    }
    PROFILE_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROFILE_FILE.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
    return profile


def load_personal_profile() -> dict[str, Any]:
    if not PROFILE_FILE.exists():
        return build_personal_profile(use_ds=False)
    try:
        return json.loads(PROFILE_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return build_personal_profile(use_ds=False)


def apply_personal_calibration(levels: dict[str, float], profile: dict[str, Any]) -> tuple[dict[str, float], dict[str, Any]]:
    adjusted = levels.copy()
    weight = _clamp(profile.get("个性化权重"), 0.0, 0.30, 0.0)
    # 15% is the normal confidence weight. Lower-confidence profiles are blended
    # down; normal and stronger profiles use the already bounded DS correction.
    confidence_factor = min(1.0, weight / 0.15) if weight > 0 else 0.0
    buy_shift = _clamp(profile.get("买区中心修正_pct"), -0.25, 0.10, 0.0) * confidence_factor / 100
    sell_shift = _clamp(profile.get("卖区中心修正_pct"), -0.10, 0.30, 0.0) * confidence_factor / 100
    width_scale = 1 + (_clamp(profile.get("区间宽度倍数"), 0.90, 1.15, 1.0) - 1) * confidence_factor

    for prefix, shift in (("buy", buy_shift), ("sell", sell_shift)):
        low = safe_float(levels.get(f"{prefix}_low"))
        high = safe_float(levels.get(f"{prefix}_high"))
        if low <= 0 or high <= 0:
            continue
        center = (low + high) / 2 * (1 + shift)
        half_width = max(0.005, (high - low) / 2 * width_scale)
        adjusted[f"{prefix}_low"] = round(center - half_width, 2)
        adjusted[f"{prefix}_high"] = round(center + half_width, 2)

    if adjusted.get("sell_low", 0) <= adjusted.get("buy_high", 0):
        adjusted["sell_low"] = round(adjusted["buy_high"] + 0.01, 2)
        adjusted["sell_high"] = max(round(adjusted.get("sell_high", 0), 2), round(adjusted["sell_low"] + 0.01, 2))
    sample_count = int(profile.get("样本摘要", {}).get("按交易类型", {}).get("日内T", {}).get("样本数", 0) or 0)
    return adjusted, {
        "个性化样本数": sample_count,
        "个性化权重": round(weight * 100, 1),
        "个人买区修正": f"{buy_shift * 100:+.3f}%",
        "个人卖区修正": f"{sell_shift * 100:+.3f}%",
        "个人区间宽度": round(width_scale, 3),
        "交易水平": profile.get("交易水平", "样本不足"),
        "个性化结论": profile.get("校准结论", "未启用个性化校准"),
        "个性化校准时间": profile.get("生成时间", ""),
        "个性化DS状态": profile.get("DS状态", ""),
    }


def run_personal_t_calibration() -> dict[str, Any]:
    profile = build_personal_profile(use_ds=True)
    print(json.dumps(profile, ensure_ascii=False, indent=2))
    return profile


if __name__ == "__main__":
    run_personal_t_calibration()
