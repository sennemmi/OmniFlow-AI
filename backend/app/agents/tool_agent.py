"""
支持工具调用的 Agent 基类

实现 ReAct 模式：
1. Agent 调用 LLM，可以请求使用工具
2. 系统执行工具，返回结果
3. Agent 基于工具结果继续思考或输出最终答案

支持的工具：
- glob: 查找文件
- grep: 搜索内容
- read_file: 读取文件（带 read_token）
"""

import asyncio
import copy
import hashlib
import json
from time import perf_counter
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Dict, Any, List, Optional, TypeVar, Generic
from abc import abstractmethod

from app.agents.base import LangGraphAgent
from app.agents.context_compaction import compact_history
from app.agents.llm_providers import get_cached_tokens, usage_value
from app.agents.token_budget_allocator import ConversationBudget
from app.core.harness_trajectory import HarnessTrajectory
from app.agents.tools import AgentTools, READ_ONLY_TOOLS, get_agent_tools
from app.core.config import settings

logger = logging.getLogger(__name__)

T = TypeVar('T')


class ToolUsingAgent(LangGraphAgent[T]):
    """
    支持工具调用的 Agent 基类

    特性：
    - 支持工具调用循环（ReAct 模式）
    - 自动处理 tool_calls 响应
    - 集成 Read Token 机制
    - 支持 Sandbox 模式（通过 file_service 操作容器内文件）
    """

    # 最大工具调用次数，防止无限循环
    MAX_TOOL_CALLS = 10

    def __init__(self, agent_name: str = "ToolUsingAgent"):
        super().__init__(agent_name=agent_name)
        self._tool_context = ContextVar(f"{agent_name}_tool_context", default=None)

    @contextmanager
    def tool_context(self, file_service=None):
        token = self._tool_context.set((file_service, {}))
        try:
            yield
        finally:
            self._tool_context.reset(token)

    @property
    def _agent_tools(self) -> Optional[AgentTools]:
        context = self._tool_context.get()
        return next(reversed(context[1].values()), None) if context else None

    def _get_agent_tools(self, project_path: str, pipeline_id: int = 0) -> AgentTools:
        context = self._tool_context.get()
        file_service, tools = context if context else (None, {})
        key = (project_path, pipeline_id)
        if key not in tools:
            tools[key] = get_agent_tools(
                project_path,
                file_service=file_service,
                pipeline_id=pipeline_id,
                agent_role={
                    "CoderAgent": "coder", "RepairerAgentWithTools": "repairer",
                    "ArchitectAgent": "architect",
                }.get(self.agent_name),
            )
        return tools[key]

    async def _call_llm_with_tools(
        self,
        system_prompt: str,
        user_prompt: str,
        project_path: str,
        pipeline_id: int = 0,
        temperature: float = 0.0,
        max_tokens: Optional[int] = None,
        max_retries: int = 3,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        import litellm

        started = perf_counter()
        trace = HarnessTrajectory()
        agent_tools = self._get_agent_tools(project_path, pipeline_id)
        tools = agent_tools.tool_definitions
        available = {tool["function"]["name"] for tool in tools}
        budget = ConversationBudget(settings.HARNESS_CONTEXT_CHARS, settings.HARNESS_CONTEXT_TOKENS, tools)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        tool_results = []
        seen = set()
        empty_retries = no_progress = apply_failures = output_tokens = 0
        stop_reason = None
        output_budget = max_tokens or settings.HARNESS_OUTPUT_TOKENS

        def result(content=None, **extra):
            return {
                "content": content,
                "input_tokens": trace.input_tokens,
                "output_tokens": output_tokens,
                "tool_calls": trace.tool_calls_count,
                "tool_results": tool_results,
                "harness_trajectory": trace.finish(started),
                **extra,
            }

        async def execute_call(call):
            name = call["function"]["name"]
            args = {}
            try:
                args = json.loads(call["function"]["arguments"])
                if not isinstance(args, dict):
                    raise ValueError("Tool arguments must be a JSON object")
                if name not in available:
                    raise ValueError(f"Tool is unavailable: {name}")
                raw = await agent_tools.execute_tool(name, dict(args), pipeline_id)
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = raw
            except Exception as exc:
                data = {"success": False, "error": str(exc)}
            success = not isinstance(data, dict) or data.get("success", "error" not in data)
            return {"tool": name, "arguments": args, "result": data, "success": success}

        while True:
            if budget.exceeded(messages):
                compacted = compact_history(messages, settings.HARNESS_CONTEXT_KEEP_ROUNDS)
                if compacted is not messages:
                    messages = compacted
                    trace.compaction_count += 1
            if budget.measure(messages)[1] + output_budget > settings.HARNESS_CONTEXT_WINDOW_TOKENS:
                fallback = self._build_output_from_tool_results(tool_results)
                if fallback is not None:
                    return result(fallback_output=fallback, error="context_overflow_with_fallback")
                return result(error="context length exceeded: protected prefix and recent rounds exceed budget")

            params = {
                "model": settings.llm_model,
                "messages": copy.deepcopy(messages),
                "tools": tools,
                "tool_choice": "none" if stop_reason else "auto",
                "temperature": temperature,
                "max_tokens": output_budget,
                "api_key": settings.llm_api_key,
                "api_base": settings.llm_api_base,
                "custom_llm_provider": "openai",
                "timeout": settings.HARNESS_LLM_TIMEOUT_SECONDS,
            }
            if response_format:
                params["response_format"] = response_format
            try:
                response = await litellm.acompletion(**params)
                usage = getattr(response, "usage", None)
                trace.input_tokens += usage_value(usage, "prompt_tokens", 0) or 0
                trace.cached_tokens += get_cached_tokens(usage)
                output_tokens += usage_value(usage, "completion_tokens", 0) or 0
                if not response.choices:
                    raise RuntimeError("LLM returned no choices")
                message = response.choices[0].message
            except Exception as exc:
                overflow = any(marker in str(exc).lower() for marker in (
                    "context length exceeded", "maximum context length", "choices': none",
                    "choices is none", "context window",
                ))
                if overflow or stop_reason:
                    fallback = self._build_output_from_tool_results(tool_results)
                    if fallback is not None:
                        return result(fallback_output=fallback, error="context_overflow_with_fallback")
                logger.error("[%s] Tool loop failed: %s", self.agent_name, exc)
                return result(error=str(exc))

            if stop_reason or not message.tool_calls:
                if message.content:
                    return result(message.content, stop_reason=stop_reason)
                if not stop_reason and empty_retries < max_retries:
                    empty_retries += 1
                    continue
                return result(message.content, stop_reason=stop_reason)

            remaining = settings.HARNESS_MAX_TOOL_CALLS - trace.tool_calls_count
            calls = [
                {"id": call.id, "type": call.type, "function": {
                    "name": call.function.name, "arguments": call.function.arguments,
                }}
                for call in message.tool_calls
            ]
            assistant = {"role": "assistant", "content": message.content or "", "tool_calls": calls}
            reasoning = getattr(message, "reasoning_content", None)
            if reasoning:
                assistant["reasoning_content"] = reasoning
            messages.append(assistant)
            executable = calls[:remaining]
            trace.tool_calls_count += len(executable)
            records = []
            index = 0
            while index < len(executable):
                end = index + 1
                if executable[index]["function"]["name"] in READ_ONLY_TOOLS:
                    while end < len(executable) and executable[end]["function"]["name"] in READ_ONLY_TOOLS:
                        end += 1
                if end - index > 1:
                    trace.parallel_read_batches += 1
                    records.extend(await asyncio.gather(*(execute_call(call) for call in executable[index:end])))
                else:
                    records.append(await execute_call(executable[index]))
                index = end

            progress = False
            responses = []
            for call, record in zip(executable, records):
                data = record["result"]
                if isinstance(data, dict) and data.get("diagnostics_checked"):
                    trace.check(data.get("check_passed", record["success"]))
                signature = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).digest()
                if record["success"] and signature not in seen and (
                    not isinstance(data, dict) or not data.get("written") or data.get("old_hash") != data.get("new_hash")
                ):
                    progress = True
                seen.add(signature)
                if record["tool"] == "code_apply":
                    apply_failures = 0 if record["success"] else apply_failures + 1
                tool_results.append(record)
                payload = dict(data) if isinstance(data, dict) else {"result": data}
                if apply_failures == 3 and record["tool"] == "code_apply":
                    payload["harness_status"] = "Use a fresh read or return a structured patch for staged application."
                responses.append((call["id"], payload))

            for call in calls[remaining:]:
                responses.append((call["id"], {"success": False, "error": "Tool budget exhausted"}))
            no_progress = 0 if progress else no_progress + 1
            if trace.tool_calls_count >= settings.HARNESS_MAX_TOOL_CALLS:
                stop_reason = "tool_budget"
            elif no_progress >= settings.HARNESS_NO_PROGRESS_ROUNDS:
                stop_reason = "no_progress"
            if stop_reason and responses:
                responses[-1][1]["harness_status"] = {"stop_reason": stop_reason, "next": "Return final output"}
            messages.extend(
                {"role": "tool", "content": json.dumps(data, ensure_ascii=False), "tool_call_id": call_id}
                for call_id, data in responses
            )

    async def execute(
        self,
        pipeline_id: int,
        stage_name: str,
        initial_state: Optional[Dict[str, Any]] = None,
        max_tokens: Optional[int] = None,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        state = initial_state or {}
        result = {}
        try:
            if self.agent_name in {"CoderAgent", "RepairerAgentWithTools"}:
                tools = self._get_agent_tools(state.get("project_path", "/workspace/backend"), pipeline_id)
                tools.interface_specs = state.get("design_output", {}).get("interface_specs") or (
                    state.get("fix_order", {}).get("interface_specs")
                )
            else:
                tools = None
            started = perf_counter()
            result = await self._call_llm_with_tools(
                system_prompt=self.system_prompt + (
                    "\nUse verified write tools in the sandbox. Review their diagnostics and use run_check "
                    "before returning JSON. Report tool edits in the summary. Return files: [] when all "
                    "edits were applied by tools. Put only unapplied changes in files."
                    if tools and tools._sandbox_mode else ""
                ),
                user_prompt=self.build_user_prompt(state),
                project_path=state.get("project_path", "/workspace/backend"),
                pipeline_id=pipeline_id,
                max_tokens=max_tokens,
                response_format=response_format,
            )

            injected = {}
            for record in result["tool_results"]:
                data = record["result"]
                if record["tool"] == "read_file" and isinstance(data, dict) and data.get("lines"):
                    path = record["arguments"].get("file_path", "").replace("\\", "/")
                    injected[path.removeprefix("backend/")] = "\n".join(
                        line.partition(" | ")[2] for line in data["lines"].splitlines()
                    )
            result["injected_files"] = injected
            raw = result["content"]
            if raw:
                output = self.validate_output(self.parse_output(raw))
            else:
                output = result.get("fallback_output")
                if output is None:
                    output = self._build_output_from_tool_results(result["tool_results"])

            if output is None:
                return {**result, "success": False, "error": result.get("error") or "Output validation failed"}
            output = output.model_dump() if hasattr(output, "model_dump") else output
            if tools and tools._sandbox_mode:
                from app.service.sandbox_workspace import content_hash, workspace_path

                changed = {}
                for record in result["tool_results"]:
                    data = record["result"]
                    if record["success"] and isinstance(data, dict) and data.get("written"):
                        path = data.get("file_path") or data["file"]
                        if path in changed:
                            data = {**data, "old_hash": changed[path]["old_hash"]}
                        changed[path] = data
                verified = []
                for path, receipt in changed.items():
                    file = await tools._file_service.read_file(path)
                    if not file.exists or receipt["new_hash"] != content_hash(file.content):
                        raise ValueError(f"Tool-written file version changed: {path}")
                    if receipt["old_hash"] != receipt["new_hash"]:
                        verified.append({"file_path": path, "content": file.content,
                                         "change_type": "add" if receipt["old_hash"] is None else "modify",
                                         "old_hash": receipt["old_hash"], "new_hash": receipt["new_hash"]})
                files = output.get("files", [])
                output["files"] = [
                    file for file in files
                    if workspace_path(file["file_path"], backend_relative=True) not in changed
                ] + verified
                result["tool_written_files"] = verified
            return {
                **result, "success": True, "error": None, "raw_output": raw,
                "duration_ms": round((perf_counter() - started) * 1000), "output": output,
            }
        except Exception as exc:
            logger.error("[%s] Tool agent execution failed: %s", self.agent_name, exc)
            return {**result, "success": False, "error": str(exc), "raw_output": result.get("content")}

    def _build_output_from_tool_results(self, tool_results: List[Dict[str, Any]]) -> Optional[Any]:
        """
        从工具调用结果构建输出（当达到最大工具调用次数时使用）

        子类可以重写此方法，根据工具执行结果构建一个有效的输出对象。
        默认返回 None，表示无法从工具结果构建输出。

        Args:
            tool_results: 工具执行结果列表

        Returns:
            Optional[Any]: 构建的输出对象，或 None
        """
        return None
