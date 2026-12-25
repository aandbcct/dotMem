"""合成宿主记录，核对轮末与在场工具使用同一来源。"""
import asyncio
import json

import httpx
import pytest
from typer.testing import CliRunner

from memhub.cli import hub as cli
from memhub.client import strip_memory_injection
from memhub.hub.config import CursorStore
from memhub.hub.intake import HubWriteRequest
from memhub.hub.mcp import build_hub_mcp
from memhub.hub.sources import TranscriptError, register_prompt, resolve_prompt, scan_file


def append(path, *records):
    with path.open("ab") as fp:
        for item in records:
            fp.write(json.dumps(item, ensure_ascii=False).encode() + b"\n")


def row(host, role, text, number, *, session="s", turn="1", final=False):
    stamp = f"2026-12-21T12:00:{number:02}Z"
    if host == "claude-code":
        message = {"content": text}
        if final:
            message["stop_reason"] = "end_turn"
        return {"type": role, "sessionId": session, "uuid": f"id-{number}", "turnId": turn,
                "timestamp": stamp, "message": message}
    item = {"type": "UserMessage" if role == "user" else "AgentMessage", "id": f"id-{number}",
            "content": [{"type": "text", "text": text}]}
    if final:
        item["phase"] = "final_answer"
    return {"type": "event_msg", "timestamp": stamp,
            "payload": {"type": "item_completed", "item": item, "turn_id": turn}}


class Writer:
    expected_instance = "test"

    def __init__(self):
        self.sent = []

    async def write(self, **kwargs):
        HubWriteRequest.model_validate(kwargs)
        self.sent.append(kwargs)
        return {"status": "done", "result": {"outcome": "saved", "changes": []}}

    async def recall(self, **kwargs):
        return {"memories": {"normal": [{"memory_id": "known-version", "content": "旧记录", "use": "normal"}]}}


@pytest.mark.parametrize("host", ["codex", "claude-code"])
async def test_exact_input_and_full_turn_share_origin_with_mcp(tmp_path, host, monkeypatch):
    monkeypatch.setenv("MEMHUB_REDACT_SECRETS", "true")
    path = tmp_path / "s.jsonl"
    secret = "sk-" + "x" * 25
    prompt = f"🚂 {secret}，<private>隐私</private>记住在周五试用。"
    append(path, row(host, "user", "前一句", 1), row(host, "user", prompt, 2))
    locator = await register_prompt(host, {"session_id": "s", "prompt": prompt, "transcript_path": str(path)}, tmp_path)
    assert locator
    assert "隐私".encode() not in (tmp_path / "cursors.db").read_bytes()
    writer = Writer()
    server = build_hub_mcp(client=writer, hub_dir=tmp_path)

    async def invoke(name, **kwargs):
        reply = await server.call_tool(name, {"locator": locator, **kwargs})
        assert not reply.is_error, reply.content
        return reply.structured_content["result"] if reply.structured_content else json.loads(reply.content[0].text)

    assert not (await invoke("memory_add", content="前一句"))["ok"]
    assert not (await invoke("memory_add", content="改写的文字"))["ok"]
    assert (await invoke("memory_add", content="在周五试用。"))["ok"]
    saved, = writer.sent
    left, right = saved["span"]
    assert saved["content"][left:right] == "在周五试用。"
    assert saved["content"].startswith("🚂 ") and "隐私" not in saved["content"]
    assert saved["source"]["message"] == "id-2"
    assert (await invoke("memory_add", content="在周五试用。"))["ok"]
    assert writer.sent[-1]["request_id"] == saved["request_id"]
    assert (await invoke("memory_search", query="已见版本"))["ok"]
    answer = "来自 [memory:known-version]，未核 [memory:missing]"
    if host == "codex":
        append(path, {"type": "event_msg", "payload": {
            "type": "agent_message", "message": "中途草稿", "phase": "commentary"}})
    else:
        append(path, row(host, "assistant", [{"type": "text", "text": "中途草稿"},
                     {"type": "tool_use", "name": "Read", "input": {"path": "内部工具参数"}}], 3))
    with CursorStore(tmp_path) as cursors:
        options = dict(source=host, path=path, cursors=cursors)
        assert await scan_file(writer, idle_seconds=0, **options) == 0
        assert cursors.get(host, str(path)).position == 0
        append(path, row(host, "assistant", answer, 4, final=True))
        assert await scan_file(writer, **options) == 1
        assert await scan_file(writer, complete=True, **options) == 0
        assert cursors.prompt(locator) is None
    whole = writer.sent[-1]
    assert [m["content"] for m in whole["messages"]] == ["前一句", saved["content"], answer]
    second = whole["messages"][1]
    assert {**whole["source"], **{k: second[k] for k in ("message", "role", "at")}} == saved["source"]
    assert whole["messages"][-1]["references"] == [{"memory_id": "known-version"}]
    wire = json.dumps(writer.sent, ensure_ascii=False)
    assert all(v not in wire for v in ("隐私", secret, "内部工具参数", "中途草稿"))
    assert not (await invoke("memory_add", content="在周五试用。"))["ok"]


@pytest.mark.parametrize("host", ["claude-code", "codex"])
@pytest.mark.parametrize("online", [True, False])
def test_prompt_hook_recalls_once_and_keeps_locator(tmp_path, host, online, monkeypatch):
    path = tmp_path / "s.jsonl"
    append(path, row(host, "user", "项目进展", 2))
    calls = []

    async def respond(request):
        calls.append(json.loads(request.content))
        if not online:
            raise httpx.ConnectError("隔离实例离线")
        return httpx.Response(200, json={"memories": {"normal": [
            {"memory_id": "first", "category": "fact", "content": "已经完成联调", "score": 1.0},
            {"memory_id": "second", "category": "fact", "content": "超长材料" * 600, "score": 0.7},
        ]}, "conversations": []})

    monkeypatch.setattr(cli, "make_client", lambda _: cli.HubClient(
        base_url="http://fixture", api_key="fixture", transport=httpx.MockTransport(respond)))
    reply = CliRunner().invoke(cli.hub_app, ["hook", host, "--limit", "2", "--hub-dir", str(tmp_path)],
                               input=json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s",
                                                 "prompt": "项目进展", "transcript_path": str(path)}))
    assert reply.exit_code == 0, reply.exception
    assert len(calls) == 1 and calls[0]["query"] == "项目进展" and calls[0]["limit"] == 2
    extra = json.loads(reply.output)["hookSpecificOutput"]["additionalContext"]
    assert extra.count("locator=") == 1 and "项目进展" not in extra
    assert strip_memory_injection(extra + "\n后续问题") == "后续问题"
    assert ("已经完成联调" in extra) == online
    assert "超长材料" not in extra
    with CursorStore(tmp_path) as cursors:
        assert cursors.seen(host, "s") == ({"first": "normal"} if online else {})
    assert "项目进展".encode() not in (tmp_path / "cursors.db").read_bytes()


async def test_hook_before_append_repeated_quote_parallel_sessions_and_known_versions(tmp_path):
    host = "claude-code"
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    a.touch()
    b.touch()
    prompt = "请改为周六、周六"
    la, lb = await asyncio.gather(*[
        register_prompt(host, {"session_id": p.stem, "prompt": prompt, "transcript_path": str(p)}, tmp_path)
        for p in (a, b)
    ])
    with CursorStore(tmp_path) as cursors:
        cursors.observe(la, [{"id": "full-version", "use": "normal"}])
    append(a, row(host, "user", prompt, 2, session="a"))
    append(b, row(host, "user", prompt, 2, session="b"))
    for loc, quote, target in [(la, "周六", "full-version"), (la, prompt, "full"), (lb, prompt, "full-version")]:
        assert await resolve_prompt(tmp_path, loc, "correct", quote, target, "周六") is None
    body = await resolve_prompt(tmp_path, la, "correct", prompt, "full-version", "周六")
    assert body["content"] == prompt and body["replacement"] == "周六"
    assert "expected_use" not in body
    assert await resolve_prompt(tmp_path, str(a), "correct", prompt, "full-version", "周六") is None
    append(a, row(host, "user", "请别再主动提", 3, session="a"))
    assert await resolve_prompt(tmp_path, la, "correct", prompt, "full-version", "周六") is None
    loc = await register_prompt(host, {"session_id": "a", "prompt": "请别再主动提", "transcript_path": str(a)}, tmp_path)
    body = await resolve_prompt(tmp_path, loc, "quiet", "请别再主动提", "full-version", "")
    assert body["expected_use"] == "normal" and body["mode"] == "quiet"


async def test_user_only_stop_interleaving_and_recovery(tmp_path):
    path = tmp_path / "s.jsonl"
    append(path, row("codex", "user", "第一轮", 1))
    stop = path.stat().st_size
    append(path, row("codex", "user", "第二轮", 2, turn="2"))
    options = dict(source="codex", path=path)
    writer = Writer()
    with CursorStore(tmp_path) as cursors:
        assert await scan_file(writer, **options, cursors=cursors, complete=True, complete_through=stop) == 1
        assert cursors.get("codex", str(path)).position == stop
        assert await scan_file(writer, **options, cursors=cursors, idle_seconds=0) == 0
    append(path, {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "2"}})
    async def scan(size):
        with CursorStore(tmp_path) as cursors:
            return await scan_file(writer, **options, cursors=cursors, complete=True, batch_turns=size)
    assert sorted(await asyncio.gather(scan(1), scan(20))) == [0, 1]
    assert [[m["content"] for m in w["messages"]] for w in writer.sent] == [["第一轮"], ["第二轮"]]


async def test_lost_ack_resumes_same_request_only_on_original_hub(tmp_path):
    path = tmp_path / "s.jsonl"
    append(path, row("codex", "user", "周六", 1), row("codex", "assistant", "收到", 2))

    class Lost(Writer):
        async def write(self, **kwargs):
            self.sent.append(kwargs)
            raise httpx.ReadTimeout("合成响应丢失")

        async def recover_write(self, body):
            assert self.sent == [body]
            return {"status": "done", "result": {"outcome": "skipped"}}

    writer = Lost()
    with CursorStore(tmp_path) as cursors:
        with pytest.raises(httpx.ReadTimeout):
            await scan_file(writer, source="codex", path=path, cursors=cursors, batch_turns=1, complete=True)
    with CursorStore(tmp_path) as cursors:
        writer.expected_instance = "other"
        with pytest.raises(RuntimeError, match="原实例"):
            await scan_file(writer, source="codex", path=path, cursors=cursors)
        writer.expected_instance = "test"
        assert await scan_file(writer, source="codex", path=path, cursors=cursors) == 0
        assert cursors.get("codex", str(path)).position == path.stat().st_size


async def test_replacement_does_not_reingest_uncertain_records(tmp_path):
    path = tmp_path / "s.jsonl"
    writer = Writer()

    def legacy(text):
        return {"type": "event_msg", "timestamp": "2026-12-21T12:00:01Z",
                "payload": {"type": "user_message", "message": text}}

    with CursorStore(tmp_path) as cursors:
        args = dict(source="codex", path=path, cursors=cursors, complete=True)
        append(path, legacy("原文件"))
        assert await scan_file(writer, **args) == 1
        path.write_bytes(b"")
        append(path, legacy("不确定区间"))
        assert await scan_file(writer, **args) == 0
        append(path, legacy("新记录"))
        assert await scan_file(writer, **args) == 1
        assert [w["messages"][0]["content"] for w in writer.sent] == ["原文件", "新记录"]


async def test_permanent_refusal_does_not_mark_delivered(tmp_path):
    class Reject(Writer):
        async def write(self, **kwargs):
            return {"status": "failed", "retryable": False}

    path = tmp_path / "s.jsonl"
    append(path, row("codex", "user", "保留未交", 1))
    with CursorStore(tmp_path) as cursors:
        with pytest.raises(TranscriptError):
            await scan_file(Reject(), source="codex", path=path, cursors=cursors, complete=True)
        assert cursors.get("codex", str(path)) is None


async def test_first_prompt_starts_at_current_turn_and_preserves_whitespace(tmp_path):
    path = tmp_path / "s.jsonl"
    prompt = "  记住已完成  "
    append(path, row("claude-code", "user", "旧存量", 1),
           row("claude-code", "assistant", "先前的回复", 2, final=True),
           row("claude-code", "user", prompt, 3, turn="2"))
    locator = await register_prompt("claude-code", {"session_id": "s", "prompt": prompt,
                                                    "transcript_path": str(path)}, tmp_path)
    body = await resolve_prompt(tmp_path, locator, "remember", "已完成", "", "")
    assert body["content"] == prompt and body["span"] == [4, 7]
    writer = Writer()
    with CursorStore(tmp_path) as cursors:
        assert await scan_file(writer, source="claude-code", path=path, cursors=cursors, complete=True) == 1
    assert [m["content"] for m in writer.sent[0]["messages"]] == [prompt]


async def test_usage_changes_follow_the_observed_version_without_prefetch(tmp_path):
    path = tmp_path / "s.jsonl"
    host = "claude-code"

    class Usage(Writer):
        async def write(self, **kwargs):
            await super().write(**kwargs)
            return {"status": "done", "result": {"outcome": "saved", "changes": [
                {"memory_id": kwargs["target"], "fact_id": "known-fact"}]}}

    writer = Usage()
    server = build_hub_mcp(client=writer, hub_dir=tmp_path)
    for index, (mode, prompt) in enumerate([("quiet", "不要主动提"), ("resume", "恢复使用")], 1):
        append(path, row(host, "user", prompt, index, turn=str(index)))
        locator = await register_prompt(host, {"session_id": "s", "prompt": prompt,
                                               "transcript_path": str(path)}, tmp_path)
        if index == 1:
            await server.call_tool("memory_search", {"query": "本人的记录", "locator": locator})
        result = await server.call_tool("memory_update", {
            "locator": locator, "quote": prompt, "memory_id": "known-version", "action": mode,
        })
        assert not result.is_error
    assert [(v["mode"], v["expected_use"]) for v in writer.sent] == [("quiet", "normal"), ("resume", "quiet")]


async def test_tool_after_commentary_without_final_answer(tmp_path):
    path = tmp_path / "s.jsonl"
    host = "claude-code"
    append(path, row(host, "user", "查一个项目", 1), row(host, "assistant", "中间说明", 2),
           row(host, "assistant", [{"type": "tool_use", "name": "Read", "input": {"path": "路径"}}], 3))
    writer = Writer()
    with CursorStore(tmp_path) as cursors:
        assert await scan_file(writer, source=host, path=path, cursors=cursors, complete=True) == 1
    assert [m["content"] for m in writer.sent[0]["messages"]] == ["查一个项目"]


@pytest.mark.parametrize("host", ["codex", "claude-code"])
async def test_idle_turn_with_id_waits_for_final(tmp_path, host):
    path = tmp_path / "session.jsonl"
    append(path, row(host, "user", "查进度", 1), row(host, "assistant", "正在查询", 2))
    writer = Writer()
    with CursorStore(tmp_path) as cursors:
        assert await scan_file(writer, source=host, path=path, cursors=cursors, idle_seconds=0) == 0
        append(path, row(host, "assistant", "已完成", 3, final=True))
        assert await scan_file(writer, source=host, path=path, cursors=cursors, idle_seconds=0) == 1
    assert [m["content"] for m in writer.sent[0]["messages"]] == ["查进度", "已完成"]

@pytest.mark.parametrize("host,deferred", [("codex", False), ("claude-code", True)])
async def test_tool_turn_keeps_each_source_and_writes_one_procedure(
    tmp_path, host, deferred, fake_embed, fake_llm, fake_jev,
):
    from memhub.client import MemoryClient
    from memhub.hub.client import HubClient
    from memhub.hub.server import create_hub_app

    path = tmp_path / "session.jsonl"
    args = {"path": "ledger/db.py", "stdin": "不可上传的输入"}
    if host == "codex":
        append(path, {"type": "session_meta", "payload": {
            "id": "s", "cwd": str(tmp_path), "git": {"branch": "feature"}}})
        step = {"type": "response_item", "payload": {
            "type": "function_call", "name": "Read", "call_id": "r", "arguments": json.dumps(args)}}
    else:
        step = row(host, "assistant", [{"type": "tool_use", "name": "Read", "id": "r", "input": args}], 3)
        step.update(cwd=str(tmp_path), gitBranch="feature")
    append(path, row(host, "user", "检查数据库", 1), row(host, "user", "使用 WAL", 2), step,
           row(host, "assistant", "执行 PRAGMA journal_mode 校验。", 4, final=True))
    writer = Writer()
    with CursorStore(tmp_path) as cursors:
        assert await scan_file(writer, source=host, path=path, cursors=cursors, raw_only=deferred) == 1
    payload, = writer.sent
    assert [m["message"] for m in payload["messages"]] == ["id-1", "id-2", "id-4"]
    assert payload["tool_files"] == ["ledger/db.py"]
    payload["tool_signals"] = [dict(call_id="check", tool="shell", target="check-wal", ok=True, exit_code=0)]
    assert "不可上传的输入" not in json.dumps(payload, ensure_ascii=False)

    fake_llm.responses["json"] = {"candidates": [{
        "task": "验证 WAL", "solution": "执行 PRAGMA journal_mode 校验。", "search_keys": ["journal_mode"],
    }]}
    fake_llm.responses["extract"] = {"facts": [{
        "message": 2, "quote": "使用 WAL", "content": "使用 WAL", "type": "decision",
    }]}
    fake_jev.responses = {"scene": "CODING", "0:action": "ADD_SUPPLEMENT"}
    core = MemoryClient(storage_dir=str(tmp_path / "store"), mode="system1", embed=fake_embed,
                        llm=fake_llm, jev=fake_jev)
    app = create_hub_app(api_key="test", hub_dir=tmp_path / "hub", client=core, settings=core.settings)
    async with app.router.lifespan_context(app):
        async with HubClient(base_url="http://hub", api_key="test", transport=httpx.ASGITransport(app=app)) as hub:
            receipt = await hub.write(**payload, wait=True)
            if deferred:
                assert receipt["result"]["outcome"] == "raw"
                assert not fake_llm.calls and not fake_jev.calls
                await hub.extract_raw()
                receipt = await app.state.queue.wait(payload["request_id"])
            assert receipt["status"] == "done"
            vector = core.factory.vector
            facts = [vector.get(c["memory_id"]) for c in receipt["result"]["changes"]]
            assert {n.kind for n in facts} == {"procedure", "decision"}
            method = next(n for n in facts if n.kind == "procedure")
            detail = method.custom["procedure"]
            assert (detail["branch"], detail["files"]) == ("feature", ["ledger/db.py"])
            assert detail["workspace_id"]
            sources = [vector.get(sid).custom["source"]["message"] for sid in method.custom["source_ids"]]
            assert sources == ["id-1", "id-2", "id-4"]
            records = [vector.get(sid) for sid in method.custom["source_ids"]]
            assert [r.custom["role"] for r in records if r.custom.get("tool_signals")] == ["assistant"]
            assert records[-1].custom["tool_signals"][0]["call_id"] == "check"
            proposal, = [json.loads(c["user"]) for c in fake_llm.calls if "check-wal" in c["user"]]
            assert proposal["tool_signals"][0]["target"] == "check-wal"
            assert next(n for n in facts if n.kind == "decision").custom["source_ids"] == method.custom["source_ids"][1:2]
            counts = len(fake_llm.calls), len(fake_jev.calls)
            assert counts[0] == 2
            for key in (payload["request_id"], "rescan"):
                replay = await hub.write(**dict(payload, request_id=key, raw_only=False), wait=True)
                assert replay["result"]["changes"] == receipt["result"]["changes"]
            assert (len(fake_llm.calls), len(fake_jev.calls)) == counts
    await core.aclose()
