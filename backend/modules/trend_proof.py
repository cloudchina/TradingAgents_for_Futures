#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""趋势证伪引擎（纯函数模块）

设计依据：趋势证伪设计方案与评审_v1.2_第二轮评审.md 第 1~10 章与第 12 章修订。

职责边界
--------
本模块只做「趋势假设 → 证据收集 → 状态解析 → 动作建议」，**不负责**调度、存储、
提醒与下单；也不改变 position_judge 的 3EMA/MACD 趋势分类与 1a/1b/1c、W/M、箱体形态。

核心规则
--------
1. 周期绑定：硬证伪只读取假设周期自身的已收盘 K 线、EMA、ATR；另一周期证据只进
   auxiliary，affects_status=False。
2. 硬证伪：收盘有效跌破/站上 20EMA（容差 break_tol_pct），或近 window 根内
   ≥ min_count 根长影线。
3. 证据完整性（R26）：先完整收集证据，再解析状态；不在第一条硬证据处提前返回。
4. 幂等：从 established_at 起全量扫描已收盘 K 线，重复执行结果一致。
5. 已证伪不可逆（R32）：hypothesis.falsified_at 一旦写入，后续评估保持 falsified。

命令行（在 backend 目录执行）
------
    python -m modules.trend_proof --varieties EB,CU
    python -m modules.trend_proof --varieties EB --contracts EB=eb2702
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import pandas as pd

PROOF_RULE_VERSION = "1.0.0"

TIMEFRAME_LABELS = {"daily": "日K", "hourly": "小时K"}
DIRECTION_LABELS = {"long": "多头", "short": "空头"}

# 关键位分类：长上影在压力位受阻 vs 收盘跌破支撑位（空头对称）
RESISTANCE_KEYS = [
    ("swing_high", "波段高点"), ("neckline", "颈线"), ("neckline_2", "颈线2"),
    ("w_neckline", "W颈线"), ("m_neckline", "M颈线"),
    ("box_high", "箱体上沿"), ("range_high", "区间上沿"),
    ("high1", "高点1"), ("high2", "高点2"),
    ("m_high1", "M高点1"), ("m_high2", "M高点2"),
]
SUPPORT_KEYS = [
    ("swing_low", "波段低点"), ("neckline", "颈线"), ("neckline_2", "颈线2"),
    ("w_neckline", "W颈线"), ("m_neckline", "M颈线"),
    ("box_low", "箱体下沿"), ("range_low", "区间下沿"),
    ("low1", "低点1"), ("low2", "低点2"),
    ("w_low1", "W低点1"), ("w_low2", "W低点2"),
]

DIRECTION_MAP = {"多头": "long", "空头": "short", "震荡": "range"}


@dataclass
class ProofParams:
    """证伪参数（所有阈值集中于此，便于后续按品种/板块校准）。"""

    # 指标口径（与 position_judge.Params 保持一致，仅用于本模块判定）
    min_bars: int = 60
    macd_mode: str = "zero_axis"

    # 20EMA 收盘突破
    break_tol_pct: float = 0.3
    # 关键位触及容差
    touch_tol_pct: float = 0.8

    # 长影线定义
    shadow_window: int = 3
    shadow_min_count: int = 2
    shadow_ratio_min: float = 0.5
    shadow_atr_mult: float = 0.5
    min_range_atr_mult: float = 0.2

    # 状态机
    expire_bars: int = 2
    max_lookback: int = 60
    reverse_mode: str = "conservative"  # conservative | immediate

    # K 线闭合判定
    daily_close_hour: int = 15
    hourly_timestamp: str = "end"  # end=时间戳即K线结束时间；start=时间戳为开盘时间
    bar_grace_minutes: int = 2

    version: str = PROOF_RULE_VERSION

    def snapshot(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _num(value: Any) -> Optional[float]:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _r(value: Any, nd: int = 4) -> Optional[float]:
    v = _num(value)
    return None if v is None else round(v, nd)


def _str_time(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def bar_end_at(time_text: Any, timeframe: str, params: Optional[ProofParams] = None) -> Optional[datetime]:
    """K 线结束时间：日K=当日 15:00；小时K按数据源时间戳口径 + 宽限。"""
    p = params or ProofParams()
    ts = pd.to_datetime(str(time_text), errors="coerce")
    if pd.isna(ts):
        return None
    if timeframe == "daily":
        return (ts.normalize() + timedelta(hours=p.daily_close_hour)).to_pydatetime()
    end = ts
    if p.hourly_timestamp == "start":
        end = end + timedelta(hours=1)
    return (end + timedelta(minutes=p.bar_grace_minutes)).to_pydatetime()


def closed_bars(df: pd.DataFrame, timeframe: str, time_col: str,
                now: Optional[datetime] = None,
                params: Optional[ProofParams] = None) -> pd.DataFrame:
    """只保留已收盘 K 线（未收盘 K 不参与证伪，R3/R29）。"""
    p = params or ProofParams()
    if df is None or df.empty or time_col not in df.columns:
        return df.iloc[0:0].copy() if df is not None else pd.DataFrame()
    now = now or datetime.now()
    keep: list[bool] = []
    for text in df[time_col].astype(str):
        end = bar_end_at(text, timeframe, p)
        keep.append(bool(end is not None and end <= now))
    return df.loc[keep].reset_index(drop=True)


def unclosed_bars(df: pd.DataFrame, timeframe: str, time_col: str,
                  now: Optional[datetime] = None,
                  params: Optional[ProofParams] = None) -> pd.DataFrame:
    """未收盘 K 线（仅用于盘中 provisional_warning）。"""
    p = params or ProofParams()
    if df is None or df.empty or time_col not in df.columns:
        return df.iloc[0:0].copy() if df is not None else pd.DataFrame()
    now = now or datetime.now()
    keep: list[bool] = []
    for text in df[time_col].astype(str):
        end = bar_end_at(text, timeframe, p)
        keep.append(bool(end is None or end > now))
    return df.loc[keep].reset_index(drop=True)


def first_closed_bar_after(df: pd.DataFrame, timeframe: str, time_col: str,
                           after: Any, now: Optional[datetime] = None,
                           params: Optional[ProofParams] = None) -> Optional[pd.Series]:
    """录入后第一根完整收盘的 K 线（人工假设成立时点，R13/R37）。"""
    p = params or ProofParams()
    now = now or datetime.now()
    after_ts = pd.to_datetime(str(after), errors="coerce")
    if pd.isna(after_ts):
        return None
    for _, row in df.iterrows():
        end = bar_end_at(row[time_col], timeframe, p)
        if end is None:
            continue
        if end > after_ts.to_pydatetime() and end <= now:
            return row
    return None


# ---------------------------------------------------------------------------
# 单周期方向与影线指标
# ---------------------------------------------------------------------------

def row_direction(row: pd.Series, params: Optional[ProofParams] = None) -> str:
    """单根 K 的周期方向：long / short / range（与 classify_timeframe 口径一致）。"""
    p = params or ProofParams()
    ema5 = _num(row.get("ema5"))
    ema10 = _num(row.get("ema10"))
    ema20 = _num(row.get("ema20"))
    dif = _num(row.get("dif"))
    dea = _num(row.get("dea"))
    if None in (ema5, ema10, ema20, dif, dea):
        return "range"
    ema_bull, ema_bear = ema5 > ema10 > ema20, ema5 < ema10 < ema20
    if p.macd_mode == "zero_axis":
        macd_bull, macd_bear = dif > 0 and dea > 0, dif < 0 and dea < 0
    elif p.macd_mode == "cross":
        macd_bull, macd_bear = dif > dea, dif < dea
    elif p.macd_mode == "cross_zero":
        macd_bull, macd_bear = dif > dea and dif > 0, dif < dea and dif < 0
    else:
        raise ValueError(f"不支持的 macd_mode: {p.macd_mode}")
    if ema_bull and macd_bull:
        return "long"
    if ema_bear and macd_bear:
        return "short"
    return "range"


def bar_directions(df: pd.DataFrame, params: Optional[ProofParams] = None) -> list[str]:
    if df is None or df.empty:
        return []
    return [row_direction(row, params) for _, row in df.iterrows()]


def trend_start_at(df: pd.DataFrame, direction: str, time_col: str,
                   params: Optional[ProofParams] = None,
                   max_lookback: Optional[int] = None) -> str:
    """当前同向趋势的起始 K 线时间（向前回溯连续同向 K，上限 max_lookback）。"""
    p = params or ProofParams()
    limit = max_lookback or p.max_lookback
    if df is None or df.empty:
        return ""
    dirs = bar_directions(df, p)
    if dirs[-1] != direction:
        return _str_time(df.iloc[-1][time_col])
    start = len(df) - 1
    while start - 1 >= 0 and dirs[start - 1] == direction and (len(df) - 1 - (start - 1)) <= limit:
        start -= 1
    return _str_time(df.iloc[start][time_col])


def shadow_metrics(row: pd.Series, atr: Any,
                   params: Optional[ProofParams] = None) -> dict:
    """单根 K 的影线指标；涨跌停/极小振幅返回 valid=False（不触发）。"""
    p = params or ProofParams()
    o, h, l, c = _num(row.get("open")), _num(row.get("high")), _num(row.get("low")), _num(row.get("close"))
    atr_v = _num(atr)
    if None in (o, h, l, c):
        return {"valid": False, "reason": "OHLC 缺失"}
    rng = h - l
    if rng <= 0:
        return {"valid": False, "reason": "一字板/零振幅"}
    if atr_v is None or atr_v <= 0:
        return {"valid": False, "reason": "ATR 无效"}
    if rng < p.min_range_atr_mult * atr_v:
        return {"valid": False, "reason": "振幅过小"}
    body_top, body_bottom = max(o, c), min(o, c)
    upper = max(0.0, h - body_top)
    lower = max(0.0, body_bottom - l)
    upper_ratio, lower_ratio = upper / rng, lower / rng
    return {
        "valid": True,
        "range": rng,
        "upper_shadow": upper,
        "lower_shadow": lower,
        "upper_ratio": upper_ratio,
        "lower_ratio": lower_ratio,
        "upper_atr": upper / atr_v,
        "lower_atr": lower / atr_v,
        "is_long_upper": bool(upper_ratio >= p.shadow_ratio_min and upper >= p.shadow_atr_mult * atr_v),
        "is_long_lower": bool(lower_ratio >= p.shadow_ratio_min and lower >= p.shadow_atr_mult * atr_v),
    }


def _ema_break_row(row: pd.Series, direction: str, tol_pct: float) -> bool:
    close, ema20 = _num(row.get("close")), _num(row.get("ema20"))
    if close is None or ema20 is None:
        return False
    tol = tol_pct / 100
    return close < ema20 * (1 - tol) if direction == "long" else close > ema20 * (1 + tol)


def _level_items(levels: Optional[dict], keys: list[tuple[str, str]]) -> list[dict]:
    out: list[dict] = []
    seen: set[float] = set()
    for key, label in keys:
        value = _num((levels or {}).get(key))
        if value is None or value <= 0 or value in seen:
            continue
        seen.add(value)
        out.append({"key": key, "label": label, "value": value})
    return out


def _shadow_at_key_level(row: pd.Series, direction: str,
                         levels: Optional[dict], params: ProofParams) -> Optional[dict]:
    """长影线是否发生在关键位：多头看压力位受阻，空头看支撑位受撑。"""
    high, low, close = _num(row.get("high")), _num(row.get("low")), _num(row.get("close"))
    if None in (high, low, close):
        return None
    tol = params.touch_tol_pct / 100
    keys = RESISTANCE_KEYS if direction == "long" else SUPPORT_KEYS
    for item in _level_items(levels, keys):
        value = item["value"]
        if direction == "long" and high >= value * (1 - tol) and close < value:
            return item
        if direction == "short" and low <= value * (1 + tol) and close > value:
            return item
    return None


def _key_level_break(watch: pd.DataFrame, time_col: str, direction: str,
                     levels: Optional[dict], params: ProofParams) -> Optional[dict]:
    """收盘跌破支撑（多头）/站上压力（空头），用于证据增强与反手确认。"""
    if watch is None or watch.empty:
        return None
    tol = params.break_tol_pct / 100
    keys = SUPPORT_KEYS if direction == "long" else RESISTANCE_KEYS
    for item in _level_items(levels, keys):
        value = item["value"]
        for _, row in watch.iterrows():
            close = _num(row.get("close"))
            if close is None:
                continue
            hit = close < value * (1 - tol) if direction == "long" else close > value * (1 + tol)
            if hit:
                return {
                    "key": item["key"], "label": item["label"], "value": _r(value),
                    "bar_time": _str_time(row.get(time_col)), "close": _r(close),
                }
    return None


def _reverse_confirm(bars: pd.DataFrame, direction: str, levels: Optional[dict],
                     params: ProofParams) -> dict:
    """反手确认（4.6 默认稳健模式）：方向侧 + 结构侧同时满足。"""
    if bars is None or bars.empty:
        return {"ready": False, "reasons": ["缺少已收盘K线"]}
    last = bars.iloc[-1]
    close = _num(last.get("close"))
    ema5, ema10, ema20 = _num(last.get("ema5")), _num(last.get("ema10")), _num(last.get("ema20"))
    dif, dea = _num(last.get("dif")), _num(last.get("dea"))
    if None in (close, ema5, ema10, ema20, dif, dea):
        return {"ready": False, "reasons": ["指标不完整"]}
    tol = params.break_tol_pct / 100
    reasons: list[str] = []
    if direction == "long":
        side_ok = close < ema20
        reasons.append(f"收盘 {close:g} {'低于' if side_ok else '不低于'} 20EMA {ema20:g}")
        struct = bool(ema5 < ema10 or (dif < 0 and dea < 0))
        struct_text = "EMA5<EMA10" if ema5 < ema10 else "MACD 空头" if (dif < 0 and dea < 0) else "结构未转空"
        if not struct:
            for item in _level_items(levels, SUPPORT_KEYS):
                if close < item["value"] * (1 - tol):
                    struct, struct_text = True, f"收盘跌破{item['label']} {item['value']:g}"
                    break
        reasons.append(struct_text)
        return {"ready": bool(side_ok and struct), "reasons": reasons}

    side_ok = close > ema20
    reasons.append(f"收盘 {close:g} {'高于' if side_ok else '不高于'} 20EMA {ema20:g}")
    struct = bool(ema5 > ema10 or (dif > 0 and dea > 0))
    struct_text = "EMA5>EMA10" if ema5 > ema10 else "MACD 多头" if (dif > 0 and dea > 0) else "结构未转多"
    if not struct:
        for item in _level_items(levels, RESISTANCE_KEYS):
            if close > item["value"] * (1 + tol):
                struct, struct_text = True, f"收盘站上{item['label']} {item['value']:.4g}"
                break
    reasons.append(struct_text)
    return {"ready": bool(side_ok and struct), "reasons": reasons}


# ---------------------------------------------------------------------------
# 证据收集（R26：完整收集，不提前返回）
# ---------------------------------------------------------------------------

def _find_start_index(bars: pd.DataFrame, established_at: Any, time_col: str = "time") -> int:
    if bars is None or bars.empty:
        return 0
    if not established_at:
        return 0
    target = str(established_at)
    for i, text in enumerate(bars[time_col].astype(str)):
        if text >= target:
            return i
    return 0


def _check(code: str, label: str, timeframe: str, triggered: bool, hard: bool,
           bar_time: str = "", value: Any = None, threshold: Any = None,
           detail: str = "", count: int = 0, bars: Optional[list] = None,
           scope: str = "hypothesis", extra: Optional[dict] = None) -> dict:
    item = {
        "code": code,
        "label": label,
        "timeframe": timeframe,
        "scope": scope,
        "triggered": bool(triggered),
        "hard": bool(hard),
        "bar_time": bar_time,
        "value": _r(value),
        "threshold": _r(threshold),
        "detail": detail,
        "count": int(count),
    }
    if bars:
        item["bars"] = bars
    if extra:
        item.update(extra)
    return item


def collect_evidence(bars: pd.DataFrame, hypothesis: dict,
                     params: Optional[ProofParams] = None,
                     key_levels: Optional[dict] = None,
                     aux_bars: Optional[pd.DataFrame] = None,
                     aux_timeframe: Optional[str] = None,
                     provisional_bars: Optional[pd.DataFrame] = None,
                     time_col: str = "time") -> dict:
    """扫描假设周期已收盘 K 线，返回完整证据（含未触发项，便于前端清单展示）。"""
    p = params or ProofParams()
    direction = hypothesis.get("direction") or "long"
    tf = hypothesis.get("timeframe") or "daily"
    tf_label = TIMEFRAME_LABELS.get(tf, tf)
    direction_label = DIRECTION_LABELS.get(direction, direction)
    bars = bars.reset_index(drop=True) if bars is not None else pd.DataFrame()
    start = _find_start_index(bars, hypothesis.get("established_at"), time_col)
    watch = bars.iloc[start:].reset_index(drop=True) if not bars.empty else bars

    checks: list[dict] = []
    warnings: list[str] = []
    hard_codes: list[str] = []
    hard_times: list[str] = []
    last_time = _str_time(watch.iloc[-1][time_col]) if len(watch) else ""

    # 1) 20EMA 收盘突破
    break_hits: list[dict] = []
    for _, row in watch.iterrows():
        if _ema_break_row(row, direction, p.break_tol_pct):
            close, ema20 = _num(row.get("close")), _num(row.get("ema20"))
            threshold = ema20 * (1 - p.break_tol_pct / 100) if direction == "long" else ema20 * (1 + p.break_tol_pct / 100)
            break_hits.append({
                "time": _str_time(row.get(time_col)),
                "close": _r(close),
                "ema20": _r(ema20),
                "threshold": _r(threshold),
            })
    ema_triggered = bool(break_hits)
    if ema_triggered:
        hard_codes.append("EMA20_CLOSE_BREAK")
        hard_times.append(break_hits[0]["time"])
    last_ema20 = _num(watch.iloc[-1].get("ema20")) if len(watch) else None
    last_close = _num(watch.iloc[-1].get("close")) if len(watch) else None
    checks.append(_check(
        "EMA20_CLOSE_BREAK",
        f"收盘{'跌破' if direction == 'long' else '站上'}{tf_label}20EMA",
        tf, ema_triggered, True,
        bar_time=break_hits[0]["time"] if ema_triggered else last_time,
        value=break_hits[-1]["close"] if ema_triggered else last_close,
        threshold=break_hits[-1]["threshold"] if ema_triggered else last_ema20,
        detail=(
            f"已收盘{tf_label}收盘 {break_hits[0]['close']} 越过 {tf_label}20EMA 容差 "
            f"{p.break_tol_pct}%（阈值 {break_hits[0]['threshold']}），共 {len(break_hits)} 次"
            if ema_triggered else
            f"最近已收盘{tf_label}收盘 {last_close} 未越过 {tf_label}20EMA 容差 {p.break_tol_pct}%"
        ),
        count=len(break_hits), bars=break_hits[-5:] if break_hits else None,
    ))

    # 2) 长影线簇 + 单根影线
    shadow_rows: list[dict] = []
    for _, row in watch.iterrows():
        metrics = shadow_metrics(row, row.get("atr"), p)
        level_hit = _shadow_at_key_level(row, direction, key_levels, p)
        flag = metrics.get("is_long_upper") if direction == "long" else metrics.get("is_long_lower")
        shadow_rows.append({
            "time": _str_time(row.get(time_col)),
            "valid": bool(metrics.get("valid")),
            "is_shadow": bool(flag),
            "at_key_level": bool(level_hit),
            "key_level": level_hit["label"] if level_hit else "",
            "upper_ratio": _r(metrics.get("upper_ratio"), 3),
            "lower_ratio": _r(metrics.get("lower_ratio"), 3),
            "upper_atr": _r(metrics.get("upper_atr"), 3),
            "lower_atr": _r(metrics.get("lower_atr"), 3),
            "reason": metrics.get("reason", ""),
        })

    shadow_code = "UPPER_SHADOW_CLUSTER" if direction == "long" else "LOWER_SHADOW_CLUSTER"
    shadow_name = "长上影" if direction == "long" else "长下影"
    first_cluster: Optional[dict] = None
    cluster_count = 0
    for i in range(len(shadow_rows)):
        if i + 1 < p.shadow_window:
            continue
        window = shadow_rows[i - p.shadow_window + 1: i + 1]
        if sum(1 for w in window if w["is_shadow"]) >= p.shadow_min_count:
            cluster_count += 1
            if first_cluster is None:
                first_cluster = {
                    "end_time": window[-1]["time"],
                    "count": sum(1 for w in window if w["is_shadow"]),
                    "bars": window,
                }
    cluster_triggered = first_cluster is not None
    if cluster_triggered:
        hard_codes.append(shadow_code)
        hard_times.append(first_cluster["end_time"])
    checks.append(_check(
        shadow_code,
        f"近{p.shadow_window}根{tf_label}出现{p.shadow_min_count}根{shadow_name}",
        tf, cluster_triggered, True,
        bar_time=first_cluster["end_time"] if cluster_triggered else last_time,
        count=first_cluster["count"] if cluster_triggered else 0,
        detail=(
            f"{tf_label}近{p.shadow_window}根中 {first_cluster['count']} 根满足"
            f"影线/振幅≥{p.shadow_ratio_min:.0%} 且影线≥{p.shadow_atr_mult}×ATR14"
            f"（窗口结束 {first_cluster['end_time']}）"
            if cluster_triggered else
            f"最近 {p.shadow_window} 根{tf_label}未出现 ≥{p.shadow_min_count} 根{shadow_name}"
        ),
        bars=first_cluster["bars"] if cluster_triggered else shadow_rows[-p.shadow_window:],
        extra={"window": p.shadow_window},
    ))

    recent_shadow = [w for w in shadow_rows[-p.shadow_window:] if w["is_shadow"]]
    single_triggered = bool(recent_shadow) and not cluster_triggered
    if single_triggered:
        warnings.append("SINGLE_SHADOW_WARNING")
    checks.append(_check(
        "SINGLE_SHADOW_WARNING",
        f"单根{shadow_name}（仅预警）",
        tf, single_triggered, False,
        bar_time=recent_shadow[-1]["time"] if recent_shadow else "",
        count=len(recent_shadow),
        detail=(
            f"最近 {p.shadow_window} 根{tf_label}出现 {len(recent_shadow)} 根{shadow_name}，"
            f"未达到簇条件（仅降级预警，不硬证伪）"
            if single_triggered else "未出现单根影线预警"
        ),
        bars=recent_shadow or None,
    ))

    # 3) 跌破 5/10EMA（仅预警）
    ema510_triggered = False
    ema510_detail = "未跌破5/10EMA"
    if len(watch):
        row = watch.iloc[-1]
        close = _num(row.get("close"))
        ema5, ema10 = _num(row.get("ema5")), _num(row.get("ema10"))
        if None not in (close, ema5, ema10):
            tol = p.break_tol_pct / 100
            if direction == "long":
                broken = close < ema5 * (1 - tol) or close < ema10 * (1 - tol)
            else:
                broken = close > ema5 * (1 + tol) or close > ema10 * (1 + tol)
            ema510_triggered = bool(broken)
            ema510_detail = (
                f"最近收盘 {close:g} 已{'跌破' if direction == 'long' else '站上'}"
                f" 5EMA {ema5:g} / 10EMA {ema10:g}（仅预警）"
                if broken else f"最近收盘 {close:g} 仍在 5EMA/10EMA "
                f"{'上方' if direction == 'long' else '下方'}"
            )
    if ema510_triggered:
        warnings.append("EMA5_EMA10_BREAK")
    checks.append(_check(
        "EMA5_EMA10_BREAK",
        f"收盘{'跌破' if direction == 'long' else '站上'}{tf_label}5/10EMA（仅预警）",
        tf, ema510_triggered, False,
        bar_time=last_time, detail=ema510_detail,
    ))

    # 4) 关键位拒绝（证据增强，不改变默认触发）
    reject_bars = [w for w in shadow_rows if w["at_key_level"]]
    reject_triggered = bool(reject_bars)
    checks.append(_check(
        "KEY_LEVEL_REJECTION",
        f"{shadow_name}发生在关键位（证据增强）",
        tf, reject_triggered, False,
        bar_time=reject_bars[-1]["time"] if reject_bars else "",
        count=len(reject_bars),
        detail=(
            f"{shadow_name}触及 {'、'.join(sorted({b['key_level'] for b in reject_bars if b['key_level']}))} "
            f"后收回，证据强度提升"
            if reject_triggered else "长影线未发生在关键位附近"
        ),
        bars=reject_bars or None,
    ))

    # 5) 关键位跌破/站上（证据增强 + 反手确认）
    level_break = _key_level_break(watch, time_col, direction, key_levels, p)
    checks.append(_check(
        "KEY_LEVEL_BREAK",
        f"收盘{'跌破' if direction == 'long' else '站上'}关键位（证据增强）",
        tf, bool(level_break), False,
        bar_time=level_break["bar_time"] if level_break else "",
        value=level_break["close"] if level_break else None,
        threshold=level_break["value"] if level_break else None,
        detail=(
            f"{level_break['bar_time']} 收盘 {level_break['close']} "
            f"{'跌破' if direction == 'long' else '站上'}{level_break['label']} {level_break['value']}"
            if level_break else "未跌破/站上关键位"
        ),
    ))

    # 6) 反向趋势结构（用于反手确认）
    opposite = "short" if direction == "long" else "long"
    dirs = bar_directions(watch, p)
    opposite_triggered = bool(dirs and dirs[-1] == opposite)
    checks.append(_check(
        "OPPOSITE_TREND",
        f"{tf_label}形成{'空头' if direction == 'long' else '多头'}结构（反手确认）",
        tf, opposite_triggered, False,
        bar_time=last_time,
        detail=(
            f"最近{tf_label}已形成{DIRECTION_LABELS.get(opposite, opposite)}结构"
            if opposite_triggered else f"最近{tf_label}未形成反向趋势结构"
        ),
    ))

    # 7) 趋势分类不再匹配（先 weakened，连续 expire_bars 根才 expired）
    mismatch_bars = 0
    for d in reversed(dirs):
        if d != direction:
            mismatch_bars += 1
        else:
            break
    if mismatch_bars > 0:
        warnings.append("TREND_MISMATCH")
    checks.append(_check(
        "TREND_MISMATCH",
        f"趋势分类不再匹配{direction_label}假设",
        tf, mismatch_bars > 0, False,
        bar_time=last_time, count=mismatch_bars,
        detail=(
            f"最近连续 {mismatch_bars} 根{tf_label}不再满足{direction_label}趋势分类"
            f"（连续 {p.expire_bars} 根将过期）"
            if mismatch_bars else f"{tf_label}趋势分类仍与{direction_label}假设匹配"
        ),
    ))

    # 辅助周期证据（不影响状态）
    auxiliary: list[dict] = []
    if aux_bars is not None and len(aux_bars):
        aux_tf = aux_timeframe or "hourly"
        aux_label = TIMEFRAME_LABELS.get(aux_tf, aux_tf)
        aux_last = aux_bars.iloc[-1]
        aux_break = _ema_break_row(aux_last, direction, p.break_tol_pct)
        aux_close, aux_ema20 = _num(aux_last.get("close")), _num(aux_last.get("ema20"))
        auxiliary.append({
            "code": "COUNTER_TF_BREAK",
            "label": f"{aux_label}收盘{'跌破' if direction == 'long' else '站上'}{aux_label}20EMA",
            "timeframe": aux_tf,
            "scope": "auxiliary",
            "triggered": bool(aux_break),
            "affects_status": False,
            "bar_time": _str_time(aux_last.get("time")),
            "value": _r(aux_close),
            "threshold": _r(aux_ema20),
            "detail": (
                f"{aux_label}走弱，但按{tf_label}假设不构成证伪，仅作辅助记录"
                if aux_break else f"{aux_label}未越过其20EMA"
            ),
        })
        aux_shadow = []
        for _, row in aux_bars.tail(p.shadow_window).iterrows():
            metrics = shadow_metrics(row, row.get("atr"), p)
            flag = metrics.get("is_long_upper") if direction == "long" else metrics.get("is_long_lower")
            if flag:
                aux_shadow.append(_str_time(row.get("time")))
        auxiliary.append({
            "code": "COUNTER_TF_SHADOW",
            "label": f"{aux_label}出现{shadow_name}",
            "timeframe": aux_tf,
            "scope": "auxiliary",
            "triggered": bool(aux_shadow),
            "affects_status": False,
            "bar_time": aux_shadow[-1] if aux_shadow else _str_time(aux_last.get("time")),
            "count": len(aux_shadow),
            "detail": (
                f"{aux_label}最近 {p.shadow_window} 根出现 {len(aux_shadow)} 根{shadow_name}，"
                f"不影响{tf_label}假设状态"
                if aux_shadow else f"{aux_label}未出现{shadow_name}"
            ),
        })

    # 盘中 provisional_warning：未收盘 K 越过 20EMA 只预警（R3）
    provisional = None
    if provisional_bars is not None and len(provisional_bars):
        last = provisional_bars.iloc[-1]
        if _ema_break_row(last, direction, p.break_tol_pct):
            close, ema20 = _num(last.get("close")), _num(last.get("ema20"))
            provisional = {
                "code": "EMA20_CLOSE_BREAK",
                "level": "provisional",
                "timeframe": tf,
                "bar_time": _str_time(last.get(time_col)),
                "value": _r(close),
                "threshold": _r(ema20),
                "detail": (
                    f"盘中{tf_label}最新价 {close} 越过{tf_label}20EMA {ema20}，"
                    f"未收盘不写证伪，收盘确认后才触发"
                ),
            }

    hard_times = [t for t in hard_times if t]
    return {
        "checks": checks,
        "auxiliary": auxiliary,
        "warnings": warnings,
        "hard_codes": hard_codes,
        "first_hard_at": min(hard_times) if hard_times else None,
        "ema_break_triggered": ema_triggered,
        "shadow_triggered": cluster_triggered,
        "key_level_break": level_break,
        "key_level_rejection": reject_triggered,
        "warning_codes": warnings,
        "mismatch_bars": mismatch_bars,
        "last_time": last_time,
        "last_close": last_close,
        "provisional": provisional,
    }


# ---------------------------------------------------------------------------
# 状态解析与动作
# ---------------------------------------------------------------------------
def resolve_hypothesis_state(hypothesis: dict, evidence: dict,
                             params: Optional[ProofParams] = None,
                             allow_expire: bool = True) -> dict:
    p = params or ProofParams()
    old_status = hypothesis.get("status") or "active"
    falsified_at = hypothesis.get("falsified_at")
    last_time = evidence.get("last_time") or ""

    if falsified_at:
        status = "falsified"
    elif evidence.get("hard_codes"):
        status = "falsified"
        falsified_at = evidence.get("first_hard_at")
    elif allow_expire and evidence.get("mismatch_bars", 0) >= p.expire_bars:
        status = "expired"
    elif evidence.get("warning_codes"):
        status = "weakened"
    else:
        status = "active"

    status_since = hypothesis.get("status_since") or hypothesis.get("established_at") or last_time
    if old_status != status:
        # 首次全量扫描发现的历史证伪，状态起点应为首次硬证伪 K 线而非最后一根 K
        status_since = (falsified_at or last_time) if status == "falsified" else last_time
    return {
        "status": status,
        "status_since": status_since,
        "falsified_at": falsified_at,
        "last_eval_date": last_time,
    }


def evidence_strength(status: str, evidence: dict) -> str:
    if status != "falsified":
        return "low"
    hard = set(evidence.get("hard_codes") or [])
    if "EMA20_CLOSE_BREAK" in hard and (
        "UPPER_SHADOW_CLUSTER" in hard
        or "LOWER_SHADOW_CLUSTER" in hard
        or evidence.get("key_level_break")
    ):
        return "high"
    return "medium" if hard else "low"


def _triggered_labels(evidence: dict, hard_only: bool = True) -> list[str]:
    labels = []
    for check in evidence.get("checks") or []:
        if not check.get("triggered"):
            continue
        if hard_only and not check.get("hard"):
            continue
        labels.append(check.get("label") or check.get("code"))
    return labels


def build_action(hypothesis: dict, evidence: dict, bars: pd.DataFrame,
                 key_levels: Optional[dict], params: Optional[ProofParams] = None) -> dict:
    p = params or ProofParams()
    status = hypothesis.get("status") or "active"
    direction = hypothesis.get("direction") or "long"
    tf = hypothesis.get("timeframe") or "daily"
    tf_label = TIMEFRAME_LABELS.get(tf, tf)
    long_side = direction == "long"
    execution = (
        f"信号基于已收盘{tf_label}，下一{'交易日' if tf == 'daily' else '小时'}开盘执行"
    )
    base = {
        "close": False, "reverse": False, "reverse_ready": False,
        "reason": [], "execution": execution,
    }

    if status == "active":
        return {**base, "code": "HOLD", "label": "持有原方向",
                "reason": [f"{tf_label}{DIRECTION_LABELS.get(direction, direction)}假设未被证伪"]}
    if status == "weakened":
        return {**base, "code": "WATCH", "label": "警戒观察",
                "reason": _triggered_labels(evidence, hard_only=False) + ["未触发硬证伪，不强制平仓"]}
    if status == "expired":
        return {**base, "code": "CLOSE_AND_WATCH", "label": "平仓观察", "close": True,
                "reason": ["假设周期趋势分类已不再匹配，假设过期", "非证伪退出，不建议直接反手"],
                "execution": "非证伪退出，由用户决定是否离场观察"}
    if status != "falsified":
        return {**base, "code": "NONE", "label": "无动作", "reason": []}

    confirm = _reverse_confirm(bars, direction, key_levels, p)
    reasons = _triggered_labels(evidence, hard_only=True)
    if evidence.get("key_level_break"):
        kb = evidence["key_level_break"]
        reasons.append(f"收盘{'跌破' if long_side else '站上'}{kb['label']} {kb['value']}")
    for aux in evidence.get("auxiliary") or []:
        if aux.get("triggered"):
            reasons.append(f"{aux['label']}（仅辅助，不构成证伪）")
    reasons.append(f"反手确认：{'已满足' if confirm['ready'] else '未满足'}（{'；'.join(confirm['reasons'])}）")

    if p.reverse_mode == "immediate":
        return {
            **base, "code": "REVERSE_SHORT" if long_side else "REVERSE_LONG",
            "label": "反手做空" if long_side else "反手做多",
            "close": True, "reverse": True, "reverse_ready": True,
            "reason": reasons,
        }
    return {
        **base, "code": "CLOSE_LONG" if long_side else "CLOSE_SHORT",
        "label": "平多" if long_side else "平空",
        "close": True, "reverse": False, "reverse_ready": bool(confirm["ready"]),
        "reason": reasons,
    }


def build_proof_levels(bars: pd.DataFrame, key_levels: Optional[dict],
                       direction: str, params: Optional[ProofParams] = None) -> dict:
    if bars is None or bars.empty:
        return {}
    last = bars.iloc[-1]
    close = _num(last.get("close"))
    if close is None:
        return {}
    ema5, ema10, ema20 = _num(last.get("ema5")), _num(last.get("ema10")), _num(last.get("ema20"))

    def pack(keys: list[tuple[str, str]]) -> list[dict]:
        rows = []
        for item in _level_items(key_levels, keys):
            rows.append({
                "key": item["key"], "label": item["label"], "value": _r(item["value"], 2),
                "dist_pct": _r((close / item["value"] - 1) * 100, 2),
            })
        rows.sort(key=lambda x: abs(x["dist_pct"] or 999))
        return rows

    defense_keys = SUPPORT_KEYS if direction == "long" else RESISTANCE_KEYS
    oppose_keys = RESISTANCE_KEYS if direction == "long" else SUPPORT_KEYS
    return {
        "close": _r(close),
        "ema5": _r(ema5),
        "ema10": _r(ema10),
        "ema20": _r(ema20),
        "ema20_dist_pct": _r((close / ema20 - 1) * 100, 2) if ema20 else None,
        "defense_levels": pack(defense_keys)[:4],
        "resistance_levels": pack(oppose_keys)[:4],
    }


def _proof_summary(hypothesis: dict, action: dict, evidence: dict) -> str:
    if not hypothesis:
        return "无趋势假设"
    status = hypothesis.get("status")
    tf_label = TIMEFRAME_LABELS.get(hypothesis.get("timeframe"), hypothesis.get("timeframe"))
    direction = DIRECTION_LABELS.get(hypothesis.get("direction"), hypothesis.get("direction"))
    if status == "falsified":
        triggers = "、".join(_triggered_labels(evidence, hard_only=True)) or "硬证伪条件"
        return f"{tf_label}{direction}假设已证伪：{triggers}"
    if status == "weakened":
        return f"{tf_label}{direction}假设出现预警，未触发硬证伪"
    if status == "expired":
        return f"{tf_label}{direction}假设已过期（趋势分类不再匹配）"
    if status == "active":
        return f"{tf_label}{direction}假设成立，未触发硬证伪"
    return f"{tf_label}{direction}假设"


def evaluate_hypothesis(bars: pd.DataFrame, hypothesis: dict,
                        params: Optional[ProofParams] = None,
                        key_levels: Optional[dict] = None,
                        aux_bars: Optional[pd.DataFrame] = None,
                        aux_timeframe: Optional[str] = None,
                        provisional_bars: Optional[pd.DataFrame] = None,
                        time_col: str = "time",
                        allow_expire: bool = True) -> dict:
    """对单个假设做一次完整评估（纯函数，不读写外部状态）。"""
    p = params or ProofParams()
    hyp = dict(hypothesis or {})
    evidence = collect_evidence(
        bars, hyp, p, key_levels, aux_bars, aux_timeframe, provisional_bars, time_col,
    )
    hyp.update(resolve_hypothesis_state(hyp, evidence, p, allow_expire=allow_expire))
    action = build_action(hyp, evidence, bars, key_levels, p)
    levels = build_proof_levels(bars, key_levels, hyp.get("direction") or "long", p)
    strength = evidence_strength(hyp.get("status"), evidence)
    return {
        "hypothesis": hyp,
        "status": hyp.get("status"),
        "proof_levels": levels,
        "checks": evidence["checks"],
        "auxiliary": evidence["auxiliary"],
        "warnings": evidence["warnings"],
        "provisional_warning": evidence.get("provisional"),
        "evidence_strength": strength,
        "action": action,
        "summary": _proof_summary(hyp, action, evidence),
        "rule_version": p.version,
        "params": p.snapshot(),
    }


# ---------------------------------------------------------------------------
# 假设生成与主入口
# ---------------------------------------------------------------------------

def _classify_closed(df: pd.DataFrame, time_col: str,
                     params: ProofParams) -> Optional[dict]:
    if df is None or len(df) < params.min_bars:
        return None
    last = df.iloc[-1]
    direction = row_direction(last, params)
    return {
        "direction": direction,
        "time": _str_time(last[time_col]),
        "close": _r(last.get("close")),
    }


def derive_main_hypothesis(daily_closed: pd.DataFrame, hourly_closed: pd.DataFrame,
                           params: Optional[ProofParams] = None) -> Optional[dict]:
    """按 4.1 优先级生成唯一主假设：日K优先，其次小时级。"""
    p = params or ProofParams()
    daily = _classify_closed(daily_closed, "date", p)
    hourly = _classify_closed(hourly_closed, "datetime", p)
    if daily and daily["direction"] != "range":
        direction = daily["direction"]
        return {
            "timeframe": "daily",
            "direction": direction,
            "trend_start_at": trend_start_at(daily_closed, direction, "date", p),
            "daily_trend": direction,
            "hourly_trend": hourly["direction"] if hourly else "range",
        }
    if daily and hourly and daily["direction"] == "range" and hourly["direction"] != "range":
        direction = hourly["direction"]
        return {
            "timeframe": "hourly",
            "direction": direction,
            "trend_start_at": trend_start_at(hourly_closed, direction, "datetime", p),
            "daily_trend": "range",
            "hourly_trend": direction,
        }
    return None


def _new_hypothesis(symbol: str, name: str, contract: str, main: dict,
                    bars: pd.DataFrame, time_col: str, now: datetime,
                    params: ProofParams, source: str = "system") -> dict:
    established_at = main.get("trend_start_at") or ""
    established_close = None
    for _, row in bars.iterrows():
        if _str_time(row[time_col]) == established_at:
            established_close = _r(row.get("close"))
            break
    hyp_id = f"{symbol}:{established_at}:{main['timeframe']}:{main['direction']}"
    return {
        "id": hyp_id,
        "symbol": symbol,
        "name": name,
        "contract": contract,
        "timeframe": main["timeframe"],
        "direction": main["direction"],
        "status": "active",
        "established_at": established_at,
        "established_close": established_close,
        "status_since": established_at,
        "falsified_at": None,
        "last_eval_date": _str_time(bars.iloc[-1][time_col]) if len(bars) else "",
        "source": source,
        "rule_version": params.version,
    }


def _empty_proof(as_of: dict, params: ProofParams,
                 transition: Optional[dict] = None,
                 reason: str = "") -> dict:
    return {
        "hypothesis": None,
        "status": "none",
        "proof_levels": {},
        "checks": [],
        "auxiliary": [],
        "warnings": [],
        "provisional_warning": None,
        "evidence_strength": "low",
        "action": {
            "code": "NONE", "label": "无假设", "close": False, "reverse": False,
            "reverse_ready": False, "reason": [reason or "日K与小时K均无趋势，不产生证伪与动作"],
            "execution": "",
        },
        "summary": reason or "无趋势假设",
        "rule_version": params.version,
        "params": params.snapshot(),
        "as_of": as_of,
        "transition": transition or {},
    }


def _resolve_for_run(symbol: str, name: str, contract: str,
                     prev: Optional[dict], main: Optional[dict],
                     daily_closed: pd.DataFrame, hourly_closed: pd.DataFrame,
                     now: datetime, params: ProofParams) -> tuple[Optional[dict], dict]:
    """决定本次评估使用的假设；返回 (hypothesis, transition)。"""
    transition = {
        "previous_id": (prev or {}).get("id"),
        "previous_status": (prev or {}).get("status"),
        "reason": "",
    }
    if prev is not None:
        prev_status = prev.get("status")
        prev_tf = prev.get("timeframe")
        prev_dir = prev.get("direction")
        if prev_status == "expired":
            prev = None
        elif prev_status == "falsified":
            if main is None:
                return prev, transition
            same = main["timeframe"] == prev_tf and main["direction"] == prev_dir
            fresh = (main.get("trend_start_at") or "") > (prev.get("falsified_at") or "")
            if fresh:
                transition["reason"] = (
                    f"{TIMEFRAME_LABELS.get(prev_tf, prev_tf)}"
                    f"{DIRECTION_LABELS.get(prev_dir, prev_dir)}假设已证伪，"
                    f"证伪后{'出现新的' if same else '出现反向'}"
                    f"{TIMEFRAME_LABELS.get(main['timeframe'], main['timeframe'])}"
                    f"{DIRECTION_LABELS.get(main['direction'], main['direction'])}趋势"
                )
                prev = None
            else:
                return prev, transition
        elif main is not None:
            same = main["timeframe"] == prev_tf and main["direction"] == prev_dir
            if same:
                return prev, transition
            # 日K趋势出现时归档小时级假设；日K震荡时先由过期规则处理，避免来回切换
            if prev_tf == "hourly" and main["timeframe"] == "daily":
                transition["reason"] = "日K出现明确趋势，小时级假设归档"
                prev = None
            elif prev_dir != main["direction"] and main["timeframe"] == prev_tf:
                transition["reason"] = "趋势方向反转，原假设归档"
                prev = None
            else:
                return prev, transition

    if prev is None:
        if main is None:
            return None, transition
        bars = daily_closed if main["timeframe"] == "daily" else hourly_closed
        time_col = "date" if main["timeframe"] == "daily" else "datetime"
        if bars is None or bars.empty:
            return None, transition
        return _new_hypothesis(symbol, name, contract, main, bars, time_col, now, params), transition
    return prev, transition


def evaluate_trend_proof(symbol: str, name: str, contract: str,
                         daily_ind: pd.DataFrame, hourly_ind: pd.DataFrame,
                         judged: Optional[dict] = None,
                         prev_hypothesis: Optional[dict] = None,
                         params: Optional[ProofParams] = None,
                         now: Optional[datetime] = None) -> dict:
    """系统主假设评估入口：日K优先、周期绑定、已收盘K全量扫描。"""
    p = params or ProofParams()
    now = now or datetime.now()
    daily_closed = closed_bars(daily_ind, "daily", "date", now, p)
    hourly_closed = closed_bars(hourly_ind, "hourly", "datetime", now, p)
    as_of = {
        "daily": _str_time(daily_closed.iloc[-1]["date"]) if len(daily_closed) else "",
        "hourly": _str_time(hourly_closed.iloc[-1]["datetime"]) if len(hourly_closed) else "",
    }
    levels = ((judged or {}).get("position") or {}).get("levels") or {}

    prev = dict(prev_hypothesis) if prev_hypothesis else None
    transition = {
        "previous_id": (prev or {}).get("id"),
        "previous_status": (prev or {}).get("status"),
        "reason": "",
    }
    if prev and contract and prev.get("contract") and prev["contract"].lower() != contract.lower():
        transition["reason"] = f"主力合约由 {prev['contract']} 变为 {contract}，旧假设归档"
        prev = None

    main = derive_main_hypothesis(daily_closed, hourly_closed, p)
    hyp, run_transition = _resolve_for_run(
        symbol, name, contract, prev, main, daily_closed, hourly_closed, now, p,
    )
    if run_transition.get("reason"):
        transition["reason"] = run_transition["reason"]
    if hyp is None:
        return _empty_proof(as_of, p, transition)

    bars = daily_closed if hyp.get("timeframe") == "daily" else hourly_closed
    time_col = "date" if hyp.get("timeframe") == "daily" else "datetime"
    aux = hourly_closed if hyp.get("timeframe") == "daily" else daily_closed
    aux_col = "datetime" if hyp.get("timeframe") == "daily" else "date"
    aux_tf = "hourly" if hyp.get("timeframe") == "daily" else "daily"

    if bars is None or len(bars) < p.min_bars:
        proof = {
            "hypothesis": hyp, "status": hyp.get("status"), "proof_levels": {},
            "checks": [], "auxiliary": [], "warnings": ["K线不足，暂不评估"],
            "provisional_warning": None, "evidence_strength": "low",
            "action": {"code": "HOLD", "label": "数据不足", "close": False,
                       "reverse": False, "reverse_ready": False,
                       "reason": [f"已收盘K线不足 {p.min_bars} 根"], "execution": ""},
            "summary": "K线不足，暂不评估证伪", "rule_version": p.version,
            "params": p.snapshot(), "as_of": as_of, "transition": transition,
        }
        return proof

    # 统一时间列名，供纯函数使用
    bars_view = bars.copy()
    bars_view["time"] = bars_view[time_col].astype(str)
    aux_view = aux.copy() if aux is not None and len(aux) else None
    if aux_view is not None:
        aux_view["time"] = aux_view[aux_col].astype(str)
    provisional_view = None
    if hyp.get("timeframe") == "daily":
        prov = unclosed_bars(daily_ind, "daily", "date", now, p)
        if len(prov):
            provisional_view = prov.copy()
            provisional_view["time"] = provisional_view["date"].astype(str)
    else:
        prov = unclosed_bars(hourly_ind, "hourly", "datetime", now, p)
        if len(prov):
            provisional_view = prov.copy()
            provisional_view["time"] = provisional_view["datetime"].astype(str)

    proof = evaluate_hypothesis(
        bars_view, hyp, p, levels, aux_view, aux_tf, provisional_view, "time",
    )
    proof["as_of"] = as_of
    proof["transition"] = transition
    return proof


# ---------------------------------------------------------------------------
# 命令行回放（验收用）
# ---------------------------------------------------------------------------

def _resolve_position_root() -> Path:
    try:
        from core.settings import settings

        root = Path(settings.DATA_ROOT_DIR)
        if not root.is_absolute():
            root = Path(__file__).resolve().parents[1] / root
        return root / "position"
    except Exception:
        return Path(__file__).resolve().parents[1] / "data" / "qihuo" / "database" / "position"


def main() -> int:
    from modules.position_judge import add_indicators, analyze_variety, load_kline, prepare_kline

    parser = argparse.ArgumentParser(description="趋势证伪回放（读取 position 数据缓存）")
    parser.add_argument("--varieties", default="all", help="all 或逗号分隔品种代码，如 EB,CU")
    parser.add_argument("--contracts", default="", help="手工指定合约目录，如 EB=eb2702")
    parser.add_argument("--data", default=str(_resolve_position_root()), help="position 数据目录")
    args = parser.parse_args()

    data_dir = Path(args.data)
    if not data_dir.exists():
        print(f"数据目录不存在: {data_dir}")
        return 2
    manual = {}
    for pair in args.contracts.split(","):
        if "=" in pair:
            key, value = pair.split("=", 1)
            manual[key.strip().upper()] = value.strip().lower()

    wanted = [s.strip().upper() for s in args.varieties.split(",") if s.strip()]
    dirs = sorted([p for p in data_dir.iterdir() if p.is_dir()])
    if args.varieties.lower() != "all":
        dirs = [p for p in dirs if p.name.upper() in wanted]

    proof_params = ProofParams()
    for variety_dir in dirs:
        symbol = variety_dir.name.upper()
        try:
            contract_dir = None
            if symbol in manual:
                contract_dir = variety_dir / manual[symbol]
            else:
                for cand in sorted(variety_dir.iterdir()):
                    if cand.is_dir() and (cand / "daily.csv").exists() and (cand / "60min.csv").exists():
                        contract_dir = cand
                        break
            if contract_dir is None:
                print(f"[SKIP] {symbol}: 缺少 daily.csv / 60min.csv")
                continue
            daily = load_kline(contract_dir / "daily.csv", "date")
            hourly = load_kline(contract_dir / "60min.csv", "datetime")
            judged = analyze_variety(symbol, symbol, daily, hourly, contract_dir.name.upper())
            daily_ind = add_indicators(prepare_kline(daily, "date"))
            hourly_ind = add_indicators(prepare_kline(hourly, "datetime"))
            proof = evaluate_trend_proof(
                symbol, symbol, contract_dir.name.upper(), daily_ind, hourly_ind, judged,
            )
            hyp = proof.get("hypothesis") or {}
            print(
                f"[{symbol}] {hyp.get('timeframe', '-')}/{hyp.get('direction', '-')} "
                f"status={proof.get('status')} action={proof.get('action', {}).get('code')} "
                f"strength={proof.get('evidence_strength')} | {proof.get('summary')}"
            )
            print(json.dumps(proof.get("checks") or [], ensure_ascii=False, indent=2)[:2000])
        except Exception as exc:
            print(f"[FAIL] {symbol}: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
