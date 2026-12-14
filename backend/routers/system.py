"""系统状态 API 路由"""
from fastapi import APIRouter
from typing import Dict, Any, List
import os

from core.settings import settings
from core.llm_config import llm_config
from services.cache_service import cache_service
from services.commodity_service import commodity_service
from services.scheduled_service import get_scheduled_runner
from services.position_schedule import position_schedule_runner
from services.data_update_scheduler import data_update_schedule_runner
from services.event_news_scheduler import event_news_runner
from services.word_service import word_report_service

router = APIRouter(prefix="/api/system", tags=["系统状态"])


@router.get("/status")
async def get_system_status() -> Dict[str, Any]:
    """获取系统状态"""
    runner = get_scheduled_runner()
    # 🔧 修复(B4)：品种数量统一取自 commodities.yaml（59），
    # 此前 core/settings.py 曾硬编码 36 个（该字段已在 B5 中删除），与 /api/data 数据品种不一致。
    configured_symbols = commodity_service.get_symbols()
    return {
        # 🔧 LLM 状态改以运行时配置为准（前端「LLM 配置」页面保存后立即反映）
        "bailian_api_configured": llm_config.is_configured(),
        "llm_model": llm_config.get().model,
        "serper_api_configured": bool(settings.SERPER_API_KEY and settings.SERPER_API_KEY != "your_serper_api_key_here"),
        "docx_available": word_report_service.available,
        "cache_count": cache_service.get_cache_count(),
        "scheduler_running": runner.is_running() if runner else False,
        "scheduler_config": runner.config.model_dump() if runner else None,
        # 趋势关键位置：独立定时刷新（默认每天 19:30）
        "position_scheduler_running": position_schedule_runner.is_running(),
        "position_schedule_time": position_schedule_runner.schedule_time,
        # 数据更新：每日增量（默认 19:00）
        "data_update_scheduler_running": data_update_schedule_runner.is_running(),
        "data_update_schedule_time": data_update_schedule_runner.schedule_time,
        # 事件雷达：新闻采集（默认每 60 分钟）
        "event_news_scheduler_running": event_news_runner.is_running(),
        "event_news_interval_minutes": event_news_runner.interval_minutes,
        "supported_commodities": len(configured_symbols),
        "commodity_symbols": configured_symbols,
    }


@router.get("/commodities")
async def get_commodities() -> Dict[str, Any]:
    """获取支持的品种列表（统一以 commodities.yaml 为准）"""
    commodities = commodity_service.get_all_commodities()
    return {
        "commodities": commodities,
        "symbols": [c["symbol"] for c in commodities],
        "count": len(commodities),
    }


@router.get("/health")
async def health_check() -> Dict[str, str]:
    """健康检查"""
    return {"status": "ok"}
