"""Per-run metrics and a task-local sink used by pipeline stages."""

from contextvars import ContextVar
from dataclasses import asdict, dataclass
from time import perf_counter
from typing import Iterable


@dataclass
class HarnessTrajectory:
    tool_calls_count: int = 0
    parallel_read_batches: int = 0
    compaction_count: int = 0
    diagnostics_runs: int = 0
    cached_tokens: int = 0
    input_tokens: int = 0
    wall_time_ms: int = 0
    first_pass_success: bool | None = None

    def check(self, passed: bool) -> None:
        self.diagnostics_runs += 1
        if self.first_pass_success is None:
            self.first_pass_success = passed

    def finish(self, started: float) -> dict:
        self.wall_time_ms = round((perf_counter() - started) * 1000)
        result = asdict(self)
        sink = active_trajectories.get()
        if sink is not None:
            sink.append(result)
        return result


active_trajectories: ContextVar[list[dict] | None] = ContextVar("harness_trajectories", default=None)


def summarize_trajectories(records: Iterable[dict]) -> dict:
    summary = {key: 0 for key in asdict(HarnessTrajectory()) if key != "first_pass_success"}
    summary.update(runs=0, checked_runs=0, first_pass_successes=0)
    for record in records:
        summary["runs"] += record.get("runs", 1)
        first = record.get("first_pass_success")
        summary["checked_runs"] += record.get("checked_runs", int(first is not None))
        summary["first_pass_successes"] += record.get("first_pass_successes", int(first is True))
        for key in asdict(HarnessTrajectory()):
            if key != "first_pass_success":
                summary[key] += record.get(key, 0)
    return summary
