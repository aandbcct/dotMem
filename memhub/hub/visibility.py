"""统一 Hub 详情、列表、取证与召回的公开字段和用途。"""
from __future__ import annotations

import time
from typing import Literal

from fastapi import HTTPException

from memhub.retrieval.hybrid_engine import _valid_at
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


def available(vector, nodes, purpose):
    """按层批取固定依据。缺失、被替换或停用时，引用它的派生项一并撤下。"""
    roots = {n.node_id: n for n in nodes if visible(n, purpose)}
    if purpose == "history" or not any((n.custom or {}).get("depends_on") for n in roots.values()):
        return roots
    pool = roots.copy()
    pending = roots.values()
    checked = set(roots)
    while pending:
        ids = {mid for n in pending for mid in (n.custom or {}).get("depends_on", [])} - checked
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
                          for dep in (n.custom or {}).get("depends_on", []))]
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


def items(vector, nodes, purpose):
    """固定版与召回共用序列化。旧 SDK 的演化正文不能夹带到自动答案。"""
    if not nodes:
        return []
    evidence = vector.evidence_for([n.node_id for n in nodes])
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
                   objects=custom.get("objects", []), memory_at=node.memory_at, source_ids=ids)
        for key in ("actor", "creator_id", "archived", "entities"):
            if key in custom:
                row[key] = custom[key]
        edges = [edge for edge in evidence[node.node_id] if edge["source_id"] in ids]
        if edges:
            row["evidence"] = edges
        rows.append(row)
    return rows


def detail(vector, node, view, purpose, limit, cursor):
    if view == "exact":
        if not available(vector, [node], purpose):
            raise HTTPException(404, "memory not found")
        return items(vector, [node], purpose)[0]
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
        rows = items(vector, shown, purpose)
        if len(heads) > 1 or rows[0]["state"] == "disputed":
            return {"state": "disputed", "items": rows}
        return rows[0]
    versions.sort(key=lambda n: (n.valid_from or n.memory_at or n.gmt_created, n.node_id), reverse=True)
    if cursor is not None:
        positions = {n.node_id: i for i, n in enumerate(versions)}
        if cursor not in positions:
            raise HTTPException(422, "unknown history cursor")
        versions = versions[positions[cursor] + 1:]
    return {"items": items(vector, versions[:limit], purpose), "truncated": len(versions) > limit,
            "next_cursor": versions[limit - 1].node_id if len(versions) > limit else None}


def fragments(vector, node, purpose, start=None, end=None):
    """先按固定版的证据区间扣除不可见部分，再切原文，保留原坐标。"""
    if not visible(node, purpose):
        return []
    left = start if start is not None else 0
    right = end if end is not None else len(node.content)
    if not 0 <= left < right <= len(node.content):
        raise HTTPException(422, "invalid source span")
    custom = node.custom or {}
    source = custom.get("source", {})
    blocked = []
    if custom.get("maintenance") and purpose == "auto":
        blocked.extend(custom.get("instructions", [[0, len(node.content)]]))
    if purpose != "history":
        claims = vector.source_claims(node.node_id)
        refs = source.get("references") or []
        ids = [claim["memory_id"] for claim in [*claims, *refs]]
        targets = vector.get_by_ids(ids) if ids else {}
        allowed = available(vector, targets.values(), "auto")
        # 只有本人选中的区间可以放宽，不能靠点开同一条原话解锁邻项。
        selected = available(vector, targets.values(), purpose) if purpose == "explicit" and start is not None else {}
        for claim in claims:
            mid = claim["memory_id"]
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


def recall_groups(vector, groups):
    """按同批实际命中项取元数据，保留混排分数与方法字段。"""
    nodes = vector.get_by_ids([row["memory_id"] for group in groups.values() for row in group])
    shown = available(vector, nodes.values(), "auto")
    rows = {item["memory_id"]: item for item in items(vector, list(shown.values()), "auto")}
    for key, group in groups.items():
        groups[key] = [dict(rows[r["memory_id"]], score=r["score"]) for r in group if r["memory_id"] in rows]
    return groups
