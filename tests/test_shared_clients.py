"""用合成实例验证本人入口、握手和失败恢复。"""
import asyncio
import json
import time

import httpx
import pytest
from typer.testing import CliRunner

from memhub.cli.hub import hub_app
from memhub.hub.client import HubClient
from memhub.hub.config import publish_runtime, resolve_hub_config
from memhub.hub.mcp import build_hub_mcp
from test_shared_platform import _serve


@pytest.fixture
def home(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "MEMHUB_HUB_DIR"):
        monkeypatch.setenv(key, str(tmp_path))
    for suffix in ("URL", "API_KEY", "INSTANCE_ID"):
        monkeypatch.delenv("MEMHUB_HUB_" + suffix, raising=False)
    monkeypatch.setenv("MEMHUB_DEFAULT_APP_ID", "default")
    monkeypatch.setenv("ANONYMIZED_TELEMETRY", "False")
    return tmp_path


def local(home):
    publish_runtime(base_url="http://localhost", instance_id="my-id", pid=1, hub_dir=home)
    (home / "runtime-token").write_text("my-key")


@pytest.mark.parametrize("change", [
    {"scope": {"app_id": "default", "user_id": "other", "agent_id": ""}},
    {"instance_id": "other"}, {"capabilities": []}, {"capabilities": "shared_memory"},
])
async def test_no_body_before_identity(home, change):
    local(home)
    calls = []

    def reply(req):
        calls.append((req.url.path, req.content))
        return httpx.Response(200, json={
            "instance_id": "my-id", "capabilities": ["shared_memory"],
            "scope": {"app_id": "default", "user_id": "default", "agent_id": ""}, **change})

    async with HubClient.from_config(home, transport=httpx.MockTransport(reply)) as client:
        with pytest.raises(RuntimeError):
            await client.write(content="合成", request_id="only")
    assert calls == [("/v1/hub/identity", b"")]


async def test_remote_precedes_local_and_reconnect(home, monkeypatch):
    local(home)
    monkeypatch.setenv("MEMHUB_HUB_URL", "http://remote")
    with pytest.raises(RuntimeError):
        resolve_hub_config(home)
    monkeypatch.setenv("MEMHUB_HUB_API_KEY", "remote-key")
    monkeypatch.setenv("MEMHUB_HUB_INSTANCE_ID", "remote-id")
    calls = []

    def reply(req):
        assert req.url.host == "remote" and req.headers["authorization"] == "Bearer remote-key"
        calls.append(req.url.path.split("/")[-1])
        if len(calls) == 3:
            raise httpx.ReadError("断开")
        return httpx.Response(200, json={
            "instance_id": "remote-id", "capabilities": ["shared_memory"],
            "scope": {"app_id": "default", "user_id": "default", "agent_id": ""}})

    async with HubClient.from_config(home, transport=httpx.MockTransport(reply)) as client:
        await client.recall(query="合成")
        with pytest.raises(httpx.ReadError):
            await client.recall(query="合成")
        await client.recall(query="合成")
    assert calls == ["identity", "recall", "recall", "identity", "recall"]


@pytest.mark.parametrize("status,retryable,resubmit", [
    ("pending", False, False), ("running", False, False), ("done", False, False),
    ("failed", True, True), ("failed", False, False), ("absent", False, True),
])
async def test_recovery_once(status, retryable, resubmit):
    calls = []

    def reply(req):
        calls.append(req.method)
        if req.method == "POST":
            assert json.loads(req.content)["request_id"] == "same"
        return httpx.Response(404 if status == "absent" and req.method == "GET" else 200,
                              json={"status": status, "retryable": retryable})

    async with HubClient(base_url="http://hub", api_key="test", transport=httpx.MockTransport(reply)) as client:
        await client.recover_write({"request_id": "same", "content": "合成"})
    assert calls == (["GET", "POST"] if resubmit else ["GET"])


async def test_cli_mcp_same_hub(home, monkeypatch):
    pytest.importorskip("mcp.server.mcpserver")
    root = home / "hub"
    root.mkdir()
    dirs = [home / "端一", home / "端二"]
    for directory in dirs:
        directory.mkdir()
    process, url = _serve(root, "synthetic-key")
    try:
        deadline = time.monotonic() + 90
        async with httpx.AsyncClient(base_url=url, trust_env=False) as http:
            while True:
                assert process.poll() is None and time.monotonic() < deadline
                try:
                    if (await http.get("/ui")).status_code == 200:
                        break
                except httpx.ConnectError:
                    await asyncio.sleep(.2)

        def cli(*args):
            monkeypatch.chdir(dirs[0])
            response = CliRunner().invoke(hub_app, [*args, "--hub-dir", str(root)])
            assert response.exit_code == 0, (response.output, response.exception)
            return json.loads(response.output)

        saved = await asyncio.to_thread(cli, "remember", "青禾周五试用。")
        assert saved["result"]["outcome"] == "saved", saved
        first = saved["result"]["changes"][0]["memory_id"]
        assert await asyncio.to_thread(cli, "write-status", saved["request_id"]) == saved
        assert await asyncio.to_thread(cli, "remember", "青禾周五试用。", "--retry", saved["request_id"]) == saved
        monkeypatch.chdir(dirs[1])

        def trusted(mode, content, target):
            assert mode == "correct" and target == first
            return {"mode": mode, "content": "改到周六", "replacement": content, "target": target,
                    "request_id": "host-correct", "source": {"client": "host", "session": "S",
                    "message": "M", "role": "user", "at": 1797800001}}

        async with HubClient.from_config(root) as hub:
            server = build_hub_mcp(client=hub, resolve_write=trusted)
            detail = await server.call_tool("memory_get", {"memory_id": first})
            assert "青禾" in detail.content[0].text
            changed = await server.call_tool("memory_update", {"memory_id": first, "content": "青禾周六试用。"})
            assert "saved" in changed.content[0].text, changed
        current = await asyncio.to_thread(cli, "memory-get", first, "--view", "current", "--json")
        assert current["fact_id"] == first and current["content"] == "青禾周六试用。"
        clash = await asyncio.to_thread(cli, "memory-update", first, "青禾周日试用。")
        assert clash["result"]["outcome"] == "conflict"
        archive = await asyncio.to_thread(cli, "memory-delete", current["memory_id"])
        assert archive["result"]["outcome"] == "saved"
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
