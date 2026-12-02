# -*- coding: utf-8 -*-
"""SQLite for 冷链跨段中转台."""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

# 路径在调用时按环境变量解析：测试用 monkeypatch 改 COLDSPAN_DATA 后，
# ensure_db/connect 必须落到临时库，而不是模块导入时写死的 /data。
def data_dir() -> Path:
    return Path(os.environ.get("COLDSPAN_DATA", "/data"))


def db_path() -> Path:
    return data_dir() / "coldspan.sqlite3"


# 向后兼容的模块级常量（导入时刻的快照）；新代码一律用 db_path()。
DATA_DIR = data_dir()
DB_PATH = DATA_DIR / "coldspan.sqlite3"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS lane_zone (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane_code TEXT NOT NULL UNIQUE,
    zone_name TEXT NOT NULL,
    temp_set_c REAL NOT NULL,
    status TEXT NOT NULL DEFAULT '停用',
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS intake_lot (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_no TEXT NOT NULL UNIQUE,
    box_code TEXT NOT NULL,
    lane_code TEXT NOT NULL,
    product_sku TEXT NOT NULL,
    qty INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT '影收',
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS logger_bind (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    box_code TEXT NOT NULL,
    logger_no TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '有效',
    bound_at TEXT NOT NULL,
    unbound_at TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS excursion (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    box_code TEXT NOT NULL,
    peak_c REAL NOT NULL,
    threshold_c REAL NOT NULL,
    status TEXT NOT NULL DEFAULT '未关',
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hold_box (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    box_code TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '扣留中',
    placed_at TEXT NOT NULL,
    released_at TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS release_cert (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cert_no TEXT NOT NULL UNIQUE,
    box_code TEXT NOT NULL,
    cert_kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '草案',
    issued_at TEXT,
    void_reason TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS route_seal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seal_no TEXT NOT NULL UNIQUE,
    box_code TEXT NOT NULL,
    route_seg TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '完好',
    sealed_at TEXT NOT NULL,
    broken_at TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handoff_survey (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    survey_no TEXT NOT NULL UNIQUE,
    box_code TEXT NOT NULL,
    kit_light TEXT NOT NULL DEFAULT '未齐',
    status TEXT NOT NULL DEFAULT '待贯验',
    concluded_at TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- f02 工程形态·冷链快照表：已绑箱键捺入此表（与 logger_bind 写同事务）。
-- 正式放行门以绑仪真相为准，快照键是绑箱事实的捺印副本，供影子对账。
CREATE TABLE IF NOT EXISTS cold_chain_snapshot (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    box_code TEXT NOT NULL,
    logger_no TEXT NOT NULL,
    bind_id INTEGER,
    bind_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT '有效',
    stamped_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- f02 工程形态·中转旁路账册：未绑偷签/争用拒回的痕迹收进此轨，
-- 带旁路指纹与柜台签；它不是证册，绝不并入 release_cert 读集合。
CREATE TABLE IF NOT EXISTS bypass_issue_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_no TEXT NOT NULL UNIQUE,
    box_code TEXT NOT NULL,
    attempt_cert_no TEXT,
    cert_kind TEXT,
    track TEXT NOT NULL DEFAULT 'bypass',
    fingerprint TEXT NOT NULL,
    reject_reason TEXT NOT NULL,
    counter_sign TEXT,
    outcome TEXT NOT NULL DEFAULT '拒签留痕',
    actor TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cold_snapshot_box ON cold_chain_snapshot(box_code);
CREATE INDEX IF NOT EXISTS idx_bypass_ledger_box ON bypass_issue_ledger(box_code);
CREATE INDEX IF NOT EXISTS idx_release_cert_box_status ON release_cert(box_code, status);

CREATE TABLE IF NOT EXISTS audit_trail (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity TEXT NOT NULL,
    entity_id INTEGER,
    action TEXT NOT NULL,
    detail TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

BUSINESS_TABLES = (
    "lane_zone",
    "intake_lot",
    "logger_bind",
    "excursion",
    "hold_box",
    "release_cert",
    "route_seal",
    "handoff_survey",
)

# f02 新增的双轨表不进 BUSINESS_TABLES：该元组是 seed 必须填满的核心八表；
# cold_chain_snapshot 随绑箱同事务写入，bypass_issue_ledger 只收真实拒签痕。
EXTRA_TRACK_TABLES = ("cold_chain_snapshot", "bypass_issue_ledger")

# health 计数同时提供 linkage.lab_overview 惯用的短键别名，
# 兼容 tests/test_main_chain.py 里 health["counts"]["intake"] 的读法。
COUNT_KEY_ALIASES = {
    "lane_zone": "lanes",
    "intake_lot": "intake",
    "logger_bind": "loggers",
    "excursion": "excursions",
    "hold_box": "holds",
    "release_cert": "releases",
    "route_seal": "seals",
    "handoff_survey": "surveys",
}

_ENSURE_LOCK = threading.Lock()
_ENSURED_PATHS: set[str] = set()


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_db() -> None:
    path = db_path()
    key = str(path)
    # 同一进程内每个库只跑一次 DDL：connect() 是高频入口，不能每次都
    # executescript 全量建表（逐条 DDL 自动提交在慢盘上会放大成秒级）。
    if key in _ENSURED_PATHS:
        return
    with _ENSURE_LOCK:
        if key in _ENSURED_PATHS:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path, timeout=15.0) as conn:
            # 整段 DDL 包在一个事务里，只做一次提交/fsync。
            conn.executescript("BEGIN;\n" + SCHEMA_SQL + "\nCOMMIT;\n")
            conn.commit()
        _ENSURED_PATHS.add(key)


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    ensure_db()
    conn = sqlite3.connect(db_path(), timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def audit(entity: str, entity_id: int | None, action: str, detail: str, actor: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO audit_trail(entity, entity_id, action, detail, actor, created_at) VALUES (?,?,?,?,?,?)",
            (entity, entity_id, action, detail, actor, now_iso()),
        )
        conn.commit()


def count_table(table: str) -> int:
    if table not in BUSINESS_TABLES and table != "audit_trail":
        raise ValueError(f"拒绝查询未知表 {table}")
    with connect() as conn:
        return int(conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"])


def recent_audit(limit: int = 30) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_trail ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def table_status_histogram(table: str) -> dict[str, int]:
    if table not in BUSINESS_TABLES:
        raise ValueError(f"拒绝统计未知表 {table}")
    with connect() as conn:
        rows = conn.execute(f"SELECT status, COUNT(*) AS c FROM {table} GROUP BY status").fetchall()
    return {str(r["status"]): int(r["c"]) for r in rows}


def fetch_by_box(table: str, box_code: str, limit: int = 20) -> list[dict[str, Any]]:
    if table not in BUSINESS_TABLES:
        raise ValueError(f"拒绝按箱查询未知表 {table}")
    # lane_zone 无 box_code
    if table == "lane_zone":
        return []
    with connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM {table} WHERE box_code=? ORDER BY id DESC LIMIT ?",
            (box_code, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def health_snapshot() -> dict[str, Any]:
    counts: dict[str, int] = {t: count_table(t) for t in BUSINESS_TABLES}
    for table, short in COUNT_KEY_ALIASES.items():
        counts.setdefault(short, counts.get(table, 0))
    return {
        "db_path": str(db_path()),
        "counts": counts,
        "audit": count_table("audit_trail"),
        "generated_at": now_iso(),
    }
