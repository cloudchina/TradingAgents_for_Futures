from __future__ import annotations

import sqlite3
from contextlib import contextmanager

from services.memory_event_bridge import MemoryEventBridge


def _monitor_db(path):
    @contextmanager
    def _db():
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return _db


def _seed_monitor_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE monitor_items (
            id TEXT PRIMARY KEY, symbol TEXT, contract TEXT, rule_version TEXT,
            resolved_timeframe TEXT, hypothesis TEXT, last_proof TEXT
        );
        CREATE TABLE monitor_events (
            id INTEGER PRIMARY KEY, item_id TEXT, event_type TEXT, detail TEXT, created_at TEXT
        );
        INSERT INTO monitor_items VALUES (
            'item-1', 'RB', 'RB2705', 'proof-v3', 'daily',
            '{"established_at":"2026-12-20"}',
            '{"status":"falsified","as_of":{"daily":"2026-12-27"}}'
        );
        INSERT INTO monitor_events VALUES (
            1, 'item-1', 'falsified',
            '{"action":"CLOSE_LONG","strength":"strong"}', '2026-12-27 10:05:00'
        );
        INSERT INTO monitor_events VALUES (
            2, 'item-1', 'status_changed', 'watching -> falsified', '2026-12-27 10:05:01'
        );
        INSERT INTO monitor_events VALUES (
            3, 'item-1', 'data_error', '{"code":"stale"}', '2026-12-27 10:06:00'
        );
        """
    )
    conn.commit()
    conn.close()


def test_bridge_imports_monitor_events_once(memory_svc, monkeypatch, tmp_path):
    from services import monitor_store

    monitor_path = tmp_path / "monitors.db"
    _seed_monitor_db(monitor_path)
    monkeypatch.setattr(monitor_store, "db", _monitor_db(monitor_path))
    bridge = MemoryEventBridge(memory_svc, batch_size=1)

    first = bridge.sync(max_batches=5)
    second = bridge.sync(max_batches=5)

    assert first["scanned"] == 3
    assert first["imported"] == 2
    assert second["scanned"] == 0
    assert second["imported"] == 0
    assert memory_svc.get_event_cursor("position_monitor") == 3
    assert len(memory_svc.list_memory_events("RB", limit=10)) == 2
    events = memory_svc.list_memory_events("RB", limit=10)
    event = next(item for item in events if item["event_type"] == "falsified")
    assert event["contract"] == "RB2705"
    assert event["payload"]["rule_version"] == "proof-v3"
    assert event["payload"]["detail"]["action"] == "CLOSE_LONG"


def test_bridge_does_not_advance_cursor_when_memory_write_fails(memory_svc, monkeypatch, tmp_path):
    from services import monitor_store

    monitor_path = tmp_path / "monitors.db"
    _seed_monitor_db(monitor_path)
    monkeypatch.setattr(monitor_store, "db", _monitor_db(monitor_path))

    def fail_write(records, last_seen_id):
        raise RuntimeError("simulated memory DB outage")

    monkeypatch.setattr(memory_svc, "write_monitor_events", fail_write)
    bridge = MemoryEventBridge(memory_svc, batch_size=10)

    result = bridge.sync()
    assert result["scanned"] == 0
    assert memory_svc.get_event_cursor("position_monitor") == 0
