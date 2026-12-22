"""共享写入用合成来源和原生 Chroma、SQLite。"""
import asyncio

import pytest

from memhub.client import MemoryClient
from memhub.writer.shared import process_write, source_conflict, source_id


def write(message="m", mode="remember", **kwargs):
    return {
        "request_id": "request-" + message, "mode": mode,
        "source": {"client": "desk", "session": "s", "message": message,
                   "role": "user", "at": 1797800000, "actor": "me"},
        "content": "记住🌱青禾周五试用。", **kwargs,
    }


@pytest.fixture
async def client(tmp_storage, fake_embed, fake_llm, fake_jev):
    fake_llm.responses["extract"] = {
        "facts": [{"content": "青禾周五试用。", "speaker": "user", "durable": False}]
    }
    client = MemoryClient(storage_dir=tmp_storage, mode="system1",
                          embed=fake_embed, llm=fake_llm, jev=fake_jev)
    yield client
    await client.aclose()


async def test_cross_client_cas_and_historical_replay(client, fake_llm):
    vector = client.factory.vector
    scope = (client.settings.default_app_id, "default", "")
    request = write(span=[3, 10])
    original = await process_write(client, request)
    first = original["changes"][0]["memory_id"]
    assert original["changes"][0]["fact_id"] == first
    sid = source_id(scope, request["source"])
    assert vector.source_claims(sid) == [{"memory_id": first, "span": [3, 10]}]
    assert vector.get(sid).content == request["content"]
    assert vector.get(first).custom["creator_id"] == "me"
    assert vector.get(first).memory_at == request["source"]["at"]
    a = write("a", "correct", target=first, replacement="青禾周六试用。", content="改周六")
    a["source"]["client"] = "phone"
    b = write("b", "correct", target=first, replacement="青禾周日试用。", content="改周日")
    saved, conflict = await asyncio.gather(process_write(client, a), process_write(client, b))
    second = saved["changes"][0]["memory_id"]
    assert conflict == {"outcome": "conflict", "changes": [], "current": {"memory_id": second}}
    assert vector.fact_versions(first) == [first, second]
    assert vector.get(first).superseded_by == [second]
    assert vector.get(second).content == a["replacement"]
    assert vector.get(second).session_id == vector.get(first).session_id == "desk:s"
    assert vector.evidence_for([second])[second] == [
        {"source_id": source_id(scope, a["source"]), "span": [0, 3]}]
    assert await process_write(client, a) == saved
    archive = write("c", "archive", target=second, expected_use="normal", content="归档")
    assert (await process_write(client, archive))["outcome"] == "saved"
    assert vector.get(second).custom["archived"]
    assert len(vector.evidence_for([second])[second]) == 1
    for operation in (b, archive):
        sid = source_id(scope, operation["source"])
        assert vector.get(sid).custom["maintenance"]
        assert vector.source_claims(sid) == []
    for payload, receipt in ((request, original), (a, saved), (archive, await process_write(client, archive))):
        assert await process_write(client, dict(payload, request_id="new")) == dict(receipt, reused=True)
    assert len(fake_llm.calls) == 1
    assert vector.fact_versions(first) == [first, second]
    assert source_conflict(vector, scope, dict(request, content="换正文"))
    assert (await process_write(client, dict(request, content="换正文")))["outcome"] == "conflict"


async def test_interrupted_plan_recovers_once(client, fake_llm, monkeypatch):
    store = client.factory.vector
    original = store._history.append

    def crash(**kwargs):
        if kwargs["new"]["layer"] == "L1_FACT":
            raise OSError("synthetic power loss")
        original(**kwargs)

    with monkeypatch.context() as ctx:
        ctx.setattr(store._history, "append", crash)
        with pytest.raises(OSError, match="power loss"):
            await process_write(client, write())
    receipt = await process_write(client, write())
    mid = receipt["changes"][0]["memory_id"]
    assert store.fact_versions(mid) == [mid]
    assert len(store.evidence_for([mid])[mid]) == 1
    assert len(fake_llm.calls) == 1


async def test_evidence_only_restart(client, tmp_storage, monkeypatch):
    store = client.factory.vector
    receipt = await process_write(client, write())
    mid = receipt["changes"][0]["memory_id"]
    scope = (client.settings.default_app_id, "default", "")
    extra = write("other", mode="auto")
    await process_write(client, extra)
    sid = source_id(scope, extra["source"])
    edge = {"memory_id": mid, "source_id": sid, "span": [3, 10]}
    with monkeypatch.context() as ctx:
        def crash(*args):
            raise OSError("power loss")
        ctx.setattr(store, "_finish_plan", crash)
        with pytest.raises(OSError, match="power loss"):
            store.apply_version_plan(
                nodes=[], archives=[], expected={mid: 0}, scope=scope, request_key="support",
                shared={"evidence": [edge], "result": receipt},
            )
    recovered = type(store)(tmp_storage)
    try:
        assert recovered.source_claims(sid) == [{"memory_id": mid, "span": [3, 10]}]
        assert recovered.completed_request("support")["result"] == receipt
        assert len(recovered.evidence_for([mid])[mid]) == 2
    finally:
        recovered.close()


async def test_legacy_edit_and_raw_archive_do_not_invent_evidence(client):
    vector = client.factory.vector
    first = (await process_write(client, write()))["changes"][0]["memory_id"]
    edit = {"mode": "correct", "legacy_edit": True, "target": first,
            "request_id": "legacy", "replacement": "周日试用"}
    second = (await process_write(client, edit))["changes"][0]["memory_id"]
    assert vector.evidence_for([second]) == {second: []}
    assert vector.get(second).session_id == vector.get(first).session_id == "desk:s"
    assert vector.get(second).custom["source_ids"] == []
    raw_id = vector.get(first).custom["source_ids"][0]
    archive = {"mode": "archive", "legacy_edit": True, "target": raw_id,
               "request_id": "legacy2", "expected_use": "normal"}
    assert (await process_write(client, archive))["outcome"] == "saved"
    assert not vector.get(raw_id).is_latest


async def test_failed_extraction_resumes_without_rewriting_source(client, fake_llm):
    request = write()
    vector = client.factory.vector
    scope = (client.settings.default_app_id, "default", "")
    sid = source_id(scope, request["source"])
    def fail(**kwargs):
        raise OSError("model offline")
    fake_llm.responses["extract"] = fail
    with pytest.raises(OSError, match="model offline"):
        await process_write(client, request)
    assert vector.get(sid).content == request["content"]
    assert vector.source_claims(sid) == []
    fake_llm.responses["extract"] = {"facts": [{"content": "青禾周五试用"}]}
    assert (await process_write(client, request))["outcome"] == "saved"
    assert len(vector.source_claims(sid)) == 1
    assert vector.get(sid).revision == 0


async def test_legacy_procedure_keeps_index_and_boundary(client):
    from dataclasses import asdict

    from memhub.coding.types import CodingMemoryDraft, procedure_detail
    from memhub.types import Layer, MemoryNode

    draft = CodingMemoryDraft(task="修复竞态", solution="旧办法", workspace_id="/w/repo",
                              boundary_scope="strict", session_id="s1")
    node = MemoryNode(content=draft.content(), kind="procedure", layer=Layer.L1_FACT,
                      user_id="default", app_id=client.settings.default_app_id,
                      session_id=draft.session_id, custom={"procedure": asdict(draft.detail())},
                      embedding=await client.factory.embed.embed(draft.index_text()))
    client.factory.vector.upsert([node])
    result = await process_write(client, {
        "request_id": "procedure-edit", "mode": "correct", "legacy_edit": True,
        "target": node.node_id, "replacement": "用会话锁",
    })
    current = client.factory.vector.get(result["changes"][0]["memory_id"])
    detail = procedure_detail(current)
    assert current.session_id == draft.session_id
    assert detail.task == draft.task and detail.workspace_id == draft.workspace_id
    assert detail.solution == "用会话锁"
