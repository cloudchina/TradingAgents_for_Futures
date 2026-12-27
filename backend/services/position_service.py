#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""趋势关键位置服务

职责：
1. 采集主连日K / 60分钟K（akshare），落盘到 <DATA_ROOT_DIR>/position/<SYM>/<SYM>0/
2. 调用 modules.position_judge 判断趋势与关键位置（1a/1b/1c、W底/M顶、大行情后箱体…）
3. 用同一套规则回放历史，统计「同形态出现后 N 个交易日的走势」，
   给出该品种当前的后续走势概率（样本不足时回退到全品种同形态样本）
4. 输出快照 JSON 供前端列表展示，并按需生成蜡烛图（点击品种查看）

设计说明：
- 判断逻辑全部复用 modules.position_judge，本服务只负责数据与统计，不重复实现规则；
- 历史回放使用 judge_prepared（指标对全历史一次性计算），避免逐根重算导致 O(n²)；
- 快照落盘而非每次请求实时计算：全品种取数 + 回测耗时较长，走后台任务 + 轮询。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from loguru import logger

from core.settings import settings
from modules.position_judge import (
    HIT_CODES,
    Params,
    _jsonable,
    add_indicators,
    analyze_variety,
    check_period_alignment,
    judge_prepared,
    plot_position_chart,
    prepare_kline,
)
from services.commodity_service import commodity_service
from services.trend_proof_service import trend_proof_service

# 后续走势概率的默认观察窗口（交易日）与最小可信样本数
DEFAULT_HORIZON = 5
MIN_RELIABLE_SAMPLES = 8
# 历史回放最多回看的日K根数（60分钟K由新浪接口限制，实际可用样本更少）
DEFAULT_BACKTEST_BARS = 250
# 日K全量起始日（首次建库）
DAILY_START = "20180101"
# 单次刷新内行情接口的重试次数（新浪偶发超时/限流）
FETCH_ATTEMPTS = 3

# ---- 命中跟踪（当天命中后继续验证预测是否兑现）----
TRACK_HORIZON = 5           # 观察窗口：5 个交易日
CONFIRM_ATR_MULT = 1.0      # 顺向每推进约 1 个 ATR 记一次「强化确认」
MAX_CONFIRM = 3             # 单条跟踪最多计 3 次确认（加成封顶）
INVALID_ATR_MULT = 1.2      # 逆向超过 1.2 个 ATR 判定预测失效
MIN_MOVE_PCT = 1.5          # ATR 很小时（低波动品种）使用的最小阈值
PROB_ADJUST_PP = 0.05       # 每次强化确认给走势概率带来的加成（5 个百分点）
PROB_ADJUST_CAP = 0.15      # 概率加成上限

_DATA_DIR_NAME = "position"
_CHART_DIR_NAME = "web_charts"
_SNAPSHOT_NAME = "snapshot.json"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _backend_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def _position_root() -> Path:
    """行情根目录：跟随后端 DATA_ROOT_DIR（相对路径按 backend 目录解析）。"""
    root = Path(settings.DATA_ROOT_DIR)
    if not root.is_absolute():
        root = _backend_dir() / root
    return root / _DATA_DIR_NAME


class PositionService:
    """趋势关键位置：行情采集 + 判断 + 概率统计 + 图表"""

    def __init__(self) -> None:
        self.params = Params()
        self.horizon = DEFAULT_HORIZON
        self.backtest_bars = DEFAULT_BACKTEST_BARS
        self._chart_lock = threading.Lock()
        self._tasks: Dict[str, dict] = {}
        self._active: Optional[str] = None
        self._lock = threading.Lock()
        self.proof_service = trend_proof_service

    # ------------------------------------------------------------------ 路径

    def variety_dir(self, symbol: str) -> Path:
        return _position_root() / symbol.upper()

    def contract_dir(self, symbol: str) -> Path:
        return self.variety_dir(symbol) / f"{symbol.upper()}0"

    def chart_dir(self) -> Path:
        return _position_root() / "output" / _CHART_DIR_NAME

    def snapshot_path(self) -> Path:
        return _position_root() / "output" / _SNAPSHOT_NAME

    # ------------------------------------------------------------------ 取数

    def _fetch_daily(self, symbol: str) -> pd.DataFrame:
        """主连日K（新浪主力连续）。"""
        import akshare as ak

        df = ak.futures_main_sina(
            symbol=f"{symbol}0",
            start_date=DAILY_START,
            end_date=datetime.now().strftime("%Y%m%d"),
        )
        if df is None or df.empty:
            raise RuntimeError("日K接口返回空数据")
        df = df.rename(columns={
            "日期": "date", "开盘价": "open", "最高价": "high", "最低价": "low",
            "收盘价": "close", "成交量": "volume", "持仓量": "open_interest",
        })
        return df[["date", "open", "high", "low", "close", "volume"]].copy()

    def _fetch_hourly(self, symbol: str) -> pd.DataFrame:
        """主连60分钟K（新浪分钟线，仅提供近约 1000 根）。"""
        from core.akshare_compat import ak_api

        fetch = ak_api("futures_zh_minute_sina")
        df = fetch(symbol=f"{symbol}0", period="60")
        if df is None or df.empty:
            raise RuntimeError("60分钟K接口返回空数据")
        return df[["datetime", "open", "high", "low", "close", "volume"]].copy()

    @staticmethod
    def _write_csv(df: pd.DataFrame, path: Path) -> None:
        """先写临时文件再替换，避免刷新与图表请求并发读到半截文件。"""
        tmp = path.with_suffix(path.suffix + ".tmp")
        df.to_csv(tmp, index=False, encoding="utf-8-sig")
        tmp.replace(path)

    @staticmethod
    def _read_csv(path: Path) -> Optional[pd.DataFrame]:
        if not path.exists():
            return None
        try:
            return pd.read_csv(path, encoding="utf-8-sig")
        except Exception as e:
            logger.warning(f"读取行情缓存失败 {path.name}: {e}")
            return None

    def _daily_is_fresh(self, path: Path) -> bool:
        """日K最后一个交易日是否已是今天（收盘后即视为最新）。"""
        df = self._read_csv(path)
        if df is None or df.empty:
            return False
        try:
            return str(df["date"].iloc[-1])[:10] >= datetime.now().strftime("%Y-%m-%d")
        except Exception:
            return False

    @staticmethod
    def _with_retry(label: str, fn, attempts: int = FETCH_ATTEMPTS):
        """行情接口偶发超时/限流：重试后仍失败才判定为失败。"""
        last_err: Optional[Exception] = None
        for i in range(attempts):
            try:
                return fn()
            except Exception as e:
                last_err = e
                if i + 1 < attempts:
                    time.sleep(0.6 * (i + 1))
        raise RuntimeError(f"{label}重试{attempts}次仍失败: {str(last_err)[:100]}")

    def _refresh_hourly(self, symbol: str, daily: pd.DataFrame,
                        hourly_path: Path) -> pd.DataFrame:
        """刷新60分钟K，并确保它与日K覆盖同一段行情。

        日K已更新、小时K还是旧缓存时，1a/1b 这类依赖小时近端动量的规则会给出
        与实际相反的结论（例如小时K早已站上5EMA/20EMA却仍判「空头加速」）。
        因此这里宁可让该品种刷新失败，也不允许混用两段行情。
        """
        reason = "接口未返回数据"
        last_err = ""
        for i in range(FETCH_ATTEMPTS):
            err = ""
            try:
                df = self._fetch_hourly(symbol)
                self._write_csv(df, hourly_path)
            except Exception as e:
                err = str(e)[:100]
                last_err = err
                logger.warning(f"{symbol} 60分钟K获取失败（第{i + 1}次）: {err}")
                df = self._read_csv(hourly_path)
            if df is not None and not df.empty:
                sync = check_period_alignment(daily, df)
                if sync["ok"]:
                    if err:
                        logger.warning(f"{symbol} 60分钟K获取失败，改用与日K同步的本地缓存")
                    return df
                reason = sync["reason"]
            elif err:
                reason = f"获取失败（{err}）"
            if i + 1 < FETCH_ATTEMPTS:
                time.sleep(0.8 * (i + 1))
        # 把接口错误一并带到页面失败提示，便于直接定位（如 akshare 接口改名）
        detail = f"{reason}；60分钟K获取失败（{last_err}）" if last_err else reason
        raise RuntimeError(f"日K/60分钟K 数据不同步：{detail}，已跳过判断")

    def ensure_data(self, symbol: str, fetch: bool = True,
                    force: bool = False) -> Tuple[pd.DataFrame, pd.DataFrame]:
        """确保本地有该品种日K/60分钟K，返回 (daily, hourly)。

        两个周期必须同步：任意一个滞后都会让判断失真，直接报错交给上层计入失败。
        """
        symbol = symbol.upper()
        cdir = self.contract_dir(symbol)
        cdir.mkdir(parents=True, exist_ok=True)
        daily_path = cdir / "daily.csv"
        hourly_path = cdir / "60min.csv"

        if fetch:
            # 日K：当天已有数据则跳过，减少接口请求
            if force or not self._daily_is_fresh(daily_path):
                try:
                    df = self._with_retry(f"{symbol} 日K", lambda: self._fetch_daily(symbol))
                    self._write_csv(df, daily_path)
                except Exception as e:
                    if not daily_path.exists():
                        raise RuntimeError(f"日K获取失败: {str(e)[:80]}")
                    logger.warning(f"{symbol} 日K获取失败，改用本地缓存: {str(e)[:80]}")
            daily = self._read_csv(daily_path)
            if daily is None or daily.empty:
                raise RuntimeError("日K数据为空，请先刷新")
            # 60分钟K：每次都刷新，且必须与日K对齐
            hourly = self._refresh_hourly(symbol, daily, hourly_path)
        else:
            daily = self._read_csv(daily_path)
            hourly = self._read_csv(hourly_path)
            if daily is None or hourly is None:
                raise RuntimeError("缺少本地行情数据，请先刷新")
            sync = check_period_alignment(daily, hourly)
            if not sync["ok"]:
                raise RuntimeError(f"日K/60分钟K 数据不同步：{sync['reason']}，请刷新")

        meta = {
            "symbol": symbol,
            "contract": f"{symbol}0",
            "updated_at": _now(),
            "daily_last": str(daily["date"].iloc[-1]) if not daily.empty else "",
            "hourly_last": str(hourly["datetime"].iloc[-1]) if not hourly.empty else "",
        }
        (self.variety_dir(symbol) / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return daily, hourly

    # ------------------------------------------------------------------ 判断

    def analyze(self, symbol: str, name: str, fetch: bool = False,
                force: bool = False) -> Tuple[dict, Dict[str, dict]]:
        """单品种判断 + 历史同形态统计。返回 (result, 统计表)。"""
        daily, hourly = self.ensure_data(symbol, fetch=fetch, force=force)
        result = analyze_variety(symbol.upper(), name, daily, hourly,
                                 contract=f"{symbol.upper()}0", params=self.params)
        stats = self._backtest_symbol(daily, hourly)
        return result, stats

    def _backtest_symbol(self, daily: pd.DataFrame,
                         hourly: pd.DataFrame) -> Dict[str, dict]:
        """逐根回放历史：记录每次判断出的位置形态，以及其后 N 个交易日的涨跌。"""
        p = self.params
        horizon = self.horizon
        daily_ind = add_indicators(prepare_kline(daily, "date"), p)
        hourly_ind = add_indicators(prepare_kline(hourly, "datetime"), p)
        if len(daily_ind) < p.min_bars + horizon + 1:
            return {}

        h_dt = hourly_ind["datetime"].astype(str).to_numpy()
        dates = daily_ind["date"].astype(str).to_numpy()
        closes = daily_ind["close"].to_numpy(dtype=float)
        n = len(daily_ind)
        start = max(p.min_bars, n - self.backtest_bars)

        stats: Dict[str, dict] = {}
        last_code: Optional[str] = None
        for t in range(start, n - horizon):
            # 只使用该日收盘前（含当日）的60分钟K，避免未来数据
            k = int(np.searchsorted(h_dt, f"{dates[t]} 23:59:59", side="right"))
            if k < p.min_bars:
                continue
            d_slice = daily_ind.iloc[: t + 1].reset_index(drop=True)
            h_slice = hourly_ind.iloc[:k].reset_index(drop=True)
            try:
                judged = judge_prepared(d_slice, h_slice, p)
            except Exception:
                continue

            code = judged["position"]["code"]
            # 形态会连续多日保持，只在「首次进入该形态」时计一次样本，
            # 否则同一段行情被重复计数，会把样本量和胜率都放大成假精度
            if code == last_code:
                continue
            last_code = code
            bias = judged["position"]["bias"]
            fwd = float(closes[t + horizon] / closes[t] - 1) if closes[t] else 0.0

            bucket = stats.setdefault(
                code, {"n": 0, "wins": 0, "ups": 0, "sum_ret": 0.0, "directional_n": 0}
            )
            bucket["n"] += 1
            bucket["ups"] += 1 if fwd > 0 else 0
            bucket["sum_ret"] += fwd
            if bias == "偏多":
                bucket["directional_n"] += 1
                bucket["wins"] += 1 if fwd > 0 else 0
            elif bias == "偏空":
                bucket["directional_n"] += 1
                bucket["wins"] += 1 if fwd < 0 else 0
        return stats

    @staticmethod
    def _merge_stats(target: Dict[str, dict], extra: Dict[str, dict]) -> None:
        for code, row in extra.items():
            bucket = target.setdefault(
                code, {"n": 0, "wins": 0, "ups": 0, "sum_ret": 0.0, "directional_n": 0}
            )
            for key in bucket:
                bucket[key] += row.get(key, 0)

    def _probability(self, code: str, bias: str, local: Dict[str, dict],
                     pool: Optional[Dict[str, dict]]) -> dict:
        """当前形态的后续走势概率：优先用品种自身样本，不足则用全品种同形态样本。

        pool 只在「全量刷新」时提供；只刷新部分品种时传入 None，
        否则样本池只覆盖被刷新的那几个品种，概率口径会失真。
        """
        local_row = local.get(code)
        pool_row = (pool or {}).get(code)
        scope, row = "insufficient", None
        if local_row and local_row["n"]:
            scope, row = "self", local_row
        if (row is None or row["n"] < MIN_RELIABLE_SAMPLES) and pool_row and pool_row["n"]:
            if row is None or pool_row["n"] > row["n"]:
                scope, row = "pool", pool_row
        if not row or not row["n"]:
            return {
                "horizon": self.horizon,
                "scope": "insufficient",
                "samples": 0,
                "reliable": False,
                "up_rate": None,
                "win_rate": None,
                "avg_return": None,
                "directional": bias in ("偏多", "偏空"),
            }

        n = row["n"]
        directional = bias in ("偏多", "偏空")
        return {
            "horizon": self.horizon,
            "scope": scope,
            "samples": int(n),
            "reliable": n >= MIN_RELIABLE_SAMPLES,
            "up_rate": round(row["ups"] / n, 3),
            "win_rate": round(row["wins"] / n, 3) if directional and row["directional_n"] else None,
            "avg_return": round(row["sum_ret"] / n, 4),
            "directional": directional,
        }

    @staticmethod
    def _dominant_contract(symbol: str, fallback: str = "") -> str:
        """页面上展示的具体主力合约（如 rb2705）；主力合约库未同步到时回退主连代码。"""
        return commodity_service.get_dominant_contract(symbol) or fallback or f"{symbol.upper()}0"

    # ------------------------------------------------------------------ 快照

    def _item(self, result: dict, probability: dict,
              track: Optional[dict] = None) -> dict:
        pos = result["position"]
        trend = result["trend"]
        reasons = pos.get("reasons") or []
        code = pos["code"]
        quality_base = pos["quality"] or ""
        current_hit = code in HIT_CODES
        proof = result.get("proof") or {}
        hyp = proof.get("hypothesis") or {}
        action = proof.get("action") or {}

        # 跟踪中的命中：质量随强化确认上调，方向概率叠加确认加成
        active = track if track and track.get("status") not in ("invalidated", "done") else None
        quality, track_view, adjust_pp = quality_base, None, 0.0
        if active:
            confirmed = int(active.get("confirmed") or 0)
            quality = self._quality_with_confirm(quality_base, confirmed)
            base_rate = probability.get("win_rate")
            if probability.get("directional") and confirmed and base_rate is not None:
                adjust_pp = min(PROB_ADJUST_CAP, PROB_ADJUST_PP * confirmed)
                probability = {
                    **probability,
                    "final": round(min(0.95, base_rate + adjust_pp), 3),
                    "adjust_pp": round(adjust_pp, 3),
                }
            track_view = self._track_view(active, quality, adjust_pp)

        return {
            "symbol": result["symbol"],
            "name": result["name"],
            "contract": self._dominant_contract(result["symbol"], result["contract"]),
            "as_of_daily": result["as_of"]["daily"],
            "as_of_hourly": result["as_of"]["hourly"],
            "close": result["close"]["daily"],
            "close_hourly": result["close"]["hourly"],
            "daily_trend": trend["daily_trend"],
            "hourly_trend": trend["hourly_trend"],
            "overall_trend": trend["overall"],
            "trend_label": trend["label"],
            "strict_trend": trend["strict"],
            "structure_broken": trend["structure_broken"],
            "position_code": code,
            "position_name": pos["name"],
            "group": pos["group"],
            "bias": pos["bias"],
            "quality": quality,
            "quality_base": quality_base,
            "hit": current_hit or bool(active),
            "current_hit": current_hit,
            "summary": track_view["summary"] if track_view
                       else (reasons[0] if reasons else pos["name"]),
            "reasons": reasons,
            "levels": pos.get("levels") or {},
            "probability": probability,
            "track": track_view,
            "proof_status": proof.get("status") or "none",
            "proof_timeframe": hyp.get("timeframe"),
            "proof_direction": hyp.get("direction"),
            "proof_action": action.get("code") or "NONE",
            "proof_summary": proof.get("summary") or "",
            "proof": proof or None,
        }

    def get_snapshot(self) -> dict:
        path = self.snapshot_path()
        if not path.exists():
            return {
                "generated_at": None,
                "horizon": self.horizon,
                "stats": {"total": 0, "hit": 0, "tracked": 0, "confirmed": 0,
                          "bull": 0, "bear": 0, "range": 0, "falsified": 0, "weakened": 0},
                "items": [],
                "failed": {},
            }
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.error(f"读取位置快照失败: {e}")
            return {
                "generated_at": None,
                "horizon": self.horizon,
                "stats": {"total": 0, "hit": 0, "tracked": 0, "confirmed": 0,
                          "bull": 0, "bear": 0, "range": 0, "falsified": 0, "weakened": 0},
                "items": [],
                "failed": {},
            }

    def ensure_today_snapshot(self, fetch: bool = True) -> dict:
        """分析前调用：当天快照已生成则直接复用，否则补跑一次全量刷新。"""
        today = datetime.now().strftime("%Y-%m-%d")
        snapshot = self.get_snapshot()
        generated = str(snapshot.get("generated_at") or "")[:10]
        if generated == today and snapshot.get("items"):
            logger.info(f"趋势关键位置：当天快照已存在（{snapshot.get('generated_at')}），直接复用")
            return snapshot
        logger.info(f"趋势关键位置：当天快照缺失（最后生成 {generated or '无'}），开始补跑")
        return self.refresh(fetch=fetch)

    def _write_snapshot(self, items: List[dict], failed: Dict[str, str]) -> dict:
        stats = {
            "total": len(items) + len(failed),
            "hit": sum(1 for i in items if i["hit"]),
            "tracked": sum(1 for i in items if i.get("track")),
            "confirmed": sum(1 for i in items
                             if (i.get("track") or {}).get("confirmed")),
            "bull": sum(1 for i in items if i["bias"] == "偏多"),
            "bear": sum(1 for i in items if i["bias"] == "偏空"),
            "range": sum(1 for i in items if i["bias"] == "中性"),
            "falsified": sum(1 for i in items if i.get("proof_status") == "falsified"),
            "weakened": sum(1 for i in items if i.get("proof_status") == "weakened"),
        }
        payload = {
            "generated_at": _now(),
            "horizon": self.horizon,
            "params": _jsonable(self.params.__dict__),
            "stats": stats,
            "items": _jsonable(items),
            "failed": failed,
        }
        path = self.snapshot_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return payload

    # ------------------------------------------------------------------ 命中跟踪

    def tracks_path(self) -> Path:
        return _position_root() / "output" / "tracks.json"

    def _load_tracks(self) -> Dict[str, dict]:
        path = self.tracks_path()
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data.get("tracks") or {}
        except Exception as e:
            logger.warning(f"读取命中跟踪记录失败: {e}")
            return {}

    def _save_tracks(self, tracks: Dict[str, dict]) -> None:
        path = self.tracks_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"updated_at": _now(), "tracks": _jsonable(tracks)}
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def _new_track(self, result: dict) -> dict:
        """当天首次命中 → 建一条跟踪记录（入场价、关键区间、入场时质量）。"""
        pos = result["position"]
        levels = pos.get("levels") or {}
        return {
            "symbol": result["symbol"],
            "name": result["name"],
            "contract": self._dominant_contract(result["symbol"], result["contract"]),
            "entry_date": result["as_of"]["daily"],
            "entry_close": result["close"]["daily"],
            "entry_code": pos["code"],
            "entry_name": pos["name"],
            "bias": pos["bias"],
            "entry_quality": pos["quality"] or "",
            "atr_pct": result["trend"]["daily"].get("atr_pct") or 0,
            # 震荡类形态用箱体/区间边界判断是否已经走出区间
            "range_high": levels.get("box_high") or levels.get("range_high") or levels.get("neckline"),
            "range_low": levels.get("box_low") or levels.get("range_low"),
            "created_at": _now(),
            "last_eval_date": result["as_of"]["daily"],
            "days_tracked": 0,
            "window_done": False,
            "confirmed": 0,
            "max_favorable_pct": 0.0,
            "max_adverse_pct": 0.0,
            "status": "tracking",
            "closed_at": None,
            "closed_reason": None,
        }

    def _evaluate_track(self, track: dict, daily: Optional[pd.DataFrame],
                        latest: Optional[dict]) -> dict:
        """用入场日之后的日K验证跟踪中的预测。

        - 强化确认：顺向每推进约 1 个 ATR 记 1 次（最多 MAX_CONFIRM 次）
        - 失效移除：逆向超过 INVALID_ATR_MULT 个 ATR、方向反转、结构破坏、
          震荡形态走出区间
        """
        if daily is None or daily.empty or not track.get("entry_date"):
            return track
        dates = daily["date"].astype(str).tolist()
        entry_date = str(track["entry_date"])
        if entry_date not in dates:
            return track

        after = daily.iloc[dates.index(entry_date) + 1:]
        track["days_tracked"] = int(len(after))
        track["window_done"] = track["days_tracked"] >= TRACK_HORIZON
        track["last_eval_date"] = dates[-1]
        if after.empty:
            return track

        bias = track.get("bias")
        entry_close = float(track.get("entry_close") or 0) or 1.0
        atr_pct = float(track.get("atr_pct") or 0)
        unit = max(atr_pct * CONFIRM_ATR_MULT, MIN_MOVE_PCT)
        invalid_limit = max(atr_pct * INVALID_ATR_MULT, MIN_MOVE_PCT)
        highs = after["high"].astype(float)
        lows = after["low"].astype(float)
        closes = after["close"].astype(float)

        invalidated, reason = False, ""
        if bias == "偏多":
            fav = (float(highs.max()) / entry_close - 1) * 100
            adverse = (1 - float(lows.min()) / entry_close) * 100
            track["max_favorable_pct"] = round(fav, 2)
            track["max_adverse_pct"] = round(-adverse, 2)
            track["confirmed"] = min(MAX_CONFIRM, int(max(fav, 0) / unit))
            if adverse >= invalid_limit:
                invalidated = True
                reason = f"逆向 {adverse:.2f}% ≥ {invalid_limit:.2f}%（约 {INVALID_ATR_MULT} 个 ATR）"
        elif bias == "偏空":
            fav = (1 - float(lows.min()) / entry_close) * 100
            adverse = (float(highs.max()) / entry_close - 1) * 100
            track["max_favorable_pct"] = round(fav, 2)
            track["max_adverse_pct"] = round(-adverse, 2)
            track["confirmed"] = min(MAX_CONFIRM, int(max(fav, 0) / unit))
            if adverse >= invalid_limit:
                invalidated = True
                reason = f"逆向 {adverse:.2f}% ≥ {invalid_limit:.2f}%（约 {INVALID_ATR_MULT} 个 ATR）"
        else:
            high, low = track.get("range_high"), track.get("range_low")
            if high and low:
                upper = float(high) * 1.005
                lower = float(low) * 0.995
                if bool((closes > upper).any()) or bool((closes < lower).any()):
                    invalidated, reason = True, "收盘走出箱体/区间边界"
            # 震荡形态：观察窗口走完仍在区间内，记 1 次「区间有效」确认
            if not invalidated and track["window_done"]:
                track["confirmed"] = min(MAX_CONFIRM, 1)

        if latest:
            code = latest.get("code") or ""
            opposite = {"偏多": "偏空", "偏空": "偏多"}.get(bias)
            if bias == "偏多" and code == "BULL_BROKEN":
                invalidated, reason = True, "多头结构破坏（收盘跌破日20EMA）"
            elif bias == "偏空" and code == "BEAR_BROKEN":
                invalidated, reason = True, "空头结构破坏（收盘站上日20EMA）"
            elif opposite and latest.get("bias") == opposite:
                invalidated, reason = True, f"方向转为{latest.get('bias')}"

        if invalidated:
            track["status"] = "invalidated"
            track["closed_at"] = _now()
            track["closed_reason"] = reason
        elif track["window_done"]:
            # 观察窗口已走完：预测完成验证，不再作为「跟踪中」覆盖当前判断
            track["status"] = "done"
            track["closed_at"] = _now()
            track["closed_reason"] = f"观察窗口 {TRACK_HORIZON} 个交易日已走完"
        elif track["confirmed"] > 0:
            track["status"] = "confirmed"
        else:
            track["status"] = "tracking"
        return track

    @staticmethod
    def _quality_with_confirm(base: str, confirmed: int) -> str:
        """质量随强化确认逐级上调（弱→中→强），已有「强」不再变化。"""
        score = {"弱": 1, "中": 2, "强": 3}.get(base or "", 0) + max(0, confirmed)
        if score <= 0:
            return base or ""
        if score == 1:
            return "弱"
        if score == 2:
            return "中"
        return "强"

    @staticmethod
    def _track_view(track: dict, quality_adjusted: str, adjust_pp: float) -> dict:
        days = int(track.get("days_tracked") or 0)
        confirmed = int(track.get("confirmed") or 0)
        fav = float(track.get("max_favorable_pct") or 0)
        if days <= 0:
            summary = f"今日命中 · 入场 {track.get('entry_close')} · 待验证"
        else:
            parts = [f"跟踪 {days} 日"]
            if confirmed:
                parts.append(f"确认 {confirmed} 次")
            parts.append(f"顺向最大 {fav:+.2f}%")
            summary = " · ".join(parts)
        return {
            "entry_date": track.get("entry_date"),
            "entry_code": track.get("entry_code"),
            "entry_name": track.get("entry_name"),
            "entry_close": track.get("entry_close"),
            "entry_quality": track.get("entry_quality") or "",
            "quality_adjusted": quality_adjusted,
            "bias": track.get("bias"),
            "days_tracked": days,
            "horizon": TRACK_HORIZON,
            "window_done": bool(track.get("window_done")),
            "confirmed": confirmed,
            "max_favorable_pct": track.get("max_favorable_pct"),
            "max_adverse_pct": track.get("max_adverse_pct"),
            "status": track.get("status"),
            "adjust_pp": round(adjust_pp, 3),
            "summary": summary,
        }

    # ------------------------------------------------------------------ 批次

    def _targets(self, symbols: Optional[List[str]]) -> List[dict]:
        all_rows = commodity_service.get_all_commodities()
        wanted = {s.strip().upper() for s in symbols or [] if s and s.strip()}
        if wanted:
            all_rows = [r for r in all_rows if str(r.get("symbol", "")).upper() in wanted]
        return all_rows

    def refresh(self, symbols: Optional[List[str]] = None, fetch: bool = True,
                force: bool = False, workers: int = 4,
                progress=None) -> dict:
        """全品种刷新（同步执行，由后台任务线程调用）。"""
        rows = self._targets(symbols)
        total = len(rows)
        items: List[dict] = []
        failed: Dict[str, str] = {}
        stats_by_symbol: Dict[str, Dict[str, dict]] = {}
        results: Dict[str, dict] = {}

        if progress:
            progress(0, total, f"开始处理 {total} 个品种")

        def work(row: dict) -> Tuple[str, dict, Dict[str, dict]]:
            symbol = str(row.get("symbol", "")).upper()
            name = str(row.get("name", "") or symbol)
            result, stats = self.analyze(symbol, name, fetch=fetch, force=force)
            return symbol, result, stats

        done = 0
        pool: Dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool_exec:
            futures = {pool_exec.submit(work, row): row for row in rows}
            for future in as_completed(futures):
                row = futures[future]
                symbol = str(row.get("symbol", "")).upper()
                name = str(row.get("name", "") or symbol)
                done += 1
                try:
                    symbol, result, stats = future.result()
                    results[symbol] = result
                    stats_by_symbol[symbol] = stats
                    if progress:
                        progress(done, total, f"{symbol} {name} → {result['position']['name']}")
                except Exception as e:
                    failed[symbol] = str(e)[:160]
                    logger.warning(f"位置判断失败 {symbol}: {e}")
                    if progress:
                        progress(done, total, f"{symbol} 失败：{str(e)[:60]}")

        for stats in stats_by_symbol.values():
            self._merge_stats(pool, stats)

        # 只刷新部分品种时样本池不完整，禁用跨品种回退
        usable_pool = pool if not symbols else None
        tracks = self._load_tracks()
        proof_records = self.proof_service.load_records()
        for symbol, result in results.items():
            probability = self._probability(
                result["position"]["code"], result["position"]["bias"],
                stats_by_symbol.get(symbol, {}), usable_pool,
            )
            daily = self._read_csv(self.contract_dir(symbol) / "daily.csv")
            hourly = self._read_csv(self.contract_dir(symbol) / "60min.csv")
            # 0) 趋势假设与证伪（日K优先、周期绑定、已收盘K全量扫描）
            try:
                contract = self._dominant_contract(symbol, result["contract"])
                result["proof"] = self.proof_service.evaluate(
                    proof_records, symbol, result["name"], contract, result, daily, hourly,
                )
            except Exception as e:
                logger.warning(f"{symbol} 趋势证伪评估失败: {e}")
                result["proof"] = None
            # 1) 已有跟踪：用最新日K验证预测（强化确认 / 失效移除 / 窗口到期归档）
            track = tracks.get(symbol)
            if track and track.get("status") not in ("invalidated", "done"):
                latest = {"code": result["position"]["code"],
                          "bias": result["position"]["bias"]}
                track = self._evaluate_track(track, daily, latest)
                tracks[symbol] = track
            active = track if track and track.get("status") not in ("invalidated", "done") else None
            # 2) 今天首次命中：新建跟踪记录（一致就继续保留，不再依赖当天是否仍命中）
            if active is None and result["position"]["code"] in HIT_CODES:
                active = self._new_track(result)
                tracks[symbol] = active
            items.append(self._item(result, probability, active))
        self._save_tracks(tracks)
        self.proof_service.save_records(proof_records)

        if symbols:
            # 部分刷新：与既有快照合并，避免把其它品种从页面上冲掉
            previous = self.get_snapshot()
            merged = {i["symbol"]: i for i in previous.get("items", [])}
            for item in items:
                merged[item["symbol"]] = item
            for symbol in failed:
                merged.pop(symbol, None)
            items = list(merged.values())
            refreshed = set(results) | set(failed)
            failed = {
                **{k: v for k, v in previous.get("failed", {}).items() if k not in refreshed},
                **failed,
            }

        self._sort_items(items)
        payload = self._write_snapshot(items, failed)
        try:
            from services.trend_position_memory_bridge import trend_position_memory_bridge
            sync_result = trend_position_memory_bridge.sync_snapshot(payload)
            if sync_result.get("imported"):
                logger.info(
                    f"趋势关键位置证据回流记忆：新增 {sync_result['imported']} 条"
                )
        except Exception as e:
            logger.warning(f"趋势关键位置证据回流失败（不影响快照刷新）：{e}")
        logger.info(
            f"趋势关键位置刷新完成：{len(items)} 个品种成功，{len(failed)} 个失败，"
            f"命中形态 {payload['stats']['hit']} 个"
        )
        return payload

    @staticmethod
    def _sort_items(items: List[dict]) -> None:
        """已证伪优先；命中形态其次；跟踪中的按确认次数靠前，再按方向归类、质量从高到低。"""
        quality_rank = {"强": 3, "中": 2, "弱": 1}
        items.sort(key=lambda i: (
            i.get("proof_status") != "falsified",
            not i["hit"],
            -int((i.get("track") or {}).get("confirmed") or 0),
            {"偏多": 0, "偏空": 1, "中性": 2}.get(i["bias"], 3),
            -quality_rank.get(i["quality"], 0),
            i["symbol"],
        ))

    # ------------------------------------------------------------------ 任务

    def submit_refresh(self, symbols: Optional[List[str]] = None,
                       fetch: bool = True, force: bool = False) -> Tuple[dict, bool]:
        """提交后台刷新任务，返回 (task, already_running)。"""
        with self._lock:
            active = self._tasks.get(self._active) if self._active else None
            if active and active["status"] in ("pending", "running"):
                return active, True
            task = {
                "task_id": uuid.uuid4().hex[:12],
                "status": "pending",
                "created_at": _now(),
                "finished_at": None,
                "progress": {"current": 0, "total": 0, "percent": 0, "message": "任务已提交"},
                "error": None,
            }
            self._tasks[task["task_id"]] = task
            self._active = task["task_id"]
            self._prune()

        threading.Thread(
            target=self._run_task,
            args=(task["task_id"], symbols, fetch, force),
            daemon=True,
            name=f"position-refresh-{task['task_id']}",
        ).start()
        return task, False

    def _run_task(self, task_id: str, symbols: Optional[List[str]],
                  fetch: bool, force: bool) -> None:
        task = self._tasks[task_id]

        def progress(current: int, total: int, message: str) -> None:
            task["progress"] = {
                "current": current,
                "total": total,
                "percent": int(current / total * 100) if total else 0,
                "message": message,
            }

        task["status"] = "running"
        try:
            self.refresh(symbols=symbols, fetch=fetch, force=force, progress=progress)
            task["status"] = "success"
        except Exception as e:
            task["status"] = "failed"
            task["error"] = str(e)[:300]
            logger.exception(f"趋势关键位置刷新失败: {e}")
        finally:
            task["finished_at"] = _now()
            with self._lock:
                if self._active == task_id:
                    self._active = None

    def get_task(self, task_id: str) -> Optional[dict]:
        return self._tasks.get(task_id)

    def _prune(self) -> None:
        if len(self._tasks) <= 20:
            return
        for key in sorted(self._tasks, key=lambda k: self._tasks[k]["created_at"])[:-20]:
            self._tasks.pop(key, None)

    # ------------------------------------------------------------------ 图表

    def get_chart(self, symbol: str, refresh: bool = False) -> Path:
        """生成（或复用）该品种的复盘蜡烛图。"""
        symbol = symbol.upper()
        with self._chart_lock:
            daily, hourly = self.ensure_data(symbol, fetch=False)
            name = next(
                (str(r.get("name") or symbol)
                 for r in commodity_service.get_all_commodities()
                 if str(r.get("symbol", "")).upper() == symbol),
                symbol,
            )
            result = analyze_variety(symbol, name, daily, hourly,
                                     contract=f"{symbol}0", params=self.params)
            code = result["position"]["code"]

            chart_dir = self.chart_dir()
            chart_dir.mkdir(parents=True, exist_ok=True)
            path = chart_dir / f"{symbol}_{code}.png"

            data_mtime = max(
                (self.contract_dir(symbol) / "daily.csv").stat().st_mtime,
                (self.contract_dir(symbol) / "60min.csv").stat().st_mtime,
            )
            if path.exists() and not refresh and path.stat().st_mtime >= data_mtime:
                return path

            # 形态变化后旧图已无意义，清掉避免目录堆积
            for stale in chart_dir.glob(f"{symbol}_*.png"):
                if stale != path:
                    stale.unlink(missing_ok=True)
            plot_position_chart(result, daily, hourly, path, self.params)
            return path

    def get_detail(self, symbol: str) -> dict:
        """单品种完整判断（含关键位与概率），供详情抽屉使用。"""
        symbol = symbol.upper()
        snapshot = self.get_snapshot()
        item = next((i for i in snapshot.get("items", []) if i["symbol"] == symbol), None)
        daily, hourly = self.ensure_data(symbol, fetch=False)
        name = item["name"] if item else symbol
        result = analyze_variety(symbol, name, daily, hourly,
                                 contract=f"{symbol}0", params=self.params)
        probability = item.get("probability") if item else {
            "horizon": self.horizon,
            "scope": "insufficient",
            "samples": 0,
            "reliable": False,
            "up_rate": None,
            "win_rate": None,
            "avg_return": None,
            "directional": result["position"]["bias"] in ("偏多", "偏空"),
        }
        proof = item.get("proof") if item else None
        if proof is None:
            # 快照早于证伪功能上线时兜底：只读评估，不写 hypotheses.json
            proof = self.proof_service.evaluate_readonly(
                symbol, result["name"], self._dominant_contract(symbol, result["contract"]),
                result, daily, hourly,
            )
        return {
            "symbol": result["symbol"],
            "name": result["name"],
            "contract": self._dominant_contract(symbol, result["contract"]),
            "as_of": result["as_of"],
            "close": result["close"],
            "trend": result["trend"],
            "position": result["position"],
            "probability": probability,
            "track": item.get("track") if item else None,
            "proof": proof,
            "generated_at": snapshot.get("generated_at"),
        }


position_service = PositionService()
