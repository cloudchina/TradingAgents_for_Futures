"""memory_service 骨架测试 - 阶段1 验收最小集。

对应 memory-system-plan.md 第 10.1 节，骨架阶段覆盖：
- migrate 幂等（已目标版本再跑为 no-op）
- write_episode + get_canonical_episode 闭环
- 幂等性：同 symbol+date 不同 run_id 写两次，旧 canonical 自动降级为 0
- parse_failed episode 不在 get_recent_episodes 中
- WAL + busy_timeout PRAGMA 生效
- 部分唯一索引兜底：同 symbol+date 不会出现两条 is_canonical=1
"""
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from models.memory import (
    Episode, EpisodeStatus, Direction, confidence_to_level,
)
from services.memory_service import MemoryService, CURRENT_SCHEMA_VERSION


# ─────────────────────────────────────────────────────────────
# migrate
# ─────────────────────────────────────────────────────────────

def test_migrate_applies_schema_v1(memory_svc: MemoryService):
    """首次 init 后 schema_version 应为 1，核心表存在。"""
    with memory_svc._connect() as conn:
        cur = conn.execute("SELECT MAX(version) FROM schema_version")
        assert cur.fetchone()[0] == CURRENT_SCHEMA_VERSION
        for tbl in (
            "episodes", "semantics", "relation_metrics",
            "notes", "consolidation_runs", "memory_injections", "memory_events", "memory_event_cursors",
        ):
            cur = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (tbl,),
            )
            assert cur.fetchone() is not None, f"表 {tbl} 未创建"


def test_migrate_idempotent(memory_svc: MemoryService):
    """再次 init 不报错、不新增版本记录。"""
    with memory_svc._connect() as conn:
        before = conn.execute(
            "SELECT COUNT(*) FROM schema_version WHERE version=?",
            (CURRENT_SCHEMA_VERSION,),
        ).fetchone()[0]
    memory_svc.init_if_needed()
    with memory_svc._connect() as conn:
        after = conn.execute(
            "SELECT COUNT(*) FROM schema_version WHERE version=?",
            (CURRENT_SCHEMA_VERSION,),
        ).fetchone()[0]
    assert before == 1
    assert after == 1


# ─────────────────────────────────────────────────────────────
# Episode 写入闭环
# ─────────────────────────────────────────────────────────────

def _make_episode(symbol="RB", date="2026-09-18", run_id=None, **kw):
    return Episode(
        symbol=symbol,
        analysis_date=date,
        run_id=run_id or f"task-{symbol}-{date}",
        direction=kw.get("direction", Direction.LONG.value),
        direction_view=kw.get("direction_view", "看多"),
        confidence=kw.get("confidence", 0.65),
        confidence_level=kw.get("confidence_level", "中"),
        contract=kw.get("contract", "RB2601"),
        status=kw.get("status", EpisodeStatus.PENDING.value),
        is_canonical=kw.get("is_canonical", True),
        summary=kw.get("summary", "test"),
        decision=kw.get("decision", {}),
    )


def test_write_and_get_canonical(memory_svc: MemoryService):
    ep = _make_episode()
    ep_id = memory_svc.write_episode(ep)
    assert ep_id > 0

    got = memory_svc.get_canonical_episode("RB", "2026-09-18")
    assert got is not None
    assert got.direction == "long"
    assert got.direction_view == "看多"
    assert got.confidence == pytest.approx(0.65)
    assert got.is_canonical is True


def test_canonical_downgrades_old_run(memory_svc: MemoryService):
    """同 symbol+date 写两次，旧 run 自动降级为 0，新 run 为 1。"""
    memory_svc.write_episode(_make_episode(run_id="run-A"))
    memory_svc.write_episode(_make_episode(run_id="run-B"))

    got = memory_svc.get_canonical_episode("RB", "2026-09-18")
    assert got is not None
    assert got.run_id == "run-B"

    with memory_svc._connect() as conn:
        rows = conn.execute(
            "SELECT run_id, is_canonical FROM episodes "
            "WHERE symbol='RB' AND analysis_date='2026-09-18' ORDER BY id"
        ).fetchall()
    assert len(rows) == 2
    assert rows[0]["run_id"] == "run-A"
    assert rows[0]["is_canonical"] == 0
    assert rows[1]["run_id"] == "run-B"
    assert rows[1]["is_canonical"] == 1


def test_partial_unique_index_blocks_two_canonical(memory_svc: MemoryService):
    """部分唯一索引兜底：直接插两条 is_canonical=1 应触发 IntegrityError。"""
    with memory_svc._connect() as conn:
        conn.execute(
            "INSERT INTO episodes (symbol, analysis_date, run_id, created_at, "
            "is_canonical, status) VALUES ('RB', '2026-09-18', 'A', 'now', 1, 'pending')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO episodes (symbol, analysis_date, run_id, created_at, "
                "is_canonical, status) VALUES ('RB', '2026-09-18', 'B', 'now', 1, 'pending')"
            )


def test_parse_failed_excluded_from_stm(memory_svc: MemoryService):
    """parse_failed 不在 get_recent_episodes（STM 注入）中。"""
    memory_svc.write_episode(_make_episode(
        status=EpisodeStatus.PARSE_FAILED.value, run_id="r1"
    ))
    memory_svc.write_episode(_make_episode(
        status=EpisodeStatus.PENDING.value, run_id="r2", direction="short",
        direction_view="看空",
    ))
    recent = memory_svc.get_recent_episodes("RB", limit=10)
    assert len(recent) == 1
    assert recent[0].run_id == "r2"


def test_unverifiable_outcome_write(memory_svc: MemoryService):
    """【三评 A】update_outcome 写 unverifiable，outcome JSON 字段正确。"""
    ep_id = memory_svc.write_episode(_make_episode())
    memory_svc.update_outcome(
        ep_id, {"unverifiable_reason": "no_csv"}, EpisodeStatus.UNVERIFIABLE.value
    )
    got = memory_svc.get_canonical_episode("RB", "2026-09-18")
    assert got.status == "unverifiable"
    assert got.outcome == {"unverifiable_reason": "no_csv"}


def test_update_outcome_rejects_invalid_status(memory_svc: MemoryService):
    ep_id = memory_svc.write_episode(_make_episode())
    with pytest.raises(ValueError):
        memory_service = MemoryService()  # noqa: F841
        memory_svc.update_outcome(ep_id, {}, "pending")


# ─────────────────────────────────────────────────────────────
# PRAGMA
# ─────────────────────────────────────────────────────────────

def test_wal_mode_enabled(memory_conn):
    """【二评】WAL + busy_timeout 应生效。"""
    mode = memory_conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    busy = memory_conn.execute("PRAGMA busy_timeout").fetchone()[0]
    assert busy == 5000


# ─────────────────────────────────────────────────────────────
# 三评：字段映射函数
# ─────────────────────────────────────────────────────────────

def test_confidence_to_level_thresholds():
    assert confidence_to_level(0.8) == "高"
    assert confidence_to_level(0.7) == "高"
    assert confidence_to_level(0.69) == "中"
    assert confidence_to_level(0.5) == "中"
    assert confidence_to_level(0.49) == "低"
    assert confidence_to_level(0.0) == "低"


def test_memory_injection_write(memory_svc: MemoryService):
    """【三评 F】埋点表可写。"""
    from models.memory import MemoryInjection
    inj = MemoryInjection(
        run_id="task-1_RB", symbol="RB", segment="stm",
        episode_ids=[1, 2], semantic_ids=[], token_count=120, char_count=80,
    )
    inj_id = memory_svc.write_injection(inj)
    assert inj_id > 0



def test_monitor_event_write_is_idempotent_and_advances_cursor(memory_svc: MemoryService):
    record = {
        "source_event_id": 17,
        "item_id": "monitor-1",
        "symbol": "RB",
        "contract": "RB2705",
        "event_type": "falsified",
        "event_at": "2026-12-27 10:05:00",
        "payload": {"rule_version": "v2", "proof": {"status": "falsified"}},
    }
    assert memory_svc.get_event_cursor("position_monitor") == 0
    assert memory_svc.write_monitor_events([record], 17) == 1
    assert memory_svc.write_monitor_events([record], 17) == 0
    assert memory_svc.get_event_cursor("position_monitor") == 17

    events = memory_svc.list_memory_events("RB")
    assert len(events) == 1
    assert events[0]["source_event_id"] == 17
    assert events[0]["contract"] == "RB2705"
    assert events[0]["payload"]["rule_version"] == "v2"


def test_monitor_event_cursor_never_moves_backwards(memory_svc: MemoryService):
    memory_svc.write_monitor_events([], 25)
    memory_svc.write_monitor_events([], 12)
    assert memory_svc.get_event_cursor("position_monitor") == 25


def test_export_includes_monitor_events_and_cursor(memory_svc: MemoryService):
    memory_svc.write_monitor_events([{
        "source_event_id": 9, "item_id": "m-9", "symbol": "CU",
        "contract": "CU2703", "event_type": "created",
        "event_at": "2026-12-27 09:00:00", "payload": {"direction": "long"},
    }], 9)
    exported = memory_svc.export_json()
    assert len(exported["memory_events"]) == 1
    assert exported["memory_events"][0]["source_event_id"] == 9
    assert exported["memory_event_cursors"][0]["last_event_id"] == 9


def test_position_track_audit_review_queue_filters_and_paginates(memory_svc: MemoryService):
    def add(event_id, symbol, review_flag, event_at):
        memory_svc.write_external_events("position_track_price_audit", [{
            "source_event_id": event_id, "symbol": symbol, "contract": "RB2705",
            "event_type": "position_track_price_audit", "event_at": event_at,
            "payload": {"review_flag": review_flag, "track_status": "invalidated"},
        }])

    add(1, "RB", "review_required", "2026-12-27")
    add(2, "RB", "no_directional_conflict_detected", "2026-12-28")
    add(3, "CU", "review_required", "2026-12-29")
    add(4, "RB", "review_required", "2026-12-30")

    all_reviews = memory_svc.list_position_track_audit_reviews(limit=10)
    assert [e["source_event_id"] for e in all_reviews] == [4, 3, 1]
    rb_reviews = memory_svc.list_position_track_audit_reviews(symbol="rb", limit=1)
    assert [e["source_event_id"] for e in rb_reviews] == [4]
    rb_next = memory_svc.list_position_track_audit_reviews(symbol="RB", limit=1, offset=1)
    assert [e["source_event_id"] for e in rb_next] == [1]
    assert rb_next[0]["payload"]["review_flag"] == "review_required"
    assert memory_svc.count_position_track_audit_reviews() == 3
    assert memory_svc.count_position_track_audit_reviews(symbol="rb") == 2
    assert memory_svc.event_exists("position_track_price_audit", 3) is True
    assert memory_svc.event_exists("position_track_price_audit", 999) is False


def test_episode_track_evidence_link_requires_exact_contract_direction_and_entry_date(memory_svc: MemoryService):
    memory_svc.write_episode(_make_episode(
        symbol="RB", date="2026-12-20", run_id="same-entry",
        contract="RB2705", direction="long",
    ))
    memory_svc.write_external_events("trend_position", [{
        "source_event_id": 8801, "item_id": "RB", "symbol": "RB",
        "contract": "RB2705", "event_type": "position_track_outcome",
        "event_at": "2026-12-27",
        "payload": {
            "entry_date": "2026-12-20", "last_eval_date": "2026-12-27",
            "bias": "偏多", "horizon": 5, "status": "invalidated",
        },
    }])
    links = memory_svc.list_episode_track_evidence_links("rb")
    assert len(links) == 1
    assert links[0]["status"] == "matched"
    assert links[0]["matched_episode_ids"]
    assert links[0]["candidates"][0]["match_type"] == "strong_exact"
    assert links[0]["candidates"][0]["reasons"] == []


def test_episode_track_evidence_link_fails_closed_on_contract_or_direction_mismatch(memory_svc: MemoryService):
    memory_svc.write_episode(_make_episode(
        symbol="RB", date="2026-12-20", run_id="different-contract",
        contract="RB2709", direction="short",
    ))
    memory_svc.write_external_events("trend_position", [{
        "source_event_id": 8802, "item_id": "RB", "symbol": "RB",
        "contract": "RB2705", "event_type": "position_track_outcome",
        "event_at": "2026-12-27",
        "payload": {
            "entry_date": "2026-12-20", "last_eval_date": "2026-12-27",
            "bias": "偏多", "horizon": 5, "status": "invalidated",
        },
    }])
    links = memory_svc.list_episode_track_evidence_links("RB")
    candidate = links[0]["candidates"][0]
    assert links[0]["status"] == "unmatched"
    assert candidate["matched"] is False
    assert "contract_mismatch" in candidate["reasons"]
    assert "direction_mismatch" in candidate["reasons"]

def test_position_track_audit_review_is_append_only_and_reopenable(memory_svc: MemoryService):
    memory_svc.write_external_events("position_track_price_audit", [{
        "source_event_id": 9901, "item_id": "track-1", "symbol": "RB",
        "contract": "RB2705", "event_type": "position_track_price_audit",
        "event_at": "2026-12-27",
        "payload": {"review_flag": "review_required", "track_status": "invalidated"},
    }])
    audit = memory_svc.list_position_track_audit_reviews("RB")[0]
    original_payload = dict(audit["payload"])

    memory_svc.record_position_track_audit_review(
        audit["id"], "confirmed", "reviewer-A", "收盘证据支持复核提示"
    )
    memory_svc.record_position_track_audit_review(
        audit["id"], "reopened", "reviewer-B", "补充合约换月资料后重新审阅"
    )
    history = memory_svc.list_position_track_audit_review_history(audit["id"])
    assert [e["payload"]["decision"] for e in history] == ["confirmed", "reopened"]
    assert [e["payload"]["reviewer"] for e in history] == ["reviewer-A", "reviewer-B"]
    assert history[0]["payload"]["note"]
    # Human decisions append separate events; source audit fact stays untouched.
    still_original = memory_svc.list_position_track_audit_reviews("RB")[0]
    assert still_original["payload"] == original_payload
    assert still_original["source_event_id"] == 9901


def test_position_track_audit_review_validates_target_and_decision(memory_svc: MemoryService):
    with pytest.raises(ValueError):
        memory_svc.record_position_track_audit_review(12345, "confirmed", "reviewer")
    memory_svc.write_external_events("position_track_price_audit", [{
        "source_event_id": 9902, "symbol": "CU", "contract": "CU2705",
        "event_type": "position_track_price_audit", "event_at": "2026-12-27",
        "payload": {"review_flag": "no_directional_conflict_detected"},
    }])
    event = memory_svc.list_memory_events("CU")[0]
    with pytest.raises(ValueError):
        memory_svc.record_position_track_audit_review(event["id"], "confirmed", "reviewer")
    with pytest.raises(ValueError):
        memory_svc.record_position_track_audit_review(event["id"], "unknown", "reviewer")



def test_position_track_audit_review_queue_tracks_latest_state(memory_svc: MemoryService):
    memory_svc.write_external_events("position_track_price_audit", [
        {
            "source_event_id": 9911, "symbol": "RB", "contract": "RB2705",
            "event_type": "position_track_price_audit", "event_at": "2026-12-27",
            "payload": {"review_flag": "review_required", "track_status": "invalidated"},
        },
        {
            "source_event_id": 9912, "symbol": "CU", "contract": "CU2705",
            "event_type": "position_track_price_audit", "event_at": "2026-12-28",
            "payload": {"review_flag": "review_required", "track_status": "done"},
        },
    ])
    audits = {
        row["symbol"]: row
        for row in memory_svc.list_position_track_audit_reviews(limit=10)
    }
    rb_id = audits["RB"]["id"]
    cu_id = audits["CU"]["id"]

    queue = memory_svc.list_position_track_audit_review_queue()
    assert {row["symbol"]: row["review_status"] for row in queue} == {
        "RB": "pending", "CU": "pending",
    }

    memory_svc.record_position_track_audit_review(rb_id, "confirmed", "reviewer-A")
    memory_svc.record_position_track_audit_review(cu_id, "rejected", "reviewer-B")
    queue = memory_svc.list_position_track_audit_review_queue()
    assert {row["symbol"]: row["review_status"] for row in queue} == {
        "RB": "confirmed", "CU": "rejected",
    }
    assert memory_svc.list_position_track_audit_review_queue(status="confirmed")[0]["symbol"] == "RB"
    assert memory_svc.list_position_track_audit_review_queue(status="rejected")[0]["symbol"] == "CU"
    assert memory_svc.count_position_track_audit_reviews(status="confirmed") == 1
    assert memory_svc.count_position_track_audit_reviews(status="pending") == 0
    assert memory_svc.count_position_track_audit_reviews(symbol="CU", status="rejected") == 1

    memory_svc.record_position_track_audit_review(rb_id, "reopened", "reviewer-C")
    reopened = memory_svc.list_position_track_audit_review_queue(symbol="RB")[0]
    assert reopened["review_status"] == "pending"
    assert reopened["latest_review"]["payload"]["decision"] == "reopened"
    assert len(memory_svc.list_position_track_audit_review_history(rb_id)) == 2
    assert memory_svc.list_position_track_audit_review_queue(symbol="CU", status="pending") == []


def test_position_track_audit_review_queue_rejects_unknown_status(memory_svc: MemoryService):
    with pytest.raises(ValueError):
        memory_svc.list_position_track_audit_review_queue(status="closed")
