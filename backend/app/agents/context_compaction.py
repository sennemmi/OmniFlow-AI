"""Deterministic compaction of completed tool exchanges."""

import hashlib
import json


def summarize_tool(content: str, tool: str) -> str:
    try:
        result = json.loads(content)
    except (ValueError, TypeError):
        result = {}
    if not isinstance(result, dict):
        result = {}
    summary = {
        "compacted": True,
        "tool": tool,
        "original_chars": len(content),
        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
    }
    for key in ("file", "file_path", "exists", "success", "read_token", "start_line",
                "end_line", "total_lines", "error", "error_type", "status", "old_hash",
                "new_hash", "written", "passed", "failed", "exit_code", "harness_status"):
        value = result.get(key)
        if isinstance(value, (str, int, bool)) and len(str(value)) <= 400:
            summary[key] = value
    for key in ("files", "matches", "results", "diagnostics"):
        items = result.get(key)
        if isinstance(items, list):
            summary[f"{key}_count"] = len(items)
            summary[key] = [
                {k: v for k, v in item.items() if k in {"file", "path", "line", "code", "severity"}
                 and isinstance(v, (int, str)) and len(str(v)) <= 160}
                if isinstance(item, dict) else str(item)[:160]
                for item in items[:4]
            ]
    return json.dumps(summary, ensure_ascii=False, separators=(",", ":"))


def compact_history(messages: list[dict], keep_rounds: int) -> list[dict]:
    rounds = [index for index, msg in enumerate(messages) if msg.get("tool_calls")]
    if len(rounds) <= keep_rounds:
        return messages
    cutoff = rounds[-keep_rounds]
    compacted = list(messages)
    tool_names = {}
    for index in range(2, cutoff):
        message = messages[index]
        tool_names.update((call["id"], call["function"]["name"]) for call in message.get("tool_calls", ()))
        if message["role"] == "tool":
            content = message["content"]
            if content.startswith('{"compacted":true,'):
                continue
            summary = summarize_tool(content, tool_names[message["tool_call_id"]])
            if len(summary) < len(content):
                compacted[index] = {**message, "content": summary}
    return compacted if compacted != messages else messages
