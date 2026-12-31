"""SQLite 知识库：持久存储行情、历史分红、冻结预测、核验结果与日报。"""
import sqlite3
from contextlib import contextmanager
from pathlib import Path
import pandas as pd

from config import DATA_DIR, SQLITE_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_quotes (
    trade_date TEXT NOT NULL,
    market TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    price REAL,
    pct_chg REAL,
    amount REAL,
    turnover REAL,
    vol_ratio REAL,
    amplitude REAL,
    total_mv REAL,
    industry TEXT,
    source TEXT,
    fetched_at TEXT,
    PRIMARY KEY (trade_date, market, code)
);
CREATE INDEX IF NOT EXISTS idx_quotes_date_market ON daily_quotes(trade_date, market);

CREATE TABLE IF NOT EXISTS dividends (
    market TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT,
    report_period TEXT,
    ann_date TEXT,
    ex_date TEXT,
    cash_per10 REAL,
    stock_div_per10 REAL,
    cash_text TEXT,
    progress TEXT,
    div_year INTEGER,
    source TEXT,
    updated_at TEXT,
    PRIMARY KEY (market, code, report_period, ex_date)
);
CREATE INDEX IF NOT EXISTS idx_div_exdate ON dividends(ex_date);
CREATE INDEX IF NOT EXISTS idx_div_code ON dividends(market, code);

CREATE TABLE IF NOT EXISTS predictions (
    pred_id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_date TEXT NOT NULL,
    market TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT,
    target_year INTEGER NOT NULL,
    predicted_ex_date TEXT NOT NULL,
    basis TEXT,
    history_dates TEXT,
    confidence TEXT,
    hist_std_days REAL,
    status TEXT NOT NULL DEFAULT 'pending',
    evaluated_date TEXT,
    actual_ex_date TEXT,
    delta_days INTEGER,
    result TEXT,
    UNIQUE(market, code, target_year)
);
CREATE INDEX IF NOT EXISTS idx_pred_status ON predictions(status, predicted_ex_date);

CREATE TABLE IF NOT EXISTS daily_summary (
    trade_date TEXT NOT NULL,
    market TEXT NOT NULL,
    total_count INTEGER,
    up_count INTEGER,
    down_count INTEGER,
    flat_count INTEGER,
    limit_up_count INTEGER,
    limit_down_count INTEGER,
    total_amount REAL,
    mean_pct REAL,
    median_pct REAL,
    top_industry TEXT,
    payload_json TEXT,
    source TEXT,
    PRIMARY KEY (trade_date, market)
);

CREATE TABLE IF NOT EXISTS top_movers (
    trade_date TEXT NOT NULL,
    market TEXT NOT NULL,
    rank INTEGER NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    pct_chg REAL,
    price REAL,
    amount REAL,
    reason_cat TEXT,
    reason TEXT,
    evidence TEXT,
    confidence TEXT,
    source TEXT,
    PRIMARY KEY (trade_date, market, rank)
);
CREATE INDEX IF NOT EXISTS idx_top_date ON top_movers(trade_date, market);

CREATE TABLE IF NOT EXISTS bid_results (
    trade_date TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT,
    title TEXT,
    bid_type TEXT,
    amount_text TEXT,
    industry TEXT,
    pct_chg REAL,
    url TEXT,
    source TEXT,
    PRIMARY KEY (trade_date, code, title)
);

CREATE TABLE IF NOT EXISTS policy_impacts (
    trade_date TEXT NOT NULL,
    policy TEXT NOT NULL,
    law TEXT,
    authority TEXT,
    direction TEXT,
    industries TEXT,
    impact TEXT,
    sector_reaction TEXT,
    stock_reaction TEXT,
    excerpt TEXT,
    source TEXT,
    PRIMARY KEY (trade_date, policy, law)
);

CREATE TABLE IF NOT EXISTS run_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_date TEXT,
    started_at TEXT,
    finished_at TEXT,
    status TEXT,
    message TEXT
);
"""


def _migrate(con: sqlite3.Connection):
    """兼容旧库：补齐后加字段。"""
    cols = {r[1] for r in con.execute("PRAGMA table_info(policy_impacts)")}
    if cols and "impact" not in cols:
        con.execute("ALTER TABLE policy_impacts ADD COLUMN impact TEXT")


def open_connection() -> sqlite3.Connection:
    """打开并返回已建表的连接（由调用方负责 commit/close）。"""
    con = sqlite3.connect(str(SQLITE_PATH), timeout=60)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    _migrate(con)
    return con


@contextmanager
def connect():
    con = sqlite3.connect(str(SQLITE_PATH), timeout=60)
    con.row_factory = sqlite3.Row
    try:
        con.executescript(SCHEMA)
        _migrate(con)
        yield con
        con.commit()
    finally:
        con.close()


def upsert_df(con: sqlite3.Connection, table: str, df: pd.DataFrame, columns: list[str], keys: list[str]):
    """批量 UPSERT，按主键去重。"""
    if df is None or df.empty:
        return 0
    df = df.reindex(columns=columns).where(pd.notna(df.reindex(columns=columns)), None)
    records = df.to_dict(orient="records")
    col_sql = ", ".join(columns)
    placeholders = ", ".join(["?"] * len(columns))
    update_cols = [c for c in columns if c not in keys]
    set_sql = ", ".join([f"{c}=excluded.{c}" for c in update_cols]) if update_cols else f"{keys[0]}={keys[0]}"
    sql = f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders}) ON CONFLICT({', '.join(keys)}) DO UPDATE SET {set_sql}"
    con.executemany(sql, [tuple(r.get(c) for c in columns) for r in records])
    return len(records)


def read_df(con: sqlite3.Connection, sql: str, params: tuple = ()) -> pd.DataFrame:
    return pd.read_sql_query(sql, con, params=params)


_DEDUPE_KEYS = {
    "dividends.csv": ["market", "code", "report_period", "progress"],
    "predictions.csv": ["market", "code", "target_year"],
    "daily_summary.csv": ["trade_date", "market"],
    "top_movers.csv": ["trade_date", "market", "rank"],
    "bid_results.csv": ["trade_date", "code", "title"],
    "policy_impacts.csv": ["trade_date", "policy", "law"],
}


def dedupe_state_df(filename: str, df: pd.DataFrame) -> pd.DataFrame:
    """按业务键去重（保留最新 updated_at 的一行），避免多次运行累积重复状态。"""
    keys = [k for k in _DEDUPE_KEYS.get(filename, []) if k in df.columns]
    if not keys or df.empty:
        return df
    if "updated_at" in df.columns:
        df = df.sort_values("updated_at", kind="stable")
    return df.drop_duplicates(subset=keys, keep="last")


def export_state_csvs(con: sqlite3.Connection):
    """导出可随 GitHub 仓库持久化的知识库状态（CSV）；导出前按业务键去重。"""
    exports = {
        "dividends.csv": "SELECT market, code, name, report_period, ann_date, ex_date, cash_per10, stock_div_per10, cash_text, progress, div_year, source, updated_at FROM dividends ORDER BY ex_date DESC",
        "predictions.csv": "SELECT * FROM predictions ORDER BY created_date DESC, pred_id",
        "daily_summary.csv": "SELECT * FROM daily_summary ORDER BY trade_date DESC, market",
        "top_movers.csv": "SELECT * FROM top_movers ORDER BY trade_date DESC, market, rank",
        "bid_results.csv": "SELECT * FROM bid_results ORDER BY trade_date DESC, code",
        "policy_impacts.csv": "SELECT trade_date, policy, law, authority, direction, industries, impact, sector_reaction, stock_reaction, excerpt, source FROM policy_impacts ORDER BY trade_date DESC, policy",
    }
    for filename, sql in exports.items():
        df = dedupe_state_df(filename, read_df(con, sql))
        df.to_csv(DATA_DIR / filename, index=False, encoding="utf-8")


def load_state_csvs(con: sqlite3.Connection):
    """从仓库 CSV 恢复知识库状态（用于 GitHub Actions 无本地 SQLite 场景）。"""
    loads = {
        "dividends.csv": ("dividends", ["market", "code", "name", "report_period", "ann_date", "ex_date",
                                        "cash_per10", "stock_div_per10", "cash_text", "progress",
                                        "div_year", "source", "updated_at"],
                          ["market", "code", "report_period", "ex_date"]),
        "predictions.csv": ("predictions", ["pred_id", "created_date", "market", "code", "name", "target_year",
                                            "predicted_ex_date", "basis", "history_dates", "confidence",
                                            "hist_std_days", "status", "evaluated_date", "actual_ex_date",
                                            "delta_days", "result"], ["market", "code", "target_year"]),
        "daily_summary.csv": ("daily_summary", ["trade_date", "market", "total_count", "up_count", "down_count",
                                                "flat_count", "limit_up_count", "limit_down_count",
                                                "total_amount", "mean_pct", "median_pct", "top_industry",
                                                "payload_json", "source"], ["trade_date", "market"]),
        "top_movers.csv": ("top_movers", ["trade_date", "market", "rank", "code", "name", "pct_chg",
                                          "price", "amount", "reason_cat", "reason", "evidence",
                                          "confidence", "source"], ["trade_date", "market", "rank"]),
        "bid_results.csv": ("bid_results", ["trade_date", "code", "name", "title", "bid_type",
                                            "amount_text", "industry", "pct_chg", "url", "source"],
                            ["trade_date", "code", "title"]),
        "policy_impacts.csv": ("policy_impacts", ["trade_date", "policy", "law", "authority", "direction",
                                                  "industries", "impact", "sector_reaction", "stock_reaction",
                                                  "excerpt", "source"], ["trade_date", "policy", "law"]),
    }
    for filename, (table, cols, keys) in loads.items():
        path = DATA_DIR / filename
        if not path.exists():
            continue
        try:
            df = pd.read_csv(path, dtype=str)
            df = df.reindex(columns=cols)
            df = dedupe_state_df(filename, df)
            if table == "predictions":
                df["pred_id"] = pd.to_numeric(df["pred_id"], errors="coerce")
            con.execute(f"DELETE FROM {table}")
            upsert_df(con, table, df, cols, keys)
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] 恢复 {filename} 失败: {exc}")
