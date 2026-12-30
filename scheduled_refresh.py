# -*- coding: utf-8 -*-

from __future__ import annotations

import argparse
import fcntl
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlite_store import migrate_local_files_to_sqlite


STATE_FILE = Path("output/scheduled_refresh_status.json")
LOG_DIR = Path("logs")
LOCK_FILE = LOG_DIR / "scheduled_refresh.lock"
CHECK_INTERVAL_SECONDS = 2
COMMAND_TIMEOUT_SECONDS = 60 * 45
_alert_process: subprocess.Popen | None = None
_fast_alert_process: subprocess.Popen | None = None
FAST_COMMAND_TIMEOUTS = {
    "intraday-ds-advice": 35,
    "intraday-ds-force": 35,
    "holding-period-advice": 45,
    "opening-levels-live": 45,
    "t-mode": 15,
}

SCHEDULED_JOBS = [
    {
        "time": "09:25",
        "name": "集合竞价开盘区间刷新",
        "commands": [
            "market",
            "holdings-refresh",
            "opening-levels-live",
            "metal-macro",
            "preopen-predict",
            "holdings-signals",
            "sell",
            "t-mode",
            "intraday-ds-force",
        ],
    },
    {
        "time": "09:33",
        "name": "开盘第一轮T区间刷新",
        "commands": [
            "holdings-refresh",
            "opening-levels-live",
            "t-mode",
            "holdings-signals",
            "sell",
            "lunch",
        ],
    },
    {
        "time": "09:39",
        "name": "开盘计划刷新",
        "commands": [
            "market",
            "candidates",
            "tail",
            "plan",
            "holdings-refresh",
            "opening-levels-live",
            "metal-macro",
            "preopen-predict",
            "holdings-signals",
            "sell",
            "sector-rotation",
            "model-predict",
            "probability-predict",
            "decision-fusion",
            "t-mode",
            "intraday-ds-force",
        ],
    },
    {
        "time": "09:40",
        "name": "开盘第二轮T区间刷新",
        "commands": [
            "holdings-refresh",
            "opening-levels-live",
            "t-mode",
            "holdings-signals",
            "sell",
        ],
    },
    {
        "time": "10:00",
        "name": "早盘确认T区间刷新",
        "commands": [
            "holdings-refresh",
            "opening-levels-live",
            "t-mode",
            "holdings-signals",
            "sell",
            "lunch",
        ],
    },
    {
        "time": "10:50",
        "name": "午前风控T区间刷新",
        "commands": [
            "holdings-refresh",
            "opening-levels-live",
            "t-mode",
            "holdings-signals",
            "sell",
            "lunch",
        ],
    },
    {
        "time": "13:05",
        "name": "午后开盘关键判断",
        "commands": [
            "market",
            "holdings-refresh",
            "opening-levels-live",
            "t-mode",
            "holdings-signals",
            "sell",
            "intraday-ds-force",
        ],
    },
    {
        "time": "13:30",
        "name": "午后开盘T区间刷新",
        "commands": [
            "market",
            "holdings-refresh",
            "opening-levels-live",
            "t-mode",
            "holdings-signals",
            "sell",
            "lunch",
            "sector-rotation",
            "intraday-ds-force",
        ],
    },
    {
        "time": "14:00",
        "name": "午后动态刷新",
        "commands": [
            "market",
            "holdings-refresh",
            "holdings-signals",
            "opening-levels-live",
            "t-mode",
            "sell",
            "lunch",
            "sector-rotation",
            "model-predict",
            "probability-predict",
            "decision-fusion",
        ],
    },
    {
        "time": "14:30",
        "name": "尾盘前动态刷新",
        "commands": [
            "market",
            "holdings-refresh",
            "holdings-signals",
            "sell",
            "opening-levels-live",
            "t-mode",
            "holding-period-advice",
            "intraday-ds-force",
            "lunch",
            "sector-rotation",
            "model-predict",
            "probability-predict",
            "decision-fusion",
        ],
    },
    {
        "time": "14:50",
        "name": "收盘去留最终确认",
        "commands": [
            "holdings-refresh",
            "holdings-signals",
            "sell",
            "opening-levels-live",
            "t-mode",
            "holding-period-advice",
            "intraday-ds-force",
        ],
    },
    {
        "time": "15:00",
        "name": "收盘复盘刷新",
        "commands": [
            "market",
            "holdings-refresh",
            "opening-levels-live",
            "holdings-signals",
            "sell",
            "t-mode",
            "lunch",
            "next-day",
            "sector-rotation",
        ],
    },
    {
        "time": "15:05",
        "name": "收盘训练数据刷新",
        "commands": ["dataset", "quality"],
    },
    {
        "time": "15:10",
        "name": "收盘模型自动训练",
        "commands": ["model-train", "probability-train"],
    },
    {
        "time": "15:15",
        "name": "收盘模型自动预测",
        "commands": ["model-predict", "probability-predict", "calibrate-explain", "decision-fusion"],
    },
    {
        "time": "15:20",
        "name": "收盘模型报告生成",
        "commands": ["prediction-review", "daily-report", "performance-report"],
    },
]


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_text(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d")


def job_key(job: dict[str, Any]) -> str:
    return f"{job['time']}_{job['name']}"


def default_state() -> dict[str, Any]:
    return {
        "enabled": True,
        "running": False,
        "last_started_at": "",
        "last_finished_at": "",
        "last_job": "",
        "last_success": None,
        "last_error": "",
        "last_runs": {},
        "history": [],
        "schedule": [
            {
                "time": job["time"],
                "name": job["name"],
                "commands": job["commands"],
            }
            for job in SCHEDULED_JOBS
        ],
    }


def read_state(path: Path = STATE_FILE) -> dict[str, Any]:
    if not path.exists():
        return default_state()

    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default_state()

    merged = default_state()
    merged.update(state)
    merged["last_runs"] = state.get("last_runs", {})
    merged["history"] = state.get("history", [])
    merged["schedule"] = default_state()["schedule"]
    return merged


def write_state(state: dict[str, Any], path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(".tmp")
    temp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(path)


def is_trading_weekday(now: datetime) -> bool:
    return now.weekday() < 5


def due_jobs(state: dict[str, Any], now: datetime | None = None) -> list[dict[str, Any]]:
    current = now or datetime.now()
    if not is_trading_weekday(current):
        return []

    current_hm = current.strftime("%H:%M")
    today = today_text(current)
    last_runs = state.get("last_runs", {})
    jobs = []

    for job in SCHEDULED_JOBS:
        if current_hm >= job["time"] and last_runs.get(job_key(job)) != today:
            jobs.append(job)

    return sorted(jobs, key=lambda item: item["time"])


def recover_interrupted_state(
    state: dict[str, Any], now: datetime | None = None, *, lock_acquired: bool = False,
) -> dict[str, Any]:
    if not state.get("running"):
        return state

    current = now or datetime.now()
    try:
        started = datetime.strptime(str(state.get("last_started_at", "")), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        started = current - timedelta(seconds=COMMAND_TIMEOUT_SECONDS + 1)

    if not lock_acquired and current - started <= timedelta(seconds=COMMAND_TIMEOUT_SECONDS):
        return state

    recovered = state.copy()
    recovered.update({
        "running": False,
        "last_finished_at": current.strftime("%Y-%m-%d %H:%M:%S"),
        "last_success": False,
        "last_error": "上次刷新任务异常中断，调度器已自动恢复",
    })
    write_state(recovered)
    append_log(f"[{now_text()}] recovered interrupted scheduler state")
    return recovered


def append_log(message: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / f"scheduled_refresh_{today_text()}.log"
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(message.rstrip() + "\n")


def run_main_command(command: str, *, migrate: bool = True, timeout: int | None = None) -> dict[str, Any]:
    started = now_text()
    append_log(f"[{started}] start {command}")

    try:
        result = subprocess.run(
            [sys.executable, "main.py", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout or FAST_COMMAND_TIMEOUTS.get(command, COMMAND_TIMEOUT_SECONDS),
        )
        finished = now_text()
        success = result.returncode == 0
        append_log(f"[{finished}] finish {command} success={success}")

        if result.stdout:
            append_log(result.stdout[-4000:])
        if result.stderr:
            append_log(result.stderr[-4000:])

        if success and migrate:
            try:
                migrate_local_files_to_sqlite()
            except Exception as exc:
                append_log(f"[{now_text()}] sqlite migration skipped after {command}: {exc}")

        return {
            "command": command,
            "success": success,
            "returncode": result.returncode,
            "started_at": started,
            "finished_at": finished,
            "stdout_tail": (result.stdout or "")[-1000:],
            "stderr_tail": (result.stderr or "")[-1000:],
        }
    except Exception as exc:
        finished = now_text()
        append_log(f"[{finished}] fail {command}: {exc}")
        return {
            "command": command,
            "success": False,
            "returncode": -1,
            "started_at": started,
            "finished_at": finished,
            "stdout_tail": "",
            "stderr_tail": str(exc),
        }


def refresh_price_pair() -> list[dict[str, Any]]:
    levels = run_main_command("opening-levels-live", migrate=False)
    if not levels["success"]:
        return [levels]
    return [levels, run_main_command("t-mode", migrate=False)]


def start_intraday_alerts() -> None:
    global _alert_process
    if _alert_process is not None and _alert_process.poll() is None:
        return
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with (LOG_DIR / "intraday_push.log").open("a") as log:
            _alert_process = subprocess.Popen(
                [sys.executable, "-u", "intraday_push_alerts.py"], stdout=log, stderr=subprocess.STDOUT,
            )
    except OSError as exc:
        append_log(f"[{now_text()}] intraday alerts unavailable: {type(exc).__name__}")


def keep_fast_alerts_running() -> None:
    global _fast_alert_process
    if _fast_alert_process is not None and _fast_alert_process.poll() is None:
        return
    try:
        with (LOG_DIR / "intraday_push.log").open("a") as log:
            _fast_alert_process = subprocess.Popen([sys.executable, "-u", "intraday_push_alerts.py", "--fast"],
                                                   stdout=log, stderr=subprocess.STDOUT)
    except OSError as exc:
        append_log(f"[{now_text()}] fast alerts unavailable: {type(exc).__name__}")


def record_price_refresh(state: dict[str, Any], minute: str, results: list[dict[str, Any]]) -> None:
    state["last_live_minute"] = minute
    if len(results) == 2 and all(item["success"] for item in results):
        state["last_live_refresh_at"] = now_text()
        start_intraday_alerts()


def run_job(job: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    key = job_key(job)
    started = now_text()
    state.update({
        "running": True,
        "last_started_at": started,
        "last_finished_at": "",
        "last_job": job["name"],
        "last_success": None,
        "last_error": "",
    })
    write_state(state)
    append_log(f"[{started}] job start {key}")

    command_results = []
    recent_levels = None
    for command in job["commands"]:
        current = datetime.now()
        minute = current.strftime("%Y-%m-%d %H:%M")
        if (is_intraday_live_window(current) and recent_levels is None
                and command not in {"opening-levels-live", "t-mode"}
                and state.get("last_live_minute") != minute):
            record_price_refresh(state, minute, refresh_price_pair())
            write_state(state)
        result = run_main_command(command)
        command_results.append(result)
        if command == "opening-levels-live":
            recent_levels = result
        elif command == "t-mode" and recent_levels is not None:
            record_price_refresh(state, recent_levels["started_at"][:16], [recent_levels, result])
            recent_levels = None
            write_state(state)
    success = all(result["success"] for result in command_results)
    error_commands = [
        result["command"]
        for result in command_results
        if not result["success"]
    ]
    finished = now_text()

    state["running"] = False
    state["last_finished_at"] = finished
    state["last_job"] = job["name"]
    state["last_success"] = success
    state["last_error"] = "；".join(error_commands)
    state.setdefault("last_runs", {})[key] = today_text()
    state.setdefault("history", []).insert(0, {
        "job_key": key,
        "name": job["name"],
        "scheduled_time": job["time"],
        "started_at": started,
        "finished_at": finished,
        "success": success,
        "failed_commands": error_commands,
    })
    state["history"] = state["history"][:20]
    write_state(state)
    append_log(f"[{finished}] job finish {key} success={success}")

    return state["history"][0]


def run_due_jobs(now: datetime | None = None) -> list[dict[str, Any]]:
    state = recover_interrupted_state(read_state(), now)
    jobs = due_jobs(state, now)
    results = []

    for job in jobs:
        state = read_state()
        if state.get("running"):
            break
        results.append(run_job(job, state))

    return results


def is_intraday_live_window(now: datetime) -> bool:
    if not is_trading_weekday(now):
        return False
    current = now.hour * 60 + now.minute
    return (9 * 60 + 25 <= current <= 11 * 60 + 30) or (13 * 60 <= current <= 15 * 60)


def run_intraday_minute_refresh(now: datetime | None = None) -> dict[str, Any] | None:
    current = now or datetime.now()
    if not is_intraday_live_window(current):
        return None

    state = read_state()
    minute_key = current.strftime("%Y-%m-%d %H:%M")
    if state.get("running") or state.get("last_live_minute") == minute_key:
        return None

    started = now_text()
    state.update({
        "running": True,
        "last_started_at": started,
        "last_job": "分钟级做T与支撑压力刷新",
        "last_error": "",
    })
    write_state(state)
    from intraday_ds_advisor import key_window_trigger

    ds_command = "intraday-ds-force" if key_window_trigger(current) else "intraday-ds-advice"
    results = refresh_price_pair()
    record_price_refresh(state, minute_key, results)
    write_state(state)
    if len(results) == 2 and all(item["success"] for item in results):
        results.append(run_main_command(ds_command, migrate=False, timeout=15))
    success = all(item["success"] for item in results)
    finished = now_text()
    state = read_state()
    state.update({
        "running": False,
        "last_finished_at": finished,
        "last_job": "分钟级做T与支撑压力刷新",
        "last_success": success,
        "last_error": "；".join(item["command"] for item in results if not item["success"]),
    })
    write_state(state)
    append_log(f"[{finished}] live minute refresh success={success}")
    return {"success": success, "finished_at": finished, "results": results}


def scheduler_loop(*, once: bool = False) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("w") as lock_fh:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            append_log(f"[{now_text()}] another scheduler is already running")
            return

        recover_interrupted_state(read_state(), lock_acquired=True)
        if once:
            print(json.dumps(run_due_jobs(), ensure_ascii=False, indent=2))
            return
        append_log(f"[{now_text()}] scheduled refresh daemon started")
        while True:
            keep_fast_alerts_running()
            run_due_jobs()
            run_intraday_minute_refresh()
            time.sleep(CHECK_INTERVAL_SECONDS)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="后台定时刷新交易系统数据")
    parser.add_argument("--daemon", action="store_true", help="常驻后台，按固定时间自动刷新")
    parser.add_argument("--once", action="store_true", help="只检查并执行一次到期任务")
    parser.add_argument("--status", action="store_true", help="输出当前刷新状态")
    return parser


def main() -> int:
    args = build_parser().parse_args()

    if args.status:
        print(json.dumps(read_state(), ensure_ascii=False, indent=2))
        return 0

    if args.once:
        scheduler_loop(once=True)
        return 0

    if args.daemon:
        scheduler_loop()
        return 0

    print(json.dumps(read_state(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
