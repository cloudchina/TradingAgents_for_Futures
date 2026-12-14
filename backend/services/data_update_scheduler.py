"""数据更新每日定时调度（默认 19:00）

为什么逐模块调用 submit_update，而不是 submit_bulk_update(resume=True)：
- 批量更新的 resume 只判断「该品种是否已有任意历史数据」（bulk_update_service.already_done），
  首次全量完成后每天都会整批跳过，无法完成每日增量；
- 单模块 submit_update 走 Updater.update_to_date 的「只补缺失日期」增量逻辑，
  且与手动更新共用 data_task_service 的单任务锁，避免两路并发打满数据源。

时间线（默认）：19:00 数据更新（增量）→ 19:30 趋势关键位置刷新 → 20:00 AI 定时分析（需手动启用）。
与其它调度器同构：daemon 线程 + Event 分段等待，不依赖 schedule 库。
"""
from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from loguru import logger

from core.settings import settings
from services.data_service import MODULE_CONFIG
from services.data_task_service import data_task_service


class ScheduledDataUpdateRunner:
    """每日定时按模块串行执行增量数据更新。"""

    def __init__(self, schedule_time: Optional[str] = None):
        self.schedule_time = schedule_time or settings.DATA_UPDATE_SCHEDULE_TIME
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
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="data-update-schedule"
        )
        self._thread.start()
        logger.info(f"数据更新定时调度已启动: 每天 {self.schedule_time}")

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
                if not (0 <= hour <= 23 and 0 <= minute <= 59):
                    raise ValueError
            except Exception:
                logger.error(
                    f"数据更新调度时间配置非法: {self.schedule_time}，按 19:00 处理"
                )
                hour, minute = 19, 0

            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)

            wait_seconds = (target - now).total_seconds()
            logger.info(
                f"下次数据更新: {target.strftime('%Y-%m-%d %H:%M')} "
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
                logger.error(f"数据更新定时任务执行失败: {e}")

    def _on_trigger(self) -> Dict[str, Any]:
        today = date.today().isoformat()
        if self._last_run_date == today:
            logger.info(f"数据更新 {today} 已执行过，跳过重复触发")
            return {"skipped": "already_run_today", "date": today}
        result = self.run_once(target_date=today)
        self._last_run_date = today
        return result

    # ─── 一次完整更新 ───

    def run_once(
        self,
        target_date: Optional[str] = None,
        modules: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """串行执行各模块增量更新（定时触发与手工调用共用）。"""
        target_date = target_date or date.today().isoformat()
        module_keys = modules or list(MODULE_CONFIG.keys())
        results: Dict[str, Any] = {"date": target_date, "modules": {}}
        logger.info(f"数据更新定时任务开始: date={target_date}, modules={module_keys}")

        for module_key in module_keys:
            if self._stop_event.is_set():
                results["modules"][module_key] = {"status": "stopped"}
                break

            task, already = data_task_service.submit_update(
                module_key, target_date=target_date
            )
            if already:
                # 有手动/其它任务占用单任务锁，不排队，剩余模块等次日增量补齐
                logger.warning(
                    f"数据更新调度：已有任务在运行"
                    f"（{task.get('module_name') or task.get('module_key')}），"
                    f"本轮在 {module_key} 处提前结束"
                )
                results["modules"][module_key] = {
                    "status": "skipped_active_task",
                    "active_task": task.get("task_id"),
                }
                break

            final = self._wait_task(task["task_id"])
            results["modules"][module_key] = final
            logger.info(f"数据更新调度: {module_key} -> {final.get('status')}")
            if final.get("status") == "timeout":
                logger.error(
                    f"数据更新调度: {module_key} 超时，终止本轮（缺失部分由次日增量补齐）"
                )
                break

        results["finished_at"] = datetime.now().isoformat(timespec="seconds")
        self.last_result = results
        return results

    def _wait_task(
        self,
        task_id: str,
        poll_seconds: float = 5.0,
        timeout_seconds: float = 4 * 3600,
    ) -> Dict[str, Any]:
        """等待单个模块任务结束（受停止信号与超时保护）。"""
        started = time.monotonic()
        while not self._stop_event.is_set():
            task = data_task_service.get(task_id)
            if task is None:
                return {"task_id": task_id, "status": "unknown"}
            if task.get("status") not in ("pending", "running"):
                return {
                    "task_id": task_id,
                    "status": task.get("status"),
                    "message": task.get("message") or "",
                    "failed_symbols": task.get("failed_symbols") or [],
                }
            if time.monotonic() - started > timeout_seconds:
                return {"task_id": task_id, "status": "timeout"}
            self._stop_event.wait(poll_seconds)
        return {"task_id": task_id, "status": "stopped"}


# 全局单例
data_update_schedule_runner = ScheduledDataUpdateRunner()
