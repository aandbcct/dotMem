"""上游 Hub 原地重启，只使用临时库和本地替身。"""
import sqlite3
from contextlib import closing

import pytest

from memhub.client import MemoryClient
from memhub.hub.config import CursorStore, SyncConfig, hub_settings, save_sync_config
from memhub.hub.queue import HubWriteQueue
from memhub.hub.server import create_hub_app
from memhub.storage.vector_store import ChromaVectorStore
from memhub.types import Layer, MemoryNode


async def test_upstream_in_place(tmp_path, monkeypatch, fake_embed, fake_llm, fake_jev):
    root = tmp_path / "旧档案"
    root.mkdir()
    (root / "instance-id").write_text("original\n")
    (root / "runtime-token").write_text("original-key\n")
    (root / "digest-at").write_text("123\n")
    save_sync_config(SyncConfig(kind="dir", target=str(tmp_path / "replica")), root)
    with CursorStore(root) as cursors:
        cursors.advance("fixture", "旧会话", 52, 1)
    queue = HubWriteQueue(root / "hub.db", None)
    queue.submit(dict(request_id="saved", content="旧记录", raw_only=False))
    queue._finish_ok("saved", raw_only=False, result={"memory_id": "before"})
    receipt = queue.get("saved")
    await queue.close()
    with closing(ChromaVectorStore(str(root / "store"))) as vector:
        old = MemoryNode(node_id="before", layer=Layer.L1_FACT, content="旧记录",
                         embedding=fake_embed.embed_sync("旧记录"), app_id="default",
                         user_id="default", custom={"source_node_id": "source"})
        new = MemoryNode(node_id="after", layer=Layer.L1_FACT, content="新记录",
                         embedding=fake_embed.embed_sync("新记录"), app_id="default",
                         user_id="default", supersedes=["before"])
        raw = MemoryNode(node_id="source", layer=Layer.L0_RAW, content="原始记录",
                         embedding=fake_embed.embed_sync("原始记录"), app_id="default",
                         user_id="default")
        vector.upsert([old, raw])
        vector.apply_version_plan(nodes=[new], expected={"before": 0},
                                  scope=("default", "default", ""), archives=[])
        heads = vector.applied_heads()
        origin = vector.origin
        revision = vector.get("before").revision
        # 模拟上游 Chroma 未写可见性字段。
        vector.collection.update(ids=["before", "after", "source"],
                                 metadatas=[{"quiet": None, "outdated": None, "archived": None}] * 3)
    with closing(sqlite3.connect(root / "store/versions.db")) as db:
        db.executescript("DROP TABLE fact_versions; DROP TABLE source_claims; DROP TABLE file_versions; "
                         "DROP TABLE topics; DROP TABLE relations; DROP TABLE entity_terms; DROP TABLE entities;")
    monkeypatch.setattr("memhub.hub.server.MemoryClient", lambda **kw: MemoryClient(
        embed=fake_embed, llm=fake_llm, jev=fake_jev, **kw
    ))
    monkeypatch.setenv("MEMHUB_HUB_INSTANCE_ID", "wrong")
    app = create_hub_app(hub_dir=root, api_key="invalid")
    with pytest.raises(RuntimeError, match="mismatch"):
        async with app.router.lifespan_context(app):
            pytest.fail("不允许更换原库实例")
    assert not (root / "shared-memory.json").exists()
    assert (root / "runtime-token").read_text().strip() == "original-key"
    monkeypatch.delenv("MEMHUB_HUB_INSTANCE_ID")

    def interrupt(self):
        raise OSError("模拟扩展表就绪后中断")

    with monkeypatch.context() as patch:
        patch.setattr(ChromaVectorStore, "index_upstream", interrupt)
        app = create_hub_app(hub_dir=root, settings=hub_settings(root, mode="system1"))
        with pytest.raises(OSError, match="模拟"):
            async with app.router.lifespan_context(app):
                pytest.fail("补索引失败不能对外服务")
    for key, expected in ((None, "original-key"), ("rotated", "rotated"), (None, "rotated")):
        app = create_hub_app(hub_dir=root, api_key=key, settings=hub_settings(root, mode="system1"))
        async with app.router.lifespan_context(app):
            assert app.state.instance_id == "original"
            assert app.state.api_key == expected == (root / "runtime-token").read_text().strip()
            assert app.state.queue.get("saved") == receipt
            assert app.state.syncer.cfg.target == str(tmp_path / "replica")
            vector = app.state.client.factory.vector
            assert vector.origin == origin and vector.applied_heads() == heads
            assert vector.get("before").revision == revision
            assert not vector.get("before").is_latest and vector.get("after").is_latest
            assert vector.get("after").content == "新记录"
            assert set(vector.fact_versions("before")) == {"before", "after"}
            assert set(vector.get_ids({"quiet": False})) == {"before", "after", "source"}
            assert vector.get_ids({"has_claims": True}) == ["source"]
    assert (root / "runtime-token").read_text().strip() == "rotated"
    assert (root / "digest-at").read_text().strip() == "123"
    with CursorStore(root) as cursors:
        assert cursors.get("fixture", "旧会话").position == 52


async def test_foreign_db_is_not_an_upstream_instance(tmp_path):
    (tmp_path / "instance-id").write_text("foreign")
    (tmp_path / "hub.db").write_bytes(b"other format")
    app = create_hub_app(hub_dir=tmp_path)
    with pytest.raises(RuntimeError, match="inventory"):
        async with app.router.lifespan_context(app):
            pytest.fail("未知目录不能接管")
    assert (tmp_path / "hub.db").read_bytes() == b"other format"
    assert not (tmp_path / "shared-memory.json").exists()
    assert not (tmp_path / "runtime-token").exists()
