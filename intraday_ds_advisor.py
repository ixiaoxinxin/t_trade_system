# -*- coding: utf-8 -*-

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from common import normalize_code, safe_float
from ds_analysis import append_usage, get_provider, load_config
from llm_labeler import call_chat_completion, estimate_cost, load_local_env, usage_row


T_MODE_FILE = Path("output/t_mode_decision.csv")
LEVELS_FILE = Path("output/opening_levels.csv")
OUTPUT_FILE = Path("output/intraday_ds_advice.csv")
STATE_FILE = Path("output/intraday_ds_advice_state.json")
COOLDOWN_MINUTES = 10
KEY_MOMENTS = (
    (9, 25, "集合竞价"),
    (9, 39, "开盘计划"),
    (13, 5, "午后开盘确认"),
    (13, 30, "午后趋势确认"),
    (14, 30, "尾盘初判"),
    (14, 50, "收盘去留"),
)
KEY_WINDOW_MINUTES = 15


def read_csv(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    try:
        return pd.read_csv(path, dtype={"股票代码": str})
    except Exception:
        return pd.DataFrame()


def latest_by_code(df: pd.DataFrame) -> dict[str, dict[str, Any]]:
    if df.empty or "股票代码" not in df.columns:
        return {}
    work = df.copy()
    work["股票代码"] = work["股票代码"].apply(normalize_code)
    for column in ["刷新时间", "实时行情时间"]:
        if column in work.columns:
            work = work.sort_values(column)
    return {normalize_code(row["股票代码"]): row.to_dict() for _, row in work.drop_duplicates("股票代码", keep="last").iterrows()}


def read_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {"stocks": {}}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"stocks": {}}


def write_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def key_window_trigger(now: datetime | None = None) -> str:
    current = now or datetime.now()
    current_minute = current.hour * 60 + current.minute
    matches = []
    for hour, minute, label in KEY_MOMENTS:
        distance = abs(current_minute - (hour * 60 + minute))
        if distance <= KEY_WINDOW_MINUTES:
            matches.append((distance, f"{hour:02d}:{minute:02d}{label}"))
    if not matches:
        return ""
    matches.sort(key=lambda item: item[0])
    return f"关键窗口·{matches[0][1]}前后15分钟"


def simple_action(row: dict[str, Any]) -> str:
    status = str(row.get("执行状态", "")).strip()
    path = str(row.get("日内路径", row.get("推荐模式", "不做T"))).strip()
    buy_zone = str(row.get("买入区间", "")).strip()
    sell_zone = str(row.get("卖出区间", "")).strip()
    if status.startswith("不做T") or path == "不做T":
        return "现在不操作"
    if status.startswith("等待"):
        return f"先等确认，买{buy_zone}，卖{sell_zone}"
    if path == "先卖后买":
        return f"到{sell_zone}卖，回落{buy_zone}买回"
    if path == "先买后卖":
        return f"到{buy_zone}买，反弹{sell_zone}卖"
    return "现在不操作"


def two_sided_actions(row: dict[str, Any]) -> tuple[str, str]:
    buy_zone = str(row.get("买入区间", "")).strip() or "等待刷新"
    sell_zone = str(row.get("卖出区间", "")).strip() or "等待刷新"
    buy = f"最好在{buy_zone}止跌后买"
    sell = f"到{sell_zone}滞涨后卖"
    if str(row.get("全天位置", "")) == "高位":
        buy = f"不追高，等{buy_zone}再买"
    if str(row.get("全天位置", "")) == "低位":
        sell = f"不杀跌，反弹到{sell_zone}再卖"
    return buy, sell


def ensure_two_sided_price_advice(
    row: dict[str, Any],
    buy_advice: str,
    sell_advice: str,
) -> tuple[str, str]:
    """Keep both actionable zones visible even when DS recommends no trade now."""
    fallback_buy, fallback_sell = two_sided_actions(row)
    buy_zone = str(row.get("买入区间", "")).strip()
    sell_zone = str(row.get("卖出区间", "")).strip()
    if not buy_advice or (buy_zone and buy_zone not in buy_advice):
        buy_advice = fallback_buy
    if not sell_advice or (sell_zone and sell_zone not in sell_advice):
        sell_advice = fallback_sell
    return buy_advice, sell_advice


def build_payload_rows() -> list[dict[str, Any]]:
    decisions = latest_by_code(read_csv(T_MODE_FILE))
    levels = latest_by_code(read_csv(LEVELS_FILE))
    rows = []
    for code, decision in decisions.items():
        level = levels.get(code, {})
        rows.append({
            "股票代码": code,
            "股票名称": decision.get("股票名称", level.get("股票名称", code)),
            "当前价": decision.get("当前价", level.get("当前价", "")),
            "算法日内路径": decision.get("日内路径", "不做T"),
            "算法执行状态": decision.get("执行状态", ""),
            "算法当下建议": simple_action(decision),
            "买入区间": decision.get("买入区间", ""),
            "卖出区间": decision.get("卖出区间", ""),
            "闭环概率": decision.get("闭环概率", 0),
            "预计净空间": decision.get("预计净空间", 0),
            "有效至": decision.get("有效至", ""),
            "3分钟确认": decision.get("3分钟确认", ""),
            "1分钟状态": decision.get("1分钟状态", ""),
            "5分钟趋势": decision.get("5分钟趋势", ""),
            "15分钟趋势": decision.get("15分钟趋势", ""),
            "30分钟趋势": decision.get("30分钟趋势", ""),
            "分时趋势": decision.get("分时趋势", ""),
            "同时段量比": decision.get("同时段量比", 0),
            "量价方向": decision.get("量价方向", 0),
            "支撑位": decision.get("支撑位", level.get("支撑位", "")),
            "压力位": decision.get("压力位", level.get("压力位", "")),
            "动态VWAP": decision.get("动态VWAP", level.get("动态VWAP", "")),
            "市场环境": decision.get("市场环境", ""),
            "风险等级": decision.get("风险等级", ""),
            "外部趋势": level.get("外部趋势", "不适用"),
            "外部指导": level.get("外部指导", ""),
            "全天定性": level.get("全天定性", "数据不足"),
            "全天位置": level.get("全天位置", "未知"),
            "全天位置分": level.get("全天位置分", 50),
            "全天中枢": level.get("全天中枢", ""),
            "全天合理买区": level.get("全天合理买区", ""),
            "全天合理卖区": level.get("全天合理卖区", ""),
            "全天追高线": level.get("全天追高线", ""),
            "结构状态": level.get("结构状态", ""),
        })
    return rows


def signature(row: dict[str, Any]) -> str:
    probability_bucket = int(safe_float(row.get("闭环概率", 0)) // 5 * 5)
    return "|".join([
        str(row.get("算法日内路径", "")),
        str(row.get("算法执行状态", "")),
        str(row.get("3分钟确认", "")),
        str(row.get("1分钟状态", "")),
        str(probability_bucket),
    ])


def is_critical_change(previous: dict[str, Any], row: dict[str, Any]) -> bool:
    previous_status = str(previous.get("status", ""))
    current_status = str(row.get("算法执行状态", ""))
    previous_path = str(previous.get("path", ""))
    current_path = str(row.get("算法日内路径", ""))
    return previous_path != current_path or previous_status.split("：")[0] != current_status.split("：")[0]


def select_due_rows(rows: list[dict[str, Any]], state: dict[str, Any], force: bool) -> list[dict[str, Any]]:
    now = datetime.now()
    due = []
    stocks = state.setdefault("stocks", {})
    for row in rows:
        code = normalize_code(row.get("股票代码", ""))
        previous = stocks.get(code, {})
        last_at = pd.to_datetime(previous.get("called_at", ""), errors="coerce")
        cooled = pd.isna(last_at) or now - last_at.to_pydatetime() >= timedelta(minutes=COOLDOWN_MINUTES)
        changed = previous.get("signature") != signature(row)
        if force or (changed and (cooled or is_critical_change(previous, row))):
            due.append(row)
    return due


def call_deepseek(rows: list[dict[str, Any]], trigger: str) -> tuple[dict[str, dict[str, str]], str]:
    if not rows:
        return {}, "skipped"
    config = load_config()
    provider, provider_config, timeout_seconds = get_provider(config)
    if not bool(config.get("llm_labeling", {}).get("enabled", False)):
        return {}, "disabled"
    system_prompt = (
        "你是A股日内T关键时点复核助手。算法每分钟计算价格，你只复核动作，不得修改买卖区间。"
        "用户当前可能尚未操作、已经买入或已经卖出，因此每只股票必须同时给出买入和卖出两方面建议，禁止只给单边动作。"
        "全天价格地图决定贵贱和买卖角色，分钟数据只决定是否立即执行；结构未破时不得把原买点改称卖点。"
        "必须服从算法硬约束：算法为不做T时不得改成交易；区间已过有效期时只能建议等待刷新；"
        "急跌、多周期偏弱或放量抛压时不得建议低吸；急拉且放量承接时不得机械卖飞。"
        "只输出严格JSON：{\"建议\":[{\"股票代码\":\"六位代码\",\"当前建议\":\"不超过16字\","
        "\"买入建议\":\"必须含买区和确认条件，不超过28字\",\"卖出建议\":\"必须含卖区和确认条件，不超过28字\","
        "\"关键原因\":\"不超过28字\",\"置信度\":\"高|中|低\"}]}。例如：当前先等确认；买入建议=最好在24.72-24.76止跌后买；卖出建议=到24.94-24.95滞涨后卖。"
    )
    load_local_env()
    try:
        result, input_tokens, output_tokens = call_chat_completion(
            provider_config,
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps({"触发点": trigger, "股票": rows}, ensure_ascii=False)},
            ],
            timeout_seconds=timeout_seconds,
        )
        append_usage([usage_row(
            provider=provider,
            model=str(provider_config.get("model", "deepseek-chat")),
            prompt_version="v5_intraday_key_moment_1.0",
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
        append_usage([usage_row(
            provider=provider,
            model=str(provider_config.get("model", "deepseek-chat")),
            prompt_version="v5_intraday_key_moment_1.0",
            status=f"failed:{type(exc).__name__}",
        )])
        return {}, f"failed:{type(exc).__name__}"


def run_intraday_ds_advice(
    *,
    force: bool = False,
    trigger: str = "状态变化",
    deduplicate_force: bool = True,
) -> pd.DataFrame:
    rows = build_payload_rows()
    state = read_state()
    current_minute = datetime.now().strftime("%Y-%m-%d %H:%M")
    if force and deduplicate_force and state.get("last_forced_minute") == current_minute:
        force = False
    due = select_due_rows(rows, state, force)
    ds_rows, ds_status = call_deepseek(due, trigger)
    old_rows = latest_by_code(read_csv(OUTPUT_FILE))
    now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    due_codes = {normalize_code(row.get("股票代码", "")) for row in due}
    result = []
    for row in rows:
        code = normalize_code(row.get("股票代码", ""))
        old = old_rows.get(code, {})
        ds = ds_rows.get(code, {})
        fallback_buy, fallback_sell = two_sided_actions(row)
        advice = ds.get("当前建议") or ds.get("当下建议") or (old.get("当下建议") if code not in due_codes else "") or row["算法当下建议"]
        buy_advice = ds.get("买入建议") or (old.get("买入建议") if code not in due_codes else "") or fallback_buy
        sell_advice = ds.get("卖出建议") or (old.get("卖出建议") if code not in due_codes else "") or fallback_sell
        buy_advice, sell_advice = ensure_two_sided_price_advice(row, buy_advice, sell_advice)
        reason = ds.get("关键原因") or (old.get("关键原因") if code not in due_codes else "") or str(row.get("算法执行状态", ""))
        confidence = ds.get("置信度") or (old.get("DS置信度") if code not in due_codes else "") or "低"
        result.append({
            "生成时间": now_text if code in due_codes else old.get("生成时间", now_text),
            "股票代码": code,
            "股票名称": row.get("股票名称", code),
            "当下建议": advice,
            "买入建议": buy_advice,
            "卖出建议": sell_advice,
            "关键原因": reason,
            "DS置信度": confidence,
            "触发点": trigger if code in due_codes else old.get("触发点", ""),
            "DS状态": ds_status if code in due_codes else old.get("DS状态", "未调用"),
        })
        if code in due_codes:
            state.setdefault("stocks", {})[code] = {
                "signature": signature(row),
                "called_at": now_text,
                "status": row.get("算法执行状态", ""),
                "path": row.get("算法日内路径", ""),
            }
    df = pd.DataFrame(result)
    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(OUTPUT_FILE, index=False, encoding="utf-8-sig")
    state["last_trigger"] = trigger
    state["last_run_at"] = now_text
    if force and due:
        state["last_forced_minute"] = current_minute
    write_state(state)
    print(f"盘中DS关键时点建议已生成：{OUTPUT_FILE}，本次调用{len(due)}只")
    return df


def run_intraday_ds_forced() -> pd.DataFrame:
    trigger = key_window_trigger() or "固定关键时点"
    return run_intraday_ds_advice(force=True, trigger=trigger)


def run_intraday_ds_manual() -> pd.DataFrame:
    return run_intraday_ds_advice(
        force=True,
        trigger="手动刷新",
        deduplicate_force=False,
    )


if __name__ == "__main__":
    run_intraday_ds_advice()
