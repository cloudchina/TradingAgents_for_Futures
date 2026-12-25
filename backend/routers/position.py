"""趋势关键位置 API 路由（全品种快照 + 人工定向盯盘）"""
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import FileResponse
from loguru import logger
from pydantic import BaseModel

from services.position_monitor_service import position_monitor_service
from services.monitor_notification_service import monitor_notification_service
from services.position_service import position_service

router = APIRouter(prefix="/api/position", tags=["趋势关键位置"])


# ---------------------------------------------------------------------------
# 人工定向盯盘
# ---------------------------------------------------------------------------

class MonitorPrecheckRequest(BaseModel):
    symbol: str
    direction: str
    timeframe: str = "auto"


class MonitorCreateRequest(MonitorPrecheckRequest):
    contract: Optional[str] = None
    entry_price: Optional[float] = None
    lots: Optional[int] = None
    action_mode: Optional[str] = None
    reverse_mode: Optional[str] = None
    note: str = ""


class MonitorUpdateRequest(BaseModel):
    direction: Optional[str] = None
    timeframe: Optional[str] = None
    contract: Optional[str] = None
    entry_price: Optional[float] = None
    lots: Optional[int] = None
    action_mode: Optional[str] = None
    reverse_mode: Optional[str] = None
    note: Optional[str] = None


class MonitorAlertReadRequest(BaseModel):
    ids: Optional[List[int]] = None
    item_id: Optional[str] = None


@router.get("/monitors")
async def list_monitors() -> Dict[str, Any]:
    """我的盯盘列表（含最新证伪状态、动作腿与数据健康）。"""
    try:
        items = position_monitor_service.list_items()
        return {"items": items, "mode": position_monitor_service.mode_info()}
    except Exception as e:
        logger.exception(f"读取盯盘列表失败: {e}")
        raise HTTPException(status_code=500, detail=f"读取盯盘列表失败: {str(e)[:200]}")


@router.post("/monitors/precheck")
async def precheck_monitor(payload: MonitorPrecheckRequest) -> Dict[str, Any]:
    """录入预检：系统趋势、逆系统提示、20EMA 距离、周期解析与数据同步状态。"""
    try:
        return position_monitor_service.precheck(
            payload.symbol, payload.direction, payload.timeframe,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception(f"盯盘预检失败: {e}")
        raise HTTPException(status_code=500, detail=f"盯盘预检失败: {str(e)[:200]}")


@router.post("/monitors")
async def create_monitor(payload: MonitorCreateRequest) -> Dict[str, Any]:
    """新建人工盯盘项（默认仅提醒；自动执行需手数，且受全局总闸约束）。"""
    try:
        return position_monitor_service.create_item(payload.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception(f"新建盯盘失败: {e}")
        raise HTTPException(status_code=500, detail=f"新建盯盘失败: {str(e)[:200]}")


@router.get("/monitors/{item_id}")
async def get_monitor(item_id: str) -> Dict[str, Any]:
    """盯盘详情：假设、证据清单、关键位、动作腿、事件与提醒。"""
    try:
        return position_monitor_service.get_item(item_id, include_alerts=True)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.put("/monitors/{item_id}")
async def update_monitor(item_id: str, payload: MonitorUpdateRequest) -> Dict[str, Any]:
    """修改盯盘项；方向/周期/合约变化会归档旧版本并按新策略重建假设。"""
    try:
        data = {k: v for k, v in payload.model_dump().items() if v is not None}
        return position_monitor_service.update_item(item_id, data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception(f"修改盯盘失败: {e}")
        raise HTTPException(status_code=500, detail=f"修改盯盘失败: {str(e)[:200]}")


@router.delete("/monitors/{item_id}")
async def delete_monitor(item_id: str) -> Dict[str, Any]:
    """关闭盯盘（软删除，历史事件与动作保留）。"""
    try:
        return position_monitor_service.delete_item(item_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/monitors/{item_id}/evaluate")
async def evaluate_monitor(item_id: str,
                           fetch: bool = Query(True, description="是否联网刷新行情")) -> Dict[str, Any]:
    """立即检查一次（仅使用已收盘 K 线，盘中越过 20EMA 只写预警）。"""
    try:
        return position_monitor_service.evaluate_item(item_id, fetch=fetch)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.exception(f"盯盘评估失败: {e}")
        raise HTTPException(status_code=500, detail=f"盯盘评估失败: {str(e)[:200]}")


@router.post("/monitors/{item_id}/ack")
async def ack_monitor(item_id: str) -> Dict[str, Any]:
    """人工确认已处理证伪提醒。"""
    try:
        return position_monitor_service.ack_item(item_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/monitor-alerts")
async def list_monitor_alerts(
    unread: bool = Query(True, description="只看未读"),
    limit: int = Query(20, ge=1, le=100),
) -> Dict[str, Any]:
    """盯盘提醒（App.vue 轮询弹窗 + 页面角标）。"""
    return monitor_notification_service.list_alerts(unread_only=unread, limit=limit)


@router.post("/monitor-alerts/read")
async def mark_monitor_alerts_read(
    payload: Optional[MonitorAlertReadRequest] = Body(default=None),
) -> Dict[str, Any]:
    """标记提醒已读；不传 ids/item_id 表示全部已读。"""
    data = payload or MonitorAlertReadRequest()
    return monitor_notification_service.mark_read(ids=data.ids, item_id=data.item_id)


# ---------------------------------------------------------------------------
# 全品种快照（原有能力）
# ---------------------------------------------------------------------------

@router.get("/snapshot")
async def get_snapshot() -> Dict[str, Any]:
    """最新一次判断快照（命中形态 + 后续走势概率 + 趋势证伪），页面直接读取。"""
    return position_service.get_snapshot()


@router.post("/refresh")
async def refresh_position(
    symbols: Optional[str] = Query(None, description="品种代码，逗号分隔，不传则全部"),
    fetch: bool = Query(True, description="是否联网更新日K/60分钟K"),
    force: bool = Query(False, description="强制重取日K（默认当天已更新则跳过）"),
) -> Dict[str, Any]:
    """提交后台刷新任务（取数 + 判断 + 概率回测 + 证伪评估），前端轮询 /tasks/{task_id}。"""
    symbol_list = None
    if symbols:
        symbol_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    task, already = position_service.submit_refresh(
        symbols=symbol_list, fetch=fetch, force=force
    )
    message = (
        f"已有任务在运行（{task['progress']['message']}），已自动跟踪该任务"
        if already
        else "趋势关键位置刷新任务已提交"
    )
    return {"task_id": task["task_id"], "already_running": already,
            "message": message, "task": task}


@router.get("/tasks/{task_id}")
async def get_refresh_task(task_id: str) -> Dict[str, Any]:
    """查询刷新任务进度。"""
    task = position_service.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    return task


@router.get("/detail/{symbol}")
def get_position_detail(symbol: str) -> Dict[str, Any]:
    """单品种完整判断：形态、命中原因、关键价位、后续走势概率、趋势证伪。

    使用同步函数（FastAPI 会放入线程池执行），避免指标计算阻塞事件循环。
    """
    try:
        return position_service.get_detail(symbol)
    except (FileNotFoundError, RuntimeError, ValueError) as e:
        logger.warning(f"位置详情缺少数据 {symbol}: {e}")
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/chart/{symbol}")
def get_position_chart(symbol: str, refresh: bool = False) -> FileResponse:
    """该品种的日K/60分钟K复盘图（首次访问时生成并缓存）。"""
    try:
        path = position_service.get_chart(symbol, refresh=refresh)
    except (FileNotFoundError, RuntimeError, ValueError) as e:
        raise HTTPException(status_code=404, detail=f"暂无可绘制数据: {e}")
    except Exception as e:
        logger.exception(f"生成位置图失败 {symbol}: {e}")
        raise HTTPException(status_code=500, detail=f"生成图表失败: {str(e)[:200]}")
    return FileResponse(path, media_type="image/png", filename=path.name)
