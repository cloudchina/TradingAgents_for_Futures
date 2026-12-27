#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人工定向盯盘服务

用户声明「某品种做多/做空」，系统只做假设的证伪监督者：复用 trend_proof 的
20EMA 收盘突破 + 长影线簇规则，证伪后按配置提醒或生成/模拟动作。

按第二轮评审落地：
- MonitorItem 与真实账户持仓分离（intended_direction / lots 仅是声明与指令数量）；
- 成立时点取录入后第一根完整收盘 K，不追溯历史（R13）；
- 数据健康独立于证伪状态，数据异常不改状态、不派发动作（R32）；
- 盯盘状态、动作状态、订单状态分开（R27）；
- 合约变化暂停自动动作并提醒（R31）；
- 策略字段变更归档旧版本，不直接覆盖（R36）。
"""
from __future__ import annotations

import json
import uuid
from dataclasses import fields
from datetime import datetime
from typing import Optional

import pandas as pd
from loguru import logger

from core.settings import settings
from modules.position_judge import (
    Params,
    add_indicators,
    check_period_alignment,
    classify_timeframe,
    judge_prepared,
    prepare_kline,
)
from modules.trend_proof import (
    TIMEFRAME_LABELS,
    ProofParams,
    closed_bars,
    evaluate_hypothesis,
    first_closed_bar_after,
    unclosed_bars,
)
from services import monitor_store
from services.commodity_service import commodity_service
from services.execution_adapter import PaperAdapter, auto_execute_gate_open, mode_notice
from services.monitor_action_service import monitor_action_service
from services.monitor_notification_service import monitor_notification_service
from services.position_service import position_service

FROZEN_STATUSES = ("disabled", "expired", "acknowledged")
STRATEGY_FIELDS = ("direction", "timeframe", "contract")
STATUS_RANK = {
    "falsified": 0, "wait_reverse": 1, "weakened": 2, "watching": 3,
    "expired": 4, "acknowledged": 5, "disabled": 6,
}
DIRECTION_INPUT = {
    "long": "long", "short": "short", "多": "long", "空": "short",
    "做多": "long", "做空": "short", "偏多": "long", "偏空": "short",
}
DATA_ERROR_LABELS = {
    "misaligned": "日K/小时K不同步",
    "unavailable": "行情不可用",
    "stale": "数据过期",
    "delayed": "数据延迟",
    "pending": "等待首根K线",
    "healthy": "正常",
}


class DataSyncError(RuntimeError):
    """日K与小时K不同步，本次评估失败。"""


def _norm_direction(value: str) -> str:
    key = str(value or "").strip().lower()
    if key not in DIRECTION_INPUT:
        raise ValueError(f"不支持的方向: {value}（可选 long/short，或 做多/做空）")
    return DIRECTION_INPUT[key]


def _now() -> str:
    return monitor_store.now_str()


def _parse_time(text: str) -> Optional[datetime]:
    try:
        return datetime.strptime(str(text), "%Y-%m-%d %H:%M:%S")
    except Exception:
        try:
            return datetime.fromisoformat(str(text))
        except Exception:
            return None


class PositionMonitorService:
    """人工盯盘项 CRUD、预检、证伪评估与动作派发。"""

    def __init__(self) -> None:
        self.params = Params()
        self.proof_params = ProofParams()
        monitor_store.init_db()

    # ------------------------------------------------------------------ 行转换

    def _effective_data_status(self, item: dict) -> str:
        status = item.get("data_status") or "pending"
        if status in ("misaligned", "unavailable", "stale", "pending"):
            return status
        # 已确认/已关闭/已过期或不再轮询的证伪项，不按时间衰减标记延迟
        if item.get("status") in ("acknowledged", "expired", "disabled"):
            return status
        if item.get("status") == "falsified" and item.get("action_mode") != "auto_reverse":
            return status
        last = _parse_time(item.get("last_successful_fetch_at") or "")
        if last is None:
            return "pending"
        minutes = (datetime.now() - last).total_seconds() / 60
        stale_minutes = int(settings.POSITION_MONITOR_STALE_MINUTES or 30)
        if minutes > stale_minutes * 3:
            return "stale"
        if minutes > stale_minutes:
            return "delayed"
        return "healthy"

    def _item_from_row(self, row, include_alerts: bool = False) -> dict:
        item = monitor_store.row_to_dict(row)
        for key in ("hypothesis", "proof_params_snapshot"):
            raw = item.get(key)
            try:
                item[key] = json.loads(raw) if raw else {}
            except Exception:
                item[key] = {}
        raw_proof = item.get("last_proof")
        try:
            item["last_proof"] = json.loads(raw_proof) if raw_proof else None
        except Exception:
            item["last_proof"] = None
        item["counter_system"] = bool(item.get("counter_system"))
        item["contract_mismatch"] = bool(item.get("contract_mismatch"))
        item["data_status_label"] = DATA_ERROR_LABELS.get(
            self._effective_data_status(item), item.get("data_status") or ""
        )
        item["effective_data_status"] = self._effective_data_status(item)
        item["plans"] = monitor_action_service.list_plans(item["id"], limit=3)
        if include_alerts:
            item["alerts"] = monitor_notification_service.alerts_for_item(item["id"], limit=10)
            item["events"] = monitor_store.list_events(item["id"], limit=30)
            item["paper_positions"] = self._paper_positions(item["symbol"])
        return item

    @staticmethod
    def _paper_positions(symbol: str) -> list[dict]:
        with monitor_store.db() as conn:
            rows = conn.execute(
                "SELECT * FROM paper_positions WHERE symbol=? ORDER BY direction", (symbol,)
            ).fetchall()
        return [monitor_store.row_to_dict(row) for row in rows]

    # ------------------------------------------------------------------ 预检

    def precheck(self, symbol: str, direction: str, timeframe: str = "auto") -> dict:
        symbol = str(symbol or "").strip().upper()
        if not symbol:
            raise ValueError("品种不能为空")
        direction = _norm_direction(direction)
        timeframe = timeframe if timeframe in ("auto", "daily", "hourly") else "auto"
        commodity = commodity_service.get_commodity(symbol)
        if not commodity:
            raise ValueError(f"未配置的品种: {symbol}")
        name = commodity.get("name") or symbol
        try:
            daily, hourly = position_service.ensure_data(symbol, fetch=False)
        except Exception as e:
            raise ValueError(
                f"该品种暂无可用的本地行情缓存（{str(e)[:120]}），"
                f"请先在「全品种快照」刷新后再录入"
            )
        sync = check_period_alignment(daily, hourly)
        if not sync["ok"]:
            raise ValueError(f"日K/60分钟K 数据不同步：{sync['reason']}，请先刷新行情")

        daily_ind = add_indicators(prepare_kline(daily, "date"), self.params)
        hourly_ind = add_indicators(prepare_kline(hourly, "datetime"), self.params)
        daily_trend = classify_timeframe(daily_ind, "date", self.params) \
            if len(daily_ind) >= self.params.min_bars else None
        hourly_trend = classify_timeframe(hourly_ind, "datetime", self.params) \
            if len(hourly_ind) >= self.params.min_bars else None
        d_trend = daily_trend["trend"] if daily_trend else "数据不足"
        h_trend = hourly_trend["trend"] if hourly_trend else "数据不足"
        want = "多头" if direction == "long" else "空头"

        unresolved = False
        resolved = "daily"
        if daily_trend is None or hourly_trend is None:
            unresolved = True
            reason = "日K或小时K不足 60 根，无法解析证伪周期"
        elif timeframe != "auto":
            resolved = timeframe
            reason = "用户手动指定证伪周期"
        elif d_trend == want:
            resolved = "daily"
            reason = "日K趋势与人工方向一致"
        elif d_trend == "震荡" and h_trend == want:
            resolved = "hourly"
            reason = "日K震荡、小时K趋势与人工方向一致"
        elif d_trend in ("多头", "空头"):
            resolved = "daily"
            reason = "日K趋势与人工方向相反（逆系统，仅提示，不禁止录入）"
        elif h_trend in ("多头", "空头"):
            resolved = "daily"
            reason = "日K震荡、小时K与人工方向相反（逆系统，仅提示）"
        else:
            unresolved = True
            reason = "日K与小时K均为震荡，无法自动解析证伪周期，请手动选择日线或小时线"

        resolved_trend = d_trend if resolved == "daily" else h_trend
        counter_system = bool(resolved_trend in ("多头", "空头") and resolved_trend != want)

        now = datetime.now()
        daily_closed = closed_bars(daily_ind, "daily", "date", now, self.proof_params)
        hourly_closed = closed_bars(hourly_ind, "hourly", "datetime", now, self.proof_params)
        tf_closed = daily_closed if resolved == "daily" else hourly_closed
        near_falsification = ""
        close_resolved = None
        ema20_resolved = None
        if not unresolved and len(tf_closed):
            last = tf_closed.iloc[-1]
            close_resolved = float(last["close"])
            ema20_resolved = float(last["ema20"])
            tol = self.proof_params.break_tol_pct / 100
            tf_label = TIMEFRAME_LABELS.get(resolved, resolved)
            if direction == "long" and close_resolved < ema20_resolved * (1 - tol):
                near_falsification = (
                    f"录入时收盘已在{tf_label}20EMA下方，"
                    f"下一根有效K仍满足硬证伪条件时将立即触发"
                )
            elif direction == "short" and close_resolved > ema20_resolved * (1 + tol):
                near_falsification = (
                    f"录入时收盘已在{tf_label}20EMA上方，"
                    f"下一根有效K仍满足硬证伪条件时将立即触发"
                )

        if resolved == "daily":
            arming_note = (
                "日K假设从今日15:00收盘后的日K开始起算"
                if now.hour < self.proof_params.daily_close_hour
                else "日K假设从下一交易日收盘后的日K开始起算"
            )
        else:
            arming_note = "小时K假设从录入后下一根已结束的小时K开始起算"

        data_note = ""
        try:
            daily_last_date = pd.to_datetime(sync.get("daily_last")).date()
            lag_days = (now.date() - daily_last_date).days
            if lag_days > 4:
                data_note = (
                    f"行情缓存截至 {sync.get('daily_last')}（已滞后 {lag_days} 天），"
                    f"录入后将等待更新后的第一根已收盘K线，建议先刷新行情"
                )
        except Exception:
            data_note = ""

        def _ema_of(trend: Optional[dict]) -> Optional[float]:
            return (trend or {}).get("ema", {}).get("ema20")

        return {
            "symbol": symbol,
            "name": name,
            "contract": commodity_service.get_dominant_contract(symbol) or f"{symbol}0",
            "direction": direction,
            "requested_timeframe": timeframe,
            "resolved_timeframe": resolved,
            "resolve_reason": reason,
            "timeframe_unresolved": unresolved,
            "daily_trend": d_trend,
            "hourly_trend": h_trend,
            "daily_time": (daily_trend or {}).get("time"),
            "hourly_time": (hourly_trend or {}).get("time"),
            "close_daily": (daily_trend or {}).get("close"),
            "close_hourly": (hourly_trend or {}).get("close"),
            "ema20_daily": _ema_of(daily_trend),
            "ema20_hourly": _ema_of(hourly_trend),
            "dist_ema20_daily_pct": ((daily_trend or {}).get("ema") or {}).get("dist_ema20_pct"),
            "dist_ema20_hourly_pct": ((hourly_trend or {}).get("ema") or {}).get("dist_ema20_pct"),
            "close_resolved": close_resolved,
            "ema20_resolved": ema20_resolved,
            "counter_system": counter_system,
            "counter_note": (
                f"人工方向与系统{resolved_trend}趋势相反，请确认后再录入" if counter_system else ""
            ),
            "near_falsification": near_falsification,
            "arming_note": arming_note,
            "data_note": data_note,
            "data": {
                "synced": sync["ok"],
                "sync_reason": sync.get("reason") or "",
                "daily_last": sync.get("daily_last"),
                "hourly_last": sync.get("hourly_last"),
            },
            "mode_notice": mode_notice(),
        }

    # ------------------------------------------------------------------ CRUD

    def list_items(self, include_deleted: bool = False) -> list[dict]:
        where = "" if include_deleted else "WHERE deleted_at=''"
        with monitor_store.db() as conn:
            rows = conn.execute(
                f"SELECT * FROM monitor_items {where} ORDER BY created_at DESC"
            ).fetchall()
        items = [self._item_from_row(row) for row in rows]
        items.sort(key=lambda i: (
            STATUS_RANK.get(i.get("status"), 9),
            -(i.get("version") or 1),
            i.get("symbol") or "",
        ))
        return items

    def get_item(self, item_id: str, include_alerts: bool = True) -> dict:
        with monitor_store.db() as conn:
            row = conn.execute(
                "SELECT * FROM monitor_items WHERE id=?", (item_id,)
            ).fetchone()
        if row is None:
            raise ValueError(f"盯盘项不存在: {item_id}")
        return self._item_from_row(row, include_alerts=include_alerts)

    def create_item(self, payload: dict) -> dict:
        symbol = str(payload.get("symbol") or "").strip().upper()
        direction = _norm_direction(payload.get("direction"))
        timeframe = str(payload.get("timeframe") or "auto").strip().lower()
        if timeframe not in ("auto", "daily", "hourly"):
            raise ValueError(f"不支持的证伪周期: {timeframe}")
        pre = self.precheck(symbol, direction, timeframe)
        if pre["timeframe_unresolved"]:
            raise ValueError(pre["resolve_reason"])

        action_mode = str(payload.get("action_mode") or settings.POSITION_MONITOR_DEFAULT_ACTION_MODE or "notify")
        if action_mode not in ("notify", "auto_close", "auto_reverse"):
            raise ValueError(f"不支持的动作模式: {action_mode}")
        reverse_mode = str(payload.get("reverse_mode") or "inherit")
        if reverse_mode not in ("inherit", "conservative", "immediate"):
            raise ValueError(f"不支持的反手策略: {reverse_mode}")
        try:
            lots = int(payload.get("lots") or 0)
        except (TypeError, ValueError):
            raise ValueError("手数必须是整数")
        if lots < 0:
            raise ValueError("手数不能为负数")
        entry_price = payload.get("entry_price")
        if entry_price in ("", None):
            entry_price = None
        else:
            try:
                entry_price = float(entry_price)
            except (TypeError, ValueError):
                raise ValueError("入场价必须是数字")

        downgrade_reason = ""
        if action_mode != "notify" and lots <= 0:
            action_mode = "notify"
            downgrade_reason = "自动执行需要填写手数（手数缺失或为 0），已降级为仅提醒"

        contract = str(payload.get("contract") or "").strip() or pre["contract"]
        if not contract:
            contract = f"{symbol}0"

        item_id = uuid.uuid4().hex
        now = _now()
        hypothesis = {
            "id": uuid.uuid4().hex,
            "symbol": symbol,
            "name": pre["name"],
            "contract": contract,
            "timeframe": pre["resolved_timeframe"],
            "direction": direction,
            "status": "active",
            "established_at": "",
            "established_close": None,
            "status_since": "",
            "falsified_at": None,
            "last_eval_date": "",
            "source": "manual",
            "rule_version": self.proof_params.version,
        }
        with monitor_store.db() as conn:
            conn.execute(
                "INSERT INTO monitor_items "
                "(id, symbol, name, contract, direction, timeframe, resolved_timeframe, entry_price, lots, "
                " action_mode, reverse_mode, status, counter_system, hypothesis, last_proof, "
                " proof_params_snapshot, rule_version, version, created_by, updated_by, arming_status, "
                " data_status, note, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (item_id, symbol, pre["name"], contract, direction, timeframe,
                 pre["resolved_timeframe"], entry_price, lots, action_mode, reverse_mode,
                 "watching", int(pre["counter_system"]), json.dumps(hypothesis, ensure_ascii=False),
                 "", json.dumps(self.proof_params.snapshot(), ensure_ascii=False),
                 self.proof_params.version, 1, "local", "local", "pending_first_bar",
                 "pending", str(payload.get("note") or "")[:500], now, now),
            )
            monitor_store.log_event(
                item_id, "created",
                json.dumps({
                    "direction": direction, "timeframe": pre["resolved_timeframe"],
                    "contract": contract, "action_mode": action_mode,
                    "lots": lots, "counter_system": pre["counter_system"],
                }, ensure_ascii=False),
                conn,
            )
            if downgrade_reason:
                monitor_store.log_event(item_id, "action_mode_downgraded", downgrade_reason, conn)

        if action_mode != "notify" and lots > 0:
            # Paper 台账与真实账户隔离；提前把用户声明登记为模拟持仓，
            # 便于之后切换 Paper 适配器时能按实际可平数量演练平仓/反手。
            price = entry_price or pre.get("close_resolved") or 0
            if price:
                try:
                    PaperAdapter.seed_position({
                        "id": item_id, "symbol": symbol, "contract": contract,
                        "direction": direction, "lots": lots,
                    }, float(price))
                except Exception as e:
                    logger.warning(f"初始化模拟持仓失败（不影响盯盘创建）: {e}")
        self._sync_memory_events()
        return self.get_item(item_id)

    def update_item(self, item_id: str, payload: dict) -> dict:
        item = self.get_item(item_id, include_alerts=False)
        if item.get("deleted_at"):
            raise ValueError("盯盘项已删除")
        status = item.get("status")
        strategy_change = any(
            key in payload and payload[key] not in (None, "")
            and str(payload[key]).strip().lower() != str(item.get(key) or "").strip().lower()
            for key in STRATEGY_FIELDS
        )
        if strategy_change:
            if status in ("falsified", "wait_reverse", "acknowledged") or monitor_action_service.has_actions(item_id):
                raise ValueError("已证伪或已派发动作的盯盘项禁止修改方向/周期/合约，请关闭旧项后新建")
            self._archive_version(item, reason="策略字段变更，归档旧版本")

        direction = item["direction"]
        timeframe = item["timeframe"]
        contract = item["contract"]
        if strategy_change:
            direction = _norm_direction(payload.get("direction") or item["direction"])
            timeframe = str(payload.get("timeframe") or item["timeframe"]).lower()
            if timeframe not in ("auto", "daily", "hourly"):
                raise ValueError(f"不支持的证伪周期: {timeframe}")
            pre = self.precheck(item["symbol"], direction, timeframe)
            if pre["timeframe_unresolved"]:
                raise ValueError(pre["resolve_reason"])
            contract = str(payload.get("contract") or "").strip() or pre["contract"]

        action_mode = str(payload.get("action_mode") or item["action_mode"])
        if action_mode not in ("notify", "auto_close", "auto_reverse"):
            raise ValueError(f"不支持的动作模式: {action_mode}")
        reverse_mode = str(payload.get("reverse_mode") or item["reverse_mode"])
        if reverse_mode not in ("inherit", "conservative", "immediate"):
            raise ValueError(f"不支持的反手策略: {reverse_mode}")
        lots = int(payload.get("lots", item.get("lots") or 0) or 0)
        if lots < 0:
            raise ValueError("手数不能为负数")
        downgrade_reason = ""
        if action_mode != "notify" and lots <= 0:
            action_mode = "notify"
            downgrade_reason = "自动执行需要填写手数，已降级为仅提醒"
        entry_price = payload.get("entry_price", item.get("entry_price"))
        if entry_price in ("", None):
            entry_price = None
        elif entry_price is not None:
            entry_price = float(entry_price)
        note = str(payload.get("note", item.get("note") or ""))[:500]

        now = _now()
        if strategy_change:
            hypothesis = {
                "id": uuid.uuid4().hex,
                "symbol": item["symbol"],
                "name": item["name"],
                "contract": contract,
                "timeframe": pre["resolved_timeframe"],
                "direction": direction,
                "status": "active",
                "established_at": "",
                "established_close": None,
                "status_since": "",
                "falsified_at": None,
                "last_eval_date": "",
                "source": "manual",
                "rule_version": self.proof_params.version,
            }
            with monitor_store.db() as conn:
                conn.execute(
                    "UPDATE monitor_items SET contract=?, direction=?, timeframe=?, resolved_timeframe=?, "
                    "entry_price=?, lots=?, action_mode=?, reverse_mode=?, status='watching', "
                    "counter_system=?, hypothesis=?, last_proof='', proof_params_snapshot=?, rule_version=?, "
                    "version=version+1, arming_status='pending_first_bar', data_status='pending', "
                    "last_eval_error_code='', last_eval_error_message='', consecutive_failures=0, "
                    "contract_mismatch=0, last_bar_time='', note=?, updated_by='local', updated_at=? WHERE id=?",
                    (contract, direction, timeframe, pre["resolved_timeframe"], entry_price, lots,
                     action_mode, reverse_mode, int(pre["counter_system"]),
                     json.dumps(hypothesis, ensure_ascii=False),
                     json.dumps(self.proof_params.snapshot(), ensure_ascii=False),
                     self.proof_params.version, note, now, item_id),
                )
                monitor_store.log_event(
                    item_id, "version_created",
                    json.dumps({"direction": direction, "timeframe": pre["resolved_timeframe"],
                                "contract": contract}, ensure_ascii=False),
                    conn,
                )
                if downgrade_reason:
                    monitor_store.log_event(item_id, "action_mode_downgraded", downgrade_reason, conn)
        else:
            with monitor_store.db() as conn:
                conn.execute(
                    "UPDATE monitor_items SET action_mode=?, reverse_mode=?, lots=?, entry_price=?, "
                    "note=?, updated_by='local', updated_at=? WHERE id=?",
                    (action_mode, reverse_mode, lots, entry_price, note, now, item_id),
                )
                monitor_store.log_event(item_id, "updated", json.dumps(payload, ensure_ascii=False), conn)
                if downgrade_reason:
                    monitor_store.log_event(item_id, "action_mode_downgraded", downgrade_reason, conn)

        if action_mode != "notify" and lots > 0:
            seed_price = entry_price
            if not seed_price and strategy_change:
                seed_price = pre.get("close_resolved")
            if not seed_price:
                seed_price = item.get("entry_price")
            if seed_price:
                try:
                    PaperAdapter.seed_position({
                        "id": item_id, "symbol": item["symbol"], "contract": contract,
                        "direction": direction, "lots": lots,
                    }, float(seed_price))
                except Exception as e:
                    logger.warning(f"初始化模拟持仓失败（不影响盯盘更新）: {e}")
        self._sync_memory_events()
        return self.get_item(item_id)

    def _archive_version(self, item: dict, reason: str = "") -> None:
        snapshot = {
            key: item.get(key) for key in (
                "direction", "timeframe", "resolved_timeframe", "contract", "entry_price",
                "lots", "action_mode", "reverse_mode", "status", "hypothesis", "version",
            )
        }
        with monitor_store.db() as conn:
            conn.execute(
                "INSERT INTO monitor_item_versions (item_id, version, snapshot, created_at) VALUES (?,?,?,?)",
                (item["id"], int(item.get("version") or 1), json.dumps(snapshot, ensure_ascii=False), _now()),
            )
            monitor_store.log_event(item["id"], "version_archived", reason, conn)

    def delete_item(self, item_id: str) -> dict:
        item = self.get_item(item_id, include_alerts=False)
        with monitor_store.db() as conn:
            conn.execute(
                "UPDATE monitor_items SET status='disabled', deleted_at=?, updated_at=? WHERE id=?",
                (_now(), _now(), item_id),
            )
            monitor_store.log_event(item_id, "disabled", "用户关闭盯盘（历史事件与动作保留）", conn)
        self._sync_memory_events()
        return {"id": item_id, "status": "disabled"}

    def ack_item(self, item_id: str) -> dict:
        item = self.get_item(item_id, include_alerts=False)
        if item.get("status") not in ("falsified", "wait_reverse", "weakened"):
            raise ValueError("当前状态无需确认")
        with monitor_store.db() as conn:
            conn.execute(
                "UPDATE monitor_items SET status='acknowledged', updated_at=? WHERE id=?",
                (_now(), item_id),
            )
            monitor_store.log_event(item_id, "acknowledged", "用户已确认证伪提醒", conn)
        monitor_notification_service.mark_read(item_id=item_id)
        self._sync_memory_events()
        return self.get_item(item_id)

    # ------------------------------------------------------------------ 评估

    def _item_proof_params(self, item: dict) -> ProofParams:
        """老盯盘项使用创建时的参数快照（R39），缺失时才回退全局默认。"""
        snapshot = item.get("proof_params_snapshot") or {}
        if not snapshot:
            return self.proof_params
        allowed = {field.name for field in fields(ProofParams)}
        kwargs = {key: value for key, value in snapshot.items() if key in allowed}
        try:
            return ProofParams(**kwargs)
        except Exception:
            return self.proof_params

    def _symbol_state(self, daily: pd.DataFrame, hourly: pd.DataFrame) -> dict:
        now = datetime.now()
        daily_ind = add_indicators(prepare_kline(daily, "date"), self.params)
        hourly_ind = add_indicators(prepare_kline(hourly, "datetime"), self.params)
        levels, judged_error = {}, ""
        try:
            judged = judge_prepared(daily_ind, hourly_ind, self.params)
            levels = (judged.get("position") or {}).get("levels") or {}
        except Exception as e:
            judged_error = str(e)[:160]

        def view(frame: pd.DataFrame, timeframe: str, time_col: str) -> pd.DataFrame:
            closed = closed_bars(frame, timeframe, time_col, now, self.proof_params)
            if len(closed):
                closed = closed.copy()
                closed["time"] = closed[time_col].astype(str)
            return closed

        daily_view = view(daily_ind, "daily", "date")
        hourly_view = view(hourly_ind, "hourly", "datetime")
        daily_prov = unclosed_bars(daily_ind, "daily", "date", now, self.proof_params)
        hourly_prov = unclosed_bars(hourly_ind, "hourly", "datetime", now, self.proof_params)
        return {
            "daily_view": daily_view,
            "hourly_view": hourly_view,
            "daily_prov": daily_prov,
            "hourly_prov": hourly_prov,
            "daily_time": str(daily_view.iloc[-1]["date"]) if len(daily_view) else "",
            "hourly_time": str(hourly_view.iloc[-1]["datetime"]) if len(hourly_view) else "",
            "levels": levels,
            "judged_error": judged_error,
        }

    def _touch_health(self, item: dict, state: dict) -> None:
        item["data_status"] = "healthy"
        item["last_successful_fetch_at"] = _now()
        item["last_closed_daily_bar_time"] = state.get("daily_time") or ""
        item["last_closed_hourly_bar_time"] = state.get("hourly_time") or ""
        item["last_eval_error_code"] = ""
        item["last_eval_error_message"] = ""
        item["consecutive_failures"] = 0
        item["last_eval_at"] = _now()

    def _evaluate_item_with_state(self, item: dict, state: dict) -> None:
        tf = item.get("resolved_timeframe") or "daily"
        tf_label = TIMEFRAME_LABELS.get(tf, tf)
        params = self._item_proof_params(item)
        bars = state["daily_view"] if tf == "daily" else state["hourly_view"]
        provisional = state["daily_prov"] if tf == "daily" else state["hourly_prov"]
        aux = state["hourly_view"] if tf == "daily" else state["daily_view"]
        aux_tf = "hourly" if tf == "daily" else "daily"

        if bars is None or len(bars) < params.min_bars:
            self._mark_data_error(item, RuntimeError(f"已收盘{tf_label}不足 {params.min_bars} 根"))
            return

        time_col = "date" if tf == "daily" else "datetime"
        hyp = dict(item.get("hypothesis") or {})
        if not hyp.get("established_at"):
            first = first_closed_bar_after(
                bars, tf, time_col, item["created_at"], datetime.now(), params,
            )
            if first is None:
                self._touch_health(item, state)
                self._save_item(item)
                return
            hyp["established_at"] = str(first[time_col])
            hyp["established_close"] = float(first["close"])
            hyp["status_since"] = hyp["established_at"]
            hyp["last_eval_date"] = hyp["established_at"]
            item["arming_status"] = "armed"
            monitor_store.log_event(
                item["id"], "armed",
                f"成立时点 {hyp['established_at']}，成立价 {hyp['established_close']}",
            )

        # 合约变化：暂停自动动作并提醒（R31）
        dominant = commodity_service.get_dominant_contract(item["symbol"])
        mismatch = bool(
            item.get("contract") and dominant
            and item["contract"].lower() != dominant.lower()
        )
        if mismatch and not item.get("contract_mismatch"):
            item["contract_mismatch"] = True
            self._contract_mismatch_alert(item, dominant)
        item["contract_mismatch"] = bool(mismatch)

        proof = evaluate_hypothesis(
            bars, hyp, params, state.get("levels") or {},
            aux if aux is not None and len(aux) else None, aux_tf,
            provisional if provisional is not None and len(provisional) else None,
            time_col="time", allow_expire=False,
        )
        proof["as_of"] = {
            "daily": state.get("daily_time") or "",
            "hourly": state.get("hourly_time") or "",
        }
        prev_falsified = hyp.get("falsified_at")
        new_hyp = proof.get("hypothesis") or hyp
        new_falsified = new_hyp.get("falsified_at")
        last_bar_time = state["daily_time"] if tf == "daily" else state["hourly_time"]
        # 数据中断/停服后补扫出的证伪，标注为迟到事件（不以实时事件伪装）
        late = bool(new_falsified and not prev_falsified and new_falsified < last_bar_time)

        old_status = item.get("status")
        if proof.get("status") == "falsified":
            item["status"] = "acknowledged" if old_status == "acknowledged" else "falsified"
        elif old_status in ("falsified", "wait_reverse", "acknowledged"):
            item["status"] = old_status
        elif proof.get("status") == "weakened":
            item["status"] = "weakened"
        elif proof.get("status") == "active":
            item["status"] = "watching"

        item["hypothesis"] = new_hyp
        item["last_proof"] = proof
        item["last_bar_time"] = last_bar_time
        self._touch_health(item, state)

        action = proof.get("action") or {}
        if proof.get("status") == "falsified" and not new_falsified:
            logger.warning(f"盯盘项 {item['id']} 证伪但缺少 falsified_at，跳过动作派发")

        if proof.get("status") == "falsified" and not prev_falsified:
            alert = monitor_notification_service.create_alert(
                item, proof, "falsified", action_code=action.get("code") or "",
                late=late,
            )
            if alert:
                item["last_alert_key"] = alert["alert_key"]
            monitor_store.log_event(
                item["id"], "falsified_late" if late else "falsified",
                json.dumps({
                    "falsified_at": new_falsified,
                    "action": action.get("code"),
                    "strength": proof.get("evidence_strength"),
                }, ensure_ascii=False),
            )
            if item.get("action_mode") != "notify" and not mismatch:
                dispatch = monitor_action_service.execute_falsified(item, proof)
                close_leg = dispatch.get("close_leg") or {}
                if close_leg.get("status") in ("rejected", "failed"):
                    monitor_notification_service.create_alert(
                        item, proof, "action_failed",
                        action_code=action.get("code") or "",
                        alert_key=f"{item['id']}:action_failed:{new_falsified}:close",
                        title=f"[执行失败] {item['symbol']} {item['name'] or ''} 平仓动作未完成",
                        detail=(
                            f"动作适配器：{dispatch.get('adapter')}\n"
                            f"平仓腿状态：{close_leg.get('status')}\n"
                            f"失败原因：{close_leg.get('error') or '未知'}\n"
                            f"请进入盯盘详情人工处理。"
                        ),
                    )
                if item.get("action_mode") == "auto_reverse" and dispatch.get("reverse_waiting"):
                    item["status"] = "wait_reverse"
                elif item.get("action_mode") == "auto_reverse" and dispatch.get("reverse_leg"):
                    item["status"] = "falsified"
        elif proof.get("status") == "falsified" and item.get("action_mode") == "auto_reverse" and not mismatch:
            reverse_leg = monitor_action_service.try_reverse(item, proof)
            if reverse_leg:
                item["status"] = "falsified"
                if reverse_leg.get("status") in ("rejected", "failed"):
                    monitor_notification_service.create_alert(
                        item, proof, "action_failed",
                        action_code=(proof.get("action") or {}).get("code") or "",
                        alert_key=f"{item['id']}:action_failed:{new_falsified}:reverse",
                        title=f"[执行失败] {item['symbol']} {item['name'] or ''} 反手动作未完成",
                        detail=(
                            f"反手腿状态：{reverse_leg.get('status')}\n"
                            f"失败原因：{reverse_leg.get('error') or '未知'}\n"
                            f"请进入盯盘详情人工处理。"
                        ),
                    )

        if (
            proof.get("status") == "weakened"
            and settings.POSITION_MONITOR_WEAKENED_ALERT
            and old_status != "weakened"
        ):
            monitor_notification_service.create_alert(
                item, proof, "weakened",
                alert_key=f"{item['id']}:weakened:{new_hyp.get('last_eval_date') or last_bar_time}",
            )

        if proof.get("provisional_warning"):
            tf_label = TIMEFRAME_LABELS.get(tf, tf)
            monitor_notification_service.create_alert(
                item, proof, "provisional",
                alert_key=f"{item['id']}:provisional:{proof['provisional_warning'].get('bar_time')}",
                title=f"[盘中预警] {item['symbol']} {item['name'] or ''} 盘中越过20EMA（未收盘不证伪）",
                detail="\n".join([
                    f"品种：{item['symbol']}（{item.get('contract') or '-'}）",
                    f"盘中{tf_label}：" + str(proof["provisional_warning"].get("detail")),
                    "处理：不写证伪、不派发动作；等待收盘确认。",
                ]),
            )

        self._save_item(item)
        if old_status != item["status"]:
            monitor_store.log_event(
                item["id"], "status_changed",
                f"{old_status} -> {item['status']}",
            )

    def _contract_mismatch_alert(self, item: dict, dominant: str) -> None:
        proof = item.get("last_proof") or {
            "hypothesis": item.get("hypothesis") or {},
            "checks": [], "proof_levels": {}, "status": item.get("status"),
        }
        monitor_notification_service.create_alert(
            item, proof, "contract_mismatch",
            alert_key=f"{item['id']}:contract_mismatch:{dominant}",
            title=f"[合约变化] {item['symbol']} 主力合约已变为 {dominant}",
            detail="\n".join([
                f"盯盘项绑定合约：{item.get('contract')}",
                f"当前主力合约：{dominant}",
                "自动动作已暂停；请确认是否关闭旧项并按新合约新建盯盘。",
            ]),
        )
        monitor_store.log_event(
            item["id"], "contract_mismatch",
            f"{item.get('contract')} -> {dominant}，自动动作暂停",
        )

    def _save_item(self, item: dict) -> None:
        hypothesis = item.get("hypothesis") or {}
        with monitor_store.db() as conn:
            conn.execute(
                "UPDATE monitor_items SET status=?, hypothesis=?, last_proof=?, arming_status=?, "
                "data_status=?, last_successful_fetch_at=?, last_closed_daily_bar_time=?, "
                "last_closed_hourly_bar_time=?, last_eval_error_code=?, last_eval_error_message=?, "
                "consecutive_failures=?, contract_mismatch=?, last_eval_at=?, last_bar_time=?, "
                "last_alert_key=?, contract=?, action_mode=?, lots=?, updated_at=? WHERE id=?",
                (
                    item.get("status"), json.dumps(hypothesis, ensure_ascii=False),
                    json.dumps(item.get("last_proof"), ensure_ascii=False) if item.get("last_proof") else "",
                    item.get("arming_status") or "pending_first_bar",
                    item.get("data_status") or "pending",
                    item.get("last_successful_fetch_at") or "",
                    item.get("last_closed_daily_bar_time") or "",
                    item.get("last_closed_hourly_bar_time") or "",
                    item.get("last_eval_error_code") or "",
                    item.get("last_eval_error_message") or "",
                    int(item.get("consecutive_failures") or 0),
                    int(bool(item.get("contract_mismatch"))),
                    item.get("last_eval_at") or "",
                    item.get("last_bar_time") or "",
                    item.get("last_alert_key") or "",
                    item.get("contract") or "",
                    item.get("action_mode") or "notify",
                    int(item.get("lots") or 0),
                    _now(), item["id"],
                ),
            )

    def _mark_data_error(self, item: dict, error: Exception) -> None:
        message = str(error)[:300]
        if isinstance(error, DataSyncError) or "不同步" in message:
            code = "misaligned"
        elif "不足" in message and "K" in message:
            code = "stale"
        elif "获取失败" in message or "缺少" in message or "空数据" in message:
            code = "unavailable"
        else:
            code = "unavailable"
        item["consecutive_failures"] = int(item.get("consecutive_failures") or 0) + 1
        item["data_status"] = code
        item["last_eval_error_code"] = code
        item["last_eval_error_message"] = message
        item["last_eval_at"] = _now()
        self._save_item(item)
        monitor_store.log_event(
            item["id"], "data_error",
            json.dumps({"code": code, "message": message,
                        "consecutive_failures": item["consecutive_failures"]}, ensure_ascii=False),
        )
        if item["consecutive_failures"] >= 3:
            proof = item.get("last_proof") or {
                "hypothesis": item.get("hypothesis") or {}, "checks": [],
                "proof_levels": {}, "status": item.get("status"),
            }
            monitor_notification_service.create_alert(
                item, proof, "data_stale",
                alert_key=f"{item['id']}:data:{code}:{datetime.now().strftime('%Y-%m-%d')}",
                title=f"[数据异常] {item['symbol']} 盯盘已连续 {item['consecutive_failures']} 次评估失败",
                detail="\n".join([
                    f"品种：{item['symbol']}（{item.get('contract') or '-'}）",
                    f"错误类型：{DATA_ERROR_LABELS.get(code, code)}",
                    f"错误信息：{message}",
                    "系统未沿用旧证据派发动作；数据恢复后将补扫缺失K线。",
                ]),
            )

    # ------------------------------------------------------------------ 批量评估

    def _needs_eval(self, item: dict) -> bool:
        status = item.get("status")
        if status in ("watching", "weakened", "wait_reverse"):
            return True
        if status == "falsified" and item.get("action_mode") == "auto_reverse":
            plans = monitor_action_service.list_plans(item["id"], limit=1)
            if not plans:
                return True
            return not any(leg.get("leg_type") == "reverse" for leg in plans[0].get("legs") or [])
        return False

    def evaluate_item(self, item_id: str, fetch: bool = True) -> dict:
        item = self.get_item(item_id, include_alerts=False)
        if item.get("status") in FROZEN_STATUSES:
            return {"item": item, "skipped": True, "reason": f"状态 {item.get('status')} 不参与评估"}
        try:
            daily, hourly = position_service.ensure_data(item["symbol"], fetch=fetch)
            sync = check_period_alignment(daily, hourly)
            if not sync["ok"]:
                raise DataSyncError(f"日K/60分钟K 数据不同步：{sync['reason']}")
        except Exception as e:
            self._mark_data_error(item, e)
            return {"item": self.get_item(item_id, include_alerts=False), "error": str(e)[:300]}
        state = self._symbol_state(daily, hourly)
        self._evaluate_item_with_state(item, state)
        self._sync_memory_events()
        return {"item": self.get_item(item_id)}

    def evaluate_all(self, fetch: bool = True) -> dict:
        with monitor_store.db() as conn:
            rows = conn.execute(
                "SELECT * FROM monitor_items WHERE deleted_at='' AND status IN "
                "('watching','weakened','falsified','wait_reverse')"
            ).fetchall()
        items = [self._item_from_row(row) for row in rows]
        items = [item for item in items if self._needs_eval(item)]
        if not items:
            self._sync_memory_events()
            return {"items": 0, "ok": 0, "failed": 0, "skipped": 0}

        grouped: dict[str, list[dict]] = {}
        for item in items:
            grouped.setdefault(item["symbol"], []).append(item)

        ok = failed = 0
        for symbol, group in grouped.items():
            try:
                daily, hourly = position_service.ensure_data(symbol, fetch=fetch)
                sync = check_period_alignment(daily, hourly)
                if not sync["ok"]:
                    raise DataSyncError(f"日K/60分钟K 数据不同步：{sync['reason']}")
            except Exception as e:
                for item in group:
                    self._mark_data_error(item, e)
                    failed += 1
                continue
            state = self._symbol_state(daily, hourly)
            for item in group:
                try:
                    self._evaluate_item_with_state(item, state)
                    ok += 1
                except Exception as e:
                    logger.exception(f"盯盘评估失败 {item['id']}: {e}")
                    self._mark_data_error(item, e)
                    failed += 1
        self._sync_memory_events()
        logger.info(f"盯盘评估完成：{len(grouped)} 个品种，成功 {ok} 项，失败 {failed} 项")
        return {"items": len(items), "ok": ok, "failed": failed, "skipped": 0}

    @staticmethod
    def _sync_memory_events() -> None:
        """跨库事件回流失败不得影响盯盘评估或提醒主流程。"""
        try:
            from services.memory_event_bridge import memory_event_bridge
            result = memory_event_bridge.sync()
            if result.get("scanned"):
                logger.info(
                    f"盯盘事件回流记忆：扫描 {result['scanned']}，"
                    f"新增 {result['imported']}，游标 {result['cursor']}"
                )
        except Exception as e:
            logger.warning(f"盯盘事件回流记忆失败（不影响盯盘）：{e}")

    # ------------------------------------------------------------------ 展示辅助

    def mode_info(self) -> dict:
        return {
            **mode_notice(),
            "gate_open": auto_execute_gate_open(),
            "default_action_mode": settings.POSITION_MONITOR_DEFAULT_ACTION_MODE,
            "default_reverse_mode": settings.POSITION_MONITOR_DEFAULT_REVERSE_MODE,
            "interval_minutes": settings.POSITION_MONITOR_INTERVAL_MINUTES,
            "session_windows": settings.POSITION_MONITOR_SESSION_WINDOWS,
        }


position_monitor_service = PositionMonitorService()
