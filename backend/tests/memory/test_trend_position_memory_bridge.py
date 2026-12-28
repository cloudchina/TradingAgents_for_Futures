from services.outcome_service import OutcomeService
from services.trend_position_memory_bridge import TrendPositionMemoryBridge


class FakePositionService:
    def __init__(self, tracks):
        self.tracks = tracks

    def get_snapshot(self):
        return {}

    def _load_tracks(self):
        return self.tracks


class FakeOutcomeService:
    """只记录审计调用次数，并写入等价的审计事实事件。"""

    def __init__(self, svc):
        self.svc = svc
        self.calls = 0

    def position_track_audit_event_id(self, symbol, entry_date, end_date, status):
        return OutcomeService.position_track_audit_event_id(
            symbol, entry_date, end_date, status
        )

    def audit_position_track_independently(self, symbol, track, as_of=None, persist_event=True):
        self.calls += 1
        end_date = min(str(track["last_eval_date"])[:10], as_of)
        event_id = self.position_track_audit_event_id(
            symbol.upper(), track["entry_date"], end_date, track["status"]
        )
        self.svc.write_external_events("position_track_price_audit", [{
            "source_event_id": event_id,
            "item_id": f"{symbol.upper()}:{track['entry_date']}",
            "symbol": symbol.upper(),
            "contract": track.get("contract") or "",
            "event_type": "position_track_price_audit",
            "event_at": end_date,
            "payload": {"review_flag": "review_required"},
        }])
        return {"audit_status": "evaluated"}


def test_trend_position_bridge_imports_snapshot_and_track_outcome_once(memory_svc):
    snapshot = {
        "generated_at": "2026-12-27 16:00:00",
        "items": [{
            "symbol": "RB",
            "contract": "RB2705",
            "as_of_daily": "2026-12-27",
            "as_of_hourly": "2026-12-27 14:00:00",
            "position_code": "BULL_BREAKOUT",
            "position_name": "多头突破",
            "bias": "偏多",
            "quality": "强",
            "hit": True,
            "levels": {"resistance": 3200, "support": 3000},
            "probability": {"win_rate": 0.68, "samples": 24},
            "proof_status": "watching",
            "track": {"status": "confirmed", "confirmed": 1},
        }],
    }
    tracks = {
        "RB": {
            "status": "invalidated",
            "entry_date": "2026-12-20",
            "closed_at": "2026-12-27 15:00:00",
            "entry_code": "BULL_BREAKOUT",
            "entry_name": "多头突破",
            "bias": "偏多",
            "entry_close": 3100,
            "entry_quality": "强",
            "days_tracked": 5,
            "confirmed": 1,
            "max_favorable_pct": 2.5,
            "max_adverse_pct": -1.8,
            "closed_reason": "结构破坏",
            "last_eval_date": "2026-12-27",
            "contract": "RB2705",
        }
    }
    bridge = TrendPositionMemoryBridge(memory_svc, FakePositionService(tracks))

    first = bridge.sync_snapshot(snapshot)
    second = bridge.sync_snapshot(snapshot)

    assert first == {"imported": 2, "candidates": 2}
    assert second == {"imported": 0, "candidates": 2}
    events = memory_svc.list_memory_events("RB", limit=10)
    signal = next(e for e in events if e["event_type"] == "position_signal")
    outcome = next(e for e in events if e["event_type"] == "position_track_outcome")
    assert signal["contract"] == "RB2705"
    assert signal["payload"]["levels"]["resistance"] == 3200
    assert signal["payload"]["probability"]["samples"] == 24
    assert outcome["payload"]["status"] == "invalidated"
    assert outcome["payload"]["closed_reason"] == "结构破坏"


def test_trend_position_bridge_ignores_incomplete_snapshot(memory_svc):
    bridge = TrendPositionMemoryBridge(memory_svc, FakePositionService({}))
    assert bridge.sync_snapshot({"items": []}) == {"imported": 0, "candidates": 0}


def test_trend_position_bridge_audits_terminal_track_once(memory_svc):
    """已审计过的终态轨迹不再重算，避免每次快照刷新全量跑价格区间。"""
    tracks = {
        "RB": {
            "status": "invalidated",
            "entry_date": "2026-12-20",
            "last_eval_date": "2026-12-27",
            "closed_at": "2026-12-27 15:00:00",
            "bias": "偏多",
            "contract": "RB2705",
        }
    }
    fake_outcome = FakeOutcomeService(memory_svc)
    bridge = TrendPositionMemoryBridge(
        memory_svc, FakePositionService(tracks), fake_outcome
    )
    snapshot = {"generated_at": "2026-12-27 16:00:00", "items": []}

    bridge.sync_snapshot(snapshot)
    bridge.sync_snapshot(snapshot)

    assert fake_outcome.calls == 1
    audits = [
        e for e in memory_svc.list_memory_events("RB", limit=20)
        if e["source"] == "position_track_price_audit"
    ]
    assert len(audits) == 1
