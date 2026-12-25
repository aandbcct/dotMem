"""在混合召回候选上按可见依据展开，控制单次交付量。"""
from dataclasses import replace

from memhub.hub import visibility as vis
from memhub.isolation import build_filter
from memhub.retrieval.bm25 import tokenize
from memhub.retrieval.hybrid_engine import _LEXICAL_CACHE, _cosine_score, hub_query
from memhub.types import Layer, MemoryStatus


def fresh(vector, items, now, stale):
    expired = vector.get_by_ids([item.memory_id for item in items if stale(item, now)])
    return [i for i in items if i.memory_id not in expired or
            (expired[i.memory_id].custom or {}).get("mood") == "possible"]


def _scope(client, layers):
    return build_filter(app_ids=[client.settings.default_app_id], user_id="default",
                        agent_ids=[""], layers=layers, statuses=[MemoryStatus.ACTIVE])


def _raw(client, body, hits, sessions, retired):
    vector = client.factory.vector
    where = _scope(client, [Layer.L0_RAW])
    if sessions:
        where["session_id"] = {"$in": sessions}

    def prepare(nodes):
        # 冷建只读元数据和原文，不逐条取向量。限制变化随原库代次失效。
        if not nodes:
            return []
        supports = vector.get_metadata_nodes(_scope(client, [Layer.L1_FACT, Layer.L2_PROFILE, Layer.L3_DERIVED]))
        batch = (vector.claim_sets([n.node_id for n in nodes]), vis.available(vector, supports, "auto"),
                 {n.node_id: n for n in supports})
        claims = retired.get(client, nodes)
        return [replace(n, content=row["content"], tags=[]) for n in nodes
                for row in vis.fragments(vector, n, "auto", batch=batch, retired=claims.get(n.node_id))]

    nodes, index = _LEXICAL_CACHE.get(vector, where | {"has_claims": True}, prepare=prepare)
    terms = tokenize(body.query)
    ranked = sorted(index.scores(terms).items(), key=lambda p: -p[1])
    scores = {nodes[i].node_id: score for i, score in ranked[:body.raw_limit + 1]}
    semantic = {item.memory_id: item.score for item in hits}
    scores.update(semantic)
    raws = vector.get_by_ids(list(scores))
    claims = retired.get(client, raws.values())
    rows = []
    for mid, score in scores.items():
        if mid not in raws:
            continue
        for row in vis.fragments(vector, raws[mid], "auto", retired=claims.get(mid)):
            if (mid not in semantic or mid in claims) and not set(terms).intersection(tokenize(row["content"])):
                continue
            rows.append(dict(row, score=score))
    return rows


def _named(client, body):
    # 历史和停用内容必须有本条词项依据，不能从向量邻居或项目连带扩大。
    where = _scope(client, [Layer.L1_FACT, Layer.L2_PROFILE, Layer.L3_DERIVED])
    if body.purpose == "explicit":
        where["quiet"] = True
    nodes, index = _LEXICAL_CACHE.get(client.factory.vector, where)
    terms = tokenize(body.query)
    hits = sorted(index.scores(terms).items(), key=lambda p: -p[1])
    if body.purpose == "history":
        return [nodes[i] for i, _ in hits[:body.limit + 1]]
    candidates = [nodes[i] for i, _ in hits if vis.visible(nodes[i], "explicit")]
    needle = body.query.casefold().strip()
    exact = [n for n in candidates if len(needle) >= 2 and (
        needle in n.content.casefold() or n.content.casefold().strip("。.!！") in needle
    )]
    # 项目名只能确定对象，不代表该对象下任何一件停用事项。
    if len(exact) != 1:
        return []
    item, = exact
    vector = client.factory.vector
    edges = vector.relations(versions=[item.node_id])
    _, labels, _ = vis.relations(vector, edges)
    if any(needle == name.casefold() for label in labels.values() for name in label["aliases"]):
        return []
    return exact


def _expand(client, body, candidates):
    vector = client.factory.vector
    scope = client.settings.default_app_id, "default", ""
    requested = body.context.objects if body.context else None
    bound = body.limit * 3
    # 先取混合候选自己的身份与角色；随后每跳各用独立的端点预算。
    initial = max(bound, len(candidates) * 3)
    edges = vector.relations(versions=list(candidates), entities=(requested or [])[:bound], limit=initial + 1)
    cut = len(edges) > initial or len(requested or []) > bound
    valid, names, nodes = vis.relations(vector, edges[:initial], scope=scope)
    query = body.query.casefold()
    direct = [eid for eid, label in names.items()
              if any(name.casefold() in query for name in label["aliases"])]
    roots = [eid for eid in (requested or direct) if eid in names]
    if names and not requested and not direct:
        # 同一身份描述必须自身命中，不能凭进度近邻倒推出唯一对象。
        embedding = hub_query.get()["embedding"]
        terms = set(tokenize(query))
        matches = {}
        for eid, label in names.items():
            basis = label["basis"]
            if basis not in candidates:
                continue
            node = nodes[basis]
            # 名称之外须由身份描述直接支撑。相同的向量不代表所有名称都在问题中。
            unique_description = sum(v["basis"] == basis for v in names.values()) == 1
            score = _cosine_score(embedding, node.embedding)
            description = (node.custom or {}).get("identity_description")
            if unique_description and (query in node.content.casefold() or score >= 0.60
                                       or (description and description.casefold() in query)):
                matches[eid] = terms.intersection(tokenize(node.content)), score
        # 只剔除词项被另一描述完全覆盖且语义更弱的候选，保留并列与各有依据的比较对象。
        for eid, (matched, score) in matches.items():
            if not any(matched < other and score < similarity for other, similarity in matches.values()):
                roots.append(eid)
    objects = [{"id": eid, "name": names[eid]["name"], "basis": names[eid]["basis"],
                "snippet": nodes[names[eid]["basis"]].content}
               for eid in dict.fromkeys(roots)]
    paths, links = {}, {}
    frontier = list(dict.fromkeys(roots))
    visited = set()
    for _ in range(2):
        if not frontier:
            break
        batch = vector.relations(entities=frontier, limit=bound + 1)
        cut |= len(batch) > bound
        step, labels, supports = vis.relations(vector, batch[:bound], scope=scope)
        visited.update(frontier)
        frontier = []
        for edge in step:
            mid = edge["basis"]
            if edge["from_type"] == "version":
                eid = edge["to"]
                if eid in roots and mid != names[eid]["basis"]:
                    paths.setdefault(mid, [names[eid]["basis"], eid, mid])
                continue
            a, b = edge["from"], edge["to"]
            key = a, edge["relation"], b
            link = links.setdefault(key, {"from": a, "from_name": labels[a]["name"],
                                          "relation": edge["relation"], "to": b,
                                          "to_name": labels[b]["name"], "basis": []})
            if mid not in link["basis"]:
                link["basis"].append(mid)
            frontier.extend(v for v in (a, b) if v not in visited and v not in frontier)
        valid.extend(e for e in step if e not in valid)
        nodes.update(supports)
    return objects, valid, nodes, paths, list(links.values()), cut


def result(client, body, groups, hits, sessions, retired):
    vector = client.factory.vector
    scores = {r["memory_id"]: r["score"] for group in groups.values() for r in group}
    candidates = vector.get_by_ids(list(scores))
    selected = vis.available(vector, candidates.values(), "auto")
    normal = [r["memory_id"] for r in groups["normal"] if r["memory_id"] in selected]
    objects, edges, links, paths, cut = [], [], [], {}, False
    if body.limit > 0:
        objects, edges, nodes, paths, links, cut = _expand(client, body, selected)
        selected.update(nodes)
        if objects or (body.context and body.context.objects is not None):
            # 先交路径的依据，再交同对象的事实。无归属条目不能充当项目进度。
            linked = [mid for link in links for mid in link["basis"]]
            # 端点依据更正后可能没有剩余方向，保留原本命中的正文，不为自身造路径。
            materials = {o["basis"] for o in objects if (selected[o["basis"]].custom or {}).get("relation_material")}
            hits_on_object = [mid for mid in normal if mid in paths or mid in materials]
            related = list(dict.fromkeys([*linked, *hits_on_object, *paths]))
            # 直接点名时保留原本命中的同名独立材料，不按名称猜测归属，也不扩大指定对象的范围。
            if not body.context or body.context.objects is None:
                names = [o["name"] for o in objects if o["name"].casefold() in body.query.casefold()]
                remaining = [mid for mid in normal if mid not in related]
                if names and remaining:
                    independent = {mid for mid, name in vector.unlinked_mentions(remaining, names)
                                   if name in selected[mid].content}
                    related.extend(mid for mid in remaining if mid in independent)
            normal = related
        if body.purpose != "auto":
            named = vis.available(vector, _named(client, body), body.purpose)
            selected.update(named)
            normal = list(dict.fromkeys([*named, *normal]))
    cut |= len(normal) > body.limit
    groups["normal"] = [{"memory_id": mid} for mid in normal[:body.limit]]
    wanted = {r["memory_id"] for group in groups.values() for r in group}
    rows = {r["memory_id"]: r for r in vis.items(vector, [selected[mid] for mid in wanted if mid in selected],
                                                  body.purpose)}
    for mid, row in rows.items():
        row["score"] = scores.get(mid, 0.0)
        vis.attach_entities(row, edges)
        if mid in paths:
            row["path"] = paths[mid]
    for key, group in groups.items():
        groups[key] = [rows[r["memory_id"]] for r in group if r["memory_id"] in rows]
    conv = _raw(client, body, hits, sessions, retired) if body.raw_limit > 0 else []
    cut |= len(conv) > body.raw_limit
    result = {"memories": groups, "conversations": conv[:body.raw_limit]}
    if objects or (body.context and body.context.objects is not None):
        result["objects"] = objects[:body.limit]
        cut |= len(objects) > body.limit
    chars, lines = client.settings.hub_recall_max_chars, client.settings.hub_recall_max_lines
    for group in [result.get("objects", []), groups["normal"], *[g for k, g in groups.items() if k != "normal"],
                  result["conversations"]]:
        for i, row in enumerate(group):
            text = row.get("snippet", row.get("content", ""))
            if row.get("retired_claims"):
                text = "\n".join([text, *row["retired_claims"]])
            if chars is not None:
                chars -= len(text)
            if lines is not None:
                lines -= text.count("\n") + 1
            if (chars is not None and chars < 0) or (lines is not None and lines < 0):
                cut = True
                del group[i:]
                break
    reachable = {obj["id"] for obj in result.get("objects", [])}
    returned = {r["memory_id"] for g in groups.values() for r in g}
    for link in links:
        link["basis"] = [mid for mid in link["basis"] if mid in returned]
        if link["basis"] and reachable.intersection([link["from"], link["to"]]):
            result.setdefault("links", []).append(link)
            reachable.update([link["from"], link["to"]])
    result["truncated"] = cut
    return result
