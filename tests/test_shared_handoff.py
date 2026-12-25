"""合成个人资料经 HTTP、真实队列与存储跨端交接。"""
import asyncio
import json

import httpx
import pytest

from memhub.client import MemoryClient
from memhub.hub.server import create_hub_app


@pytest.fixture
async def hub(tmp_path, fake_embed, fake_llm, fake_jev):
    fake_llm.responses["extract"] = {"facts": [{"content": "青禾周五试用。", "speaker": "user"}]}
    client = MemoryClient(storage_dir=str(tmp_path / "store"), mode="system1",
                          embed=fake_embed, llm=fake_llm, jev=fake_jev)
    app = create_hub_app(hub_dir=tmp_path, client=client, api_key="synthetic")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        base_url="http://hub/v1/hub/", transport=httpx.ASGITransport(app=app),
        headers={"Authorization": "Bearer synthetic"},
    ) as http:
        yield app, http
    await client.aclose()


def write(message, content, mode="remember", **kw):
    return {"mode": mode, "request_id": message, "content": content, "wait": True,
            "source": {"client": "mobile" if message == "B" else "desktop", "session": "test",
                       "message": message, "role": "user", "at": 1797800000 if message == "1" else 1797800300, "actor": "本人"}, **kw}


async def test_handoff(hub):
    _, http = hub
    original = write("1", "记住🌱青禾周五试用。", span=[3, 10])
    receipt = (await http.post("writes", json=original)).json()
    assert receipt["status"] == "done", receipt
    assert (await http.get("writes/1")).json() == receipt
    first = receipt["result"]["changes"][0]["memory_id"]
    item = (await http.get(f"memories/{first}")).json()
    assert item["role"] == "user" and item["actor"] == "本人" and item["fact_id"] == first
    sid = item["source_ids"][0]
    assert item["evidence"] == [{"source_id": sid, "span": [3, 10]}]
    assert (await http.post("writes", json=dict(original, request_id="again"))).json()["result"]["reused"]
    for key in ("1", "changed"):
        wrong = dict(original, request_id=key, content="记住🌱青禾周六试用。")
        assert (await http.post("writes", json=wrong)).status_code == 409
    changes = [write(key, f"改到{day}", "correct", target=first, replacement=f"青禾{day}试用。")
               for key, day in (("A", "周六"), ("B", "周日"))]
    replies = await asyncio.gather(*(http.post("writes", json=b) for b in changes))
    saved, conflict = sorted((r.json() for r in replies), key=lambda r: r["result"]["outcome"] != "saved")
    second = saved["result"]["changes"][0]["memory_id"]
    assert conflict["result"]["current"]["memory_id"] == second
    assert (await http.post("writes", json=next(c for c in changes if c["request_id"] == saved["request_id"]))).json() == saved
    current = (await http.get(f"memories/{first}?view=current")).json()
    assert current["memory_id"] == second and current["fact_id"] == first
    assert (await http.get(f"memories/{first}")).status_code == 404
    assert (await http.get(f"memories/{first}?view=history")).status_code == 404
    url = f"memories/{first}?view=history&purpose=history&limit=1"
    page = (await http.get(url)).json()
    last = (await http.get(url + "&cursor=" + page["next_cursor"])).json()
    assert page["items"][0]["memory_id"] == second
    assert last["next_cursor"] is None and page["truncated"]
    assert {v["memory_id"] for v in page["items"] + last["items"]} == {first, second}
    raw = f"conversations/{sid}?context_turns=0&start=3&end=10"
    original_row, = (await http.get(raw)).json()["conversations"]
    assert original_row["content"] == "青禾周五试用。" and original_row["span"] == [3, 10]
    assert original_row["retired_claims"] == [item["content"]]
    anchor, = (await http.get(raw + "&purpose=history")).json()["conversations"]
    assert anchor["is_anchor"] and anchor["content"] == "青禾周五试用。"
    assert (await http.delete(f"memories/{second}")).status_code == 200
    assert (await http.get(raw)).status_code == 404
    assert (await http.get(f"memories/{first}?view=current")).json() == {"state": "no_current"}
    assert (await http.get(f"memories/{second}?purpose=explicit")).status_code == 404
    assert (await http.get(f"memories/{second}?purpose=history")).json()["state"] == "archived"
    assert "current" not in (await http.get("writes/" + conflict["request_id"])).json()["result"]
    assert (await http.get("writes/1")).json() == receipt
    assert (await http.put(f"memories/{second}", json={"content": "改周二"})).status_code == 409
    assert "青禾" not in (await http.get("memories?purpose=auto")).text
    assert "青禾" not in (await http.post("recall", json={"query": "试用"})).text


async def test_skip_replay(hub):
    app, http = hub
    assert "shared_memory" in (await http.get("identity")).json()["capabilities"]
    invalid = await http.post("writes", json={"mode": "unknown", "content": "敏感数据"})
    assert invalid.status_code == 422 and "敏感数据" not in invalid.text
    original = write("skip", "<private>敏感数据</private>")
    response = (await http.post("writes", json=original)).json()
    assert response["result"] == {"outcome": "skipped", "changes": []}
    assert (await http.get("writes/skip")).json() == response
    assert (await http.post("writes", json=original)).json() == response
    assert not app.state.queue.counts().get("done")
    assert app.state.queue._conn.execute("SELECT payload FROM hub_writes").fetchone()[0] == "{}"


async def test_storage_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMHUB_HUB_INSTANCE_ID", "synthetic")
    (tmp_path / "store").mkdir()
    app = create_hub_app(hub_dir=tmp_path)
    with pytest.raises(RuntimeError, match="inventory"):
        async with app.router.lifespan_context(app):
            pytest.fail("旧库不应启动")
    assert not (tmp_path / "runtime-token").exists()
    assert not (tmp_path / "instance-id").exists()
    (tmp_path / "shared-memory.json").write_text(json.dumps({"format": 1, "instance_id": "old"}))
    (tmp_path / "instance-id").write_text("old")
    with pytest.raises(RuntimeError, match="mismatch"):
        async with app.router.lifespan_context(app):
            pytest.fail("预置实例不符")
    assert (tmp_path / "instance-id").read_text() == "old"


async def test_recall_three_groups(hub, fake_embed, monkeypatch):
    from dataclasses import asdict
    from types import SimpleNamespace

    from memhub.retrieval.reader import Reader
    from memhub.sdk_models import ProcedureDetail, SearchMemories
    from memhub.types import Layer, MemoryNode

    app, http = hub
    client = app.state.client
    nodes = [
        MemoryNode(content="测试", app_id=client.settings.default_app_id, user_id="default",
                   kind=kind, layer=layer, embedding=fake_embed.embed_sync("测试"))
        for kind, layer in (("fact", Layer.L1_FACT), ("identity", Layer.L2_PROFILE),
                            ("procedure", Layer.L1_FACT))
    ]
    nodes[2].custom = {"procedure": asdict(ProcedureDetail(task="测试任务", solution="测试方法"))}
    client.factory.vector.upsert(nodes)

    async def ranked(**kwargs):
        a, b, c = map(Reader.memory_node_to_item, nodes)
        return SimpleNamespace(memories=SearchMemories(normal=[a], profile=[b], procedures=[c]))

    monkeypatch.setattr(client, "search", ranked)
    result = (await http.post("recall", json={"query": "测试", "raw_limit": 0})).json()
    assert result["memories"]["procedures"][0]["procedure"]["solution"] == "测试方法"
    for group in ("normal", "profile", "procedures"):
        item, = result["memories"][group]
        assert item["memory_at"] is None and item["role"] == "unknown"
        assert item["state"] == "current" and item["use"] == "normal"
        assert item["fact_id"] == item["memory_id"] and item["mood"] == "inferred"
        assert item["source_ids"] == item["objects"] == []

async def test_sdk_and_hub_share_lock_and_correct_offline(tmp_path, fake_embed, fake_llm, fake_jev):
    from test_shared_relations import project, save
    from memhub.writer.shared import process_write

    params = dict(storage_dir=str(tmp_path / "store"), mode="system1", embed=fake_embed,
                  llm=fake_llm, jev=fake_jev)
    initial = MemoryClient(**params)
    app = create_hub_app(hub_dir=tmp_path, client=initial, api_key="synthetic")
    async with app.router.lifespan_context(app):
        await save(initial, fake_llm, "desc", "青禾是我的个人助理项目。", project(role="subject", identity=True))
        first = await save(initial, fake_llm, "v", "青禾周五试用。", project())
        vector = initial.factory.vector
        original = vector.evidence_for([first])[first][0]["source_id"]
        project_id = vector.relations(versions=[first])[0]["to"]
        with pytest.raises(RuntimeError, match="占用"):
            MemoryClient(**params)
    await initial.aclose()
    with pytest.raises(RuntimeError, match="store"):
        MemoryClient(**dict(params, storage_dir=str(tmp_path)))
    sdk = MemoryClient(**params)
    try:
        second_hub = create_hub_app(hub_dir=tmp_path)
        with pytest.raises(RuntimeError, match="already owns"):
            async with second_hub.router.lifespan_context(second_hub):
                pytest.fail("离线客户端未关闭时不应启动第二个写者")
        assert (await sdk.get(first)).content == "青禾周五试用。"
        assert (await sdk.update(original, "伪造原话")).error_code == 409
        second = (await sdk.update(first, "青禾周日试用。")).memory_id
        assert second and (await sdk.update(first, "过期更正")).error_code == 409
        assert (await sdk.get(original)).content == "青禾周五试用。"
        assert (await sdk.get(second)).content == "青禾周日试用。"
        assert not sdk.factory.vector.evidence_for([second])[second]
        assert sdk.factory.vector.relations(versions=[second])[0]["to"] == project_id
        result = await process_write(sdk, write("q", "别主动提", mode="quiet", target=second,
                                              expected_use="normal"))
        assert result["outcome"] == "saved"
        assert second not in {m.memory_id for m in await sdk.list(user_id="default")}
        assert second in {m.memory_id for m in await sdk.list(user_id="default", include_history=True)}
        hits = await sdk.search(query="青禾周日试用。", user_id="default", min_score=0, raw_limit=5)
        assert "青禾周日试用" not in json.dumps(hits.to_dict(), ensure_ascii=False)
        assert (await sdk.delete(second)).success
        assert (await sdk.delete(second)).error_code == 409
        added = await sdk.add_raw(content="仅保留原话", user_id="default", session_id="local")
        assert added.success and (await sdk.get(added.memory_id)).content == "仅保留原话"
    finally:
        await sdk.aclose()
    reopened = MemoryClient(**params)
    app = create_hub_app(hub_dir=tmp_path, client=reopened, api_key="synthetic")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        base_url="http://hub/v1/hub/", transport=httpx.ASGITransport(app=app),
        headers={"Authorization": "Bearer synthetic"},
    ) as http:
        history = (await http.get(f"memories/{first}?view=history&purpose=history")).json()
        assert {item["memory_id"] for item in history["items"]} == {first, second}
        assert (await http.get(f"memories/{first}?view=current")).json()["state"] == "no_current"
        assert (await http.get(f"conversations/{original}?purpose=history")).json()["conversations"][0]["content"] == "青禾周五试用。"
    await reopened.aclose()


async def test_offline_archive_bulk_keeps_history_and_releases_lock(tmp_path, fake_embed, fake_llm, fake_jev):
    providers = dict(storage_dir=str(tmp_path / "store"), mode="system1", embed=fake_embed,
                     llm=fake_llm, jev=fake_jev)
    core = MemoryClient(**providers)
    app = create_hub_app(hub_dir=tmp_path, client=core, api_key="synthetic")
    async with app.router.lifespan_context(app):
        first = await core.add_raw(content="第一条来源", user_id="default", session_id="a")
        other = await core.add_raw(content="另一个人", user_id="other", session_id="b")
    await core.aclose()
    instance = tmp_path / "instance-id"
    original = instance.read_text()
    instance.write_text("wrong")
    with pytest.raises(RuntimeError, match="instance mismatch"):
        MemoryClient(**providers)
    instance.write_text(original)
    sdk = MemoryClient(**providers)
    try:
        with pytest.raises(RuntimeError, match="占用"):
            MemoryClient(**providers)
        assert not (await sdk.delete_bulk(user_id="default")).success
        assert (await sdk.delete_bulk(user_id="default", confirm=True)).deleted == 1
        assert not (await sdk.get(first.memory_id)).is_latest
        assert (await sdk.get(other.memory_id)).is_latest
        assert (await sdk.list(user_id="default", include_history=True))[0].content == "第一条来源"
    finally:
        await sdk.aclose()


async def test_preset_instance_rotates_token_and_keeps_sync(tmp_path, monkeypatch, fake_embed, fake_llm, fake_jev):
    monkeypatch.setenv("MEMHUB_HUB_INSTANCE_ID", "preset")
    for name in ("hook-recall", "project-views"):
        (tmp_path / name).mkdir()
    core = MemoryClient(storage_dir=str(tmp_path / "store"), mode="system1",
                        embed=fake_embed, llm=fake_llm, jev=fake_jev)
    try:
        app = create_hub_app(hub_dir=tmp_path, client=core, api_key="synthetic")
        async with app.router.lifespan_context(app):
            assert app.state.instance_id == "preset"
        assert not (tmp_path / "runtime.json").exists()
        rotated = create_hub_app(hub_dir=tmp_path, client=core, api_key="different")
        async with rotated.router.lifespan_context(rotated):
            assert rotated.state.api_key == "different"
            with pytest.raises(RuntimeError, match="already owns"):
                async with app.router.lifespan_context(app):
                    pytest.fail("第二个服务不能覆盖运行中的密钥")
        assert (tmp_path / "runtime-token").read_text().strip() == "different"
        app = create_hub_app(hub_dir=tmp_path, client=core)
        target = tmp_path / "cloud"
        (tmp_path / "hub.json").write_text(json.dumps({"sync": {"kind": "dir", "target": str(target)}}))
        async with app.router.lifespan_context(app):
            assert app.state.api_key == "different"
            assert app.state.syncer.cfg.target == str(target)
            await app.state.syncer.run_once()
        assert not (tmp_path / "runtime.json").exists()
    finally:
        await core.aclose()
