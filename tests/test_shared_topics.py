"""仅用合成个人条目与临时 Vault 验证专题和版本事务。"""
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from test_shared_files import upload, write
from test_shared_roundtrip import service
from test_shared_relations import project, save
from test_shared_sources import client, select, turn

from memhub.hub import wiki
from memhub.writer.shared import process_write


@pytest.fixture
async def hub(client, tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("MEMHUB_WIKI_DIR", str(vault))
    app = FastAPI()
    app.state.client = client
    app.state.queue = Mock()
    hits = []

    async def recall(body):
        assert body.query == "进展" and body.raw_limit == 0 and body.purpose == "auto"
        return {"memories": {"normal": [{"memory_id": mid} for mid in hits]}}

    wiki.install_topic_routes(app, tmp_path, lambda: None, recall)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://hub/v1/hub/") as http:
        yield http, vault, hits


async def put(http, key, title, revision=0, status=200, **fields):
    response = await http.put("topics/" + key, json=dict(title=title, revision=revision, **fields))
    assert response.status_code == status, response.text
    return response.json()


async def publish(http):
    return (await http.post("./topics:publish")).json()["publication"]


async def test_tag_and_current_members(hub, client, fake_llm):
    http, vault, _ = hub
    mid = await save(client, fake_llm, "desc", "青禾是我的助理项目。", project(role="subject", identity=True))
    eid = client.factory.vector.relations(versions=[mid])[0]["to"]
    await put(http, "root", "求职", object_ids=[eid])
    await put(http, "sub", "工作", parent_id="root", tags=["经历"])
    await put(http, "root", "改名", 1, 422, parent_id="sub")
    await put(http, "root", "并发", 0, 409)
    await put(http, "leaf", "无父", 0, 422, parent_id="missing")
    assert (await http.get("topics/root")).json()["children"][0]["id"] == "sub"
    assert not (await http.get("topics/sub")).json()["items"]
    tag = select(turn("贴标签", key="t"), mode="tag", target=mid, before=[], after=["经历"])
    assert (await process_write(client, tag))["outcome"] == "saved"
    assert (await process_write(client, dict(tag, request_id="again")))["reused"]
    assert (await process_write(client, dict(tag, after=["新标签"])))["outcome"] == "conflict"
    assert not (await publish(http))["pending"]
    assert len(list(vault.glob("object-*.md"))) == 1
    path = vault / f"fact-{mid}.md"
    text = path.read_text(encoding="utf8")
    assert "[[topic-sub|" in text and "[[topic-root|" in text and "[[object-" in text
    assert "/ui#source=" in text and "memory=" + mid in text
    result = await process_write(client, select(turn("改正", key="fix"), mode="correct",
                                                target=mid, replacement="青禾是我的个人助理项目。"))
    new = result["changes"][0]["memory_id"]
    assert (await http.get("topics/sub")).json()["items"][0]["memory_id"] == new
    assert (await http.get("topics")).json()["publication"]["pending"]
    await publish(http)
    assert "memory=" + new in path.read_text(encoding="utf8")
    await process_write(client, select(turn("停用", key="shh"), mode="quiet", target=new, expected_use="normal"))
    await publish(http)
    assert not path.exists()
    assert all("青禾" not in p.read_text(encoding="utf8") for p in vault.glob("*.md"))


async def test_query_changes_offline_conflict_and_retry(hub, client, fake_llm):
    http, vault, hits = hub
    await put(http, "watch", "关注", query="进展")
    await put(http, "other", "其他")
    personal = vault / "topic-watch.md"
    personal.write_text("手写", encoding="utf8")
    status = await publish(http)
    assert status["pending"] and "topic-watch.md" in status["errors"][0]
    assert personal.read_text(encoding="utf8") == "手写"
    personal.rename(vault / "my-note.md")
    assert not (await publish(http))["pending"]
    unchanged = (vault / "topic-other.md").stat().st_mtime_ns
    mid = await save(client, fake_llm, "new", "我觉得本次项目没什么技术含量。")
    hits.append(mid)
    vault.rename(vault.with_name("offline"))
    assert "离线" in (await publish(http))["errors"][0] and not vault.exists()
    vault.with_name("offline").rename(vault)
    assert not (await publish(http))["pending"]
    assert (vault / "topic-other.md").stat().st_mtime_ns == unchanged
    assert "技术含量" in personal.read_text(encoding="utf8")
    path = vault / f"fact-{mid}.md"
    path.write_text("本人改动", encoding="utf8")
    hits.clear()
    assert path.name in (await publish(http))["errors"][0]
    assert path.read_text(encoding="utf8") == "本人改动"
    assert "技术含量" not in personal.read_text(encoding="utf8")


async def test_superseded_during_render(hub, client, fake_llm, monkeypatch):
    http, vault, _ = hub
    mid = await save(client, fake_llm, "d", "青禾交付。")
    await put(http, "x", "项目", fact_ids=[mid])

    async def revoke(core, items):
        await process_write(core, select(turn("撤下", key="stop"), mode="quiet",
                                         target=mid, expected_use="normal"))
        return []

    monkeypatch.setattr(wiki, "topic_insights", revoke)
    assert (await publish(http))["pending"]
    assert not list(vault.iterdir())


async def test_hub_fixed_file_insights_and_revocation_before_query(service, tmp_path, monkeypatch, fake_llm):
    state, http = service
    vault = tmp_path / "wiki"
    vault.mkdir()
    monkeypatch.setenv("MEMHUB_WIKI_DIR", str(vault))
    first = await save(state.client, fake_llm, "a", "当时我觉得项目没什么技术含量。")
    second = await save(state.client, fake_llm, "b", "后来联调花了整整三天。")
    version = (await upload(http, "report", "报告.txt", b"evidence"))["file"]["file_version"]
    assert (await write(http, "proof", "attach", version, target=first))["outcome"] == "saved"

    async def insight(core, items):
        return [dict(content="需要结合经历判断", supports=[first], counterexamples=[second],
                     conditions="这次联调", open_question="其他项目呢？")]

    monkeypatch.setattr(wiki, "topic_insights", insight)
    await put(http, "examples", "经历", fact_ids=[first, second])
    assert not (await publish(http))["pending"]
    page = vault / "topic-examples.md"
    assert f"反例 · [[fact-{second}" in page.read_text(encoding="utf8")
    file_page = vault / f"file-{version}.md"
    text = file_page.read_text(encoding="utf8")
    assert "file=" + version in text and first in text and "evidence" not in text
    assert "[[file-" + version in (vault / f"fact-{first}.md").read_text(encoding="utf8")
    await process_write(state.client, select(turn("撤下", key="remove"), mode="quiet",
                                             target=first, expected_use="normal"))
    await put(http, "examples", "经历", 1, query="进展")

    async def offline(**kwargs):
        raise ConnectionError("合成查询离线")

    monkeypatch.setattr(state.client, "search", offline)
    with pytest.raises(ConnectionError):
        await publish(http)
    assert not file_page.exists() and not page.exists()
    assert (await http.get("topics")).json()["publication"]["pending"]


async def test_automatic_successor_keeps_tags(client, fake_llm, fake_jev):
    first = await save(client, fake_llm, "v1", "青禾约在周五试用。")
    await process_write(client, select(turn("加标签", key="tag"), mode="tag", target=first,
                                       before=[], after=["跟进"]))
    fake_jev.responses = {"p0:target": first, "p0:action": "ADD_OVERRIDE"}
    second = await save(client, fake_llm, "v2", "青禾改在周六试用。")
    updated = client.factory.vector.get(second)
    assert updated.supersedes == [first]
    assert "跟进" in updated.tags
