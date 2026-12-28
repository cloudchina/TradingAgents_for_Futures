"""记忆库服务 - SQLite 持久化层（阶段1骨架）。

设计要点（与 memory-system-plan.md 第四章阶段 1 对齐）：
- SQLite 标准库实现，零新增依赖
- WAL 模式 + busy_timeout=5000 + 每线程独立连接（contextmanager 按需开连接）
- 部分唯一索引 idx_episodes_canonical 兜底"同 symbol+date 只有一个 canonical"
- schema_version 表 + migrate() 按版本号增量 apply，避免后期手工改表

字段命名与 models/memory.py 对应；判据字段（direction/confidence）与展示字段
（direction_view/confidence_level）的拆分见【三评】映射约定。
"""
from __future__ import annotations

import json
import hashlib
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from loguru import logger

from core.settings import get_memory_dir, get_memory_path
from models.memory import (
    Episode,
    EpisodeStatus,
    Semantic,
    RelationMetric,
    MemoryInjection,
    ConsolidationRun,
    DIRECTION_TO_VIEW,
    confidence_to_level,
)


# ─────────────────────────────────────────────────────────────
# 常量（plan 文档对应常量集中）
# ─────────────────────────────────────────────────────────────

CURRENT_SCHEMA_VERSION = 2

# 二.1 STM 回看窗口（horizon 是预测步长，不可混用）
STM_WINDOW = 10
FORECAST_HORIZONS = (5, 10)

# 二.4 LTM 候选集上限：先取最近 N 条再打分，避免全表扫描
LTM_CANDIDATE_LIMIT = 200

# 二.4 reliability 三层 fallback 最小样本数
RELIABILITY_MIN_N = 5

# 二.4 token 预算上限（保守上界，1 中文字 ≈ 1~1.5 token）
TOKEN_BUDGET = {"stm": 800, "ltm": 600, "relation": 400}

# 二.2.B 语义记忆降级判据
SEMANTIC_DOWNGRADE_MIN_INVOKED = 5
SEMANTIC_DOWNGRADE_FAIL_RATIO = 0.5

# 二.2.B 语义记忆准入门槛
SEMANTIC_MIN_EVIDENCE = 3
SEMANTIC_MIN_CONFIDENCE = 0.5

# 二.3 关联图谱最小样本门槛
MIN_SAMPLE_60D = 60
MIN_SAMPLE_120D = 150
MIN_CORR_FOR_LEAD = 0.3  # |corr| 阈值

# 阶段3 record_insight 频次限制
RECORD_INSIGHT_MAX_PER_RUN = 2


# ─────────────────────────────────────────────────────────────
# schema 定义（按 schema_version 增量 apply）
# ─────────────────────────────────────────────────────────────

SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS memory_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    source_event_id INTEGER NOT NULL,
    item_id TEXT NOT NULL DEFAULT '',
    symbol TEXT NOT NULL DEFAULT '',
    contract TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL,
    event_at TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    imported_at TEXT NOT NULL,
    UNIQUE(source, source_event_id)
);
CREATE INDEX IF NOT EXISTS idx_memory_events_symbol_time
    ON memory_events(symbol, event_at DESC);
CREATE TABLE IF NOT EXISTS memory_event_cursors (
    source TEXT PRIMARY KEY,
    last_event_id INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    analysis_date TEXT NOT NULL,
    run_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    direction TEXT,                  -- long|short|neutral 判据
    direction_view TEXT,             -- 看多|看空|中性 展示
    confidence REAL,                 -- 0.0~1.0 数值 判据
    confidence_level TEXT,           -- 高|中|低 展示
    ref_price REAL,                  -- 仅展示，回填禁用
    contract TEXT,                   -- 审计字段，不参与校准判据
    summary TEXT DEFAULT '',
    key_evidence TEXT,               -- JSON array
    decision TEXT,                    -- JSON object
    horizon INTEGER DEFAULT 10,
    status TEXT DEFAULT 'pending',   -- pending|resolved|unverifiable|parse_failed
    outcome TEXT,                     -- JSON 或 NULL（见 EpisodeStatus 注释）
    is_canonical INTEGER DEFAULT 0,
    invoked_count INTEGER DEFAULT 0,
    failed_invocations INTEGER DEFAULT 0,
    injected_tokens INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_episodes_sym_date
    ON episodes(symbol, analysis_date DESC);

-- 【二评】部分唯一索引：同一 symbol+date 只能有一条 is_canonical=1
-- SQLite 支持部分索引，无此索引时"并发写只有一个 canonical"只能靠应用层事务
CREATE UNIQUE INDEX IF NOT EXISTS idx_episodes_canonical
    ON episodes(symbol, analysis_date) WHERE is_canonical = 1;

CREATE TABLE IF NOT EXISTS semantics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    claim TEXT NOT NULL,
    category TEXT,
    evidence_count INTEGER DEFAULT 0,
    confidence REAL DEFAULT 0.0,
    stat_confidence REAL DEFAULT 0.0,
    llm_confidence REAL DEFAULT 0.0,
    first_seen TEXT,
    last_seen TEXT,
    sources TEXT,                    -- JSON array of episode_id
    status TEXT DEFAULT 'draft',     -- draft|active|archived
    invoked_count INTEGER DEFAULT 0,
    failed_invocations INTEGER DEFAULT 0,
    auto_activated_at TEXT,
    reviewed_by TEXT
);

CREATE INDEX IF NOT EXISTS idx_semantics_sym_status
    ON semantics(symbol, status);

CREATE TABLE IF NOT EXISTS relation_metrics (
    pair_key TEXT NOT NULL,          -- "-".join(sorted([a,b]))
    a TEXT NOT NULL,
    b TEXT NOT NULL,
    window INTEGER NOT NULL,         -- 60 or 120
    corr REAL,
    lead_symbol TEXT,
    lag_days INTEGER,
    corr_source TEXT DEFAULT 'static_only',
    sample_size INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (pair_key, window)
);

CREATE INDEX IF NOT EXISTS idx_relation_pair
    ON relation_metrics(pair_key);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT,
    content TEXT,
    created_at TEXT,
    author TEXT
);

CREATE TABLE IF NOT EXISTS consolidation_runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    input_episode_ids TEXT,          -- JSON array
    last_episode_id INTEGER DEFAULT 0,
    output_semantic_ids TEXT,       -- JSON array
    model TEXT,
    token_usage INTEGER DEFAULT 0,
    status TEXT DEFAULT 'running',
    reviewer TEXT
);

-- 【三评 F】记忆注入埋点表
CREATE TABLE IF NOT EXISTS memory_injections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    injected_at TEXT NOT NULL,
    segment TEXT NOT NULL,           -- stm|ltm|relation
    episode_ids TEXT,                -- JSON array
    semantic_ids TEXT,                -- JSON array
    token_count INTEGER DEFAULT 0,
    char_count INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_injections_run
    ON memory_injections(run_id, symbol);

CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);
"""


# ─────────────────────────────────────────────────────────────
# MemoryService
# ─────────────────────────────────────────────────────────────

class MemoryService:
    """记忆库单例服务。

    线程模型：sqlite3 默认 check_same_thread=True，分析 daemon 线程与 API
    线程不能共用全局连接；通过 `_thread_local` 每线程独立连接。
    """

    def __init__(self, db_path: Optional[Path] = None):
        self._db_path = db_path
        self._thread_local = threading.local()
        self._init_lock = threading.Lock()
        # 自动初始化（仅当 db_path 已确定时；测试场景可延后 init）
        if self._db_path is not None:
            self._ensure_dir_and_migrate()

    # ─── 路径与初始化 ───

    def _resolve_db_path(self) -> Path:
        if self._db_path is not None:
            return Path(self._db_path)
        return get_memory_path("memory.db")

    def _ensure_dir_and_migrate(self) -> None:
        path = self._resolve_db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            self._apply_pragmas(conn)
            self._migrate(conn)

    def _apply_pragmas(self, conn: sqlite3.Connection) -> None:
        """【二评】WAL + busy_timeout + 每线程独立连接"""
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """按 schema_version 增量 apply。"""
        # 创建 schema_version 表（首次）
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version ("
            " version INTEGER PRIMARY KEY,"
            " applied_at TEXT NOT NULL"
            ")"
        )
        cur = conn.execute("SELECT MAX(version) FROM schema_version")
        current = cur.fetchone()[0]
        current = current or 0

        migrations = {
            1: SCHEMA_V1,
            2: SCHEMA_V2,
            # 后续版本在这里挂 ALTER/CREATE
        }
        for v in range(current + 1, CURRENT_SCHEMA_VERSION + 1):
            sql = migrations.get(v)
            if not sql:
                logger.warning(f"memory_service: schema v{v} 无迁移脚本，跳过")
                continue
            conn.executescript(sql)
            conn.execute(
                "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
                (v, datetime.now().isoformat()),
            )
            conn.commit()
            logger.info(f"memory_service: schema v{v} 已 apply")

    @contextmanager
    def _connect(self):
        """每线程独立连接；用完关闭，避免跨线程使用。

        sqlite3 Connection 默认 check_same_thread=True，跨线程会抛
        ProgrammingError；这里每次 context 都开新连接是最简单可靠的方案。
        """
        path = self._resolve_db_path()
        conn = sqlite3.connect(path, check_same_thread=True)
        try:
            self._apply_pragmas(conn)
            conn.row_factory = sqlite3.Row
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ─── 初始化入口（main.py lifespan 调用） ───

    def init_if_needed(self) -> None:
        """main.py 启动时调用；保证目录与 schema 就绪。"""
        self._ensure_dir_and_migrate()

    # ─── Episode 读写 ───

    def write_episode(self, ep: Episode) -> int:
        """写入一条 episode。

        幂等策略：同一 symbol+date 的旧 canonical 自动降为 0（不删除）；
        部分唯一索引 idx_episodes_canonical 兜底并发场景。

        返回 episode.id。
        """
        with self._connect() as conn:
            # 同 symbol+date 的旧 canonical 降级（不删除，保留对比数据）
            conn.execute(
                "UPDATE episodes SET is_canonical=0 "
                "WHERE symbol=? AND analysis_date=? AND is_canonical=1",
                (ep.symbol, ep.analysis_date),
            )
            cur = conn.execute(
                """
                INSERT INTO episodes (
                    symbol, analysis_date, run_id, created_at,
                    direction, direction_view, confidence, confidence_level,
                    ref_price, contract, summary, key_evidence, decision,
                    horizon, status, outcome, is_canonical,
                    invoked_count, failed_invocations, injected_tokens
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ep.symbol, ep.analysis_date, ep.run_id, ep.created_at,
                    ep.direction, ep.direction_view, ep.confidence, ep.confidence_level,
                    ep.ref_price, ep.contract, ep.summary,
                    json.dumps(ep.key_evidence, ensure_ascii=False),
                    json.dumps(ep.decision, ensure_ascii=False),
                    ep.horizon, ep.status,
                    json.dumps(ep.outcome, ensure_ascii=False) if ep.outcome else None,
                    1 if ep.is_canonical else 0,
                    ep.invoked_count, ep.failed_invocations, ep.injected_tokens,
                ),
            )
            return cur.lastrowid or 0

    def get_canonical_episode(self, symbol: str, analysis_date: str) -> Optional[Episode]:
        """取某 symbol+date 的 canonical episode（注入 prompt 用此）。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM episodes "
                "WHERE symbol=? AND analysis_date=? AND is_canonical=1 "
                "ORDER BY created_at DESC LIMIT 1",
                (symbol, analysis_date),
            ).fetchone()
            return self._row_to_episode(row) if row else None

    def get_recent_episodes(
        self,
        symbol: str,
        limit: int = STM_WINDOW,
        before_date: Optional[str] = None,
    ) -> List[Episode]:
        """STM/LTM 候选集：取近 N 条 canonical episode（不含 parse_failed/unverifiable）。

        【阶段3】before_date：只取早于该日期的 episode。注入发生在写库之前，
        同一天 force_refresh 重跑时若不加此过滤，会把本次之外的同日旧 run 也当成"历史结论"注入。
        """
        sql = (
            "SELECT * FROM episodes "
            "WHERE symbol=? AND is_canonical=1 "
            "  AND status IN ('pending', 'resolved') "
        )
        params: List[Any] = [symbol]
        if before_date:
            sql += "  AND analysis_date < ? "
            params.append(before_date)
        sql += "ORDER BY analysis_date DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_episode(r) for r in rows]

    def get_hit_rates(self, symbol: str, limit: int = 200) -> Dict[str, Any]:
        """【二.4 / 三评 D】reliability 三层 fallback 的数据源。

        返回 {"symbol_rate": float|None, "symbol_n": int,
              "global_rate": float|None, "global_n": int}
        - symbol_rate：该品种最近 limit 条 resolved canonical episode 的命中率，
          样本数 < RELIABILITY_MIN_N 时置 None（调用方回退到全局）
        - global_rate：全库 resolved canonical episode 命中率，样本不足同样置 None
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT symbol, outcome FROM episodes "
                "WHERE is_canonical=1 AND status='resolved' "
                "ORDER BY analysis_date DESC LIMIT ?",
                (limit * 5,),
            ).fetchall()

        sym_hit = sym_total = glob_hit = glob_total = 0
        for r in rows:
            hit = self._extract_hit(r["outcome"])
            if hit is None:
                continue
            glob_total += 1
            glob_hit += 1 if hit else 0
            if r["symbol"] == symbol and sym_total < limit:
                sym_total += 1
                sym_hit += 1 if hit else 0

        return {
            "symbol_rate": (sym_hit / sym_total) if sym_total >= RELIABILITY_MIN_N else None,
            "symbol_n": sym_total,
            "global_rate": (glob_hit / glob_total) if glob_total >= RELIABILITY_MIN_N else None,
            "global_n": glob_total,
        }

    @staticmethod
    def _extract_hit(outcome_raw: Optional[str]) -> Optional[bool]:
        """从 outcome JSON 串取 hit；无 outcome 或字段缺失返回 None。"""
        if not outcome_raw:
            return None
        try:
            data = json.loads(outcome_raw)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        hit = data.get("hit")
        return bool(hit) if isinstance(hit, (bool, int)) else None

    def update_outcome(
        self, episode_id: int, outcome: Dict[str, Any], status: str
    ) -> None:
        """【三评 A】回填 outcome；status 必须为 resolved/unverifiable 之一。"""
        if status not in (EpisodeStatus.RESOLVED.value, EpisodeStatus.UNVERIFIABLE.value):
            raise ValueError(f"update_outcome 不接受 status={status}")
        with self._connect() as conn:
            conn.execute(
                "UPDATE episodes SET outcome=?, status=? WHERE id=?",
                (json.dumps(outcome, ensure_ascii=False), status, episode_id),
            )

    def list_pending_episodes(
        self, symbols: Optional[List[str]] = None, limit: int = 1000
    ) -> List[Episode]:
        """【阶段4】取所有待回填的 episode（status=pending 且 canonical），按日期升序。"""
        sql = (
            "SELECT * FROM episodes WHERE status='pending' AND is_canonical=1 "
        )
        params: List[Any] = []
        if symbols:
            placeholders = ",".join("?" * len(symbols))
            sql += f" AND symbol IN ({placeholders}) "
            params.extend(symbols)
        sql += " ORDER BY analysis_date ASC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_episode(r) for r in rows]

    def list_episodes_by_status(
        self, status: str, symbols: Optional[List[str]] = None, limit: int = 5000
    ) -> List[Episode]:
        """【阶段4】按 status 取 episode（compute_stats 用）。"""
        sql = "SELECT * FROM episodes WHERE status=? "
        params: List[Any] = [status]
        if symbols:
            placeholders = ",".join("?" * len(symbols))
            sql += f" AND symbol IN ({placeholders}) "
            params.extend(symbols)
        sql += " ORDER BY analysis_date DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_episode(r) for r in rows]

    # ─── Semantic 读写（骨架阶段仅基本方法） ───

    def update_semantic_status(
        self,
        semantic_id: int,
        status: str,
        evidence_count: Optional[int] = None,
        confidence: Optional[float] = None,
        last_seen: Optional[str] = None,
        reviewed_by: Optional[str] = None,
    ) -> None:
        """【阶段4】语义记忆状态流转：draft → pending → active / archived。"""
        sets = ["status=?"]
        params: List[Any] = [status]
        if evidence_count is not None:
            sets.append("evidence_count=?")
            params.append(evidence_count)
        if confidence is not None:
            sets.append("confidence=?")
            params.append(confidence)
        if last_seen:
            sets.append("last_seen=?")
            params.append(last_seen)
        if reviewed_by is not None:
            sets.append("reviewed_by=?")
            params.append(reviewed_by)
            if status == "active":
                sets.append("auto_activated_at=?")
                params.append(datetime.now().isoformat(timespec="seconds"))
        params.append(semantic_id)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE semantics SET {', '.join(sets)} WHERE id=?", params
            )

    def write_semantic(self, sem: Semantic) -> int:
        """写入一条语义记忆。

        阶段3 的 record_insight 落库一律 status='draft'（防幻觉，见二.2.B）；
        阶段4 巩固 Job 与二次校验负责 draft → active 的流转。
        """
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO semantics (
                    symbol, claim, category, evidence_count,
                    confidence, stat_confidence, llm_confidence,
                    first_seen, last_seen, sources, status,
                    invoked_count, failed_invocations,
                    auto_activated_at, reviewed_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sem.symbol, sem.claim, sem.category, sem.evidence_count,
                    sem.confidence, sem.stat_confidence, sem.llm_confidence,
                    sem.first_seen, sem.last_seen,
                    json.dumps(sem.sources, ensure_ascii=False),
                    sem.status, sem.invoked_count, sem.failed_invocations,
                    sem.auto_activated_at, sem.reviewed_by,
                ),
            )
            return cur.lastrowid or 0

    def list_semantics(
        self,
        symbol: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Semantic]:
        """按 symbol / status 查语义记忆（阶段5 前端 review 列表用）。"""
        sql = "SELECT * FROM semantics WHERE 1=1 "
        params: List[Any] = []
        if symbol:
            sql += " AND symbol=? "
            params.append(symbol)
        if status:
            sql += " AND status=? "
            params.append(status)
        sql += " ORDER BY last_seen DESC, id DESC "
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_semantic(r) for r in rows]

    def list_active_semantics(self, symbol: str) -> List[Semantic]:
        """注入 prompt 时硬过滤：status=active AND evidence>=3 AND confidence>=0.5"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM semantics "
                "WHERE symbol=? AND status='active' "
                "  AND evidence_count>=? AND confidence>=? "
                "ORDER BY confidence DESC, last_seen DESC",
                (symbol, SEMANTIC_MIN_EVIDENCE, SEMANTIC_MIN_CONFIDENCE),
            ).fetchall()
            return [self._row_to_semantic(r) for r in rows]

    # ─── RelationMetric 读写（阶段 2 关联图谱） ───

    def save_relation_metric(self, metric: RelationMetric) -> None:
        """写入/更新一条关联指标。

        主键 (pair_key, window)：每次刷新覆盖同窗口旧值，保留 updated_at 便于判断新鲜度。
        """
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO relation_metrics (
                    pair_key, a, b, window, corr, lead_symbol, lag_days,
                    corr_source, sample_size, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pair_key, window) DO UPDATE SET
                    a=excluded.a,
                    b=excluded.b,
                    corr=excluded.corr,
                    lead_symbol=excluded.lead_symbol,
                    lag_days=excluded.lag_days,
                    corr_source=excluded.corr_source,
                    sample_size=excluded.sample_size,
                    updated_at=excluded.updated_at
                """,
                (
                    metric.pair_key, metric.a, metric.b, metric.window, metric.corr,
                    metric.lead_symbol, metric.lag_days, metric.corr_source,
                    metric.sample_size, metric.updated_at,
                ),
            )

    def get_relation_metrics(
        self, symbol: Optional[str] = None, window: Optional[int] = None
    ) -> List[RelationMetric]:
        """查关联指标；symbol 为空返回全表（前端图谱用）。"""
        sql = "SELECT * FROM relation_metrics WHERE 1=1 "
        params: List[Any] = []
        if symbol:
            sym = symbol.upper()
            sql += " AND (a=? OR b=?) "
            params.extend([sym, sym])
        if window:
            sql += " AND window=? "
            params.append(window)
        sql += " ORDER BY pair_key ASC, window ASC "
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_relation(r) for r in rows]

    @staticmethod
    def _row_to_relation(row: Any) -> RelationMetric:
        return RelationMetric(
            pair_key=row["pair_key"],
            a=row["a"],
            b=row["b"],
            window=row["window"],
            corr=row["corr"],
            lead_symbol=row["lead_symbol"],
            lag_days=row["lag_days"],
            corr_source=row["corr_source"] or "static_only",
            sample_size=row["sample_size"] or 0,
            updated_at=row["updated_at"],
        )

    # ─── 人工记忆 notes（阶段 5） ───

    def write_note(self, symbol: Optional[str], content: str, author: str = "") -> int:
        """人工写入/修正记忆（前端可编辑，与 LLM 产出的 semantic 分开存）。"""
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO notes (symbol, content, created_at, author) VALUES (?, ?, ?, ?)",
                (
                    symbol.upper() if symbol else None,
                    content,
                    datetime.now().isoformat(timespec="seconds"),
                    author,
                ),
            )
            return cur.lastrowid or 0

    def list_notes(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM notes WHERE 1=1 "
        params: List[Any] = []
        if symbol:
            sql += " AND symbol=? "
            params.append(symbol.upper())
        sql += " ORDER BY id DESC "
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def delete_note(self, note_id: int) -> bool:
        """只允许删人工记忆（notes 表），LLM 产出的 semantic 走 archived 不删。"""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM notes WHERE id=?", (note_id,))
            return cur.rowcount > 0

    # ─── MemoryInjection 写入（【三评 F】埋点） ───

    def write_injection(self, inj: MemoryInjection) -> int:
        """每次 build_context 写一条；供 token 度量与 invoked_count 累加。"""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO memory_injections (
                    run_id, symbol, injected_at, segment,
                    episode_ids, semantic_ids, token_count, char_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    inj.run_id, inj.symbol, inj.injected_at, inj.segment,
                    json.dumps(inj.episode_ids, ensure_ascii=False),
                    json.dumps(inj.semantic_ids, ensure_ascii=False),
                    inj.token_count, inj.char_count,
                ),
            )
            return cur.lastrowid or 0

    def injected_semantic_ids(self, run_id: str) -> List[int]:
        """该 run 实际注入 prompt 的 semantic id（跨 segment 去重）。

        【三评 B】"被注入"的判据是 ContextBuilder 把该 semantic 写进了本次 prompt，
        与 agent 是否在 memory_refs 里回引无关——否则不回引时永远少计。
        """
        if not run_id:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT semantic_ids FROM memory_injections WHERE run_id=?", (run_id,)
            ).fetchall()
        ids: Set[int] = set()
        for r in rows:
            try:
                ids.update(int(i) for i in json.loads(r["semantic_ids"] or "[]"))
            except Exception:
                continue
        return sorted(ids)

    def bump_semantic_invocations(self, semantic_ids: List[int], failed: bool = False) -> int:
        """批量累加：每条注入过的 semantic 的 invoked_count += 1；hit=False 时
        failed_invocations 也 +1（降级判据的分子）。"""
        if not semantic_ids:
            return 0
        sql = (
            "UPDATE semantics SET invoked_count=invoked_count+1, "
            "failed_invocations=failed_invocations+1 WHERE id=?"
            if failed
            else "UPDATE semantics SET invoked_count=invoked_count+1 WHERE id=?"
        )
        with self._connect() as conn:
            for sid in semantic_ids:
                conn.execute(sql, (sid,))
        return len(semantic_ids)

    # ─── 外部事件接入（盯盘等业务模块） ───

    def get_event_cursor(self, source: str) -> int:
        """读取某事件源的同步水位；首次同步从 0 开始。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_event_id FROM memory_event_cursors WHERE source=?",
                (source,),
            ).fetchone()
        return int(row["last_event_id"]) if row else 0

    def write_monitor_events(self, records: List[Dict[str, Any]], last_seen_id: int) -> int:
        """幂等写入一批盯盘事件，并推进来源水位。

        事件插入与水位推进在记忆库同一事务中；来源事件 ID 唯一约束负责重试去重。
        """
        source = "position_monitor"
        now = datetime.now().isoformat()
        inserted = 0
        with self._connect() as conn:
            for record in records:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO memory_events (
                        source, source_event_id, item_id, symbol, contract,
                        event_type, event_at, payload, imported_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source, int(record["source_event_id"]),
                        str(record.get("item_id") or ""),
                        str(record.get("symbol") or ""),
                        str(record.get("contract") or ""),
                        str(record.get("event_type") or "unknown"),
                        str(record.get("event_at") or now),
                        json.dumps(record.get("payload") or {}, ensure_ascii=False), now,
                    ),
                )
                inserted += max(0, cur.rowcount)
            conn.execute(
                """
                INSERT INTO memory_event_cursors(source, last_event_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    last_event_id=MAX(memory_event_cursors.last_event_id, excluded.last_event_id),
                    updated_at=excluded.updated_at
                """,
                (source, int(last_seen_id), now),
            )
        return inserted

    def write_external_events(self, source: str, records: List[Dict[str, Any]]) -> int:
        """幂等写入非盯盘 SQLite 来源的事实事件，不维护单调游标。"""
        now = datetime.now().isoformat()
        inserted = 0
        with self._connect() as conn:
            for record in records:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO memory_events (
                        source, source_event_id, item_id, symbol, contract,
                        event_type, event_at, payload, imported_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(source), str(record["source_event_id"]),
                        str(record.get("item_id") or ""),
                        str(record.get("symbol") or ""),
                        str(record.get("contract") or ""),
                        str(record.get("event_type") or "unknown"),
                        str(record.get("event_at") or now),
                        json.dumps(record.get("payload") or {}, ensure_ascii=False),
                        now,
                    ),
                )
                inserted += max(0, cur.rowcount)
        return inserted

    def search_memory_events(
        self,
        symbol: str,
        as_of_exclusive: str,
        contract: Optional[str] = None,
        sources: Optional[List[str]] = None,
        event_types: Optional[List[str]] = None,
        limit: int = 8,
    ) -> List[Dict[str, Any]]:
        """按品种与严格 as-of 上界检索事实事件；as_of_exclusive 本身不包含在结果中。

        调用方传入分析日期 00:00 作为保守上界，可避免把分析当日稍后发生的事件泄漏进来。
        合约为空时保留历史合约并由展示层明确标注；传入合约时仅取该合约。
        """
        if not symbol or not as_of_exclusive:
            return []
        clauses = ["symbol=?", "event_at < ?"]
        params: List[Any] = [str(symbol).upper(), str(as_of_exclusive)]
        if contract:
            # 数据源对 SHFE/DCE 合约可能保留小写，检索按合约代码大小写不敏感匹配。
            clauses.append("UPPER(contract)=UPPER(?)")
            params.append(str(contract))
        if sources:
            placeholders = ",".join("?" for _ in sources)
            clauses.append(f"source IN ({placeholders})")
            params.extend(str(x) for x in sources)
        if event_types:
            placeholders = ",".join("?" for _ in event_types)
            clauses.append(f"event_type IN ({placeholders})")
            params.extend(str(x) for x in event_types)
        params.append(max(1, min(int(limit), 50)))
        sql = (
            "SELECT * FROM memory_events WHERE " + " AND ".join(clauses)
            + " ORDER BY event_at DESC, id DESC LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        result: List[Dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.get("payload") or "{}")
            except Exception:
                item["payload"] = {}
            result.append(item)
        return result

    def list_position_track_audit_reviews(
        self, symbol: Optional[str] = None, limit: int = 100, offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """列出需要人工复核的终态轨迹价格审计；不注入分析 prompt。"""
        clauses = [
            "source=?", "event_type=?",
            "json_extract(payload, '$.review_flag')=?",
        ]
        params: List[Any] = [
            "position_track_price_audit", "position_track_price_audit", "review_required",
        ]
        if symbol:
            clauses.append("UPPER(symbol)=UPPER(?)")
            params.append(str(symbol).strip())
        params.extend([max(1, min(int(limit), 500)), max(0, int(offset))])
        sql = (
            "SELECT * FROM memory_events WHERE " + " AND ".join(clauses)
            + " ORDER BY event_at DESC, id DESC LIMIT ? OFFSET ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        result: List[Dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.get("payload") or "{}")
            except Exception:
                item["payload"] = {}
            result.append(item)
        return result

    def list_position_track_audit_review_queue(
        self, symbol: Optional[str] = None, status: str = "all",
        limit: int = 100, offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """列出审计复核队列，并附带最新决策；不修改原始审计事件。"""
        status = str(status or "all").strip().lower()
        if status not in {"all", "pending", "confirmed", "rejected"}:
            raise ValueError("status must be all, pending, confirmed, or rejected")
        clauses = [
            "a.source=?", "a.event_type=?",
            "json_extract(a.payload, '$.review_flag')=?",
        ]
        params: List[Any] = [
            "position_track_price_audit", "position_track_price_audit",
            "review_required",
        ]
        if symbol:
            clauses.append("UPPER(a.symbol)=UPPER(?)")
            params.append(str(symbol).strip())
        sql = """
            SELECT a.*,
                   r.id AS latest_review_id,
                   r.event_at AS latest_review_at,
                   r.payload AS latest_review_payload
            FROM memory_events AS a
            LEFT JOIN memory_events AS r
              ON r.id = (
                SELECT rr.id FROM memory_events AS rr
                WHERE rr.source='position_track_audit_review'
                  AND rr.event_type='position_track_audit_review'
                  AND json_extract(rr.payload, '$.audit_memory_event_id')=a.id
                ORDER BY rr.event_at DESC, rr.id DESC LIMIT 1
              )
            WHERE """ + " AND ".join(clauses) + """
            ORDER BY a.event_at DESC, a.id DESC
        """
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        result: List[Dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.get("payload") or "{}")
            except Exception:
                item["payload"] = {}
            raw_latest = item.pop("latest_review_payload", None)
            try:
                latest_payload = json.loads(raw_latest) if raw_latest else None
            except Exception:
                latest_payload = None
            decision = (latest_payload or {}).get("decision")
            review_status = decision if decision in {"confirmed", "rejected"} else "pending"
            if status != "all" and review_status != status:
                continue
            item["review_status"] = review_status
            item["latest_review"] = (
                {
                    "id": item.pop("latest_review_id"),
                    "event_at": item.pop("latest_review_at"),
                    "payload": latest_payload,
                }
                if latest_payload is not None else None
            )
            result.append(item)

        start = max(0, int(offset))
        page_size = max(1, min(int(limit), 500))
        return result[start:start + page_size]

    def record_position_track_audit_review(
        self, audit_event_id: int, decision: str, reviewer: str, note: str = "",
    ) -> int:
        """Append an immutable human review decision for a price-audit event.

        decision is confirmed, rejected, or reopened. Reopening does not erase
        earlier decisions; it appends a new event so the full review history
        remains auditable.
        """
        allowed = {"confirmed", "rejected", "reopened"}
        decision = str(decision or "").strip().lower()
        reviewer = str(reviewer or "").strip()
        if decision not in allowed:
            raise ValueError(f"decision must be one of {sorted(allowed)}")
        if not reviewer:
            raise ValueError("reviewer is required")
        if int(audit_event_id) <= 0:
            raise ValueError("audit_event_id must be positive")

        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory_events WHERE id=? AND source=? "
                "AND event_type=?",
                (int(audit_event_id), "position_track_price_audit",
                 "position_track_price_audit"),
            ).fetchone()
        if row is None:
            raise ValueError("target audit event not found")
        target = dict(row)
        try:
            target_payload = json.loads(target.get("payload") or "{}")
        except Exception:
            target_payload = {}
        if target_payload.get("review_flag") != "review_required":
            raise ValueError("target audit event does not require review")

        reviewed_at = datetime.now().isoformat()
        identity = "|".join((
            str(audit_event_id), decision, reviewer, reviewed_at,
        ))
        source_event_id = int(hashlib.sha256(identity.encode("utf-8")).hexdigest()[:15], 16)
        record = {
            "source_event_id": source_event_id,
            "item_id": target.get("item_id") or "",
            "symbol": target.get("symbol") or "",
            "contract": target.get("contract") or "",
            "event_type": "position_track_audit_review",
            "event_at": reviewed_at,
            "payload": {
                "audit_memory_event_id": int(audit_event_id),
                "audit_source_event_id": target.get("source_event_id"),
                "decision": decision,
                "reviewer": reviewer,
                "note": str(note or "").strip(),
                "reviewed_at": reviewed_at,
                "review_schema_version": "v1",
            },
        }
        self.write_external_events("position_track_audit_review", [record])
        return source_event_id

    def list_position_track_audit_review_history(
        self, audit_event_id: int,
    ) -> List[Dict[str, Any]]:
        """Return append-only human review decisions for one audit event."""
        if int(audit_event_id) <= 0:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM memory_events WHERE source=? AND event_type=? "
                "AND json_extract(payload, '$.audit_memory_event_id')=? "
                "ORDER BY event_at ASC, id ASC",
                ("position_track_audit_review", "position_track_audit_review",
                 int(audit_event_id)),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.get("payload") or "{}")
            except Exception:
                item["payload"] = {}
            result.append(item)
        return result

    def list_episode_track_evidence_links(
        self, symbol: Optional[str] = None, limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Read-only strict links between terminal position tracks and Episodes.

        A strong link requires exact symbol, entry/analysis date, non-empty exact
        contract, matching normalized direction, and a non-empty overlapping
        observation window. Missing evidence is reported as a reason, never
        guessed from symbol/date proximity alone. Results are not persisted or
        injected into analysis context.
        """
        clauses = ["source=?", "event_type=?"]
        params: List[Any] = ["trend_position", "position_track_outcome"]
        if symbol:
            clauses.append("UPPER(symbol)=UPPER(?)")
            params.append(str(symbol).strip())
        params.append(max(1, min(int(limit), 500)))
        sql = (
            "SELECT * FROM memory_events WHERE " + " AND ".join(clauses)
            + " ORDER BY event_at DESC, id DESC LIMIT ?"
        )
        with self._connect() as conn:
            track_rows = conn.execute(sql, params).fetchall()
            links: List[Dict[str, Any]] = []
            for track_row in track_rows:
                track_event = dict(track_row)
                try:
                    track_payload = json.loads(track_event.get("payload") or "{}")
                except Exception:
                    track_payload = {}
                track_event["payload"] = track_payload
                entry_date = str(track_payload.get("entry_date") or "")
                last_eval_date = str(track_payload.get("last_eval_date") or "")
                track_contract = str(track_event.get("contract") or "").strip().upper()
                bias = str(track_payload.get("bias") or "").strip().lower()
                track_direction = {
                    "偏多": "long", "看多": "long", "long": "long", "bullish": "long",
                    "偏空": "short", "看空": "short", "short": "short", "bearish": "short",
                    "中性": "neutral", "neutral": "neutral",
                }.get(bias)
                reasons: List[str] = []
                if not entry_date:
                    reasons.append("track_entry_date_missing")
                if not last_eval_date or (entry_date and last_eval_date < entry_date):
                    reasons.append("track_observation_window_invalid")
                if not track_contract:
                    reasons.append("track_contract_missing")
                if not track_direction:
                    reasons.append("track_direction_unrecognized")

                episode_rows = []
                if entry_date:
                    episode_rows = conn.execute(
                        "SELECT * FROM episodes WHERE UPPER(symbol)=UPPER(?) "
                        "AND analysis_date=? AND is_canonical=1 ORDER BY id DESC",
                        (track_event.get("symbol") or "", entry_date),
                    ).fetchall()
                candidates = []
                for episode_row in episode_rows:
                    episode = self._row_to_episode(episode_row)
                    candidate_reasons = list(reasons)
                    episode_contract = str(episode.contract or "").strip().upper()
                    if not episode_contract:
                        candidate_reasons.append("episode_contract_missing")
                    elif track_contract and episode_contract != track_contract:
                        candidate_reasons.append("contract_mismatch")
                    if not track_direction:
                        pass
                    elif episode.direction != track_direction:
                        candidate_reasons.append("direction_mismatch")
                    if entry_date and last_eval_date and last_eval_date >= entry_date:
                        # Exact entry/analysis-date equality already anchors the
                        # windows; require a positive Episode horizon as well.
                        if int(episode.horizon or 0) <= 0:
                            candidate_reasons.append("episode_horizon_invalid")
                    candidates.append({
                        "episode": episode.dict(),
                        "matched": not candidate_reasons,
                        "match_type": "strong_exact" if not candidate_reasons else "unmatched",
                        "reasons": candidate_reasons,
                    })
                if not candidates:
                    reasons.append("episode_not_found_on_track_entry_date")
                links.append({
                    "track_event": track_event,
                    "candidates": candidates,
                    "matched_episode_ids": [
                        item["episode"]["id"] for item in candidates if item["matched"]
                    ],
                    "status": "matched" if any(item["matched"] for item in candidates) else "unmatched",
                    "reasons": reasons if not candidates else [],
                })
        return links

    def list_memory_events(self, symbol: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """运维/审计列表；分析 prompt 应使用带 as-of 的 search_memory_events。"""
        sql = "SELECT * FROM memory_events"
        params: List[Any] = []
        if symbol:
            sql += " WHERE symbol=?"
            params.append(symbol)
        sql += " ORDER BY event_at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.get("payload") or "{}")
            except Exception:
                item["payload"] = {}
            result.append(item)
        return result
    # ─── 导出（阶段1 plan：memory_export.json） ───

    def export_json(self) -> Dict[str, Any]:
        """导出全库快照到 dict，调用方可写文件备份。"""
        with self._connect() as conn:
            eps = [dict(r) for r in conn.execute("SELECT * FROM episodes").fetchall()]
            sems = [dict(r) for r in conn.execute("SELECT * FROM semantics").fetchall()]
            rels = [dict(r) for r in conn.execute("SELECT * FROM relation_metrics").fetchall()]
            injs = [dict(r) for r in conn.execute("SELECT * FROM memory_injections").fetchall()]
            events = [dict(r) for r in conn.execute("SELECT * FROM memory_events").fetchall()]
            cursors = [dict(r) for r in conn.execute("SELECT * FROM memory_event_cursors").fetchall()]
        return {
            "exported_at": datetime.now().isoformat(),
            "episodes": eps,
            "semantics": sems,
            "relation_metrics": rels,
            "memory_injections": injs,
            "memory_events": events,
            "memory_event_cursors": cursors,
        }

    # ─── Row → Pydantic 映射 ───

    @staticmethod
    def _row_to_episode(row: sqlite3.Row) -> Episode:
        d = dict(row)
        d["key_evidence"] = json.loads(d.get("key_evidence") or "[]")
        d["decision"] = json.loads(d.get("decision") or "{}")
        outcome_raw = d.get("outcome")
        d["outcome"] = json.loads(outcome_raw) if outcome_raw else None
        d["is_canonical"] = bool(d.get("is_canonical"))
        # Pydantic 默认拒绝额外字段，这里只取 Episode 字段
        allowed = {
            "id", "symbol", "analysis_date", "run_id", "created_at",
            "direction", "direction_view", "confidence", "confidence_level",
            "ref_price", "contract", "summary", "key_evidence", "decision",
            "horizon", "status", "outcome", "is_canonical",
            "invoked_count", "failed_invocations", "injected_tokens",
        }
        return Episode(**{k: v for k, v in d.items() if k in allowed})

    @staticmethod
    def _row_to_semantic(row: sqlite3.Row) -> Semantic:
        d = dict(row)
        d["sources"] = json.loads(d.get("sources") or "[]")
        allowed = {
            "id", "symbol", "claim", "category", "evidence_count",
            "confidence", "stat_confidence", "llm_confidence",
            "first_seen", "last_seen", "sources", "status",
            "invoked_count", "failed_invocations",
            "auto_activated_at", "reviewed_by",
        }
        return Semantic(**{k: v for k, v in d.items() if k in allowed})


# ─────────────────────────────────────────────────────────────
# 单例
# ─────────────────────────────────────────────────────────────

memory_service = MemoryService()
        self, audit_event_id: int, decision: str, reviewer: str, note: str = "",
    ) -> int:
        """Append an immutable human review decision for a price-audit event.

        decision is confirmed, rejected, or reopened. Reopening does not erase
        earlier decisions; it appends a new event so the full review history
        remains auditable.
        """
        allowed = {"confirmed", "rejected", "reopened"}
        decision = str(decision or "").strip().lower()
        reviewer = str(reviewer or "").strip()
        if decision not in allowed:
            raise ValueError(f"decision must be one of {sorted(allowed)}")
        if not reviewer:
            raise ValueError("reviewer is required")
        if int(audit_event_id) <= 0:
            raise ValueError("audit_event_id must be positive")

        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory_events WHERE id=? AND source=? "
                "AND event_type=?",
                (int(audit_event_id), "position_track_price_audit",
                 "position_track_price_audit"),
            ).fetchone()
        if row is None:
            raise ValueError("target audit event not found")
        target = dict(row)
        try:
            target_payload = json.loads(target.get("payload") or "{}")
        except Exception:
            target_payload = {}
        if target_payload.get("review_flag") != "review_required":
            raise ValueError("target audit event does not require review")

        reviewed_at = datetime.now().isoformat()
        identity = "|".join((
            str(audit_event_id), decision, reviewer, reviewed_at,
        ))
        source_event_id = int(hashlib.sha256(identity.encode("utf-8")).hexdigest()[:15], 16)
        record = {
            "source_event_id": source_event_id,
            "item_id": target.get("item_id") or "",
            "symbol": target.get("symbol") or "",
            "contract": target.get("contract") or "",
            "event_type": "position_track_audit_review",
            "event_at": reviewed_at,
            "payload": {
                "audit_memory_event_id": int(audit_event_id),
                "audit_source_event_id": target.get("source_event_id"),
                "decision": decision,
                "reviewer": reviewer,
                "note": str(note or "").strip(),
                "reviewed_at": reviewed_at,
                "review_schema_version": "v1",
            },
        }
        self.write_external_events("position_track_audit_review", [record])
        return source_event_id

    def list_position_track_audit_review_history(
        self, audit_event_id: int,
    ) -> List[Dict[str, Any]]:
        """Return append-only human review decisions for one audit event."""
        if int(audit_event_id) <= 0:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM memory_events WHERE source=? AND event_type=? "
                "AND json_extract(payload, '$.audit_memory_event_id')=? "
                "ORDER BY event_at ASC, id ASC",
                ("position_track_audit_review", "position_track_audit_review",
                 int(audit_event_id)),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.get("payload") or "{}")
            except Exception:
                item["payload"] = {}
            result.append(item)
        return result

    def list_episode_track_evidence_links(
        self, symbol: Optional[str] = None, limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Read-only strict links between terminal position tracks and Episodes.

        A strong link requires exact symbol, entry/analysis date, non-empty exact
        contract, matching normalized direction, and a non-empty overlapping
        observation window. Missing evidence is reported as a reason, never
        guessed from symbol/date proximity alone. Results are not persisted or
        injected into analysis context.
        """
        clauses = ["source=?", "event_type=?"]
        params: List[Any] = ["trend_position", "position_track_outcome"]
        if symbol:
            clauses.append("UPPER(symbol)=UPPER(?)")
            params.append(str(symbol).strip())
        params.append(max(1, min(int(limit), 500)))
        sql = (
            "SELECT * FROM memory_events WHERE " + " AND ".join(clauses)
            + " ORDER BY event_at DESC, id DESC LIMIT ?"
        )
        with self._connect() as conn:
            track_rows = conn.execute(sql, params).fetchall()
            links: List[Dict[str, Any]] = []
            for track_row in track_rows:
                track_event = dict(track_row)
                try:
                    track_payload = json.loads(track_event.get("payload") or "{}")
                except Exception:
                    track_payload = {}
                track_event["payload"] = track_payload
                entry_date = str(track_payload.get("entry_date") or "")
                last_eval_date = str(track_payload.get("last_eval_date") or "")
                track_contract = str(track_event.get("contract") or "").strip().upper()
                bias = str(track_payload.get("bias") or "").strip().lower()
                track_direction = {
                    "偏多": "long", "看多": "long", "long": "long", "bullish": "long",
                    "偏空": "short", "看空": "short", "short": "short", "bearish": "short",
                    "中性": "neutral", "neutral": "neutral",
                }.get(bias)
                reasons: List[str] = []
                if not entry_date:
                    reasons.append("track_entry_date_missing")
                if not last_eval_date or (entry_date and last_eval_date < entry_date):
                    reasons.append("track_observation_window_invalid")
                if not track_contract:
                    reasons.append("track_contract_missing")
                if not track_direction:
                    reasons.append("track_direction_unrecognized")

                episode_rows = []
                if entry_date:
                    episode_rows = conn.execute(
                        "SELECT * FROM episodes WHERE UPPER(symbol)=UPPER(?) "
                        "AND analysis_date=? AND is_canonical=1 ORDER BY id DESC",
                        (track_event.get("symbol") or "", entry_date),
                    ).fetchall()
                candidates = []
                for episode_row in episode_rows:
                    episode = self._row_to_episode(episode_row)
                    candidate_reasons = list(reasons)
                    episode_contract = str(episode.contract or "").strip().upper()
                    if not episode_contract:
                        candidate_reasons.append("episode_contract_missing")
                    elif track_contract and episode_contract != track_contract:
                        candidate_reasons.append("contract_mismatch")
                    if not track_direction:
                        pass
                    elif episode.direction != track_direction:
                        candidate_reasons.append("direction_mismatch")
                    if entry_date and last_eval_date and last_eval_date >= entry_date:
                        # Exact entry/analysis-date equality already anchors the
                        # windows; require a positive Episode horizon as well.
                        if int(episode.horizon or 0) <= 0:
                            candidate_reasons.append("episode_horizon_invalid")
                    candidates.append({
                        "episode": episode.dict(),
                        "matched": not candidate_reasons,
                        "match_type": "strong_exact" if not candidate_reasons else "unmatched",
                        "reasons": candidate_reasons,
                    })
                if not candidates:
                    reasons.append("episode_not_found_on_track_entry_date")
                links.append({
                    "track_event": track_event,
                    "candidates": candidates,
                    "matched_episode_ids": [
                        item["episode"]["id"] for item in candidates if item["matched"]
                    ],
                    "status": "matched" if any(item["matched"] for item in candidates) else "unmatched",
                    "reasons": reasons if not candidates else [],
                })
        return links

    def list_memory_events(self, symbol: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """运维/审计列表；分析 prompt 应使用带 as-of 的 search_memory_events。"""
        sql = "SELECT * FROM memory_events"
        params: List[Any] = []
        if symbol:
            sql += " WHERE symbol=?"
            params.append(symbol)
        sql += " ORDER BY event_at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.get("payload") or "{}")
            except Exception:
                item["payload"] = {}
            result.append(item)
        return result
    # ─── 导出（阶段1 plan：memory_export.json） ───

    def export_json(self) -> Dict[str, Any]:
        """导出全库快照到 dict，调用方可写文件备份。"""
        with self._connect() as conn:
            eps = [dict(r) for r in conn.execute("SELECT * FROM episodes").fetchall()]
            sems = [dict(r) for r in conn.execute("SELECT * FROM semantics").fetchall()]
            rels = [dict(r) for r in conn.execute("SELECT * FROM relation_metrics").fetchall()]
            injs = [dict(r) for r in conn.execute("SELECT * FROM memory_injections").fetchall()]
            events = [dict(r) for r in conn.execute("SELECT * FROM memory_events").fetchall()]
            cursors = [dict(r) for r in conn.execute("SELECT * FROM memory_event_cursors").fetchall()]
        return {
            "exported_at": datetime.now().isoformat(),
            "episodes": eps,
            "semantics": sems,
            "relation_metrics": rels,
            "memory_injections": injs,
            "memory_events": events,
            "memory_event_cursors": cursors,
        }

    # ─── Row → Pydantic 映射 ───

    @staticmethod
    def _row_to_episode(row: sqlite3.Row) -> Episode:
        d = dict(row)
        d["key_evidence"] = json.loads(d.get("key_evidence") or "[]")
        d["decision"] = json.loads(d.get("decision") or "{}")
        outcome_raw = d.get("outcome")
        d["outcome"] = json.loads(outcome_raw) if outcome_raw else None
        d["is_canonical"] = bool(d.get("is_canonical"))
        # Pydantic 默认拒绝额外字段，这里只取 Episode 字段
        allowed = {
            "id", "symbol", "analysis_date", "run_id", "created_at",
            "direction", "direction_view", "confidence", "confidence_level",
            "ref_price", "contract", "summary", "key_evidence", "decision",
            "horizon", "status", "outcome", "is_canonical",
            "invoked_count", "failed_invocations", "injected_tokens",
        }
        return Episode(**{k: v for k, v in d.items() if k in allowed})

    @staticmethod
    def _row_to_semantic(row: sqlite3.Row) -> Semantic:
        d = dict(row)
        d["sources"] = json.loads(d.get("sources") or "[]")
        allowed = {
            "id", "symbol", "claim", "category", "evidence_count",
            "confidence", "stat_confidence", "llm_confidence",
            "first_seen", "last_seen", "sources", "status",
            "invoked_count", "failed_invocations",
            "auto_activated_at", "reviewed_by",
        }
        return Semantic(**{k: v for k, v in d.items() if k in allowed})


# ─────────────────────────────────────────────────────────────
# 单例
# ─────────────────────────────────────────────────────────────

memory_service = MemoryService()
