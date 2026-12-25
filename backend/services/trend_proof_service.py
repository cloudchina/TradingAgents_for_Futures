#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""趋势假设持久化与系统级证伪评估

职责：
1. 维护 `<position_root>/output/hypotheses.json`：每个品种当前系统主假设 + 最近事件；
2. 调用 modules.trend_proof 做一次完整证伪评估（日K优先、周期绑定、已收盘K全量扫描）；
3. 仅在状态变化（新建/预警/证伪/过期/换月）时追加事件，重复刷新幂等。

存储采用临时文件 + replace 原子写，与 tracks.json 相同；刷新任务本身单实例串行执行，
读接口只读，满足第二轮评审 R33「一期单实例单写入者」的约束。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

import pandas as pd
from loguru import logger

from core.settings import settings
from modules.position_judge import Params, add_indicators, prepare_kline
from modules.trend_proof import ProofParams, evaluate_trend_proof

_HYPOTHESES_NAME = "hypotheses.json"
MAX_EVENTS = 50


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _position_root() -> Path:
    root = Path(settings.DATA_ROOT_DIR)
    if not root.is_absolute():
        root = Path(__file__).resolve().parents[1] / root
    return root / "position"


class TrendProofService:
    """系统主假设的加载、评估与事件记录。"""

    def __init__(self, root: Optional[Path] = None,
                 params: Optional[Params] = None,
                 proof_params: Optional[ProofParams] = None):
        self.params = params or Params()
        self.proof_params = proof_params or ProofParams()
        self.root = Path(root) if root else _position_root()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 存储

    def hypotheses_path(self) -> Path:
        return self.root / "output" / _HYPOTHESES_NAME

    def load_records(self) -> Dict[str, dict]:
        path = self.hypotheses_path()
        if not path.exists():
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            records = payload.get("symbols") or {}
            return records if isinstance(records, dict) else {}
        except Exception as e:
            logger.warning(f"读取趋势假设记录失败: {e}")
            return {}

    def save_records(self, records: Dict[str, dict]) -> None:
        path = self.hypotheses_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": _now(),
            "rule_version": self.proof_params.version,
            "params": self.proof_params.snapshot(),
            "symbols": records,
        }
        with self._lock:
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)

    # ------------------------------------------------------------------ 评估

    def _prepare(self, daily: pd.DataFrame, hourly: pd.DataFrame):
        daily_ind = add_indicators(prepare_kline(daily, "date"), self.params)
        hourly_ind = add_indicators(prepare_kline(hourly, "datetime"), self.params)
        return daily_ind, hourly_ind

    def evaluate(self, records: Dict[str, dict], symbol: str, name: str, contract: str,
                 result: dict, daily: pd.DataFrame, hourly: pd.DataFrame) -> dict:
        """评估一个品种并更新内存中的假设记录（由调用方统一保存）。"""
        prev = (records.get(symbol) or {}).get("hypothesis")
        daily_ind, hourly_ind = self._prepare(daily, hourly)
        proof = evaluate_trend_proof(
            symbol.upper(), name, contract, daily_ind, hourly_ind, result, prev,
            self.proof_params,
        )
        self._update_record(records, symbol, proof, contract)
        return proof

    def evaluate_readonly(self, symbol: str, name: str, contract: str,
                          result: dict, daily: pd.DataFrame, hourly: pd.DataFrame) -> Optional[dict]:
        """只读评估（详情页兜底），不修改 hypotheses.json。"""
        try:
            records = self.load_records()
            prev = (records.get(symbol) or {}).get("hypothesis")
            daily_ind, hourly_ind = self._prepare(daily, hourly)
            return evaluate_trend_proof(
                symbol.upper(), name, contract, daily_ind, hourly_ind, result, prev,
                self.proof_params,
            )
        except Exception as e:
            logger.warning(f"{symbol} 只读证伪评估失败: {e}")
            return None

    def _update_record(self, records: Dict[str, dict], symbol: str,
                       proof: dict, contract: str) -> None:
        prev_record = records.get(symbol) or {}
        prev_hyp = prev_record.get("hypothesis")
        events = list(prev_record.get("events") or [])
        now = _now()
        new_hyp = proof.get("hypothesis")
        transition = proof.get("transition") or {}

        if prev_hyp and (not new_hyp or prev_hyp.get("id") != new_hyp.get("id")):
            events.append({
                "at": now,
                "type": "expired",
                "hypothesis_id": prev_hyp.get("id"),
                "previous_status": prev_hyp.get("status"),
                "reason": transition.get("reason") or "假设被新的主假设替换",
            })

        if new_hyp:
            if not prev_hyp or prev_hyp.get("id") != new_hyp.get("id"):
                events.append({
                    "at": now,
                    "type": "established",
                    "hypothesis_id": new_hyp.get("id"),
                    "timeframe": new_hyp.get("timeframe"),
                    "direction": new_hyp.get("direction"),
                    "established_at": new_hyp.get("established_at"),
                    "reason": transition.get("reason") or "按当前趋势分类建立主假设",
                })
                # 首次建立即已满足硬证伪（从成立时点全量扫描）时，同步记录证伪事件
                if new_hyp.get("status") not in (None, "active"):
                    events.append({
                        "at": now,
                        "type": new_hyp.get("status"),
                        "hypothesis_id": new_hyp.get("id"),
                        "falsified_at": new_hyp.get("falsified_at"),
                        "action": (proof.get("action") or {}).get("code"),
                        "evidence_strength": proof.get("evidence_strength"),
                        "summary": proof.get("summary"),
                    })
            elif prev_hyp.get("status") != new_hyp.get("status"):
                events.append({
                    "at": now,
                    "type": new_hyp.get("status"),
                    "hypothesis_id": new_hyp.get("id"),
                    "falsified_at": new_hyp.get("falsified_at"),
                    "action": (proof.get("action") or {}).get("code"),
                    "evidence_strength": proof.get("evidence_strength"),
                    "summary": proof.get("summary"),
                })

        records[symbol] = {
            "hypothesis": new_hyp,
            "events": events[-MAX_EVENTS:],
            "contract": contract,
            "updated_at": now,
        }


trend_proof_service = TrendProofService()
