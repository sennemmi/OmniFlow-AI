import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.api.v1 import pipeline as routes
from app.core import sse_log_buffer as logs
from app.models.pipeline import PipelineStatus


@pytest.fixture
def isolated_logs(monkeypatch):
    monkeypatch.setattr(logs, "_log_buffers", {})
    return 41


@pytest.fixture
def app(monkeypatch):
    status = SimpleNamespace(value=PipelineStatus.RUNNING)
    application = FastAPI()
    application.include_router(routes.router, prefix="/api/v1")

    @asynccontextmanager
    async def session():
        yield object()

    async def get_pipeline_status(pipeline_id, session):
        return SimpleNamespace(status=status.value)

    monkeypatch.setattr(routes, "async_session_factory", session)
    monkeypatch.setattr(routes.PipelineService, "get_pipeline_status", get_pipeline_status)
    monkeypatch.setattr(routes, "SSE_HEARTBEAT_SECONDS", 0.02)
    return application, status


@pytest.mark.asyncio
async def test_broadcast_disconnect_and_ordered_replay(isolated_logs):
    pid = isolated_logs
    buffer, first, replay, gap = logs.subscribe(pid, None)
    _, second, _, _ = logs.subscribe(pid, None)
    assert not replay and not gap and first is not second
    await logs.push_log(pid, "info", "one")
    received = await first.get()
    assert received == await second.get()

    logs.unsubscribe(buffer, first)
    await logs.push_log(pid, "info", "two")
    await logs.push_log(pid, "info", "three")
    other = logs.subscribe(pid + 1, None)
    assert other[1].empty() and other[2] == ()
    _, restarted, replay, gap = logs.subscribe(pid, received.seq)
    assert not gap and restarted.empty()
    assert [entry.seq for entry in replay] == [received.seq + 1, received.seq + 2]
    assert [json.loads(entry.data)["msg"] for entry in replay] == ["two", "three"]
    assert [await second.get(), await second.get()] == list(replay)
    await logs.push_log(pid, "success", "four")
    assert await second.get() == await restarted.get()


@pytest.mark.asyncio
async def test_slow_subscriber_reports_eviction_on_resume(isolated_logs, monkeypatch):
    pid = isolated_logs
    monkeypatch.setattr(logs, "MAX_BUFFER_SIZE", 2)
    await logs.push_log(pid, "info", "initial")
    buffer, slow, replay, _ = logs.subscribe(pid, None)
    cursor = replay[-1].seq
    for message in ("missed", "penultimate", "last"):
        await logs.push_log(pid, "info", message)
    assert await slow.get() is None
    assert slow not in buffer.subscribers
    _, _, replay, gap = logs.subscribe(pid, cursor)
    assert gap
    assert [json.loads(entry.data)["msg"] for entry in replay] == ["penultimate", "last"]


@pytest.mark.asyncio
async def test_ttl_keeps_active_subscribers_then_evicts_idle_history(isolated_logs, monkeypatch):
    pid = isolated_logs
    await logs.push_log(pid, "info", "before expiry")
    buffer, queue, replay, _ = logs.subscribe(pid, None)
    clock = logs.time.monotonic()
    monkeypatch.setattr(logs.time, "monotonic", lambda: clock + 2 * logs.BUFFER_TTL_SECONDS)
    assert logs.get_buffer_stats(pid)["size"] == 1
    logs.unsubscribe(buffer, queue)
    assert logs.get_buffer_stats(pid)["subscribers"] == 0
    monkeypatch.setattr(logs.time, "monotonic", lambda: clock + 4 * logs.BUFFER_TTL_SECONDS)
    assert logs.get_buffer_stats(pid) is None
    await logs.push_log(pid, "info", "after expiry")
    _, _, new_replay, _ = logs.subscribe(pid, None)
    assert new_replay[0].seq > replay[0].seq


def frames(body):
    return [chunk for chunk in body.split("\n\n") if chunk]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["header", "query", "header-wins"])
async def test_http_stream_replays_cursor_then_completes(app, isolated_logs, method):
    application, status = app
    pid = isolated_logs
    for message in ("seen", "missed", "final"):
        await logs.push_log(pid, "info", message)
    buffer, queue, history, _ = logs.subscribe(pid, None)
    logs.unsubscribe(buffer, queue)
    cursor = history[0].seq
    status.value = PipelineStatus.SUCCESS
    params = {"last_event_id": cursor} if method == "query" else {}
    headers = {"Last-Event-ID": str(cursor)} if method != "query" else {}
    if method == "header-wins":
        params["last_event_id"] = history[-1].seq
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
        async with client.stream("GET", f"/api/v1/pipeline/{pid}/logs", headers=headers, params=params) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            assert response.headers["x-accel-buffering"] == "no"
            received = frames((await response.aread()).decode())
    log_frames = [chunk for chunk in received if chunk.startswith("id: ")]
    assert [int(chunk.splitlines()[0][4:]) for chunk in log_frames] == [entry.seq for entry in history[1:]]
    for chunk, entry in zip(log_frames, history[1:], strict=True):
        assert json.loads(chunk.splitlines()[1][6:])["seq"] == entry.seq
    assert received[-1] == "event: done\ndata: {}"
    assert logs.get_buffer_stats(pid)["subscribers"] == 0
    assert logs.get_buffer_stats(pid)["size"] == 3


@pytest.mark.asyncio
async def test_live_http_subscribers_both_receive_and_disconnect_independently(app, isolated_logs):
    application, _ = app
    pid = isolated_logs

    def connect():
        incoming = asyncio.Queue()
        outgoing = asyncio.Queue()
        incoming.put_nowait({"type": "http.request", "body": b"", "more_body": False})
        task = asyncio.create_task(application({
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "method": "GET",
            "path": f"/api/v1/pipeline/{pid}/logs", "query_string": b"", "headers": [],
            "scheme": "http", "root_path": "", "server": ("test", 80), "client": ("test", 123),
        }, incoming.get, outgoing.put))
        return task, incoming, outgoing

    async def read_log(output):
        while True:
            message = await asyncio.wait_for(output.get(), 2)
            body = message.get("body", b"")
            if body.startswith(b"id: "):
                return body

    first, second = connect(), connect()
    try:
        for _, _, outgoing in (first, second):
            assert (await asyncio.wait_for(outgoing.get(), 2))["status"] == 200
        assert logs.get_buffer_stats(pid)["subscribers"] == 2

        await logs.push_log(pid, "info", "broadcast live")
        one, two = await asyncio.gather(read_log(first[2]), read_log(second[2]))
        assert one == two and b"broadcast live" in one

        await first[1].put({"type": "http.disconnect"})
        await asyncio.wait_for(first[0], 2)
        assert logs.get_buffer_stats(pid)["subscribers"] == 1
        await logs.push_log(pid, "info", "remaining")
        assert b"remaining" in await read_log(second[2])
    finally:
        for task, incoming, _ in (first, second):
            if not task.done():
                await incoming.put({"type": "http.disconnect"})
        await asyncio.wait_for(asyncio.gather(first[0], second[0]), 2)
    assert logs.get_buffer_stats(pid)["subscribers"] == 0
    assert logs.get_buffer_stats(pid)["size"] == 2
