"""事实事件检索与分析上下文接入测试。"""
from services.memory_builder import MemoryContextBuilder
from services.commodity_service import commodity_service


def _event(event_id, *, symbol="RB", contract="RB2705", source="trend_position",
           event_type="position_signal", event_at="2026-12-20T10:00:00", payload=None):
    return {
        "source_event_id": event_id,
        "item_id": str(event_id),
        "symbol": symbol,
        "contract": contract,
        "event_type": event_type,
        "event_at": event_at,
        "payload": payload or {"position_name": "前高压力", "bias": "bearish"},
    }


def test_search_memory_events_filters_as_of_contract_source_type_and_orders(memory_svc):
    memory_svc.write_external_events("trend_position", [
        _event(1, contract="rb2705", event_at="2026-12-18T10:00:00"),
        _event(2, event_at="2026-12-19T10:00:00"),
        _event(3, event_at="2026-12-21T10:00:00"),  # after cutoff
        _event(4, contract="RB2709"),
        _event(5, source="position_monitor"),
        _event(6, event_type="ignored_noise"),
        _event(7, symbol="HC"),
    ])

    rows = memory_svc.search_memory_events(
        symbol="RB",
        as_of_exclusive="2026-12-20T00:00:00",
        contract="RB2705",
        sources=["trend_position"],
        event_types=["position_signal"],
        limit=10,
    )

    assert [row["source_event_id"] for row in rows] == [2, 1]
    assert all(row["event_at"] < "2026-12-20T00:00:00" for row in rows)
    assert all(row["contract"].upper() == "RB2705" for row in rows)


def test_search_memory_events_limit_is_bounded(memory_svc):
    memory_svc.write_external_events("trend_position", [
        _event(i, event_at=f"2026-12-{i:02d}T10:00:00") for i in range(1, 15)
    ])
    rows = memory_svc.search_memory_events(
        "RB", "2026-12-20T00:00:00", limit=500
    )
    assert len(rows) == 14
    assert rows[0]["source_event_id"] == 14


def test_builder_injects_prior_events_even_without_episodes(memory_svc, monkeypatch):
    memory_svc.write_external_events("trend_position", [
        _event(
            101,
            event_at="2026-12-20T09:00:00",
            payload={"position_name": "前高压力", "bias": "bearish", "quality": "high"},
        ),
        _event(102, event_at="2026-12-27T09:00:00"),  # same analysis date excluded
        _event(103, contract="RB2709", event_at="2026-12-19T09:00:00"),  # wrong historical contract
    ])

    monkeypatch.setattr(
        commodity_service, "get_dominant_contract",
        lambda symbol, as_of_date=None: "RB2705",
    )
    ctx = MemoryContextBuilder(svc=memory_svc).build_context(
        "RB", "2026-12-27", run_id="event-only"
    )

    assert ctx.has_prior is False
    assert "历史事实事件" in ctx.to_prompt()
    assert "2026-12-20T09:00:00" in ctx.event_text
    assert "trend_position/position_signal" in ctx.event_text
    assert "合约 RB2705" in ctx.event_text
    assert "2026-12-27T09:00:00" not in ctx.event_text
    assert "RB2709" not in ctx.event_text
    with memory_svc._connect() as conn:
        rows = conn.execute(
            "SELECT segment FROM memory_injections WHERE run_id='event-only'"
        ).fetchall()
    assert "events" in {row["segment"] for row in rows}


def test_builder_event_failure_degrades_to_empty_segment(memory_svc, monkeypatch):
    monkeypatch.setattr(
        commodity_service, "get_dominant_contract",
        lambda symbol, as_of_date=None: "RB2705",
    )
    monkeypatch.setattr(
        memory_svc, "search_memory_events",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("db unavailable")),
    )
    ctx = MemoryContextBuilder(svc=memory_svc).build_context(
        "RB", "2026-12-27", run_id="degraded"
    )
    assert ctx.event_text == ""
    assert ctx.to_prompt() == ""



def test_builder_fails_closed_when_historical_contract_is_unknown(memory_svc, monkeypatch):
    called = []
    monkeypatch.setattr(
        commodity_service, "get_dominant_contract",
        lambda symbol, as_of_date=None: "",
    )
    monkeypatch.setattr(
        memory_svc, "search_memory_events",
        lambda **kwargs: called.append(kwargs) or [],
    )
    ctx = MemoryContextBuilder(svc=memory_svc).build_context(
        "RB", "2026-12-27", run_id="unknown-contract"
    )
    assert ctx.event_text == ""
    assert called == []


def test_event_formatter_preserves_track_outcome_and_import_state_labels():
    text = MemoryContextBuilder._format_memory_events([{
        "source": "trend_position",
        "event_type": "position_track_outcome",
        "event_at": "2026-12-26T15:00:00",
        "contract": "RB2705",
        "item_id": "RB",
        "payload": {
            "entry_date": "2026-12-19",
            "entry_code": "resistance_break",
            "days_tracked": 5,
            "max_favorable_pct": 0.032,
            "max_adverse_pct": 0.011,
            "status": "done",
        },
    }, {
        "source": "position_monitor",
        "event_type": "falsified",
        "event_at": "2026-12-25T10:00:00",
        "contract": "RB2705",
        "item_id": "monitor-item-1",
        "payload": {
            "item_state_at_import": {
                "hypothesis": {"status": "falsified"},
                "last_proof": {"reason": "close below invalidation"},
            }
        },
    }])

    assert "entry_date=2026-12-19" in text
    assert "max_favorable_pct=0.032" in text
    assert "item monitor-item-1" in text
    assert "导入时状态" in text
