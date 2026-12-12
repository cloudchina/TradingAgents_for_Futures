#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""事件影响度量（事件研究法简化版）

对每个事件与映射品种，取事件日（或其后首个交易日）起的 N 个交易日：
- 每日涨跌幅 → 窗口内最大单日绝对波动（事件强度的唯一依据）
- 窗口累计涨跌 → 判断是否按事件预期方向运行（方向命中）
- 事件前后波动率 → 波动放大倍数

强度分档（按受影响品种的最大单日绝对波动）：
    ≥5% → 5 级；≥3% → 4 级；≥2% → 3 级；≥1% → 2 级；其余 1 级。

数据来源优先级：
1. <DATA_ROOT_DIR>/technical_analysis/<SYM>/ohlc_data.csv（项目已有日K，最稳定）
2. <DATA_ROOT_DIR>/news/daily/<SYM>.csv（本模块缓存，按天刷新）
3. akshare 新浪主连日K（首次拉取后落缓存）

说明：暂不做基准指数超额收益（CAR）。项目内没有稳定的商品指数源，
用原始涨跌衡量“事件对品种的实际冲击”，与需求一致；后续接入指数再补 CAR。
"""
from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd
from loguru import logger

from core.settings import settings

DEFAULT_WINDOW = 5          # 事件后观察窗口（交易日）
PRE_WINDOW = 10             # 事件前波动率基准窗口（交易日）
MIN_HISTORY = 12            # 至少需要的事件前历史交易日


def _backend_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def _data_root() -> Path:
    root = Path(settings.DATA_ROOT_DIR)
    if not root.is_absolute():
        root = _backend_dir() / root
    return root


def _to_frame(df: pd.DataFrame, date_col: str, close_col: str) -> pd.DataFrame:
    df = df[[date_col, close_col]].rename(columns={date_col: "date", close_col: "close"})
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    return (
        df.dropna()
        .drop_duplicates("date")
        .sort_values("date")
        .reset_index(drop=True)
    )


def _read_csv(path: Path) -> Optional[pd.DataFrame]:
    if not path.exists():
        return None
    try:
        raw = pd.read_csv(path, encoding="utf-8-sig")
    except Exception as e:
        logger.warning(f"读取日K失败 {path}: {e}")
        return None
    if raw.empty:
        return None
    date_col = "时间" if "时间" in raw.columns else ("日期" if "日期" in raw.columns else "date")
    close_col = "收盘" if "收盘" in raw.columns else "close"
    if date_col not in raw.columns or close_col not in raw.columns:
        return None
    return _to_frame(raw, date_col, close_col)


class EventStudy:
    """事件影响度量：日K加载（带缓存）+ 窗口指标计算"""

    def __init__(self) -> None:
        self._frames: Dict[str, pd.DataFrame] = {}

    # ------------------------------------------------------------------ 日K

    def daily_dir(self) -> Path:
        return _data_root() / "news" / "daily"

    def daily_bars(self, symbol: str) -> pd.DataFrame:
        symbol = symbol.upper()
        if symbol in self._frames:
            return self._frames[symbol]

        frame = None
        technical = _data_root() / "technical_analysis" / symbol / "ohlc_data.csv"
        if technical.exists():
            frame = _read_csv(technical)

        if frame is None or frame.empty:
            cache = self.daily_dir() / f"{symbol}.csv"
            fresh = cache.exists() and datetime.fromtimestamp(
                cache.stat().st_mtime
            ).date() == date.today()
            if fresh:
                frame = _read_csv(cache)
            else:
                frame = self._fetch_sina(symbol, cache)
                if frame is None or frame.empty:
                    # 拉取失败时退回旧缓存，指标可能缺最近几天，但不影响历史事件
                    frame = _read_csv(cache)

        self._frames[symbol] = frame if frame is not None else pd.DataFrame()
        return self._frames[symbol]

    @staticmethod
    def _fetch_sina(symbol: str, cache: Path) -> Optional[pd.DataFrame]:
        try:
            import akshare as ak

            raw = ak.futures_main_sina(
                symbol=f"{symbol}0",
                start_date="20190101",
                end_date=datetime.now().strftime("%Y%m%d"),
            )
            if raw is None or raw.empty:
                return None
            frame = _to_frame(raw, "日期", "收盘价")
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".csv.tmp")
            frame.to_csv(tmp, index=False, encoding="utf-8-sig")
            os.replace(tmp, cache)
            return frame
        except Exception as e:
            logger.warning(f"{symbol} 日K拉取失败: {e}")
            return None

    # ------------------------------------------------------------------ 度量

    def measure(
        self,
        symbol: str,
        event_date: str,
        window: int = DEFAULT_WINDOW,
        direction: str = "both",
        strict_next: bool = False,
        reaction_days: int = 1,
    ) -> Optional[Dict]:
        """计算单个品种在事件窗口内的表现。

        Args:
            event_date: 事件日期 YYYY-MM-DD
            window: 事件后观察交易日数（用于区间累计、波动率对比）
            direction: 配置里的预期方向 long/short/both
            strict_next: True 时从事件日之后的首个交易日起算（新闻联播 19:00 播出，当日盘面未反应）
            reaction_days: 强度冲击窗口（国内 1 日，海外考虑时差 2 日）
        """
        frame = self.daily_bars(symbol)
        if frame is None or len(frame) < MIN_HISTORY + 2:
            return None

        target = pd.Timestamp(event_date)
        mask = (frame["date"] > target) if strict_next else (frame["date"] >= target)
        if not mask.any():
            return None
        entry = int(mask.values.argmax())
        if entry < MIN_HISTORY:
            return None

        close = frame["close"]
        returns = close.pct_change()
        last = len(frame) - 1
        planned_end = entry + window
        complete = planned_end <= last
        actual_end = min(planned_end, last)
        post = returns.iloc[entry:actual_end + 1]
        if post.empty:
            return None

        # 强度冲击窗口：事件后 1 个交易日（海外 2 个），不足时标记未完成
        reaction_days = max(1, int(reaction_days))
        reaction_end = entry + reaction_days - 1
        reaction_complete = reaction_end <= last
        reaction_slice = returns.iloc[entry:min(reaction_end, last) + 1]
        reaction_move = float(reaction_slice.abs().max()) if not reaction_slice.empty else None

        max_abs = float(post.abs().max())
        cum = float(close.iloc[actual_end] / close.iloc[entry - 1] - 1)
        ret_1d = returns.iloc[entry]
        pre = returns.iloc[max(0, entry - PRE_WINDOW):entry]
        vol_before = float(pre.std(ddof=0)) if len(pre) >= 3 else None
        vol_after = float(post.std(ddof=0)) if len(post) >= 2 else None
        vol_ratio = None
        if vol_before and vol_after is not None and vol_before > 0:
            vol_ratio = vol_after / vol_before

        hit = None
        if complete and direction in ("long", "short"):
            hit = int(cum > 0) if direction == "long" else int(cum < 0)

        return {
            "symbol": symbol.upper(),
            "entry_date": frame["date"].iloc[entry].strftime("%Y-%m-%d"),
            "status": "ok" if complete else "incomplete",
            "ret_1d": None if pd.isna(ret_1d) else float(ret_1d),
            "max_abs_ret": max_abs,
            "cum_ret": cum,
            "reaction_days": reaction_days,
            "reaction_move": reaction_move,
            "reaction_complete": reaction_complete,
            "vol_before": vol_before,
            "vol_after": vol_after,
            "vol_ratio": vol_ratio,
            "direction": direction,
            "direction_hit": hit,
            "window": window,
        }


event_study = EventStudy()
