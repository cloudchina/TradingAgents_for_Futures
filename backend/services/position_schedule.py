"""趋势关键位置定时刷新（默认每日 19:30）

为什么独立成线程而不是并进 AI 定时分析：
- 位置判断只依赖 akshare 日K/60分钟K，耗时约 2~3 分钟；AI 分析链路长、失败点多，
  两者耦合会出现「分析失败 → 位置页当天也不更新」；
- 19:30 前数据更新（默认 19:00）已跑完，避开同时占用 akshare，也仍在分析前完成；
- 页面可独立于分析打开，快照独立落盘，分析侧只需复用当天快照。

与 ScheduledBackfillRunner 同构：daemon 线程 + Event 分段等待，不依赖 schedule 库。
"""
from __future__ import annotations

import threading
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional

from loguru import logger

from core.settings import settings
from services.position_service import position_service


class ScheduledPositionRunner:
    """每日定时刷新趋势关键位置快照。"""

    def __init__(self, schedule_time: Optional[str] = None):
        self.schedule_time = schedule_time or settings.POSITION_SCHEDULE_TIME
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._running = False
        self._last_run_date: Optional[str] = None
        self.last_result: Optional[Dict[str, Any]] = None

    # ─── 生命周期 ───

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="position-schedule")
        self._thread.start()
        logger.info(f"趋势关键位置定时刷新已启动: 每天 {self.schedule_time}")

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()

    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    # ─── 主循环 ───

    def _run(self) -> None:
        while not self._stop_event.is_set():
            now = datetime.now()
            try:
                hour, minute = (int(x) for x in str(self.schedule_time).split(":"))
            except Exception:
                logger.error(f"趋势关键位置刷新时间配置非法: {self.schedule_time}，按 19:30 处理")
                hour, minute = 19, 30

            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if now >= target:
                target = (now + timedelta(days=1)).replace(
                    hour=hour, minute=minute, second=0, microsecond=0
                )

            wait_seconds = (target - now).total_seconds()
            logger.info(
                f"下次趋势关键位置刷新: {target.strftime('%Y-%m-%d %H:%M')} "
                f"(等待 {wait_seconds / 3600:.1f} 小时)"
            )

            while wait_seconds > 0 and not self._stop_event.is_set():
                sleep_time = min(wait_seconds, 60)
                self._stop_event.wait(sleep_time)
                wait_seconds -= sleep_time

            if self._stop_event.is_set():
                break

            try:
                self._on_trigger()
            except Exception as e:
                logger.error(f"趋势关键位置定时刷新失败: {e}")

    def _on_trigger(self) -> Dict[str, Any]:
        today = date.today().isoformat()
        if self._last_run_date == today:
            logger.info(f"趋势关键位置 {today} 已刷新过，跳过重复触发")
            return {"skipped": "already_run_today", "date": today}
        result = self.run_once()
        self._last_run_date = today
        return result

    def run_once(self) -> Dict[str, Any]:
        """立即执行一次全量刷新（定时触发与手工调用共用）。"""
        logger.info("趋势关键位置定时刷新开始 ...")
        payload = position_service.refresh(fetch=True)
        self.last_result = payload
        logger.info(
            f"趋势关键位置定时刷新完成: {payload.get('stats')}，"
            f"失败 {len(payload.get('failed') or {})} 个"
        )
        # 收盘后事件：刷新完成后补扫一次人工盯盘（复用刚拉取的行情，不再联网）
        try:
            from services.position_monitor_scheduler import position_monitor_scheduler

            position_monitor_scheduler.evaluate_after_close()
        except Exception as e:
            logger.error(f"刷新后盯盘补扫失败（不影响位置刷新）: {e}")
        return payload


position_schedule_runner = ScheduledPositionRunner()
