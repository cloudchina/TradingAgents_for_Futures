#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""日K / 小时K 位置判断（可复用模块）

数据来源（由 services/position_service.py 采集）：
    <DATA_ROOT_DIR>/position/<SYM>/<contract>/daily.csv
    <DATA_ROOT_DIR>/position/<SYM>/<contract>/60min.csv

判断框架
--------
1) 单周期趋势：3EMA(5/10/20) 与 MACD(34/55/9) 同时满足才认定趋势，否则震荡
   - 多头：EMA5 > EMA10 > EMA20 且 MACD 处于多头区
   - 空头：EMA5 < EMA10 < EMA20 且 MACD 处于空头区
   - MACD 默认按零轴判定（DIF、DEA 同处零轴上/下），这样 2-3 根回调K不会立刻把趋势
     打成震荡；可通过 Params.macd_mode 切换为 cross / cross_zero（金叉口径）
2) 总体趋势：以日K为主（日K多头→多头趋势，日K空头→空头趋势，日K震荡→震荡），
   小时K用于确认与定位；同时输出 strict_trend（日/小时同时同向才算趋势）作为严格口径
3) 趋势内位置（空头对称）：
   1a 加速阶段：回调止于小时5EMA，跳空低开也收在小时5EMA之上
   1b 平稳阶段：连续2-3根日K阴K回调，收盘不破日5EMA
   1c 极端回调：持续回调不破日20EMA，阴K越多、收盘越贴近20EMA越好
4) 震荡位置：
   a W型底 / M型顶（15根日K内）
   b 大行情后形成的日K箱体（30根日K内）

对外接口
--------
    from modules.position_judge import (
        load_kline, analyze_variety, judge_position, judge_prepared, Params,
    )
    result = analyze_variety("RB", "螺纹钢", daily_df, hourly_df, contract="RB0")
    # 已算好指标（add_indicators）时可跳过重复计算，供历史回测批量调用
    result = judge_prepared(daily_with_indicators, hourly_with_indicators)

命令行（在 backend 目录执行）
------
    python -m modules.position_judge                 # 判断 position 数据目录下全部品种
    python -m modules.position_judge --varieties RB,CU
    python -m modules.position_judge --out position/output
    python -m modules.position_judge --charts        # 仅命中形态（1a/1b/1c/W/M/箱体）生成蜡烛图
    python -m modules.position_judge --charts all    # 全部品种生成蜡烛图
蜡烛图输出：<输出目录>/charts/<SYM>_<contract>_<code>.png
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT.parent / "config" / "commodities.yaml"


def _resolve_data_root() -> Path:
    """数据根目录：优先跟随后端 DATA_ROOT_DIR，取不到时回退到 backend/data/qihuo/database。"""
    fallback = ROOT.parent / "data" / "qihuo" / "database"
    try:
        from core.settings import settings  # 延迟导入，保证模块可脱离后端单独运行

        root = Path(settings.DATA_ROOT_DIR)
    except Exception:
        return fallback
    if not root.is_absolute():
        # backend/.env 里是相对路径（./data/qihuo/database），按 backend 目录解析，
        # 避免因执行目录不同而落到别处
        root = ROOT.parent / root
    return root


DEFAULT_DATA_DIR = _resolve_data_root() / "position"
DEFAULT_OUT_DIR = DEFAULT_DATA_DIR / "output"


@dataclass
class Params:
    """位置判断参数（所有阈值集中在这里，便于其他程序复用/调整）。"""

    # 指标
    ema_fast: int = 5
    ema_mid: int = 10
    ema_slow: int = 20
    macd_fast: int = 34
    macd_slow: int = 55
    macd_signal: int = 9
    macd_mode: str = "zero_axis"  # zero_axis | cross | cross_zero
    atr_period: int = 14
    min_bars: int = 60

    # “附近 / 跌破”容差（百分比）
    touch_tol_pct: float = 0.8
    break_tol_pct: float = 0.3

    # 回调/反弹分析
    swing_window: int = 20
    hourly_recent: int = 8
    near_ema20_tol_pct: float = 2.0
    extreme_drawdown_atr_mult: float = 0.8
    extreme_drawdown_min_pct: float = 2.0
    extreme_near_atr_mult: float = 0.8

    # W底/M顶（15根日K内）
    wm_window: int = 15
    pivot_span: int = 2
    wm_similar_tol_pct: float = 1.5
    wm_min_bounce_pct: float = 1.5

    # 大行情后箱体（30根日K内）
    box_window: int = 30
    box_prior_lookback: int = 20
    box_touch_tol_pct: float = 0.6
    box_prior_move_min_pct: float = 5.0
    box_prior_atr_mult: float = 3.0
    box_height_max_ratio: float = 0.618


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _r(value: Any, nd: int = 4) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    return round(v, nd)


def _yn(value: Any) -> str:
    return "是" if value else "否"


def _consecutive(flags: list[bool]) -> int:
    n = 0
    for flag in reversed(flags):
        if flag:
            n += 1
        else:
            break
    return n


def _last_streak(df: pd.DataFrame, bearish: bool) -> pd.DataFrame:
    flags = (df["close"] < df["open"]) if bearish else (df["close"] > df["open"])
    n = _consecutive(flags.tolist())
    return df.tail(n) if n else df.iloc[0:0]


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        obj = float(obj)
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if isinstance(obj, pd.Timestamp):
        return obj.strftime("%Y-%m-%d %H:%M:%S")
    return obj


# ---------------------------------------------------------------------------
# 数据与指标
# ---------------------------------------------------------------------------

def prepare_kline(df: pd.DataFrame, time_col: str, drop_future: bool = True) -> pd.DataFrame:
    """标准化 K 线：数值化、按时间排序、去重；默认丢弃晚于当前时间的未完成K线。"""
    if time_col not in df.columns:
        raise ValueError(f"缺少时间列 {time_col}，实际列: {list(df.columns)}")
    out = df.copy()
    for col in ("open", "high", "low", "close"):
        out[col] = pd.to_numeric(out[col], errors="coerce")
    out = out.dropna(subset=["open", "high", "low", "close"])
    out[time_col] = out[time_col].astype(str)
    out = out.sort_values(time_col).drop_duplicates(subset=[time_col], keep="last")
    if drop_future:
        ts = pd.to_datetime(out[time_col], errors="coerce")
        out = out[ts <= pd.Timestamp.now()]
    return out.reset_index(drop=True)


def load_kline(path: str | Path, time_col: str, drop_future: bool = True) -> pd.DataFrame:
    df = pd.read_csv(path, encoding="utf-8-sig")
    return prepare_kline(df, time_col, drop_future)


def add_indicators(df: pd.DataFrame, params: Params | None = None) -> pd.DataFrame:
    """3EMA + MACD(34/55/9) + ATR + EMA 斜率。"""
    p = params or Params()
    out = df.copy()
    close = out["close"]

    out[f"ema{p.ema_fast}"] = close.ewm(span=p.ema_fast, adjust=False).mean()
    out[f"ema{p.ema_mid}"] = close.ewm(span=p.ema_mid, adjust=False).mean()
    out[f"ema{p.ema_slow}"] = close.ewm(span=p.ema_slow, adjust=False).mean()

    out["dif"] = close.ewm(span=p.macd_fast, adjust=False).mean() - close.ewm(
        span=p.macd_slow, adjust=False
    ).mean()
    out["dea"] = out["dif"].ewm(span=p.macd_signal, adjust=False).mean()
    out["hist"] = 2 * (out["dif"] - out["dea"])

    prev_close = close.shift(1)
    tr = pd.concat(
        [
            out["high"] - out["low"],
            (out["high"] - prev_close).abs(),
            (out["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["atr"] = tr.rolling(p.atr_period, min_periods=5).mean()

    out["ema5_slope"] = (out[f"ema{p.ema_fast}"] / out[f"ema{p.ema_fast}"].shift(5) - 1) * 100
    out["ema20_slope"] = (out[f"ema{p.ema_slow}"] / out[f"ema{p.ema_slow}"].shift(5) - 1) * 100
    return out


# ---------------------------------------------------------------------------
# 趋势判断（单周期）
# ---------------------------------------------------------------------------

def classify_timeframe(df: pd.DataFrame, time_col: str, params: Params | None = None) -> dict:
    """单周期趋势：3EMA 与 MACD 同时满足才认定趋势，否则震荡。"""
    p = params or Params()
    if len(df) < p.min_bars:
        raise ValueError(f"K线不足：{len(df)} < {p.min_bars}")

    last = df.iloc[-1]
    close = float(last["close"])
    ema5, ema10, ema20 = (float(last[f"ema{p.ema_fast}"]), float(last[f"ema{p.ema_mid}"]),
                          float(last[f"ema{p.ema_slow}"]))
    dif, dea = float(last["dif"]), float(last["dea"])

    ema_bull = ema5 > ema10 > ema20
    ema_bear = ema5 < ema10 < ema20
    if p.macd_mode == "zero_axis":
        macd_bull = dif > 0 and dea > 0
        macd_bear = dif < 0 and dea < 0
    elif p.macd_mode == "cross":
        macd_bull = dif > dea
        macd_bear = dif < dea
    elif p.macd_mode == "cross_zero":
        macd_bull = dif > dea and dif > 0
        macd_bear = dif < dea and dif < 0
    else:
        raise ValueError(f"不支持的 macd_mode: {p.macd_mode}")

    if ema_bull and macd_bull:
        trend = "多头"
    elif ema_bear and macd_bear:
        trend = "空头"
    else:
        trend = "震荡"

    atr = float(last["atr"]) if pd.notna(last["atr"]) else close * 0.01
    return {
        "time": str(last[time_col]),
        "close": _r(close),
        "trend": trend,
        "ema_bullish": bool(ema_bull),
        "ema_bearish": bool(ema_bear),
        "macd_bullish": bool(macd_bull),
        "macd_bearish": bool(macd_bear),
        "ema": {
            "ema5": _r(ema5),
            "ema10": _r(ema10),
            "ema20": _r(ema20),
            "dist_ema5_pct": _r((close / ema5 - 1) * 100),
            "dist_ema10_pct": _r((close / ema10 - 1) * 100),
            "dist_ema20_pct": _r((close / ema20 - 1) * 100),
            "ema5_slope_pct": _r(last["ema5_slope"]),
            "ema20_slope_pct": _r(last["ema20_slope"]),
        },
        "macd": {
            "dif": _r(dif),
            "dea": _r(dea),
            "hist": _r(last["hist"]),
            "above_zero": bool(dif > 0 and dea > 0),
            "below_zero": bool(dif < 0 and dea < 0),
            "golden_cross": bool(dif > dea),
        },
        "atr": _r(atr),
        "atr_pct": _r(atr / close * 100),
    }


def combine_trend(daily: dict, hourly: dict) -> dict:
    """总体趋势：日K为主，小时K确认；另给严格口径 strict_trend。"""
    d_trend, h_trend = daily["trend"], hourly["trend"]
    if d_trend in ("多头", "空头"):
        overall = f"{d_trend}趋势"
        suffix = {"多头": "多头", "空头": "空头", "震荡": "震荡"}[h_trend]
        if h_trend == d_trend:
            label = f"{d_trend}趋势（日/小时共振）"
        elif h_trend == "震荡":
            label = f"{d_trend}趋势（小时震荡）"
        else:
            label = f"{d_trend}趋势（小时{suffix}，趋势内回调）"
    else:
        overall = "震荡"
        label = f"震荡（日K震荡，小时{h_trend}）"

    if d_trend == h_trend and d_trend in ("多头", "空头"):
        strict = f"{d_trend}趋势"
    else:
        strict = "震荡"

    return {
        "overall": overall,
        "label": label,
        "strict": strict,
        "aligned": bool(d_trend == h_trend and d_trend != "震荡"),
        "daily_trend": d_trend,
        "hourly_trend": h_trend,
    }


# ---------------------------------------------------------------------------
# 回调 / 反弹度量
# ---------------------------------------------------------------------------

def bull_pullback_metrics(df: pd.DataFrame, params: Params | None = None,
                          time_col: str = "date") -> dict:
    """多头趋势下，从最近高点开始的回调度量。"""
    p = params or Params()
    last = df.iloc[-1]
    close = float(last["close"])
    atr = float(last["atr"]) if pd.notna(last["atr"]) else close * 0.01

    tail = df.tail(p.swing_window)
    hi_idx = tail["high"].idxmax()
    swing_high = float(df.loc[hi_idx, "high"])
    leg = df.loc[hi_idx:].iloc[1:]
    if leg.empty:
        leg = df.tail(1)

    drawdown_pct = (swing_high - close) / swing_high * 100 if swing_high else 0.0
    consec_bear = _consecutive((df["close"] < df["open"]).tolist())
    streak = _last_streak(df, bearish=True)

    ema5 = float(last[f"ema{p.ema_fast}"])
    ema10 = float(last[f"ema{p.ema_mid}"])
    ema20 = float(last[f"ema{p.ema_slow}"])
    dist5 = (close / ema5 - 1) * 100
    dist10 = (close / ema10 - 1) * 100
    dist20 = (close / ema20 - 1) * 100

    break5 = bool((leg["close"] < leg[f"ema{p.ema_fast}"] * (1 - p.break_tol_pct / 100)).any())
    break10 = bool((leg["close"] < leg[f"ema{p.ema_mid}"] * (1 - p.break_tol_pct / 100)).any())
    break20 = bool((leg["close"] < leg[f"ema{p.ema_slow}"] * (1 - p.break_tol_pct / 100)).any())
    touch5 = bool((leg["low"] <= leg[f"ema{p.ema_fast}"] * (1 + p.touch_tol_pct / 100)).any())
    touch20 = bool((leg["low"] <= leg[f"ema{p.ema_slow}"] * (1 + p.touch_tol_pct / 100)).any())

    min_abs_dist20 = float((leg["close"] / leg[f"ema{p.ema_slow}"] - 1).abs().min() * 100)
    held5_streak = bool(
        len(streak)
        and (streak["close"] >= streak[f"ema{p.ema_fast}"] * (1 - p.break_tol_pct / 100)).all()
    )

    return {
        "swing_high": _r(swing_high),
        "swing_high_time": str(df.loc[hi_idx, time_col]),
        "bars_since_high": int(len(df) - 1 - df.index.get_loc(hi_idx)),
        "drawdown_pct": _r(drawdown_pct),
        "consec_bear": int(consec_bear),
        "close_below_ema5": bool(dist5 < -p.break_tol_pct),
        "close_below_ema10": bool(dist10 < -p.break_tol_pct),
        "break_ema5": break5,
        "break_ema10": break10,
        "break_ema20": break20,
        "touch_ema5": touch5,
        "touch_ema20": touch20,
        "held_ema5_streak": held5_streak,
        "dist_ema5_pct": _r(dist5),
        "dist_ema10_pct": _r(dist10),
        "dist_ema20_pct": _r(dist20),
        "min_abs_dist_ema20_pct": _r(min_abs_dist20),
        "ema5": _r(ema5),
        "ema10": _r(ema10),
        "ema20": _r(ema20),
        "atr": _r(atr),
        "atr_pct": _r(atr / close * 100),
    }


def bear_pullback_metrics(df: pd.DataFrame, params: Params | None = None,
                          time_col: str = "date") -> dict:
    """空头趋势下，从最近低点开始的反弹度量。"""
    p = params or Params()
    last = df.iloc[-1]
    close = float(last["close"])
    atr = float(last["atr"]) if pd.notna(last["atr"]) else close * 0.01

    tail = df.tail(p.swing_window)
    lo_idx = tail["low"].idxmin()
    swing_low = float(df.loc[lo_idx, "low"])
    leg = df.loc[lo_idx:].iloc[1:]
    if leg.empty:
        leg = df.tail(1)

    rebound_pct = (close - swing_low) / swing_low * 100 if swing_low else 0.0
    consec_bull = _consecutive((df["close"] > df["open"]).tolist())
    streak = _last_streak(df, bearish=False)

    ema5 = float(last[f"ema{p.ema_fast}"])
    ema10 = float(last[f"ema{p.ema_mid}"])
    ema20 = float(last[f"ema{p.ema_slow}"])
    dist5 = (close / ema5 - 1) * 100
    dist10 = (close / ema10 - 1) * 100
    dist20 = (close / ema20 - 1) * 100

    break5 = bool((leg["close"] > leg[f"ema{p.ema_fast}"] * (1 + p.break_tol_pct / 100)).any())
    break10 = bool((leg["close"] > leg[f"ema{p.ema_mid}"] * (1 + p.break_tol_pct / 100)).any())
    break20 = bool((leg["close"] > leg[f"ema{p.ema_slow}"] * (1 + p.break_tol_pct / 100)).any())
    touch5 = bool((leg["high"] >= leg[f"ema{p.ema_fast}"] * (1 - p.touch_tol_pct / 100)).any())
    touch20 = bool((leg["high"] >= leg[f"ema{p.ema_slow}"] * (1 - p.touch_tol_pct / 100)).any())

    min_abs_dist20 = float((leg["close"] / leg[f"ema{p.ema_slow}"] - 1).abs().min() * 100)
    held5_streak = bool(
        len(streak)
        and (streak["close"] <= streak[f"ema{p.ema_fast}"] * (1 + p.break_tol_pct / 100)).all()
    )

    return {
        "swing_low": _r(swing_low),
        "swing_low_time": str(df.loc[lo_idx, time_col]),
        "bars_since_low": int(len(df) - 1 - df.index.get_loc(lo_idx)),
        "rebound_pct": _r(rebound_pct),
        "consec_bull": int(consec_bull),
        "close_above_ema5": bool(dist5 > p.break_tol_pct),
        "close_above_ema10": bool(dist10 > p.break_tol_pct),
        "break_ema5": break5,
        "break_ema10": break10,
        "break_ema20": break20,
        "touch_ema5": touch5,
        "touch_ema20": touch20,
        "held_ema5_streak": held5_streak,
        "dist_ema5_pct": _r(dist5),
        "dist_ema10_pct": _r(dist10),
        "dist_ema20_pct": _r(dist20),
        "min_abs_dist_ema20_pct": _r(min_abs_dist20),
        "ema5": _r(ema5),
        "ema10": _r(ema10),
        "ema20": _r(ema20),
        "atr": _r(atr),
        "atr_pct": _r(atr / close * 100),
    }


def hourly_momentum_metrics(df: pd.DataFrame, direction: str, params: Params | None = None) -> dict:
    """小时线近端动量：是否守住 5EMA、是否回踩 5EMA、跳空后收回、5EMA 斜率。"""
    p = params or Params()
    last = df.iloc[-1]
    close = float(last["close"])
    ema5 = float(last[f"ema{p.ema_fast}"])
    ema10 = float(last[f"ema{p.ema_mid}"])
    recent_start = max(0, len(df) - p.hourly_recent)
    recent = df.iloc[recent_start:]
    atr_pct = float(last["atr"]) / close * 100 if pd.notna(last["atr"]) else 1.0
    touch_tol = max(p.touch_tol_pct, 0.25 * atr_pct)
    deep_tol = max(2 * p.touch_tol_pct, 0.6 * atr_pct)

    if direction == "bull":
        hold5 = close >= ema5 * (1 - p.break_tol_pct / 100)
        touched5 = bool((recent["low"] <= recent[f"ema{p.ema_fast}"] * (1 + touch_tol / 100)).any())
        deep_below = bool((recent["low"] < recent[f"ema{p.ema_fast}"] * (1 - deep_tol / 100)).any())
        gap_hold = False
        for i in range(max(1, recent_start), len(df)):
            row, prev = df.iloc[i], df.iloc[i - 1]
            if row["open"] < min(row[f"ema{p.ema_fast}"], prev["close"]) and row["close"] > row[f"ema{p.ema_fast}"]:
                gap_hold = True
                break
    else:
        hold5 = close <= ema5 * (1 + p.break_tol_pct / 100)
        touched5 = bool((recent["high"] >= recent[f"ema{p.ema_fast}"] * (1 - touch_tol / 100)).any())
        deep_below = bool((recent["high"] > recent[f"ema{p.ema_fast}"] * (1 + deep_tol / 100)).any())
        gap_hold = False
        for i in range(max(1, recent_start), len(df)):
            row, prev = df.iloc[i], df.iloc[i - 1]
            if row["open"] > max(row[f"ema{p.ema_fast}"], prev["close"]) and row["close"] < row[f"ema{p.ema_fast}"]:
                gap_hold = True
                break

    dist5 = (close / ema5 - 1) * 100
    return {
        "close": _r(close),
        "ema5": _r(ema5),
        "ema10": _r(ema10),
        "hold_ema5": bool(hold5),
        "touch_ema5": bool(touched5),
        "deep_beyond_ema5": bool(deep_below),
        "touch_tol_pct": _r(touch_tol),
        "deep_tol_pct": _r(deep_tol),
        "gap_hold_ema5": bool(gap_hold),
        "ema5_trend_side": bool(ema5 > ema10) if direction == "bull" else bool(ema5 < ema10),
        "dist_ema5_pct": _r(dist5),
        "ema5_slope_pct": _r(last["ema5_slope"]),
        "atr_pct": _r(atr_pct),
    }


# ---------------------------------------------------------------------------
# 趋势内位置
# ---------------------------------------------------------------------------

def _levels(daily: dict, hourly: dict, daily_trend: dict, hourly_trend: dict) -> dict:
    return {
        "ema5_daily": daily_trend["ema"]["ema5"],
        "ema10_daily": daily_trend["ema"]["ema10"],
        "ema20_daily": daily_trend["ema"]["ema20"],
        "ema5_hourly": hourly_trend["ema"]["ema5"],
        "ema10_hourly": hourly_trend["ema"]["ema10"],
        "ema20_hourly": hourly_trend["ema"]["ema20"],
        "swing_high": daily.get("swing_high"),
        "swing_low": daily.get("swing_low"),
        "close_daily": daily_trend["close"],
        "close_hourly": hourly_trend["close"],
    }


def _bull_position(daily_df: pd.DataFrame, hourly_df: pd.DataFrame,
                   daily_trend: dict, hourly_trend: dict, params: Params) -> dict:
    p = params
    pm = bull_pullback_metrics(daily_df, p, "date")
    hm = hourly_momentum_metrics(hourly_df, "bull", p)

    levels = _levels({}, {}, daily_trend, hourly_trend)
    levels.update({
        "ema5_daily": pm["ema5"],
        "ema10_daily": pm["ema10"],
        "ema20_daily": pm["ema20"],
        "swing_high": pm["swing_high"],
    })
    base_metrics = {"pullback": pm, "hourly": hm}

    # 1) 多头结构破坏
    if pm["break_ema20"]:
        reasons = [
            f"回调段收盘曾跌破日20EMA（容差{p.break_tol_pct}%），多头结构破坏",
            f"自高点回撤 {pm['drawdown_pct']:.2f}%，当前收盘距20EMA {pm['dist_ema20_pct']:.2f}%",
        ]
        return _state(
            "BULL_BROKEN", "多头-结构破坏（收盘跌破日20EMA）", "多头趋势", "偏空", None,
            reasons, levels, base_metrics,
        )

    # 2) 1c 极端回调：持续回调、未破20EMA、收盘贴近20EMA
    near20_limit = max(p.near_ema20_tol_pct, p.extreme_near_atr_mult * (pm["atr_pct"] or 0))
    dd_limit = max(p.extreme_drawdown_min_pct, p.extreme_drawdown_atr_mult * (pm["atr_pct"] or 0))
    if (pm["drawdown_pct"] is not None and pm["drawdown_pct"] >= dd_limit
            and pm["close_below_ema10"]
            and abs(pm["dist_ema20_pct"] or 999) <= near20_limit):
        tight_limit = max(1.0, 0.4 * (pm["atr_pct"] or 0))
        tight = abs(pm["dist_ema20_pct"] or 999) <= tight_limit
        quality = "强" if tight and pm["consec_bear"] >= 2 else "中"
        if not pm["touch_ema20"]:
            quality = "弱"
        reasons = [
            f"自高点 {pm['swing_high']} 回撤 {pm['drawdown_pct']:.2f}%，回调进入日20EMA附近",
            f"当前收盘距日20EMA {pm['dist_ema20_pct']:.2f}%（最近收盘距离 {pm['min_abs_dist_ema20_pct']:.2f}%）",
            f"连续阴K {pm['consec_bear']} 根，收盘未有效跌破20EMA（容差{p.break_tol_pct}%内）",
            "收盘越贴近20EMA、阴K越连续，位置质量越高",
        ]
        return _state(
            "BULL_1C", "多头-1c 极端回调（回踩日20EMA未破）", "多头趋势", "偏多",
            quality, reasons, levels, base_metrics,
        )

    # 3) 1b 平稳回调：连续2-3根阴K，收盘不破日5EMA
    if (pm["consec_bear"] >= 2 and pm["held_ema5_streak"]
            and (pm["dist_ema5_pct"] or -999) >= -p.break_tol_pct):
        quality = "强" if 2 <= pm["consec_bear"] <= 3 and pm["touch_ema5"] else "中"
        reasons = [
            f"日线连续 {pm['consec_bear']} 根阴K回调",
            f"这组阴K收盘均未有效跌破日5EMA（容差{p.break_tol_pct}%内）",
            f"最近收盘距日5EMA {pm['dist_ema5_pct']:.2f}%，回调低点已触及5EMA附近：{_yn(pm['touch_ema5'])}",
        ]
        return _state(
            "BULL_1B", "多头-1b 平稳阶段（连续阴K回踩日5EMA不破）", "多头趋势", "偏多",
            quality, reasons, levels, base_metrics,
        )

    # 4) 跌破日5EMA但守住20EMA：5EMA 与 20EMA 之间的深度回调
    if (pm["dist_ema5_pct"] or 0) < -p.break_tol_pct:
        quality = "中" if pm["touch_ema20"] or abs(pm["dist_ema20_pct"] or 999) <= near20_limit else "弱"
        reasons = [
            f"收盘已跌破日5EMA（距5EMA {pm['dist_ema5_pct']:.2f}%）",
            f"仍守住日20EMA（距20EMA {pm['dist_ema20_pct']:.2f}%），处于5EMA与20EMA之间",
            f"自高点回撤 {pm['drawdown_pct']:.2f}%，连续阴K {pm['consec_bear']} 根",
        ]
        return _state(
            "BULL_DEEP", "多头-深度回调（跌破日5EMA，20EMA仍守住）", "多头趋势", "偏多",
            quality, reasons, levels, base_metrics,
        )

    # 5) 1a 加速阶段：日线保持5EMA之上，小时回调止于5EMA
    daily_above5 = (pm["dist_ema5_pct"] or -999) >= -p.break_tol_pct
    accel = (daily_above5 and not pm["break_ema5"] and hm["hold_ema5"] and hm["ema5_trend_side"]
             and (hm["ema5_slope_pct"] or 0) > 0 and not hm["deep_beyond_ema5"])
    if accel:
        if hm["touch_ema5"] or hm["gap_hold_ema5"]:
            atr_h = hm["atr_pct"] or 0
            tight = abs(hm["dist_ema5_pct"] or 999) <= max(0.5, 0.25 * atr_h)
            quality = "强" if (hm["gap_hold_ema5"] or tight) and not hm["deep_beyond_ema5"] else "中"
            reasons = [
                f"小时线{'回调低点触及5EMA附近' if hm['touch_ema5'] else '回调未触及5EMA，随后收回'}（当前收盘距小时5EMA {hm['dist_ema5_pct']:.2f}%）",
                f"收盘仍在小时5EMA之上，5EMA斜率（5根）{hm['ema5_slope_pct']:.2f}%",
                f"跳空低开后收回5EMA之上：{_yn(hm['gap_hold_ema5'])}",
                f"日线收盘距日5EMA {pm['dist_ema5_pct']:.2f}%，未破日5EMA",
            ]
            return _state(
                "BULL_1A", "多头-1a 加速阶段（回踩小时5EMA）", "多头趋势", "偏多",
                quality, reasons, levels, base_metrics,
            )
        reasons = [
            f"日线在5EMA之上（距 {pm['dist_ema5_pct']:.2f}%），小时线沿5EMA加速上行",
            f"近{len(hourly_df.tail(p.hourly_recent))}根小时K未回踩5EMA，5EMA斜率 {hm['ema5_slope_pct']:.2f}%",
        ]
        return _state(
            "BULL_1A_RUN", "多头-1a 加速阶段（沿小时5EMA运行，未回踩）", "多头趋势", "偏多",
            "中", reasons, levels, base_metrics,
        )

    # 6) 日线5EMA之上，但小时线转弱/回调
    if hourly_trend["trend"] != "多头" or not hm["hold_ema5"]:
        reasons = [
            f"日线仍为多头（距日5EMA {pm['dist_ema5_pct']:.2f}%）",
            f"小时线状态：{hourly_trend['trend']}，收盘距小时5EMA {hm['dist_ema5_pct']:.2f}%",
            f"自高点回撤 {pm['drawdown_pct']:.2f}%，尚未跌破日5EMA",
        ]
        return _state(
            "BULL_HOURLY_PULLBACK", "多头-小时级回调（日5EMA仍守住）", "多头趋势", "偏多",
            None, reasons, levels, base_metrics,
        )

    reasons = [
        f"日线、小时线均为多头，收盘在日5EMA之上（{pm['dist_ema5_pct']:.2f}%）",
        f"自高点回撤 {pm['drawdown_pct']:.2f}%，未形成有效回踩",
    ]
    return _state(
        "BULL_RUN", "多头-趋势运行中（无有效回踩）", "多头趋势", "偏多",
        None, reasons, levels, base_metrics,
    )


def _bear_position(daily_df: pd.DataFrame, hourly_df: pd.DataFrame,
                   daily_trend: dict, hourly_trend: dict, params: Params) -> dict:
    p = params
    pm = bear_pullback_metrics(daily_df, p, "date")
    hm = hourly_momentum_metrics(hourly_df, "bear", p)

    levels = _levels({}, {}, daily_trend, hourly_trend)
    levels.update({
        "ema5_daily": pm["ema5"],
        "ema10_daily": pm["ema10"],
        "ema20_daily": pm["ema20"],
        "swing_low": pm["swing_low"],
    })
    base_metrics = {"pullback": pm, "hourly": hm}

    # 1) 空头结构破坏
    if pm["break_ema20"]:
        reasons = [
            f"反弹段收盘曾站上日20EMA（容差{p.break_tol_pct}%），空头结构破坏",
            f"自低点反弹 {pm['rebound_pct']:.2f}%，当前收盘距20EMA {pm['dist_ema20_pct']:.2f}%",
        ]
        return _state(
            "BEAR_BROKEN", "空头-结构破坏（收盘站上日20EMA）", "空头趋势", "偏多", None,
            reasons, levels, base_metrics,
        )

    # 2) 1c 极端反弹：持续反弹、未站上20EMA、收盘贴近20EMA
    near20_limit = max(p.near_ema20_tol_pct, p.extreme_near_atr_mult * (pm["atr_pct"] or 0))
    rb_limit = max(p.extreme_drawdown_min_pct, p.extreme_drawdown_atr_mult * (pm["atr_pct"] or 0))
    if (pm["rebound_pct"] is not None and pm["rebound_pct"] >= rb_limit
            and pm["close_above_ema10"]
            and abs(pm["dist_ema20_pct"] or 999) <= near20_limit):
        tight_limit = max(1.0, 0.4 * (pm["atr_pct"] or 0))
        tight = abs(pm["dist_ema20_pct"] or 999) <= tight_limit
        quality = "强" if tight and pm["consec_bull"] >= 2 else "中"
        if not pm["touch_ema20"]:
            quality = "弱"
        reasons = [
            f"自低点 {pm['swing_low']} 反弹 {pm['rebound_pct']:.2f}%，反弹进入日20EMA附近",
            f"当前收盘距日20EMA {pm['dist_ema20_pct']:.2f}%（最近收盘距离 {pm['min_abs_dist_ema20_pct']:.2f}%）",
            f"连续阳K {pm['consec_bull']} 根，收盘未有效站上20EMA（容差{p.break_tol_pct}%内）",
            "收盘越贴近20EMA、阳K越连续，位置质量越高",
        ]
        return _state(
            "BEAR_1C", "空头-1c 极端反弹（反弹日20EMA未破）", "空头趋势", "偏空",
            quality, reasons, levels, base_metrics,
        )

    # 3) 1b 平稳反弹：连续2-3根阳K，收盘不破日5EMA
    if (pm["consec_bull"] >= 2 and pm["held_ema5_streak"]
            and (pm["dist_ema5_pct"] or 999) <= p.break_tol_pct):
        quality = "强" if 2 <= pm["consec_bull"] <= 3 and pm["touch_ema5"] else "中"
        reasons = [
            f"日线连续 {pm['consec_bull']} 根阳K反弹",
            f"这组阳K收盘均未有效站上日5EMA（容差{p.break_tol_pct}%内）",
            f"最近收盘距日5EMA {pm['dist_ema5_pct']:.2f}%，反弹高点已触及5EMA附近：{_yn(pm['touch_ema5'])}",
        ]
        return _state(
            "BEAR_1B", "空头-1b 平稳阶段（连续阳K反弹日5EMA不破）", "空头趋势", "偏空",
            quality, reasons, levels, base_metrics,
        )

    # 4) 站上日5EMA但未站上20EMA
    if (pm["dist_ema5_pct"] or 0) > p.break_tol_pct:
        quality = "中" if pm["touch_ema20"] or abs(pm["dist_ema20_pct"] or 999) <= near20_limit else "弱"
        reasons = [
            f"收盘已站上日5EMA（距5EMA {pm['dist_ema5_pct']:.2f}%）",
            f"仍受压于日20EMA（距20EMA {pm['dist_ema20_pct']:.2f}%），处于5EMA与20EMA之间",
            f"自低点反弹 {pm['rebound_pct']:.2f}%，连续阳K {pm['consec_bull']} 根",
        ]
        return _state(
            "BEAR_DEEP", "空头-深度反弹（站上日5EMA，20EMA仍压制）", "空头趋势", "偏空",
            quality, reasons, levels, base_metrics,
        )

    # 5) 1a 加速阶段：日线保持5EMA之下，小时反弹止于5EMA
    daily_below5 = (pm["dist_ema5_pct"] or 999) <= p.break_tol_pct
    accel = (daily_below5 and not pm["break_ema5"] and hm["hold_ema5"] and hm["ema5_trend_side"]
             and (hm["ema5_slope_pct"] or 0) < 0 and not hm["deep_beyond_ema5"])
    if accel:
        if hm["touch_ema5"] or hm["gap_hold_ema5"]:
            atr_h = hm["atr_pct"] or 0
            tight = abs(hm["dist_ema5_pct"] or 999) <= max(0.5, 0.25 * atr_h)
            quality = "强" if (hm["gap_hold_ema5"] or tight) and not hm["deep_beyond_ema5"] else "中"
            reasons = [
                f"小时线{'反弹高点触及5EMA附近' if hm['touch_ema5'] else '反弹未触及5EMA，随后回落'}（当前收盘距小时5EMA {hm['dist_ema5_pct']:.2f}%）",
                f"收盘仍在小时5EMA之下，5EMA斜率（5根）{hm['ema5_slope_pct']:.2f}%",
                f"跳空高开后收回5EMA之下：{_yn(hm['gap_hold_ema5'])}",
                f"日线收盘距日5EMA {pm['dist_ema5_pct']:.2f}%，未站上日5EMA",
            ]
            return _state(
                "BEAR_1A", "空头-1a 加速阶段（反弹小时5EMA）", "空头趋势", "偏空",
                quality, reasons, levels, base_metrics,
            )
        reasons = [
            f"日线在5EMA之下（距 {pm['dist_ema5_pct']:.2f}%），小时线沿5EMA加速下行",
            f"近{len(hourly_df.tail(p.hourly_recent))}根小时K未反弹至5EMA，5EMA斜率 {hm['ema5_slope_pct']:.2f}%",
        ]
        return _state(
            "BEAR_1A_RUN", "空头-1a 加速阶段（沿小时5EMA运行，未反弹）", "空头趋势", "偏空",
            "中", reasons, levels, base_metrics,
        )

    # 6) 日线5EMA之下，但小时线转强/反弹
    if hourly_trend["trend"] != "空头" or not hm["hold_ema5"]:
        reasons = [
            f"日线仍为空头（距日5EMA {pm['dist_ema5_pct']:.2f}%）",
            f"小时线状态：{hourly_trend['trend']}，收盘距小时5EMA {hm['dist_ema5_pct']:.2f}%",
            f"自低点反弹 {pm['rebound_pct']:.2f}%，尚未站上日5EMA",
        ]
        return _state(
            "BEAR_HOURLY_PULLBACK", "空头-小时级反弹（日5EMA仍压制）", "空头趋势", "偏空",
            None, reasons, levels, base_metrics,
        )

    reasons = [
        f"日线、小时线均为空头，收盘在日5EMA之下（{pm['dist_ema5_pct']:.2f}%）",
        f"自低点反弹 {pm['rebound_pct']:.2f}%，未形成有效反弹",
    ]
    return _state(
        "BEAR_RUN", "空头-趋势运行中（无有效反弹）", "空头趋势", "偏空",
        None, reasons, levels, base_metrics,
    )


def _state(code: str, name: str, group: str, bias: str, quality: str | None,
           reasons: list[str], levels: dict, metrics: dict) -> dict:
    return {
        "code": code,
        "name": name,
        "group": group,
        "bias": bias,
        "quality": quality,
        "reasons": reasons,
        "levels": levels,
        "metrics": metrics,
    }


# ---------------------------------------------------------------------------
# 震荡位置：W底 / M顶 / 大行情后箱体
# ---------------------------------------------------------------------------

def _pivots(values: list[float], span: int, kind: str) -> list[int]:
    """简单分形枢轴；合并相邻平台只保留最极端的一个。"""
    idxs: list[int] = []
    for i in range(span, len(values) - span):
        window = values[i - span: i + span + 1]
        if kind == "low" and values[i] <= min(window):
            idxs.append(i)
        elif kind == "high" and values[i] >= max(window):
            idxs.append(i)

    merged: list[int] = []
    for i in idxs:
        if merged and i - merged[-1] <= 1:
            last = merged[-1]
            if (kind == "low" and values[i] < values[last]) or (kind == "high" and values[i] > values[last]):
                merged[-1] = i
        else:
            merged.append(i)
    return merged


def detect_w_bottom(df: pd.DataFrame, time_col: str, params: Params | None = None) -> dict | None:
    """最近15根日K内的 W 型底：两个相近低点 + 中间反弹。"""
    p = params or Params()
    if len(df) < p.wm_window:
        return None
    w = df.tail(p.wm_window).reset_index(drop=True)
    lows = w["low"].tolist()
    highs = w["high"].tolist()
    piv = _pivots(lows, p.pivot_span, "low")
    if len(piv) < 2:
        return None

    i2 = piv[-1]
    i1 = None
    for cand in reversed(piv[:-1]):
        if i2 - cand >= 3:
            i1 = cand
            break
    if i1 is None:
        return None

    l1, l2 = lows[i1], lows[i2]
    close = float(w.iloc[-1]["close"])
    atr_pct = float(df.iloc[-1]["atr"]) / close * 100 if pd.notna(df.iloc[-1]["atr"]) else 1.0
    sim_tol = max(p.wm_similar_tol_pct, 0.5 * atr_pct) / 100
    if min(l1, l2) <= 0 or abs(l1 - l2) / min(l1, l2) > sim_tol:
        return None

    mid_high = max(highs[i1: i2 + 1])
    bounce_pct = (mid_high - max(l1, l2)) / max(l1, l2) * 100
    if bounce_pct < max(p.wm_min_bounce_pct, 0.5 * atr_pct):
        return None

    neckline = mid_high
    if close >= neckline * (1 + p.break_tol_pct / 100):
        status = "已突破颈线"
    elif close >= neckline * (1 - p.touch_tol_pct / 100):
        status = "颈线附近"
    else:
        status = "颈线下方"

    return {
        "pattern": "W底",
        "low1": _r(l1),
        "low1_time": str(w.loc[i1, time_col]),
        "low2": _r(l2),
        "low2_time": str(w.loc[i2, time_col]),
        "low_diff_pct": _r(abs(l1 - l2) / min(l1, l2) * 100),
        "mid_high": _r(mid_high),
        "bounce_pct": _r(bounce_pct),
        "neckline": _r(neckline),
        "close": _r(close),
        "neckline_status": status,
        "bars_between": int(i2 - i1),
        "pivot2_age": int(len(w) - 1 - i2),
    }


def detect_m_top(df: pd.DataFrame, time_col: str, params: Params | None = None) -> dict | None:
    """最近15根日K内的 M 型顶：两个相近高点 + 中间回落。"""
    p = params or Params()
    if len(df) < p.wm_window:
        return None
    w = df.tail(p.wm_window).reset_index(drop=True)
    lows = w["low"].tolist()
    highs = w["high"].tolist()
    piv = _pivots(highs, p.pivot_span, "high")
    if len(piv) < 2:
        return None

    i2 = piv[-1]
    i1 = None
    for cand in reversed(piv[:-1]):
        if i2 - cand >= 3:
            i1 = cand
            break
    if i1 is None:
        return None

    h1, h2 = highs[i1], highs[i2]
    close = float(w.iloc[-1]["close"])
    atr_pct = float(df.iloc[-1]["atr"]) / close * 100 if pd.notna(df.iloc[-1]["atr"]) else 1.0
    sim_tol = max(p.wm_similar_tol_pct, 0.5 * atr_pct) / 100
    if max(h1, h2) <= 0 or abs(h1 - h2) / max(h1, h2) > sim_tol:
        return None

    mid_low = min(lows[i1: i2 + 1])
    pullback_pct = (min(h1, h2) - mid_low) / min(h1, h2) * 100
    if pullback_pct < max(p.wm_min_bounce_pct, 0.5 * atr_pct):
        return None

    neckline = mid_low
    if close <= neckline * (1 - p.break_tol_pct / 100):
        status = "已跌破颈线"
    elif close <= neckline * (1 + p.touch_tol_pct / 100):
        status = "颈线附近"
    else:
        status = "颈线上方"

    return {
        "pattern": "M顶",
        "high1": _r(h1),
        "high1_time": str(w.loc[i1, time_col]),
        "high2": _r(h2),
        "high2_time": str(w.loc[i2, time_col]),
        "high_diff_pct": _r(abs(h1 - h2) / max(h1, h2) * 100),
        "mid_low": _r(mid_low),
        "pullback_pct": _r(pullback_pct),
        "neckline": _r(neckline),
        "close": _r(close),
        "neckline_status": status,
        "bars_between": int(i2 - i1),
        "pivot2_age": int(len(w) - 1 - i2),
    }


def range_box_metrics(df: pd.DataFrame, params: Params | None = None) -> dict:
    """最近30根日K的区间统计，并判断是否为“大行情后箱体”。"""
    p = params or Params()
    w = df.tail(min(p.box_window, len(df))).reset_index(drop=True)
    close = float(w.iloc[-1]["close"])
    box_high = float(w["high"].max())
    box_low = float(w["low"].min())
    height = box_high - box_low
    atr = float(df.iloc[-1]["atr"]) if pd.notna(df.iloc[-1]["atr"]) else close * 0.01
    atr_pct = atr / close * 100

    touch_tol = max(p.box_touch_tol_pct, 0.3 * atr_pct) / 100
    touches_high = int((w["high"] >= box_high * (1 - touch_tol)).sum())
    touches_low = int((w["low"] <= box_low * (1 + touch_tol)).sum())

    start = len(df) - len(w)
    prior_end_idx = start - 1
    prior_start_idx = max(0, prior_end_idx - p.box_prior_lookback)
    if prior_end_idx >= 1:
        prior_end = float(df.iloc[prior_end_idx]["close"])
        prior_start = float(df.iloc[prior_start_idx]["close"])
        prior_move = prior_end - prior_start
    else:
        prior_end = prior_start = close
        prior_move = 0.0
    prior_move_abs = abs(prior_move)
    big_move = prior_move_abs >= max(p.box_prior_atr_mult * atr, prior_end * p.box_prior_move_min_pct / 100)
    height_ratio = height / prior_move_abs if prior_move_abs > 0 else 99.0

    pos = (close - box_low) / height if height > 0 else 0.5
    is_box = bool(
        len(w) >= 20
        and touches_high >= 2
        and touches_low >= 2
        and big_move
        and height_ratio <= p.box_height_max_ratio
    )

    return {
        "is_box": is_box,
        "window": int(len(w)),
        "close": _r(close),
        "box_high": _r(box_high),
        "box_low": _r(box_low),
        "box_mid": _r((box_high + box_low) / 2),
        "box_height": _r(height),
        "box_height_pct": _r(height / close * 100),
        "position_pct": _r(pos * 100, 2),
        "zone": _range_zone(pos),
        "touches_high": touches_high,
        "touches_low": touches_low,
        "prior_move_pct": _r(prior_move / prior_end * 100 if prior_end else 0),
        "prior_move_atr_mult": _r(prior_move_abs / atr if atr else 0),
        "height_to_prior_move": _r(height_ratio, 2),
        "big_move": bool(big_move),
        "atr_pct": _r(atr_pct),
    }


def _range_zone(pos: float) -> str:
    if pos <= 0.15:
        return "区间下沿"
    if pos <= 0.35:
        return "区间中下部"
    if pos < 0.65:
        return "区间中部"
    if pos < 0.85:
        return "区间中上部"
    return "区间上沿"


def _pattern_strength(pattern: dict) -> int:
    status = pattern["neckline_status"]
    if status in ("已突破颈线", "已跌破颈线"):
        return 2
    if status == "颈线附近":
        return 1
    return 0


def _range_position(daily_df: pd.DataFrame, time_col: str, params: Params) -> dict:
    p = params
    w = detect_w_bottom(daily_df, time_col, p)
    m = detect_m_top(daily_df, time_col, p)

    # 两个形态都成立且均未确认时，方向本身是歧义的，单独给出重叠状态
    if w and m and _pattern_strength(w) == 0 and _pattern_strength(m) == 0:
        levels = {
            "w_low1": w["low1"],
            "w_low2": w["low2"],
            "w_neckline": w["neckline"],
            "m_high1": m["high1"],
            "m_high2": m["high2"],
            "m_neckline": m["neckline"],
            "neckline": w["neckline"],
            "neckline_2": m["neckline"],
            "close": w["close"],
        }
        reasons = [
            f"15根日K内同时存在W型底（低点 {w['low1']} / {w['low2']}，颈线 {w['neckline']}）"
            f"与M型顶（高点 {m['high1']} / {m['high2']}，颈线 {m['neckline']}）",
            f"当前收盘 {w['close']}：W颈线下方、M颈线上方，两个形态均未确认",
            "方向待突破/跌破各自颈线后确认",
        ]
        both = {"w_bottom": w, "m_top": m, "selected": "W底/M顶重叠"}
        return _state("RANGE_WM", "震荡-W底/M顶重叠（方向待确认）", "震荡", "中性",
                      "中", reasons, levels, {"patterns": both})

    # 两个形态都成立时：优先已确认形态，其次取颈线更近的（当前价格真正面对的边界）
    pattern = None
    if w and m:
        def rank(pat: dict) -> tuple[int, float]:
            return _pattern_strength(pat), -abs(pat["close"] - pat["neckline"]) / pat["close"]

        pattern = w if rank(w) >= rank(m) else m
    else:
        pattern = w or m
    both_patterns = {"w_bottom": w, "m_top": m, "selected": pattern["pattern"] if pattern else None}

    if pattern and pattern["pattern"] == "W底":
        status = pattern["neckline_status"]
        quality = "强" if status in ("已突破颈线", "颈线附近") else "中"
        reasons = [
            f"15根日K内出现W型底：两低点 {pattern['low1']} / {pattern['low2']}，相差 {pattern['low_diff_pct']:.2f}%",
            f"中间反弹最高 {pattern['mid_high']}（{pattern['bounce_pct']:.2f}%），颈线 {pattern['neckline']}",
            f"当前收盘 {pattern['close']}，处于{status}",
        ]
        levels = {
            "low1": pattern["low1"],
            "low2": pattern["low2"],
            "neckline": pattern["neckline"],
            "close": pattern["close"],
        }
        return _state("RANGE_W", "震荡-W型底（15根日K内）", "震荡", "偏多",
                      quality, reasons, levels, {"patterns": both_patterns})

    if pattern and pattern["pattern"] == "M顶":
        status = pattern["neckline_status"]
        quality = "强" if status in ("已跌破颈线", "颈线附近") else "中"
        reasons = [
            f"15根日K内出现M型顶：两高点 {pattern['high1']} / {pattern['high2']}，相差 {pattern['high_diff_pct']:.2f}%",
            f"中间回落最低 {pattern['mid_low']}（{pattern['pullback_pct']:.2f}%），颈线 {pattern['neckline']}",
            f"当前收盘 {pattern['close']}，处于{status}",
        ]
        levels = {
            "high1": pattern["high1"],
            "high2": pattern["high2"],
            "neckline": pattern["neckline"],
            "close": pattern["close"],
        }
        return _state("RANGE_M", "震荡-M型顶（15根日K内）", "震荡", "偏空",
                      quality, reasons, levels, {"patterns": both_patterns})

    box = range_box_metrics(daily_df, p)
    if box["is_box"]:
        quality = "强" if min(box["touches_high"], box["touches_low"]) >= 3 and box["zone"] in ("区间下沿", "区间上沿") else "中"
        reasons = [
            f"最近{box['window']}根日K形成箱体：上沿 {box['box_high']} / 下沿 {box['box_low']}，高度 {box['box_height_pct']:.2f}%",
            f"箱体前有大行情（{box['prior_move_pct']:.2f}%，约 {box['prior_move_atr_mult']:.1f} 倍ATR），箱体高度仅为该行情的 {box['height_to_prior_move'] * 100:.0f}%",
            f"上沿触及 {box['touches_high']} 次、下沿触及 {box['touches_low']} 次；当前处于{box['zone']}（{box['position_pct']:.1f}% 分位）",
        ]
        levels = {
            "box_high": box["box_high"],
            "box_low": box["box_low"],
            "box_mid": box["box_mid"],
            "close": box["close"],
        }
        return _state("RANGE_BOX", "震荡-大行情后箱体（30根日K内）", "震荡", "中性",
                      quality, reasons, levels, {"box": box})

    reasons = [
        f"日K未形成明确趋势（3EMA/MACD未同时确认），最近{box['window']}根日K区间 "
        f"{box['box_low']} ~ {box['box_high']}（高度 {box['box_height_pct']:.2f}%）",
        f"当前处于{box['zone']}（{box['position_pct']:.1f}% 分位）",
    ]
    if box["big_move"]:
        reasons.append(
            f"箱体前有大行情（{box['prior_move_pct']:.2f}%），但箱体高度/行情幅度为 "
            f"{box['height_to_prior_move'] * 100:.0f}%，未满足箱体收敛条件"
        )
    levels = {"range_high": box["box_high"], "range_low": box["box_low"]}
    return _state("RANGE", "震荡-普通区间", "震荡", "中性", None, reasons, levels, {"box": box})


# ---------------------------------------------------------------------------
# 汇总入口
# ---------------------------------------------------------------------------

def check_period_alignment(daily: pd.DataFrame, hourly: pd.DataFrame,
                           time_col_daily: str = "date",
                           time_col_hourly: str = "datetime") -> dict:
    """校验日K与小时K是否覆盖同一段行情，避免两段错位行情拼出反向结论。

    正常只允许一种错位：日K尚未生成当日K线时，小时K领先一个交易时段
    （盘中或收盘后日K接口延迟）；其余都视为不同步：
    - 小时K最后时段早于日K最后日期 → 小时K滞后（日K已更新、小时K还是旧缓存）；
    - 日K最后日期落后于小时K的上一时段 → 日K滞后。
    """
    empty = {"ok": False, "daily_last": "", "hourly_last": "", "reason": "日K或60分钟K为空"}
    if daily is None or daily.empty or hourly is None or hourly.empty:
        return empty
    d_ts = pd.to_datetime(daily[time_col_daily].astype(str), errors="coerce").dropna()
    h_ts = pd.to_datetime(hourly[time_col_hourly].astype(str), errors="coerce").dropna()
    if d_ts.empty or h_ts.empty:
        return {**empty, "reason": "时间列无法解析"}

    d_last = d_ts.dt.date.max()
    h_last_ts = h_ts.max()
    # 日K按交易日（日盘日期）对齐：夜盘K线时间戳会跨到下一自然日甚至节假日后，
    # 用全量日期会把一段正常的夜盘误判成日K滞后，因此只统计日盘时段（09:00-15:59）。
    day_mask = (h_ts.dt.hour >= 9) & (h_ts.dt.hour <= 15)
    day_sessions = sorted(set(h_ts[day_mask].dt.date))
    if not day_sessions:
        return {**empty, "reason": "60分钟K缺少日盘时段数据"}
    h_last = day_sessions[-1]
    h_prev = day_sessions[-2] if len(day_sessions) >= 2 else h_last

    if h_last < d_last:
        ok, reason = False, f"60分钟K最后 {h_last}，早于日K最后 {d_last}"
    elif d_last < h_prev:
        ok, reason = False, f"日K最后 {d_last}，落后于60分钟K（已到 {h_last}）"
    else:
        ok, reason = True, ""
    return {
        "ok": ok,
        "daily_last": str(d_last),
        "hourly_last": h_last_ts.strftime("%Y-%m-%d %H:%M:%S"),
        "reason": reason,
    }


def judge_position(daily_df: pd.DataFrame, hourly_df: pd.DataFrame,
                   params: Params | None = None,
                   time_col_daily: str = "date",
                   time_col_hourly: str = "datetime") -> dict:
    """输入原始日K/小时K DataFrame，返回趋势 + 位置判断（可复用）。"""
    p = params or Params()
    daily = add_indicators(prepare_kline(daily_df, time_col_daily), p)
    hourly = add_indicators(prepare_kline(hourly_df, time_col_hourly), p)
    return judge_prepared(daily, hourly, p, time_col_daily, time_col_hourly)


def judge_prepared(daily: pd.DataFrame, hourly: pd.DataFrame,
                   params: Params | None = None,
                   time_col_daily: str = "date",
                   time_col_hourly: str = "datetime") -> dict:
    """在已完成 prepare_kline + add_indicators 的数据上做判断。

    历史回测需要逐根回放，若每次都重算指标代价过高；该入口只做判断本身，
    指标必须已由调用方（对全历史一次性）计算完毕，保证不会引入未来数据。
    """
    p = params or Params()
    if len(daily) < p.min_bars:
        raise ValueError(f"日K不足 {p.min_bars} 根")
    if len(hourly) < p.min_bars:
        raise ValueError(f"小时K不足 {p.min_bars} 根")

    daily_trend = classify_timeframe(daily, time_col_daily, p)
    hourly_trend = classify_timeframe(hourly, time_col_hourly, p)
    trend = combine_trend(daily_trend, hourly_trend)

    if trend["overall"] == "多头趋势":
        position = _bull_position(daily, hourly, daily_trend, hourly_trend, p)
    elif trend["overall"] == "空头趋势":
        position = _bear_position(daily, hourly, daily_trend, hourly_trend, p)
    else:
        position = _range_position(daily, time_col_daily, p)

    broken = position["code"].endswith("_BROKEN")
    if broken:
        trend["label"] = f"{trend['label']}，结构破坏"
    trend["structure_broken"] = broken

    return {
        "trend": {
            **trend,
            "daily": daily_trend,
            "hourly": hourly_trend,
        },
        "position": position,
    }


def analyze_variety(symbol: str, name: str, daily_df: pd.DataFrame, hourly_df: pd.DataFrame,
                    contract: str = "", params: Params | None = None) -> dict:
    """单品种完整分析结果（含元信息），可直接序列化为 JSON。

    日K与60分钟K不同步时直接报错：位置规则依赖小时K的近端动量，
    混用「日K已更新 / 小时K还是旧缓存」会给出与实际相反的形态。
    """
    p = params or Params()
    sync = check_period_alignment(daily_df, hourly_df)
    if not sync["ok"]:
        raise ValueError(f"日K/60分钟K 数据不同步：{sync['reason']}")
    result = judge_position(daily_df, hourly_df, p)
    return {
        "symbol": symbol.upper(),
        "name": name,
        "contract": contract,
        "as_of": {
            "daily": result["trend"]["daily"]["time"],
            "hourly": result["trend"]["hourly"]["time"],
        },
        "close": {
            "daily": result["trend"]["daily"]["close"],
            "hourly": result["trend"]["hourly"]["close"],
        },
        "trend": result["trend"],
        "position": result["position"],
    }


# ---------------------------------------------------------------------------
# 蜡烛图：命中形态的日K / 小时K 复盘图
# ---------------------------------------------------------------------------

# 需要出图的“命中形态”（1a/1b/1c、W底/M顶、大行情箱体）
HIT_CODES = {
    "BULL_1A", "BULL_1A_RUN", "BULL_1B", "BULL_1C",
    "BEAR_1A", "BEAR_1A_RUN", "BEAR_1B", "BEAR_1C",
    "RANGE_W", "RANGE_M", "RANGE_WM", "RANGE_BOX",
}

UP_COLOR = "#d62728"    # 红涨
DOWN_COLOR = "#2ca02c"  # 绿跌
EMA_COLORS = {"ema5": "#1f77b4", "ema10": "#ff7f0e", "ema20": "#9467bd"}


def _setup_matplotlib():
    """延迟加载 matplotlib，并设置中文字体。"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    installed = {f.name for f in font_manager.fontManager.ttflist}
    for name in ("Microsoft YaHei", "SimHei", "Arial Unicode MS", "Noto Sans CJK SC"):
        if name in installed:
            matplotlib.rcParams["font.sans-serif"] = [name]
            break
    matplotlib.rcParams["axes.unicode_minus"] = False
    return plt


def _candles(ax, df: pd.DataFrame) -> np.ndarray:
    """在 ax 上画蜡烛图（红涨绿跌），x 轴用序号避免休市空档。"""
    x = np.arange(len(df))
    opens = df["open"].values
    closes = df["close"].values
    highs = df["high"].values
    lows = df["low"].values
    up = closes >= opens
    width = 0.62

    ax.vlines(x[up], lows[up], highs[up], color=UP_COLOR, linewidth=0.8, alpha=0.9)
    ax.vlines(x[~up], lows[~up], highs[~up], color=DOWN_COLOR, linewidth=0.8, alpha=0.9)
    body = np.maximum(np.abs(closes - opens), np.maximum(opens, closes) * 1e-6)
    bottom = np.minimum(opens, closes)
    ax.bar(x[up], body[up], bottom=bottom[up], width=width, color=UP_COLOR, edgecolor=UP_COLOR, linewidth=0.3)
    ax.bar(x[~up], body[~up], bottom=bottom[~up], width=width, color=DOWN_COLOR, edgecolor=DOWN_COLOR, linewidth=0.3)
    return x


def _ema_lines(ax, df: pd.DataFrame, x: np.ndarray) -> None:
    for col, color in EMA_COLORS.items():
        if col in df.columns:
            ax.plot(x, df[col].values, color=color, linewidth=1.1, label=col.upper())


def _time_axis(ax, df: pd.DataFrame, time_col: str, max_ticks: int = 6) -> None:
    n = len(df)
    if n == 0:
        return
    step = max(1, n // max_ticks)
    idx = list(range(0, n, step))
    if idx[-1] != n - 1:
        idx.append(n - 1)
    labels = []
    for i in idx:
        text = str(df.iloc[i][time_col])
        labels.append(text[5:16] if " " in text else text)
    ax.set_xticks(idx)
    ax.set_xticklabels(labels, fontsize=8, rotation=20, ha="right")
    ax.set_xlim(-0.6, n - 0.4)


def _plot_macd(ax, df: pd.DataFrame, x: np.ndarray) -> None:
    hist = df["hist"].values
    ax.bar(x, hist, width=0.62, color=np.where(hist >= 0, UP_COLOR, DOWN_COLOR), alpha=0.65)
    ax.plot(x, df["dif"].values, color="#1f77b4", linewidth=1.0, label="DIF")
    ax.plot(x, df["dea"].values, color="#ff7f0e", linewidth=1.0, label="DEA")
    ax.axhline(0, color="#666666", linewidth=0.6)
    ax.set_ylabel("MACD", fontsize=8, color="#444444")
    ax.legend(loc="upper left", fontsize=7, ncol=2, frameon=False)
    ax.grid(True, alpha=0.2)


def _find_idx(df: pd.DataFrame, time_col: str, target: str | None) -> int | None:
    if not target:
        return None
    target = str(target)
    for i, text in enumerate(df[time_col].astype(str)):
        if text == target or text[:10] == target[:10]:
            return i
    return None


def _draw_levels(ax, df: pd.DataFrame, levels: dict) -> None:
    """在日K面板画形态关键位（颈线、箱体上下沿、W/M 枢轴、波段高低点）。"""
    items = [
        ("neckline", "颈线", "#8c564b"), ("neckline_2", "颈线2", "#8c564b"),
        ("w_neckline", "W颈线", "#8c564b"), ("m_neckline", "M颈线", "#8c564b"),
        ("box_high", "箱体上沿", "#e377c2"), ("box_low", "箱体下沿", "#e377c2"),
        ("range_high", "区间上沿", "#e377c2"), ("range_low", "区间下沿", "#e377c2"),
        ("low1", "低点1", "#1f77b4"), ("low2", "低点2", "#1f77b4"),
        ("high1", "高点1", "#ff7f0e"), ("high2", "高点2", "#ff7f0e"),
        ("w_low1", "W低1", "#1f77b4"), ("w_low2", "W低2", "#1f77b4"),
        ("m_high1", "M高1", "#ff7f0e"), ("m_high2", "M高2", "#ff7f0e"),
        ("swing_high", "波段高", "#7f7f7f"), ("swing_low", "波段低", "#7f7f7f"),
    ]
    lo, hi = float(df["low"].min()), float(df["high"].max())
    seen = set()
    selected: list[tuple[float, str, str]] = []
    for key, label, color in items:
        value = levels.get(key)
        if value is None:
            continue
        value = float(value)
        if value in seen or not (lo * 0.9 <= value <= hi * 1.1):
            continue
        seen.add(value)
        selected.append((value, label, color))

    for value, _, color in selected:
        ax.axhline(value, color=color, linewidth=0.9, linestyle="--", alpha=0.8)

    # 右侧标签按价格排序后做最小间距避让，避免多条关键位文字重叠
    if selected:
        gap = (hi - lo) * 0.045
        selected.sort(key=lambda x: -x[0])
        label_y = [value for value, _, _ in selected]
        for i in range(1, len(label_y)):
            if label_y[i - 1] - label_y[i] < gap:
                label_y[i] = label_y[i - 1] - gap
        for (value, label, color), y in zip(selected, label_y):
            ax.text(1.006, y, f"{label} {value:g}", transform=ax.get_yaxis_transform(),
                    fontsize=8, color=color, va="center", ha="left", clip_on=False)


def _mark_pattern_points(ax, df: pd.DataFrame, result: dict) -> None:
    """标记 W/M 的两个枢轴。"""
    patterns = (result["position"].get("metrics") or {}).get("patterns") or {}
    specs = [
        ("w_bottom", [("low1", "low1_time", "^"), ("low2", "low2_time", "^")]),
        ("m_top", [("high1", "high1_time", "v"), ("high2", "high2_time", "v")]),
    ]
    for pattern_key, points in specs:
        pattern = patterns.get(pattern_key)
        if not pattern:
            continue
        for value_key, time_key, marker in points:
            idx = _find_idx(df, "date", pattern.get(time_key))
            value = pattern.get(value_key)
            if idx is None or value is None:
                continue
            ax.scatter(idx, value, marker=marker, s=55,
                       color="#1f77b4" if marker == "^" else "#ff7f0e",
                       edgecolors="white", linewidths=0.5, zorder=6)


def _mark_daily(ax, df: pd.DataFrame, result: dict) -> None:
    code = result["position"]["code"]
    _mark_pattern_points(ax, df, result)

    if code.endswith("1B"):
        bull = code.startswith("BULL")
        streak = _last_streak(df, bearish=bull)
        if len(streak):
            start = len(df) - len(streak)
            values = streak["low"].values if bull else streak["high"].values
            ax.scatter(range(start, len(df)), values, marker="^" if bull else "v",
                       s=26, color="#17becf", zorder=6)

    if code.endswith("1C"):
        distance = (df["close"] / df["ema20"] - 1).abs()
        idx = int(distance.values.argmin())
        ax.scatter(idx, df.iloc[idx]["close"], s=70, facecolors="none",
                   edgecolors="#9467bd", linewidths=1.2, zorder=6)


def _mark_hourly(ax, df: pd.DataFrame, result: dict) -> None:
    code = result["position"]["code"]
    if not (code.endswith("1A") or code.endswith("1A_RUN")):
        return
    hourly = (result["position"].get("metrics") or {}).get("hourly") or {}
    tol = float(hourly.get("touch_tol_pct", 0.8)) / 100
    bull = code.startswith("BULL")
    recent = df.tail(12).reset_index(drop=True)
    if bull:
        mask = ((recent["low"].values <= recent["ema5"].values * (1 + tol))
                & (recent["close"].values >= recent["ema5"].values))
        values = recent["low"].values
        marker = "^"
    else:
        mask = ((recent["high"].values >= recent["ema5"].values * (1 - tol))
                & (recent["close"].values <= recent["ema5"].values))
        values = recent["high"].values
        marker = "v"
    if mask.any():
        x = np.arange(len(df) - len(recent), len(df))
        ax.scatter(x[mask], values[mask], marker=marker, s=32,
                   color="#17becf", alpha=0.9, zorder=6, label="回踩5EMA")


def plot_position_chart(result: dict, daily_df: pd.DataFrame, hourly_df: pd.DataFrame,
                        path: str | Path, params: Params | None = None,
                        daily_bars: int = 120, hourly_bars: int = 180, dpi: int = 110) -> Path:
    """把单品种的日K / 小时K + EMA/MACD 画成一张复盘图。"""
    p = params or Params()
    plt = _setup_matplotlib()

    daily = add_indicators(prepare_kline(daily_df, "date"), p).tail(daily_bars).reset_index(drop=True)
    hourly = add_indicators(prepare_kline(hourly_df, "datetime"), p).tail(hourly_bars).reset_index(drop=True)

    fig = plt.figure(figsize=(14, 18), dpi=dpi)
    ax_d = fig.add_axes([0.075, 0.640, 0.870, 0.260])
    ax_dm = fig.add_axes([0.075, 0.565, 0.870, 0.060], sharex=ax_d)
    ax_h = fig.add_axes([0.075, 0.270, 0.870, 0.220])
    ax_hm = fig.add_axes([0.075, 0.195, 0.870, 0.060], sharex=ax_h)
    ax_text = fig.add_axes([0.075, 0.020, 0.870, 0.130])
    ax_text.axis("off")

    trend, position = result["trend"], result["position"]
    quality = position.get("quality") or "-"
    fig.suptitle(
        f"{result['symbol']} {result['name']} ({result['contract']})    "
        f"日K:{trend['daily_trend']}  小时K:{trend['hourly_trend']}  →  {trend['overall']}\n"
        f"{position['name']}   质量:{quality}   收盘(日/时): {result['close']['daily']} / {result['close']['hourly']}",
        fontsize=13, fontweight="bold", y=0.995,
    )

    x_d = _candles(ax_d, daily)
    _ema_lines(ax_d, daily, x_d)
    _draw_levels(ax_d, daily, position.get("levels") or {})
    _mark_daily(ax_d, daily, result)
    ax_d.set_title(f"日K  截至 {result['as_of']['daily']}", loc="left", fontsize=10, color="#333333", pad=6)
    ax_d.set_ylabel("价格")
    ax_d.legend(loc="upper left", fontsize=8, ncol=3, frameon=False)
    ax_d.grid(True, alpha=0.2)
    ax_d.tick_params(labelbottom=False)

    _plot_macd(ax_dm, daily, x_d)
    _time_axis(ax_dm, daily, "date")

    x_h = _candles(ax_h, hourly)
    _ema_lines(ax_h, hourly, x_h)
    _mark_hourly(ax_h, hourly, result)
    ax_h.text(0.008, 1.02, f"小时K  截至 {result['as_of']['hourly']}",
              transform=ax_h.transAxes, va="bottom", ha="left", fontsize=10, color="#333333")
    ax_h.set_ylabel("价格")
    ax_h.legend(loc="upper left", fontsize=8, ncol=3, frameon=False)
    ax_h.grid(True, alpha=0.2)
    ax_h.tick_params(labelbottom=False)

    _plot_macd(ax_hm, hourly, x_h)
    _time_axis(ax_hm, hourly, "datetime")

    for ax, frame in ((ax_d, daily), (ax_h, hourly)):
        lo, hi = float(frame["low"].min()), float(frame["high"].max())
        pad = max((hi - lo) * 0.06, hi * 0.002)
        ax.set_ylim(lo - pad, hi + pad)

    import textwrap
    reasons = position.get("reasons") or []
    footer = "\n".join("• " + textwrap.fill(str(r), 120) for r in reasons[:4])
    ax_text.text(0.0, 1.0, footer, va="top", ha="left", fontsize=8.5, color="#333333")
    ax_text.text(1.0, 1.0, "红涨绿跌\nEMA5 / EMA10 / EMA20\nMACD(34,55,9)\n"
                           "▲ 回踩/阴K  ▼ 反弹/阳K  ○ 贴近20EMA",
                  va="top", ha="right", fontsize=8, color="#777777")

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=dpi, bbox_inches="tight")
    plt.close(fig)
    return path


# ---------------------------------------------------------------------------
# 命令行：批量判断 position/data 下的品种
# ---------------------------------------------------------------------------

def _load_commodity_names() -> dict[str, str]:
    try:
        import yaml
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        return {str(i["symbol"]).upper(): str(i["name"]) for i in data.get("commodities", [])}
    except Exception:
        return {}


def _find_contract_dir(variety_dir: Path) -> Path | None:
    meta_path = variety_dir / "meta.json"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            contract = str(meta.get("contract", "")).lower()
            if contract:
                cand = variety_dir / contract
                if (cand / "daily.csv").exists() and (cand / "60min.csv").exists():
                    return cand
        except Exception:
            pass
    candidates = [
        p for p in variety_dir.iterdir()
        if p.is_dir() and (p / "daily.csv").exists() and (p / "60min.csv").exists()
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda x: (x / "daily.csv").stat().st_mtime)


def _summary_row(result: dict) -> dict:
    pos = result["position"]
    trend = result["trend"]
    daily, hourly = trend["daily"], trend["hourly"]
    levels = pos.get("levels", {})
    key1 = levels.get("neckline") or levels.get("box_high") or levels.get("range_high") or levels.get("swing_high")
    key2 = levels.get("neckline_2") or levels.get("box_low") or levels.get("range_low") or levels.get("swing_low")
    return {
        "symbol": result["symbol"],
        "name": result["name"],
        "contract": result["contract"],
        "as_of_daily": result["as_of"]["daily"],
        "as_of_hourly": result["as_of"]["hourly"],
        "close_daily": result["close"]["daily"],
        "daily_trend": daily["trend"],
        "hourly_trend": hourly["trend"],
        "overall_trend": trend["overall"],
        "strict_trend": trend["strict"],
        "position_code": pos["code"],
        "position_name": pos["name"],
        "bias": pos["bias"],
        "quality": pos["quality"] or "",
        "ema5_daily": daily["ema"]["ema5"],
        "ema10_daily": daily["ema"]["ema10"],
        "ema20_daily": daily["ema"]["ema20"],
        "ema5_hourly": hourly["ema"]["ema5"],
        "ema10_hourly": hourly["ema"]["ema10"],
        "ema20_hourly": hourly["ema"]["ema20"],
        "dif_daily": daily["macd"]["dif"],
        "dea_daily": daily["macd"]["dea"],
        "dif_hourly": hourly["macd"]["dif"],
        "dea_hourly": hourly["macd"]["dea"],
        "key_level_1": key1,
        "key_level_2": key2,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="日K/小时K 位置判断（读取 position/data）")
    parser.add_argument("--data", default=str(DEFAULT_DATA_DIR), help="数据目录")
    parser.add_argument("--out", default=str(DEFAULT_OUT_DIR), help="输出目录")
    parser.add_argument("--varieties", default="all", help="all 或逗号分隔品种代码，如 RB,CU")
    parser.add_argument("--contracts", default="", help="手工指定合约目录，如 RB=rb2705")
    parser.add_argument("--macd-mode", default="zero_axis", choices=["zero_axis", "cross", "cross_zero"],
                        help="MACD 趋势口径：zero_axis(默认，零轴区域) / cross(金叉) / cross_zero(零轴上金叉)")
    parser.add_argument("--charts", nargs="?", const="hits", choices=["hits", "all"], default=None,
                        help="生成蜡烛图：hits=仅命中形态（默认），all=全部品种")
    parser.add_argument("--daily-bars", type=int, default=120, help="蜡烛图日K显示根数")
    parser.add_argument("--hourly-bars", type=int, default=180, help="蜡烛图小时K显示根数")
    args = parser.parse_args()

    params = Params(macd_mode=args.macd_mode)

    data_dir = Path(args.data)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    if not data_dir.exists():
        print(f"数据目录不存在: {data_dir}\n请先运行 python fetch_data.py")
        return 2

    names = _load_commodity_names()
    wanted = [s.strip().upper() for s in args.varieties.split(",") if s.strip()]
    manual = {}
    for pair in args.contracts.split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            manual[k.strip().upper()] = v.strip().lower()

    variety_dirs = sorted([p for p in data_dir.iterdir() if p.is_dir()])
    if names:
        variety_dirs = [p for p in variety_dirs if p.name.upper() in names]
    if args.varieties.lower() != "all":
        variety_dirs = [p for p in variety_dirs if p.name.upper() in wanted]
        missing = [s for s in wanted if s not in {p.name.upper() for p in variety_dirs}]
        if missing:
            print(f"数据目录中缺少品种: {missing}")

    results, failed = [], {}
    chart_items: list[tuple[dict, pd.DataFrame, pd.DataFrame]] = []
    for variety_dir in variety_dirs:
        sym = variety_dir.name.upper()
        name = names.get(sym, sym)
        try:
            if sym in manual:
                contract_dir = variety_dir / manual[sym]
            else:
                contract_dir = _find_contract_dir(variety_dir)
            if contract_dir is None:
                raise FileNotFoundError("找不到同时包含 daily.csv / 60min.csv 的合约目录")

            daily_df = load_kline(contract_dir / "daily.csv", "date")
            hourly_df = load_kline(contract_dir / "60min.csv", "datetime")
            result = analyze_variety(sym, name, daily_df, hourly_df, contract_dir.name.upper(), params)
            results.append(result)
            if args.charts:
                chart_items.append((result, daily_df, hourly_df))
            print(
                f"[OK] {sym:3s} {name:6s} 日{daily_df.index.size:3d}根/时{hourly_df.index.size:4d}根  "
                f"日:{result['trend']['daily']['trend']} 时:{result['trend']['hourly']['trend']}  "
                f"{result['trend']['overall']:4s}  {result['position']['name']}"
                f"（{result['position']['quality'] or '-'}）"
            )
        except Exception as exc:
            failed[sym] = str(exc)
            print(f"[FAIL] {sym}: {exc}")

    if results:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        json_path = out_dir / f"position_{stamp}.json"
        payload = {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "params": asdict(params),
            "results": results,
        }
        json_path.write_text(
            json.dumps(_jsonable(payload), ensure_ascii=False, indent=2), encoding="utf-8"
        )

        summary = pd.DataFrame([_summary_row(r) for r in results])
        csv_path = out_dir / f"summary_{stamp}.csv"
        summary.to_csv(csv_path, index=False, encoding="utf-8-sig")

        latest_json = out_dir / "position_latest.json"
        latest_csv = out_dir / "summary_latest.csv"
        latest_json.write_text(
            json.dumps(_jsonable(payload), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        summary.to_csv(latest_csv, index=False, encoding="utf-8-sig")
        print(f"\n输出: {json_path}\n      {csv_path}\n      {latest_json}\n      {latest_csv}")

        if args.charts and chart_items:
            chart_dir = out_dir / "charts"
            chart_dir.mkdir(parents=True, exist_ok=True)
            made = 0
            for result, daily_df, hourly_df in chart_items:
                code = result["position"]["code"]
                if args.charts == "hits" and code not in HIT_CODES:
                    continue
                chart_path = chart_dir / f"{result['symbol']}_{result['contract']}_{code}.png"
                try:
                    plot_position_chart(result, daily_df, hourly_df, chart_path, params,
                                        daily_bars=args.daily_bars, hourly_bars=args.hourly_bars)
                    made += 1
                    print(f"[CHART] {result['symbol']:3s} {result['name']:6s} {code} -> {chart_path.name}")
                except Exception as exc:
                    print(f"[CHART FAIL] {result['symbol']}: {exc}")
            print(f"\n图表: {made} 张 -> {chart_dir}")

    print(f"\n完成: {len(results)}/{len(variety_dirs)} 个品种")
    if failed:
        print("失败列表:")
        for sym, err in failed.items():
            print(f"  {sym}: {err}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
