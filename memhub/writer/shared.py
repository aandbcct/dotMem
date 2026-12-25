"""共享个人 Hub 的原话定位、显式操作和版本提交。"""
from __future__ import annotations

import hashlib
import json
import time
import uuid

from memhub.agent.turn import SourceTurn
from memhub.coding.preproc import extract_tool_signals
from memhub.storage.relations import ROLES, active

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


async def _sources(client, scope, payload, signals):
    vector = client.factory.vector
    raws = []
    maintenance = payload["mode"] not in ("remember", "auto")
    messages = list(_messages(payload))
    # 工具回执属于 Agent。只有整轮能唯一定位到一条助手回复时才随它存档。
    attach = signals and sum(src["role"] == "assistant" for src, _ in messages) == 1
    for source, content in messages:
        trace = signals if attach and source["role"] == "assistant" else None
        sid = source_id(scope, source)
        raw = vector.get(sid)
        if raw is None:
            custom = {"source": source, **_author(source)}
            if trace:
                custom["tool_signals"] = trace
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
        elif trace and not raw.custom.get("tool_signals"):
            raw.custom["tool_signals"] = trace
            vector.update_payload(sid, {"custom": json.dumps(raw.custom)})
        elif maintenance:
            span = payload.get("span") or [0, len(content)]
            if span not in raw.custom.get("instructions", []):
                raw.custom["maintenance"] = True
                raw.custom.setdefault("instructions", []).append(span)
                vector.update_payload(sid, {"custom": json.dumps(raw.custom), "has_claims": True})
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


def edit_request(memory_id, replacement=None):
    """SDK 和原 HTTP 接口没有新证据，沿同一版本操作更正或归档。"""
    payload = {"request_id": str(uuid.uuid4()), "target": memory_id, "legacy_edit": True,
               "mode": "correct" if replacement is not None else "archive", "raw_only": False}
    if replacement is not None:
        payload["replacement"] = replacement
    else:
        payload["expected_use"] = "normal"
    return payload


async def process_write(client, payload: dict, *, scope=None) -> dict:
    scope = scope or (client.settings.default_app_id, "default", "")
    async with client._user_write_lock(*scope[:2]):
        return await _process(client, scope, payload)


async def _process(client, scope, payload):
    vector = client.factory.vector
    mode = payload["mode"]
    legacy = payload.get("legacy_edit")
    signals = None
    if mode == "auto" and payload.get("tool_signals"):
        signals = extract_tool_signals(None, extra=payload["tool_signals"])
    if payload.get("raw_ids"):
        records = vector.get_by_ids(payload["raw_ids"])
        raws = [records[sid] for sid in payload["raw_ids"]]
    else:
        if source_conflict(vector, scope, payload):
            return _conflict(vector)
        raws = [] if legacy else await _sources(client, scope, payload, signals)
    # 延后提炼从原话恢复回执。先找助手，旧库仍可读原先挂在用户消息上的记录。
    stored_signals = next((r.custom["tool_signals"] for r in raws
                           if r.custom["role"] == "assistant" and r.custom.get("tool_signals")), None)
    ids = [raw.node_id for raw in raws]
    span = list(payload.get("span") or [0, len(raws[0].content)]) if raws else None
    operation = [scope, mode, ids, span, payload.get("target"), payload.get("replacement"),
                 payload.get("expected_use"), payload["request_id"] if legacy else None]
    if mode in ("archive_project", "relink", "tag"):
        operation.extend([payload.get("object_id"), payload.get("before"), payload.get("after")])
    key = "hub:" + hashlib.sha256(json.dumps(operation, sort_keys=True).encode()).hexdigest()
    if mode == "auto" and payload.get("raw_only"):
        refs = {k: payload[k] for k in ("source", "context", "requester_id") if k in payload}
        if "tool_files" in payload:
            # 没有唯一回复时只在待提炼的任务中保留净化后的回执，不伪造助手发言。
            if signals and not stored_signals:
                refs["tool_signals"] = signals
            refs.update({k: payload[k] for k in ("tool_files", "workspace_id", "branch") if k in payload})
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
        # 先沿原工程日志提交，再由整轮回执收口。故障重排、换号重扫均复用同一组来源键。
        procedure = None
        if (mode == "auto" and payload.get("tool_files") is not None and client.procedures is not None
                and not any(r.custom["source"].get("denied_spans") for r in raws)):
            procedure = await client.procedures.write(
                messages=[{"role": r.custom["role"], "content": r.content} for r in raws],
                raw=primary, sources=raws, request_id=key, files=payload["tool_files"],
                workspace_id=payload.get("workspace_id"), branch=payload.get("branch"),
                tool_signals=stored_signals or signals or primary.custom.get("tool_signals"),
            )
            turn.procedure_ids = procedure.node_ids
        node_ids, _, _ = await writer.agent.run_system1(
            content=primary.content, raw_node=primary, source_node_ids=ids,
            request_id=payload["request_id"], turn=turn,
        )
        if client.mode == "dual" and (node_ids or (procedure and procedure.committed)):
            client.factory.cache.enqueue_s2_task(user_id=scope[1], app_id=scope[0], agent_id=scope[2])
        return turn.shared["result"]
    target = vector.get(payload["target"]) if payload.get("target") else None
    if mode != "archive_project" and (
        not target or (target.app_id, target.user_id, target.agent_id) != scope
        or (target.layer == Layer.L0_RAW and not (legacy and mode == "archive"))
    ):
        return _conflict(vector)
    replacement = None
    if mode == "correct" and target.is_latest:
        replacement = await client._replacement(target, payload["replacement"])
    if mode == "resume" and payload["expected_use"] == "archived" and (target.custom or {}).get("archived"):
        from dataclasses import replace

        replacement = replace(target, node_id=str(uuid.uuid4()), is_latest=True,
                              supersedes=[target.node_id], superseded_by=[], revision=0,
                              gmt_created=int(time.time()), gmt_modified=None, s2_evidence_count=0,
                              custom={**target.custom, "update_type": "OVERRIDE", "explicit_update": True})
    # 嵌入在锁外生成；锁内核对所见版和当前用途、端点，再把操作与原回执一起落盘。
    with vector._guard():
        saved = vector.completed_request(key)
        if saved:
            return _replay(saved, payload)
        shared = dict(request_id=payload["request_id"], mode=mode, source_ids=ids,
                      span=span, target=payload.get("target"), evidence=[])
        if payload.get("requester_id"):
            shared["requester_id"] = payload["requester_id"]
        if target:
            target = vector.get(target.node_id)
        nodes, expected, archives = [], {}, []
        if mode == "archive_project":
            affected = _project(vector, payload["object_id"], scope, shared, archives)
        else:
            affected = _edit(vector, target, replacement, payload, shared, raws, nodes, archives)
        if affected:
            expected = {node.node_id: node.revision for node in affected}
            shared["result"] = {"outcome": "saved", "changes": [
                {"memory_id": n.node_id, "fact_id": _fact(n)} for n in nodes or affected]}
        if not affected or not vector.apply_version_plan(
            nodes=nodes, expected=expected, archives=archives, scope=scope,
            request_key=key, shared=shared,
        ):
            shared = dict(request_id=payload["request_id"], mode=mode, source_ids=ids,
                          span=span, target=payload.get("target"), result=_conflict(vector, target))
            vector.apply_version_plan(
                nodes=[], expected={}, archives=[], scope=scope, request_key=key, shared=shared)
            return shared["result"]
    if client.mode == "dual" and (nodes or archives or shared.get("usage")):
        client.factory.cache.enqueue_s2_task(user_id=scope[1], app_id=scope[0], agent_id=scope[2])
    return shared["result"]


def _edit(vector, target, replacement, payload, shared, raws, nodes, archives):
    mode = payload["mode"]
    custom = target.custom or {}
    use = next((k for k in ("archived", "outdated", "quiet") if custom.get(k)), "normal")
    restoring = mode == "resume" and use == "archived"
    if (not restoring and (not target.is_latest or use == "archived")) or (
        mode not in ("correct", "relink", "tag") and payload["expected_use"] != use
    ):
        return []
    if mode == "tag":
        if not active(target) or set(target.tags) != set(payload["before"]):
            return []
        shared["tags"] = sorted(set(payload["after"]))
        return [target]
    if mode == "relink":
        return [target] if active(target) and _relink(vector, target, payload, shared) else []
    if mode == "correct" or restoring:
        if not replacement or (mode == "correct" and (
                (use == "outdated") != (payload.get("expected_use") == "outdated")
                or (use != "outdated" and not _valid_at(target, int(time.time()))))):
            return []
        # 保留未变的归属与停用，不将当时的出处改作新版的支持。
        keep = {"procedure", "update_type", "explicit_update", "workspace_id", "workspace_remote"}
        replacement.custom = {k: v for k, v in replacement.custom.items() if k in keep}
        if custom.get("quiet"):
            replacement.custom["quiet"] = True
        replacement.custom.update(fact_id=_fact(target), source_ids=shared["source_ids"], mood="reported")
        replacement.tags = list(target.tags)
        replacement.memory_at = raws[0].memory_at if raws else None
        replacement.valid_from = replacement.valid_until = None
        if raws:
            replacement.custom.update(_author(raws[0].custom["source"]))
            shared["evidence"].append(dict(memory_id=replacement.node_id,
                                           source_id=raws[0].node_id, span=shared["span"]))
        vector.carry_relations(target, replacement, shared)
        nodes.append(replacement)
    elif use == "outdated":
        return []
    elif mode == "archive":
        archives.append(target.node_id)
    elif mode == "quiet" and use == "normal":
        shared["usage"] = {"quiet": True}
    elif mode == "resume" and use == "quiet":
        shared["usage"] = {"quiet": False}
    elif mode == "outdated":
        shared["usage"] = {"outdated": True}
    else:
        return []
    return [target]


def _relink(vector, target, payload, shared):
    before, after = payload["before"], payload["after"]
    if before == after:
        return False
    history = vector.relations(versions=[target.node_id], history=True)
    edges = [(item.pop("revoked"), item) for item in history]
    if before and (None, before) not in edges:
        return False
    if not before and not any(flag and e == after for flag, e in edges):
        return False
    ids = {e[k] for e in (before, after) if e for k in ("from", "to") if e[k + "_type"] == "entity"}
    labels = vector.entity_names(ids)
    bases = vector.get_by_ids([r["basis"] for rows in labels.values() for r in rows])
    scope = (target.app_id, target.user_id, target.agent_id)
    visible = {mid for mid, n in bases.items()
               if active(n) and (n.app_id, n.user_id, n.agent_id) == scope}
    if not all(any(r["basis"] in visible for r in rows) for rows in labels.values()):
        return False
    if after:
        if after["to_type"] != "entity" or after["basis"] != target.node_id:
            return False
        if after["from_type"] == "version":
            if after["from"] != target.node_id or after["relation"] not in ROLES:
                return False
        elif after["relation"] not in target.content or after["from"] == after["to"]:
            return False
        for k in ("from", "to"):
            if after[k + "_type"] == "entity" and not any(
                r["basis"] in visible and r["name"] in target.content for r in labels[after[k]]
            ):
                return False
        shared["attach"] = [after]
    if before:
        shared["revoke"] = [before]
    return True


def _project(vector, eid, scope, shared, archives):
    names = vector.entity_names([eid])[eid]
    edges = vector.relations(entities=[eid])
    bases = vector.get_by_ids([e["basis"] for e in edges])
    members = {k: n for k, n in bases.items() if n.is_latest
               and (n.app_id, n.user_id, n.agent_id) == scope}
    if not any(r["type"] == "project" and r["basis"] in members for r in names):
        return []
    others = {e["basis"] for e in vector.relations(versions=list(members))
              if e["from_type"] == "version" and e["to"] != eid and e["relation"] in ("project", "subject")}
    for e in edges:
        if e["basis"] not in members:
            continue
        if e["basis"] in others or e["relation"] == "mention":
            shared.setdefault("revoke", []).append(e)
        elif e["basis"] not in archives:
            archives.append(e["basis"])
    shared["object_id"] = eid
    return list(members.values())
