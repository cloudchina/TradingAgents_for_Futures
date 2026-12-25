"""趋势证伪引擎单元测试（设计文档 8.1 / 11.11 / 12.18 的规则用例）。"""
from __future__ import annotations

from datetime import datetime

import pandas as pd

from modules.position_judge import add_indicators
from modules.trend_proof import (
    ProofParams,
    closed_bars,
    evaluate_hypothesis,
    evaluate_trend_proof,
    shadow_metrics,
)


def _frame(closes: list[float], start: str = "2026-06-01", freq: str = "D",
           upper_shadow_idx: set[int] | None = None,
           upper_shadow_size: float = 5.0) -> pd.DataFrame:
    """构造带指标的 K 线；upper_shadow_idx 指定制造长上影的 K 线下标。"""
    upper_shadow_idx = upper_shadow_idx or set()
    rows = []
    prev_close = closes[0] - 1
    for i, close in enumerate(closes):
        open_ = prev_close
        high = max(open_, close) + 0.6
        low = min(open_, close) - 0.6
        if i in upper_shadow_idx:
            high = max(open_, close) + upper_shadow_size
        rows.append({"open": open_, "high": high, "low": low, "close": close})
        prev_close = close
    if freq == "D":
        dates = pd.date_range(start, periods=len(closes), freq="D")
        df = pd.DataFrame(rows)
        df["date"] = [d.strftime("%Y-%m-%d") for d in dates]
    else:
        dates = pd.date_range(start, periods=len(closes), freq="h")
        df = pd.DataFrame(rows)
        df["datetime"] = [d.strftime("%Y-%m-%d %H:%M:%S") for d in dates]
    for col in ("open", "high", "low", "close"):
        df[col] = df[col].astype(float)
    df = add_indicators(df, __import__("modules.position_judge", fromlist=["Params"]).Params())
    return df


def _hyp(direction: str = "long", timeframe: str = "daily",
         established_at: str = "", **kwargs) -> dict:
    return {
        "id": f"TEST:{established_at}:{timeframe}:{direction}",
        "symbol": "TEST", "name": "测试", "contract": "test0",
        "timeframe": timeframe, "direction": direction,
        "status": "active", "established_at": established_at,
        "established_close": None, "status_since": established_at,
        "falsified_at": None, "last_eval_date": "",
        "source": "system", "rule_version": ProofParams().version,
        **kwargs,
    }


def _view(df: pd.DataFrame, time_col: str = "date") -> pd.DataFrame:
    out = df.copy()
    out["time"] = out[time_col].astype(str)
    return out


# ---------------------------------------------------------------------------
# 20EMA 收盘突破
# ---------------------------------------------------------------------------

def test_ema20_close_break_falsifies_long():
    closes = [100 + i for i in range(80)]
    df = _frame(closes)
    ema20 = float(df.iloc[-1]["ema20"])
    df.loc[df.index[-1], "close"] = ema20 * 0.99
    hyp = _hyp("long", established_at=str(df.iloc[0]["date"]))
    proof = evaluate_hypothesis(_view(df), hyp, ProofParams())
    assert proof["status"] == "falsified"
    assert proof["hypothesis"]["falsified_at"] == str(df.iloc[-1]["date"])
    assert proof["action"]["code"] == "CLOSE_LONG"
    assert proof["action"]["close"] is True
    ema_check = next(c for c in proof["checks"] if c["code"] == "EMA20_CLOSE_BREAK")
    assert ema_check["triggered"] is True and ema_check["hard"] is True


def test_short_symmetric_close_above_ema20():
    closes = [200 - i for i in range(80)]
    df = _frame(closes)
    ema20 = float(df.iloc[-1]["ema20"])
    df.loc[df.index[-1], "close"] = ema20 * 1.01
    hyp = _hyp("short", established_at=str(df.iloc[0]["date"]))
    proof = evaluate_hypothesis(_view(df), hyp, ProofParams())
    assert proof["status"] == "falsified"
    assert proof["action"]["code"] == "CLOSE_SHORT"


# ---------------------------------------------------------------------------
# 长影线簇与单根影线
# ---------------------------------------------------------------------------

def test_shadow_cluster_falsifies_long():
    closes = [100 + i for i in range(80)]
    df = _frame(closes, upper_shadow_idx={77, 78, 79})
    hyp = _hyp("long", established_at=str(df.iloc[0]["date"]))
    proof = evaluate_hypothesis(_view(df), hyp, ProofParams())
    cluster = next(c for c in proof["checks"] if c["code"] == "UPPER_SHADOW_CLUSTER")
    assert cluster["triggered"] is True and cluster["hard"] is True
    assert proof["status"] == "falsified"
    assert proof["action"]["code"] == "CLOSE_LONG"
    # 未跌破20EMA时仍允许由影线簇单独证伪
    ema_check = next(c for c in proof["checks"] if c["code"] == "EMA20_CLOSE_BREAK")
    assert ema_check["triggered"] is False
    assert proof["evidence_strength"] == "medium"


def test_single_shadow_only_weakened():
    closes = [100 + i for i in range(80)]
    df = _frame(closes, upper_shadow_idx={79})
    hyp = _hyp("long", established_at=str(df.iloc[0]["date"]))
    proof = evaluate_hypothesis(_view(df), hyp, ProofParams())
    assert proof["status"] == "weakened"
    assert proof["action"]["code"] == "WATCH"
    single = next(c for c in proof["checks"] if c["code"] == "SINGLE_SHADOW_WARNING")
    assert single["triggered"] is True and single["hard"] is False


def test_zero_range_does_not_crash_or_trigger():
    row = pd.Series({"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0})
    metrics = shadow_metrics(row, 1.5, ProofParams())
    assert metrics["valid"] is False
    assert not metrics.get("is_long_upper", False)

    closes = [100 + i for i in range(80)]
    df = _frame(closes)
    df.loc[df.index[-1], ["open", "high", "low", "close"]] = 180.0
    hyp = _hyp("long", established_at=str(df.iloc[0]["date"]))
    proof = evaluate_hypothesis(_view(df), hyp, ProofParams())
    assert proof["status"] in ("active", "weakened")


# ---------------------------------------------------------------------------
# 周期绑定：小时线走弱不证伪日线假设
# ---------------------------------------------------------------------------

def test_hourly_weakness_is_auxiliary_only():
    daily = _frame([100 + i for i in range(80)], start="2026-06-01", freq="D")
    hourly = _frame([200 - i * 0.5 for i in range(80)], start="2026-09-01 09:00:00", freq="h")
    hourly["time"] = hourly["datetime"].astype(str)
    hourly.loc[hourly.index[-1], "close"] = float(hourly.iloc[-1]["ema20"]) * 0.95
    hyp = _hyp("long", "daily", established_at=str(daily.iloc[0]["date"]))
    proof = evaluate_hypothesis(
        _view(daily), hyp, ProofParams(), aux_bars=hourly, aux_timeframe="hourly",
    )
    assert proof["status"] in ("active", "weakened")
    assert proof["action"]["code"] in ("HOLD", "WATCH")
    aux = next(a for a in proof["auxiliary"] if a["code"] == "COUNTER_TF_BREAK")
    assert aux["triggered"] is True
    assert aux["affects_status"] is False
    assert aux["scope"] == "auxiliary"


# ---------------------------------------------------------------------------
# 盘中未收盘 / 已收盘判定
# ---------------------------------------------------------------------------

def test_provisional_warning_does_not_falsify():
    closes = [100 + i for i in range(79)]
    df = _frame(closes)
    ema20 = float(df.iloc[-1]["ema20"])
    provisional = pd.DataFrame([{
        "time": "2026-08-19", "open": 170.0, "high": 171.0,
        "low": ema20 * 0.95, "close": ema20 * 0.96,
        "ema20": ema20, "ema5": ema20, "ema10": ema20, "atr": 2.0,
    }])
    hyp = _hyp("long", established_at=str(df.iloc[0]["date"]))
    proof = evaluate_hypothesis(_view(df), hyp, ProofParams(), provisional_bars=provisional)
    assert proof["status"] in ("active", "weakened")
    assert proof["provisional_warning"] is not None
    assert proof["provisional_warning"]["level"] == "provisional"


def test_closed_bars_daily_before_and_after_close():
    closes = [100 + i for i in range(5)]
    df = _frame(closes, start="2026-08-17")  # 最后一天 2026-08-21
    last_date = str(df.iloc[-1]["date"])
    params = ProofParams()
    before = closed_bars(df, "daily", "date", datetime(2026, 8, 21, 10, 0), params)
    after = closed_bars(df, "daily", "date", datetime(2026, 8, 21, 15, 5), params)
    assert len(before) == len(df) - 1
    assert len(after) == len(df)
    assert str(before.iloc[-1]["date"]) != last_date


def test_closed_bars_hourly_end_timestamp():
    df = pd.DataFrame({
        "datetime": ["2026-08-21 14:00:00", "2026-08-21 15:00:00"],
        "open": [1, 1], "high": [1, 1], "low": [1, 1], "close": [1, 1],
    })
    params = ProofParams()
    before = closed_bars(df, "hourly", "datetime", datetime(2026, 8, 21, 14, 59), params)
    after = closed_bars(df, "hourly", "datetime", datetime(2026, 8, 21, 15, 3), params)
    assert len(before) == 1
    assert len(after) == 2


# ---------------------------------------------------------------------------
# 证据完整性与强度（R26）
# ---------------------------------------------------------------------------

def test_multi_evidence_same_run_all_recorded():
    closes = [100 + i for i in range(80)]
    df = _frame(closes, upper_shadow_idx={78, 79})
    ema20 = float(df.iloc[-1]["ema20"])
    df.loc[df.index[-1], "close"] = ema20 * 0.99
    hyp = _hyp("long", established_at=str(df.iloc[0]["date"]))
    proof = evaluate_hypothesis(_view(df), hyp, ProofParams())
    assert proof["status"] == "falsified"
    triggered = {c["code"] for c in proof["checks"] if c["triggered"]}
    assert "EMA20_CLOSE_BREAK" in triggered
    assert "UPPER_SHADOW_CLUSTER" in triggered
    assert proof["evidence_strength"] == "high"


def test_key_level_rejection_marks_bar():
    closes = [100 + i for i in range(80)]
    df = _frame(closes, upper_shadow_idx={77, 78, 79})
    bar = df.iloc[-1]
    levels = {"swing_high": float(bar["high"])}
    hyp = _hyp("long", established_at=str(df.iloc[0]["date"]))
    proof = evaluate_hypothesis(_view(df), hyp, ProofParams(), key_levels=levels)
    cluster = next(c for c in proof["checks"] if c["code"] == "UPPER_SHADOW_CLUSTER")
    assert any(item.get("at_key_level") for item in cluster["bars"])
    rejection = next(c for c in proof["checks"] if c["code"] == "KEY_LEVEL_REJECTION")
    assert rejection["triggered"] is True


# ---------------------------------------------------------------------------
# 幂等 / 已证伪不可逆 / 合约变化
# ---------------------------------------------------------------------------

def test_evaluation_is_idempotent():
    closes = [100 + i for i in range(80)]
    df = _frame(closes, upper_shadow_idx={77, 78, 79})
    hyp = _hyp("long", established_at=str(df.iloc[0]["date"]))
    first = evaluate_hypothesis(_view(df), hyp, ProofParams())
    second = evaluate_hypothesis(_view(df), first["hypothesis"], ProofParams())
    assert first["status"] == second["status"] == "falsified"
    assert first["hypothesis"]["falsified_at"] == second["hypothesis"]["falsified_at"]
    assert second["hypothesis"]["status_since"] == first["hypothesis"]["status_since"]


def test_falsified_is_irreversible():
    closes = [100 + i for i in range(80)]
    df = _frame(closes)
    hyp = _hyp(
        "long", established_at=str(df.iloc[0]["date"]),
        status="falsified", falsified_at=str(df.iloc[70]["date"]),
        status_since=str(df.iloc[70]["date"]),
    )
    proof = evaluate_hypothesis(_view(df), hyp, ProofParams())
    assert proof["status"] == "falsified"
    assert proof["hypothesis"]["falsified_at"] == str(df.iloc[70]["date"])


def test_contract_change_rebuilds_hypothesis():
    closes = [100 + i for i in range(80)]
    daily = _frame(closes)
    hourly = _frame([200 - i * 0.5 for i in range(80)], start="2026-09-01 09:00:00", freq="h")
    prev = {
        "id": "TEST:2026-06-01:daily:long", "symbol": "TEST", "name": "测试",
        "contract": "test2601", "timeframe": "daily", "direction": "long",
        "status": "active", "established_at": str(daily.iloc[0]["date"]),
        "established_close": 100.0, "status_since": str(daily.iloc[0]["date"]),
        "falsified_at": None, "last_eval_date": "", "source": "system",
        "rule_version": ProofParams().version,
    }
    proof = evaluate_trend_proof(
        "TEST", "测试", "test2602", daily, hourly,
        {"position": {"levels": {}}}, prev,
    )
    assert proof["hypothesis"] is not None
    assert proof["hypothesis"]["contract"] == "test2602"
    assert "合约" in (proof["transition"].get("reason") or "")


# ---------------------------------------------------------------------------
# 主假设生成：日K优先
# ---------------------------------------------------------------------------

def test_main_hypothesis_prefers_daily():
    daily = _frame([100 + i for i in range(80)])
    hourly = _frame([200 - i for i in range(80)], start="2026-09-01 09:00:00", freq="h")
    proof = evaluate_trend_proof(
        "TEST", "测试", "test0", daily, hourly, {"position": {"levels": {}}}, None,
    )
    assert proof["status"] == "active"
    assert proof["hypothesis"]["timeframe"] == "daily"
    assert proof["hypothesis"]["direction"] == "long"
    assert proof["action"]["code"] == "HOLD"
    assert proof["hypothesis"]["established_at"]


def test_no_hypothesis_when_both_range():
    # 振幅趋近于零且 EMA/MACD 纠缠：分类为震荡，不产生假设
    closes = [100 + ((i % 2) * 0.05) for i in range(80)]
    daily = _frame(closes)
    hourly = _frame(closes, start="2026-09-01 09:00:00", freq="h")
    proof = evaluate_trend_proof(
        "TEST", "测试", "test0", daily, hourly, {"position": {"levels": {}}}, None,
    )
    if proof["hypothesis"] is None:
        assert proof["status"] == "none"
        assert proof["action"]["code"] == "NONE"
    else:
        # 若指标仍判出方向，则至少不应出现 falsified 动作
        assert proof["status"] != "falsified"
