"""合成消息经过真实 HTTP 路由、队列、原话和提炼，再按用途读取。"""
import json

import httpx
import pytest

from memhub.client import MemoryClient
from memhub.hub.client import HubClient
from memhub.hub.config import CursorStore
from memhub.hub.server import create_hub_app
from memhub.hub.sources import register_prompt, resolve_prompt, scan_file
from memhub.types import Layer
from memhub.writer.shared import source_id


@pytest.fixture
async def service(tmp_path, fake_embed, fake_llm, fake_jev):
    client = MemoryClient(storage_dir=str(tmp_path / "store"), mode="system1",
                          embed=fake_embed, llm=fake_llm, jev=fake_jev)
    app = create_hub_app(hub_dir=tmp_path, client=client, api_key="fixture", queue_retry_seconds=0)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        base_url="http://fixture/v1/hub/", transport=httpx.ASGITransport(app=app),
        headers={"Authorization": "Bearer fixture"},
    ) as http:
        yield app.state, http
    await client.aclose()


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("answers", [0, 2])
async def test_tool_receipt_without_unique_reply_stays_on_turn(service, fake_llm, fake_jev, deferred, answers):
    state, http = service
    fake_jev.responses = {"scene": "CODING"}
    fake_llm.responses["json"] = {"candidates": []}
    body = dict(request_id="no-reply", wait=True, mode="auto", raw_only=deferred,
                source=dict(client="desk", session="s"),
                messages=[dict(message="u1", role="user", content="检查数据库", at=1700000000)],
                tool_files=[], tool_signals=[dict(tool="shell", call_id="c", target="check-wal", ok=True)])
    for i in range(answers):
        body["messages"].append(dict(message=f"a{i}", role="assistant", content=f"阶段 {i}", at=1700000001+i))
    job = (await http.post("writes", json=body)).json()
    assert job["status"] == "done", job
    if deferred:
        assert queued(state, "no-reply")["tool_signals"][0]["call_id"] == "c"
        assert (await http.post("extract")).json()["queued"] == 1
        assert (await state.queue.wait("no-reply"))["status"] == "done"
    raws = state.client.factory.vector.get_many({"layer": Layer.L0_RAW.value}, limit=None)
    assert len(raws) == 1 + answers and all("tool_signals" not in r.custom for r in raws)
    assert queued(state, "no-reply") == {"request_id": "no-reply"}
    proposal, = [json.loads(c["user"]) for c in fake_llm.calls if "check-wal" in c["user"]]
    assert proposal["tool_signals"][0]["target"] == "check-wal"


def queued(state, rid):
    row = state.queue._conn.execute("SELECT payload FROM hub_writes WHERE request_id=?", (rid,)).fetchone()
    return json.loads(row[0])


@pytest.mark.parametrize("kind", ["content", "dialogue", "trajectory"])
async def test_old_raw_promotes_once(service, kind, fake_llm, monkeypatch):
    state, http = service
    fake_llm.responses["extract"] = {"facts": []}
    content = "青禾阶段一\n[assistant]: 这行仍属本人"
    messages = [{"role": "user", "content": content}, {"role": "assistant", "content": "好的"}]
    if kind == "trajectory":
        messages.insert(1, {"role": "tool", "content": "合成工具返回"})
    payload = {"content": content} if kind == "content" else {"messages": messages}
    raw = (await http.post("writes", json=dict(payload, request_id="old", raw_only=True, wait=True))).json()
    assert raw["status"] == "done", raw
    sid = raw["result"]["memory_id"]
    saved = queued(state, "old")
    if kind == "trajectory":
        assert saved["messages"] == messages
    else:
        assert saved["legacy_raw"] == sid and "content" not in saved and "messages" not in saved
    seen = []
    add = state.client.add

    async def observe(**kwargs):
        seen.append(kwargs["messages"] or kwargs["content"])
        return await add(**kwargs)

    monkeypatch.setattr(state.client, "add", observe)
    assert (await http.post("extract")).json() == {"queued": 1}
    job = await state.queue.wait("old")
    assert job["status"] == "done" and job["result"]["memory_id"] == sid, job
    assert seen == [content if kind == "content" else messages]
    assert queued(state, "old") == {"request_id": "old"}
    assert (await http.post("extract")).json() == {"queued": 0}


@pytest.mark.parametrize("payload,roles", [
    ({"content": "背景尚未指明"}, ["unknown"]),
    ({"messages": [{"content": "第一项"}, {"content": "第二项", "role": "user"}]}, ["unknown", "user"]),
])
async def test_unlocated_auto_distinguishes_messages(service, payload, roles, fake_llm):
    state, http = service
    fake_llm.responses["extract"] = {"facts": []}
    body = dict(payload, request_id="anon", mode="auto", wait=True)
    job = (await http.post("writes", json=body)).json()
    assert job["status"] == "done" and job["result"]["outcome"] == "raw", job
    assert (await http.post("writes", json=body)).json() == job
    sources = [{"client": "hub", "session": "anon", "message": f"anon:{i}"} for i in range(len(roles))]
    ids = [source_id((state.client.settings.default_app_id, "default", ""), s) for s in sources]
    for sid, role in zip(ids, roles):
        row, = (await http.get(f"conversations/{sid}?context_turns=0")).json()["conversations"]
        assert row["role"] == role
    assert len(fake_llm.calls) == 1


async def test_delayed_turn_reuses_raw_and_preserves_each_source(service, fake_llm):
    state, http = service
    origin = {"client": "home", "session": "S"}
    texts = ["青禾登录页已联调。", "采购单已提交。"]
    messages = [dict(message=str(i), role="user", actor="本人", at=1700000000+i, content=text)
                for i, text in enumerate(texts)]
    messages.append(dict(message="a", role="assistant", at=1700000002, content="我记下了。"))
    fake_llm.responses["extract"] = {"facts": [
        dict(content=text, speaker="user", type="progress", message=i+1, quote=text)
        for i, text in enumerate(texts)
    ]}
    request = dict(request_id="round", source=origin, messages=messages, wait=True, raw_only=True)
    raw = (await http.post("writes", json=request)).json()
    assert raw["status"] == "done" and raw["result"]["outcome"] == "raw", raw
    saved = queued(state, "round")
    assert len(saved["raw_ids"]) == 3 and "messages" not in saved and not fake_llm.calls
    assert state.queue._conn.execute("SELECT event_at FROM hub_writes").fetchone()[0] == 1700000000
    job = (await http.post("writes", json=dict(request, raw_only=False))).json()
    assert job["status"] == "done" and job["result"]["outcome"] == "saved", job
    assert (await http.get("writes/round")).json() == job
    changes = job["result"]["changes"]
    assert len({c["fact_id"] for c in changes}) == 2
    for change in changes:
        item = (await http.get("memories/" + change["memory_id"])).json()
        i = texts.index(item["content"])
        assert item["evidence"] == [{"source_id": saved["raw_ids"][i], "span": [0, len(texts[i])]}]
        assert item["memory_at"] == messages[i]["at"] and item["actor"] == "本人"
    assert len(fake_llm.calls) == 1
    replay = (await http.post("writes", json=dict(request, raw_only=False, request_id="scan"))).json()
    assert replay["result"]["reused"] and replay["result"]["changes"] == changes
    assert len(fake_llm.calls) == 1


@pytest.mark.parametrize("located", [True, False])
async def test_raw_assistant_references_follow_archived_version(service, fake_llm, located):
    state, http = service
    text = "青禾周五试用。"
    fake_llm.responses["extract"] = {"facts": [dict(content=text, speaker="user", quote=text)]}
    origin = {"client": "desk", "session": "S"}
    src = dict(origin, message="u", role="user", at=1700000000)
    job = (await http.post("writes", json=dict(request_id="user", mode="remember", source=src,
                                               content=text, wait=True))).json()
    mid = job["result"]["changes"][0]["memory_id"]
    ref = {"memory_id": mid}
    if located:
        ref["span"] = [0, len(text)]
    answer = dict(message="a", role="assistant", content=text+"另有一项。", at=1700000001, references=[ref])
    body = dict(request_id="bot", source=origin, messages=[answer], raw_only=True, wait=True)
    assert (await http.post("writes", json=body)).json()["status"] == "done"
    sid, = queued(state, "bot")["raw_ids"]
    url = f"conversations/{sid}?context_turns=0"
    assert text in (await http.get(url)).text
    assert (await http.get(url+"&start=1")).status_code == 422
    assert (await http.delete(f"memories/{mid}")).status_code == 200
    for purpose in ("auto", "explicit"):
        reply = await http.get(url+"&purpose="+purpose)
        assert text not in reply.text
        if located:
            row, = reply.json()["conversations"]
            assert row["content"] == "另有一项。" and row["span"][0] == len(text)
        else:
            assert reply.status_code == 404
    assert text in (await http.get(url+"&purpose=history")).text
    assert text not in (await http.get("memories?purpose=auto")).text
    assert text not in (await http.post("recall", json={"query": "青禾周五试用", "raw_limit": 5})).text
    assert (await http.post("writes", json=dict(body, request_id="changed",
                                                 messages=[dict(answer, references=[])]))).status_code == 409


@pytest.mark.parametrize("shared", [True, False])
async def test_archive_before_extract_never_turns_raw_into_fact(service, shared, fake_llm):
    state, http = service
    body = dict(request_id="raw", content="青禾周五试用。", raw_only=True, wait=True)
    if shared:
        body["mode"] = "auto"
    job = (await http.post("writes", json=body)).json()
    sid = queued(state, "raw")["raw_ids"][0] if shared else job["result"]["memory_id"]
    assert (await http.delete(f"memories/{sid}")).status_code == 200
    assert (await http.post("extract")).json() == {"queued": 1}
    final = await state.queue.wait("raw")
    assert final["status"] == "done" and not final["raw_only"]
    assert final["result"] == ({"outcome": "conflict", "changes": []} if shared else {"skipped": "archived"})
    assert not fake_llm.calls
    assert "青禾" not in (await http.get("memories?purpose=auto")).text


async def test_derived_versions_require_all_original_dependencies(service, fake_llm):
    _, http = service
    origin = {"client": "desk", "session": "S"}
    versions = []
    for i, text in enumerate(["青禾周五试用。", "我建议周四安排预演。", "我会准备预演清单。"]):
        role = "assistant" if i else "user"
        fake_llm.responses["extract"] = {"facts": [dict(content=text, speaker=role, quote=text, message=1)]}
        message = dict(message=str(i), role=role, at=1700000000+i, content=text)
        if i:
            message["references"] = [{"memory_id": versions[-1]}]
        body = dict(request_id=str(i), source=origin, messages=[message], wait=True)
        job = (await http.post("writes", json=body)).json()
        assert job["result"]["outcome"] == "saved", job
        mid = job["result"]["changes"][0]["memory_id"]
        assert (await http.get(f"memories/{mid}")).json()["content"] == text
        versions.append(mid)
    assert (await http.delete(f"memories/{versions[0]}")).status_code == 200
    for mid in versions[1:]:
        assert (await http.get(f"memories/{mid}")).status_code == 404
        assert (await http.get(f"memories/{mid}?view=current")).status_code == 404
        assert (await http.get(f"memories/{mid}?purpose=history")).status_code == 200
    assert "预演" not in (await http.get("memories?purpose=auto")).text


async def test_short_source_keeps_unrelated_current_excerpt(service, fake_llm):
    _, http = service
    first, second = "青禾周五试用。", "设备已经到货。"
    fake_llm.responses["extract"] = {"facts": [
        dict(content=text, quote=text, speaker="user", message=1) for text in (first, second)
    ]}
    body = dict(request_id="pair", wait=True, content=first+second,
                source=dict(client="desk", session="S", message="u", role="user", at=1700000000))
    job = (await http.post("writes", json=body)).json()
    old, current = job["result"]["changes"]
    sid, = (await http.get("memories/" + current["memory_id"])).json()["source_ids"]
    assert (await http.delete("memories/" + old["memory_id"])).status_code == 200
    url = f"conversations/{sid[:8]}?context_turns=0"
    row, = (await http.get(url)).json()["conversations"]
    assert row["content"] == second and row["span"] == [len(first), len(first+second)]
    assert (await http.get(url+"&purpose=history")).json()["conversations"][0]["content"] == first+second


async def test_prompt_then_scan_shares_one_source_and_protects_answer(service, tmp_path, fake_llm):
    state, http = service
    local = tmp_path / "desktop"
    path = tmp_path / "rollout-synthetic.jsonl"
    quote = "青禾周五试用。"
    prompt = "记住" + quote
    stamp = "2026-01-01T10:00:00Z"
    records = [{"type": "session_meta", "payload": {"id": "S"}},
               {"type": "event_msg", "timestamp": stamp,
                "payload": {"type": "user_message", "message": prompt, "id": "user"}}]
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    locator = await register_prompt("codex", dict(session_id="S", transcript_path=str(path), prompt=prompt), local)
    explicit = await resolve_prompt(local, locator, "remember", quote, "", "")
    assert explicit and explicit["span"] == [2, len(prompt)]
    fake_llm.responses["extract"] = {"facts": [dict(content=quote, speaker="user", quote=quote, message=1)]}
    async with HubClient(base_url="http://fixture", api_key="fixture", transport=http._transport) as remote:
        job = await remote.write(**explicit, wait=True)
        mid = job["result"]["changes"][0]["memory_id"]
        sid, = (await http.get("memories/" + mid)).json()["source_ids"]
        with CursorStore(local) as cursors:
            cursors.observe(locator, [{"id": mid}])
            with path.open("a", encoding="utf-8") as file:
                for payload in [dict(type="agent_message", phase="final_answer", id="agent",
                                     message=f"已记下周五试用。[memory:{mid}]"), dict(type="task_complete")]:
                    file.write(json.dumps(dict(type="event_msg", timestamp=stamp, payload=payload)) + "\n")
            assert await scan_file(remote, source="codex", cursors=cursors, path=path) == 1
            assert await scan_file(remote, source="codex", cursors=cursors, path=path) == 0
    rid, = state.queue._conn.execute("SELECT request_id FROM hub_writes WHERE request_id!=?",
                                     (explicit["request_id"],)).fetchone()
    result = (await state.queue.wait(rid))["result"]
    assert result["changes"] == job["result"]["changes"] and result["reused"]
    assert len(fake_llm.calls) == 2
    peers = (await http.get("conversations/" + sid)).json()["conversations"]
    assert len(peers) == 2 and {r["role"] for r in peers} == {"user", "assistant"}
    reply, = [r["source_id"] for r in peers if r["role"] == "assistant"]
    assert (await http.delete("memories/" + mid)).status_code == 200
    assert (await http.get("conversations/" + reply)).status_code == 404


@pytest.mark.parametrize("redact", [False, True])
async def test_redaction_option_on_shared_turn_and_http_correction(service, fake_llm, redact):
    state, http = service
    state.client.settings.redact_secrets = redact
    key = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
    clean = "<redacted type='openai_key'/>" if redact else key
    phrase = "周五试用。"
    text = f"🌱{key}<private>不要保存</private>。{phrase}"
    origin = dict(client="desk", session="S", message="u", role="user", at=1700000000)
    fake_llm.responses["extract"] = {"facts": [dict(content=phrase, speaker="user", quote=phrase)]}
    body = dict(request_id="selected", mode="remember", wait=True, source=origin,
                content=text, span=[text.index(phrase), len(text)])
    job = (await http.post("writes", json=body)).json()
    mid = job["result"]["changes"][0]["memory_id"]
    item = (await http.get(f"memories/{mid}")).json()
    evidence, = item["evidence"]
    sid = evidence["source_id"]
    raw = (await http.get(f"conversations/{sid}?purpose=history&context_turns=0")).json()
    original = raw["conversations"][0]["content"]
    assert original == f"🌱{clean}。{phrase}"
    assert original[slice(*evidence["span"])] == phrase
    result = await http.put(f"memories/{mid}", json={"content": f"新版 {key}"})
    new = (await http.get("memories/" + result.json()["memory_id"])).json()
    assert new["content"] == f"新版 {clean}"


async def test_recalled_original_keeps_reason_and_marks_only_the_old_claim(service, fake_llm):
    _, http = service
    reason, old, new = "因为北楼漏水，", "摄影展改到东楼。", "摄影展改到南楼。"
    fake_llm.responses["extract"] = {"facts": [dict(content=old, quote=old, speaker="user", message=1)]}
    body = dict(request_id="venue", wait=True, content=reason+old,
                source=dict(client="desk", session="S", message="v", role="user", at=1700000000))
    result = (await http.post("writes", json=body)).json()["result"]
    mid = result["changes"][0]["memory_id"]
    sid, = (await http.get(f"memories/{mid}")).json()["source_ids"]
    assert (await http.put(f"memories/{mid}", json={"content": new})).status_code == 200
    answer = (await http.post("recall", json=dict(query="北楼漏水", raw_limit=5))).json()
    row, = [r for r in answer["conversations"] if r["source_id"] == sid]
    assert row["content"] == reason+old and row["retired_claims"] == [old]
    assert all(m["memory_id"] != mid for m in answer["memories"]["normal"])
    url = f"conversations/{sid}?context_turns=0&start=0&end={len(reason)}"
    part, = (await http.get(url)).json()["conversations"]
    assert part["content"] == reason and "retired_claims" not in part
