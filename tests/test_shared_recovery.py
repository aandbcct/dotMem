"""只操作合成冷副本与临时 Git 仓，不向实际服务投递。"""
import sqlite3
import subprocess
from contextlib import closing

import httpx
import pytest
from fastapi import HTTPException

from memhub.client import MemoryClient
from memhub.hub.client import HubClient
from memhub.hub.config import CursorStore
from memhub.hub.server import create_hub_app
from memhub.hub.queue import HubWriteQueue
from memhub.hub.visibility import fragments
from memhub.storage.history_store import HistoryStore
from memhub.storage.vector_store import ChromaVectorStore
from memhub.types import Layer, MemoryNode
from tools.shared_memory import inventory, rehearse, snapshot, verify


@pytest.fixture
def factory(fake_embed, fake_llm, fake_jev):
    def build(root):
        from memhub.hub.config import hub_settings
        settings = hub_settings(root, mode="system1")
        settings.persist_history = (root / "store/history.db").exists()
        return MemoryClient(settings=settings,
                            embed=fake_embed, llm=fake_llm, jev=fake_jev)
    return build


@pytest.fixture
def git_source(tmp_path):
    repo = tmp_path / "合成 git"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args]).decode().strip()

    git("init", "-q")
    (repo / "材料.md").write_bytes("# 青禾\n\n设备已采购。\n".encode())
    (repo / "其他.md").write_bytes(b"excluded")
    git("add", ".")
    git("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
    commit = git("rev-parse", "HEAD")
    (repo / "材料.md").write_bytes(b"dirty")
    return dict(repo=repo, commit=commit, paths=["材料.md"])


async def test_git_blob_history_and_restore(tmp_path, git_source, factory, fake_llm, fake_embed, fake_jev, monkeypatch):
    text = "设备已采购。"
    fake_llm.responses["extract"] = lambda user, **_: {
        "facts": [dict(content=text, quote=text, type="progress")] if text in user else []}
    manifest = inventory(**git_source)
    dest = tmp_path / "导入"
    result = await rehearse(manifest, dest, client_factory=factory)
    assert verify(manifest, dest) == result
    item = result["imported"][-1]
    assert item["lines"] == [3, 3] and item["outcome"] == "saved"
    mid = item["changes"][0]["memory_id"]
    assert result["audit"]["nodes"][mid]["latest"]
    blob, = (dest / "originals").glob("*/*")
    assert blob.read_bytes() == "# 青禾\n\n设备已采购。\n".encode()
    count = len(fake_llm.calls)
    again = await rehearse(inventory(dest, **git_source), tmp_path / "二次", client_factory=factory)
    assert len(fake_llm.calls) == count
    assert again["audit"] == result["audit"]
    cold = tmp_path / "快照"
    saved = snapshot(dest, cold)
    target = tmp_path / "恢复"
    restored = await rehearse(saved, target, restore=True)
    assert verify(saved, target)["audit"] == result["audit"] == restored["audit"]
    # 仅在恢复目录启动原 Hub，两个独立客户端经 HTTP 读取与更正。
    monkeypatch.setattr("memhub.hub.server.MemoryClient", lambda **kw: MemoryClient(
        embed=fake_embed, llm=fake_llm, jev=fake_jev, **kw
    ))
    app = create_hub_app(hub_dir=target, api_key="fixture")
    async with app.router.lifespan_context(app), HubClient(
        base_url="http://fixture", api_key="fixture", transport=httpx.ASGITransport(app=app)
    ) as first, HubClient(
        base_url="http://fixture", api_key="fixture", transport=httpx.ASGITransport(app=app)
    ) as second:
        one = await first.get_memory(mid)
        assert one == await second.get_memory(mid)
        assert one["evidence"][0]["file_version"] == result["imported"][0]["file_version"]
        await first.update_memory(mid, "设备已退回。")
        assert (await second.get_memory(mid, view="current"))["content"] == "设备已退回。"
        assert (await second.get_memory(mid, purpose="history"))["content"] == text
    (cold / blob.relative_to(dest)).unlink()
    bad = tmp_path / "半份"
    with pytest.raises(ValueError, match="摘要"):
        await rehearse(saved, bad, restore=True, client_factory=factory)
    with pytest.raises(HTTPException, match="original missing"):
        await rehearse(inventory(cold), bad, restore=True, client_factory=factory)
    assert not bad.exists()


async def test_stopped_original_recovers_plan_queue_and_one_to_one(tmp_path, factory, fake_embed, monkeypatch):
    root = tmp_path / "旧库"
    root.mkdir()
    (root / "instance-id").write_text("synthetic")
    with CursorStore(root) as cursors:
        cursors.advance("fixture", "合成记录", 101, 2)
    queue = HubWriteQueue(root / "hub.db", None)
    queue.submit(dict(request_id="pending", content="另一项", raw_only=True, session_id="s", messages=None))
    await queue.close()

    def node(mid, layer=Layer.L1_FACT, **fields):
        return MemoryNode(content=mid, node_id=mid, layer=layer, app_id="default", user_id="default",
                          embedding=fake_embed.embed_sync(mid), **fields)

    (root / "store").mkdir()
    history = HistoryStore(str(root / "store"))
    with closing(history.conn), closing(ChromaVectorStore(str(root / "store"), history=history)) as vector:
        vector.upsert([node("raw", Layer.L0_RAW), node("a", custom={"source_ids": ["raw"]})])

        def interrupt(**kwargs):
            raise OSError("模拟追加后中断")

        with monkeypatch.context() as patch:
            patch.setattr(vector.collection, "update", interrupt)
            with pytest.raises(OSError, match="中断"):
                vector.apply_version_plan(nodes=[node("b", supersedes=["a"])], expected={"a": 0},
                                          scope=("default", "default", ""), archives=[])
    # f923b86 的版本日志没有扩展表，冷副本不带档案格式标记。
    with closing(sqlite3.connect(root / "store/versions.db")) as db:
        db.executescript("DROP TABLE fact_versions; DROP TABLE source_claims; DROP TABLE file_versions; "
                         "DROP TABLE topics; DROP TABLE relations; DROP TABLE entity_terms; DROP TABLE entities;")
    manifest = inventory(root)
    assert manifest["kind"] == "upstream"
    dest = tmp_path / "新库"
    report = await rehearse(manifest, dest, client_factory=factory)
    assert report["replayed"] == ["pending"]
    with closing(sqlite3.connect(dest / "store/history.db")) as history_db:
        assert history_db.execute("SELECT count(*) FROM history WHERE node_id='b'").fetchone() == (1,)
    assert verify(manifest, dest)["audit"]["receipts"]["pending"][0] == "done"
    assert inventory(root) == manifest
    with CursorStore(dest) as cursors:
        assert cursors.get("fixture", "合成记录").position == 101
    assert report["review"]["a"] == ["no_exact_span"]
    assert report["audit"]["nodes"]["b"]["fact_id"] == "a"
    assert not report["audit"]["nodes"]["a"]["latest"]
    with closing(ChromaVectorStore(str(dest / "store"))) as vector:
        assert set(vector.fact_versions("a")) == {"a", "b"}
        row, = fragments(vector, vector.get("raw"), "auto")
        assert row["content"] == "raw" and row["retired_claims"] == ["a"]
        assert fragments(vector, vector.get("raw"), "auto", annotate=False) == []
        assert vector.get_ids({"has_claims": True}) == ["raw"]
    with CursorStore(dest) as cursors:
        cursors.advance("fixture", "合成记录", 102, 1)
    with pytest.raises(ValueError, match="不一致"):
        verify(manifest, dest)
    (root / "hub.json").write_text("{}")
    with pytest.raises(ValueError, match="同步"):
        await rehearse(inventory(root), tmp_path / "被拒", client_factory=factory)
    with pytest.raises(ValueError, match="全新"):
        await rehearse(manifest, dest, client_factory=factory)


def test_inventory_requires_explicit_paths_and_commit(git_source):
    for fields in ({"commit": "HEAD"}, {"paths": []}, {"paths": ["*"]}, {"paths": ["../outside"]}):
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            inventory(**{**git_source, **fields})
    assert inventory(git_source["repo"])["kind"] == "files"


@pytest.mark.parametrize("action", ["ADD_OVERRIDE", "ADD_NEGATE"])
async def test_git_cannot_overwrite_later_statement(tmp_path, git_source, factory, fake_llm, fake_jev, action):
    from memhub.writer.shared import process_write
    from test_shared_sources import fact, turn

    root = tmp_path / "当前档案"
    client = factory(root)
    app = create_hub_app(hub_dir=root, client=client, api_key="fixture")
    async with app.router.lifespan_context(app):
        fake_llm.responses["extract"] = {"facts": [fact("设备已退回。")]}
        current = (await process_write(client, turn("设备已退回。")))["changes"][0]["memory_id"]
    await client.aclose()

    fake_llm.responses["extract"] = lambda user, **_: {
        "facts": [fact("设备已采购。")] if "设备已采购。" in user else []}
    fake_jev.responses = {"p0:target": current, "p0:action": action}
    report = await rehearse(inventory(root, **git_source), tmp_path / "档案副本", client_factory=factory)
    assert any(current in call["questions"].get("p0:target", {}).get("criteria", {})
               for call in fake_jev.calls)
    old = report["imported"][-1]
    assert old["outcome"] == "ambiguous" and not old["changes"]
    assert report["audit"]["nodes"][current]["latest"]
    assert report["audit"]["layers"]["L1_FACT"] == 1
