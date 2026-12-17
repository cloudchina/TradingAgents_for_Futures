"""新闻事件 API 路由（P0：归档 / 检索 / 采集任务）"""
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException, Query
from loguru import logger
from pydantic import BaseModel

from services.event_service import event_service

router = APIRouter(prefix="/api/events", tags=["新闻事件"])


class AlertReadRequest(BaseModel):
    ids: Optional[List[int]] = None


@router.get("")
async def list_events(
    days: int = Query(90, ge=1, le=3650, description="回看天数"),
    symbol: Optional[str] = Query(None, description="品种代码，如 SC / RB"),
    q: Optional[str] = Query(None, description="关键词，命中主题或全文检索"),
    topic: Optional[str] = Query(None, description="主题 id，如 middle_east"),
    limit: int = Query(50, ge=1, le=200, description="返回事件数上限"),
    recent_only: bool = Query(True, description="只展示最近 5 个交易日（强冲击事件冻结置顶）"),
) -> Dict[str, Any]:
    """事件时间线：按日期倒序返回事件节点、阶段、涉及品种与来源链接。"""
    try:
        return event_service.search_events(
            days=days, symbol=symbol, query=q, topic=topic, limit=limit,
            recent_only=recent_only,
        )
    except Exception as e:
        logger.exception(f"事件检索失败: {e}")
        raise HTTPException(status_code=500, detail=f"事件检索失败: {str(e)[:200]}")


@router.get("/topics")
async def list_topics() -> Dict[str, Any]:
    """主题图谱：每个主题的关键词与关联品种。"""
    topics = event_service.topics()
    return {
        "count": len(topics),
        "topics": [
            {
                "id": t["id"],
                "name": t["name"],
                "keywords": t["keywords"],
                "varieties": [
                    {
                        "symbol": str(v["symbol"]).upper(),
                        "name": event_service.symbol_name(str(v["symbol"])),
                        "channel": str(v.get("channel") or ""),
                        "direction": str(v.get("direction") or "both"),
                        "lag_days": int(v.get("lag_days") or 0),
                    }
                    for v in t["varieties"]
                ],
            }
            for t in topics
        ],
    }


@router.get("/articles")
async def search_articles(
    q: str = Query(..., description="全文检索关键词"),
    days: int = Query(90, ge=1, le=3650),
    limit: int = Query(50, ge=1, le=200),
) -> Dict[str, Any]:
    """原始新闻检索（不聚合事件），用于核对来源。"""
    try:
        return event_service.search_articles(q, days=days, limit=limit)
    except Exception as e:
        logger.exception(f"新闻检索失败: {e}")
        raise HTTPException(status_code=500, detail=f"新闻检索失败: {str(e)[:200]}")


@router.get("/stats")
async def get_stats() -> Dict[str, Any]:
    """归档统计：各来源条数、时间范围、各主题事件数。"""
    return event_service.stats()


@router.post("/refresh")
async def refresh_events(
    days: int = Query(3, ge=1, le=3650, description="回溯天数，首次建库建议 90"),
    sources: Optional[str] = Query(
        None, description="数据源，逗号分隔：cctv,wscn,flash,gdelt；不传则全部"
    ),
) -> Dict[str, Any]:
    """提交后台采集任务，前端轮询 /tasks/{task_id}。"""
    source_list = None
    if sources:
        source_list = [s.strip().lower() for s in sources.split(",") if s.strip()]
    task, already = event_service.submit_refresh(days=days, sources=source_list)
    message = (
        f"已有任务在运行（{task['progress']['message']}），已自动跟踪该任务"
        if already
        else "新闻采集任务已提交"
    )
    return {"task_id": task["task_id"], "already_running": already,
            "message": message, "task": task}


@router.post("/enrich")
async def enrich_events(
    days: int = Query(90, ge=1, le=3650, description="回看天数"),
    limit: int = Query(30, ge=1, le=200, description="单次最多生成多少条摘要"),
    refresh: bool = Query(False, description="是否重新生成已有摘要"),
) -> Dict[str, Any]:
    """提交后台摘要生成任务（LLM 生成事件摘要、要点与强度），轮询 /tasks/{task_id}。"""
    task, already = event_service.submit_enrich(days=days, limit=limit, refresh=refresh)
    message = (
        f"已有任务在运行（{task['progress']['message']}），已自动跟踪该任务"
        if already
        else "事件摘要任务已提交"
    )
    return {"task_id": task["task_id"], "already_running": already,
            "message": message, "task": task}


@router.post("/impact")
async def compute_impact(
    days: int = Query(365, ge=1, le=3650, description="回看天数"),
    window: int = Query(0, ge=0, le=20, description="事件后观察交易日数，0=使用配置"),
    refresh: bool = Query(False, description="是否重算已计算过的事件"),
) -> Dict[str, Any]:
    """提交后台任务：按事件后品种实际波动计算强度与窗口表现。"""
    task, already = event_service.submit_impact(
        days=days, window=window or None, refresh=refresh
    )
    message = (
        f"已有任务在运行（{task['progress']['message']}），已自动跟踪该任务"
        if already
        else "事件影响计算任务已提交"
    )
    return {"task_id": task["task_id"], "already_running": already,
            "message": message, "task": task}


@router.get("/impact/stats")
async def impact_stats(
    days: int = Query(365, ge=1, le=3650, description="回看天数"),
    topic: Optional[str] = Query(None, description="主题 id，不传则全部"),
) -> Dict[str, Any]:
    """同主题历史事件的分品种统计：平均波动、平均累计涨跌、方向命中率。"""
    return event_service.impact_stats(days=days, topic=topic)


@router.get("/alerts")
async def list_alerts(
    unread: bool = Query(True, description="只看未读"),
    limit: int = Query(20, ge=1, le=100),
) -> Dict[str, Any]:
    """盘中冲击提醒列表（前端轮询用于弹窗）。"""
    return event_service.list_alerts(unread_only=unread, limit=limit)


@router.post("/alerts/read")
async def mark_alerts_read(
    payload: Optional[AlertReadRequest] = Body(default=None),
) -> Dict[str, Any]:
    """标记提醒已读；不传 ids 表示全部已读。"""
    return event_service.mark_alerts_read(payload.ids if payload else None)


@router.post("/intraday/check")
async def check_intraday(
    force: bool = Query(True, description="非交易时段也检查（测试用）"),
) -> Dict[str, Any]:
    """立即执行一次盘中检查：波动达到阈值的当日事件提前提升强度并生成提醒。"""
    task, already = event_service.submit_intraday(force=force)
    message = (
        f"已有任务在运行（{task['progress']['message']}），已自动跟踪该任务"
        if already
        else "盘中检查任务已提交"
    )
    return {"task_id": task["task_id"], "already_running": already,
            "message": message, "task": task}


@router.get("/tasks/{task_id}")
async def get_refresh_task(task_id: str) -> Dict[str, Any]:
    task = event_service.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    return task
