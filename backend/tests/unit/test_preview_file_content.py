import hashlib

import httpx
import pytest
from fastapi import FastAPI

from app.api.v1 import code_modify
from app.utils import code_modify_helper


@pytest.mark.asyncio
async def test_file_content_http_hash_guard_preserves_external_changes(tmp_path, monkeypatch):
    app = FastAPI()
    app.include_router(code_modify.router, prefix="/api/v1")
    app.dependency_overrides[code_modify.get_session] = lambda: None
    monkeypatch.setattr(code_modify_helper, "get_workspace_path", lambda _: tmp_path)
    target = tmp_path / "App.tsx"
    original = "原始文本\r\n".encode()
    target.write_bytes(original)
    endpoint = "/api/v1/code/file-content"

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        before = (await client.get(endpoint, params={"path": target.name})).json()["data"]
        assert before["content"].encode() == original
        assert before["content_hash"] == hashlib.sha256(original).hexdigest()

        preview = await client.put(endpoint, json={
            "path": target.name, "content": "预览\r\n", "expected_hash": before["content_hash"],
        })
        assert preview.status_code == 200 and preview.json()["success"]
        preview_hash = preview.json()["data"]["content_hash"]
        assert preview_hash == hashlib.sha256(target.read_bytes()).hexdigest()

        target.write_bytes(b"external edit\r\n")
        conflict = await client.put(endpoint, json={
            "path": target.name, "content": before["content"], "expected_hash": preview_hash,
        })
        assert conflict.status_code == 409
        assert conflict.json()["success"] is False
        assert target.read_bytes() == b"external edit\r\n"

        latest = (await client.get(endpoint, params={"path": target.name})).json()["data"]
        restored = await client.put(endpoint, json={
            "path": target.name, "content": before["content"], "expected_hash": latest["content_hash"],
        })
        assert restored.status_code == 200 and restored.json()["success"]
        assert target.read_bytes() == original
