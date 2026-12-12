"""事件盘中提醒调度（默认每 60 分钟）

配合「每小时拉数据」的节奏：在日盘 09:00-15:00、夜盘 21:00-02:30 检查当日事件的
映射品种是否出现达到阈值的盘中波动；命中则提前提升事件强度，并写入提醒表供前端弹窗。

非交易时段由 event_service.check_intraday 内部直接跳过，不会发起行情请求。
与其它调度器同构：daemon 线程 + Event 分段等待，不依赖 schedule 库。
"""
from __future__ import annotations

import threading
from typing import Optional

from loguru import logger

from core.settings import settings
from services.event_service import event_service


class EventAlertRunner:
    """盘中事件强度检查 + 提醒生成。"""

    def __init__(self, interval_minutes: Optional[int] = None):
        self.interval_minutes = max(
            1, int(interval_minutes or settings.EVENT_ALERT_INTERVAL_MINUTES)
        )
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._running = False
        self.last_result = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="event-alert"
        )
        self._thread.start()
        logger.info(f"事件盘中提醒已启动: 每 {self.interval_minutes} 分钟")

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()

    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    def run_once(self):
        result = event_service.check_intraday()
        self.last_result = result
        return result

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                result = self.run_once()
                if result.get("triggered"):
                    logger.info(
                        f"事件盘中提醒: 触发 {result['triggered']} 个，"
                        f"新增提醒 {result.get('alerts', 0)} 条"
                    )
            except Exception as e:
                logger.error(f"事件盘中检查失败: {e}")
            self._stop_event.wait(self.interval_minutes * 60)


event_alert_runner = EventAlertRunner()
