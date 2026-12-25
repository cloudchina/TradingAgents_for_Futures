#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""执行适配器：一期 Signal / Paper，二期 Live（未实现，强制降级为 Signal）

按第二轮评审 12.4 / 12.5 / 12.6：
- SignalAdapter 只生成可复制的订单意图，状态 waiting_confirmation，明确 not_sent，
  不得映射为「已执行」；
- PaperAdapter 只操作 paper_positions / paper_fills 模拟台账，与真实账户完全隔离；
- LiveBrokerAdapter 二期接入真实交易通道，本期不实现，配置为 live 时自动降级。
"""
from __future__ import annotations

from typing import Optional

from loguru import logger

from core.settings import settings
from services import monitor_store

ACTION_LABELS = {
    "CLOSE_LONG": "平多", "CLOSE_SHORT": "平空",
    "OPEN_LONG": "开多", "OPEN_SHORT": "开空",
}


def build_intent(item: dict, leg_type: str, action: str, direction: str,
                 lots: int, price: Optional[float], adapter: str) -> dict:
    label = ACTION_LABELS.get(action, action)
    contract = item.get("contract") or item.get("symbol")
    mode_text = {
        "signal": "指令（未发送）",
        "paper": "模拟",
    }.get(adapter, adapter)
    return {
        "item_id": item.get("id"),
        "symbol": item.get("symbol"),
        "contract": contract,
        "leg_type": leg_type,
        "action": action,
        "action_label": label,
        "direction": direction,
        "lots": int(lots),
        "price": price,
        "adapter": adapter,
        "not_sent": adapter != "paper",
        "text": f"{label} {int(lots)} 手 {contract}（{mode_text}）",
        "created_at": monitor_store.now_str(),
    }


def resolve_adapter() -> str:
    """全局总闸关闭时一律降级为 signal；live 本期未实现同样降级。"""
    configured = (settings.POSITION_MONITOR_EXECUTION_ADAPTER or "signal").strip().lower()
    if not settings.POSITION_MONITOR_AUTO_EXECUTE_ENABLED:
        return "signal"
    if configured == "paper":
        return "paper"
    if configured == "live":
        logger.warning("POSITION_MONITOR_EXECUTION_ADAPTER=live 尚未实现，本期按 signal 处理")
        return "signal"
    return "signal"


def auto_execute_gate_open() -> bool:
    return bool(settings.POSITION_MONITOR_AUTO_EXECUTE_ENABLED)


def mode_notice() -> dict:
    adapter = resolve_adapter()
    if not auto_execute_gate_open():
        notice = "当前为提醒/指令模式：自动执行总闸关闭，系统只生成提醒与可复制的订单指令，不会真实下单。"
    elif adapter == "paper":
        notice = "当前为模拟（Paper）模式：动作只写入模拟台账，不会真实下单。"
    else:
        notice = "当前为指令（Signal）模式：只生成订单指令，不会真实下单。"
    return {
        "adapter": adapter,
        "auto_execute_enabled": auto_execute_gate_open(),
        "notice": notice,
        "live_available": False,
    }


class SignalAdapter:
    name = "signal"
    is_live = False

    def submit(self, item: dict, leg: dict) -> dict:
        intent = build_intent(
            item, leg["leg_type"], leg["action"], leg.get("direction") or "",
            int(leg.get("lots") or 0), leg.get("price"), self.name,
        )
        return {"status": "awaiting_confirmation", "intent": intent, "error": ""}


class PaperAdapter:
    """模拟台账：平仓只允许平掉已存在的模拟持仓，反手只按实际平掉的数量开仓。"""

    name = "paper"
    is_live = False

    @staticmethod
    def _get_position(conn, symbol: str, contract: str, direction: str) -> Optional[dict]:
        row = conn.execute(
            "SELECT * FROM paper_positions WHERE symbol=? AND contract=? AND direction=?",
            (symbol, contract, direction),
        ).fetchone()
        return monitor_store.row_to_dict(row)

    @staticmethod
    def seed_position(item: dict, price: float) -> Optional[dict]:
        """录入自动执行项时，把用户声明当作一笔模拟持仓（仅 Paper 台账）。"""
        lots = int(item.get("lots") or 0)
        if lots <= 0:
            return None
        with monitor_store.db() as conn:
            row = PaperAdapter._get_position(conn, item["symbol"], item.get("contract") or "", item["direction"])
            if row and int(row["lots"]) > 0:
                return row
            conn.execute(
                "INSERT INTO paper_positions (symbol, contract, direction, lots, avg_price, updated_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(symbol, contract, direction) DO UPDATE SET "
                "lots=excluded.lots, avg_price=excluded.avg_price, updated_at=excluded.updated_at",
                (item["symbol"], item.get("contract") or "", item["direction"], lots, float(price),
                 monitor_store.now_str()),
            )
            conn.execute(
                "INSERT INTO paper_fills (plan_id, leg_id, item_id, symbol, contract, side, direction, lots, price, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("", "", item.get("id") or "", item["symbol"], item.get("contract") or "",
                 "seed", item["direction"], lots, float(price), monitor_store.now_str()),
            )
            return PaperAdapter._get_position(conn, item["symbol"], item.get("contract") or "", item["direction"])

    def submit(self, item: dict, leg: dict) -> dict:
        if leg["leg_type"] == "close":
            return self._close(item, leg)
        return self._open(item, leg)

    def _close(self, item: dict, leg: dict) -> dict:
        direction = item.get("direction") or "long"
        price = float(leg.get("price") or 0)
        want = int(leg.get("lots") or 0)
        with monitor_store.db() as conn:
            row = self._get_position(conn, item["symbol"], item.get("contract") or "", direction)
            available = int(row["lots"]) if row else 0
            if available <= 0:
                return {"status": "rejected", "intent": build_intent(
                    item, "close", leg["action"], direction, want, price, self.name),
                    "error": "模拟台账中没有可平持仓"}
            lots = min(want, available)
            left = available - lots
            if left > 0:
                conn.execute(
                    "UPDATE paper_positions SET lots=?, updated_at=? WHERE symbol=? AND contract=? AND direction=?",
                    (left, monitor_store.now_str(), item["symbol"], item.get("contract") or "", direction),
                )
            else:
                conn.execute(
                    "DELETE FROM paper_positions WHERE symbol=? AND contract=? AND direction=?",
                    (item["symbol"], item.get("contract") or "", direction),
                )
            conn.execute(
                "INSERT INTO paper_fills (plan_id, leg_id, item_id, symbol, contract, side, direction, lots, price, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (leg["plan_id"], leg["leg_id"], item.get("id") or "", item["symbol"],
                 item.get("contract") or "", "close", direction, lots, price, monitor_store.now_str()),
            )
        intent = build_intent(item, "close", leg["action"], direction, lots, price, self.name)
        note = f"模拟平仓 {lots} 手" + (f"（可平仅 {available} 手，已按可平数量成交）" if lots < want else "")
        return {"status": "simulated_filled", "intent": intent, "error": "", "note": note,
                "filled_lots": lots}

    def _open(self, item: dict, leg: dict) -> dict:
        direction = "short" if (item.get("direction") == "long") else "long"
        price = float(leg.get("price") or 0)
        lots = int(leg.get("lots") or 0)
        if lots <= 0:
            return {"status": "rejected", "intent": build_intent(
                item, "reverse", leg["action"], direction, lots, price, self.name),
                "error": "反手手数无效"}
        with monitor_store.db() as conn:
            row = self._get_position(conn, item["symbol"], item.get("contract") or "", direction)
            old_lots = int(row["lots"]) if row else 0
            old_price = float(row["avg_price"]) if row else 0.0
            new_lots = old_lots + lots
            avg = ((old_price * old_lots) + (price * lots)) / new_lots if new_lots else price
            conn.execute(
                "INSERT INTO paper_positions (symbol, contract, direction, lots, avg_price, updated_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(symbol, contract, direction) DO UPDATE SET "
                "lots=excluded.lots, avg_price=excluded.avg_price, updated_at=excluded.updated_at",
                (item["symbol"], item.get("contract") or "", direction, new_lots, avg,
                 monitor_store.now_str()),
            )
            conn.execute(
                "INSERT INTO paper_fills (plan_id, leg_id, item_id, symbol, contract, side, direction, lots, price, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (leg["plan_id"], leg["leg_id"], item.get("id") or "", item["symbol"],
                 item.get("contract") or "", "open", direction, lots, price, monitor_store.now_str()),
            )
        intent = build_intent(item, "reverse", leg["action"], direction, lots, price, self.name)
        return {"status": "simulated_filled", "intent": intent, "error": "",
                "note": f"模拟反手开{direction} {lots} 手", "filled_lots": lots}


def get_adapter(name: str):
    if name == "paper":
        return PaperAdapter()
    return SignalAdapter()
