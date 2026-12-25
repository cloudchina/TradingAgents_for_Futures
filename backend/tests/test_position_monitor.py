"""人工盯盘服务测试：成立时点、证伪状态、数据异常隔离、动作幂等与确认流程。"""
from __future__ import annotations

import pandas as pd
import pytest

from core.settings import settings
from modules.position_judge import Params, add_indicators
from services import monitor_store
from services.commodity_service import commodity_service
from services.position_monitor_service import DataSyncError, PositionMonitorService
from services.position_service import position_service


def _daily(closes: list[float], start: str = "2026-01-05") -> pd.DataFrame:
    rows, prev = [], closes[0] - 1
    for i, close in enumerate(closes):
        rows.append({
            "open": prev, "high": max(prev, close) + 0.6,
            "low": min(prev, close) - 0.6, "close": close,
        })
        prev = close
    df = pd.DataFrame(rows)
    df["date"] = [d.strftime("%Y-%m-%d") for d in pd.date_range(start, periods=len(closes), freq="D")]
    for col in ("open", "high", "low", "close"):
        df[col] = df[col].astype(float)
    return add_indicators(df, Params())


def _hourly(closes: list[float], start: str = "2026-03-01 09:00:00") -> pd.DataFrame:
    rows, prev = [], closes[0] - 1
    for close in closes:
        rows.append({
            "open": prev, "high": max(prev, close) + 0.6,
            "low": min(prev, close) - 0.6, "close": close,
        })
        prev = close
    df = pd.DataFrame(rows)
    df["datetime"] = [d.strftime("%Y-%m-%d %H:%M:%S")
                      for d in pd.date_range(start, periods=len(closes), freq="h")]
    for col in ("open", "high", "low", "close"):
        df[col] = df[col].astype(float)
    return add_indicators(df, Params())


def _frames(falsify: bool = True):
    closes = [100 + i for i in range(80)]
    daily = _daily(closes)
    if falsify:
        ema20 = float(daily.iloc[-1]["ema20"])
        daily.loc[daily.index[-1], "close"] = ema20 * 0.99
    hourly = _hourly([200 - i * 0.05 for i in range(620)])
    return daily, hourly


@pytest.fixture()
def service(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "DATA_ROOT_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "POSITION_MONITOR_ALERT_CHANNELS", "inapp")
    monkeypatch.setattr(settings, "POSITION_MONITOR_AUTO_EXECUTE_ENABLED", False)
    svc = PositionMonitorService()
    daily, hourly = _frames()
    monkeypatch.setattr(position_service, "ensure_data", lambda *a, **k: (daily, hourly))
    monkeypatch.setattr(commodity_service, "get_commodity",
                        lambda symbol: {"symbol": symbol.upper(), "name": "测试品种"})
    monkeypatch.setattr(commodity_service, "get_dominant_contract", lambda symbol: "test2601")
    return svc


def _create_old_item(svc, **kwargs) -> dict:
    payload = {
        "symbol": "TEST", "direction": "long", "timeframe": "auto",
        "action_mode": "notify", "note": "",
    }
    payload.update(kwargs)
    item = svc.create_item(payload)
    with monitor_store.db() as conn:
        conn.execute(
            "UPDATE monitor_items SET created_at=? WHERE id=?",
            ("2026-01-01 20:00:00", item["id"]),
        )
    return svc.get_item(item["id"])


def test_established_after_created_and_falsified(service):
    item = _create_old_item(service)
    assert item["status"] == "watching"
    assert item["hypothesis"]["established_at"] == ""

    result = service.evaluate_item(item["id"], fetch=False)["item"]
    assert result["arming_status"] == "armed"
    assert result["hypothesis"]["established_at"] == "2026-01-05"
    assert result["status"] == "falsified"
    assert result["hypothesis"]["falsified_at"]
    assert result["last_proof"]["action"]["code"] == "CLOSE_LONG"


def test_notify_mode_creates_single_alert(service):
    item = _create_old_item(service)
    service.evaluate_item(item["id"], fetch=False)
    service.evaluate_item(item["id"], fetch=False)
    detail = service.get_item(item["id"])
    alerts = detail["alerts"]
    assert len([a for a in alerts if a["level"] == "falsified"]) == 1
    assert detail["plans"] == []


def test_data_error_does_not_change_falsified_state(service, monkeypatch):
    item = _create_old_item(service)

    def _boom(*args, **kwargs):
        raise DataSyncError("日K/60分钟K 数据不同步：测试")

    monkeypatch.setattr(position_service, "ensure_data", _boom)
    result = service.evaluate_item(item["id"], fetch=False)
    latest = result["item"]
    assert latest["status"] == "watching"
    assert latest["data_status"] == "misaligned"
    assert latest["hypothesis"]["falsified_at"] is None


def test_auto_close_signal_plan_is_idempotent(service):
    item = _create_old_item(service, action_mode="auto_close", lots=1)
    result = service.evaluate_item(item["id"], fetch=False)["item"]
    assert result["status"] == "falsified"
    plan = result["plans"][0]
    assert plan["adapter"] == "signal"
    close_legs = [leg for leg in plan["legs"] if leg["leg_type"] == "close"]
    assert len(close_legs) == 1
    assert close_legs[0]["status"] == "awaiting_confirmation"
    assert close_legs[0]["intent"]["not_sent"] is True

    again = service.evaluate_item(item["id"], fetch=False)["item"]
    assert len(again["plans"]) == 1
    assert len(again["plans"][0]["legs"]) == 1


def test_contract_mismatch_pauses_auto_action(service, monkeypatch):
    item = _create_old_item(service, action_mode="auto_close", lots=1)
    monkeypatch.setattr(commodity_service, "get_dominant_contract", lambda symbol: "test2602")
    result = service.evaluate_item(item["id"], fetch=False)["item"]
    assert result["contract_mismatch"] is True
    assert result["plans"] == []
    levels = {a["level"] for a in result["alerts"]}
    assert "contract_mismatch" in levels


def test_ack_after_falsified(service):
    item = _create_old_item(service)
    service.evaluate_item(item["id"], fetch=False)
    acked = service.ack_item(item["id"])
    assert acked["status"] == "acknowledged"
    # 冻结状态不再参与批量评估
    assert service.evaluate_all(fetch=False)["items"] == 0
