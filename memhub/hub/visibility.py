"""统一 Hub 详情、列表、取证与召回的公开字段和用途。"""
from __future__ import annotations

import re
import time
from typing import Literal

from memhub.retrieval.hybrid_engine import _compact_span, _valid_at
from memhub.retrieval.reader import Reader
from memhub.types import Layer, MemoryNode, MemoryStatus

Purpose = Literal["auto", "explicit", "history"]


def use(node: MemoryNode) -> str:
    custom = node.custom or {}
    return next((key for key in ("archived", "outdated", "quiet") if custom.get(key)), "normal")


def visible(node: MemoryNode, purpose: Purpose) -> bool:
    if node.status != MemoryStatus.ACTIVE:
        return False
    return purpose == "history" or (
        node.is_latest and _valid_at(node, int(time.time()))
        and (use(node) == "normal" or (purpose == "explicit" and use(node) == "quiet"))
    )


def _dependencies(node):
    custom = node.custom or {}
    if node.layer == Layer.L3_DERIVED:
        return [*custom.get("source_ids", []), *custom.get("member_schema_ids", [])]
    return custom.get("depends_on", [])


def available(vector, nodes, purpose):
    """按层批取固定依据。缺失、被替换或停用时，引用它的派生项一并撤下。"""
    roots = {n.node_id: n for n in nodes if visible(n, purpose)}
    if purpose == "history" or not any(_dependencies(n) for n in roots.values()):
        return roots
    pool = roots.copy()
    pending = roots.values()
    checked = set(roots)
    while pending:
        ids = {mid for n in pending for mid in _dependencies(n)} - checked
        if not ids:
            break
        checked.update(ids)
        batch = vector.get_by_ids(list(ids))
        pending = [n for n in batch.values() if visible(n, "auto")]
        pool.update((n.node_id, n) for n in pending)
    while True:
        # 点名只扩大所选目标的可见性，不能连带解锁另一条停用依据。
        blocked = [mid for mid, n in pool.items()
                   if any(dep not in pool or use(pool[dep]) != "normal"
                          for dep in _dependencies(n))]
        if not blocked:
            return {mid: n for mid, n in roots.items() if mid in pool}
        for mid in blocked:
            del pool[mid]


def fact_id(node):
    return (node.custom or {}).get("fact_id", node.node_id)


def _state(node):
    if use(node) in ("archived", "outdated"):
        return use(node)
    if not node.is_latest:
        return "historical"
    return "disputed" if (node.custom or {}).get("conflicts_with") else "current"


def endpoints(edge, kind):
    return [edge[k] for k in ("from", "to") if edge[k + "_type"] == kind]


def relations(vector, edges, purpose="auto", selected=(), *, scope=None):
    """每条边只沿可用的支持和端点展开，避免把另一个被停用的对象带出。"""
    entity_ids = {v for e in edges for v in endpoints(e, "entity")}
    labels = vector.entity_names(list(entity_ids)) if entity_ids else {}
    ids = {v for e in edges for v in [e["basis"], *endpoints(e, "version")]}
    ids.update(d["basis"] for values in labels.values() for d in values)
    nodes = vector.get_by_ids(list(ids))
    if scope is not None:
        nodes = {mid: n for mid, n in nodes.items() if (n.app_id, n.user_id, n.agent_id) == scope}
    allowed = available(vector, nodes.values(), "history" if purpose == "history" else "auto")
    if purpose == "explicit":
        allowed.update(available(vector, [nodes[i] for i in selected if i in nodes], purpose))
    names = {}
    for eid, values in labels.items():
        usable = [label for label in values if label["basis"] in allowed]
        if usable:
            names[eid] = dict(usable[-1], aliases=[label["name"] for label in usable])
    valid = [e for e in edges if e["basis"] in allowed and
             all(v in allowed for v in endpoints(e, "version")) and
             all(v in names for v in endpoints(e, "entity"))]
    return valid, names, allowed


def items(vector, nodes, purpose, *, detail=False):
    """固定版与召回共用序列化。旧 SDK 的演化正文不能夹带到自动答案。"""
    if not nodes:
        return []
    mids = [n.node_id for n in nodes]
    evidence = vector.evidence_for(mids)
    files = vector.file_evidence(mids)
    edges = vector.relations(versions=mids, history=purpose == "history") if detail else []
    scope = (nodes[0].app_id, nodes[0].user_id, nodes[0].agent_id)
    valid, labels, _ = relations(vector, edges, purpose, mids, scope=scope) if edges else ([], {}, {})
    refs = {}
    for node in nodes:
        custom = node.custom or {}
        refs[node.node_id] = list(dict.fromkeys([
            *custom.get("raw_source_ids", custom.get("source_ids", [])),
            *([custom["source_node_id"]] if custom.get("source_node_id") else []),
            *(item["source_id"] for item in evidence[node.node_id]),
        ]))
    raws = vector.get_by_ids([sid for ids in refs.values() for sid in ids])
    rows = []
    for node in nodes:
        row = Reader.memory_node_to_item(node).to_dict()
        custom = node.custom or {}
        ids = [sid for sid in refs[node.node_id] if sid in raws and raws[sid].layer == Layer.L0_RAW
               and (raws[sid].app_id, raws[sid].user_id, raws[sid].agent_id) == (node.app_id, node.user_id, node.agent_id)
               and visible(raws[sid], purpose)]
        if row.get("source_node_id") not in ids:
            row.pop("source_node_id", None)
        row.update(fact_id=fact_id(node), role=custom.get("role", "unknown"),
                   mood=custom.get("mood", "inferred"), state=_state(node), use=use(node),
                   objects=[], memory_at=node.memory_at, source_ids=ids)
        for key in ("actor", "creator_id", "archived"):
            if key in custom:
                row[key] = custom[key]
        edges = [edge for edge in evidence[node.node_id] if edge["source_id"] in ids]
        edges.extend(files.get(node.node_id, []))
        if edges:
            row["evidence"] = edges
        if detail:
            row["relations"] = [e for e in valid if node.node_id in [e["basis"], *endpoints(e, "version")]]
            attach_entities(row, row["relations"])
            for role in row.get("entities", []):
                label = labels[role["id"]]
                role.update(type=label["type"], name=label["name"])
        rows.append(row)
    return rows


def attach_entities(row, edges):
    roles = [{"id": e["to"], "role": e["relation"]} for e in edges if
             e["from_type"] == "version" and e["from"] == row["memory_id"]
             and e["to_type"] == "entity" and not e.get("revoked")]
    row["objects"] = list(dict.fromkeys(r["id"] for r in roles))
    if roles:
        row["entities"] = roles


def detail(vector, node, view, purpose, limit, cursor):
    from fastapi import HTTPException

    if view == "exact":
        if not available(vector, [node], purpose):
            raise HTTPException(404, "memory not found")
        return items(vector, [node], purpose, detail=True)[0]
    if view == "history" and purpose != "history":
        raise HTTPException(404, "memory not found")
    ids = vector.fact_versions(fact_id(node))
    versions = vector.get_by_ids([node.node_id, fact_id(node), *ids])
    versions = [n for n in versions.values() if n.status == MemoryStatus.ACTIVE
                and (n.app_id, n.user_id, n.agent_id) == (node.app_id, node.user_id, node.agent_id)]
    if view == "current":
        heads = [n for n in versions if visible(n, "explicit")]
        shown = list(available(vector, heads, purpose).values())
        if not shown:
            if heads:
                raise HTTPException(404, "memory not found")
            return {"state": "no_current"}
        rows = items(vector, shown, purpose, detail=True)
        if len(heads) > 1 or rows[0]["state"] == "disputed":
            return {"state": "disputed", "items": rows}
        return rows[0]
    versions.sort(key=lambda n: (n.valid_from or n.memory_at or n.gmt_created, n.node_id), reverse=True)
    if cursor is not None:
        positions = {n.node_id: i for i, n in enumerate(versions)}
        if cursor not in positions:
            raise HTTPException(422, "unknown history cursor")
        versions = versions[positions[cursor] + 1:]
    return {"items": items(vector, versions[:limit], purpose, detail=True), "truncated": len(versions) > limit,
            "next_cursor": versions[limit - 1].node_id if len(versions) > limit else None}


def _legacy_blocks(content, retired):
    """只认完整旧措辞所在的分句。无法定位的改写不能按猜测放行。"""
    claims = {_compact_span(text).strip("，,。！？.!?；;") for text in retired}
    remaining = claims.copy()
    # 旧批次没有引用坐标，助手和工具的改述无法可靠对应到用户分句。
    blocked = []
    user_turn = True
    for match in re.finditer(r"[^，,。！？.!?\n；;]+[，,。！？.!?\n；;]*", content):
        clause = match.group().strip()
        if role := re.match(r"^\[(\w+)\]:\s*", clause):
            user_turn = role[1] == "user"
            clause = clause[role.end():]
        if not user_turn:
            blocked.append(match.span())
            continue
        text = _compact_span(clause).strip("，,。！？.!?；;")
        found = {claim for claim in claims if claim and claim in text}
        # 同一来源其余分句可能复述了旧句的一部分。
        if found or (text and any(text in claim for claim in claims)):
            blocked.append(match.span())
            remaining -= found
    return [(0, len(content))] if remaining else blocked


def fragments(vector, node, purpose, start=None, end=None, *, batch=None, retired=None):
    """先按固定版的证据区间扣除不可见部分，再切原文，保留原坐标。"""
    if not visible(node, purpose):
        return []
    left = start if start is not None else 0
    right = end if end is not None else len(node.content)
    if not 0 <= left < right <= len(node.content):
        from fastapi import HTTPException

        raise HTTPException(422, "invalid source span")
    custom = node.custom or {}
    source = custom.get("source", {})
    blocked = []
    if custom.get("maintenance") and purpose != "history" and not (purpose == "explicit" and start is not None):
        blocked.extend(custom.get("instructions", [[0, len(node.content)]]))
    if purpose != "history":
        if retired:
            blocked.extend(_legacy_blocks(node.content, retired.values()))
        claims = vector.source_claims(node.node_id) if batch is None else batch[0][node.node_id]
        refs = source.get("references") or []
        ids = [claim["memory_id"] for claim in [*claims, *refs]]
        if batch is None:
            targets = vector.get_by_ids(ids) if ids else {}
            allowed = available(vector, targets.values(), "auto")
        else:
            allowed = batch[1]
        # 只有本人选中的区间可以放宽，不能靠点开同一条原话解锁邻项。
        selected = available(vector, targets.values(), purpose) if purpose == "explicit" and start is not None else {}
        for claim in claims:
            mid = claim["memory_id"]
            # 升级时旧库仅登记整段，本条失效措辞已按上面的分句定位处理。
            if retired and mid in retired and claim["span"] == [0, len(node.content)]:
                continue
            if mid not in allowed and not (mid in selected and claim["span"] == [left, right]):
                blocked.append(claim["span"])
        for ref in refs:
            if ref["memory_id"] not in allowed:
                blocked.append(ref.get("span") or [0, len(node.content)])
    rows = []
    for begin, stop in sorted(blocked) + [(right, right)]:
        if left < min(begin, right):
            span = [left, min(begin, right)]
            rows.append({"source_id": node.node_id, "memory_id": node.node_id,
                         "session_id": node.session_id, "role": source.get("role", "unknown"),
                         "memory_at": node.memory_at, "span": span, "content": node.content[slice(*span)],
                         **({"actor": source["actor"]} if "actor" in source else {})})
        left = max(left, stop)
    return rows
