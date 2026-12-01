"""
Pipeline 业务服务（重构版）
业务逻辑层 - 使用 StageHandler 策略模式协调 Pipeline 各阶段

【优化】引入阶段处理器（Stage Handler）策略：
- PipelineService 只负责调度
- 各阶段逻辑分散到独立的 Handler 类中
- 新增阶段只需添加 Handler，无需修改 PipelineService
"""

import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List

from fastapi import BackgroundTasks
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel import select
from sqlalchemy import update
from app.core.timezone import now

from app.core.logging import info, warning, op_logger, error
from app.core.config import settings
from app.core.sse_log_buffer import push_log, remove_buffer
from app.core.database import async_session_factory
from app.models.pipeline import (
    Pipeline, PipelineRead, PipelineStatus,
    PipelineStage, StageName, StageStatus, PipelineStageRead
)
from app.repositories import PipelineRepository

logger = logging.getLogger(__name__)
from app.service.workflow import WorkflowService
from app.service.stage_handlers import (
    StageContext, StageHandlerRegistry,
    RequirementHandler, DesignHandler, CodingHandler,
    TestingHandler, CodeReviewHandler, DeliveryHandler
)
from app.service.sandbox_manager import sandbox_manager
from app.service.sandbox_workspace import GENERATED_TESTS, workspace_path

class PipelineService:
    """
    Pipeline 业务服务（重构版）
    
    职责：
    1. Pipeline 的创建和管理
    2. 协调阶段执行 - 委托给 StageHandler
    3. 管理审批流程 - 使用 StageHandler 触发下一阶段
    
    【优化】阶段逻辑已拆分到独立的 Handler 类
    """

    # 【Task Registry】用于跟踪和管理正在运行的 Pipeline 后台任务
    _running_tasks: Dict[int, asyncio.Task] = {}

    @classmethod
    def _register_task(cls, pipeline_id: int, task: asyncio.Task) -> None:
        """注册正在运行的任务"""
        cls._running_tasks[pipeline_id] = task

        def forget(completed):
            if cls._running_tasks.get(pipeline_id) is completed:
                cls._running_tasks.pop(pipeline_id, None)

        task.add_done_callback(forget)

    @classmethod
    def _cancel_task(cls, pipeline_id: int) -> bool:
        """取消正在运行的任务，返回是否成功取消"""
        if pipeline_id in cls._running_tasks:
            task = cls._running_tasks[pipeline_id]
            if not task.done():
                task.cancel()
                info(f"Pipeline {pipeline_id} 的后台任务已取消", pipeline_id=pipeline_id)
                return True
            # 从注册表中移除
            del cls._running_tasks[pipeline_id]
        return False

    def __init__(self):
        """初始化并注册所有阶段处理器"""
        self._registry = StageHandlerRegistry()
        self._register_handlers()
    
    def _register_handlers(self) -> None:
        """注册所有阶段处理器"""
        self._registry.register(RequirementHandler())
        self._registry.register(DesignHandler())
        self._registry.register(CodingHandler())
        self._registry.register(TestingHandler())
        self._registry.register(CodeReviewHandler())
        self._registry.register(DeliveryHandler())
    
    @classmethod
    async def create_pipeline_record(
        cls,
        requirement: str,
        element_context: Optional[Dict[str, Any]],
        session: AsyncSession
    ) -> PipelineRead:
        """创建 Pipeline 记录（仅创建，不触发分析）"""
        # 1. 创建 Pipeline
        pipeline = Pipeline(
            description=requirement,
            status=PipelineStatus.RUNNING,
            current_stage=StageName.REQUIREMENT
        )
        session.add(pipeline)
        await session.flush()

        info("Pipeline 记录创建成功", pipeline_id=pipeline.id, status="RUNNING")

        # 2. 创建 REQUIREMENT 阶段
        stage = PipelineStage(
            pipeline_id=pipeline.id,
            name=StageName.REQUIREMENT,
            status=StageStatus.PENDING,
            input_data={"requirement": requirement, "element_context": element_context}
        )
        session.add(stage)
        await session.flush()

        info("Pipeline 阶段创建成功", pipeline_id=pipeline.id, stage="REQUIREMENT")
        op_logger.log_pipeline_create(
            pipeline_id=pipeline.id,
            description=requirement,
            has_context=element_context is not None
        )

        # 3. 重新查询以获取完整数据
        statement = select(Pipeline).where(Pipeline.id == pipeline.id).options(
            selectinload(Pipeline.stages)
        )
        result = await session.execute(statement)
        pipeline_with_stages = result.scalar_one()

        return cls._build_pipeline_read(pipeline_with_stages)

    @classmethod
    async def run_architect_task(
        cls,
        pipeline_id: int,
        requirement: str,
        element_context: Optional[Dict[str, Any]],
        session: AsyncSession
    ) -> None:
        """后台任务：运行 ArchitectAgent 分析"""
        service = cls()
        handler = service._registry.get(StageName.REQUIREMENT)
        
        if not handler:
            raise ValueError("RequirementHandler not registered")
        
        context = StageContext(
            pipeline_id=pipeline_id,
            session=session,
            input_data={"requirement": requirement, "element_context": element_context}
        )
        
        await handler.run(context)
    

    
    @classmethod
    def _build_pipeline_read(cls, pipeline: Pipeline) -> PipelineRead:
        """将 Pipeline ORM 对象转换为 PipelineRead"""
        stages_read = [
            PipelineStageRead(
                id=stage.id,
                name=stage.name,
                status=stage.status,
                input_data=stage.input_data,
                output_data=stage.output_data,
                created_at=stage.created_at,
                completed_at=stage.completed_at,
                input_tokens=stage.input_tokens or 0,
                output_tokens=stage.output_tokens or 0,
                duration_ms=stage.duration_ms or 0,
                retry_count=stage.retry_count or 0,
                reasoning=stage.reasoning,
            )
            for stage in (pipeline.stages or [])
        ]
        
        return PipelineRead(
            id=pipeline.id,
            description=pipeline.description,
            status=pipeline.status,
            current_stage=pipeline.current_stage,
            created_at=pipeline.created_at,
            updated_at=pipeline.updated_at,
            stages=stages_read if stages_read else None
        )
    
    # ==================== 阶段触发方法（使用 StageHandler） ====================
    
    async def _trigger_stage(
        self,
        pipeline_id: int,
        stage_name: StageName,
        session: AsyncSession,
        input_data: Optional[Dict[str, Any]] = None,
        rejection_feedback: Optional[Dict[str, Any]] = None,
        error_context: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        通用阶段触发方法

        Args:
            pipeline_id: Pipeline ID
            stage_name: 阶段名称
            session: 数据库会话
            input_data: 输入数据（可选）
            rejection_feedback: 驳回反馈（可选）
            error_context: 错误上下文（可选，用于传递允许修改测试的授权等）

        Returns:
            Dict: 执行结果
        """
        handler = self._registry.get(stage_name)

        if not handler:
            return {
                "success": False,
                "error": f"No handler registered for stage: {stage_name.value}"
            }

        context = StageContext(
            pipeline_id=pipeline_id,
            session=session,
            input_data=input_data or {},
            rejection_feedback=rejection_feedback,
            error_context=error_context
        )

        result = await handler.run(context)

        # 构建返回结果，确保失败时包含 error 字段
        response = {
            "success": result.success,
            "status": result.status.value,
            "message": result.message,
            "output_data": result.output_data,
            "git_branch": result.git_branch,
            "commit_hash": result.commit_hash,
            "pr_url": result.pr_url
        }

        # 如果执行失败，添加 error 字段（用于 API 返回）
        if not result.success:
            response["error"] = result.message or f"Stage {stage_name.value} execution failed"

        return response
    
    @classmethod
    async def _trigger_coding_phase(
        cls,
        pipeline_id: int,
        session: Optional[AsyncSession] = None,
        error_context: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        触发 CODING 阶段（供后台任务调用）

        【重要】如果传入 session，会使用该 session；否则创建独立 session。
        并发执行时应该传入 None，让每个阶段使用独立的 session 避免冲突。
        """
        service = cls()

        if session is not None:
            # 使用传入的 session（单线程模式）
            return await service._trigger_stage(
                pipeline_id=pipeline_id,
                stage_name=StageName.CODING,
                session=session,
                error_context=error_context
            )
        else:
            # 【并发模式】创建独立 session
            async with async_session_factory() as new_session:
                return await service._trigger_stage(
                    pipeline_id=pipeline_id,
                    stage_name=StageName.CODING,
                    session=new_session,
                    error_context=error_context
                )

    @classmethod
    async def _trigger_testing_phase(
        cls, pipeline_id: int, session: Optional[AsyncSession] = None, error_context: Optional[str] = None,
    ) -> Dict[str, Any]:
        service = cls()
        if session is not None:
            return await service._trigger_stage(
                pipeline_id, StageName.UNIT_TESTING, session, error_context=error_context
            )
        async with async_session_factory() as session:
            return await service._trigger_stage(
                pipeline_id, StageName.UNIT_TESTING, session, error_context=error_context
            )

    @classmethod
    async def _trigger_delivery_phase(cls, pipeline_id: int, session: AsyncSession) -> Dict[str, Any]:
        """触发 DELIVERY 阶段"""
        service = cls()
        return await service._trigger_stage(
            pipeline_id=pipeline_id,
            stage_name=StageName.DELIVERY,
            session=session
        )
    
    # ==================== 审批方法 ====================

    @classmethod
    async def approve_pipeline(
        cls, pipeline_id: int, notes: Optional[str],
        feedback: Optional[str], session: AsyncSession,
        background_tasks=None
    ) -> Dict[str, Any]:
        """审批 Pipeline，允许进入下一阶段

        Args:
            pipeline_id: Pipeline ID
            notes: 审批备注
            feedback: 反馈建议
            session: 数据库 session
            background_tasks: FastAPI BackgroundTasks，用于异步执行耗时任务
        """
        pipeline = await WorkflowService.get_pipeline_with_stages(pipeline_id, session)

        if not pipeline:
            return {"success": False, "error": f"Pipeline {pipeline_id} not found"}

        can_approve, error_msg = await WorkflowService.validate_can_approve(pipeline)
        if not can_approve:
            return {"success": False, "error": error_msg}

        current_stage = pipeline.current_stage
        if current_stage == StageName.CODE_REVIEW:
            return await cls.approve_code_review(pipeline_id, True, True, feedback or notes or "", session)
        service = cls()

        # 获取当前阶段的 Handler
        handler = service._registry.get(current_stage)
        if not handler:
            return {"success": False, "error": f"No handler registered for stage: {current_stage.value}"}

        # 执行阶段流转
        success, next_stage, error_msg = await WorkflowService.transition_to_next_stage(pipeline, session)
        if not success:
            return {"success": False, "error": error_msg}

        # 提交事务，确保阶段状态已更新
        await session.commit()

        # 创建 StageContext
        context = StageContext(
            pipeline_id=pipeline_id,
            session=session,
            input_data={}
        )

        # 调用 Handler 的 on_approved 方法
        result = await handler.on_approved(context, notes, feedback)

        # 处理 DESIGN 阶段的特殊情况（需要后台任务执行 CODING）
        if current_stage == StageName.DESIGN and background_tasks:
            if result.output_data.get("requires_background_task"):
                # 【Task Registry】注册后台任务以便后续取消
                task = asyncio.create_task(cls._run_coding_task_background(pipeline_id))
                cls._register_task(pipeline_id, task)

                return {
                    "success": True,
                    "data": {
                        "pipeline_id": pipeline_id,
                        "previous_stage": StageName.DESIGN.value,
                        "next_stage": StageName.CODING.value,
                        "status": PipelineStatus.RUNNING.value,
                        "message": result.message,
                        "async": True
                    }
                }

        # 统一组装响应
        return {
            "success": result.success,
            "data": {
                "pipeline_id": pipeline_id,
                "previous_stage": current_stage.value,
                "next_stage": result.output_data.get("next_stage", next_stage.value if next_stage else None),
                "status": result.status.value,
                "message": result.message,
                **({"git_branch": result.git_branch} if result.git_branch else {}),
                **({"commit_hash": result.commit_hash} if result.commit_hash else {}),
                **({"pr_url": result.pr_url} if result.pr_url else {}),
                **({"test_generated": result.output_data.get("test_generated")} if "test_generated" in result.output_data else {}),
                **({"test_run_success": result.output_data.get("test_run_success")} if "test_run_success" in result.output_data else {})
            }
        }
    
    @classmethod
    async def reject_pipeline(
        cls, pipeline_id: int, reason: str,
        suggested_changes: Optional[str], session: AsyncSession
    ) -> Dict[str, Any]:
        """驳回 Pipeline，退回当前阶段重新执行"""
        pipeline = await WorkflowService.get_pipeline_with_stages(pipeline_id, session)

        if not pipeline:
            return {"success": False, "error": f"Pipeline {pipeline_id} not found"}

        can_reject, error_msg = await WorkflowService.validate_can_reject(pipeline)
        if not can_reject:
            return {"success": False, "error": error_msg}

        current_stage = pipeline.current_stage
        if current_stage == StageName.CODE_REVIEW:
            feedback = "\n".join(value for value in (reason, suggested_changes) if value)
            return await cls.approve_code_review(pipeline_id, False, False, feedback, session)
        service = cls()

        # 获取当前阶段的 Handler
        handler = service._registry.get(current_stage)
        if not handler:
            return {"success": False, "error": f"No handler registered for stage: {current_stage.value}"}

        rejection_feedback = {"reason": reason, "suggested_changes": suggested_changes}

        # 【新流程】CODING 阶段被驳回时，打回 DESIGN 阶段重试
        target_stage = current_stage
        if current_stage == StageName.CODING:
            target_stage = StageName.DESIGN
            await push_log(
                pipeline_id,
                "info",
                f"代码被驳回，打回 DESIGN 阶段重新设计",
                stage="DESIGN"
            )

        # 标记目标阶段需要重新执行
        await WorkflowService.mark_stage_for_rerun(
            pipeline_id=pipeline_id, stage_name=target_stage,
            rejection_feedback=rejection_feedback, session=session
        )

        # 【关键】如果是 CODING 被驳回，需要将 Pipeline 当前阶段设为 DESIGN
        if current_stage == StageName.CODING:
            pipeline.current_stage = StageName.DESIGN

        await WorkflowService.set_pipeline_running(pipeline, session)
        await session.commit()

        # 创建 StageContext
        context = StageContext(
            pipeline_id=pipeline_id,
            session=session,
            input_data={}
        )

        # 调用 Handler 的 on_rejected 方法（使用目标阶段的 handler）
        target_handler = service._registry.get(target_stage)
        if target_handler:
            result = await target_handler.on_rejected(context, reason, suggested_changes)
        else:
            # 如果没有找到 handler，使用当前 handler
            result = await handler.on_rejected(context, reason, suggested_changes)

        # 统一组装响应
        response_data = {
            "pipeline_id": pipeline_id,
            "status": result.status.value,
            "message": result.message,
            "feedback": rejection_feedback
        }

        # 添加可选字段
        if "current_stage" in result.output_data:
            response_data["current_stage"] = result.output_data["current_stage"]
        elif "previous_stage" in result.output_data:
            response_data["current_stage"] = result.output_data["previous_stage"]
        else:
            response_data["current_stage"] = current_stage.value if current_stage else None

        if "test_generated" in result.output_data:
            response_data["test_generated"] = result.output_data["test_generated"]
        if "test_run_success" in result.output_data:
            response_data["test_run_success"] = result.output_data["test_run_success"]

        return {
            "success": result.success,
            "data": response_data
        }

    @classmethod
    async def approve_code_review(
        cls,
        pipeline_id: int,
        approve_coding: bool,
        approve_testing: bool,
        feedback: str,
        session: AsyncSession,
        background_tasks: Optional[Any] = None
    ) -> Dict[str, Any]:
        """
        【新流程】审批 CODE_REVIEW 阶段，支持分别审批 CODER 和 TESTER

        Args:
            pipeline_id: Pipeline ID
            approve_coding: 是否接受 CODING 生成的代码
            approve_testing: 是否接受 TESTER 生成的测试
            feedback: 审批意见
            session: 数据库会话
            background_tasks: 后台任务

        Returns:
            Dict: 审批结果
        """
        pipeline = await WorkflowService.get_pipeline_with_stages(pipeline_id, session)
        if not pipeline:
            return {"success": False, "error": f"Pipeline {pipeline_id} not found"}

        if pipeline.status != PipelineStatus.PAUSED:
            return {"success": False, "error": "Pipeline is not in paused state"}

        if pipeline.current_stage != StageName.CODE_REVIEW:
            return {"success": False, "error": f"Current stage is {pipeline.current_stage.value}, not CODE_REVIEW"}

        if approve_coding and approve_testing:
            testing = next((stage for stage in pipeline.stages if stage.name == StageName.UNIT_TESTING), None)
            result = (testing.output_data or {}).get("testing_result", {}) if testing else {}
            if not result.get("test_run_success") or not result.get("change_manifest"):
                return {"success": False, "error": "Quality gates must pass before delivery"}

        if not await cls._claim_code_review(pipeline, session):
            return {"success": False, "error": "Code review has already changed"}

        if approve_coding and approve_testing:
            result = await cls._trigger_delivery_phase(pipeline_id, session)
            return {
                **result,
                "data": {
                    "pipeline_id": pipeline_id, "action": "proceed_to_delivery",
                    "status": result["status"], "message": result["message"],
                    **result["output_data"],
                },
            }

        action = "retry_testing" if approve_coding else "retry_coding" if approve_testing else "retry_both"
        task = asyncio.create_task(cls._run_coding_task_background(
            pipeline_id, redo_coding=not approve_coding, redo_testing=not approve_testing,
            feedback=feedback, reset=True,
        ))
        cls._register_task(pipeline_id, task)
        return {
            "success": True,
            "data": {"pipeline_id": pipeline_id, "action": action, "status": PipelineStatus.RUNNING.value,
                     "message": "重新生成后将重新执行质量门禁", "async": True},
        }

    @staticmethod
    async def _claim_code_review(pipeline: Pipeline, session: AsyncSession) -> bool:
        """Claim the reviewed version before writes or delivery."""
        statement = (
            update(Pipeline)
            .where(Pipeline.id == pipeline.id, Pipeline.status == PipelineStatus.PAUSED,
                   Pipeline.current_stage == StageName.CODE_REVIEW, Pipeline.updated_at == pipeline.updated_at)
            .values(status=PipelineStatus.RUNNING, updated_at=now())
            .execution_options(synchronize_session=False)
        )
        claim = await session.execute(statement)
        if claim.rowcount != 1:
            await session.rollback()
            return False
        await session.refresh(pipeline)
        await session.commit()
        return True

    # ==================== 后台任务方法 ====================

    @classmethod
    async def trigger_coding_phase(
        cls,
        pipeline_id: int,
        session: AsyncSession,
        error_context: Optional[str] = None
    ) -> Dict[str, Any]:
        """公开方法：触发 CODING 阶段（供后台任务调用）"""
        return await cls._trigger_coding_phase(pipeline_id, session, error_context)

    @classmethod
    async def mark_pipeline_failed(cls, pipeline_id: int, error: str, session: AsyncSession) -> None:
        """标记 Pipeline 为失败状态"""
        pipeline = await WorkflowService.get_pipeline_with_stages(pipeline_id, session)
        if pipeline:
            await WorkflowService.set_pipeline_failed(pipeline, session)
            # 记录错误信息到当前阶段
            if pipeline.current_stage:
                statement = select(PipelineStage).where(
                    PipelineStage.pipeline_id == pipeline_id,
                    PipelineStage.name == pipeline.current_stage
                )
                result = await session.execute(statement)
                stage = result.scalar_one_or_none()
                if stage:
                    # 救命补丁：绝对不要覆盖原来的代码数据！把之前的代码原封不动继承过来
                    current_data = dict(stage.output_data) if stage.output_data else {}
                    current_data["error"] = error
                    stage.output_data = current_data

                    # 强制告诉 SQLAlchemy 字典被修改了，必须落库保存！
                    flag_modified(stage, "output_data")
            
            # 【关键修复】Pipeline 失败时停止 Sandbox，避免资源泄漏
            # 使用 fast=True 立即终止容器，避免后台任务继续执行
            try:
                await sandbox_manager.stop(pipeline_id, fast=True)
                info("Pipeline 失败，Sandbox 已停止", pipeline_id=pipeline_id)
            except Exception as e:
                info(f"停止 Sandbox 时出错（非关键）: {str(e)}", pipeline_id=pipeline_id)

    @classmethod
    async def retry_pipeline(
        cls,
        pipeline_id: int,
        session: AsyncSession,
        background_tasks: Optional[Any] = None
    ) -> Dict[str, Any]:
        """
        重试失败的 Pipeline

        流程：
        1. 检查 Pipeline 状态是否为 failed
        2. 重置 Pipeline 状态为 running
        3. 重置当前失败阶段为 pending
        4. 重新启动 Sandbox（如果已停止）
        5. 后台异步重新执行当前阶段
        """
        pipeline = await WorkflowService.get_pipeline_with_stages(pipeline_id, session)

        if not pipeline:
            return {"success": False, "error": f"Pipeline {pipeline_id} not found"}

        # 检查状态
        if pipeline.status.value != "failed":
            return {
                "success": False,
                "error": f"只能重试失败的 Pipeline，当前状态: {pipeline.status.value}"
            }

        current_stage = pipeline.current_stage
        if not current_stage:
            return {"success": False, "error": "Pipeline 没有当前阶段，无法重试"}

        await push_log(
            pipeline_id,
            "info",
            f"🔄 正在重试 Pipeline，从 {current_stage.value} 阶段重新开始...",
            stage=current_stage.value
        )

        # 1. 重置当前阶段状态为 pending
        statement = select(PipelineStage).where(
            PipelineStage.pipeline_id == pipeline_id,
            PipelineStage.name == current_stage
        )
        result = await session.execute(statement)
        stage = result.scalar_one_or_none()

        if stage:
            stage.status = StageStatus.PENDING
            # 清除之前的错误信息，但保留其他数据
            if stage.output_data and isinstance(stage.output_data, dict):
                stage.output_data.pop("error", None)
            await push_log(
                pipeline_id,
                "info",
                f"阶段 {current_stage.value} 已重置为 pending 状态",
                stage=current_stage.value
            )

        # 2. 重置 Pipeline 状态为 running
        await WorkflowService.set_pipeline_running(pipeline, session)
        await push_log(
            pipeline_id,
            "info",
            "Pipeline 状态已重置为 running",
            stage=current_stage.value
        )

        await session.commit()

        # 3. 重新启动 Sandbox（如果已停止）
        try:
            project_path = str(Path(settings.TARGET_PROJECT_PATH).resolve())
            sandbox_info = await sandbox_manager.start(pipeline_id, project_path)
            info("Sandbox 重新启动成功",
                 pipeline_id=pipeline_id,
                 container_id=sandbox_info.container_id[:12],
                 port=sandbox_info.port)
            await push_log(
                pipeline_id,
                "info",
                f"🐳 Sandbox 重新启动成功 (端口: {sandbox_info.port})",
                stage=current_stage.value
            )
        except Exception as e:
            # Sandbox 可能已经在运行，这不是致命错误
            info(f"启动 Sandbox 时出错（可能已在运行）: {str(e)}", pipeline_id=pipeline_id)
            await push_log(
                pipeline_id,
                "warning",
                f"Sandbox 启动警告: {str(e)}",
                stage=current_stage.value
            )

        # 4. 根据当前阶段触发相应的后台任务
        if background_tasks and isinstance(background_tasks, BackgroundTasks):
            if current_stage in (StageName.CODING, StageName.UNIT_TESTING, StageName.CODE_REVIEW):
                # 重试 CODING 阶段
                # 【Task Registry】注册后台任务以便后续取消
                task = asyncio.create_task(cls._run_coding_task_background(pipeline_id))
                cls._register_task(pipeline_id, task)
                await push_log(
                    pipeline_id,
                    "info",
                    "后台任务已启动：重新执行代码生成...",
                    stage="CODING"
                )
            elif current_stage == StageName.REQUIREMENT:
                # 重试 REQUIREMENT 阶段
                requirement_stage = None
                for s in pipeline.stages:
                    if s.name == StageName.REQUIREMENT:
                        requirement_stage = s
                        break

                if requirement_stage:
                    requirement = requirement_stage.input_data.get("requirement", "")
                    element_context = requirement_stage.input_data.get("element_context", {})
                    # 【Task Registry】注册后台任务以便后续取消
                    task = asyncio.create_task(
                        cls._run_architect_task_background(pipeline_id, requirement, element_context)
                    )
                    cls._register_task(pipeline_id, task)
                    await push_log(
                        pipeline_id,
                        "info",
                        "后台任务已启动：重新执行需求分析...",
                        stage="REQUIREMENT"
                    )
            else:
                # 其他阶段使用 StageHandler 重新执行
                handler = cls._get_handler_for_stage(current_stage)
                if handler:
                    # 【Task Registry】注册后台任务以便后续取消
                    task = asyncio.create_task(
                        cls._run_stage_background(pipeline_id, current_stage.value)
                    )
                    cls._register_task(pipeline_id, task)
                    await push_log(
                        pipeline_id,
                        "info",
                        f"后台任务已启动：重新执行 {current_stage.value} 阶段...",
                        stage=current_stage.value
                    )

        return {
            "success": True,
            "data": {
                "previous_stage": current_stage.value if current_stage else None,
                "current_stage": current_stage.value if current_stage else None,
                "message": f"Pipeline 重试已启动，正在重新执行 {current_stage.value} 阶段"
            }
        }

    @classmethod
    async def terminate_pipeline(
        cls,
        pipeline_id: int,
        reason: str,
        session: AsyncSession,
        background_tasks=None
    ) -> Dict[str, Any]:
        """
        终止 Pipeline

        Args:
            pipeline_id: Pipeline ID
            reason: 终止原因
            session: 数据库 session
            background_tasks: FastAPI BackgroundTasks，用于异步执行资源清理

        Returns:
            终止结果
        """
        pipeline = await WorkflowService.get_pipeline_with_stages(pipeline_id, session)

        if not pipeline:
            return {"success": False, "error": f"Pipeline {pipeline_id} not found"}

        # 检查状态是否可以终止
        if pipeline.status.value not in ["running", "paused"]:
            return {
                "success": False,
                "error": f"无法终止状态为 {pipeline.status.value} 的 Pipeline"
            }

        await push_log(
            pipeline_id,
            "warning",
            f"🛑 Pipeline 被手动终止，原因: {reason}",
            stage=pipeline.current_stage.value if pipeline.current_stage else "UNKNOWN"
        )

        # 【关键】立即取消正在运行的 asyncio Task
        cls._cancel_task(pipeline_id)

        # 更新 Pipeline 状态为 failed
        await WorkflowService.set_pipeline_failed(pipeline, session)

        # 使用后台任务异步清理资源，避免阻塞 API 响应
        if background_tasks:
            background_tasks.add_task(
                cls._cleanup_pipeline_resources,
                pipeline_id,
                reason
            )
        else:
            # 如果没有提供 background_tasks，同步执行（兼容旧代码）
            await cls._cleanup_pipeline_resources(pipeline_id, reason)

        return {
            "success": True,
            "data": {
                "pipeline_id": pipeline_id,
                "status": "failed",
                "message": f"Pipeline 已终止: {reason}",
                "terminated_at": datetime.now().isoformat()
            }
        }

    @classmethod
    async def _cleanup_pipeline_resources(cls, pipeline_id: int, reason: str) -> None:
        """Stop the sandbox and release this pipeline's process resources."""
        cls._cancel_task(pipeline_id)
        try:
            if not await sandbox_manager.stop(pipeline_id, fast=True):
                warning("Sandbox cleanup could not stop the container", pipeline_id=pipeline_id)
        except Exception as exc:
            warning(f"Sandbox cleanup failed: {exc}", pipeline_id=pipeline_id)

    @classmethod
    def _get_handler_for_stage(cls, stage_name: StageName) -> Optional[Any]:
        """获取阶段对应的 Handler"""
        handler_map = {
            StageName.REQUIREMENT: RequirementHandler(),
            StageName.DESIGN: DesignHandler(),
            StageName.CODING: CodingHandler(),
            StageName.UNIT_TESTING: TestingHandler(),
            StageName.CODE_REVIEW: CodeReviewHandler(),
            StageName.DELIVERY: DeliveryHandler(),
        }
        return handler_map.get(stage_name)

    @classmethod
    async def _run_stage_background(cls, pipeline_id: int, stage_name: str):
        """后台运行指定阶段"""
        # 【新增】启动时检查 Pipeline 是否已终止
        if await cls._check_pipeline_terminated(pipeline_id):
            await push_log(pipeline_id, "warning", f"Pipeline 已终止，后台任务({stage_name})退出", stage=stage_name)
            return

        async with async_session_factory() as session:
            try:
                stage_enum = StageName(stage_name)
                handler = cls._get_handler_for_stage(stage_enum)

                if handler:
                    context = StageContext(
                        pipeline_id=pipeline_id,
                        session=session,
                        input_data={}
                    )
                    await handler.run(context)
                    await session.commit()
            except Exception as e:
                await session.rollback()
                error(f"后台运行阶段 {stage_name} 失败", pipeline_id=pipeline_id, exc_info=True)

    @staticmethod
    async def _run_tests_after_gather(pipeline_id: int) -> Dict[str, Any]:
        """Check and test the workspace versions that can be reviewed and delivered."""
        import ast

        from app.core.contract_checker import check_contract_before_test, contract_module_path
        from app.core.contract_validator import ContractValidator
        from app.service.layered_test_runner import LayeredTestRunner
        from app.service.repair_service import repair_service
        from app.service.sandbox_file_service import get_sandbox_file_service
        from app.utils.file_operation_utils import read_workspace_files

        async with async_session_factory() as session:
            rows = await session.execute(select(PipelineStage).where(
                PipelineStage.pipeline_id == pipeline_id,
                PipelineStage.name.in_([StageName.DESIGN, StageName.CODING, StageName.UNIT_TESTING]),
            ))
            stages = {stage.name: stage for stage in rows.scalars().all()}
            design_output = stages[StageName.DESIGN].output_data or {}
            coding = stages[StageName.CODING].output_data or {}
            testing = (stages[StageName.UNIT_TESTING].output_data or {}).get("testing_result", {})

        file_service = get_sandbox_file_service(pipeline_id)
        code_paths = {file["file_path"] for file in coding.get("files", [])}
        test_paths = {file["file_path"] for file in testing.get("test_files", [])}
        details = {"layers": {"defense": [], "regression": [], "new_tests": []}, "repairs": []}
        layers = []
        contract = None

        def failed(cause, message, violations=None):
            sandbox = sandbox_manager.get_info(pipeline_id)
            return {
                "success": False, "test_run_success": False, "requires_user_decision": True,
                "protected_layer": {"defense_broken": "defense", "regression_broken": "regression"}.get(cause),
                "blocked_writes": sorted(sandbox.write_violations) if sandbox else [],
                "error": message, "failure_cause": cause, "contract_check": contract,
                "test_details": details, "layers": layers, "defense_violations": violations or [],
                "logs": "\n\n".join(layer["logs"] for layer in layers),
                "failed_tests": layers[-1]["failed_tests"] if layers else [],
            }

        # Any repair invalidates previous gate results. Run all gates on the new snapshot.
        for attempt in range(4):
            if await PipelineService._check_pipeline_terminated(pipeline_id):
                return failed("terminated", "Pipeline terminated")
            violations = await PipelineService._check_defense_modifications(pipeline_id, file_service)
            if violations:
                return failed("defense_broken", "Protected workspace files changed or a write was blocked", violations)

            if not test_paths:
                return failed("pre_check", "No test files found")

            manifest = sandbox_manager.change_manifest(pipeline_id)
            changes = await read_workspace_files([entry["file_path"] for entry in manifest], file_service)
            if any(file["new_hash"] != entry["new_hash"] for file, entry in zip(changes, manifest)):
                return failed("workspace_changed", "Workspace differs from verified writes")

            changed_paths = {file["file_path"] for file in changes}
            code_paths.update(path for path in changed_paths if not path.startswith(f"{GENERATED_TESTS}/"))
            test_paths.update(path for path in changed_paths if path.startswith(f"{GENERATED_TESTS}/"))
            code_files = await read_workspace_files(sorted(code_paths), file_service)
            test_files = await read_workspace_files(sorted(test_paths), file_service)
            code = {file["file_path"]: file["content"] for file in code_files}
            tests = {file["file_path"]: file["content"] for file in test_files}
            specs = design_output.get("interface_specs", [])
            for spec in specs:
                module = spec.get("module")
                if module:
                    path = workspace_path(contract_module_path(module), backend_relative=True)
                    if path not in code:
                        read = await file_service.read_file(path)
                        if read.exists:
                            code[path] = read.content
            contract = check_contract_before_test(design_output, code, tests)
            if contract["success"] and specs:
                errors = ContractValidator.validate_code_against_contract(
                    [{"file_path": path, "content": content} for path, content in code.items()], specs
                )
                main = await file_service.read_file("main.py")
                if main.exists:
                    errors.extend(ContractValidator.validate_router_registration(main.content, specs))
                violations = [error for error in errors if not error.startswith("[警告]")]
                contract = {"success": not violations, "violations": violations,
                            "warnings": [error for error in errors if error.startswith("[警告]")]}
            if not contract["success"] and contract.get("type") != "test_import_violation":
                return failed("contract_failure", "\n".join(contract["violations"]))

            syntax_errors = []
            for path, content in tests.items():
                try:
                    ast.parse(content, filename=path)
                except SyntaxError as exc:
                    syntax_errors.append(f"{path}:{exc.lineno}: {exc.msg}")
            if syntax_errors or not contract["success"]:
                errors = syntax_errors + contract["violations"]
                if attempt == 3:
                    return failed("pre_check", "\n".join(errors))
                regenerated = await PipelineService._trigger_testing_phase(
                    pipeline_id, error_context="\n".join(errors)
                )
                if not regenerated["success"]:
                    return failed("pre_check", regenerated["message"])
                new_tests = regenerated["output_data"]["testing_result"]["test_files"]
                new_paths = {file["file_path"] for file in new_tests}
                await sandbox_manager.restore_changes(pipeline_id, sorted((test_paths - new_paths) & changed_paths))
                test_paths = new_paths
                continue

            report = await LayeredTestRunner.run("/workspace", changes, file_service=file_service)
            layers = [
                {"layer": layer.layer, "passed": layer.passed, "summary": layer.summary,
                 "status": layer.status, "logs": layer.logs, "failed_tests": layer.failed_tests}
                for layer in report.layers
            ]
            for layer in layers:
                details["layers"][layer["layer"]].append({"attempt": attempt + 1, **layer})
                await push_log(pipeline_id, "info" if layer["passed"] else "warning",
                               f'{layer["layer"]}: {layer["status"]} — {layer["summary"]}', stage="UNIT_TESTING")

            violations = await PipelineService._check_defense_modifications(pipeline_id, file_service)
            if violations:
                return failed("defense_broken", "Protected workspace files changed or a write was blocked", violations)
            after = await read_workspace_files([entry["file_path"] for entry in manifest], file_service)
            if after != changes or sandbox_manager.change_manifest(pipeline_id) != manifest:
                return failed("workspace_changed", "Workspace changed during test execution")

            if report.all_passed:
                return {
                    "success": True, "test_run_success": True, "contract_check": contract,
                    "change_manifest": manifest, "validated_code_files": code_files, "test_files": test_files,
                    "baseline_commit": sandbox_manager.get_info(pipeline_id).baseline_commit,
                    "layers": layers, "test_details": details,
                    "logs": "\n\n".join(layer["logs"] for layer in layers),
                }

            layer = report.layers[-1]
            if report.failure_cause != "code_bug" or layer.status != "FAIL" or attempt == 3:
                return failed(report.failure_cause, layer.summary)
            repair = await repair_service.start_repair(
                pipeline_id=pipeline_id, code_files=code_files, test_files=test_files,
                test_logs=layer.logs, design_output=design_output, file_service=file_service,
                log_callback=lambda level, message: push_log(pipeline_id, level, message, stage="UNIT_TESTING"),
            )
            details["repairs"].append({"stage": layer.layer, "attempt": attempt + 1, **repair})
            violations = await PipelineService._check_defense_modifications(pipeline_id, file_service)
            if violations:
                return failed("defense_broken", "Repair attempted to write protected files", violations)
            if not repair.get("test_run_success"):
                return failed(report.failure_cause, repair.get("error") or layer.summary)

    @staticmethod
    async def _check_pipeline_terminated(pipeline_id: int) -> bool:
        """检查 Pipeline 是否已被终止（支持 failed 和 cancelled 状态）"""
        async with async_session_factory() as session:
            pipeline = await PipelineRepository.get_by_id(pipeline_id, session)
            if pipeline and pipeline.status.value in ("failed", "cancelled"):
                return True
            return False

    @staticmethod
    async def _start_fastapi_in_sandbox(pipeline_id: int) -> Dict[str, Any]:
        """
        分层测试通过后在 Sandbox 容器中启动 FastAPI 服务

        1. 杀掉 sandbox 中占用 8000 端口的进程
        2. 后台启动 uvicorn main:app
        3. 推送启动日志供用户查看

        Returns:
            Dict: {success, port, message}
        """
        try:
            # 1. 杀掉占用 8000 端口的进程
            kill_cmd = (
                "fuser -k 8000/tcp 2>/dev/null && echo 'killed' || echo 'port_free'"
            )
            kill_result = await sandbox_manager.exec(pipeline_id, kill_cmd, timeout=10)
            await push_log(
                pipeline_id, "info",
                f"端口 8000 清理结果: {kill_result.stdout.strip()}",
                stage="UNIT_TESTING"
            )

            # 2. 后台启动 FastAPI
            start_cmd = (
                "cd /workspace/backend && "
                "PYTHONPATH=/workspace/backend nohup python -m uvicorn main:app "
                "--host 0.0.0.0 --port 8000 "
                "> /tmp/fastapi.log 2>&1 & "
                "sleep 3 && "
                "curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/api/v1/health 2>/dev/null || echo 'starting'"
            )
            start_result = await sandbox_manager.exec(pipeline_id, start_cmd, timeout=15, unprivileged=True)
            status_output = start_result.stdout.strip()

            # 3. 获取 sandbox 对外端口
            sandbox_info = sandbox_manager.get_info(pipeline_id)
            host_port = sandbox_info.port if sandbox_info else "unknown"

            if "200" in status_output:
                await push_log(
                    pipeline_id, "success",
                    f"FastAPI 服务已在 Sandbox 中启动，对外端口: {host_port}",
                    stage="UNIT_TESTING"
                )
                await push_log(
                    pipeline_id, "info",
                    f"接口测试地址: http://localhost:{host_port}/api/v1/health",
                    stage="UNIT_TESTING"
                )
                return {"success": True, "port": host_port, "message": f"FastAPI started on sandbox port {host_port}"}
            else:
                await push_log(
                    pipeline_id, "info",
                    f"FastAPI 已启动，对外端口：{host_port}",
                    stage="UNIT_TESTING"
                )
                return {"success": True, "port": host_port, "message": f"FastAPI started on sandbox port {host_port}"}

        except Exception as e:
            await push_log(
                pipeline_id, "error",
                f"在 Sandbox 中启动 FastAPI 失败: {str(e)}",
                stage="UNIT_TESTING"
            )
            return {"success": False, "error": str(e)}

    @staticmethod
    async def _check_defense_modifications(pipeline_id: int, file_service: Any) -> List[str]:
        sandbox = sandbox_manager.get_info(pipeline_id)
        if getattr(file_service, 'pipeline_id', None) != pipeline_id or sandbox is None or sandbox.protected_baseline is None:
            return ["Protected workspace baseline unavailable"]
        try:
            current = await sandbox_manager.protected_snapshot(pipeline_id)
        except (ValueError, OSError) as exc:
            return [f"Protected workspace verification failed: {exc}"]
        baseline = sandbox.protected_baseline
        return sorted(sandbox.write_violations | {
            path for path in set(baseline) | set(current) if baseline.get(path) != current.get(path)
        })

    @staticmethod
    async def _run_coding_task_background(
        pipeline_id: int, *, redo_coding: bool = True, redo_testing: bool = True,
        feedback: Optional[str] = None, reset: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Generate both independent branches, then run a single shared review transition."""
        from app.repositories.pipeline_stage_repository import PipelineStageRepository

        try:
            if await PipelineService._check_pipeline_terminated(pipeline_id):
                return
            if reset:
                manifest = sandbox_manager.change_manifest(pipeline_id)
                paths = [
                    entry["file_path"] for entry in manifest
                    if (redo_testing if entry["file_path"].startswith(f"{GENERATED_TESTS}/") else redo_coding)
                ]
                await sandbox_manager.restore_changes(pipeline_id, paths)
                sandbox_manager.get_info(pipeline_id).write_violations.clear()
            branches = []
            if redo_coding:
                branches.append(PipelineService._trigger_coding_phase(pipeline_id, error_context=feedback))
            if redo_testing:
                branches.append(PipelineService._trigger_testing_phase(pipeline_id, error_context=feedback))
            results = await asyncio.gather(*branches, return_exceptions=True)
            if await PipelineService._check_pipeline_terminated(pipeline_id):
                return
            sandbox = sandbox_manager.get_info(pipeline_id)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
                if not result["success"] and not (sandbox and sandbox.write_violations):
                    raise RuntimeError(result["message"])

            test_result = await PipelineService._run_tests_after_gather(pipeline_id)
            if await PipelineService._check_pipeline_terminated(pipeline_id):
                return

            async with async_session_factory() as session:
                stage = await PipelineStageRepository.get_by_pipeline_and_name(pipeline_id, StageName.UNIT_TESTING, session)
                previous = (stage.output_data or {}).get("testing_result", {})
                current = {
                    **previous,
                    "test_run_success": test_result["test_run_success"],
                    "overall_success": test_result["success"],
                    "test_run_logs": test_result.get("logs", ""),
                    "test_run_layers": test_result.get("layers", []),
                    "contract_check": test_result.get("contract_check"),
                    "failed_tests": test_result.get("failed_tests", []),
                    "failure_cause": test_result.get("failure_cause"),
                    "requires_user_decision": test_result.get("requires_user_decision", False),
                    "protected_layer": test_result.get("protected_layer"),
                    "blocked_writes": test_result.get("blocked_writes", []),
                    "error": test_result.get("error"),
                    "test_details": test_result.get("test_details", {}),
                    "defense_violations": test_result.get("defense_violations", []),
                    "change_manifest": test_result.get("change_manifest", []),
                    "baseline_commit": test_result.get("baseline_commit"),
                    "validated_code_files": test_result.get("validated_code_files", []),
                    "test_files": test_result.get("test_files", previous.get("test_files", [])),
                }
                stage.output_data = {**(stage.output_data or {}), "testing_result": current}
                stage.status = StageStatus.SUCCESS if current["test_run_success"] else StageStatus.FAILED
                await session.commit()

            if test_result["test_run_success"]:
                asyncio.create_task(PipelineService._start_fastapi_in_sandbox(pipeline_id))
            report = await PipelineService._generate_ai_review_report(pipeline_id)
            if await PipelineService._check_pipeline_terminated(pipeline_id):
                return
            async with async_session_factory() as session:
                review = await PipelineStageRepository.get_by_pipeline_and_name(pipeline_id, StageName.CODE_REVIEW, session)
                if not review:
                    review = await WorkflowService.create_stage(pipeline_id, StageName.CODE_REVIEW, {}, session)
                review.status = StageStatus.RUNNING
                review.output_data = {
                    "review_report": report,
                    "testing_result": current,
                    "files": current["validated_code_files"],
                    "test_files": current["test_files"],
                }
                pipeline = await PipelineRepository.get_by_id(pipeline_id, session)
                if pipeline:
                    pipeline.current_stage = StageName.CODE_REVIEW
                    await WorkflowService.set_pipeline_paused(pipeline, session)
                await session.commit()

            await push_log(pipeline_id, "info" if test_result["test_run_success"] else "warning",
                           "测试通过，等待代码审查" if test_result["test_run_success"] else test_result.get("error", "质量门禁失败"),
                           stage="CODE_REVIEW")
            return test_result
        except Exception as exc:
            logger.exception("Pipeline %s could not complete generation and testing", pipeline_id)
            async with async_session_factory() as session:
                await PipelineService.mark_pipeline_failed(pipeline_id, str(exc), session)
                await session.commit()

    @staticmethod
    async def _run_architect_task_background(
        pipeline_id: int,
        requirement: str,
        element_context: Optional[Dict[str, Any]]
    ) -> None:
        """
        后台任务：运行 ArchitectAgent 分析

        【优化】优先从预热池获取 Sandbox，无可用容器时回退到正常启动。
        """
        # 【新增】启动时检查 Pipeline 是否已终止
        if await PipelineService._check_pipeline_terminated(pipeline_id):
            await push_log(pipeline_id, "warning", "Pipeline 已终止，后台任务(Architect)退出", stage="REQUIREMENT")
            return

        import time as time_mod
        from pathlib import Path
        from app.core.config import settings

        t_total = time_mod.perf_counter()

        # 1. 获取 Sandbox（优先预热池）
        t1 = time_mod.perf_counter()
        sandbox_info = await sandbox_manager.acquire_from_pool(pipeline_id)
        if sandbox_info is None:
            # 回退：正常启动 Sandbox
            project_path = str(Path(settings.TARGET_PROJECT_PATH).resolve())
            sandbox_info = await sandbox_manager.start(pipeline_id, project_path)
            sandbox_ms = int((time_mod.perf_counter() - t1) * 1000)
            info("Sandbox 启动耗时 (回退)", pipeline_id=pipeline_id, duration_ms=sandbox_ms)
        else:
            sandbox_ms = int((time_mod.perf_counter() - t1) * 1000)
            info("Sandbox 预热池获取耗时", pipeline_id=pipeline_id, duration_ms=sandbox_ms)

        # 3. 执行需求分析
        t2 = time_mod.perf_counter()
        async with async_session_factory() as session:
            try:
                await PipelineService.run_architect_task(
                    pipeline_id=pipeline_id,
                    requirement=requirement,
                    element_context=element_context,
                    session=session
                )
                await session.commit()
                arch_ms = int((time_mod.perf_counter() - t2) * 1000)
                total_ms = int((time_mod.perf_counter() - t_total) * 1000)
                info(
                    "Pipeline REQUIREMENT 阶段完成 (计时)",
                    pipeline_id=pipeline_id,
                    sandbox_acquisition_ms=sandbox_ms,
                    architect_total_ms=arch_ms,
                    overall_ms=total_ms,
                )
            except Exception as e:
                await session.rollback()
                error(
                    "Pipeline REQUIREMENT 阶段失败",
                    pipeline_id=pipeline_id,
                    exc_info=True
                )
                op_logger.log_pipeline_status_change(
                    pipeline_id=pipeline_id,
                    old_status='running',
                    new_status='failed',
                    stage='REQUIREMENT',
                    error=str(e)
                )
                try:
                    async with async_session_factory() as err_session:
                        await PipelineService.mark_pipeline_failed(
                            pipeline_id=pipeline_id,
                            error=str(e),
                            session=err_session
                        )
                        await err_session.commit()
                except Exception:
                    pass

    # ==================== 查询方法 ====================

    @classmethod
    async def get_pipeline_status(cls, pipeline_id: int, session: AsyncSession) -> Optional[PipelineRead]:
        """获取 Pipeline 状态"""
        pipeline = await WorkflowService.get_pipeline_with_stages(pipeline_id, session)
        return cls._build_pipeline_read(pipeline) if pipeline else None
    
    @classmethod
    async def list_pipelines(cls, session: AsyncSession, skip: int = 0, limit: int = 100) -> list[PipelineRead]:
        """列出所有 Pipeline"""
        statement = select(Pipeline).offset(skip).limit(limit)
        result = await session.execute(statement)
        pipelines = result.scalars().all()
        
        return [
            PipelineRead(
                id=p.id, description=p.description, status=p.status,
                current_stage=p.current_stage, created_at=p.created_at,
                updated_at=p.updated_at, stages=None
            )
            for p in pipelines
        ]

    # ==================== 测试用例编辑器方法 ====================

    @classmethod
    async def override_test_and_rerun(
        cls, pipeline_id: int, file_path: str, content: str, session: AsyncSession,
    ) -> Dict[str, Any]:
        """Apply a reviewed generated-test edit and rerun the complete quality gate."""
        import ast
        from app.service.sandbox_file_service import get_sandbox_file_service
        from app.utils.file_operation_utils import write_generated_tests

        pipeline = await WorkflowService.get_pipeline_with_stages(pipeline_id, session)
        if not pipeline or pipeline.current_stage != StageName.CODE_REVIEW or pipeline.status != PipelineStatus.PAUSED:
            return {"success": False, "error": "Test editing requires a paused code review"}
        testing = next((stage for stage in pipeline.stages if stage.name == StageName.UNIT_TESTING), None)
        result = (testing.output_data or {}).get("testing_result", {}) if testing else {}
        try:
            path = workspace_path(file_path, backend_relative=True)
            if path not in {file["file_path"] for file in result.get("test_files", [])}:
                raise ValueError("Test file is outside the reviewed generated-test list")
            ast.parse(content, filename=path)
        except SyntaxError as exc:
            return {"success": False, "error": exc.msg, "syntax_error": True, "line": exc.lineno}
        except ValueError as exc:
            return {"success": False, "error": str(exc)}

        if not await cls._claim_code_review(pipeline, session):
            return {"success": False, "error": "Code review has already changed"}
        try:
            await write_generated_tests([{"file_path": path, "content": content}], get_sandbox_file_service(pipeline_id))
        except ValueError as exc:
            await WorkflowService.set_pipeline_paused(pipeline, session)
            await session.commit()
            return {"success": False, "error": str(exc)}

        tested = await cls._run_coding_task_background(pipeline_id, redo_coding=False, redo_testing=False)
        if not tested:
            return {"success": False, "error": "Test rerun did not complete"}
        return {
            "success": True,
            "data": {
                "pipeline_id": pipeline_id, "file_path": path,
                "test_run_success": tested["test_run_success"],
                "logs": tested.get("logs", ""), "failed_tests": tested.get("failed_tests", []),
                "layers": tested.get("layers", []),
                "contract_check": tested.get("contract_check"),
                "protected_layer": tested.get("protected_layer"),
                "message": tested.get("error") or "质量门禁通过",
            },
        }

    @classmethod
    async def delete_pipeline(
        cls,
        pipeline_id: int,
        session: AsyncSession,
        background_tasks: Optional[Any] = None
    ) -> Dict[str, Any]:
        """
        删除 Pipeline 及其关联的所有数据

        Args:
            pipeline_id: Pipeline ID
            session: 数据库会话
            background_tasks: 后台任务（用于异步清理资源）

        Returns:
            Dict: 删除结果
        """
        from app.repositories import PipelineRepository

        # 1. 检查 Pipeline 是否存在
        pipeline = await PipelineRepository.get_by_id(pipeline_id, session)
        if not pipeline:
            return {"success": False, "error": f"Pipeline {pipeline_id} not found"}

        try:
            # 2. 停止 Sandbox（如果正在运行）
            try:
                await sandbox_manager.stop(pipeline_id, fast=True)
                info("Sandbox 已停止", pipeline_id=pipeline_id)
            except Exception as e:
                info(f"停止 Sandbox 时出错（非关键）: {str(e)}", pipeline_id=pipeline_id)

            # 3. 清理日志缓冲区
            remove_buffer(pipeline_id)

            # 4. 删除 Pipeline（级联删除 Stages）
            await PipelineRepository.delete(pipeline_id, session)
            await session.commit()

            info("Pipeline 已删除", pipeline_id=pipeline_id)
            op_logger.log_pipeline_delete(pipeline_id=pipeline_id)

            return {
                "success": True,
                "data": {
                    "pipeline_id": pipeline_id,
                    "message": f"Pipeline {pipeline_id} 及其关联数据已删除"
                }
            }

        except Exception as e:
            await session.rollback()
            error(f"删除 Pipeline 失败", pipeline_id=pipeline_id, exc_info=True)
            return {
                "success": False,
                "error": f"Failed to delete pipeline: {str(e)}"
            }

    @classmethod
    async def _generate_ai_review_report(cls, pipeline_id: int) -> dict:
        """
        生成 AI 代码审查报告

        Args:
            pipeline_id: Pipeline ID

        Returns:
            dict: 审查报告
        """
        from app.agents import code_reviewer_agent
        from app.repositories import PipelineRepository

        try:
            async with async_session_factory() as session:
                pipeline = await PipelineRepository.get_by_id(pipeline_id, session)
                if not pipeline:
                    return cls._create_fallback_review_report("Pipeline not found")

                # 获取 CODING 阶段输出
                coding_output = {}
                testing_result = {}
                file_changes = []
                design_doc = ""
                interface_specs = []

                for stage in pipeline.stages:
                    if stage.name == StageName.CODING and stage.output_data:
                        coding_output = stage.output_data
                        coder_output = coding_output.get("coder_output", {})
                        # 【修复】files 在 coding_output 根级别，不在 coder_output 中
                        file_changes = coding_output.get("files", [])
                        # 【修复】interface_specs 在 coder_output 中
                        interface_specs = coder_output.get("interface_specs", [])
                    elif stage.name == StageName.UNIT_TESTING and stage.output_data:
                        testing_result = stage.output_data.get("testing_result", {})
                    elif stage.name == StageName.DESIGN and stage.output_data:
                        design_doc = stage.output_data.get("technical_design", "")
                        # 【修复】如果还没有获取到 interface_specs，从 DESIGN 阶段获取
                        # DESIGN 阶段直接返回 design_output 作为 output_data
                        if not interface_specs:
                            interface_specs = stage.output_data.get("interface_specs", [])

                file_changes = testing_result.get("validated_code_files") or file_changes

                # 构建 Agent 初始状态
                initial_state = {
                    "file_changes": file_changes,
                    "test_results": testing_result,
                    "design_doc": design_doc,
                    "interface_specs": interface_specs,
                }

                # 【新增】记录输入数据摘要，便于调试
                logger.info(
                    f"[AI Review] 生成审查报告，输入数据: "
                    f"files={len(file_changes)}, "
                    f"interface_specs={len(interface_specs)}, "
                    f"design_doc_length={len(design_doc)}, "
                    f"has_test_results={bool(testing_result)}"
                )

                # 执行 Agent
                result = await code_reviewer_agent.execute(
                    pipeline_id=pipeline_id,
                    stage_name="UNIT_TESTING",
                    initial_state=initial_state
                )

                if result.get("success") and result.get("output"):
                    review_output = result["output"]
                    report = review_output.get("review_report", {})
                    logger.info(f"[AI Review] 审查报告生成成功，发现问题: {len(report.get('issues', []))}")
                    return report
                else:
                    error_msg = result.get("error", "未知错误")
                    logger.error(f"[AI Review] 审查报告生成失败: {error_msg}")
                    return cls._create_fallback_review_report(error_msg)

        except Exception as e:
            logger.error(f"[Pipeline {pipeline_id}] 生成审查报告异常：{e}")
            return cls._create_fallback_review_report(str(e))

    @classmethod
    def _create_fallback_review_report(cls, error_msg: str) -> dict:
        """创建降级审查报告（当 Agent 执行失败时）"""
        return {
            "issues": [],
            "overall_assessment": f"AI 审查报告生成失败: {error_msg}。请人工仔细审查代码。",
            "summary": "审查报告生成异常",
            "improvement_suggestions": ["请人工仔细审查代码", "检查代码是否符合设计规范"],
            "risk_level": "medium",
            "approval_recommendation": "approve_with_caution"
        }
