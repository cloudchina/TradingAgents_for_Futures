"""Bridge monitor audit events into the memory database.

The bridge copies immutable facts only. It deliberately does not promote monitor
alerts or state transitions into semantic memories; later outcome/consolidation
jobs may evaluate these records.
"""
from __future__ import annotations

import json
from typing import Any

from loguru import logger

from services import monitor_store
from services.memory_service import memory_service

SOURCE = "position_monitor"
BATCH_SIZE = 500

# Only lifecycle/evidence events enter memory; polling noise still advances the cursor.
MEMORY_EVENT_TYPES = {
    "created", "armed", "falsified", "falsified_late", "status_changed",
    "acknowledged", "disabled", "contract_mismatch", "version_created",
    "version_archived", "weakened", "provisional",
}


class MemoryEventBridge:
    """Idempotent, cursor-based importer for position-monitor audit events."""

    def __init__(self, memory_svc=None, batch_size: int = BATCH_SIZE):
        self.memory = memory_svc or memory_service
        self.batch_size = max(1, min(int(batch_size), 2000))

    def sync(self, max_batches: int = 10) -> dict[str, int]:
        """Import at most max_batches pages; safe to call repeatedly."""
        cursor = self.memory.get_event_cursor(SOURCE)
        imported = 0
        scanned = 0
        batches = 0
        while batches < max(1, int(max_batches)):
            with monitor_store.db() as conn:
                rows = conn.execute(
                    """
                    SELECT e.id, e.item_id, e.event_type, e.detail, e.created_at,
                           i.symbol, i.contract, i.rule_version, i.resolved_timeframe,
                           i.hypothesis, i.last_proof
                    FROM monitor_events e
                    LEFT JOIN monitor_items i ON i.id=e.item_id
                    WHERE e.id > ?
                    ORDER BY e.id ASC LIMIT ?
                    """,
                    (cursor, self.batch_size),
                ).fetchall()
            if not rows:
                break

            records: list[dict[str, Any]] = []
            for row in rows:
                try:
                    detail = json.loads(row["detail"]) if row["detail"] else {}
                except (TypeError, ValueError):
                    detail = {"text": str(row["detail"] or "")}
                if not isinstance(detail, dict):
                    detail = {"value": detail}
                if str(row["event_type"] or "") not in MEMORY_EVENT_TYPES:
                    continue
                records.append({
                    "source_event_id": int(row["id"]),
                    "item_id": str(row["item_id"] or ""),
                    "symbol": str(row["symbol"] or ""),
                    "contract": str(row["contract"] or ""),
                    "event_type": str(row["event_type"] or "unknown"),
                    "event_at": str(row["created_at"] or ""),
                    "payload": {
                        "detail": detail,
                        "rule_version": str(row["rule_version"] or ""),
                        "timeframe": str(row["resolved_timeframe"] or ""),
                        "item_state_at_import": {
                            "hypothesis": _json_object(row["hypothesis"]),
                            "last_proof": _json_object(row["last_proof"]),
                        },
                    },
                })
            page_last_id = int(rows[-1]["id"])
            try:
                imported += self.memory.write_monitor_events(records, page_last_id)
            except Exception:
                logger.exception(
                    "盯盘事件写入记忆库失败；游标未推进，下一轮将重试"
                )
                break
            scanned += len(rows)
            batches += 1
            cursor = page_last_id
            if len(rows) < self.batch_size:
                break

        return {"imported": imported, "scanned": scanned, "cursor": cursor, "batches": batches}


def _json_object(value: Any) -> dict:
    try:
        parsed = json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


memory_event_bridge = MemoryEventBridge()
