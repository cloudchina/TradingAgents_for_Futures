#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""盯盘提醒：后端持久化 + 站内轮询 + 邮件异步发送（带重试与发送状态）

按第二轮评审 12.12 / R35：
- 提醒先落库，前端轮询只负责展示，页面关闭也不丢失；
- 邮件使用独立线程发送，失败重试并记录 delivery_status / attempt_count；
- 提醒去重与动作去重分离：同一 alert_key 只写一条提醒，不代表动作只执行一次。
"""
from __future__ import annotations

import threading
from typing import Optional

from loguru import logger

from core.settings import settings
from modules.trend_proof import DIRECTION_LABELS, TIMEFRAME_LABELS
from services import monitor_store
from services.email_service import email_service

LEVEL_LABELS = {
    "falsified": "已证伪",
    "falsified_late": "迟到证伪",
    "weakened": "预警",
    "provisional": "盘中预警",
    "data_stale": "数据异常",
    "contract_mismatch": "合约变化",
    "action_failed": "执行失败",
}

MAX_EMAIL_RETRY = 3


def _channels() -> set[str]:
    raw = (settings.POSITION_MONITOR_ALERT_CHANNELS or "inapp").replace("；", ",")
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def _detail_lines(item: dict, proof: dict) -> list[str]:
    hyp = proof.get("hypothesis") or {}
    action = proof.get("action") or {}
    levels = proof.get("proof_levels") or {}
    tf_label = TIMEFRAME_LABELS.get(hyp.get("timeframe"), hyp.get("timeframe") or "-")
    direction_label = DIRECTION_LABELS.get(hyp.get("direction"), hyp.get("direction") or "-")
    lines = [
        f"品种：{item.get('symbol')} {item.get('name') or ''}（{item.get('contract') or '未绑定合约'}）",
        f"人工方向：{DIRECTION_LABELS.get(item.get('direction'), item.get('direction'))}"
        f"｜证伪周期：{tf_label}",
        f"假设状态：{LEVEL_LABELS.get(proof.get('status'), proof.get('status'))}"
        f"（证据强度 {proof.get('evidence_strength') or '-'}）",
    ]
    triggered = [
        c.get("label") for c in (proof.get("checks") or [])
        if c.get("triggered") and c.get("hard")
    ]
    if triggered:
        lines.append("触发证据：" + "、".join(triggered))
    if action:
        lines.append(f"建议动作：{action.get('label')}（{action.get('execution') or ''}）")
        reasons = action.get("reason") or []
        if reasons:
            lines.append("判断依据：" + "；".join(str(r) for r in reasons[:4]))
    if levels:
        lines.append(
            f"当前收盘 {levels.get('close')}｜20EMA {levels.get('ema20')}"
            f"｜距20EMA {(levels.get('ema20_dist_pct') or 0):+.2f}%"
        )
    as_of = proof.get("as_of") or {}
    if as_of:
        lines.append(f"数据截至：日K {as_of.get('daily') or '-'}｜小时K {as_of.get('hourly') or '-'}")
    if proof.get("provisional_warning"):
        lines.append("提示：盘中未收盘价越过20EMA，仅预警，收盘确认后才写入证伪")
    return lines


class MonitorNotificationService:
    """提醒写入、查询、已读与邮件派发。"""

    # ------------------------------------------------------------------ 写入

    def create_alert(self, item: dict, proof: dict, level: str,
                     action_code: str = "", alert_key: str = "",
                     late: bool = False, title: str = "", detail: str = "") -> Optional[dict]:
        hyp = proof.get("hypothesis") or {}
        if level in ("falsified", "falsified_late"):
            level = "falsified_late" if late else "falsified"
        if not title:
            tf_label = TIMEFRAME_LABELS.get(hyp.get("timeframe"), hyp.get("timeframe") or "人工")
            direction_label = DIRECTION_LABELS.get(item.get("direction"), item.get("direction") or "")
            prefix = LEVEL_LABELS.get(level, level)
            title = f"[{prefix}] {item.get('symbol')} {item.get('name') or ''} {direction_label}盯盘（{tf_label}）"
        if not detail:
            detail = "\n".join(_detail_lines(item, proof))
        if not alert_key:
            bar_time = hyp.get("falsified_at") or hyp.get("last_eval_date") or monitor_store.now_str()
            alert_key = f"{item['id']}:{level}:{bar_time}:{action_code or 'NA'}"

        now = monitor_store.now_str()
        with monitor_store.db() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO monitor_alerts "
                "(item_id, symbol, direction, timeframe, level, action_code, title, detail, alert_key, "
                " delivery_status, attempt_count, last_attempt_at, delivered_at, email_status, read_at, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (item["id"], item.get("symbol"), item.get("direction"),
                 hyp.get("timeframe") or item.get("resolved_timeframe"), level, action_code,
                 title, detail, alert_key, "pending", 0, "", "", "pending", "", now),
            )
            created = cur.rowcount > 0
            row = conn.execute(
                "SELECT * FROM monitor_alerts WHERE alert_key=?", (alert_key,)
            ).fetchone()
        if not created:
            return None
        alert = monitor_store.row_to_dict(row)
        self._mark_inapp_delivery(alert["id"])
        if "email" in _channels():
            threading.Thread(
                target=self._send_email, args=(alert["id"], title, detail),
                daemon=True, name=f"monitor-alert-email-{alert['id']}",
            ).start()
        else:
            self._update_delivery(alert["id"], email_status="disabled", delivery_status="inapp")
        return alert

    def _mark_inapp_delivery(self, alert_id: int) -> None:
        # 站内提醒已持久化即视为已投递（前端轮询负责展示）
        self._update_delivery(alert_id, delivery_status="inapp")

    # ------------------------------------------------------------------ 邮件

    def _send_email(self, alert_id: int, subject: str, body: str) -> None:
        if not email_service.available:
            self._update_delivery(alert_id, email_status="unavailable", delivery_status="inapp",
                                  attempts=1)
            logger.warning("SMTP 未配置，盯盘提醒仅保留站内提醒")
            return
        last_error = ""
        for attempt in range(1, MAX_EMAIL_RETRY + 1):
            ok = email_service.send_text(subject=f"[期货盯盘] {subject}", body=body)
            if ok:
                self._update_delivery(
                    alert_id, email_status="sent", delivery_status="delivered",
                    attempts=attempt, delivered=True,
                )
                return
            last_error = "send_text failed"
            logger.warning(f"盯盘提醒邮件第 {attempt} 次发送失败 alert={alert_id}")
        self._update_delivery(alert_id, email_status=f"failed:{last_error}",
                              delivery_status="partial", attempts=MAX_EMAIL_RETRY)

    @staticmethod
    def _update_delivery(alert_id: int, email_status: Optional[str] = None,
                         delivery_status: Optional[str] = None,
                         attempts: Optional[int] = None,
                         delivered: bool = False) -> None:
        now = monitor_store.now_str()
        sets, args = [], []
        if email_status is not None:
            sets.append("email_status=?")
            args.append(email_status)
        if delivery_status is not None:
            sets.append("delivery_status=?")
            args.append(delivery_status)
        if attempts is not None:
            sets.append("attempt_count=attempt_count+?")
            args.append(int(attempts))
            sets.append("last_attempt_at=?")
            args.append(now)
        if delivered:
            sets.append("delivered_at=?")
            args.append(now)
        if not sets:
            return
        args.append(alert_id)
        with monitor_store.db() as conn:
            conn.execute(f"UPDATE monitor_alerts SET {', '.join(sets)} WHERE id=?", args)

    # ------------------------------------------------------------------ 查询

    def list_alerts(self, unread_only: bool = True, limit: int = 20) -> dict:
        where = "WHERE read_at=''" if unread_only else ""
        with monitor_store.db() as conn:
            rows = conn.execute(
                f"SELECT * FROM monitor_alerts {where} ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
            unread = conn.execute(
                "SELECT COUNT(*) AS n FROM monitor_alerts WHERE read_at=''"
            ).fetchone()["n"]
        return {"unread": int(unread), "alerts": [monitor_store.row_to_dict(r) for r in rows]}

    def mark_read(self, ids: Optional[list[int]] = None, item_id: Optional[str] = None) -> dict:
        now = monitor_store.now_str()
        with monitor_store.db() as conn:
            if ids:
                placeholders = ",".join("?" for _ in ids)
                cur = conn.execute(
                    f"UPDATE monitor_alerts SET read_at=? WHERE read_at='' AND id IN ({placeholders})",
                    [now, *ids],
                )
            elif item_id:
                cur = conn.execute(
                    "UPDATE monitor_alerts SET read_at=? WHERE read_at='' AND item_id=?",
                    (now, item_id),
                )
            else:
                cur = conn.execute("UPDATE monitor_alerts SET read_at=? WHERE read_at=''", (now,))
            return {"updated": int(cur.rowcount or 0)}

    def alerts_for_item(self, item_id: str, limit: int = 10) -> list[dict]:
        with monitor_store.db() as conn:
            rows = conn.execute(
                "SELECT * FROM monitor_alerts WHERE item_id=? ORDER BY id DESC LIMIT ?",
                (item_id, int(limit)),
            ).fetchall()
        return [monitor_store.row_to_dict(row) for row in rows]


monitor_notification_service = MonitorNotificationService()
