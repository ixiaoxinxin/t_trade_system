# -*- coding: utf-8 -*-

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import sqlite3
from typing import Any

import pandas as pd

from common import normalize_code, safe_float


TRADE_RECORD_FILE = Path("output/trade_records.csv")
TRADE_DATABASE_FILE = Path("data/dataset/trade_dataset.sqlite3")
TRADE_DATABASE_URL_ENV = "TRADE_DATABASE_URL"

TRADE_RECORD_COLUMNS = [
    "记录ID",
    "记录时间",
    "交易日期",
    "交易类型",
    "股票代码",
    "股票名称",
    "方向",
    "买入价格",
    "卖出价格",
    "数量",
    "买入手续费",
    "卖出手续费",
    "卖出印花税",
    "手续费合计",
    "到手利润",
    "收益率",
    "闭环状态",
    "策略来源",
    "是否按计划执行",
    "备注",
]

TRADE_TYPE_OPTIONS = ("日内T", "隔日T", "短周期T", "长周期T")
ALLOWED_TRADE_TYPES = set(TRADE_TYPE_OPTIONS)
ALLOWED_DIRECTIONS = {"买入", "卖出", "买入并卖出"}
COMMISSION_RATE = 0.00025
MIN_COMMISSION = 5.0
SELL_STAMP_TAX_RATE = 0.0005

DB_TO_CN_COLUMNS = {
    "record_id": "记录ID",
    "recorded_at": "记录时间",
    "trade_date": "交易日期",
    "trade_type": "交易类型",
    "stock_code": "股票代码",
    "stock_name": "股票名称",
    "direction": "方向",
    "buy_price": "买入价格",
    "sell_price": "卖出价格",
    "quantity": "数量",
    "buy_commission": "买入手续费",
    "sell_commission": "卖出手续费",
    "sell_stamp_tax": "卖出印花税",
    "total_commission": "手续费合计",
    "net_profit": "到手利润",
    "return_rate": "收益率",
    "closed_status": "闭环状态",
    "strategy_source": "策略来源",
    "followed_plan": "是否按计划执行",
    "note": "备注",
}

CN_TO_DB_COLUMNS = {value: key for key, value in DB_TO_CN_COLUMNS.items()}

TRADE_RECORD_DB_COLUMNS = list(DB_TO_CN_COLUMNS)


def trade_database_url() -> str:
    return os.getenv(TRADE_DATABASE_URL_ENV, "").strip()


def postgres_enabled() -> bool:
    return bool(trade_database_url())


def connect_postgres():
    try:
        import psycopg2
    except ImportError as exc:
        raise RuntimeError("已配置交易数据库，但缺少 psycopg2-binary 依赖") from exc

    try:
        return psycopg2.connect(trade_database_url(), connect_timeout=10)
    except Exception as exc:
        raise RuntimeError("交易记录持久化数据库连接失败，请检查 TRADE_DATABASE_URL") from exc


def normalize_optional_code(code: Any) -> str:
    text = str(code).strip()
    if not text or text.lower() in ["nan", "none", "null"]:
        return ""

    normalized = normalize_code(text)
    return "" if normalized == "000000" else normalized


def calculate_commission(amount: float) -> float:
    if amount <= 0:
        return 0.0

    return round(max(amount * COMMISSION_RATE, MIN_COMMISSION), 2)


def calculate_sell_stamp_tax(amount: float) -> float:
    if amount <= 0:
        return 0.0

    return round(amount * SELL_STAMP_TAX_RATE, 2)


def ensure_sqlite_trade_record_table() -> None:
    TRADE_DATABASE_FILE.parent.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(TRADE_DATABASE_FILE) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trade_records (
                record_id TEXT PRIMARY KEY,
                recorded_at TEXT,
                trade_date TEXT,
                trade_type TEXT,
                stock_code TEXT,
                stock_name TEXT,
                direction TEXT,
                buy_price REAL,
                sell_price REAL,
                quantity INTEGER,
                buy_commission REAL,
                sell_commission REAL,
                sell_stamp_tax REAL,
                total_commission REAL,
                net_profit REAL,
                return_rate REAL,
                closed_status TEXT,
                strategy_source TEXT,
                followed_plan TEXT,
                note TEXT
            )
        """)
        existing_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(trade_records)").fetchall()
        }
        if "sell_stamp_tax" not in existing_columns:
            conn.execute("ALTER TABLE trade_records ADD COLUMN sell_stamp_tax REAL")
        conn.commit()


def ensure_postgres_trade_record_table() -> None:
    with connect_postgres() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS trade_records (
                    record_id TEXT PRIMARY KEY,
                    recorded_at TEXT,
                    trade_date TEXT,
                    trade_type TEXT,
                    stock_code TEXT,
                    stock_name TEXT,
                    direction TEXT,
                    buy_price DOUBLE PRECISION,
                    sell_price DOUBLE PRECISION,
                    quantity INTEGER,
                    buy_commission DOUBLE PRECISION,
                    sell_commission DOUBLE PRECISION,
                    sell_stamp_tax DOUBLE PRECISION,
                    total_commission DOUBLE PRECISION,
                    net_profit DOUBLE PRECISION,
                    return_rate DOUBLE PRECISION,
                    closed_status TEXT,
                    strategy_source TEXT,
                    followed_plan TEXT,
                    note TEXT
                )
            """)
        conn.commit()


def ensure_trade_record_table() -> None:
    if postgres_enabled():
        ensure_postgres_trade_record_table()
        return

    ensure_sqlite_trade_record_table()


def default_sqlite_enabled(path: Path) -> bool:
    return Path(path) == TRADE_RECORD_FILE


def load_trade_records_from_sqlite() -> pd.DataFrame:
    if not TRADE_DATABASE_FILE.exists():
        return pd.DataFrame(columns=TRADE_RECORD_COLUMNS)

    ensure_trade_record_table()

    with sqlite3.connect(TRADE_DATABASE_FILE) as conn:
        df = pd.read_sql_query("SELECT * FROM trade_records ORDER BY recorded_at DESC", conn)

    if df.empty:
        return pd.DataFrame(columns=TRADE_RECORD_COLUMNS)

    df = df.rename(columns=DB_TO_CN_COLUMNS)

    for col in TRADE_RECORD_COLUMNS:
        if col not in df.columns:
            df[col] = ""

    df["股票代码"] = df["股票代码"].apply(normalize_optional_code)

    return df[TRADE_RECORD_COLUMNS].copy()


def normalize_trade_record_frame(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame(columns=TRADE_RECORD_COLUMNS)

    normalized = df.rename(columns=DB_TO_CN_COLUMNS).copy()
    for col in TRADE_RECORD_COLUMNS:
        if col not in normalized.columns:
            normalized[col] = ""
    normalized["股票代码"] = normalized["股票代码"].apply(normalize_optional_code)
    return normalized[TRADE_RECORD_COLUMNS].copy()


def load_trade_records_from_postgres() -> pd.DataFrame:
    ensure_postgres_trade_record_table()
    with connect_postgres() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT {', '.join(TRADE_RECORD_DB_COLUMNS)} "
                "FROM trade_records ORDER BY recorded_at DESC"
            )
            rows = cursor.fetchall()

    return normalize_trade_record_frame(pd.DataFrame(rows, columns=TRADE_RECORD_DB_COLUMNS))


def write_trade_records_backup(df: pd.DataFrame, path: Path = TRADE_RECORD_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup_df = df.copy()

    for col in TRADE_RECORD_COLUMNS:
        if col not in backup_df.columns:
            backup_df[col] = ""

    backup_df = backup_df[TRADE_RECORD_COLUMNS]
    backup_df.to_csv(path, index=False, encoding="utf-8-sig")


def sync_trade_records_backup(path: Path = TRADE_RECORD_FILE) -> pd.DataFrame:
    df = load_trade_records_from_sqlite()
    if df.empty and path.exists():
        backup_df = pd.read_csv(path, dtype={"股票代码": str})
        if not backup_df.empty:
            for col in TRADE_RECORD_COLUMNS:
                if col not in backup_df.columns:
                    backup_df[col] = ""
            backup_df["股票代码"] = backup_df["股票代码"].apply(normalize_optional_code)
            return backup_df[TRADE_RECORD_COLUMNS].copy()

    write_trade_records_backup(df, path)
    return df


def append_trade_record_to_sqlite(record: dict) -> pd.DataFrame:
    ensure_trade_record_table()
    db_record = {db_col: record.get(cn_col, "") for cn_col, db_col in CN_TO_DB_COLUMNS.items()}

    with sqlite3.connect(TRADE_DATABASE_FILE) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO trade_records
            (record_id, recorded_at, trade_date, trade_type, stock_code, stock_name,
             direction, buy_price, sell_price, quantity, buy_commission, sell_commission,
             sell_stamp_tax, total_commission, net_profit, return_rate, closed_status, strategy_source,
             followed_plan, note)
            VALUES
            (:record_id, :recorded_at, :trade_date, :trade_type, :stock_code, :stock_name,
             :direction, :buy_price, :sell_price, :quantity, :buy_commission, :sell_commission,
             :sell_stamp_tax, :total_commission, :net_profit, :return_rate, :closed_status, :strategy_source,
             :followed_plan, :note)
            """,
            db_record,
        )
        conn.commit()

    return load_trade_records_from_sqlite()


def upsert_trade_record_to_postgres(record: dict) -> None:
    ensure_postgres_trade_record_table()
    values = [record.get(DB_TO_CN_COLUMNS[column], "") for column in TRADE_RECORD_DB_COLUMNS]
    placeholders = ", ".join(["%s"] * len(TRADE_RECORD_DB_COLUMNS))
    updates = ", ".join(
        f"{column} = EXCLUDED.{column}"
        for column in TRADE_RECORD_DB_COLUMNS
        if column != "record_id"
    )

    with connect_postgres() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO trade_records ({', '.join(TRADE_RECORD_DB_COLUMNS)}) "
                f"VALUES ({placeholders}) "
                f"ON CONFLICT (record_id) DO UPDATE SET {updates}",
                values,
            )
        conn.commit()


def seed_postgres_from_csv(path: Path = TRADE_RECORD_FILE) -> pd.DataFrame:
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame(columns=TRADE_RECORD_COLUMNS)

    try:
        backup_df = pd.read_csv(path, dtype={"股票代码": str})
    except pd.errors.EmptyDataError:
        return pd.DataFrame(columns=TRADE_RECORD_COLUMNS)

    backup_df = normalize_trade_record_frame(backup_df)
    for record in backup_df.to_dict("records"):
        upsert_trade_record_to_postgres(record)
    return load_trade_records_from_postgres()


def append_trade_record_to_persistent_store(record: dict) -> pd.DataFrame:
    if postgres_enabled():
        upsert_trade_record_to_postgres(record)
        return load_trade_records_from_postgres()

    return append_trade_record_to_sqlite(record)


def calculate_net_profit(
    buy_price: float,
    sell_price: float,
    quantity: int,
    buy_commission: float = 0.0,
    sell_commission: float = 0.0,
    sell_stamp_tax: float = 0.0,
) -> tuple[float, float]:
    if buy_price <= 0 or sell_price <= 0 or quantity <= 0:
        return 0.0, 0.0

    profit = (sell_price - buy_price) * quantity - buy_commission - sell_commission - sell_stamp_tax
    profit_rate = profit / (buy_price * quantity) * 100

    return round(profit, 2), round(profit_rate, 2)


def build_trade_record(
    *,
    stock_code: Any,
    stock_name: str,
    trade_date,
    trade_type: str,
    direction: str,
    buy_price: Any,
    sell_price: Any = 0,
    quantity: Any = 0,
    strategy_source: str = "手动记录",
    followed_plan: str = "未记录",
    note: str = "",
    recorded_at: datetime | None = None,
    record_id: str | None = None,
) -> dict:
    code = normalize_optional_code(stock_code)
    name = str(stock_name).strip()
    buy = safe_float(buy_price)
    sell = safe_float(sell_price)
    shares = int(safe_float(quantity))
    trade_type_text = str(trade_type).strip()
    direction_text = str(direction).strip()
    now = recorded_at or datetime.now()

    if not name:
        raise ValueError("股票名称不能为空")

    if trade_type_text not in ALLOWED_TRADE_TYPES:
        raise ValueError("交易类型只能是日内T、隔日T、短周期T或长周期T")

    if direction_text not in ALLOWED_DIRECTIONS:
        raise ValueError("方向只能是买入、卖出或买入并卖出")

    if buy <= 0:
        raise ValueError("买入价格/成本价必须大于 0")

    if direction_text in ["卖出", "买入并卖出"] and sell <= 0:
        raise ValueError("卖出或买入并卖出时，卖出价格必须大于 0")

    if shares <= 0:
        raise ValueError("数量必须大于 0")

    buy_commission = calculate_commission(buy * shares)
    sell_commission = calculate_commission(sell * shares) if sell > 0 else 0.0
    sell_stamp_tax = calculate_sell_stamp_tax(sell * shares) if sell > 0 else 0.0
    total_commission = round(buy_commission + sell_commission + sell_stamp_tax, 2)

    profit = ""
    profit_rate = ""
    closed_status = "未闭环"

    if sell > 0:
        profit, profit_rate = calculate_net_profit(
            buy_price=buy,
            sell_price=sell,
            quantity=shares,
            buy_commission=buy_commission,
            sell_commission=sell_commission,
            sell_stamp_tax=sell_stamp_tax,
        )
        closed_status = "已闭环"

    if hasattr(trade_date, "strftime"):
        trade_date_text = trade_date.strftime("%Y-%m-%d")
    else:
        trade_date_text = str(trade_date).strip()

    record_code_part = code or "NO_CODE"
    next_record_id = str(record_id).strip() if record_id else f"{now.strftime('%Y%m%d%H%M%S')}_{record_code_part}_{trade_type_text}_{direction_text}"

    return {
        "记录ID": next_record_id,
        "记录时间": now.strftime("%Y-%m-%d %H:%M:%S"),
        "交易日期": trade_date_text,
        "交易类型": trade_type_text,
        "股票代码": code,
        "股票名称": name,
        "方向": direction_text,
        "买入价格": round(buy, 3),
        "卖出价格": round(sell, 3) if sell > 0 else "",
        "数量": shares,
        "买入手续费": buy_commission,
        "卖出手续费": sell_commission if sell > 0 else "",
        "卖出印花税": sell_stamp_tax if sell > 0 else "",
        "手续费合计": total_commission,
        "到手利润": profit,
        "收益率": profit_rate,
        "闭环状态": closed_status,
        "策略来源": str(strategy_source).strip(),
        "是否按计划执行": str(followed_plan).strip(),
        "备注": str(note).strip(),
    }


def load_trade_records(path: Path = TRADE_RECORD_FILE) -> pd.DataFrame:
    if default_sqlite_enabled(path):
        if postgres_enabled():
            postgres_df = load_trade_records_from_postgres()
            if postgres_df.empty:
                postgres_df = seed_postgres_from_csv(path)
            return postgres_df

        sqlite_df = load_trade_records_from_sqlite()

        if not sqlite_df.empty:
            return sqlite_df

    if not path.exists():
        return pd.DataFrame(columns=TRADE_RECORD_COLUMNS)

    df = pd.read_csv(path, dtype={"股票代码": str})

    for col in TRADE_RECORD_COLUMNS:
        if col not in df.columns:
            df[col] = ""

    df["股票代码"] = df["股票代码"].apply(normalize_optional_code)

    return df[TRADE_RECORD_COLUMNS].copy()


def append_trade_record(record: dict, path: Path = TRADE_RECORD_FILE) -> pd.DataFrame:
    if default_sqlite_enabled(path):
        next_df = append_trade_record_to_persistent_store(record)
        write_trade_records_backup(next_df, path)
        return next_df

    path.parent.mkdir(parents=True, exist_ok=True)

    existing = load_trade_records(path)
    record_df = pd.DataFrame([record])

    if existing.empty:
        next_df = record_df.copy()
    else:
        next_df = pd.concat([existing, record_df], ignore_index=True)

    next_df = next_df[TRADE_RECORD_COLUMNS]
    next_df.to_csv(path, index=False, encoding="utf-8-sig")

    return next_df


def update_trade_record(record: dict, path: Path = TRADE_RECORD_FILE) -> pd.DataFrame:
    record_id = str(record.get("记录ID", "")).strip()
    if not record_id:
        raise ValueError("记录ID不能为空")

    if default_sqlite_enabled(path):
        next_df = append_trade_record_to_persistent_store(record)
        write_trade_records_backup(next_df, path)
        return next_df

    path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_trade_records(path)
    record_df = pd.DataFrame([record])

    if existing.empty:
        next_df = record_df.copy()
    else:
        next_df = existing[existing["记录ID"].astype(str) != record_id].copy()
        next_df = pd.concat([next_df, record_df], ignore_index=True)

    next_df = next_df[TRADE_RECORD_COLUMNS]
    next_df.to_csv(path, index=False, encoding="utf-8-sig")

    return next_df
