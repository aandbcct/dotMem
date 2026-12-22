"""原生平台的进程互斥、后台采集与异常退出回归。"""
import asyncio
import json
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import pytest

from memhub.hub import service
from memhub.hub.client import HubClient
from memhub.hub.config import CursorStore
from memhub.hub.hosts import Launch, _command
from memhub.hub.server import create_hub_app
from memhub.storage.vector_store import ChromaVectorStore


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "中文 空格"
    root.mkdir()
    for key in ("HOME", "USERPROFILE", "MEMHUB_HUB_DIR"):
        monkeypatch.setenv(key, str(root))
    monkeypatch.setenv("ANONYMIZED_TELEMETRY", "False")
    monkeypatch.setenv("PYTHONUTF8", "1")
    return root


def test_create_app_does_not_claim_directory(home):
    create_hub_app(hub_dir=home)
    assert not list(home.iterdir())


@pytest.mark.skipif(sys.platform != "win32", reason="仅 Windows 无登录服务")
def test_no_windows_systemctl(home):
    with pytest.raises(NotImplementedError, match="Windows"):
        service.install_service(hub_dir=home)
    with pytest.raises(NotImplementedError, match="Windows"):
        service.uninstall_service()


async def test_cancel_waiting_cursor(home):
    with CursorStore(home) as cursors:
        async def scan():
            async with cursors.lock("a", "b"):
                cursors.advance("a", "b", 1, 1)

        async with cursors.lock("a", "b"):
            task = asyncio.create_task(scan())
            await asyncio.sleep(0.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await asyncio.wait_for(scan(), 10)
        assert cursors.get("a", "b").turns == 1


_WAITER = """
import asyncio, sys
from pathlib import Path
from memhub.hub.config import CursorStore
from memhub.storage.vector_store import ChromaVectorStore
root = Path(sys.argv[1])
async def scan():
    with CursorStore(root) as cursors:
        (root / "cursor.ready").touch()
        async with cursors.lock("a", "b"):
            if not cursors.get("a", "b"):
                cursors.advance("a", "b", 1, 1)
if sys.argv[2] == "cursor":
    asyncio.run(scan())
else:
    (root / "version.ready").touch()
    store = ChromaVectorStore(str(root / "store"))
    try:
        with store._guard():
            assert store.scope_epoch(("a","b","")) == 1
            store._bump_epoch(("a","b",""))
    finally:
        store.close()
"""


async def test_blocking_locks_wait_beyond_windows_retry_window(home):
    store = ChromaVectorStore(str(home / "store"))
    children = []
    try:
        with CursorStore(home) as cursors, store._guard():
            async with cursors.lock("a", "b"):
                for name in ("cursor", "version"):
                    children.append(subprocess.Popen([sys.executable, "-c", _WAITER, str(home), name]))
                deadline = time.monotonic() + 90
                while len(list(home.glob("*.ready"))) < 2:
                    assert time.monotonic() < deadline and all(p.poll() is None for p in children)
                    await asyncio.sleep(0.1)
                await asyncio.sleep(11)
                assert all(p.poll() is None for p in children)
                cursors.advance("a", "b", 1, 1)
                store._bump_epoch(("a", "b", ""))
        for child in children:
            assert child.wait(timeout=60) == 0
        with CursorStore(home) as cursors:
            assert cursors.get("a", "b").turns == 1
        assert store.scope_epoch(("a", "b", "")) == 2
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()
        store.close()


# 仅替换模型依赖，实际运行命令行、存储、队列和 HTTP。
_SERVE = """
import sys
sys.path.insert(0, sys.argv.pop(1))
from conftest import FakeEmbedService, FakeLLMClient, FakeJev
import memhub.hub.mcp
from memhub.hub import server
from memhub.cli.main import app
from memhub.client import MemoryClient
server.MemoryClient = lambda **kw: MemoryClient(
    embed=FakeEmbedService(), llm=FakeLLMClient(), jev=FakeJev(), **kw)
# 仅在 A 阶段夹具模拟正式发布能力，真实客户端仍核对实例和个人分区。
create = server.create_hub_app
def test_app(**kw):
    core = create(**kw)
    route = next(r for r in core.routes if r.path == "/v1/hub/identity")
    identity = route.dependant.call
    async def published():
        return {**await identity(), "capabilities": ["shared_memory"]}
    route.dependant.call = published
    return core
server.create_hub_app = test_app
app()
"""


def _serve(home, key):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return subprocess.Popen([
        sys.executable, "-c", _SERVE, str(Path(__file__).resolve().parent),
        "serve", "--port", str(port), "--hub-dir", str(home), "--mode", "system1",
        "--api-key", key,
    ]), f"http://127.0.0.1:{port}"


async def test_real_hub_stop_and_restart(home):
    identity = None
    for attempt in range(2):
        process, url = _serve(home, "synthetic-key")
        try:
            deadline = time.monotonic() + 120
            async with httpx.AsyncClient(base_url=url, trust_env=False) as http:
                while True:
                    assert process.poll() is None and time.monotonic() < deadline
                    try:
                        assert (await http.get("/ui")).status_code == 200
                        break
                    except httpx.ConnectError:
                        await asyncio.sleep(0.2)
            async with HubClient.from_config(home) as client:
                instance = (await client.identity())["instance_id"]
                if attempt:
                    assert instance == identity
                    assert (await client.write_status("native-test"))["status"] == "done"
                    continue
                identity = instance
                files = [home / name for name in ("runtime.json", "runtime-token", "instance-id")]
                before = [file.read_bytes() for file in files]
                other, _ = _serve(home, "wrong-key")
                with other:
                    try:
                        assert other.wait(timeout=90) != 0
                    finally:
                        if other.poll() is None:
                            other.kill()
                assert before == [file.read_bytes() for file in files]
                result = await client.write(content="合成资料", request_id="native-test", raw_only=True, wait=True)
                assert result["status"] == "done", result
                transcript = home / "采集 记录.jsonl"
                transcript.write_text("".join(json.dumps({
                    "type": role, "sessionId": "demo", "message": {"content": text},
                }) + "\n" for role, text in [("user", "合成记录"), ("assistant", "收到")]), encoding="utf8")
                subprocess.run(
                    _command(Launch("claude-code", home).hook()), shell=True, check=True,
                    input=json.dumps({"hook_event_name": "Stop", "transcript_path": str(transcript)}),
                    text=True, timeout=90,
                )
                deadline = time.monotonic() + 90
                with CursorStore(home) as cursors:
                    while not cursors.all():
                        assert time.monotonic() < deadline
                        await asyncio.sleep(0.2)
                    assert cursors.all()[0].turns == 1
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
