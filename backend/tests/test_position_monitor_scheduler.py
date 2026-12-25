"""盯盘轮询时点测试：5 分钟网格、09:00/21:00 开始、15:00/02:30 暂停。"""
from __future__ import annotations

from datetime import datetime

from services.position_monitor_scheduler import TradingSessionCalendar


def test_day_and_night_slots():
    cal = TradingSessionCalendar("09:00-15:00,21:00-02:30")
    day = datetime(2026, 12, 25)

    day_slots = cal.day_slots(day, *cal.windows[0], 5)
    assert day_slots[0] == datetime(2026, 12, 25, 9, 0)
    assert day_slots[-1] == datetime(2026, 12, 25, 14, 55)
    assert len(day_slots) == 72  # 09:00 ~ 14:55，每 5 分钟

    night_slots = cal.day_slots(day, *cal.windows[1], 5)
    assert night_slots[0] == datetime(2026, 12, 25, 21, 0)
    assert night_slots[-1] == datetime(2026, 12, 26, 2, 25)
    assert len(night_slots) == 66  # 21:00~23:55 + 00:00~02:25


def test_next_run_at_alignment(monkeypatch):
    cal = TradingSessionCalendar("09:00-15:00,21:00-02:30")
    monkeypatch.setattr(cal, "is_trading_moment", lambda now=None: True)

    assert cal.next_run_at(datetime(2026, 12, 25, 8, 59), 5) == datetime(2026, 12, 25, 9, 0)
    assert cal.next_run_at(datetime(2026, 12, 25, 9, 2), 5) == datetime(2026, 12, 25, 9, 5)
    assert cal.next_run_at(datetime(2026, 12, 25, 14, 56), 5) == datetime(2026, 12, 25, 21, 0)
    assert cal.next_run_at(datetime(2026, 12, 25, 20, 59), 5) == datetime(2026, 12, 25, 21, 0)
    assert cal.next_run_at(datetime(2026, 12, 26, 2, 20), 5) == datetime(2026, 12, 26, 2, 25)
    assert cal.next_run_at(datetime(2026, 12, 26, 2, 26), 5) == datetime(2026, 12, 26, 9, 0)


def test_session_boundaries():
    cal = TradingSessionCalendar("09:00-15:00,21:00-02:30")
    assert cal.in_session(datetime(2026, 12, 25, 9, 0))
    assert cal.in_session(datetime(2026, 12, 25, 15, 0))
    assert not cal.in_session(datetime(2026, 12, 25, 15, 1))
    assert cal.in_session(datetime(2026, 12, 25, 21, 0))
    assert cal.in_session(datetime(2026, 12, 26, 2, 30))
    assert not cal.in_session(datetime(2026, 12, 26, 2, 31))
