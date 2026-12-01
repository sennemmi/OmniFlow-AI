"""
SSE Real-time Log Push - Memory Buffer Management
Solves circular import issues, independent module

Enhanced version with:
- Backend system metrics logging
- Complete error stack traces
- Performance monitoring
- Resource usage tracking
"""

import asyncio
import json
import time
import traceback
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import AsyncContextManager, Protocol
import psutil
from datetime import datetime
from typing import Dict, Optional, Tuple, Any, List
from collections import deque
from dataclasses import dataclass, field

import structlog

from app.core.config import settings

MAX_BUFFER_SIZE = 500
BUFFER_TTL_SECONDS = 3600

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class BufferedLog:
    seq: int
    data: str


@dataclass
class PipelineLogBuffer:
    next_seq: int
    history: deque[BufferedLog] = field(default_factory=lambda: deque(maxlen=MAX_BUFFER_SIZE))
    subscribers: set[asyncio.Queue] = field(default_factory=set)
    created_at: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.monotonic)


_log_buffers: dict[int, PipelineLogBuffer] = {}
# Keep new buffers ahead of previously issued IDs even after TTL eviction.
_latest_seq = time.time_ns() // 1_000


def _get_buffer(pipeline_id: int) -> PipelineLogBuffer:
    _cleanup_expired_buffers()
    if pipeline_id not in _log_buffers:
        _log_buffers[pipeline_id] = PipelineLogBuffer(next_seq=_latest_seq + 1)
    return _log_buffers[pipeline_id]


def subscribe(pipeline_id: int, last_event_id: int | None):
    """Register a live queue and snapshot replay without yielding the event loop."""
    buffer = _get_buffer(pipeline_id)
    queue: asyncio.Queue[BufferedLog | None] = asyncio.Queue(maxsize=MAX_BUFFER_SIZE)
    buffer.subscribers.add(queue)
    replay = tuple(entry for entry in buffer.history if last_event_id is None or entry.seq > last_event_id)
    gap = (
        last_event_id is not None
        and bool(buffer.history)
        and last_event_id < buffer.history[0].seq - 1
    )
    return buffer, queue, replay, gap


def unsubscribe(buffer: PipelineLogBuffer, queue: asyncio.Queue) -> None:
    buffer.subscribers.discard(queue)
    buffer.last_activity = time.monotonic()


def _disconnect(queue: asyncio.Queue) -> None:
    while not queue.empty():
        queue.get_nowait()
    queue.put_nowait(None)


def remove_buffer(pipeline_id: int) -> None:
    """Discard history when the pipeline itself is deleted."""
    buffer = _log_buffers.pop(pipeline_id, None)
    if buffer:
        for queue in buffer.subscribers:
            _disconnect(queue)
        buffer.subscribers.clear()


def _cleanup_expired_buffers() -> None:
    cutoff = time.monotonic() - BUFFER_TTL_SECONDS
    for pid, buffer in list(_log_buffers.items()):
        if not buffer.subscribers and buffer.last_activity < cutoff:
            remove_buffer(pid)


@dataclass
class LogEntry:
    """Structured log entry"""
    ts: str
    level: str
    msg: str
    stage: str
    source: str = "backend"  # "frontend" | "backend" | "system"
    extra: Dict[str, Any] = None
    
    def to_dict(self) -> Dict:
        result = {
            "ts": self.ts,
            "level": self.level,
            "msg": self.msg,
            "stage": self.stage,
            "source": self.source,
        }
        if self.extra:
            result.update(self.extra)
        return result


class LogReader(Protocol):
    async def get(self) -> BufferedLog | None: ...


class EventStore(Protocol):
    async def append(self, pipeline_id: int, payload: dict) -> None: ...
    def listen(self, pipeline_id: int, cursor: int | None) -> AsyncContextManager[
        tuple[LogReader, tuple[BufferedLog, ...], bool]
    ]: ...
    async def delete(self, pipeline_id: int) -> None: ...


class MemoryEventStore:
    async def append(self, pipeline_id: int, payload: dict) -> None:
        global _latest_seq
        buffer = _get_buffer(pipeline_id)
        seq = buffer.next_seq
        log = BufferedLog(seq, json.dumps({**payload, "seq": seq}, ensure_ascii=False))
        buffer.next_seq += 1
        _latest_seq = max(_latest_seq, seq)
        buffer.last_activity = time.monotonic()
        buffer.history.append(log)
        for queue in tuple(buffer.subscribers):
            if queue.full():
                unsubscribe(buffer, queue)
                _disconnect(queue)
            else:
                queue.put_nowait(log)

    @asynccontextmanager
    async def listen(self, pipeline_id: int, cursor: int | None):
        buffer, queue, replay, gap = subscribe(pipeline_id, cursor)
        try:
            yield queue, replay, gap
        finally:
            unsubscribe(buffer, queue)

    async def delete(self, pipeline_id: int) -> None:
        remove_buffer(pipeline_id)


# Allocate ordered, JS-safe integer IDs atomically across workers. Publish only
# after appending. The stream remains the source of truth for every subscriber.
REDIS_APPEND = """
local raw = redis.call('GET', KEYS[2])
if not raw then
    local current = redis.call('TIME')
    raw = string.format('%.0f', current[1] * 1000000 + current[2])
    redis.call('SET', KEYS[2], raw)
end
local seq = string.format('%.0f', redis.call('INCR', KEYS[2]))
redis.call('XADD', KEYS[1], 'MAXLEN', ARGV[1], seq .. '-0', 'payload', ARGV[2])
redis.call('PUBLISH', KEYS[3], seq)
return seq
"""

REDIS_DELETE = """
redis.call('DEL', KEYS[1], KEYS[2])
redis.call('PUBLISH', KEYS[3], 'deleted')
"""


class RedisLogReader:
    def __init__(self, store, key: str, pubsub, cursor: int | None):
        self.store = store
        self.key = key
        self.pubsub = pubsub
        self.cursor = cursor
        self.pending = deque()

    async def get(self) -> BufferedLog | None:
        while not self.pending:
            rows = await self.store.replay(self.key, self.cursor)
            if rows:
                if self.cursor is not None and rows[0].seq > self.cursor + 1:
                    return None  # Reconnect to report the replay gap.
                self.pending.extend(rows)
                break
            # Periodic stream reads recover notifications lost during Pub/Sub reconnects.
            notice = await self.pubsub.get_message(ignore_subscribe_messages=True, timeout=0.1)
            if notice and notice["data"] in {"deleted", b"deleted"}:
                return None
        event = self.pending.popleft()
        self.cursor = event.seq
        return event


class RedisStreamEventStore:
    def __init__(self, client, max_entries: int = MAX_BUFFER_SIZE):
        self.client = client
        self.max_entries = max_entries

    @staticmethod
    def keys(pipeline_id: int) -> tuple[str, str, str]:
        # A shared hash tag keeps each pipeline's keys on one Redis Cluster slot.
        prefix = f"omniflow:sse:{{{pipeline_id}}}"
        return f"{prefix}:events", f"{prefix}:seq", f"{prefix}:live"

    async def append(self, pipeline_id: int, payload: dict) -> None:
        await self.client.eval(
            REDIS_APPEND, 3, *self.keys(pipeline_id), self.max_entries,
            json.dumps(payload, ensure_ascii=False),
        )

    async def replay(self, key: str, cursor: int | None) -> tuple[BufferedLog, ...]:
        rows = await self.client.xrange(key, min="-" if cursor is None else f"({cursor}-0")
        events = []
        for stream_id, fields in rows:
            stream_id = stream_id.decode() if isinstance(stream_id, bytes) else stream_id
            seq = int(stream_id.partition("-")[0])
            data = json.loads(fields["payload"] if "payload" in fields else fields[b"payload"])
            events.append(BufferedLog(seq, json.dumps({**data, "seq": seq}, ensure_ascii=False)))
        return tuple(events)

    @asynccontextmanager
    async def listen(self, pipeline_id: int, cursor: int | None):
        key, _, channel = self.keys(pipeline_id)
        async with self.client.pubsub() as pubsub:
            await pubsub.subscribe(channel)
            replay = await self.replay(key, cursor)
            gap = cursor is not None and bool(replay) and replay[0].seq > cursor + 1
            reader = RedisLogReader(self, key, pubsub, replay[-1].seq if replay else cursor)
            yield reader, replay, gap

    async def delete(self, pipeline_id: int) -> None:
        await self.client.eval(REDIS_DELETE, 3, *self.keys(pipeline_id))


@lru_cache(maxsize=1)
def get_event_store(redis_url: str | None = None) -> EventStore:
    if redis_url:
        from redis.asyncio import Redis

        client = Redis.from_url(redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=3)
        return RedisStreamEventStore(client)
    return MemoryEventStore()


def listen_logs(pipeline_id: int, cursor: int | None):
    return get_event_store(settings.SSE_REDIS_URL).listen(pipeline_id, cursor)


async def delete_logs(pipeline_id: int) -> None:
    await get_event_store(settings.SSE_REDIS_URL).delete(pipeline_id)


async def push_log(pipeline_id: int, level: str, msg: str, stage: str = "", **extra) -> None:
    entry = LogEntry(
        ts=datetime.now().strftime("%H:%M:%S"), level=level, msg=msg, stage=stage,
        source=extra.pop("source", "backend"), extra=extra or None,
    )
    try:
        await get_event_store(settings.SSE_REDIS_URL).append(pipeline_id, entry.to_dict())
    except Exception:
        logger.exception("sse_log_append_failed", pipeline_id=pipeline_id)


async def push_thought(pipeline_id: int, agent_name: str, content: str) -> None:
    """
    Push Agent reasoning logic (Chain of Thought)
    """
    await push_log(
        pipeline_id,
        level="thought",
        msg=content,
        stage=agent_name,
        is_thought=True
    )


async def push_system_log(pipeline_id: int, msg: str, level: str = "info") -> None:
    """
    Push system-level log (backend infrastructure)
    """
    await push_log(
        pipeline_id,
        level=level,
        msg=msg,
        stage="SYSTEM",
        source="system"
    )


async def push_performance_metrics(pipeline_id: int, operation: str, duration_ms: int, **extra) -> None:
    """
    Push performance metrics
    """
    metrics_str = f"{operation} completed in {duration_ms}ms"
    if extra:
        metrics_str += f" | {', '.join(f'{k}={v}' for k, v in extra.items())}"
    
    await push_log(
        pipeline_id,
        level="info",
        msg=metrics_str,
        stage="METRICS",
        source="system",
        duration_ms=duration_ms,
        **extra
    )


async def push_resource_usage(pipeline_id: int) -> None:
    """
    Push system resource usage (CPU, Memory, Disk)
    """
    try:
        cpu_percent = psutil.cpu_percent(interval=0.1)
        memory = psutil.virtual_memory()
        disk = psutil.disk_usage('/')
        
        await push_log(
            pipeline_id,
            level="info",
            msg=f"Resource Usage - CPU: {cpu_percent:.1f}% | Memory: {memory.percent:.1f}% | Disk: {disk.percent:.1f}%",
            stage="SYSTEM",
            source="system",
            cpu_percent=cpu_percent,
            memory_percent=memory.percent,
            disk_percent=disk.percent,
            memory_available_mb=memory.available // (1024 * 1024),
        )
    except Exception as e:
        await push_log(
            pipeline_id,
            level="warning",
            msg=f"Failed to get resource usage: {str(e)}",
            stage="SYSTEM",
            source="system"
        )


async def push_error_details(pipeline_id: int, error: Exception, context: str = "") -> None:
    """
    Push detailed error information including full stack trace
    """
    error_type = type(error).__name__
    error_msg = str(error)
    stack_trace = traceback.format_exc()
    
    # Push main error message
    await push_log(
        pipeline_id,
        level="error",
        msg=f"ERROR [{error_type}]: {error_msg}" + (f" | Context: {context}" if context else ""),
        stage="ERROR",
        source="system",
        error_type=error_type,
        error_message=error_msg,
        context=context
    )
    
    # Push stack trace as separate log entries (split if too long)
    if stack_trace and stack_trace != "NoneType: None\n":
        lines = stack_trace.strip().split('\n')
        for i, line in enumerate(lines[:50]):  # Limit to 50 lines
            await push_log(
                pipeline_id,
                level="error",
                msg=f"  {line}",
                stage="STACK_TRACE",
                source="system",
                trace_line=i + 1
            )


async def push_stage_start(pipeline_id: int, stage_name: str, input_data: Dict = None) -> None:
    """
    Push stage start log with input summary
    """
    msg = f"Stage [{stage_name}] STARTED"
    if input_data:
        # Summarize input data keys
        keys = list(input_data.keys())[:5]  # Limit to first 5 keys
        msg += f" | Input keys: {', '.join(keys)}"
        if len(input_data) > 5:
            msg += f" (+{len(input_data) - 5} more)"
    
    await push_log(
        pipeline_id,
        level="info",
        msg=msg,
        stage=stage_name,
        source="system"
    )
    
    # Also push resource usage at stage start
    await push_resource_usage(pipeline_id)


async def push_stage_complete(pipeline_id: int, stage_name: str, success: bool, output_summary: Dict = None, duration_ms: int = 0) -> None:
    """
    Push stage completion log
    """
    status = "COMPLETED" if success else "FAILED"
    msg = f"Stage [{stage_name}] {status}"
    if duration_ms > 0:
        msg += f" in {duration_ms}ms"
    if output_summary:
        keys = list(output_summary.keys())[:3]
        msg += f" | Output: {', '.join(keys)}"
    
    await push_log(
        pipeline_id,
        level="success" if success else "error",
        msg=msg,
        stage=stage_name,
        source="system",
        duration_ms=duration_ms,
        success=success
    )


async def push_llm_call(pipeline_id: int, agent_name: str, prompt_length: int, response_length: int = 0, 
                        input_tokens: int = 0, output_tokens: int = 0, duration_ms: int = 0, error: str = None) -> None:
    """
    Push LLM call metrics
    """
    if error:
        await push_log(
            pipeline_id,
            level="error",
            msg=f"LLM Call [{agent_name}] FAILED: {error}",
            stage=agent_name,
            source="system",
            prompt_length=prompt_length,
            error=error
        )
    else:
        msg = f"LLM Call [{agent_name}] OK"
        if duration_ms > 0:
            msg += f" | Time: {duration_ms}ms"
        if input_tokens > 0 or output_tokens > 0:
            msg += f" | Tokens: {input_tokens} in / {output_tokens} out"
        if response_length > 0:
            msg += f" | Response: {response_length} chars"
            
        await push_log(
            pipeline_id,
            level="info",
            msg=msg,
            stage=agent_name,
            source="system",
            prompt_length=prompt_length,
            response_length=response_length,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            duration_ms=duration_ms
        )


def get_buffer_stats(pipeline_id: int) -> Optional[Dict]:
    """Get buffer statistics (for debugging)."""
    _cleanup_expired_buffers()
    buffer = _log_buffers.get(pipeline_id)
    if buffer is None:
        return None
    return {
        "pipeline_id": pipeline_id,
        "size": len(buffer.history),
        "maxsize": MAX_BUFFER_SIZE,
        "subscribers": len(buffer.subscribers),
        "created_at": datetime.fromtimestamp(buffer.created_at).isoformat(),
        "ttl_seconds": BUFFER_TTL_SECONDS,
    }


def get_all_buffer_stats() -> Dict[int, Dict]:
    _cleanup_expired_buffers()
    return {pid: get_buffer_stats(pid) for pid in tuple(_log_buffers)}
