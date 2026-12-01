"""Offline regression coverage for the reviewed sandbox and delivery workflow."""

import asyncio
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agents import test_agent
from app.agents.coder import coder_agent
from app.models.pipeline import Pipeline, PipelineStage, PipelineStatus, StageName, StageStatus
from app.repositories.pipeline_stage_repository import PipelineStageRepository
from app.service import pipeline as pipeline_module
from app.service.code_generation_service import CodeGenerationService, code_generation_service
from app.service.layered_test_runner import LayeredTestRunner
from app.service.pipeline import PipelineService
from app.service.sandbox_file_service import SandboxFileService
from app.service.sandbox_manager import ExecResult, SandboxInfo, sandbox_manager
from app.service.sandbox_workspace import content_hash
from app.service.stage_handlers import delivery_handler as delivery_module
from app.service.stage_handlers.base import StageContext
from app.service.stage_handlers.delivery_handler import DeliveryHandler
from app.service.stage_handlers.testing_handler import TestingHandler
from app.utils.file_operation_utils import merge_and_write_files, write_generated_tests


@pytest.fixture
async def workspace(tmp_path, monkeypatch):
    """Run the real workspace read/write scripts on a local directory."""
    root = tmp_path / "sandbox"
    root.mkdir()

    async def execute(pipeline_id, command, timeout=30, *, stdin=None, unprivileged=False):
        assert pipeline_id == 1
        argv = shlex.split(command.removeprefix("cd /workspace && "))
        argv = [str(root / arg.removeprefix("/workspace/")) if arg.startswith("/workspace/") else arg
                for arg in argv]
        result = await asyncio.to_thread(
            subprocess.run, [sys.executable, *argv[1:]], cwd=root, input=stdin,
            capture_output=True, timeout=timeout,
        )
        return ExecResult(result.stdout.decode("utf-8"), result.stderr.decode("utf-8"), result.returncode)

    sandbox = SandboxInfo("offline", 1, 0, str(root), protected_baseline={})
    monkeypatch.setitem(sandbox_manager._sandboxes, 1, sandbox)
    monkeypatch.setattr(sandbox_manager, "_file_locks", {})
    monkeypatch.setattr(sandbox_manager, "exec", execute)
    return root, SandboxFileService(1), sandbox


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'audit.db').as_posix()}")
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(pipeline_module, "async_session_factory", factory)
    async with factory() as session:
        session.add(Pipeline(id=1, description="audit", current_stage=StageName.CODING))
        await session.commit()
    yield factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_search_retry_uses_call_debugger_and_exact_patch(workspace, monkeypatch):
    _, files, _ = workspace
    await files.write_file("app/item.py", "value = 1\nvalue = 1\nmarker = True\n")
    retry = AsyncMock(return_value={"success": True, "output": {"files": [{
        "file_path": "/workspace/backend/app/item.py", "search_block": "marker = True",
        "replace_block": "marker = False",
    }]}})
    monkeypatch.setattr(coder_agent, "generate_code", retry)
    debugger = SimpleNamespace(save_agent_io=Mock())
    service = CodeGenerationService()
    ok, error = await service._write_files(
        [{"file_path": "app/item.py", "change_type": "modify",
          "search_block": "value = 1", "replace_block": "value = 2"}],
        None, 1, files, debugger=debugger,
    )
    assert ok, error
    debugger.save_agent_io.assert_called_once()
    assert (await files.read_file("app/item.py")).content == "value = 1\nvalue = 1\nmarker = False\n"


@pytest.mark.parametrize("search", ["value = 1", "value = 10", ""])
async def test_weak_or_ambiguous_patch_never_partially_writes(workspace, search):
    _, files, _ = workspace
    original = "value = 1\nvalue = 1\nmarker = True\n"
    await files.write_file("app/item.py", original)
    count, failures = await merge_and_write_files([
        {"file_path": "app/item.py", "change_type": "modify", "search_block": "marker = True",
         "replace_block": "marker = False"},
        {"file_path": "app/item.py", "change_type": "modify", "search_block": search, "replace_block": "x"},
    ], files)
    assert count == 0 and failures
    assert (await files.read_file("app/item.py")).content == original


async def test_write_receipt_failure_is_not_counted_and_tester_stage_fails(workspace, monkeypatch):
    _, files, _ = workspace
    content = "def test_example():\n    assert True\n"
    paths = [{"file_path": "backend/tests/ai_generated/test_example.py", "content": content}]
    write = AsyncMock(return_value={"success": False, "error": "disk unavailable"})
    monkeypatch.setattr(SandboxFileService, "write_file", write)
    count, failures = await merge_and_write_files([{**paths[0], "change_type": "add"}], files)
    assert count == 0 and "disk unavailable" in failures[0]
    monkeypatch.setattr(test_agent, "generate_tests", AsyncMock(return_value={
        "success": True, "output": {"test_files": paths},
    }))
    response = await TestingHandler().execute(StageContext(1, None))
    assert not response.success
    assert "disk unavailable" in response.message


async def test_success_receipt_requires_the_expected_content_hash(workspace, monkeypatch):
    _, files, _ = workspace
    monkeypatch.setattr(files, "write_file", AsyncMock(return_value={"success": True, "new_hash": "stale"}))
    count, failures = await merge_and_write_files([
        {"file_path": "app/item.py", "content": "x = 1", "change_type": "add"}
    ], files)
    assert count == 0 and "invalid write receipt" in failures[0]


async def test_version_check_serializes_writers_and_restore_recovers_original(workspace):
    root, files, _ = workspace
    path = "backend/app/item.py"
    original = "x = 0\r\n"
    (root / path).parent.mkdir(parents=True)
    (root / path).write_bytes(original.encode())
    expected = (await files.read_file(path)).read_token
    writes = await asyncio.gather(*[
        files.write_file(path, content, expected_hash=expected) for content in ("x = 1\n", "x = 2\n")
    ])
    assert sum(receipt["success"] for receipt in writes) == 1
    manifest, = sandbox_manager.change_manifest(1)
    assert manifest["old_hash"] == content_hash(original)
    assert manifest["new_hash"] == (await files.read_file(path)).read_token
    await sandbox_manager.restore_changes(1, [path])
    assert (root / path).read_bytes() == original.encode()
    assert sandbox_manager.change_manifest(1) == []


async def test_syntax_repair_survives_codegen_and_contract_validation(workspace, monkeypatch):
    _, files, _ = workspace
    service = CodeGenerationService()
    path = "backend/app/item.py"
    broken = "def item(\n"
    fixed = "def item():\n    return {'result': 1}\n"
    monkeypatch.setattr(service, "_call_coder_agent", AsyncMock(return_value={
        "success": True, "code_output": {"files": [{"file_path": path, "content": broken, "change_type": "add"}]},
    }))
    syntax = AsyncMock(side_effect=[[{"file": path, "error": "invalid syntax"}], []])
    monkeypatch.setattr(service, "_validate_code_syntax", syntax)

    async def repair(**kwargs):
        read = await files.read_file(path)
        assert read.content == broken
        receipt = await files.write_file(path, fixed, expected_hash=read.read_token)
        assert receipt["success"]
        return {path: fixed}

    # Import the module directly because app.service also exports the service instance.
    from importlib import import_module
    generation = import_module("app.service.code_generation_service")
    monkeypatch.setattr(generation, "run_syntax_fix_loop", repair)
    contract = Mock(return_value={"success": True})
    monkeypatch.setattr(generation, "check_contract_before_test", contract)
    result = await service.generate_and_fix({}, pipeline_id=1, file_service=files, enable_linting=False)
    assert result["success"]
    assert result["files"] == result["output"]["files"]
    assert result["files"][0]["content"] == (await files.read_file(path)).content == fixed
    assert contract.call_args.kwargs["code_files"] == {path: fixed}


async def test_default_coding_trigger_runs_contract_from_design_stage(sessions, monkeypatch):
    from app.core.contract_validator import ContractValidator

    spec = {"module": "app/item.py", "symbol_name": "item"}
    async with sessions() as session:
        session.add(PipelineStage(pipeline_id=1, name=StageName.DESIGN, output_data={"interface_specs": [spec]}))
        await session.commit()

    file = {"file_path": "backend/app/item.py", "content": "def item(): pass\n"}
    generate = AsyncMock(return_value={"success": True, "files": [file]})
    monkeypatch.setattr(code_generation_service, "generate_and_fix", generate)
    contract = Mock(return_value=["signature rejected"])
    monkeypatch.setattr(ContractValidator, "validate_code_against_contract", contract)
    response = await PipelineService._trigger_coding_phase(1)
    assert not response["success"]
    assert generate.call_args.kwargs["design_output"]["interface_specs"] == [spec]
    contract.assert_called_once_with([file], [spec])


@pytest.mark.parametrize("layer", ["defense", "regression", "new_tests"])
async def test_missing_layer_directory_is_an_error(tmp_path, layer):
    run_layer = getattr(LayeredTestRunner, f"_run_{layer}_layer")
    result = await run_layer(tmp_path, None, 20)
    assert not result.passed
    assert (result.status, result.error_type) == ("ERROR", "path_error")


@pytest.mark.parametrize("body, expected", [
    ("def test_broken(:\n    pass\n", ("ERROR", "collection_error")),
    ("import pytest\n@pytest.mark.skip\ndef test_skipped(): pass\n", ("SKIPPED", "no_tests_passed")),
    ("def test_failure():\n    assert False\n", ("FAIL", "test_failure")),
])
async def test_regression_uses_real_pytest_results(tmp_path, body, expected):
    directory = tmp_path / "backend" / "tests" / "unit"
    directory.mkdir(parents=True)
    (directory / "test_regression.py").write_text(body)
    result = await LayeredTestRunner._run_regression_layer(tmp_path, None, 30)
    assert not result.passed
    assert (result.status, result.error_type) == expected


async def test_nonzero_exit_with_no_failed_nodes_is_an_error(tmp_path, monkeypatch):
    from app.service.test_runner import TestRunnerService

    (tmp_path / "backend" / "tests").mkdir(parents=True)
    monkeypatch.setattr(TestRunnerService, "run_tests", AsyncMock(return_value={
        "success": False, "summary": "pytest interrupted", "exit_code": 3, "failed_tests": [],
    }))
    assert (await LayeredTestRunner._run_regression_layer(tmp_path, None, 10)).status == "ERROR"


async def test_both_entrypoints_protect_baseline_and_integrity_detects_drift(workspace):
    root, files, sandbox = workspace
    defense = "backend/tests/unit/defense/test_checks.py"
    baseline = "backend/tests/unit/test_regression.py"
    for path in (defense, baseline):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("def test_protected(): pass\n", encoding="utf-8")
    sandbox.protected_baseline = await sandbox_manager.protected_snapshot(1)
    assert await PipelineService._check_defense_modifications(1, files) == []
    assert not (await files.write_file(defense, "changed"))["success"]
    assert not await sandbox_manager.write_file(1, baseline, "changed")
    assert not await sandbox_manager.write_file(1, "backend/app/../tests/unit/defense/test_checks.py", "changed")
    assert set(await PipelineService._check_defense_modifications(1, files)) == {defense, baseline}
    assert (root / defense).read_text() == "def test_protected(): pass\n"
    sandbox.write_violations.clear()
    (root / defense).unlink()
    (root / baseline).write_text("changed")
    assert set(await PipelineService._check_defense_modifications(1, files)) == {defense, baseline}


def git(directory: Path, *args):
    return subprocess.run(["git", "-C", str(directory), *args], check=True, capture_output=True).stdout


async def test_delivery_uses_base_and_final_repair_bytes_and_pr_failure_is_retryable(
    workspace, sessions, tmp_path, monkeypatch,
):
    root, files, sandbox = workspace
    baseline = "backend/app/item.py"
    repair = "backend/app/repaired.py"
    untouched = "backend/app/untouched.py"
    for path, code in ((baseline, "item = 1\n"), (untouched, "untouched = True\n")):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(code.encode())
    git(root, "init", "-b", "main")
    git(root, "add", ".")
    git(root, "-c", "user.name=Audit", "-c", "user.email=audit@example.test", "commit", "-m", "baseline")
    sandbox.baseline_commit = git(root, "rev-parse", "HEAD").decode().strip()
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare", "-b", "main")
    git(root, "push", str(remote), "main")

    await files.write_file(baseline, "item = 2\n")
    await files.write_file(repair, "repaired = True\n")
    await write_generated_tests([{
        "file_path": "backend/tests/ai_generated/test_item.py", "content": "def test_item(): pass\n",
    }], files)
    tested = sandbox_manager.change_manifest(1)
    prepare = DeliveryHandler._prepare_commit
    monkeypatch.setattr(DeliveryHandler, "_prepare_commit", staticmethod(
        lambda tmp, url, *args: prepare(tmp, str(remote), *args)
    ))
    monkeypatch.setattr(delivery_module.PRGeneratorService, "generate_pr_description",
                        AsyncMock(return_value="verified files"))
    pr = AsyncMock(side_effect=[
        SimpleNamespace(success=False, pr_url=None, error="503"),
        SimpleNamespace(success=True, pr_url="https://example.test/pulls/1", error=None),
    ])
    github = AsyncMock()
    github.__aenter__.return_value = SimpleNamespace(create_pull_request=pr)
    monkeypatch.setattr(delivery_module, "GitHubProviderService", lambda: github)
    monkeypatch.setattr(sandbox_manager, "stop", AsyncMock(return_value=True))

    async with sessions() as session:
        pipeline = await session.get(Pipeline, 1)
        pipeline.current_stage, pipeline.status = StageName.CODE_REVIEW, PipelineStatus.PAUSED
        session.add_all([
            PipelineStage(pipeline_id=1, name=StageName.CODING, output_data={"modified_files": [baseline]}),
            PipelineStage(pipeline_id=1, name=StageName.UNIT_TESTING,
                          output_data={"testing_result": {
                              "test_run_success": True, "change_manifest": tested,
                              "baseline_commit": sandbox.baseline_commit,
                          }}),
            PipelineStage(pipeline_id=1, name=StageName.CODE_REVIEW, status=StageStatus.RUNNING),
        ])
        await session.commit()

    async with sessions() as session:
        failure = await PipelineService.approve_code_review(1, True, True, "", session)
    assert failure["status"] == PipelineStatus.PAUSED.value
    assert not failure["success"] and failure["data"]["retryable"]
    branch = failure["git_branch"]
    commit = failure["commit_hash"]
    assert git(remote, "show", f"{branch}:{untouched}") == b"untouched = True\n"
    assert git(remote, "diff", "--name-only", sandbox.baseline_commit, branch).decode().splitlines() == [
        entry["file_path"] for entry in tested
    ]
    for entry in tested:
        assert content_hash(git(remote, "show", f"{branch}:{entry['file_path']}").decode()) == entry["new_hash"]

    async with sessions() as session:
        pipeline = await session.get(Pipeline, 1)
        assert pipeline.current_stage == StageName.CODE_REVIEW
        assert pipeline.status == PipelineStatus.PAUSED
        result = await PipelineService.approve_code_review(1, True, True, "", session)
    assert result["success"] and result["commit_hash"] == commit
    assert pr.await_count == 2
    assert pr.await_args_list[0].kwargs["head_branch"] == pr.await_args_list[1].kwargs["head_branch"]
    async with sessions() as session:
        delivery = await PipelineStageRepository.get_by_pipeline_and_name(1, StageName.DELIVERY, session)
        assert delivery.status == StageStatus.SUCCESS


async def test_retry_both_runs_both_branches_before_common_gate(workspace, sessions, monkeypatch):
    _, files, _ = workspace
    await files.write_file("app/old.py", "old = True\n")
    await files.write_file("tests/ai_generated/test_old.py", "def test_old(): pass\n")
    async with sessions() as session:
        pipeline = await session.get(Pipeline, 1)
        pipeline.status, pipeline.current_stage = PipelineStatus.PAUSED, StageName.CODE_REVIEW
        session.add(PipelineStage(pipeline_id=1, name=StageName.UNIT_TESTING, output_data={"testing_result": {}}))
        await session.commit()

    started = set()
    completed = set()
    ready = asyncio.Event()

    async def branch(kind, feedback):
        assert feedback == "rewrite both"
        started.add(kind)
        if len(started) == 2:
            ready.set()
        await asyncio.wait_for(ready.wait(), timeout=5)
        completed.add(kind)
        return {"success": True}

    async def gate(pipeline_id):
        assert completed == {"coding", "testing"}
        assert sandbox_manager.change_manifest(1) == []
        return {"success": False, "test_run_success": False, "error": "defense failed"}

    async def coding(pipeline_id, error_context):
        return await branch("coding", error_context)

    async def testing(pipeline_id, error_context):
        return await branch("testing", error_context)

    monkeypatch.setattr(PipelineService, "_trigger_coding_phase", coding)
    monkeypatch.setattr(PipelineService, "_trigger_testing_phase", testing)
    monkeypatch.setattr(PipelineService, "_run_tests_after_gather", gate)
    monkeypatch.setattr(PipelineService, "_generate_ai_review_report", AsyncMock(return_value={}))
    async with sessions() as session:
        response = await PipelineService.approve_code_review(1, False, False, "rewrite both", session)
        assert response["data"]["action"] == "retry_both"
    await PipelineService._running_tasks[1]
    async with sessions() as session:
        pipeline = await session.get(Pipeline, 1)
        assert (pipeline.status, pipeline.current_stage) == (PipelineStatus.PAUSED, StageName.CODE_REVIEW)
        response = await PipelineService.approve_code_review(1, True, True, "", session)
        assert not response["success"]


async def test_tool_context_keeps_two_concurrent_runs_isolated(monkeypatch):
    from app.agents.architect import architect_agent

    def make_tools(project_path, file_service, pipeline_id, agent_role=None):
        return SimpleNamespace(file_service=file_service, pipeline_id=pipeline_id)

    monkeypatch.setattr("app.agents.tool_agent.get_agent_tools", make_tools)
    ready = asyncio.Event()

    async def run(pipeline_id):
        with architect_agent.tool_context(f"sandbox-{pipeline_id}"):
            tools = architect_agent._get_agent_tools("project", pipeline_id)
            if pipeline_id == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=5)
            assert architect_agent._agent_tools is tools
            assert architect_agent._get_agent_tools("project", pipeline_id) is tools
            return tools.file_service

    assert await asyncio.gather(run(1), run(2)) == ["sandbox-1", "sandbox-2"]
    assert architect_agent._agent_tools is None


async def seed_gate_stages(sessions, files, design, code_path, code):
    write = await files.write_file(code_path, code)
    assert write["success"]
    written = await write_generated_tests([{
        "file_path": "backend/tests/ai_generated/test_item.py",
        "content": "from app.item import value\n\ndef test_value():\n    assert value() == 1\n",
    }], files)
    async with sessions() as session:
        session.add_all([
            PipelineStage(pipeline_id=1, name=StageName.DESIGN, output_data=design),
            PipelineStage(pipeline_id=1, name=StageName.CODING,
                          output_data={"files": [{"file_path": code_path, "content": "stale Agent output"}]}),
            PipelineStage(pipeline_id=1, name=StageName.UNIT_TESTING,
                          output_data={"testing_result": {"test_files": written}}),
        ])
        await session.commit()


async def test_pre_test_contract_blocks_lost_module_exports(workspace, sessions, monkeypatch):
    _, files, _ = workspace
    run = AsyncMock()
    monkeypatch.setattr(LayeredTestRunner, "run", run)
    await seed_gate_stages(
        sessions, files, {}, "backend/app/core/database.py",
        "# def get_session\nasync def private():\n    def get_session():\n        pass\n",
    )
    result = await PipelineService._run_tests_after_gather(1)
    assert not result["success"]
    assert "missing public function get_session" in result["error"]
    run.assert_not_awaited()


def test_return_field_and_import_checks_use_the_declared_module():
    from app.core.contract_checker import check_contract_before_test

    spec = {"module": "app.item", "symbol_name": "value", "return_fields": [{"name": "expected"}]}
    code = {
        "backend/app/other.py": "def value(): return {'expected': 1}",
        "backend/app/item.py": "def value(): return {'actual': 1}",
    }
    report = check_contract_before_test({"interface_specs": [spec]}, code)
    assert report["type"] == "return_field_mismatch"
    code["backend/app/item.py"] = code["backend/app/other.py"]
    report = check_contract_before_test({"interface_specs": [spec]}, code, {
        "test_item.py": "from app.other import value",
    })
    assert report["type"] == "test_import_violation"


@pytest.mark.parametrize("failed_layer", ["defense", "regression"])
async def test_protected_layer_failure_goes_to_review_without_auto_repair(workspace, sessions, monkeypatch, failed_layer):
    from app.service.layered_test_runner import LayeredTestResult, LayerResult
    from app.service.repair_service import repair_service

    _, files, _ = workspace
    await seed_gate_stages(sessions, files, {}, "backend/app/item.py", "def value(): return 1\n")
    repair = AsyncMock()
    monkeypatch.setattr(repair_service, "start_repair", repair)
    cause = f"{failed_layer}_broken"
    monkeypatch.setattr(LayeredTestRunner, "run", AsyncMock(return_value=LayeredTestResult(
        False, [LayerResult(failed_layer, False, "assertion failed")], failure_cause=cause,
    )))
    result = await PipelineService._run_tests_after_gather(1)
    assert result["failure_cause"] == cause
    assert not result["test_run_success"] and result["requires_user_decision"]
    repair.assert_not_awaited()


async def test_repair_restarts_all_real_layers_and_freezes_the_repaired_manifest(workspace, sessions, monkeypatch):
    from app.service.repair_service import repair_service

    root, files, sandbox = workspace
    for path in ("backend/tests/unit/defense/test_defense.py", "backend/tests/unit/test_regression.py"):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("def test_baseline():\n    assert True\n")
    sandbox.protected_baseline = await sandbox_manager.protected_snapshot(1)
    design = {"interface_specs": [{"module": "app/item.py", "symbol_name": "value", "signature": "def value()"}]}
    await seed_gate_stages(sessions, files, design, "backend/app/item.py", "def value(): return 0\n")

    local_runner = LayeredTestRunner.run
    checked = []

    async def run_on_local_workspace(workspace_path, changes, *, file_service):
        report = await local_runner(str(root), changes)
        checked.append([(layer.layer, layer.passed) for layer in report.layers])
        return report

    async def repair(**kwargs):
        assert kwargs["code_files"][0]["content"] == "def value(): return 0\n"
        await files.write_file("app/extra.py", "def helper(): return 1\n", expected_hash=None)
        result = await files.write_file(
            "app/item.py", "from app.extra import helper\ndef value(): return helper()\n",
            expected_hash=content_hash("def value(): return 0\n"),
        )
        assert result["success"]
        return {"success": True, "test_run_success": True}

    monkeypatch.setattr(LayeredTestRunner, "run", run_on_local_workspace)
    monkeypatch.setattr(repair_service, "start_repair", repair)
    result = await PipelineService._run_tests_after_gather(1)
    assert result["test_run_success"]
    assert checked == [
        [("defense", True), ("regression", True), ("new_tests", False)],
        [("defense", True), ("regression", True), ("new_tests", True)],
    ]
    assert result["change_manifest"] == sandbox_manager.change_manifest(1)
    assert "backend/app/extra.py" in {change["file_path"] for change in result["change_manifest"]}


async def test_codegen_token_totals_are_isolated_across_overlapping_calls(monkeypatch):
    service = CodeGenerationService()
    ready = asyncio.Event()

    async def model(pipeline_id, **kwargs):
        if pipeline_id == 2:
            ready.set()
        await asyncio.wait_for(ready.wait(), timeout=5)
        return {"success": True, "input_tokens": pipeline_id * 3, "output_tokens": pipeline_id * 4}

    monkeypatch.setattr(service, "_call_coder_agent", model)
    one, two = await asyncio.gather(
        service.generate_and_fix({}, pipeline_id=1),
        service.generate_and_fix({}, pipeline_id=2),
    )
    assert (one["input_tokens"], one["output_tokens"]) == (3, 4)
    assert (two["input_tokens"], two["output_tokens"]) == (6, 8)


async def test_blocked_generation_write_routes_to_manual_review(workspace, sessions, monkeypatch):
    root, files, _ = workspace
    path = "backend/tests/unit/test_baseline.py"
    baseline = root / path
    baseline.parent.mkdir(parents=True, exist_ok=True)
    baseline.write_bytes(b"def test_baseline(): pass\n")
    sandbox_manager.get_info(1).protected_baseline = await sandbox_manager.protected_snapshot(1)
    await seed_gate_stages(sessions, files, {}, "backend/app/item.py", "def value(): return 1\n")

    async def blocked_coder(pipeline_id, error_context):
        receipt = await files.write_file(path, "def test_unapproved(): pass\n")
        assert receipt["blocked"] is True
        return {"success": False, "message": receipt["error"]}

    runner = AsyncMock()
    monkeypatch.setattr(PipelineService, "_trigger_coding_phase", blocked_coder)
    monkeypatch.setattr(PipelineService, "_generate_ai_review_report", AsyncMock(return_value={}))
    monkeypatch.setattr(LayeredTestRunner, "run", runner)
    result = await PipelineService._run_coding_task_background(1, redo_coding=True, redo_testing=False)
    assert result["requires_user_decision"]
    assert result["protected_layer"] == "defense"
    assert result["blocked_writes"] == [path]
    assert baseline.read_bytes() == b"def test_baseline(): pass\n"
    runner.assert_not_awaited()

    async with sessions() as session:
        pipeline = await session.get(Pipeline, 1)
        testing = await PipelineStageRepository.get_by_pipeline_and_name(1, StageName.UNIT_TESTING, session)
        assert pipeline.status == PipelineStatus.PAUSED
        assert pipeline.current_stage == StageName.CODE_REVIEW
        assert testing.status == StageStatus.FAILED
        assert testing.output_data["testing_result"]["blocked_writes"] == [path]


async def test_tester_protected_target_records_block_without_writing(workspace, monkeypatch):
    root, _, sandbox = workspace
    path = "backend/tests/unit/test_baseline.py"
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"baseline")
    monkeypatch.setattr(test_agent, "generate_tests", AsyncMock(return_value={
        "success": True, "output": {"test_files": [{"file_path": path, "content": "replacement"}]},
    }))

    result = await TestingHandler().execute(StageContext(1, None))

    assert not result.success
    assert result.output_data["blocked_writes"] == [path]
    assert sandbox.write_violations == {path}
    assert target.read_bytes() == b"baseline"
