"""独立的个人 Hub，在真实存储上核验召回、用途和有向关系。"""
import json

import httpx
import pytest

from memhub.client import MemoryClient
from memhub.hub.server import create_hub_app
from memhub.types import Layer, MemoryNode


@pytest.fixture
async def lookup(tmp_path, fake_embed, fake_llm, fake_jev):
    client = MemoryClient(storage_dir=str(tmp_path / "store"), mode="system1",
                          embed=fake_embed, llm=fake_llm, jev=fake_jev)
    app = create_hub_app(hub_dir=tmp_path, client=client, api_key="fixture", queue_retry_seconds=0)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        base_url="http://fixture/v1/hub/", transport=httpx.ASGITransport(app=app),
        headers={"Authorization": "Bearer fixture"},
    ) as http:
        yield client, http
    await client.aclose()


async def write(http, rid, content, **params):
    source = dict(client="desk", session="s", message=rid, role="user", at=1700000000)
    r = await http.post("writes", json=dict(request_id=rid, content=content, source=source,
                                              wait=True, **params))
    assert r.status_code == 200, r.text
    job = r.json()
    assert job["status"] == "done", job
    assert job["result"]["outcome"] == "saved", job
    return job["result"]["changes"][0]["memory_id"]


async def add(http, llm, rid, text, entities, links=(), kind="fact"):
    llm.responses["extract"] = {"facts": [
        dict(content=text, message=1, type=kind, quote=text, speaker="user", entities=entities, links=links)
    ]}
    return await write(http, rid, text, mode="auto")


async def ask(http, query, **kw):
    r = await http.post("recall", json=dict({"query": query, "raw_limit": 0}, **kw))
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("reverse", [False, True])
async def test_project_from_description_and_selection(lookup, fake_llm, reverse):
    client, http = lookup
    name = dict(name="青禾", type="project")
    if not reverse:
        await add(http, fake_llm, "desc", "青禾是我的个人助理项目。", [dict(name, role="subject", identity=True)])
        first = await ask(http, "青禾")
        assert first["objects"] and not first["memories"]["normal"]
    progress = await add(http, fake_llm, "progress", "青禾的登录页已联调。", [dict(name, role="project")], kind="progress")
    if reverse:
        await add(http, fake_llm, "desc", "青禾是我的个人助理项目。", [dict(name, role="subject", identity=True)])
    await add(http, fake_llm, "other", "设备采购也已完成。", [], kind="progress")
    answer = await ask(http, "个人助理项目")
    obj, = answer["objects"]
    row, = answer["memories"]["normal"]
    assert row["memory_id"] == progress and row["path"] == [obj["basis"], obj["id"], progress]
    selected = await ask(http, "它有何进度", context={"objects": [obj["id"]]})
    assert selected["objects"] == [obj]
    assert selected["memories"]["normal"][0]["objects"] == [obj["id"]]
    detail = (await http.get("memories/" + progress)).json()
    assert detail["relations"][0]["to"] == obj["id"]


async def test_description_competes_on_distinguishing_terms(lookup, fake_llm, fake_embed, monkeypatch):
    _, http = lookup
    calls = []

    def embed(text):
        calls.append(text)
        # 两个身份都通过语义门槛，模拟共享描述很相似的邻居。
        if text.startswith("白露"):
            return [0.8, 0.6] + [0.0] * 62
        return [1.0] + [0.0] * 63

    monkeypatch.setattr(fake_embed, "embed_sync", embed)
    for name, topic in (("青禾", "个人助理"), ("白露", "个人理财"), ("云杉", "个人助理")):
        entity = dict(name=name, type="project")
        await add(http, fake_llm, name, f"{name}是我的{topic}项目。",
                  [dict(entity, role="subject", identity=True)])
        await add(http, fake_llm, name + "进度", f"{name}完成联调。",
                  [dict(entity, role="project")], kind="progress")

    calls.clear()
    query = "我的个人助理项目进度"
    result = await ask(http, query)
    assert calls == [query]
    assert {o["name"] for o in result["objects"]} == {"青禾", "云杉"}
    assert {r["content"] for r in result["memories"]["normal"]} == {"青禾完成联调。", "云杉完成联调。"}
    comparison = await ask(http, "比较个人助理和个人理财项目")
    assert {o["name"] for o in comparison["objects"]} == {"青禾", "白露", "云杉"}


async def test_links_and_hidden_support(lookup, fake_llm):
    _, http = lookup
    first, second = "林青负责采购模块。", "采购模块依赖库存服务。"
    person = dict(name="林青", type="person", role="subject")
    module = dict(name="采购模块", type="module", role="participant")
    service = dict(name="库存服务", type="service", role="participant")
    a = await add(http, fake_llm, "a", first, [person, module],
                  [{"from": "林青", "relation": "负责", "to": "采购模块"}])
    b = await add(http, fake_llm, "b", second, [module, service],
                  [{"from": "采购模块", "relation": "依赖", "to": "库存服务"}])
    q = "林青负责的模块依赖哪个服务"
    result = await ask(http, q)
    assert [e["basis"] for e in result["links"]] == [[a], [b]], result
    assert {row["memory_id"] for row in result["memories"]["normal"]} == {a, b}
    cut = await ask(http, q, limit=1)
    assert cut["truncated"] and len(cut["links"]) == 1
    await write(http, "quiet", "不要再主动提库存服务", mode="quiet", target=b, expected_use="normal")
    hidden = await ask(http, q, raw_limit=3)
    assert "库存服务" not in json.dumps(hidden, ensure_ascii=False)
    assert (await http.get("memories/" + b)).status_code == 404
    explicit = await ask(http, "库存服务", purpose="explicit")
    assert explicit["memories"]["normal"][0]["use"] == "quiet"
    await write(http, "archive", "归档这条", mode="archive", target=b, expected_use="quiet")
    assert "库存服务" not in json.dumps(await ask(http, q), ensure_ascii=False)
    history = await ask(http, "库存服务", purpose="history")
    assert history["memories"]["normal"][0]["state"] == "archived"


@pytest.mark.parametrize("size", [40, 400])
async def test_bounded_query(lookup, fake_embed, monkeypatch, size):
    client, http = lookup
    vector = client.factory.vector
    params = dict(app_id=client.settings.default_app_id, user_id="default", agent_id="", session_id="s")
    vector.upsert([MemoryNode(content=f"第{i}条", layer=Layer.L1_FACT,
                              embedding=fake_embed.embed_sync(str(i)), **params) for i in range(size)])
    counts = []
    embed_calls = []
    original = vector.get_by_ids

    def record(ids):
        counts.append(len(ids))
        return original(ids)

    async def embed(text):
        embed_calls.append(text)
        return fake_embed.embed_sync(text)

    monkeypatch.setattr(vector, "get_by_ids", record)
    monkeypatch.setattr(fake_embed, "embed", embed)
    result = await ask(http, "第8条", raw_limit=1, limit=4)
    assert len(embed_calls) == 1
    assert len(result["memories"]["normal"]) == 4 and result["truncated"]
    assert max(counts) < 40
    print(f"size={size}, query_embeddings={len(embed_calls)}, vector_batches={counts}")


async def test_one_shared_source_limited_fragment_and_no_related_disclosure(lookup, fake_llm):
    client, http = lookup
    a, b = "青禾试用日期周五。", "设备采购已经完成。"
    fake_llm.responses["extract"] = {"facts": [
        dict(quote=t, content=t, speaker="user", message=1, type="fact") for t in (a, b)
    ]}
    first = await write(http, "mixed", a + b, mode="auto")
    detail = (await http.get(f"memories/{first}")).json()
    raw = detail["source_ids"][0]
    assert a in json.dumps(await ask(http, "试用日期", raw_limit=2), ensure_ascii=False)
    await write(http, "quiet1", "别主动提这件事", mode="quiet", target=first, expected_use="normal")
    for purpose in ("auto", "explicit"):
        body = await ask(http, "青禾项目预算", raw_limit=3, purpose=purpose)
        assert "试用日期" not in json.dumps(body, ensure_ascii=False)
        result = (await http.get(f"conversations/{raw}?context_turns=0&purpose={purpose}")).json()
        assert [part["content"] for part in result["conversations"]] == [b]
    assert not (await ask(http, "试用日期", raw_limit=2))["conversations"]
    assert (await ask(http, "设备采购", raw_limit=2))["conversations"][0]["content"] == b
    assert (await ask(http, "试用日期", purpose="explicit"))["memories"]["normal"][0]["memory_id"] == first


async def test_rename_old_term_and_two_replacements(lookup, fake_llm):
    _, http = lookup
    label = dict(name="青禾", type="project", role="subject", identity=True)
    await add(http, fake_llm, "label", "青禾是个人助理项目。", [label])
    old = await add(http, fake_llm, "progress", "青禾周五试用。",
                    [dict(name="青禾", type="project", role="project")], kind="progress")
    await add(http, fake_llm, "rename", "原来的青禾现在叫云舟。",
              [dict(label, name="云舟", previous_name="青禾")])
    second = await write(http, "corr1", "改到周六", target=old, replacement="云舟周六试用。", mode="correct")
    third = await write(http, "corr2", "改到周日", target=second, replacement="云舟周日试用。", mode="correct")
    result = await ask(http, "青禾")
    assert result["objects"][0]["name"] == "云舟"
    assert third in {r["memory_id"] for r in result["memories"]["normal"]}
    assert "周五" not in json.dumps(result, ensure_ascii=False)
    await add(http, fake_llm, "later", "云舟也是另一个阅读项目。", [dict(label, name="云舟")])
    assert len((await ask(http, "云舟"))["objects"]) == 2


async def test_only_object_name_does_not_unlock_quiet_item(lookup, fake_llm):
    _, http = lookup
    label = dict(name="青禾", type="project")
    await add(http, fake_llm, "desc", "青禾是个人助理项目。", [dict(label, role="subject", identity=True)])
    mid = await add(http, fake_llm, "pg", "青禾试用日期周五。", [dict(label, role="project")], kind="progress")
    await write(http, "quiet", "别主动提这件事", mode="quiet", target=mid, expected_use="normal")
    for query in ("青禾", "青禾项目预算"):
        result = await ask(http, query, purpose="explicit", raw_limit=3)
        assert result["objects"] and "周五" not in json.dumps(result, ensure_ascii=False)
    result = await ask(http, "青禾试用日期", purpose="explicit")
    assert result["memories"]["normal"][0]["memory_id"] == mid


async def test_derived_content_and_original_actor_follow_use(lookup, fake_llm, fake_embed):
    client, http = lookup
    ids = []
    for actor, text in [("a1", "实验结束后我会整理简历。"), ("a2", "我会处理参会安排。")]:
        fake_llm.responses["extract"] = {"facts": [
            dict(content=text, message=1, type="fact", quote=text, speaker="assistant", mood="committed")
        ]}
        body = dict(request_id=actor, source=dict(client="desk", session=actor),
                    messages=[dict(message=actor, content=text, role="assistant", actor=actor, at=1722000000)],
                    wait=True, mode="auto")
        response = (await http.post("writes", json=body)).json()
        mid = response["result"]["changes"][0]["memory_id"]
        row = (await http.get("memories/" + mid)).json()
        assert row["creator_id"] == row["actor"] == actor
        ids.append(mid)
    summary = MemoryNode(content="助理将处理简历和参会安排", layer=Layer.L3_DERIVED,
                         app_id=client.settings.default_app_id, user_id="default", agent_id="",
                         custom={"source_ids": ids}, embedding=fake_embed.embed_sync("助理"))
    client.factory.vector.upsert([summary])
    assert (await http.get("memories/" + summary.node_id)).status_code == 200
    await write(http, "pause", "别主动提简历", mode="quiet", target=ids[0], expected_use="normal")
    assert (await http.get("memories/" + summary.node_id)).status_code == 404
    assert (await http.get("memories/" + ids[1])).json()["actor"] == "a2"
