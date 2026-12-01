"""Offline Harness comparison and tool-loop regression coverage."""

import asyncio
import copy
import json
from time import perf_counter
from types import SimpleNamespace

import litellm
import pytest

from app.agents.context_compaction import compact_history
from app.agents.llm_providers import get_cached_tokens
from app.agents.token_budget_allocator import ConversationBudget
from app.agents.tool_agent import ToolUsingAgent
from app.agents.tools import AgentTools
from app.core.config import settings
from app.core.harness_trajectory import active_trajectories, summarize_trajectories
from app.service.sandbox_workspace import content_hash


class Agent(ToolUsingAgent):
    system_prompt = "system"

    def build_user_prompt(self, state):
        return "user"

    def parse_output(self, response):
        return json.loads(response)

    def validate_output(self, output):
        return output


def call(name, serial, arguments):
    return SimpleNamespace(id=f"call_{serial}", type="function", function=SimpleNamespace(
        name=name, arguments=arguments if isinstance(arguments, str) else json.dumps(arguments)
    ))


def response(calls=None, content=None, prompt_tokens=0, cached_tokens=0):
    usage = SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=5,
                            prompt_tokens_details={"cached_tokens": cached_tokens})
    return SimpleNamespace(usage=usage, choices=[
        SimpleNamespace(message=SimpleNamespace(tool_calls=calls, content=content))
    ])


class ProbeTools:
    tool_definitions = [
        {"function": {"name": name}} for name in ("read_file", "write_file", "run_check")
    ]

    def __init__(self):
        self.active_reads = 0
        self.read_waves = 0
        self.peak_reads = 0
        self.written = False
        self.checked = False
        self.closed_loop = False

    async def execute_tool(self, name, arguments, pipeline_id):
        if name == "read_file":
            assert not self.written
            self.read_waves += int(self.active_reads == 0)
            self.active_reads += 1
            self.peak_reads = max(self.peak_reads, self.active_reads)
            await asyncio.sleep(0)
            self.active_reads -= 1
            return json.dumps({"file": arguments["file_path"], "lines": "fixture result " * 31})
        assert self.active_reads == 0
        if name == "write_file":
            if not self.checked:
                self.written = True
                return '{"success": true}'
            self.closed_loop = True
            return '{"success": true}'
        self.checked = True
        return json.dumps({"success": self.closed_loop, "diagnostics_checked": True,
                           "diagnostics": [] if self.closed_loop else [{"code": "E1"}]})


class ScriptedProvider:
    """Count reusable serialized input with a deterministic cache model."""

    def __init__(self):
        self.requests = []
        self.contexts = []

    async def __call__(self, **params):
        messages = params["messages"]
        if params["tools"]:
            assert all(msg["role"] != "user" for msg in messages[2:])
        for index, msg in enumerate(messages):
            if msg.get("tool_calls"):
                ids = [tool["id"] for tool in msg["tool_calls"]]
                assert ids == [frame["tool_call_id"] for frame in messages[index + 1:index + 1 + len(ids)]]
        wire = [json.dumps(params["tools"], sort_keys=True)] + [json.dumps(m, sort_keys=True) for m in messages]
        reusable = 0
        if self.requests:
            for current, previous in zip(wire, self.requests[-1]):
                if current != previous:
                    break
                reusable += len(current)
        self.requests.append(wire)
        self.contexts.append(copy.deepcopy(messages))
        size = sum(map(len, wire))
        step = len(self.requests) - 1
        if params["tool_choice"] == "none":
            return response(content='{"completed": false}', prompt_tokens=size // 3, cached_tokens=reusable // 3)
        if step < 12:
            calls = [call("read_file", step * 2 + slot, {"file_path": f"area{step}_{slot}.py"}) for slot in (0, 1)]
        elif step == 12:
            calls = [call("write_file", 24, {}), call("run_check", 25, {})]
        elif step == 13:
            assert json.loads(messages[-1]["content"])["diagnostics"][0]["code"] == "E1"
            calls = [call("write_file", 26, {}), call("run_check", 27, {})]
        else:
            return response(content='{"completed": true}', prompt_tokens=size // 3, cached_tokens=reusable // 3)
        return response(calls, prompt_tokens=size // 3, cached_tokens=reusable // 3)


async def run_v1(provider, tools):
    """Model the original ten tool rounds with serial dispatch and an uncached final prompt."""
    started = perf_counter()
    messages = [{"role": "system", "content": "system"}, {"role": "user", "content": "user"}]
    calls_count = 0
    input_tokens = cached_tokens = 0
    for _ in range(10):
        reply = await provider(messages=messages, tools=tools.tool_definitions, tool_choice="auto", max_tokens=1000)
        input_tokens += reply.usage.prompt_tokens
        cached_tokens += get_cached_tokens(reply.usage)
        calls = reply.choices[0].message.tool_calls
        messages.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": item.id, "type": item.type, "function": vars(item.function)} for item in calls
        ]})
        for item in calls:
            raw = await tools.execute_tool(item.function.name, json.loads(item.function.arguments), 0)
            messages.append({"role": "tool", "content": raw, "tool_call_id": item.id})
            calls_count += 1
    messages.append({"role": "user", "content": "Return final output after hitting ten tool rounds."})
    final = await provider(messages=messages, tools=[], tool_choice="none", max_tokens=8192)
    return {"completed": json.loads(final.choices[0].message.content)["completed"],
            "tool_calls_count": calls_count, "parallel_read_batches": 0, "compaction_count": 0,
            "diagnostics_runs": 0, "cached_tokens": cached_tokens + get_cached_tokens(final.usage),
            "input_tokens": input_tokens + final.usage.prompt_tokens, "first_pass_success": None,
            "peak_reads": tools.peak_reads, "read_waves": tools.read_waves,
            "wall_time_ms": round((perf_counter() - started) * 1000)}


@pytest.mark.asyncio
async def test_offline_v1_v2_comparison(monkeypatch):
    v1_tools = ProbeTools()
    old = await run_v1(ScriptedProvider(), v1_tools)
    tools = ProbeTools()
    provider = ScriptedProvider()
    agent = Agent()
    monkeypatch.setattr(agent, "_get_agent_tools", lambda *_: tools)
    monkeypatch.setattr(litellm, "acompletion", provider)
    monkeypatch.setattr(settings, "HARNESS_CONTEXT_CHARS", 7500)
    monkeypatch.setattr(settings, "HARNESS_CONTEXT_TOKENS", 20000)
    monkeypatch.setattr(settings, "HARNESS_CONTEXT_KEEP_ROUNDS", 2)

    traces = []
    token = active_trajectories.set(traces)
    try:
        result = await agent.execute(0, "CODING")
    finally:
        active_trajectories.reset(token)
    trace = result["harness_trajectory"]
    new = {**trace, **result["output"], "peak_reads": tools.peak_reads, "read_waves": tools.read_waves}
    print("HARNESS_BENCHMARK=" + json.dumps({"v1": old, "v2": new}, sort_keys=True))
    assert not old["completed"] and old["tool_calls_count"] == 20 and old["peak_reads"] == 1
    assert result["success"] and new["completed"] and tools.closed_loop
    assert new["tool_calls_count"] == 28 and new["parallel_read_batches"] == 12 and new["peak_reads"] == 2
    assert new["read_waves"] == 12 < old["read_waves"]
    assert new["diagnostics_runs"] == 2 and new["first_pass_success"] is False
    assert new["compaction_count"] > 0 and new["cached_tokens"] > 0
    assert new["cached_tokens"] <= new["input_tokens"]
    assert traces == [trace]
    assert summarize_trajectories(traces)["first_pass_successes"] == 0
    prefix = provider.contexts[0][:2]
    assert all(context[:2] == prefix for context in provider.contexts)
    assert all(req[0] == provider.requests[0][0] for req in provider.requests)
    assert '"compacted":true' in provider.contexts[-1][3]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["no_progress", "tool_budget"])
async def test_guard_preserves_tool_protocol_and_response_budget(monkeypatch, mode):
    calls_seen = []
    responses = []
    tool = ProbeTools()
    agent = Agent()
    monkeypatch.setattr(agent, "_get_agent_tools", lambda *_: tool)
    monkeypatch.setattr(settings, "HARNESS_MAX_TOOL_CALLS", 2 if mode == "tool_budget" else 32)
    monkeypatch.setattr(settings, "HARNESS_NO_PROGRESS_ROUNDS", 2)
    read = {"file_path": "a.py"}

    async def model(**params):
        calls_seen.append(params)
        if params["tool_choice"] == "none":
            responses.extend(m for m in params["messages"] if m["role"] == "tool")
            return response(content="{}")
        count = len(calls_seen) * 10
        return response([call("read_file", count, read), call("write_file", count + 1, "{"),
                         call("unknown", count + 2, {})])

    monkeypatch.setattr(litellm, "acompletion", model)
    result = await agent._call_llm_with_tools("system", "user", ".", max_tokens=3072)
    assert result["stop_reason"] == mode
    assert all(params["max_tokens"] == 3072 for params in calls_seen)
    assert len(responses) == (3 if mode == "tool_budget" else 9)
    assert json.loads(responses[1]["content"])["success"] is False
    assert json.loads(responses[-1]["content"])["harness_status"]["stop_reason"] == mode


def test_compaction_reuses_active_prefix_and_preserves_recent_complete_turns():
    prefix = [{"role": "system", "content": "system"}, {"role": "user", "content": "user"}]
    messages = list(prefix)
    for idx in range(5):
        messages.extend([
            {"role": "assistant", "tool_calls": [{"id": str(idx), "function": {"name": "read_file"}}]},
            {"role": "tool", "tool_call_id": str(idx), "content": json.dumps({
                "file": f"file{idx}.py", "read_token": "token", "lines": "a" * 4000
            })},
        ])
    small = compact_history(messages, 2)
    assert small[:2] == prefix and small[-4:] == messages[-4:]
    assert "a" * 4000 in messages[3]["content"]
    assert json.loads(small[3]["content"])["read_token"] == "token"
    assert compact_history(small, 2) is small
    assert ConversationBudget(100000, 10, []).exceeded(messages)
    assert not ConversationBudget(100000, 20000, []).exceeded(messages)


@pytest.mark.parametrize("usage, expected", [
    (None, 0), ({"cached_tokens": 10, "cache_read_tokens": 10}, 10),
    (SimpleNamespace(cache_read_input_tokens=23), 23),
    ({"prompt_tokens_details": {"cached_tokens": 42}}, 42),
])
def test_normalize_provider_cache_usage(usage, expected):
    assert get_cached_tokens(usage) == expected


class VerifiedWorkspace:
    pipeline_id = 22

    def __init__(self):
        self.files = {"backend/example.py": "value = 1\n"}
        self.blocked = set()

    async def read_file(self, path):
        if not path.startswith("backend/"):
            path = f"backend/{path}"
        content = self.files.get(path)
        return SimpleNamespace(exists=content is not None, content=content, error=None)

    async def write_file(self, path, content, *, expected_hash):
        from app.service.sandbox_workspace import is_read_only
        if is_read_only(path):
            self.blocked.add(path)
            return {"success": False, "blocked": True}
        before = self.files.get(path)
        old_hash = content_hash(before) if before is not None else None
        if expected_hash != old_hash:
            return {"success": False, "error": "stale hash"}
        self.files[path] = content
        return {"success": True, "file_path": path, "old_hash": old_hash, "new_hash": content_hash(content)}


@pytest.mark.asyncio
async def test_coder_tool_gate_and_write_diagnostics():
    workspace = VerifiedWorkspace()
    tools = AgentTools("/workspace/backend", workspace, agent_role="coder")

    async def run(name, **kwargs):
        return json.loads(await tools.execute_tool(name, kwargs))

    blocked = await run("write_file", file_path="tests/regression/test_api.py", content="pass", expected_hash=None)
    assert blocked["blocked"] and workspace.blocked == {"backend/tests/regression/test_api.py"}
    assert not (await run("write_file", file_path="tests/ai_generated/test_api.py", content="pass", expected_hash=None))["success"]
    assert not (await run("write_file", file_path="../escape.py", content="pass", expected_hash=None))["success"]

    malformed = await run("code_apply", file_path="example.py", search_block="value = 1", replace_block="return 1")
    assert malformed["diagnostics"][0]["source"] == "compile"
    assert "outside function" in malformed["diagnostics"][0]["message"]
    assert workspace.files["backend/example.py"] == "value = 1\n"

    token = (await run("read_file", file_path="example.py"))["read_token"]
    update = await run("code_apply", file_path="example.py", search_block="value = 1", replace_block="value = 2")
    assert update["written"] and update["new_hash"] == content_hash("value = 2\n")
    stale = await run("write_file", file_path="example.py", expected_hash=token, content="value = 3")
    assert stale == {"success": False, "error": "stale hash"}
    check = await run("run_check", kind="syntax", file_path="example.py")
    assert check == {"success": True, "diagnostics_checked": True, "diagnostics": [], "source": "python"}


@pytest.mark.asyncio
async def test_coder_normal_entry_returns_verified_tool_write_without_duplicate_patch(monkeypatch):
    from app.agents.coder import CoderAgent
    from app.core import sse_log_buffer

    workspace = VerifiedWorkspace()
    monkeypatch.setattr(sse_log_buffer, "_log_buffers", {})
    coder = CoderAgent()
    monkeypatch.setattr(coder, "build_user_prompt", lambda _: "Change example.py")
    step = 0

    async def model(**params):
        nonlocal step
        step += 1
        if step == 1:
            return response([call("code_apply", step, {
                "file_path": "example.py", "search_block": "value = 1", "replace_block": "value = 2",
            })])
        return response(content='{"summary":"Updated example.py","files":[]}')

    monkeypatch.setattr(litellm, "acompletion", model)
    result = await coder.generate_code({}, pipeline_id=22, file_service=workspace)
    assert result["success"], result.get("error")
    assert result["output"]["files"][0]["content"] == "value = 2\n"
    assert result["tool_written_files"] == result["output"]["files"]
    assert result["harness_trajectory"]["first_pass_success"] is True


@pytest.mark.asyncio
async def test_inline_pytest_uses_contract_manifest_and_protected_snapshot(monkeypatch):
    from unittest.mock import AsyncMock

    from app.service.sandbox_manager import sandbox_manager
    from app.utils import test_execution

    workspace = VerifiedWorkspace()
    test_path = "backend/tests/ai_generated/test_example.py"
    code_path = "backend/example.py"
    workspace.files[test_path] = "def test_example():\n    assert True\n"
    protected = {"backend/tests/regression/test_fixed.py": "sha"}
    info = SimpleNamespace(protected_baseline=protected, write_violations=set())
    monkeypatch.setattr(sandbox_manager, "get_info", lambda _: info)
    monkeypatch.setattr(sandbox_manager, "protected_snapshot", AsyncMock(return_value=protected))
    manifest = [{"file_path": file, "new_hash": content_hash(workspace.files[file])}
                for file in (test_path, code_path)]
    monkeypatch.setattr(sandbox_manager, "change_manifest", lambda _: manifest)
    runner = AsyncMock(return_value={"success": True, "passed": 1})
    monkeypatch.setattr(test_execution, "run_pytest_in_sandbox", runner)
    tools = AgentTools("/workspace/backend", workspace, agent_role="coder")
    tools.interface_specs = [{"module": "example.py", "symbol_name": "expected", "signature": "def expected()"}]
    blocked = await tools.run_check("test")
    assert blocked["contract_check"]["success"] is False
    runner.assert_not_awaited()

    tools.interface_specs = []
    assert (await tools.run_check("test"))["success"]
    runner.assert_awaited_once_with(pipeline_id=22, test_path=[test_path], timeout=120, bound_container_time=True)
    info.write_violations.add("backend/tests/regression/test_fixed.py")
    with pytest.raises(ValueError, match="Protected workspace"):
        await tools.run_check("test")
    assert runner.await_count == 1
