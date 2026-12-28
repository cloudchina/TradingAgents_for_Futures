"""Import trend-position snapshots and forward-validation outcomes into memory.

This bridge stores source facts only. It does not change position detection,
probability calculations, or the track state machine.
"""
from __future__ import annotations

import hashlib
from typing import Any

from loguru import logger

from services.memory_service import memory_service
from services.position_service import position_service
from services.outcome_service import OutcomeService

SOURCE = "trend_position"


def _event_id(*parts: Any) -> int:
    raw = "|".join(str(part or "") for part in parts).encode("utf-8")
    return int.from_bytes(hashlib.sha256(raw).digest()[:8], "big") & 0x7FFFFFFFFFFFFFFF


class TrendPositionMemoryBridge:
    def __init__(self, memory_svc=None, position_svc=None, outcome_svc=None):
        self.memory = memory_svc or memory_service
        self.position = position_svc or position_service
        self.outcome = outcome_svc or OutcomeService(svc=self.memory)

    def sync_snapshot(self, snapshot: dict | None = None) -> dict[str, int]:
        snapshot = snapshot if snapshot is not None else self.position.get_snapshot()
        generated_at = str(snapshot.get("generated_at") or "")
        if not generated_at:
            return {"imported": 0, "candidates": 0}
        records: list[dict[str, Any]] = []
        items = snapshot.get("items") or []
        for item in items:
            symbol = str(item.get("symbol") or "").upper()
            as_of = str(item.get("as_of_daily") or "")
            code = str(item.get("position_code") or "")
            if not symbol or not as_of or not code:
                continue
            records.append({
                "source_event_id": _event_id("signal", symbol, as_of, item.get("as_of_hourly"), code),
                "item_id": symbol,
                "symbol": symbol,
                "contract": str(item.get("contract") or ""),
                "event_type": "position_signal",
                "event_at": as_of,
                "payload": {
                    "snapshot_generated_at": generated_at,
                    "position_code": code,
                    "position_name": item.get("position_name"),
                    "bias": item.get("bias"),
                    "quality": item.get("quality"),
                    "hit": bool(item.get("hit")),
                    "levels": item.get("levels") or {},
                    "probability": item.get("probability") or {},
                    "daily_trend": item.get("daily_trend"),
                    "hourly_trend": item.get("hourly_trend"),
                    "proof_status": item.get("proof_status"),
                    "proof": item.get("proof"),
                    "track": item.get("track"),
                    "as_of_hourly": item.get("as_of_hourly"),
                },
            })

        # tracks.json 保留已结束的跟踪；快照 item 的 track 只暴露活动跟踪。
        try:
            tracks = self.position._load_tracks()
        except Exception as exc:
            logger.warning(f"读取关键位置验证跟踪失败：{exc}")
            tracks = {}
        for symbol, track in tracks.items():
            status = str(track.get("status") or "")
            if status not in ("invalidated", "done"):
                continue
            entry_date = str(track.get("entry_date") or "")
            closed_at = str(track.get("closed_at") or "")
            if not symbol or not entry_date or not closed_at:
                continue
            records.append({
                "source_event_id": _event_id("track_outcome", symbol, entry_date, closed_at, status),
                "item_id": str(symbol),
                "symbol": str(symbol).upper(),
                "contract": str(track.get("contract") or ""),
                "event_type": "position_track_outcome",
                "event_at": closed_at,
                "payload": {
                    "entry_date": entry_date,
                    "entry_code": track.get("entry_code"),
                    "entry_name": track.get("entry_name"),
                    "bias": track.get("bias"),
                    "entry_close": track.get("entry_close"),
                    "entry_quality": track.get("entry_quality"),
                    "days_tracked": track.get("days_tracked"),
                    "horizon": 5,
                    "confirmed": track.get("confirmed"),
                    "max_favorable_pct": track.get("max_favorable_pct"),
                    "max_adverse_pct": track.get("max_adverse_pct"),
                    "status": status,
                    "closed_at": closed_at,
                    "closed_reason": track.get("closed_reason"),
                    "last_eval_date": track.get("last_eval_date"),
                },
            })
        # Independent close-price audit is additive; it never mutates the source track.
        # 已审计过的终态轨迹直接跳过：避免每次快照刷新重算全部历史区间与换月因子。
        audit_date = generated_at[:10]
        for symbol, track in tracks.items():
            status = str(track.get("status") or "")
            if status not in ("invalidated", "done"):
                continue
            entry_date = str(track.get("entry_date") or "")
            end_date = str(track.get("last_eval_date") or "")[:10]
            if not symbol or not entry_date or not end_date:
                continue
            end_date = min(end_date, audit_date)
            event_id = self.outcome.position_track_audit_event_id(
                symbol.upper(), entry_date, end_date, status
            )
            try:
                if self.memory.event_exists("position_track_price_audit", event_id):
                    continue
            except Exception as exc:
                logger.warning(f"检查轨迹审计事件失败 {symbol}: {str(exc)[:120]}")
            try:
                self.outcome.audit_position_track_independently(
                    symbol, track, as_of=audit_date, persist_event=True
                )
            except Exception as exc:
                logger.warning(f"独立价格审计失败 {symbol}: {str(exc)[:120]}")
        try:
            inserted = self.memory.write_external_events(SOURCE, records)
        except Exception:
            logger.exception("趋势关键位置事件写入记忆库失败（下次快照刷新时重试）")
            return {"imported": 0, "candidates": len(records)}
        return {"imported": inserted, "candidates": len(records)}


trend_position_memory_bridge = TrendPositionMemoryBridge()
