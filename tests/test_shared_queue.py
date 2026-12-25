import asyncio
import hashlib
import json

import pytest

from memhub.errors import IdempotencyConflictError
from memhub.hub.queue import HubWriteQueue, evidence_fingerprint


def test_fingerprint_keeps_legacy_encoding_and_covers_shared_parameters():
    legacy = {"content": "好", "messages": None, "session_id": "s", "mode": None}
    expected = hashlib.sha256('["好", null, "s"]'.encode()).hexdigest()
    assert evidence_fingerprint(legacy) == expected
    source = {"client": "a", "session": "s", "message": "1", "role": "user", "at": 1}
    auto = {"content": "好", "source": source}
    assert evidence_fingerprint(auto) == evidence_fingerprint(
        dict(auto, mode="auto", raw_only=True, wait=True, attempts=1, request_id="q")
    )
    edit = dict(auto, mode="correct", target="v1", replacement="好", span=[0, 1])
    for change in (
        {"source": dict(source, at=2)}, {"mode": "remember"}, {"target": "v2"},
        {"replacement": "不好"}, {"span": [1, 2]}, {"expected_use": "outdated"},
        {"requester_id": "b"}, {"context": {"role": "助理"}},
    ):
        assert evidence_fingerprint(edit) != evidence_fingerprint(edit | change)


@pytest.mark.parametrize("result", [{"skipped": "private"}, {"outcome": "skipped", "changes": []}])
async def test_skip_is_durable_bodyless_and_never_promoted(tmp_path, result):
    async def unexpected(_):
        pytest.fail("跳过项不能进入处理器")

    db = tmp_path / "queue.db"
    queue = HubWriteQueue(db, unexpected)
    before = queue.counts()
    request = {"content": "私密样本", "request_id": "r", "raw_only": True}
    fp = evidence_fingerprint(request)
    assert queue.lookup("r", fp) is None
    job = queue.skip("r", fp, result, raw_only=True)
    assert job["result"] == result and job["status"] == "done" and job["raw_only"]
    assert queue._conn.execute("SELECT payload FROM hub_writes").fetchone()[0] == "{}"
    await queue.close()
    assert "私密样本".encode() not in db.read_bytes()
    queue = HubWriteQueue(db, unexpected)
    queue.start()
    assert queue.lookup("r", fp) == queue.get("r") == job
    assert queue.submit(dict(request, raw_only=False)) == job
    assert queue.skip("r", fp, {"skipped": "excluded"}) == job
    with pytest.raises(IdempotencyConflictError):
        queue.skip("r", "other", result)
    assert queue.extract_raw() == 0 and queue.counts() == before
    assert queue.get("r") == job
    await queue.close()


async def test_permanent_conflict_cannot_be_requeued_by_any_recovery(tmp_path):
    calls = []
    secret = "sk-" + "z" * 32

    async def process(payload):
        calls.append(payload["request_id"])
        if payload["request_id"] == "p":
            raise IdempotencyConflictError(f"冲突 {secret} <private>私密</private>")
        return {"outcome": "saved"}

    db = tmp_path / "queue.db"
    queue = HubWriteQueue(db, process, max_attempts=1)
    queue.start()
    request = {"content": "样本", "request_id": "p", "raw_only": False}
    queue.submit(request)
    failed = await queue.wait("p")
    assert failed["status"] == "failed" and failed["retryable"] is False
    assert secret not in failed["error"] and "私密" not in failed["error"]
    assert queue.submit(request) == failed
    assert queue.retry_failed() == 0
    await queue.close()
    queue = HubWriteQueue(db, process, max_attempts=1)
    queue.start()
    queue.submit(dict(request, request_id="ok"))
    await queue.wait("ok")
    await queue.close()
    assert calls == ["p", "ok"]


async def test_retryable_lookup_is_read_only_and_resubmit_reuses_payload(tmp_path):
    calls = []

    async def process(payload):
        calls.append(payload["content"])
        if len(calls) == 1:
            raise RuntimeError("暂不可用")
        return {"outcome": "saved"}

    queue = HubWriteQueue(tmp_path / "queue.db", process, max_attempts=1)
    queue.start()
    request = {"content": "样本", "request_id": "x", "raw_only": False}
    fp = evidence_fingerprint(request)
    queue.submit(request)
    failed = await queue.wait("x")
    assert failed["retryable"] and queue.lookup("x", fp) == failed
    assert queue.get("x") == failed
    queue.submit({"request_id": "x", "raw_only": False}, fingerprint=fp)
    assert (await queue.wait("x"))["status"] == "done"
    assert calls == ["样本", "样本"]
    await queue.close()


@pytest.mark.parametrize("during", [True, False])
async def test_raw_promotion_uses_refs_and_never_exposes_intermediate_result(tmp_path, during):
    started = asyncio.Event()
    promote = asyncio.Event()
    calls = []

    async def process(payload):
        calls.append(payload)
        if payload["raw_only"]:
            started.set()
            await promote.wait()
            return {"outcome": "raw", "_payload_refs": {"raw_ids": ["m"]}}
        assert queue.get("x")["result"] is None
        return {"outcome": "saved"}

    db = tmp_path / "queue.db"
    queue = HubWriteQueue(db, process)
    queue.start()
    queue.submit({"content": "样本", "request_id": "x", "raw_only": True, "memory_at": 20})
    await started.wait()
    if during:
        assert queue.extract_raw() == 0
        promote.set()
    else:
        promote.set()
        assert (await queue.wait("x"))["result"] == {"outcome": "raw"}
        await queue.close()
        queue = HubWriteQueue(db, process)
        assert queue.extract_raw() == 1
        queue.start()
    assert (await queue.wait("x"))["result"] == {"outcome": "saved"}
    assert calls[1:] == [{"request_id": "x", "raw_ids": ["m"], "raw_only": False, "memory_at": 20}]
    assert json.loads(queue._conn.execute("SELECT payload FROM hub_writes").fetchone()[0]) == {
        "request_id": "x"
    }
    await queue.close()


async def test_raw_source_conflict_is_final_and_cannot_be_promoted(tmp_path):
    async def process(_):
        return {"outcome": "conflict", "changes": []}

    queue = HubWriteQueue(tmp_path / "queue.db", process)
    queue.start()
    queue.submit({"content": "样本", "request_id": "r", "raw_only": True})
    job = await queue.wait("r")
    assert job["result"]["outcome"] == "conflict" and not job["raw_only"]
    assert queue.extract_raw() == 0
    await queue.close()
