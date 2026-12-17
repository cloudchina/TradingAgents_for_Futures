"""数据管理 API 路由"""
from fastapi import APIRouter, HTTPException, Query
from typing import Dict, Any, List, Optional
from loguru import logger

from services.data_service import data_manager_service
from services.commodity_service import commodity_service
from services.data_task_service import data_task_service
from services.bulk_update_service import RETRY_MAX_WORKERS
from models.data import DataStatusResponse

router = APIRouter(prefix="/api/data", tags=["数据管理"])

VALID_MODULES = ["inventory", "positioning", "term_structure", "technical_analysis", "basis", "receipt"]


@router.get("/status", response_model=DataStatusResponse)
async def get_data_status() -> DataStatusResponse:
    """获取数据状态"""
    return data_manager_service.get_data_status()


@router.get("/freshness")
async def get_data_freshness() -> Dict[str, Any]:
    """各模块最新数据日期（轻量：只读表头与末行，供前端展示数据截止日）。"""
    return data_manager_service.get_data_freshness()


@router.get("/commodities")
async def get_commodities() -> List[Dict[str, Any]]:
    """获取所有品种配置（含主力合约和数据状态）"""
    return data_manager_service.get_commodities()


@router.get("/dominant-contracts")
async def get_dominant_contracts() -> Dict[str, str]:
    """获取主力合约映射"""
    return commodity_service.get_all_dominant_contracts()


@router.post("/dominant-contracts/refresh")
async def refresh_dominant_contracts() -> Dict[str, Any]:
    """从 akshare 刷新主力合约映射（异步任务：提交后立即返回，由前端轮询进度）"""
    task, already = data_task_service.submit_refresh_contracts()
    message = (
        f"已有任务在运行（{task['module_name']}），已自动跟踪该任务"
        if already
        else f"刷新主力合约任务已提交：{task['module_name']}"
    )
    return {"task_id": task["task_id"], "already_running": already, "message": message, "task": task}


@router.get("/varieties/{module_key}")
async def get_module_varieties(module_key: str) -> List[Dict[str, Any]]:
    """获取模块下各品种数据详情"""
    if module_key not in VALID_MODULES:
        raise HTTPException(status_code=400, detail=f"无效模块: {module_key}")
    return data_manager_service.get_module_varieties(module_key)


@router.get("/commodity/{commodity}")
async def check_commodity_data(commodity: str) -> Dict[str, bool]:
    """检查品种数据情况"""
    return data_manager_service.check_commodity_data(commodity.upper())


@router.post("/update/{module_key}")
async def update_data(
    module_key: str,
    target_date: Optional[str] = Query(None, description="目标日期 YYYY-MM-DD"),
    varieties: Optional[str] = Query(None, description="品种代码，逗号分隔，不传则更新全部"),
) -> Dict[str, Any]:
    """更新指定模块数据（异步任务：提交后立即返回，由前端轮询进度）。

    说明：新安装无历史数据时一次更新可能持续很久，同步等待会触发前端超时
    （表现为“报错但后端其实成功”）。本接口改为后台任务 + 轮询模型，
    状态通过 GET /api/data/tasks/{task_id} 获取。
    """
    if module_key not in VALID_MODULES:
        raise HTTPException(status_code=400, detail=f"无效模块: {module_key}")

    variety_list = None
    if varieties:
        variety_list = [v.strip().upper() for v in varieties.split(",") if v.strip()]

    task, already = data_task_service.submit_update(
        module_key, target_date=target_date, varieties=variety_list
    )
    message = (
        f"已有任务在运行（{task['module_name']}），已自动跟踪该任务，无需重复提交"
        if already
        else f"更新任务已提交：{task['module_name']}"
    )
    return {"task_id": task["task_id"], "already_running": already, "message": message, "task": task}


@router.post("/bulk-update")
async def bulk_update(
    modules: Optional[str] = Query(None, description="模块 key，逗号分隔；不传则全部模块"),
    target_date: Optional[str] = Query(None, description="目标日期 YYYY-MM-DD"),
    varieties: Optional[str] = Query(None, description="品种代码，逗号分隔，不传则全部品种"),
    max_workers: int = Query(6, ge=1, le=8, description="并发品种数（akshare 限速，上限 8）"),
    resume: bool = Query(True, description="断点续传：已有数据的品种跳过"),
    force: bool = Query(False, description="强制重跑，无视断点续传"),
    retries: int = Query(2, ge=0, le=5, description="失败品种单批重试次数"),
) -> Dict[str, Any]:
    """【三评 G】全品种批量更新：按品种并发 + 断点续传 + 失败重试。

    与 POST /update/{module_key}（单品种串行、Updater 内部遍历全部品种）互补：
    阶段 0 首轮采集 59 品种 × 7 模块时用它，避免跑几小时且中途失败要重来。
    仍走后台任务 + 轮询（GET /api/data/tasks/{task_id}）。
    """
    if modules:
        module_list = [m.strip() for m in modules.split(",") if m.strip()]
        invalid = [m for m in module_list if m not in VALID_MODULES]
        if invalid:
            raise HTTPException(status_code=400, detail=f"无效模块: {', '.join(invalid)}")
    else:
        module_list = list(VALID_MODULES)

    variety_list = None
    if varieties:
        variety_list = [v.strip().upper() for v in varieties.split(",") if v.strip()]

    task, already = data_task_service.submit_bulk_update(
        module_list,
        varieties=variety_list,
        target_date=target_date,
        max_workers=max_workers,
        resume=resume,
        force=force,
        retries=retries,
    )
    message = (
        f"已有任务在运行（{task['module_name']}），已自动跟踪该任务，无需重复提交"
        if already
        else f"批量更新任务已提交：{task['module_name']}（并发 {max_workers} 路，"
             f"{'断点续传' if resume and not force else '全量重跑'}）"
    )
    return {"task_id": task["task_id"], "already_running": already, "message": message, "task": task}


@router.post("/bulk-update/retry/{task_id}")
async def retry_bulk_update(
    task_id: str,
    max_workers: int = Query(RETRY_MAX_WORKERS, ge=1, le=8, description="并发品种数（重试建议低并发）"),
    retries: int = Query(1, ge=0, le=5, description="本次重试自身的失败重试次数"),
) -> Dict[str, Any]:
    """按失败明细重试：只回放失败的（模块 × 品种），不动已成功的模块。

    失败实际发生在（模块, 品种）粒度；旧版前端只拿扁平 failed_symbols 去重跑
    当前选中的全部模块，会把已成功模块按 resume=false 重下一遍，极易再次触发限流。
    """
    src = data_task_service.get(task_id)
    if src is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    if src.get("status") == "running":
        raise HTTPException(status_code=409, detail="该任务仍在运行，无需重试")

    details = src.get("failed_details") or []
    if not details:
        # 兜底：无明细的历史任务，只能按原任务模块列表整体回放
        symbols = src.get("failed_symbols") or []
        modules = [m for m in (src.get("modules") or []) if m in VALID_MODULES]
        if not symbols or not modules:
            raise HTTPException(status_code=400, detail="该任务没有可重试的失败品种")
        details = [{"module": m, "symbols": symbols} for m in modules]

    per_module: Dict[str, List[str]] = {}
    for item in details:
        mk = item.get("module")
        syms = [str(s).strip().upper() for s in (item.get("symbols") or []) if str(s).strip()]
        if mk in VALID_MODULES and syms:
            per_module.setdefault(mk, []).extend(syms)
    if not per_module:
        raise HTTPException(status_code=400, detail="该任务没有可重试的失败品种")

    # resume=False：失败品种可能留下半截 CSV，必须绕过断点续传判定
    task, already = data_task_service.submit_bulk_update(
        list(per_module.keys()),
        symbols_by_module=per_module,
        target_date=src.get("target_date"),
        max_workers=max_workers,
        resume=False,
        force=False,
        retries=retries,
    )
    message = (
        f"已有任务在运行（{task['module_name']}），已自动跟踪该任务，无需重复提交"
        if already
        else f"失败重试任务已提交：{'、'.join(per_module.keys())}，"
             f"共 {sum(len(v) for v in per_module.values())} 个品种次（并发 {max_workers} 路）"
    )
    return {"task_id": task["task_id"], "already_running": already, "message": message, "task": task}


@router.get("/tasks")
async def list_update_tasks(
    limit: int = Query(10, ge=1, le=50, description="返回最近任务条数"),
) -> Dict[str, Any]:
    """最近的数据更新/刷新任务列表（新任务在前）"""
    return {"tasks": data_task_service.list(limit=limit)}


@router.get("/tasks/{task_id}")
async def get_update_task(task_id: str) -> Dict[str, Any]:
    """查询单个数据更新任务的实时状态"""
    task = data_task_service.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
    return task
