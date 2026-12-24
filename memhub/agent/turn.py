"""在原提炼、决策和版本计划中传递本轮出处与回执。"""
from __future__ import annotations

import json

from memhub.providers.llm import chunk_text_for_llm
from memhub.storage.relations import ROLES


def _locate(text, item):
    quote = item.get("quote")
    if not isinstance(quote, str) or not quote:
        return None
    start = text.find(quote)
    if start < 0:
        return None
    if text.find(quote, start + 1) >= 0:
        left, right = item.get("before", ""), item.get("after", "")
        if not isinstance(left, str) or not isinstance(right, str):
            return None
        whole = left + quote + right
        pos = text.find(whole)
        if pos < 0 or text.find(whole, pos + 1) >= 0:
            return None
        start = pos + len(left)
    return [start, start + len(quote)]


class SourceTurn:
    """只保存本次请求的证据定位；持久化沿用原计划日志。"""

    def __init__(self, vector, raws, payload, key, span):
        self.vector = vector
        self.raws = raws
        self.key = key
        self.selected = span if payload["mode"] == "remember" else None
        self.context = payload.get("context")
        self.claims = vector.claim_sets([r.node_id for r in raws], support_only=True)
        self.known = vector.get_by_ids([c["memory_id"] for cs in self.claims.values() for c in cs])
        self.parts = []
        self.procedure_ids = []
        self.shared = dict(request_id=payload["request_id"], mode=payload["mode"],
                           source_ids=list(self.claims), span=self.selected, evidence=[])
        if payload.get("requester_id"):
            self.shared["requester_id"] = payload["requester_id"]

    def reuse_selection(self):
        if not self.selected:
            return False
        raw = self.raws[0]
        claims = [c for c in self.claims[raw.node_id]
                  if c["span"][0] < self.selected[1] and c["span"][1] > self.selected[0]]
        if len(claims) == 1 and claims[0]["span"] == self.selected and not raw.custom.get("maintenance"):
            self.part(raw, self.selected, self.known[claims[0]["memory_id"]], reused=True)
            return True
        return False

    def part(self, raw, span, node=None, *, reused=False, disputed=False):
        part = dict(message=raw.custom["source"]["message"], span=span,
                    outcome="ambiguous" if node is None or disputed else "saved")
        if node:
            part.update(memory_id=node.node_id, fact_id=node.custom.get("fact_id", node.node_id))
        if reused:
            part["reused"] = True
        if part not in self.parts:
            self.parts.append(part)

    def batches(self, budget):
        """整轮优先，长消息分片时保留局部编号、原文和相邻上下文。"""
        batch = []
        for index, raw in enumerate(self.raws, 1):
            source = raw.custom["source"]
            known = [dict(c, content=self.known[c["memory_id"]].content)
                     for c in self.claims[raw.node_id]]
            start, end = self.selected or [0, len(raw.content)]
            header = dict(message=index, role=source["role"], at=raw.memory_at,
                          known=known, references=source.get("references", []),
                          maintenance=raw.custom.get("maintenance", False))
            text = raw.content
            if source.get("denied_spans"):
                header["denied_spans"] = source["denied_spans"]
                # 只在提炼副本等长遮盖已拒指令，原话与引句定位仍按净化后全文。
                chars = list(text)
                for a, b in source["denied_spans"]:
                    chars[a:b] = " " * (b - a)
                text = "".join(chars)
            prefix = json.dumps(header, ensure_ascii=False)
            for chunk in chunk_text_for_llm(text[start:end], budget):
                block = prefix + "\n[" + source["role"] + "]: " + chunk
                if batch and budget and len("\n".join(batch)) + len(block) > budget:
                    yield "\n".join(batch)
                    previous = batch[-1][-160:]
                    batch = ["Previous context only: " + previous]
                batch.append(block)
        if batch:
            yield "\n".join(batch)

    async def extract(self, extractor, current_time):
        result = {"facts": [], "identity": [], "intentions": []}
        if self.reuse_selection():
            return result
        for block in self.batches(extractor.max_content_chars):
            if self.context:
                block = "Context only: " + json.dumps(self.context, ensure_ascii=False) + "\n" + block
            response = await extractor.extract_system1(content=block, current_time=current_time,
                                                       shared_mode=self.shared["mode"])
            for group in result:
                for candidate in response.get(group, []):
                    if isinstance(candidate, dict):
                        item = dict(candidate)
                        if self.selected:
                            item.pop("durable", None)
                        result[group].append(item)
        return result

    def locate(self, meta):
        proposals = []
        projects = {}
        omitted = []
        if not self.selected:
            for raw in self.raws:
                for claim in self.claims[raw.node_id]:
                    if not raw.custom.get("maintenance"):
                        self.part(raw, claim["span"], self.known[claim["memory_id"]], reused=True)
        for item in meta:
            if item.get("type") == "context":
                continue
            number = item.get("message", 1 if len(self.raws) == 1 else None)
            if type(number) is not int or not 1 <= number <= len(self.raws):
                self.shared["unlocated"] = True
                continue
            raw = self.raws[number - 1]
            source = raw.custom["source"]
            start, stop = self.selected or [0, len(raw.content)]
            span = _locate(raw.content[start:stop], item)
            if span:
                span = [start + n for n in span]
            elif self.selected and len(meta) == 1 and "quote" not in item and source.get("kind") != "file":
                span = self.selected
            else:
                self.part(raw, [start, stop])
                continue
            if any(a < span[1] and b > span[0] for a, b in source.get("denied_spans", ())):
                continue
            if raw.custom.get("maintenance") and any(
                a < span[1] and b > span[0] for a, b in raw.custom.get("instructions", [[start, stop]])
            ):
                continue
            known = self.claims[raw.node_id]
            match = [c for c in known if (
                item.get("memory_id") == c["memory_id"]
                or item["content"] == self.known[c["memory_id"]].content
            )]
            if len(match) == 1 and match[0]["span"][0] < span[1] and match[0]["span"][1] > span[0]:
                self.part(raw, match[0]["span"], self.known[match[0]["memory_id"]], reused=True)
                continue
            # 仅原句内的名称可用于身份、改名和有向关系。省略的项目归属另按原文顺序核实。
            quote = raw.content[slice(*span)]
            entities = []
            for e in item["entities"] if isinstance(item.get("entities"), list) else []:
                if not isinstance(e, dict) or not all(
                    isinstance(e.get(k), str) and e[k].strip() for k in ("name", "type", "role")
                ) or e["role"] not in ROLES:
                    continue
                entity = {k: e[k] for k in ("name", "type", "role")}
                if e["name"] not in quote:
                    if source["role"] == "user" and e["type"] == e["role"] == "project":
                        omitted.append((raw.node_id, span[0], entities, entity))
                    continue
                if e["type"] == "project":
                    key = raw.node_id, e["name"]
                    projects[key] = min(projects.get(key, span[1]), span[1])
                if e.get("object_id") in ((self.context or {}).get("objects") or []):
                    entity["object_id"] = e["object_id"]
                if (e.get("identity") is True and item["kind"] != "intention"
                        and item.get("type", "fact") == "fact" and item.get("mood") != "possible"):
                    entity["identity"] = True
                    description = e.get("description")
                    if isinstance(description, str) and description.strip() and description in quote:
                        entity["description"] = description
                previous = e.get("previous_name")
                if isinstance(previous, str) and previous and previous in quote and source["role"] == "user":
                    entity["previous_name"] = previous
                entities.append(entity)
            names = {e["name"] for e in entities}
            proposed = item["links"] if isinstance(item.get("links"), list) else []
            links = [{k: link[k] for k in ("from", "relation", "to")}
                     for link in proposed
                     if isinstance(link, dict) and all(isinstance(link.get(k), str) and link[k]
                         for k in ("from", "relation", "to"))
                     and link["from"] in names and link["to"] in names and link["relation"] in quote]
            item.update(entities=entities, links=links)
            role = source["role"]
            mood = item.get("mood")
            if mood not in ("reported", "possible", "proposed", "committed", "observed", "inferred"):
                mood = "inferred" if role != "user" else "reported"
            kind = item.get("type")
            if kind in ("progress", "evaluation", "decision", "promise", "experience"):
                item["kind"] = kind
            # 原句、角色和引用均从原记录取得，不信任模型回传的节点或作者。
            item.update(owner={"user": "user", "assistant": "agent"}.get(role, ""),
                        speaker=role, mood=mood, source_ids=[raw.node_id],
                        memory_at=raw.memory_at, span=span,
                        same_source=[c["memory_id"] for c in known],
                        depends_on=[ref["memory_id"] for ref in source.get("references", [])
                                    if "span" not in ref or
                                    (ref["span"][0] < span[1] and ref["span"][1] > span[0])])
            for field in ("quote", "before", "after", "memory_id"):
                item.pop(field, None)
            if item not in proposals:
                proposals.append(item)
        # 只接受模型逐项指出、同条本人原文中此前确实出现过的项目，不能由省略项继续传递。
        for source_id, start, entities, entity in omitted:
            end = projects.get((source_id, entity["name"]))
            if end is not None and end <= start and entity not in entities:
                entities.append(entity)
        return proposals

    def protect(self, ops, meta):
        """自动材料不能执行维护操作，也不能把未决替换降为独立当前值。"""
        chosen = [(op.decision.get("target") or {}).get("choice") for op in ops]
        targets = self.vector.get_by_ids([tid for tid in chosen if tid and tid != "NONE"])
        retired = set()
        blocked = set()
        for op, item, tid in zip(ops, meta, chosen, strict=True):
            pid = op.proposal_ids[0]
            if op.op == "SKIP" and op.memory_id in item["same_source"]:
                op.expected_revisions = {}
            old = targets.get(tid)
            if old and tid not in item["same_source"] and (
                (old.custom or {}).get("archived") or (old.custom or {}).get("outdated")
            ):
                if op.op == "SKIP":
                    op.expected_revisions = {}
                elif op.update_type != "SUPPLEMENT" or "effective" in op.decision:
                    # 关系待核时只收紧原话区间，不能把它伪装成支持旧版的证据。
                    blocked.add(pid)
                    self.shared["evidence"].append(dict(
                        memory_id=tid, source_id=item["source_ids"][0], span=item["span"], supports=False))
            stale_link = any(t in self.known and not self.known[t].is_latest for t in op.target_ids)
            unsafe = (pid in blocked or op.op in ("DELETE", "INVALID", "NEED_CONTEXT")
                      or "effective" in op.decision or blocked.intersection(op.target_ids)
                      or (stale_link and op.op != "SKIP")
                      or retired.intersection(op.supersedes)
                      or (op.supersedes and (self.selected or item["depends_on"]
                          or set(item["same_source"]).intersection(op.supersedes))))
            if unsafe:
                op.op = "RAW_ONLY"
                op.target_ids = op.supersedes = []
                op.expected_revisions = {}
                op.memory_id = None
                blocked.add(pid)
            retired.update(op.supersedes)

    def finish(self, ops, meta, nodes):
        by_id = {r.node_id: r for r in self.raws}
        resolved = {n.custom["proposal_ids"][0]: n for n in nodes}
        targets = self.vector.get_by_ids([t for op in ops for t in op.target_ids if t not in resolved])
        for op, item in zip(ops, meta, strict=True):
            raw = by_id[item["source_ids"][0]]
            span = item["span"]
            pid = op.proposal_ids[0]
            if op.op == "SKIP":
                node = resolved.get(op.memory_id) or targets[op.memory_id]
                resolved[pid] = node
                if (not node.is_latest or (node.custom or {}).get("outdated")) and node.node_id not in item["same_source"]:
                    self.shared["evidence"].append(dict(memory_id=node.node_id, source_id=raw.node_id,
                                                        span=span, supports=not item["depends_on"]
                                                        and item["speaker"] != "assistant"))
                    continue
                if node.node_id in item["same_source"]:
                    claim = next(c for c in self.claims[raw.node_id] if c["memory_id"] == node.node_id)
                    self.part(raw, claim["span"], node, reused=True)
                    continue
                if item["depends_on"] or item["speaker"] == "assistant":
                    self.part(raw, span, node, reused=True)
                    continue
            elif op.op == "ADD":
                node = resolved[pid]
                node.memory_at = raw.memory_at
                node.owner = item["owner"]
                custom = node.custom
                custom.update(fact_id=node.node_id, source_node_id=raw.node_id,
                              mood=item["mood"], role=item["speaker"])
                if item["entities"]:
                    identities = [e for e in item["entities"] if e.get("identity")]
                    if len(identities) == 1 and identities[0].get("description"):
                        custom["identity_description"] = identities[0]["description"]
                    self.shared.setdefault("candidates", []).append(dict(
                        basis=node.node_id, entities=item["entities"], links=item["links"]))
                    if self.context and self.context.get("objects"):
                        self.shared["selected"] = self.context["objects"]
                if isinstance(item.get("subject"), str):
                    custom["subject"] = item["subject"]
                if item["depends_on"]:
                    custom["depends_on"] = item["depends_on"]
                actor = raw.custom.get("actor")
                if actor:
                    custom.update(actor=actor, creator_id=actor)
                if op.update_type in ("OVERRIDE", "NEGATE", "HISTORICAL", "CONFLICT"):
                    tid = op.target_ids[0]
                    old = resolved.get(tid) or targets[tid]
                    custom["fact_id"] = old.custom.get("fact_id", old.node_id)
                    node.tags = list(dict.fromkeys([*old.tags, *node.tags]))
                    if old.custom.get("quiet"):
                        custom["quiet"] = True
            else:
                self.part(raw, span)
                continue
            self.part(raw, span, node, disputed=op.update_type == "CONFLICT")
            self.shared["evidence"].append(dict(memory_id=node.node_id, source_id=raw.node_id, span=span))
        if self.selected and not self.parts:
            self.part(self.raws[0], self.selected)
        changes = {}
        order = {r.custom["source"]["message"]: i for i, r in enumerate(self.raws)}
        self.parts.sort(key=lambda p: (order[p["message"]], p["span"]))
        for part in self.parts:
            if "memory_id" in part:
                mid = part["memory_id"]
                changes[mid] = dict(memory_id=mid, fact_id=part.pop("fact_id"))
        for mid in self.procedure_ids:
            changes[mid] = dict(memory_id=mid, fact_id=mid)
        ambiguous = self.shared.pop("unlocated", False) or any(p["outcome"] == "ambiguous" for p in self.parts)
        result = dict(outcome="ambiguous" if ambiguous else "saved" if changes else "raw",
                      changes=list(changes.values()))
        if len(self.parts) > 1 or self.raws[0].custom["source"].get("kind") == "file":
            result["parts"] = self.parts
        if not ambiguous and not self.procedure_ids and self.parts and all(p.get("reused") for p in self.parts):
            result["reused"] = True
        self.shared["result"] = result
        return self.shared
