import asyncio
import json
import subprocess
import tarfile
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core import sse_log_buffer as logs
from app.service import sandbox_manager as sandbox
from app.service.diagnostics_service import DiagnosticsService, check_write_diagnostics
from app.service.git_provider import GitProviderService


@pytest.mark.asyncio
async def test_python_compiler_fallback_and_symbol_locations(tmp_path, monkeypatch):
    service = DiagnosticsService(str(tmp_path))
    monkeypatch.setattr(service, "_local_diagnostics", lambda file: ([], "unavailable"))
    (tmp_path / "bad.py").write_text("return 1\n", encoding="utf-8")
    output = await service.run("bad.py")
    assert output["diagnostics"] == [{
        "file": "bad.py", "line": 1, "column": 1, "severity": "error",
        "code": "SyntaxError", "message": "'return' outside function", "source": "compile",
    }]
    assert check_write_diagnostics("bad.py", "def bad(:\n")[0]["source"] == "ast"
    assert check_write_diagnostics("bad.py", "def bad():\n    nonlocal missing\n")[0]["source"] == "symtable"

    (tmp_path / "ok.py").write_text("def x():\n    pass\n\nx()\nobj.x\n", encoding="utf-8")
    found = await service.find_symbol_references("ok.py", "x")
    assert [(row["line"], row["column"], row["kind"]) for row in found] == [
        (1, 5, "definition"), (4, 1, "load"), (5, 5, "attribute"),
    ]
    with pytest.raises(ValueError, match="workspace path"):
        await service.run("../private.py")


@pytest.mark.asyncio
async def test_installed_ruff_and_tsc_emit_structured_diagnostics(tmp_path):
    service = DiagnosticsService(str(tmp_path))
    (tmp_path / "bad.py").write_text("from pathlib import Path\n", encoding="utf-8")
    python = await service.run("bad.py")
    assert python["source"] == "ruff"
    assert [(row["file"], row["line"], row["code"]) for row in python["diagnostics"]] == [("bad.py", 1, "F401")]

    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "tsconfig.json").write_text('{"compilerOptions":{"strict":true},"include":["*.tsx"]}', encoding="utf-8")
    (frontend / "bad.tsx").write_text('export const count: number = "broken";\n', encoding="utf-8")
    typescript = await service.run("frontend/bad.tsx")
    assert typescript["source"] == "tsc"
    assert typescript["diagnostics"] == [{
        "file": "frontend/bad.tsx", "line": 1, "column": 14, "severity": "error",
        "code": "TS2322", "message": "Type 'string' is not assignable to type 'number'.", "source": "tsc",
    }]
    assert not list(frontend.glob("*.js")) and not list(frontend.glob("*.tsbuildinfo"))


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "target"
    root.mkdir()
    git(root, "init")
    git(root, "config", "user.name", "Harness Fixture")
    git(root, "config", "user.email", "fixture@example.test")
    git(root, "config", "core.autocrlf", "false")
    (root / "baseline.py").write_bytes(b"VALUE = 1\n")
    git(root, "add", "baseline.py")
    git(root, "commit", "-m", "baseline")
    return root, git(root, "rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_real_worktree_checkout_fixed_baseline_isolated_until_stop(repository, monkeypatch):
    root, pinned = repository
    manager = sandbox.SandboxManager()
    imports = {}
    (root / "baseline.py").write_bytes(b"VALUE = 2\n")
    git(root, "add", "baseline.py")
    git(root, "commit", "-m", "advance")
    (root / "baseline.py").write_bytes(b"VALUE = 3\n")

    async def docker(*args, **kwargs):
        if "tar" in args:
            archive = kwargs["stdin"]
            with tarfile.open(fileobj=archive) as result:
                imports[args[3]] = result.extractfile("baseline.py").read()
                assert ".git" not in result.getnames()
        return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))

    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", docker)
    monkeypatch.setattr(manager, "_stop_container", AsyncMock(return_value=True))
    (commit_a, a), (commit_b, b) = await asyncio.gather(
        manager._load_project("worker-a", str(root), pinned),
        manager._load_project("worker-b", str(root), pinned),
    )
    assert imports == {"worker-a": b"VALUE = 1\n", "worker-b": b"VALUE = 1\n"}
    assert commit_a == commit_b == pinned and a.path != b.path
    assert git(a.path, "rev-parse", "HEAD") == git(b.path, "rev-parse", "HEAD") == pinned
    (a.path / "baseline.py").write_bytes(b"VALUE = 8\n")
    assert (b.path / "baseline.py").read_bytes() == b"VALUE = 1\n"
    assert (root / "baseline.py").read_bytes() == b"VALUE = 3\n"

    manager._sandboxes[1] = sandbox.SandboxInfo("fixed", 1, 9001, str(root), checkout=a)
    manager._sandboxes[2] = sandbox.SandboxInfo("fixed", 2, 9002, str(root), checkout=b)
    assert await manager.stop(1) and await manager.stop(2)
    assert not a.path.exists() and not b.path.exists()
    assert git(root, "worktree", "list", "--porcelain").count("worktree ") == 1


@pytest.mark.asyncio
async def test_worktree_disabled_non_git_fallback_and_failed_import_cleanup(repository, tmp_path, monkeypatch):
    root, pinned = repository
    manager = sandbox.SandboxManager()

    async def docker(*args, **kwargs):
        error = "tar" in args and args[3] == "failure"
        return SimpleNamespace(returncode=int(error), communicate=AsyncMock(return_value=(b"", b"tar failed")))

    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", docker)
    monkeypatch.setattr(sandbox.settings, "SANDBOX_GIT_WORKTREE", False)
    assert await manager._load_project("disabled", str(root), pinned) == (pinned, None)
    plain = tmp_path / "plain"
    plain.mkdir()
    copy = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_copy_project_to_container", copy)
    assert await manager._load_project("plain", str(plain)) == (None, None)
    copy.assert_awaited_once_with("plain", str(plain))
    assert GitProviderService(str(plain), skip_validation=True).resolve_baseline() is None
    monkeypatch.setattr(sandbox.settings, "SANDBOX_GIT_WORKTREE", True)
    with pytest.raises(RuntimeError, match="tar failed"):
        await manager._load_project("failure", str(root), pinned)
    assert git(root, "worktree", "list", "--porcelain").count("worktree ") == 1


class FakePubSub:
    def __init__(self, server):
        self.server = server
        self.queue = asyncio.Queue()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.server.channels[self.channel].remove(self.queue)

    async def subscribe(self, channel):
        self.channel = channel
        self.server.channels[channel].add(self.queue)

    async def get_message(self, *, ignore_subscribe_messages, timeout):
        try:
            return await asyncio.wait_for(self.queue.get(), timeout)
        except TimeoutError:
            return None


class FakeRedisServer:
    """Protocol substitute for Lua append/delete, XRANGE, and Pub/Sub."""

    def __init__(self):
        self.streams = defaultdict(list)
        self.channels = defaultdict(set)
        self.sequences = {}
        self.drop_notifications = False

    def client(self):
        return SimpleNamespace(pubsub=lambda: FakePubSub(self), xrange=self.xrange, eval=self.eval)

    async def xrange(self, key, *, min):
        after = -1 if min == "-" else int(min.removeprefix("(").removesuffix("-0"))
        return [(f"{seq}-0".encode(), {b"payload": data.encode()})
                for seq, data in self.streams[key] if seq > after]

    async def eval(self, script, count, key, sequence, channel, *args):
        assert count == 3
        if script == logs.REDIS_APPEND:
            assert "'XADD'" in script and "'MAXLEN'" in script and "'PUBLISH'" in script
            maxlen, payload = args
            seq = self.sequences[sequence] = self.sequences.get(sequence, 1_790_000_000_000_000) + 1
            self.streams[key] = [*self.streams[key], (seq, payload)][-maxlen:]
            notice = str(seq)
        else:
            assert script == logs.REDIS_DELETE
            self.streams.pop(key, None)
            self.sequences.pop(sequence, None)
            notice = "deleted"
        if not self.drop_notifications:
            for subscriber in self.channels[channel]:
                subscriber.put_nowait({"data": notice})
        return notice


@pytest.mark.asyncio
async def test_redis_shared_replay_cross_worker_reconnect_and_gap():
    server = FakeRedisServer()
    writer = logs.RedisStreamEventStore(server.client(), max_entries=3)
    worker = logs.RedisStreamEventStore(server.client(), max_entries=3)
    pid = 18
    await writer.append(pid, {"msg": "one"})
    async with worker.listen(pid, None) as (first, replay, gap):
        assert len(replay) == 1 and not gap
        cursor = replay[-1].seq
        async with writer.listen(pid, cursor) as (second, startup, gap):
            assert startup == () and not gap
            # With live readers already blocked, each receives the same broadcast.
            waiting = asyncio.gather(first.get(), second.get())
            await asyncio.sleep(0)
            await writer.append(pid, {"msg": "two"})
            live = await asyncio.wait_for(waiting, 1)
            assert live[0] == live[1] and live[0].seq == cursor + 1
    assert not server.channels[writer.keys(pid)[2]]

    # Recreate a client after disconnection and verify stream replay across workers.
    await writer.append(pid, {"msg": "three"})
    restarted = logs.RedisStreamEventStore(server.client(), max_entries=3)
    async with restarted.listen(pid, cursor) as (reader, replay, gap):
        assert [json.loads(event.data)["msg"] for event in replay] == ["two", "three"]
        assert not gap
        server.drop_notifications = True
        waiting = asyncio.create_task(reader.get())
        await asyncio.sleep(0)
        await worker.append(pid, {"msg": "four"})
        got = await asyncio.wait_for(waiting, 1)
        assert json.loads(got.data) == {"msg": "four", "seq": cursor + 3}
    server.drop_notifications = False

    await writer.append(pid, {"msg": "five"})
    async with restarted.listen(pid, cursor) as (reader, replay, gap):
        assert gap and [event.seq for event in replay] == [cursor + 2, cursor + 3, cursor + 4]
        await worker.delete(pid)
        assert await asyncio.wait_for(reader.get(), 1) is None
    async with writer.listen(pid, None) as (_, replay, gap):
        assert not replay and not gap


@pytest.mark.asyncio
async def test_redis_http_last_event_id_replays_after_worker_switch(monkeypatch):
    import httpx
    from fastapi import FastAPI

    from app.api.v1 import pipeline as routes
    from app.models.pipeline import PipelineStatus

    server = FakeRedisServer()
    writer = logs.RedisStreamEventStore(server.client())
    reader = logs.RedisStreamEventStore(server.client())
    monkeypatch.setattr(logs, "get_event_store", lambda _url: reader)
    monkeypatch.setattr(routes.PipelineService, "get_pipeline_status",
                        AsyncMock(return_value=SimpleNamespace(status=PipelineStatus.SUCCESS)))
    monkeypatch.setattr(routes, "SSE_TERMINAL_GRACE_SECONDS", 0.01)
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")
    await writer.append(11, {"msg": "seen"})
    async with writer.listen(11, None) as (_, replay, _):
        cursor = replay[0].seq
    await writer.append(11, {"msg": "offline"})
    await writer.append(11, {"msg": "finished"})

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await client.get("/api/v1/pipeline/11/logs", headers={"Last-Event-ID": str(cursor)})
    assert result.status_code == 200
    assert result.headers["content-type"].startswith("text/event-stream")
    frames = [part for part in result.text.split("\n\n") if part]
    assert frames[0].startswith(f"id: {cursor+1}\n") and '"msg": "offline"' in frames[0]
    assert frames[1].startswith(f"id: {cursor+2}\n") and '"msg": "finished"' in frames[1]
    assert frames[2] == "event: done\ndata: {}"


@pytest.mark.asyncio
async def test_persisted_stage_summary_reaches_system_stats_api(monkeypatch):
    import httpx
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlmodel import SQLModel
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.api.v1 import system
    from app.core.harness_trajectory import summarize_trajectories
    from app.models.pipeline import Pipeline, PipelineStage, StageName
    from app.service import system_stats

    monkeypatch.setattr(system_stats.psutil, "cpu_percent", lambda interval: 12.5)
    summary = summarize_trajectories([{
        "tool_calls_count": 14, "cached_tokens": 88, "input_tokens": 100,
        "compaction_count": 1, "diagnostics_runs": 2, "first_pass_success": True,
    }])
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with AsyncSession(engine) as session:
            session.add(Pipeline(id=1, description="Recorded stage"))
            session.add(PipelineStage(pipeline_id=1, name=StageName.CODING, output_data={"harness": summary}))
            session.add(PipelineStage(pipeline_id=1, name=StageName.DESIGN, output_data={"older": True}))
            await session.commit()

        async def session_for_request():
            async with AsyncSession(engine) as session:
                yield session

        app = FastAPI()

        @app.middleware("http")
        async def request_id(request, call_next):
            request.state.request_id = "harness-stats-test"
            return await call_next(request)

        app.include_router(system.router)
        app.dependency_overrides[system.get_session] = session_for_request
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = (await client.get("/system/stats")).json()
        assert response["success"], response
        assert response["data"]["harness"] == summary
        assert response["data"]["total_pipelines"] == 1
    finally:
        await engine.dispose()
