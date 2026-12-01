"""Deliver the tested sandbox changes on top of the pinned Git baseline."""

import asyncio
import hashlib
import tempfile
from pathlib import Path
from uuid import uuid4

from app.core.config import settings
from app.core.sse_log_buffer import push_log
from app.models.pipeline import PipelineStatus, StageName, StageStatus
from app.repositories.pipeline_stage_repository import PipelineStageRepository
from app.service.git_provider import GitProviderService
from app.service.platform_provider import GitHubProviderService
from app.service.pr_generator import PRGeneratorService
from app.service.sandbox_manager import sandbox_manager
from app.service.sandbox_workspace import content_hash, is_read_only, workspace_path
from app.service.stage_handlers.base import StageContext, StageHandler, StageResult
from app.service.workflow import WorkflowService


class DeliveryHandler(StageHandler):
    @property
    def stage_name(self) -> StageName:
        return StageName.DELIVERY

    async def prepare(self, context: StageContext) -> StageContext:
        pipeline = await WorkflowService.get_pipeline_with_stages(context.pipeline_id, context.session)
        if not pipeline:
            raise ValueError(f"Pipeline {context.pipeline_id} not found")

        stages = {stage.name: stage.output_data or {} for stage in pipeline.stages}
        context.input_data["previous_delivery"] = stages.get(StageName.DELIVERY, {})
        testing = stages.get(StageName.UNIT_TESTING, {}).get("testing_result", {})
        if not testing.get("test_run_success") or not testing.get("change_manifest"):
            raise ValueError("Delivery requires a passing test run and its verified change manifest")
        context.input_data.update(
            requirement_summary=(pipeline.description or f"Pipeline #{context.pipeline_id}")[:80],
            change_manifest=testing["change_manifest"],
            baseline_commit=testing.get("baseline_commit"),
            coding_output=stages.get(StageName.CODING, {}),
        )
        return context

    async def execute(self, context: StageContext) -> StageResult:
        from app.service.pipeline import PipelineService
        from app.service.sandbox_file_service import get_sandbox_file_service

        pipeline_id = context.pipeline_id
        sandbox = sandbox_manager.get_info(pipeline_id)
        if not sandbox or not sandbox.baseline_commit or sandbox.baseline_commit != context.input_data["baseline_commit"]:
            raise ValueError("Delivery requires the Git baseline used to initialize the sandbox")
        manifest = context.input_data["change_manifest"]
        if not manifest or sandbox_manager.change_manifest(pipeline_id) != manifest:
            raise ValueError("Workspace changes differ from the tested manifest")
        if await PipelineService._check_defense_modifications(pipeline_id, get_sandbox_file_service(pipeline_id)):
            raise ValueError("Protected workspace verification failed")

        contents = {}
        for entry in manifest:
            path = workspace_path(entry["file_path"])
            if path != entry["file_path"] or is_read_only(path) or path in contents:
                raise ValueError(f"Invalid delivery path: {path}")
            content = await sandbox_manager.read_file(pipeline_id, path)
            if content_hash(content) != entry["new_hash"]:
                raise ValueError(f"Tested version changed for {path}")
            contents[path] = content

        previous = context.input_data.get("previous_delivery", {})
        coding = context.input_data.get("coding_output", {}).get("coder_output", {})
        summary = {"success": len(contents), "total": len(contents)}
        if previous.get("retryable") and previous.get("change_manifest") == manifest and previous.get("commit_hash"):
            output = dict(previous)
        else:
            branch = f"devflow/pipeline-{pipeline_id}-{uuid4().hex[:12]}"
            remote = f"https://github.com/{settings.GITHUB_OWNER}/{settings.GITHUB_REPO}.git"
            with tempfile.TemporaryDirectory(prefix=f"omniflow-delivery-{pipeline_id}-") as workspace:
                git = await asyncio.to_thread(
                    self._prepare_commit, workspace, remote, sandbox.baseline_commit, branch, manifest, contents,
                    f"feat(pipeline-{pipeline_id}): {coding.get('summary', '代码生成')[:100]}",
                )
                description = await PRGeneratorService.generate_pr_description(
                    pipeline_id=pipeline_id, multi_agent_output={**coding, "files": [
                        {"file_path": path, "content": content} for path, content in contents.items()
                    ]},
                    execution_summary=summary, git_service=git,
                )
                commit = await asyncio.to_thread(git.get_last_commit_hash)
                await asyncio.to_thread(git._run_git_command, ["push", "-u", "origin", branch])
            output = {
                "git_branch": branch, "commit_hash": commit, "pr_description": description,
                "change_manifest": manifest, "execution_summary": summary,
            }

        async with GitHubProviderService() as github:
            result = await github.create_pull_request(
                head_branch=output["git_branch"],
                title=f"OmniFlowAI: {context.input_data.get('requirement_summary', '')}",
                body=output["pr_description"],
                base_branch="main",
            )
        output.update(pr_url=result.pr_url, pr_created=result.success, retryable=not result.success,
                      error=result.error, error_message=result.error)
        fields = {key: output[key] for key in ("git_branch", "commit_hash", "pr_url")}
        if not result.success:
            return StageResult.failure_result(
                message=f"PR creation failed: {result.error}", status=PipelineStatus.PAUSED,
                output_data=output, **fields,
            )
        return StageResult.success_result(message="Delivery completed", output_data=output, **fields)

    @staticmethod
    def _prepare_commit(workspace, remote, baseline, branch, manifest, contents, message) -> GitProviderService:
        git = GitProviderService(workspace)
        git.init_repo()
        git._run_git_command(["config", "core.autocrlf", "false"])
        git._run_git_command(["remote", "add", "origin", remote])
        git._run_git_command(["fetch", "origin", "+refs/heads/main:refs/remotes/origin/main"])
        git._run_git_command(["merge-base", "--is-ancestor", baseline, "origin/main"])
        git._run_git_command(["checkout", "-b", branch, baseline])

        paths = []
        for entry in manifest:
            path = entry["file_path"]
            destination = Path(workspace) / path
            if destination.resolve() != destination:
                raise ValueError(f"Symlink in delivery path: {path}")
            previous = git.read_blob(f"{baseline}:{path}")
            old_hash = hashlib.sha256(previous).hexdigest() if previous is not None else None
            if old_hash != entry["old_hash"]:
                raise ValueError(f"Git baseline content differs for {path}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(contents[path].encode("utf-8"))
            paths.append(f":(literal){path}")

        git._run_git_command(["add", "--", *paths])
        git.commit_changes(message)
        changed = git._run_git_command(["diff", "--name-only", "-z", baseline, "HEAD"]).stdout.split("\0")
        if set(filter(None, changed)) != set(contents):
            raise ValueError("Git commit contains paths outside the tested manifest")
        for entry in manifest:
            path = entry["file_path"]
            blob = git.read_blob(f"HEAD:{path}")
            if blob is None or hashlib.sha256(blob).hexdigest() != entry["new_hash"]:
                raise ValueError(f"Committed bytes differ from tested bytes for {path}")
        return git

    async def complete(self, context: StageContext, result: StageResult) -> None:
        pipeline_id, session = context.pipeline_id, context.session
        delivery = await PipelineStageRepository.get_by_pipeline_and_name(pipeline_id, StageName.DELIVERY, session)
        if not delivery:
            delivery = await WorkflowService.create_stage(pipeline_id, StageName.DELIVERY, {}, session)
        await WorkflowService.complete_stage(delivery, result.output_data, result.success, session)

        pipeline = await WorkflowService.get_pipeline_with_stages(pipeline_id, session)
        if pipeline:
            review = next((stage for stage in pipeline.stages if stage.name == StageName.CODE_REVIEW), None)
            if review:
                review.status = StageStatus.SUCCESS if result.success else StageStatus.RUNNING
            if result.success:
                pipeline.current_stage = StageName.DELIVERY
                await WorkflowService.set_pipeline_success(pipeline, session)
            else:
                pipeline.current_stage = StageName.CODE_REVIEW
                await WorkflowService.set_pipeline_paused(pipeline, session)
        await session.commit()

        await push_log(pipeline_id, "success" if result.success else "error", result.message, stage="DELIVERY")
        if result.success:
            try:
                await sandbox_manager.stop(pipeline_id)
            except Exception as exc:
                await push_log(pipeline_id, "warning", f"Sandbox cleanup failed: {exc}", stage="DELIVERY")

    async def handle_error(self, context: StageContext, error: Exception) -> StageResult:
        previous = context.input_data.get("previous_delivery", {})
        retained = previous if previous.get("retryable") else {}
        return StageResult.failure_result(
            message=f"Delivery failed: {error}", status=PipelineStatus.PAUSED,
            output_data={**retained, "retryable": True, "error": str(error),
                         "error_message": str(error), "pr_created": False},
        )
