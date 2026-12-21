"""趋势关键位置 API 路由"""
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from loguru import logger

from services.position_service import position_service

router = APIRouter(prefix="/api/position", tags=["趋势关键位置"])


@router.get("/snapshot")
async def get_snapshot() -> Dict[str, Any]:
    """最新一次判断快照（命中形态 + 后续走势概率），页面直接读取，无需等待计算。"""
    return position_service.get_snapshot()


@router.post("/refresh")
async def refresh_position(
    symbols: Optional[str] = Query(None, description="品种代码，逗号分隔，不传则全部"),
    fetch: bool = Query(True, description="是否联网更新日K/60分钟K"),
    force: bool = Query(False, description="强制重取日K（默认当天已更新则跳过）"),
) -> Dict[str, Any]:
    """提交后台刷新任务（取数 + 判断 + 概率回测），前端轮询 /tasks/{task_id}。"""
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
    """单品种完整判断：形态、命中原因、关键价位、后续走势概率。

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
