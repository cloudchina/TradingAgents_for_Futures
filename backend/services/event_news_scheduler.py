"""事件雷达新闻采集调度（默认每 60 分钟，按整点对齐）

与 event_alert_scheduler 的分工：
- event_alert_scheduler：检查「当日事件映射品种」的盘中波动，命中则提强度并生成提醒；
- 本调度：抓取最新新闻入库并重建事件（cctv / wscn / flash / gdelt）。

为什么按整点对齐：后端频繁重启（DEBUG reload）时不会每次启动都立刻全量采集一次，
启动于 14:23 时首次在 15:00 触发，之后每小时一次。

任务统一走 event_service.submit_refresh，与手动「采集/摘要/影响计算」共用单任务锁：
已有任务运行时本轮自动跳过，不排队，避免重复占用数据源。
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Union

from loguru import logger

from core.settings import settings
from services.event_service import event_service


class EventNewsRunner:
    """按固定间隔采集最新新闻并重建事件。"""

    def __init__(
        self,
        interval_minutes: Optional[int] = None,
        days: Optional[int] = None,
        sources: Optional[Union[str, List[str]]] = None,
    ):
        self.interval_minutes = max(
            5, int(interval_minutes or settings.EVENT_NEWS_INTERVAL_MINUTES)
        )
        self.days = max(1, int(days or settings.EVENT_NEWS_DAYS))
        raw_sources = sources if sources is not None else settings.EVENT_NEWS_SOURCES
        if isinstance(raw_sources, str):
            self.sources = [s.strip().lower() for s in raw_sources.split(",") if s.strip()]
        else:
            self.sources = [str(s).strip().lower() for s in (raw_sources or [])]

        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._running = False
        self.last_result: Optional[Dict[str, Any]] = None

    # ─── 生命周期 ───

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="event-news-schedule"
        )
        self._thread.start()
        logger.info(
            f"事件雷达新闻采集已启动: 每 {self.interval_minutes} 分钟"
            f"（回溯 {self.days} 天，源 {self.sources or 'ALL'}）"
        )

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()

    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    # ─── 主循环 ───

    def _run(self) -> None:
        interval_seconds = self.interval_minutes * 60
        while not self._stop_event.is_set():
            now = datetime.now()
            seconds_into_interval = (
                now.minute * 60 + now.second
            ) % interval_seconds
            wait_seconds = interval_seconds - seconds_into_interval
            if wait_seconds <= 0:
                wait_seconds = interval_seconds

            next_at = now + timedelta(seconds=wait_seconds)
            logger.info(f"下次新闻采集: {next_at.strftime('%Y-%m-%d %H:%M')}")

            while wait_seconds > 0 and not self._stop_event.is_set():
                sleep_time = min(wait_seconds, 60)
                self._stop_event.wait(sleep_time)
                wait_seconds -= sleep_time

            if self._stop_event.is_set():
                break

            try:
                result = self.run_once()
                if not result.get("skipped"):
                    logger.info(
                        f"新闻采集任务已提交: task={result.get('task_id')} "
                        f"days={result.get('days')} sources={result.get('sources') or 'ALL'}"
                    )
            except Exception as e:
                logger.error(f"新闻采集调度执行失败: {e}")

    # ─── 一次采集 ───

    def run_once(self) -> Dict[str, Any]:
        """提交一次后台采集任务（立即返回，不等待执行完成）。"""
        task, already = event_service.submit_refresh(
            days=self.days, sources=self.sources or None
        )
        if already:
            logger.info(
                f"新闻采集：已有 {task.get('kind')} 任务在运行，本轮跳过"
            )
            self.last_result = {
                "skipped": "active_task",
                "active_kind": task.get("kind"),
                "active_task": task.get("task_id"),
            }
            return self.last_result

        self.last_result = {
            "task_id": task["task_id"],
            "days": self.days,
            "sources": self.sources,
        }
        return self.last_result


# 全局单例
event_news_runner = EventNewsRunner()
