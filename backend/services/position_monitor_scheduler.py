#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""盯盘调度：交易时段内按固定间隔轮询 + 收盘后补扫

按使用要求：交易时段内每 5 分钟拉取一次最新行情，且必须对齐时钟网格
（09:00、09:05、09:10…），不是按服务启动时间随意起算。

默认时间范围：
- 日盘：09:00 开始，每 5 分钟轮询，15:00 暂停（最后一轮为 14:55）
- 夜盘：21:00 开始，每 5 分钟轮询，次日 02:30 暂停（最后一轮为 02:25）
- 02:30 ~ 09:00、15:00 ~ 21:00 不请求行情

同时保留交易日历校验：周末/节假日不触发；夜盘跨零点归属前一交易日。
交易时段窗口与间隔均可通过 backend/.env 配置。
"""
from __future__ import annotations

import threading
from datetime import datetime, time, timedelta
from typing import Optional

from loguru import logger

from core.settings import settings
from services.position_monitor_service import position_monitor_service
from services.trade_calendar import trade_calendar

# 日盘 09:00-15:00；夜盘 21:00-次日 02:30
DEFAULT_WINDOWS = "09:00-15:00,21:00-02:30"
DEFAULT_INTERVAL_MINUTES = 5


class TradingSessionCalendar:
    """交易时段表与轮询时点计算（一期为全局窗口，二期可细分交易所/品种）。"""

    def __init__(self, windows: str = ""):
        self.raw = (windows or settings.POSITION_MONITOR_SESSION_WINDOWS or DEFAULT_WINDOWS)
        self.windows = self._parse(self.raw)

    @staticmethod
    def _parse(text: str) -> list[tuple[time, time]]:
        windows: list[tuple[time, time]] = []
        for part in str(text).replace("；", ",").replace("，", ",").split(","):
            part = part.strip()
            if not part or "-" not in part:
                continue
            start_text, end_text = part.split("-", 1)
            try:
                start = datetime.strptime(start_text.strip(), "%H:%M").time()
                end = datetime.strptime(end_text.strip(), "%H:%M").time()
            except ValueError:
                continue
            windows.append((start, end))
        if not windows:
            windows = [(time(9, 0), time(15, 0)), (time(21, 0), time(2, 30))]
        return windows

    # ├─ 时段判断

    def in_session(self, now: Optional[datetime] = None) -> bool:
        now = now or datetime.now()
        current = now.time()
        for start, end in self.windows:
            if start <= end:
                if start <= current <= end:
                    return True
            elif current >= start or current <= end:
                return True
        return False

    def is_trading_moment(self, now: Optional[datetime] = None) -> bool:
        """交易时段内且归属交易日为交易日（夜盘跨零点归属前一自然日）。"""
        now = now or datetime.now()
        if not self.in_session(now):
            return False
        day = now.date()
        if now.hour < 9:
            day = day - timedelta(days=1)
        try:
            return trade_calendar.is_trading_day(day.isoformat())
        except Exception:
            return day.weekday() < 5

    # ├─ 轮询时点

    def day_slots(self, day: datetime, start: time, end: time,
                  interval_minutes: Optional[int] = None) -> list[datetime]:
        """某个交易时段在指定自然日内的轮询时点。

        开始时刻计入（09:00/21:00），结束时刻不计入（15:00/02:30 暂停），
        即日盘最后一轮 14:55、夜盘最后一轮 02:25。
        """
        interval = max(1, int(interval_minutes or settings.POSITION_MONITOR_INTERVAL_MINUTES
                               or DEFAULT_INTERVAL_MINUTES))
        begin = day.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
        if start <= end:
            finish = day.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
        else:
            finish = (day + timedelta(days=1)).replace(
                hour=end.hour, minute=end.minute, second=0, microsecond=0
            )
        slots: list[datetime] = []
        current = begin
        step = timedelta(minutes=interval)
        while current < finish:
            slots.append(current)
            current += step
        return slots

    def next_run_at(self, now: Optional[datetime] = None,
                    interval_minutes: Optional[int] = None) -> Optional[datetime]:
        """下一个对齐的轮询时点；非交易时段自动跳到下一个交易时段。"""
        now = now or datetime.now()
        interval = max(1, int(interval_minutes or settings.POSITION_MONITOR_INTERVAL_MINUTES
                               or DEFAULT_INTERVAL_MINUTES))
        base = now.replace(hour=0, minute=0, second=0, microsecond=0)
        # 从昨天开始扫描：凌晨 00:00-02:30 属于前一自然日启动的夜盘窗口
        for offset in range(-1, 8):
            day = base + timedelta(days=offset)
            candidates: list[datetime] = []
            for start, end in self.windows:
                for slot in self.day_slots(day, start, end, interval):
                    if slot <= now:
                        continue
                    if not self.is_trading_moment(slot):
                        continue
                    candidates.append(slot)
            if candidates:
                return min(candidates)
        return None

    def describe(self) -> dict:
        return {
            "windows": self.raw,
            "interval_minutes": settings.POSITION_MONITOR_INTERVAL_MINUTES,
            "in_session": self.in_session(),
            "is_trading_moment": self.is_trading_moment(),
        }


class PositionMonitorScheduler:
    """交易时段轮询 daemon：对齐 5 分钟网格拉取最新行情并评估盯盘项。"""

    def __init__(self) -> None:
        self.calendar = TradingSessionCalendar()
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._running = False
        self._last_run_at: Optional[datetime] = None
        self.last_result: Optional[dict] = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="position-monitor")
        self._thread.start()
        logger.info(
            f"盯盘调度已启动: 交易时段 {self.calendar.raw}，"
            f"每 {settings.POSITION_MONITOR_INTERVAL_MINUTES} 分钟按整点网格轮询"
            f"（09:00 起，15:00 暂停；21:00 起，02:30 暂停）"
        )

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()

    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            if not settings.POSITION_MONITOR_ENABLED:
                self._stop_event.wait(60)
                continue
            try:
                target = self.calendar.next_run_at(datetime.now())
            except Exception as e:
                logger.error(f"计算盯盘轮询时点失败: {e}")
                target = None
            if target is None:
                self._stop_event.wait(300)
                continue

            wait_seconds = (target - datetime.now()).total_seconds()
            while wait_seconds > 0 and not self._stop_event.is_set():
                self._stop_event.wait(min(wait_seconds, 30))
                wait_seconds = (target - datetime.now()).total_seconds()
            if self._stop_event.is_set():
                break

            # 到点前配置/交易日可能变化，二次确认后再取数
            if not self.calendar.is_trading_moment(datetime.now()):
                continue
            try:
                self.last_result = position_monitor_service.evaluate_all(fetch=True)
                self._last_run_at = target
            except Exception as e:
                logger.error(f"盯盘轮询评估失败: {e}")

    def tick(self, now: Optional[datetime] = None) -> Optional[dict]:
        """手动触发一次（仅限交易时段内的整点网格，避免随意时间取数）。"""
        if not settings.POSITION_MONITOR_ENABLED:
            return None
        now = now or datetime.now()
        if not self.calendar.is_trading_moment(now):
            return None
        interval = max(1, int(settings.POSITION_MONITOR_INTERVAL_MINUTES
                               or DEFAULT_INTERVAL_MINUTES))
        if now.minute % interval != 0:
            return None
        result = position_monitor_service.evaluate_all(fetch=True)
        self.last_result = result
        self._last_run_at = now
        return result

    def evaluate_after_close(self) -> Optional[dict]:
        """日K/小时K刷新完成后补扫一次（复用刚拉取的数据，不再联网）。"""
        if not settings.POSITION_MONITOR_ENABLED:
            return None
        try:
            result = position_monitor_service.evaluate_all(fetch=False)
            self.last_result = result
            return result
        except Exception as e:
            logger.error(f"收盘后盯盘补扫失败: {e}")
            return None


position_monitor_scheduler = PositionMonitorScheduler()
