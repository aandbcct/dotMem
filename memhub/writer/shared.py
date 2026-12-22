"""共享个人 Hub 的原话定位、显式操作和版本提交。"""
from __future__ import annotations

import hashlib
import json
import time
import uuid

from memhub.agent.turn import SourceTurn

from memhub.retrieval.hybrid_engine import _valid_at
from memhub.types import Layer, MemoryNode


def source_id(scope, source: dict) -> str:
    key = [scope, source["client"], source["session"], source["message"]]
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "hub:raw:" + json.dumps(key)))


def _messages(payload):
    source = payload["source"]
    if not payload.get("messages"):
        yield source, payload["content"]
        return
    for message in payload["messages"]:
        origin = {**source, **message}
        content = origin.pop("content")
        yield origin, content


def source_conflict(vector, scope, payload: dict) -> bool:
    """受理前和出队后均核同一条原话，不能用换号删掉原引用。"""
    if not payload.get("source"):
        return False
    incoming = {source_id(scope, src): (src, body) for src, body in _messages(payload)}
    for sid, node in vector.get_by_ids(list(incoming)).items():
        src, body = incoming[sid]
        if node.content != body or (node.custom or {}).get("source") != src:
            return True
    return False


def _author(source):
    info = {"role": source["role"]}
    if "actor" in source:
        info.update(actor=source["actor"], creator_id=source["actor"])
    return info


async def _sources(client, scope, payload):
    vector = client.factory.vector
    raws = []
    maintenance = payload["mode"] in ("correct", "archive")
    for source, content in _messages(payload):
        sid = source_id(scope, source)
        raw = vector.get(sid)
        if raw is None:
            custom = {"source": source, **_author(source)}
            if maintenance:
                custom["maintenance"] = True
                custom["instructions"] = [payload.get("span") or [0, len(content)]]
            for key in ("workspace_id", "workspace_remote"):
                if payload.get(key):
                    custom[key] = payload[key]
            raw = MemoryNode(
                node_id=sid, content=content, layer=Layer.L0_RAW, kind="raw",
                app_id=scope[0], user_id=scope[1], agent_id=scope[2],
                session_id=payload.get('session_id') or f'{source["client"]}:{source["session"]}',
                memory_at=source.get("at"), embedding=await client.factory.embed.embed(content),
                custom=custom,
            )
            # 在提炼前独立持久化原话，失败重试只补缺失的消息。
            vector.apply_version_plan(nodes=[raw], expected={}, archives=[], scope=scope)
        elif maintenance:
            span = payload.get("span") or [0, len(content)]
            if span not in raw.custom.get("instructions", []):
                raw.custom["maintenance"] = True
                raw.custom.setdefault("instructions", []).append(span)
                vector.update_payload(sid, {"custom": json.dumps(raw.custom)})
        raws.append(raw)
    return raws


def _fact(node):
    return (node.custom or {}).get("fact_id", node.node_id)


def _conflict(vector, target=None):
    result = {"outcome": "conflict", "changes": []}
    if target:
        versions = vector.get_by_ids(vector.fact_versions(_fact(target)))
        heads = [n for n in versions.values() if n.is_latest and _valid_at(n, int(time.time()))]
        if len(heads) == 1:
            result["current"] = {"memory_id": heads[0].node_id}
    return result


def _replay(saved, payload):
    result = saved["result"]
    if result["changes"] and payload["request_id"] != saved["request_id"]:
        result["reused"] = True
        for part in result.get("parts", []):
            if "memory_id" in part:
                part["reused"] = True
    return result


async def process_write(client, payload: dict) -> dict:
    scope = (client.settings.default_app_id, "default", "")
    async with client._user_write_lock(*scope[:2]):
        return await _process(client, scope, payload)


async def _process(client, scope, payload):
    vector = client.factory.vector
    mode = payload["mode"]
    if mode not in ("remember", "correct", "archive", "auto"):
        raise ValueError("unsupported shared write mode")
    legacy = payload.get("legacy_edit")
    if payload.get("raw_ids"):
        records = vector.get_by_ids(payload["raw_ids"])
        raws = [records[sid] for sid in payload["raw_ids"]]
    else:
        if source_conflict(vector, scope, payload):
            return _conflict(vector)
        raws = [] if legacy else await _sources(client, scope, payload)
    ids = [raw.node_id for raw in raws]
    span = list(payload.get("span") or [0, len(raws[0].content)]) if raws else None
    operation = [scope, mode, ids, span, payload.get("target"), payload.get("replacement"),
                 payload.get("expected_use"), payload["request_id"] if legacy else None]
    key = "hub:" + hashlib.sha256(json.dumps(operation).encode()).hexdigest()
    if mode == "auto" and payload.get("raw_only"):
        refs = {k: payload[k] for k in ("source", "context", "requester_id") if k in payload}
        return {"outcome": "raw", "changes": [], "_payload_refs": dict(refs, raw_ids=ids, mode=mode)}
    saved = vector.completed_request(key)
    if saved:
        return _replay(saved, payload)
    if any(raw.custom.get("archived") for raw in raws):
        return _conflict(vector)
    if mode in ("remember", "auto"):
        writer = client.writer.inner if client.mode == "dual" else client.writer
        turn = SourceTurn(vector, raws, payload, key, span)
        primary = next((r for r in raws if r.custom["role"] == "user"), raws[0])
        node_ids, _, _ = await writer.agent.run_system1(
            content=primary.content, raw_node=primary, source_node_ids=ids,
            request_id=payload["request_id"], turn=turn,
        )
        if client.mode == "dual" and node_ids:
            client.factory.cache.enqueue_s2_task(user_id=scope[1], app_id=scope[0], agent_id=scope[2])
        return turn.shared["result"]
    nodes, expected, archives, evidence = [], {}, [], []
    target = vector.get(payload["target"])
    if (not target or (target.app_id, target.user_id, target.agent_id) != scope
            or (target.layer == Layer.L0_RAW and not (legacy and mode == "archive"))):
        return _conflict(vector)
    custom = target.custom or {}
    use = "outdated" if custom.get("outdated") else "quiet" if custom.get("quiet") else "normal"
    if (not target.is_latest or custom.get("archived")
            or (mode == "archive" and payload["expected_use"] != use)
            or (mode == "correct" and (
                (use == "outdated") != (payload.get("expected_use") == "outdated")
                or (use != "outdated" and not _valid_at(target, int(time.time())))
            ))):
        result = _conflict(vector, target)
        node = None
    else:
        expected[target.node_id] = target.revision
        if mode == "archive":
            archives.append(target.node_id)
            node = target
        else:
            node = await client._replacement(target, payload["replacement"])
            # 留下不变的归属和停用设置，旧依据只沿替代边追溯。
            keep = {"quiet", "procedure", "update_type", "explicit_update",
                    "workspace_id", "workspace_remote"}
            node.custom = {k: v for k, v in node.custom.items() if k in keep}
            node.custom.update(fact_id=_fact(target), source_ids=ids, mood="reported")
            node.memory_at = raws[0].memory_at if raws else None
            # 沿用原会话的项目归属和方法边界，更正发生地由本次证据定位。
            node.valid_from = node.valid_until = None
            if raws:
                node.custom.update(_author(raws[0].custom["source"]))
            nodes.append(node)
    if node:
        result = {"outcome": "saved", "changes": [{"memory_id": node.node_id, "fact_id": _fact(node)}]}
        if raws and mode != "archive":
            evidence.append({"memory_id": node.node_id, "source_id": ids[0], "span": span})
    shared = {"request_id": payload["request_id"], "mode": mode, "source_ids": ids,
              "span": span, "target": payload.get("target"), "result": result, "evidence": evidence}
    if payload.get("requester_id"):
        shared["requester_id"] = payload["requester_id"]
    if not vector.apply_version_plan(
        nodes=nodes, expected=expected, archives=archives, scope=scope,
        request_key=key, shared=shared,
    ):
        saved = vector.completed_request(key)
        if saved:
            return _replay(saved, payload)
        # 竞争失败也是稳定判定。换号重放不能因目标后来又改变而重做操作。
        shared.update(result=_conflict(vector, target), evidence=[])
        if not vector.apply_version_plan(
            nodes=[], expected={}, archives=[], scope=scope, request_key=key, shared=shared,
        ):
            return _replay(vector.completed_request(key), payload)
        return shared["result"]
    if client.mode == "dual" and (nodes or archives):
        client.factory.cache.enqueue_s2_task(user_id=scope[1], app_id=scope[0], agent_id=scope[2])
    return result
