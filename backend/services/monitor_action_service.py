#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""盯盘动作计划与动作腿（ActionPlan / ActionLeg）

按第二轮评审 12.5：
- plan_id = {item_id}:{falsified_at}:{rule_version}
- 平仓腿 leg_id = plan_id:close
- 反手腿 leg_id = plan_id:reverse（独立幂等键，避免被平仓腿拦截）
- 平仓达到明确成交条件后再考虑反手；反手数量以实际平仓成交数量为准（Paper），
  Signal 只生成未发送指令并标注 not_sent。
"""
from __future__ import annotations

import json
from typing import Optional

from loguru import logger

from core.settings import settings
from services import monitor_store
from services.execution_adapter import (
    build_intent,
    get_adapter,
    resolve_adapter,
)

TERMINAL_LEG_STATUSES = {"simulated_filled", "filled", "cancelled", "rejected", "failed"}


def _plan_id(item: dict, proof: dict) -> str:
    hyp = proof.get("hypothesis") or {}
    falsified_at = hyp.get("falsified_at") or ""
    version = hyp.get("rule_version") or (proof.get("params") or {}).get("version") or ""
    return f"{item['id']}:{falsified_at}:{version}"


def _insert_leg(plan_id: str, item: dict, leg_type: str, action: str, direction: str,
                lots: int, price: Optional[float], adapter: str) -> tuple[dict, bool]:
    """插入动作腿；返回 (leg, created)。leg_id 唯一约束保证幂等。"""
    leg_id = f"{plan_id}:{leg_type}"
    now = monitor_store.now_str()
    intent = build_intent(item, leg_type, action, direction, lots, price, adapter)
    with monitor_store.db() as conn:
        row = conn.execute("SELECT * FROM monitor_action_legs WHERE leg_id=?", (leg_id,)).fetchone()
        if row:
            return monitor_store.row_to_dict(row), False
        conn.execute(
            "INSERT INTO monitor_action_legs "
            "(leg_id, plan_id, item_id, leg_type, status, action, direction, lots, price, adapter, intent, error, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (leg_id, plan_id, item["id"], leg_type, "intent_created", action, direction,
             int(lots), price, adapter, json.dumps(intent, ensure_ascii=False), "", now, now),
        )
        row = conn.execute("SELECT * FROM monitor_action_legs WHERE leg_id=?", (leg_id,)).fetchone()
    return monitor_store.row_to_dict(row), True


def _apply_result(leg: dict, result: dict) -> dict:
    now = monitor_store.now_str()
    intent = result.get("intent") or json.loads(leg.get("intent") or "{}")
    if result.get("note"):
        intent["note"] = result["note"]
    if result.get("filled_lots") is not None:
        intent["filled_lots"] = int(result["filled_lots"])
    with monitor_store.db() as conn:
        conn.execute(
            "UPDATE monitor_action_legs SET status=?, intent=?, error=?, updated_at=? WHERE leg_id=?",
            (result.get("status") or "failed", json.dumps(intent, ensure_ascii=False),
             str(result.get("error") or "")[:500], now, leg["leg_id"]),
        )
        row = conn.execute("SELECT * FROM monitor_action_legs WHERE leg_id=?", (leg["leg_id"],)).fetchone()
    return monitor_store.row_to_dict(row)


def _refresh_plan_status(plan_id: str) -> None:
    with monitor_store.db() as conn:
        rows = conn.execute(
            "SELECT status FROM monitor_action_legs WHERE plan_id=?", (plan_id,)
        ).fetchall()
        statuses = [row["status"] for row in rows]
        if not statuses:
            return
        if all(status in TERMINAL_LEG_STATUSES for status in statuses):
            plan_status = "failed" if any(s in ("rejected", "failed") for s in statuses) else "completed"
        else:
            plan_status = "active"
        conn.execute("UPDATE monitor_action_plans SET status=? WHERE plan_id=?", (plan_status, plan_id))


def _submit(item: dict, leg: dict, adapter_name: str) -> dict:
    adapter = get_adapter(adapter_name)
    try:
        result = adapter.submit(item, leg)
    except Exception as e:
        logger.exception(f"盯盘动作执行失败 {leg.get('leg_id')}: {e}")
        result = {"status": "failed", "error": str(e)[:300], "intent": json.loads(leg.get("intent") or "{}")}
    return _apply_result(leg, result)


class MonitorActionService:
    """动作计划创建、幂等派发与（模拟）执行。"""

    def __init__(self) -> None:
        monitor_store.init_db()
        self._recover_pending_legs()

    def _recover_pending_legs(self) -> None:
        """服务重启恢复：插入后未完成提交的动作腿不盲目重发，转人工确认。"""
        try:
            with monitor_store.db() as conn:
                rows = conn.execute(
                    "SELECT leg_id, item_id FROM monitor_action_legs WHERE status='intent_created'"
                ).fetchall()
                for row in rows:
                    conn.execute(
                        "UPDATE monitor_action_legs SET status='failed', error=?, updated_at=? WHERE leg_id=?",
                        ("服务重启前动作未完成，请人工确认后重新执行",
                         monitor_store.now_str(), row["leg_id"]),
                    )
                    monitor_store.log_event(
                        row["item_id"], "action_recovered",
                        f"重启恢复：{row['leg_id']} 未完成提交，已转人工",
                        conn,
                    )
        except Exception as e:
            logger.warning(f"盯盘动作重启恢复检查失败（不阻塞启动）: {e}")

    # ------------------------------------------------------------------ 查询

    def has_actions(self, item_id: str) -> bool:
        with monitor_store.db() as conn:
            row = conn.execute(
                "SELECT 1 FROM monitor_action_legs WHERE item_id=? LIMIT 1", (item_id,)
            ).fetchone()
        return row is not None

    def list_plans(self, item_id: str, limit: int = 10) -> list[dict]:
        with monitor_store.db() as conn:
            plans = conn.execute(
                "SELECT * FROM monitor_action_plans WHERE item_id=? ORDER BY created_at DESC LIMIT ?",
                (item_id, int(limit)),
            ).fetchall()
            out = []
            for plan in plans:
                legs = conn.execute(
                    "SELECT * FROM monitor_action_legs WHERE plan_id=? ORDER BY leg_type",
                    (plan["plan_id"],),
                ).fetchall()
                item = monitor_store.row_to_dict(plan)
                item["legs"] = [
                    {
                        **monitor_store.row_to_dict(leg),
                        "intent": json.loads(leg["intent"]) if leg["intent"] else {},
                    }
                    for leg in legs
                ]
                out.append(item)
        return out

    def latest_plan(self, item_id: str) -> Optional[dict]:
        plans = self.list_plans(item_id, limit=1)
        return plans[0] if plans else None

    # ------------------------------------------------------------------ 派发

    def execute_falsified(self, item: dict, proof: dict) -> dict:
        """证伪确认后创建动作计划：平仓腿必建；反手腿按模式与确认状态决定。"""
        hyp = proof.get("hypothesis") or {}
        falsified_at = hyp.get("falsified_at") or ""
        if not falsified_at:
            raise ValueError("证伪时间缺失，无法派发动作")
        adapter_name = resolve_adapter()
        plan_id = _plan_id(item, proof)
        mode = item.get("action_mode") or "notify"
        price = (proof.get("proof_levels") or {}).get("close") or item.get("entry_price")
        lots = int(item.get("lots") or 0)
        direction = item.get("direction") or "long"
        close_action = "CLOSE_LONG" if direction == "long" else "CLOSE_SHORT"

        with monitor_store.db() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO monitor_action_plans "
                "(plan_id, item_id, symbol, contract, falsified_at, rule_version, adapter, mode, status, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (plan_id, item["id"], item["symbol"], item.get("contract") or "",
                 falsified_at, hyp.get("rule_version") or (proof.get("params") or {}).get("version") or "",
                 adapter_name, mode, "active", monitor_store.now_str()),
            )
            plan = monitor_store.row_to_dict(conn.execute(
                "SELECT * FROM monitor_action_plans WHERE plan_id=?", (plan_id,)
            ).fetchone())

        close_leg, created = _insert_leg(
            plan_id, item, "close", close_action, direction, lots, price, adapter_name,
        )
        if created:
            close_leg = _submit(item, close_leg, adapter_name)
            monitor_store.log_event(
                item["id"], "action_close",
                json.dumps({"plan_id": plan_id, "leg": close_leg}, ensure_ascii=False),
            )

        reverse_leg = None
        reverse_mode = item.get("reverse_mode") or "inherit"
        if reverse_mode == "inherit":
            reverse_mode = settings.POSITION_MONITOR_DEFAULT_REVERSE_MODE or "conservative"
        immediate = reverse_mode == "immediate"
        ready = bool((proof.get("action") or {}).get("reverse_ready"))
        close_ok = close_leg.get("status") in ("simulated_filled", "awaiting_confirmation", "filled")
        if mode == "auto_reverse" and (immediate or ready) and close_ok:
            reverse_leg = self._create_reverse(item, proof, plan_id, adapter_name, close_leg)

        _refresh_plan_status(plan_id)
        return {
            "plan": plan,
            "close_leg": close_leg,
            "reverse_leg": reverse_leg,
            "adapter": adapter_name,
            "reverse_waiting": mode == "auto_reverse" and reverse_leg is None,
        }

    def try_reverse(self, item: dict, proof: dict) -> Optional[dict]:
        """等待反手：反向确认满足后补建反手腿（每个计划只建一次）。"""
        if (item.get("action_mode") or "") != "auto_reverse":
            return None
        plan = self.latest_plan(item["id"])
        if not plan:
            return None
        if any(leg["leg_type"] == "reverse" for leg in plan["legs"]):
            return None
        reverse_mode = item.get("reverse_mode") or "inherit"
        if reverse_mode == "inherit":
            reverse_mode = settings.POSITION_MONITOR_DEFAULT_REVERSE_MODE or "conservative"
        if reverse_mode != "immediate" and not (proof.get("action") or {}).get("reverse_ready"):
            return None
        close_leg = next((leg for leg in plan["legs"] if leg["leg_type"] == "close"), None)
        if not close_leg:
            return None
        if plan["adapter"] == "paper" and close_leg.get("status") != "simulated_filled":
            return None
        if plan["adapter"] == "signal" and close_leg.get("status") not in (
            "awaiting_confirmation", "simulated_filled", "filled",
        ):
            return None
        leg = self._create_reverse(item, proof, plan["plan_id"], plan["adapter"], close_leg)
        _refresh_plan_status(plan["plan_id"])
        return leg

    def _create_reverse(self, item: dict, proof: dict, plan_id: str,
                        adapter_name: str, close_leg: dict) -> Optional[dict]:
        # 反手数量以实际平仓成交为依据；Signal 未成交时按声明手数给出指令并标记 not_sent
        close_intent = close_leg.get("intent") or {}
        if isinstance(close_intent, str):
            try:
                close_intent = json.loads(close_intent)
            except Exception:
                close_intent = {}
        filled = close_intent.get("filled_lots")
        lots = int(filled) if filled is not None else int(item.get("lots") or 0)
        if lots <= 0:
            return None
        direction = "short" if (item.get("direction") == "long") else "long"
        action = "OPEN_SHORT" if direction == "short" else "OPEN_LONG"
        price = (proof.get("proof_levels") or {}).get("close") or item.get("entry_price")
        leg, created = _insert_leg(
            plan_id, item, "reverse", action, direction, lots, price, adapter_name,
        )
        if created:
            leg = _submit(item, leg, adapter_name)
            monitor_store.log_event(
                item["id"], "action_reverse",
                json.dumps({"plan_id": plan_id, "leg": leg}, ensure_ascii=False),
            )
        return leg


monitor_action_service = MonitorActionService()
