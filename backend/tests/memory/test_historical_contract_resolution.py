"""历史主力合约解析：只允许使用分析日期及之前的本地记录。"""
import pandas as pd

from services.commodity_service import CommodityService


class _Store:
    def __init__(self, frame):
        self.frame = frame

    def _read_local(self, symbol):
        return self.frame.copy()


def test_historical_contract_uses_latest_record_not_after_analysis_date(monkeypatch):
    service = CommodityService()
    frame = pd.DataFrame([
        {"date": "2026-12-01", "symbol": "RB", "dominant_contract": "rb2701"},
        {"date": "2026-12-20", "symbol": "RB", "dominant_contract": "rb2705"},
        {"date": "2027-01-05", "symbol": "RB", "dominant_contract": "rb2710"},
    ])
    monkeypatch.setattr(service, "_main_contract_store", lambda: _Store(frame))

    assert service.get_dominant_contract("RB", as_of_date="2026-12-27") == "rb2705"
    assert service.get_dominant_contract("RB", as_of_date="2026-12-15") == "rb2701"


def test_historical_contract_does_not_fallback_to_current_cache(monkeypatch):
    service = CommodityService()
    service._dominant_cache = {"RB": "rb2710"}
    frame = pd.DataFrame([
        {"date": "2027-01-05", "symbol": "RB", "dominant_contract": "rb2710"},
    ])
    monkeypatch.setattr(service, "_main_contract_store", lambda: _Store(frame))

    assert service.get_dominant_contract("RB", as_of_date="2026-12-27") == ""


def test_historical_contract_returns_empty_for_invalid_date(monkeypatch):
    service = CommodityService()
    monkeypatch.setattr(service, "_main_contract_store", lambda: _Store(pd.DataFrame()))
    assert service.get_dominant_contract("RB", as_of_date="not-a-date") == ""
