"""分析服务 - 核心分析流程管理"""
import asyncio
import threading
import time
import uuid
import json
from pathlib import Path
from datetime import datetime
from typing import Dict, List, Optional, Any, Callable

import pandas as pd
from loguru import logger

from core.settings import settings
from core.llm_config import llm_config
from models.analysis import (
    AnalysisRequest, AnalysisTask, AnalysisProgress,
    AnalysisStatus, AnalysisMode, CacheMeta
)
# 【三评 / 阶段1】记忆体系：写 episode + 三评字段映射
from models.memory import (
    Episode, EpisodeStatus, Direction, ConfidenceLevel,
    DIRECTION_TO_VIEW, VIEW_TO_DIRECTION, confidence_to_level,
)
from services.cache_service import cache_service
from services.commodity_service import commodity_service
from services.memory_service import memory_service
from services.memory_builder import MemoryContext, memory_builder
from agents.debate.orchestrator import DebateOrchestrator
from agents.react_agent import ReActAgent
from agents.tools.tool_specs import ALL_TOOLS
from agents.tools.memory_tools import MEMORY_TOOL_MAP, reset_run_context, set_run_context
from agents.tools.data_reader import read_module_data, MODULE_NAME_MAP, _resolve_path
from agents.tools.news_tool import search_news_data
from agents.prompts.system_prompts import (
    TRADER_PROMPT, RISK_MANAGER_PROMPT, EXECUTIVE_PROMPT,
)


def _pick_date_col(df: pd.DataFrame) -> Optional[str]:
    """按列名找出 CSV 中的日期列，而非默认第一列。

    历史原因：technical_analysis 部分品种 ohlc_data.csv 首列曾混入 symbol/date，
    必须按“时间/日期/date”等列名识别真正的日期列。
    """
    if df is None or len(df.columns) == 0:
        return None
    for name in ("时间", "日期", "trade_date", "date"):
        if name in df.columns:
            return name
    for col in df.columns:
        low = str(col).lower()
        if "date" in low or "时间" in str(col) or "日期" in str(col):
            return col
    return df.columns[0]


def _normalize_date_value(value: Any) -> str:
    s = str(value).strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


def _resolve_model(task: "AnalysisTask") -> str:
    """模型优先级：任务显式指定 > LLM 运行时配置（前端页面） > 兜底 qwen-plus。

    任务里 ai_model 为空表示“跟随全局配置”，这样前端「LLM 配置」页面改模型后
    无需重启、也无需改分析表单即可生效。
    """
    return llm_config.resolve_model(task.config.get("ai_model"))


class AnalysisManager:
    """分析管理器 - 管理分析队列和执行"""

    def __init__(self):
        self.current_task: Optional[AnalysisTask] = None
        self.progress: Optional[AnalysisProgress] = None
        self.results: Dict[str, Any] = {}
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._task_queue: List[AnalysisTask] = []
        # 任务完成监听（供定时自动分析在结束后自动生成 Word/发送邮件）
        self._completion_hooks: List[Callable[[AnalysisTask], None]] = []

    def register_completion_hook(self, hook: Callable[[AnalysisTask], None]) -> Callable[[AnalysisTask], None]:
        """注册任务完成回调，返回原 hook 便于注销。"""
        if hook not in self._completion_hooks:
            self._completion_hooks.append(hook)
        return hook

    def unregister_completion_hook(self, hook: Callable[[AnalysisTask], None]):
        """注销任务完成回调。"""
        if hook in self._completion_hooks:
            self._completion_hooks.remove(hook)

    def submit_task(self, request: AnalysisRequest, task_type: str = "manual") -> AnalysisTask:
        """提交分析任务"""
        task = AnalysisTask(
            task_id=str(uuid.uuid4())[:8],
            commodities=request.commodities,
            analysis_date=request.analysis_date,
            modules=[m.value for m in request.modules],
            analysis_mode=request.analysis_mode.value,
            config={
                "ai_model": request.ai_model,
                "use_realtime": request.use_realtime,
                "debate_rounds": request.debate_rounds,
                "force_refresh": request.force_refresh,
                # 【阶段3】记忆开关，前端可关，便于 A/B 评测
                "use_memory": request.use_memory,
            },
            task_type=task_type,
        )

        with self._lock:
            if self.current_task and self.current_task.status == "running":
                # 加入队列
                task.status = "queued"
                self._task_queue.append(task)
                logger.info(f"任务 {task.task_id} 加入队列 (队列长度: {len(self._task_queue)})")
            else:
                self._start_task(task)

        return task

    def _start_task(self, task: AnalysisTask):
        """启动分析任务"""
        self.current_task = task
        task.status = "running"
        self.progress = AnalysisProgress(
            task_id=task.task_id,
            total_commodities=len(task.commodities),
            completed_commodities=0,
        )
        self.results = {}

        # 启动后台线程
        self._thread = threading.Thread(
            target=self._run_analysis,
            args=(task,),
            daemon=True,
        )
        self._thread.start()
        logger.info(f"分析任务 {task.task_id} 已启动: {task.commodities}")

    def _run_analysis(self, task: AnalysisTask):
        """在后台线程中执行分析"""
        try:
            for i, commodity in enumerate(task.commodities):
                if self.progress:
                    self.progress.current_commodity = commodity

                logger.info(f"开始分析 {commodity} ({i+1}/{len(task.commodities)})")

                # 检查缓存
                if not task.config.get("force_refresh", False):
                    cached = cache_service.load_cache(commodity, task.analysis_date)
                    if cached:
                        self.results[commodity] = cached
                        if self.progress:
                            self.progress.completed_commodities = i + 1
                        logger.info(f"使用缓存结果: {commodity}")
                        continue

                # 执行分析（这里调用实际的分析模块）
                result = self._analyze_commodity(commodity, task)
                self.results[commodity] = result

                # 保存缓存
                cache_service.save_cache(commodity, task.analysis_date, result)

                if self.progress:
                    self.progress.completed_commodities = i + 1

            task.status = "completed"
            if self.progress:
                self.progress.status = "completed"

            logger.info(f"分析任务 {task.task_id} 完成")

        except Exception as e:
            logger.error(f"分析任务 {task.task_id} 失败: {e}")
            task.status = "failed"
            if self.progress:
                self.progress.status = "failed"
                self.progress.errors.append(str(e))
        finally:
            # 通知任务完成监听（必须在此处、且在取出下一个任务之前触发，
            # 否则队列中后续任务启动时会覆盖 self.results，导致快照丢失）
            for hook in list(self._completion_hooks):
                try:
                    hook(task)
                except Exception as e:
                    logger.error(f"任务完成回调执行失败: {e}")
            # 处理队列中的下一个任务
            with self._lock:
                if self._task_queue:
                    next_task = self._task_queue.pop(0)
                    self._start_task(next_task)

    def _analyze_commodity(self, commodity: str, task: AnalysisTask) -> Dict[str, Any]:
        """分析单个品种 - 调用实际分析模块"""
        result = {
            "commodity": commodity,
            "analysis_date": task.analysis_date,
            "modules": {},
            "executive_decision": {},
            "status": "completed",
            "timestamp": datetime.now().isoformat(),
        }

        # 按模块执行分析
        for module_name in task.modules:
            if self.progress:
                self.progress.current_module = module_name
            try:
                module_result = self._run_module_analysis(commodity, module_name, task)
                result["modules"][module_name] = module_result
            except Exception as e:
                logger.error(f"模块 {module_name} 分析失败: {e}")
                result["modules"][module_name] = {
                    "status": "failed",
                    "error": str(e),
                }

        # 【阶段3】构建记忆上下文（use_memory=False 时整段跳过，便于 A/B 评测）
        mem_ctx: Optional["MemoryContext"] = self._build_memory_context(commodity, task)
        if mem_ctx is not None:
            result["memory_context"] = {
                "has_prior": mem_ctx.has_prior,
                "token_count": mem_ctx.token_count,
                "injected_episode_ids": mem_ctx.injected_episode_ids,
                "injected_semantic_ids": mem_ctx.injected_semantic_ids,
            }
        mem_text = mem_ctx.to_prompt() if mem_ctx else ""

        # 完整流程模式：执行辩论、交易员、风控、决策
        try:
            if task.analysis_mode == "complete_flow":
                result["debate"] = self._run_debate(commodity, result["modules"], task, mem_text)
                result["trader"] = self._run_trader(
                    commodity, result["modules"], result["debate"], task, mem_text
                )
                result["risk_management"] = self._run_risk_management(
                    commodity, result["trader"], task, mem_text
                )
                result["executive_decision"] = self._run_executive_decision(
                    commodity, result["trader"], result["risk_management"], task, mem_text
                )

            # 【三评 / 阶段1】分析完成后同步写入一条 episode（含三评字段映射）
            # - analyst_only 模式不写 episode（无 final_decision/directional_confidence 可落库）
            # - 解析失败写 status=parse_failed，不入 STM 注入、不入校准分母
            try:
                self._write_episode(commodity, task, result, mem_ctx)
            except Exception as e:
                # 记忆写入失败不阻塞主流程
                logger.error(f"[memory] 写 episode 失败 {commodity}: {e}")
        finally:
            # record_insight 的 run 限次上下文必须清理，避免线程复用时串味
            reset_run_context()

        return result

    def _build_memory_context(
        self, commodity: str, task: AnalysisTask
    ) -> Optional["MemoryContext"]:
        """【阶段3】构建记忆上下文；use_memory=False 或构建失败返回 None。

        记忆读取与 cache 是否命中无关：缓存命中时直接复用旧结果、不重跑分析，
        episode 写入也只发生在真正跑分析时（见 plan 四.阶段1）。
        """
        if not task.config.get("use_memory", True):
            return None

        run_id = f"{task.task_id}_{commodity}"
        # 绑定 run 上下文，供 record_insight 做单次 run 限次（【三评 E】）
        set_run_context(run_id)
        try:
            ctx = memory_builder.build_context(
                symbol=commodity,
                analysis_date=task.analysis_date,
                run_id=run_id,
            )
            logger.info(
                f"[memory] {commodity} 记忆上下文 has_prior={ctx.has_prior} "
                f"token≈{ctx.token_count} eps={len(ctx.injected_episode_ids)}"
            )
            return ctx
        except Exception as e:
            logger.warning(f"[memory] {commodity} 记忆上下文构建失败，本次不注入: {e}")
            return None

    def _write_episode(
        self,
        commodity: str,
        task: AnalysisTask,
        result: Dict[str, Any],
        memory_ctx: Optional["MemoryContext"] = None,
    ) -> None:
        """【三评 / 阶段1】把本次分析结论落库为一条 episode。

        字段映射（中英文翻译 + 数值翻译成中文，见 memory-system-plan.md 三.1）：
        - direction（判据） ← executive_decision["final_decision"]（long/short/neutral）
        - direction_view（展示） ← executive_decision["directional_view"]（看多/看空/中性）
        - confidence（判据） ← executive_decision["directional_confidence"]（0.0~1.0）
        - confidence_level（展示） ← executive_decision["confidence_level"]（高/中/低）

        parse_failed 判据：executive_decision 缺 final_decision 或 directional_confidence，
        或 ReActAgent 返回 {"raw": ...} 兜底。
        """
        # 阶段1：analyst_only 模式不写 episode
        if task.analysis_mode != AnalysisMode.COMPLETE_FLOW.value:
            return

        exec_decision = result.get("executive_decision") or {}
        run_id = f"{task.task_id}_{commodity}"
        injected_tokens = memory_ctx.token_count if memory_ctx else 0
        # 【二评 + 三评】has_prior / memory_refs 由服务端补齐，不由 agent 自填
        self._attach_memory_fields(exec_decision, memory_ctx)

        # 取判据字段；缺失或 {"raw": ...} 兜底 → parse_failed
        final_decision = exec_decision.get("final_decision")
        directional_confidence = exec_decision.get("directional_confidence")

        # ReActAgent._safe_json_parse 兜底返回 {"raw": text}；缺判据字段视为 parse_failed
        is_parse_failed = (
            "raw" in exec_decision
            or final_decision is None
            or directional_confidence is None
        )

        if is_parse_failed:
            episode = Episode(
                symbol=commodity,
                analysis_date=task.analysis_date,
                run_id=run_id,
                direction="",
                direction_view="",
                confidence=0.0,
                confidence_level="",
                summary=str(exec_decision.get("raw", ""))[:500],
                decision=exec_decision,
                horizon=10,
                status=EpisodeStatus.PARSE_FAILED.value,
                is_canonical=True,
                injected_tokens=injected_tokens,
            )
            memory_service.write_episode(episode)
            logger.warning(
                f"[memory] {commodity} executive_decision 缺判据字段，"
                f"写 status=parse_failed（不入校准分母）"
            )
            return

        # 正常写入：英文方向归一化 + 中文展示对齐
        try:
            direction_enum = Direction(final_decision)
        except ValueError:
            # agent 偶发输出"long "或"LONG"等大小写/空白异常
            cleaned = str(final_decision).strip().lower()
            direction_enum = Direction(cleaned) if cleaned in (
                Direction.LONG.value, Direction.SHORT.value, Direction.NEUTRAL.value
            ) else Direction.NEUTRAL

        direction_view = exec_decision.get("directional_view") or DIRECTION_TO_VIEW[direction_enum]
        confidence = float(directional_confidence)
        confidence_level = exec_decision.get("confidence_level") or confidence_to_level(confidence).value

        # contract：审计字段，取自 commodity_service；缺失为 None
        try:
            contract = commodity_service.get_dominant_contract(
                commodity, as_of_date=task.analysis_date
            ) or None
        except Exception:
            contract = None

        episode = Episode(
            symbol=commodity,
            analysis_date=task.analysis_date,
            run_id=run_id,
            direction=direction_enum.value,
            direction_view=direction_view,
            confidence=confidence,
            confidence_level=confidence_level,
            contract=contract,
            summary=str(exec_decision.get("reasoning", ""))[:500],
            key_evidence=[],
            decision=exec_decision,
            horizon=10,
            status=EpisodeStatus.PENDING.value,
            is_canonical=True,
            injected_tokens=injected_tokens,
        )
        episode_id = memory_service.write_episode(episode)
        logger.info(
            f"[memory] {commodity} {task.analysis_date} episode 写入 id={episode_id} "
            f"dir={direction_enum.value} conf={confidence:.2f}"
        )

    @staticmethod
    def _attach_memory_fields(
        decision: Dict[str, Any], memory_ctx: Optional["MemoryContext"]
    ) -> None:
        """【二评 + 三评】has_prior / memory_refs 由服务端补齐，不由 agent 自填。

        - has_prior 是 ContextBuilder 已知的事实，让 agent 回写等于多开一个幻觉面；
        - memory_refs 只允许引用本次 prompt 实际注入过的 id，无效 id 丢弃且不报错；
        - use_memory=False（memory_ctx=None）时清掉这几个字段，保证 A/B 两侧输出口径一致。
        """
        if memory_ctx is None:
            for key in ("has_prior", "change_vs_last", "change_reason", "memory_refs"):
                decision.pop(key, None)
            return

        decision["has_prior"] = bool(memory_ctx.has_prior)
        if not memory_ctx.has_prior:
            # 首日场景强制 first_run，避免 agent 为不存在的"上次结论"编造变化理由
            decision["change_vs_last"] = "first_run"
        elif not decision.get("change_vs_last"):
            decision["change_vs_last"] = "unchanged"

        allowed = set(memory_ctx.injected_episode_ids) | set(memory_ctx.injected_semantic_ids)
        refs = decision.get("memory_refs")
        kept: List[int] = []
        if isinstance(refs, list):
            for ref in refs:
                try:
                    ref_id = int(ref)
                except (TypeError, ValueError):
                    continue
                if ref_id in allowed:
                    kept.append(ref_id)
            if len(refs) != len(kept):
                logger.info(
                    f"[memory] memory_refs 过滤 {len(refs)} → {len(kept)} "
                    f"（只允许引用本次注入过的 id）"
                )
        decision["memory_refs"] = kept

    def _run_module_analysis(self, commodity: str, module_name: str, task: AnalysisTask) -> Dict[str, Any]:
        """运行单个模块分析 - 只读 CSV 元信息（不调 LLM）。

        真正的 LLM 推理统一放到辩论阶段做，避免重复调用。
        本阶段只确认数据可用性 + 行数 + 最新日期。
        """
        logger.info(f"运行模块分析: {commodity}/{module_name}")

        # news 模块无本地 CSV，单独标记
        if module_name == "news":
            return {
                "module_name": module_name,
                "status": "skipped",
                "reason": "news 模块在辩论阶段通过 search_news_data 工具动态查询",
            }

        # 归一模块名并查路径
        real_module = MODULE_NAME_MAP.get(module_name, module_name)
        path = _resolve_path(real_module, commodity)
        if path is None:
            return {
                "module_name": module_name,
                "status": "skipped",
                "reason": f"未知模块: {module_name}",
            }
        if not path.exists():
            return {
                "module_name": module_name,
                "status": "no_data",
                "error": f"无 CSV: {path}",
            }

        try:
            df = pd.read_csv(path)
            latest_date = ""
            if not df.empty and len(df.columns) > 0:
                date_col = _pick_date_col(df)
                if date_col is not None:
                    latest_date = _normalize_date_value(df.iloc[-1].get(date_col, ""))
            return {
                "module_name": module_name,
                "status": "completed",
                "rows": len(df),
                "latest_date": latest_date,
                "data_path": str(path),
            }
        except Exception as e:
            logger.error(f"模块 {module_name} 读 CSV 失败: {e}")
            return {
                "module_name": module_name,
                "status": "failed",
                "error": str(e),
            }

    def _make_agent(self, role_name: str, prompt: str, model: str) -> ReActAgent:
        """构造单 agent ReAct（trader/risk/executive 共用）。"""
        return ReActAgent(
            role_name=role_name,
            system_prompt=prompt,
            tools=ALL_TOOLS,
            tool_map={
                "read_module_data": read_module_data,
                "search_news_data": search_news_data,
                # 【阶段3】记忆工具：search_memory / get_related_symbols / record_insight
                **MEMORY_TOOL_MAP,
            },
            model=model,
        )

    @staticmethod
    def _with_memory(user_msg: str, memory_context: str) -> str:
        """把记忆段放在 user_msg 最前面（【二评】固定前缀，每轮都带）。"""
        if not memory_context:
            return user_msg
        return f"{memory_context}\n\n{user_msg}"

    def _run_debate(
        self, commodity: str, modules: Dict, task: AnalysisTask, memory_context: str = ""
    ) -> Dict[str, Any]:
        """运行多空辩论 - 调用 DebateOrchestrator"""
        max_rounds = task.config.get("debate_rounds", 3)
        model = _resolve_model(task)
        orch = DebateOrchestrator(
            model=model,
            max_rounds=max_rounds,
            symbol=commodity,
            modules=list(modules.keys()) if isinstance(modules, dict) else list(modules),
            # 【二评】记忆段每轮都带；check_consensus（Macro 裁判）不注入，保持裁判独立性
            memory_context=memory_context,
        )
        try:
            return orch.run()
        except Exception as e:
            logger.error(f"辩论编排失败: {e}")
            return {
                "rounds": max_rounds,
                "actual_rounds": 0,
                "terminated_reason": "failed",
                "error": str(e),
                "history": [],
                "winner": "split",
            }

    def _run_trader(
        self,
        commodity: str,
        modules: Dict,
        debate: Dict,
        task: AnalysisTask,
        memory_context: str = "",
    ) -> Dict[str, Any]:
        """运行交易员分析 - 单 agent ReAct"""
        model = _resolve_model(task)
        agent = self._make_agent("Trader", TRADER_PROMPT, model)
        # 给 trader 看辩论摘要（避免 prompt 过长）
        debate_summary = {
            "winner": debate.get("winner"),
            "terminated_reason": debate.get("terminated_reason"),
            "bull_final": debate.get("bull_final", {}),
            "bear_final": debate.get("bear_final", {}),
        }
        user_msg = (
            f"品种: {commodity}\n"
            f"=== 辩论结论 ===\n{json.dumps(debate_summary, ensure_ascii=False)}\n"
            f"=== 请基于辩论结论和 technical_analysis 数据，给出交易方案 ==="
        )
        result = agent.run(self._with_memory(user_msg, memory_context))
        parsed = result.get("parsed", {})
        parsed["trace"] = result.get("trace", [])
        return parsed

    def _run_risk_management(
        self,
        commodity: str,
        trader_result: Dict,
        task: AnalysisTask,
        memory_context: str = "",
    ) -> Dict[str, Any]:
        """运行风控管理 - 单 agent ReAct"""
        model = _resolve_model(task)
        agent = self._make_agent("RiskManager", RISK_MANAGER_PROMPT, model)
        user_msg = (
            f"品种: {commodity}\n"
            f"=== 交易员方案 ===\n{json.dumps(trader_result, ensure_ascii=False)}\n"
            f"=== 请审核风险并给风控意见，可复查 technical_analysis 的 ATR/波动率 ==="
        )
        result = agent.run(self._with_memory(user_msg, memory_context))
        parsed = result.get("parsed", {})
        parsed["trace"] = result.get("trace", [])
        return parsed

    def _run_executive_decision(
        self,
        commodity: str,
        trader: Dict,
        risk: Dict,
        task: AnalysisTask,
        memory_context: str = "",
    ) -> Dict[str, Any]:
        """运行CIO最终决策 - 单 agent ReAct（不调工具，纯推理）"""
        model = _resolve_model(task)
        # CIO 不需要工具，纯推理
        agent = ReActAgent(
            role_name="Executive",
            system_prompt=EXECUTIVE_PROMPT,
            tools=None,
            tool_map={},
            model=model,
            max_iterations=2,  # CIO 只需一轮综合拍板
        )
        user_msg = (
            f"品种: {commodity}\n"
            f"=== 交易员方案 ===\n{json.dumps(trader, ensure_ascii=False)}\n\n"
            f"=== 风控意见 ===\n{json.dumps(risk, ensure_ascii=False)}\n"
            f"=== 请综合给出最终决策 ==="
        )
        result = agent.run(self._with_memory(user_msg, memory_context))
        parsed = result.get("parsed", {})
        parsed["trace"] = result.get("trace", [])
        return parsed

    def get_status(self) -> Dict[str, Any]:
        """获取当前分析状态"""
        with self._lock:
            if not self.current_task:
                return {
                    "has_active_task": False,
                    "queue_length": len(self._task_queue),
                }

            return {
                "has_active_task": True,
                "task_id": self.current_task.task_id,
                "status": self.current_task.status,
                "commodities": self.current_task.commodities,
                "progress": self.progress.model_dump() if self.progress else None,
                "results": self.results,
                "queue_length": len(self._task_queue),
            }

    def is_running(self) -> bool:
        """是否有分析正在运行"""
        return (
            self.current_task is not None
            and self.current_task.status == "running"
            and self._thread is not None
            and self._thread.is_alive()
        )


# 全局单例
analysis_manager = AnalysisManager()
