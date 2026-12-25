#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人工盯盘 / 动作 / 提醒的 SQLite 存储

按第二轮评审 R33：monitor_items / monitor_events / monitor_action_plans /
monitor_action_legs / monitor_alerts 统一放入 SQLite，用唯一约束保证幂等；
paper_positions / paper_fills 为 Paper 适配器的模拟台账，与真实账户完全隔离。

部署约束：当前后端为单进程，本模块用进程级锁保证单写入者；多 worker 部署前
需改为数据库租约/调度 leader（见设计文档 12.10）。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from core.settings import settings

_LOCK = threading.RLock()
_DB_NAME = "monitors.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS monitor_items (
    id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    contract TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    timeframe TEXT NOT NULL DEFAULT 'auto',
    resolved_timeframe TEXT NOT NULL DEFAULT 'daily',
    entry_price REAL,
    lots INTEGER NOT NULL DEFAULT 0,
    action_mode TEXT NOT NULL DEFAULT 'notify',
    reverse_mode TEXT NOT NULL DEFAULT 'inherit',
    status TEXT NOT NULL DEFAULT 'watching',
    counter_system INTEGER NOT NULL DEFAULT 0,
    hypothesis TEXT NOT NULL DEFAULT '{}',
    last_proof TEXT NOT NULL DEFAULT '',
    proof_params_snapshot TEXT NOT NULL DEFAULT '{}',
    rule_version TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL DEFAULT 'local',
    updated_by TEXT NOT NULL DEFAULT 'local',
    arming_status TEXT NOT NULL DEFAULT 'pending_first_bar',
    data_status TEXT NOT NULL DEFAULT 'pending',
    last_successful_fetch_at TEXT NOT NULL DEFAULT '',
    last_closed_daily_bar_time TEXT NOT NULL DEFAULT '',
    last_closed_hourly_bar_time TEXT NOT NULL DEFAULT '',
    last_eval_error_code TEXT NOT NULL DEFAULT '',
    last_eval_error_message TEXT NOT NULL DEFAULT '',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    contract_mismatch INTEGER NOT NULL DEFAULT 0,
    last_eval_at TEXT NOT NULL DEFAULT '',
    last_bar_time TEXT NOT NULL DEFAULT '',
    last_alert_key TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_monitor_items_symbol ON monitor_items(symbol);
CREATE INDEX IF NOT EXISTS idx_monitor_items_status ON monitor_items(status);

CREATE TABLE IF NOT EXISTS monitor_item_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    snapshot TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS monitor_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_monitor_events_item ON monitor_events(item_id, id);

CREATE TABLE IF NOT EXISTS monitor_action_plans (
    plan_id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    contract TEXT NOT NULL DEFAULT '',
    falsified_at TEXT NOT NULL,
    rule_version TEXT NOT NULL DEFAULT '',
    adapter TEXT NOT NULL DEFAULT 'signal',
    mode TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_monitor_plan_item ON monitor_action_plans(item_id);

CREATE TABLE IF NOT EXISTS monitor_action_legs (
    leg_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    leg_type TEXT NOT NULL,
    status TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL DEFAULT '',
    lots INTEGER NOT NULL DEFAULT 0,
    price REAL,
    adapter TEXT NOT NULL DEFAULT '',
    intent TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_monitor_leg_plan ON monitor_action_legs(plan_id);

CREATE TABLE IF NOT EXISTS monitor_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL DEFAULT '',
    timeframe TEXT NOT NULL DEFAULT '',
    level TEXT NOT NULL DEFAULT 'falsified',
    action_code TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    alert_key TEXT NOT NULL UNIQUE,
    delivery_status TEXT NOT NULL DEFAULT 'pending',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT NOT NULL DEFAULT '',
    delivered_at TEXT NOT NULL DEFAULT '',
    email_status TEXT NOT NULL DEFAULT 'pending',
    read_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_monitor_alerts_unread ON monitor_alerts(read_at, id);

CREATE TABLE IF NOT EXISTS paper_positions (
    symbol TEXT NOT NULL,
    contract TEXT NOT NULL,
    direction TEXT NOT NULL,
    lots INTEGER NOT NULL DEFAULT 0,
    avg_price REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (symbol, contract, direction)
);

CREATE TABLE IF NOT EXISTS paper_fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id TEXT NOT NULL DEFAULT '',
    leg_id TEXT NOT NULL DEFAULT '',
    item_id TEXT NOT NULL DEFAULT '',
    symbol TEXT NOT NULL,
    contract TEXT NOT NULL,
    side TEXT NOT NULL,
    direction TEXT NOT NULL,
    lots INTEGER NOT NULL,
    price REAL NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _backend_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def position_root() -> Path:
    root = Path(settings.DATA_ROOT_DIR)
    if not root.is_absolute():
        root = _backend_dir() / root
    return root / "position"


def db_path() -> Path:
    return position_root() / "output" / _DB_NAME


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def init_db() -> Path:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        conn = sqlite3.connect(str(path), timeout=15)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            conn.commit()
        finally:
            conn.close()
    return path


@contextmanager
def db(commit: bool = True) -> Iterator[sqlite3.Connection]:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        conn = sqlite3.connect(str(path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000")
            yield conn
            if commit:
                conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def log_event(item_id: str, event_type: str, detail: str = "", conn: sqlite3.Connection | None = None) -> None:
    """记录审计事件（可复用外部事务连接）。"""
    created = now_str()
    if conn is not None:
        conn.execute(
            "INSERT INTO monitor_events (item_id, event_type, detail, created_at) VALUES (?,?,?,?)",
            (item_id, event_type, str(detail or "")[:2000], created),
        )
        return
    with db() as own:
        own.execute(
            "INSERT INTO monitor_events (item_id, event_type, detail, created_at) VALUES (?,?,?,?)",
            (item_id, event_type, str(detail or "")[:2000], created),
        )


def list_events(item_id: str, limit: int = 30) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM monitor_events WHERE item_id=? ORDER BY id DESC LIMIT ?",
            (item_id, int(limit)),
        ).fetchall()
    return [row_to_dict(row) for row in rows]
