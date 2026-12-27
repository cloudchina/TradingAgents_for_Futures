from services.trend_position_memory_bridge import TrendPositionMemoryBridge


class FakePositionService:
    def __init__(self, tracks):
        self.tracks = tracks

    def get_snapshot(self):
        return {}

    def _load_tracks(self):
        return self.tracks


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
