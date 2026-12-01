"""Run defense, regression and generated-test quality gates."""

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.service.sandbox_file_service import SandboxFileService
from app.service.sandbox_workspace import GENERATED_TESTS
from app.service.test_runner import TestRunnerService


class LayerStatus:
    """分层测试状态常量"""
    DEFENSE = "defense"
    REGRESSION = "regression"
    NEW_TESTS = "new_tests"


@dataclass
class LayerResult:
    layer: str              # defense | regression | new_tests
    passed: bool
    summary: str
    logs: str = ""
    failed_tests: List[str] = field(default_factory=list)
    error_type: Optional[str] = None
    status: str = ""

    def __post_init__(self) -> None:
        if not self.status:
            self.status = "PASS" if self.passed else "FAIL"


@dataclass
class LayeredTestResult:
    all_passed:    bool
    layers:        List[LayerResult]
    failure_cause: Optional[str] = None
    failed_tests: List[str] = field(default_factory=list)
    error_details: Dict[str, Any] = field(default_factory=dict)


class LayeredTestRunner:
    """
    三层测试策略（简化版）：
      Layer 1 - 防御性测试：跑 backend/tests/unit/defense/
      Layer 2 - 回归测试：跑 backend/tests 中的基线测试
      Layer 3 - 新测试：跑 backend/tests/ai_generated/
    """

    NEW_TESTS_DIR        = GENERATED_TESTS
    DEFENSE_TEST_DIR     = "backend/tests/unit/defense"
    REGRESSION_DIRS = ["backend/tests"]

    @classmethod
    async def run(
        cls,
        workspace_path: str,
        new_files: List[Dict[str, Any]],
        sandbox_port: Optional[int] = None,
        timeout: int = 120,
        file_service: Optional[SandboxFileService] = None,
    ) -> LayeredTestResult:
        ws = Path(workspace_path)
        layers = []
        for run_layer, failure in (
            (cls._run_defense_layer, "defense_broken"),
            (cls._run_regression_layer, "regression_broken"),
            (cls._run_new_tests_layer, "code_bug"),
        ):
            layer = await run_layer(ws, file_service, timeout)
            layers.append(layer)
            if not layer.passed:
                return LayeredTestResult(
                    all_passed=False, layers=layers, failure_cause=failure,
                    failed_tests=layer.failed_tests,
                    error_details={"layer": layer.layer, "message": layer.summary, "logs": layer.logs[:2000]},
                )
        return LayeredTestResult(all_passed=True, layers=layers)

    @classmethod
    async def _run_defense_layer(cls, ws, file_service, timeout) -> LayerResult:
        return await cls._run_layer("defense", ws, file_service, timeout, [cls.DEFENSE_TEST_DIR])

    @classmethod
    async def _run_regression_layer(cls, ws, file_service, timeout) -> LayerResult:
        return await cls._run_layer(
            "regression", ws, file_service, timeout, cls.REGRESSION_DIRS,
            ignore_paths=[cls.DEFENSE_TEST_DIR, cls.NEW_TESTS_DIR],
        )

    @classmethod
    async def _run_new_tests_layer(cls, ws, file_service, timeout) -> LayerResult:
        return await cls._run_layer("new_tests", ws, file_service, timeout, [cls.NEW_TESTS_DIR])

    @classmethod
    async def _run_layer(cls, layer, ws, file_service, timeout, paths, ignore_paths=()) -> LayerResult:
        results = []
        for path in paths:
            exists = await cls._check_path_exists(file_service, path, str(ws / path))
            if not exists:
                results.append(LayerResult(layer, False, f"Missing or unreadable test directory: {path}",
                                           error_type="path_error", status="ERROR"))
                continue
            if file_service is None:
                result = await TestRunnerService.run_tests(
                    str(ws), timeout=timeout, test_path=path, ignore_paths=list(ignore_paths)
                )
            else:
                result = await cls._run_tests_in_docker(file_service, path, timeout, ignore_paths)
            results.append(cls._classify(layer, result))

        if not results:
            return LayerResult(layer, False, "No test directories configured", error_type="path_error", status="ERROR")
        failed = next((result for result in results if not result.passed), None)
        if failed:
            return LayerResult(
                layer, False, failed.summary, "\n".join(r.logs for r in results),
                [test for result in results for test in result.failed_tests], failed.error_type, failed.status,
            )
        return LayerResult(layer, True, "; ".join(r.summary for r in results), "\n".join(r.logs for r in results))

    @staticmethod
    def _classify(layer: str, result: Dict[str, Any]) -> LayerResult:
        logs = result.get("logs", "")
        exit_code = result.get("exit_code")
        collection_error = bool(re.search(r"ERROR collecting|errors? during collection", logs, re.IGNORECASE))
        status = "ERROR"
        error_type = "execution_error"
        if collection_error:
            error_type = "collection_error"
        elif exit_code == 5 or (exit_code == 0 and not re.search(r"\b[1-9]\d* passed\b", logs)):
            status, error_type = "SKIPPED", "no_tests_passed"
        elif exit_code == 0 and result.get("success"):
            return LayerResult(layer, True, result["summary"], logs)
        elif exit_code == 1 and result.get("failed_tests"):
            status, error_type = "FAIL", "test_failure"

        return LayerResult(
            layer, False, f"{result['summary']} (pytest exit {exit_code})", logs,
            result.get("failed_tests", []), error_type, status,
        )

    @staticmethod
    async def _check_path_exists(file_service, relative_path: str, absolute_path: str) -> bool:
        if file_service is not None:
            return (await file_service.list_directory(relative_path)).get("success", False)
        return Path(absolute_path).is_dir()

    @staticmethod
    async def _run_tests_in_docker(file_service, path, timeout, ignore_paths=()) -> Dict[str, Any]:
        from app.service.sandbox_manager import sandbox_manager

        args = ["python", "-m", "pytest", path, "-p", "no:cacheprovider", "-v", "--tb=short", "--color=no"]
        args.extend(f"--ignore={ignored}" for ignored in ignore_paths)
        result = await sandbox_manager.exec(
            file_service.pipeline_id,
            "cd /workspace && PYTHONPATH=/workspace/backend " + shlex.join(args),
            timeout=timeout, unprivileged=True,
        )
        logs = result.stdout + "\n" + result.stderr
        summary = re.search(r"\d+ (?:passed|failed|errors?|skipped)", logs)
        return {
            "success": result.exit_code == 0, "exit_code": result.exit_code, "logs": logs,
            "summary": summary.group(0) if summary else (result.stderr or "pytest finished"),
            "failed_tests": re.findall(r"^FAILED\s+(\S+)", logs, re.MULTILINE),
        }
