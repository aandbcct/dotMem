"""本人专题与可重建的 Obsidian 发布页。"""
import asyncio
import hashlib
import os
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlsplit

from fastapi import Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from typing import Annotated

from memhub.hub import visibility
from memhub.hub.config import runtime_status
from memhub.hub.files import file_detail
from memhub.isolation import build_filter
from memhub.storage import topics
from memhub.system2.system2_agent import topic_insights
from memhub.types import Layer

TopicId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,80}$")]


class TopicEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=200)
    revision: int = Field(ge=0)
    parent_id: TopicId | None = None
    position: int = 0
    query: str = ""
    tags: list[str] = []
    fact_ids: list[str] = []
    object_ids: list[str] = []


def _stamp(client):
    vector = client.factory.vector
    # 仅换边或补证时可以没有 Chroma 补丁，仍须重读完成计划。
    return [vector.generation, vector.scope_epoch((client.settings.default_app_id, "default", ""))]


def _rows(client):
    vector = client.factory.vector
    where = build_filter(app_ids=[client.settings.default_app_id], user_id="default", agent_ids=[""],
                         layers=[layer for layer in Layer if layer != Layer.L0_RAW], latest_only=True)
    nodes = vector.get_many(where, None)
    live = visibility.available(vector, nodes, "auto")
    rows = visibility.items(vector, list(live.values()), "auto", detail=True)
    return sorted(rows, key=lambda r: (r.get("memory_at") or r["gmt_created"], r["memory_id"]), reverse=True)


async def _detail(client, tree, key, rows, recall):
    from memhub.hub.server import HubRecallRequest

    topic = tree[key]
    matches = set()
    if topic["query"]:
        result = await recall(HubRecallRequest(query=topic["query"], purpose="auto",
                                               limit=50, raw_limit=0, procedure_limit=0))
        matches.update(row["memory_id"] for row in result["memories"]["normal"])
    selected = [r for r in rows if r["memory_id"] in matches or r["fact_id"] in topic["fact_ids"]
                or set(r["tags"]).intersection(topic["tags"]) or set(r["objects"]).intersection(topic["object_ids"])]
    children = [r for r in tree.values() if r["parent_id"] == key]
    return dict(topic, items=selected, children=children, insights=await topic_insights(client, selected))


def _text(value):
    # 资料正文不能插入 Obsidian 嵌入或外链。
    return re.sub(r"([\\`*_{}\[\]()<>|#!~$])", r"\\\1", " ".join(str(value).splitlines()))


def _slug(kind, key):
    safe = key if re.fullmatch(r"[a-z0-9_-]{1,100}", key) else hashlib.sha256(key.encode()).hexdigest()
    return kind + "-" + safe


def _link(kind, key, title):
    return f"[[{_slug(kind, key)}|{_text(title)}]]"


def _pages(client, details, base):
    pages = {}
    index = ["# 个人专题"]
    members = defaultdict(list)
    items = {}
    entities = defaultdict(list)
    files = defaultdict(list)
    for topic in details:
        key = topic["id"]
        title = topic["title"]
        link = _link("topic", key, title)
        if not topic["parent_id"]:
            index.append("- " + link)
        lines = ["# " + _text(title), "[[index|目录]]"]
        if topic["parent_id"]:
            lines.append(_link("topic", topic["parent_id"], "上级专题"))
        lines.extend("- " + _link("topic", t["id"], t["title"]) for t in topic["children"])
        versions = {r["memory_id"]: r["fact_id"] for r in topic["items"]}
        for opinion in topic["insights"]:
            lines.extend(["## 推断 · " + _text(opinion["content"]), "条件 · " + _text(opinion["conditions"])])
            for group, label in (("supports", "支持"), ("counterexamples", "反例")):
                lines.append(label + " · " + " ".join(
                    _link("fact", versions[mid], mid) for mid in opinion[group]))
            lines.append("待核 · " + _text(opinion["open_question"]))
        if not topic["insights"]:
            lines.append("仅列条目，暂无可用归纳。")
        lines.append("## 时间线")
        for row in topic["items"]:
            fid = row["fact_id"]
            items[row["memory_id"]] = row
            members[row["memory_id"]].append(link)
            date = datetime.fromtimestamp(row.get("memory_at") or row["gmt_created"], timezone.utc).date()
            lines.append(f"- {date} · {row['role']} · {row['mood']} · {row['state']} · "
                         + _link("fact", fid, row["content"]))
        pages[_slug("topic", key)] = (lines, list(versions))
    pages["index"] = (index, [t["id"] for t in details])
    vector = client.factory.vector
    edges = [edge for row in items.values() for edge in row["relations"]]
    _, names, _ = visibility.relations(vector, edges, scope=(client.settings.default_app_id, "default", ""))
    for mid, row in items.items():
        fid = row["fact_id"]
        lines = ["# " + _text(row["content"]), " · ".join(members[mid]),
                 f"{row['role']} · {row['mood']} · {row['state']}", " ".join(map(_text, row["tags"]))]
        deps = [mid, *row["source_ids"]]
        back = _link("fact", fid, row["content"])
        for edge in row["relations"]:
            for eid in visibility.endpoints(edge, "entity"):
                if eid in names:
                    lines.append(_text(edge["relation"]) + " · " + _link("object", eid, names[eid]["name"]))
                    entities[eid].append((mid, back))
                    deps.extend((edge["basis"], names[eid]["basis"]))
        lines.append(f"[所见版本与历史 {mid}]({base}/ui#memory={quote(mid)})")
        for sid in row["source_ids"]:
            lines.append(f"[原话 {sid}]({base}/ui#source={quote(sid)})")
        for ev in row.get("evidence", []):
            span = ev.get("span", "")
            if "file_version" in ev:
                version = ev["file_version"]
                files[version].append((mid, back))
                deps.append(version)
                lines.append(_link("file", version, "原件") + f" · 页 {ev.get('page', '—')} · {span}")
            else:
                lines.append(f"原话 {ev['source_id']} · {span}")
        # 同一事实的并存争议版本共用稳定页，逐版保留取证入口。
        body, dependencies = pages.setdefault(_slug("fact", fid), ([], []))
        body.extend(lines)
        dependencies.extend(deps)
    for eid, entries in entities.items():
        pages[_slug("object", eid)] = (["# " + _text(names[eid]["name"]),
                                        *dict.fromkeys(link for _, link in entries)],
                                       [names[eid]["basis"], *(mid for mid, _ in entries)])
    for version, entries in files.items():
        info = file_detail(client, version)
        pages[_slug("file", version)] = (["# " + _text(info["name"]),
                                          f"[固定原件 {version}]({base}/ui#file={quote(version)})",
                                          *[link for _, link in entries]], [version, *(mid for mid, _ in entries)])
    return pages


def _status(client):
    directory = os.getenv("MEMHUB_WIKI_DIR")
    if not directory:
        return dict(enabled=False, pending=False, errors=[])
    data = topics.manifest(client.factory.vector, directory)
    return dict(enabled=True, pending=bool(data["errors"]) or data["generation"] != _stamp(client),
                errors=data["errors"])


def _commit_pages(vector, directory, data, pages, generation, *, withdraw=None):
    """先撤下不再发布的页，再按摘要替换。手改和外来同名页永不接管。"""
    previous = data["pages"]
    data["errors"] = []
    vault = Path(directory)
    if not vault.is_absolute() or not vault.is_dir():
        data["errors"].append("生成目录离线或未指定绝对路径，未更新 " + ", ".join(previous))
    else:
        for name in withdraw if withdraw is not None else [*sorted(previous.keys() - pages.keys()), *pages]:
            path = vault / (name + ".md")
            old = previous.get(name)
            try:
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    raise FileExistsError("非普通文件")
                current = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
                if current and (not old or old["hash"] != current):
                    raise FileExistsError("外来页或已手改，未撤下或替换")
                if name not in pages:
                    path.unlink(missing_ok=True)
                    del previous[name]
                    continue
                lines, deps = pages[name]
                content = ("<!-- memhub:wiki -->\n" + "\n\n".join(lines) + "\n").encode()
                digest = hashlib.sha256(content).hexdigest()
                if current != digest:
                    with NamedTemporaryFile(dir=vault, delete=False) as stream:
                        tmp = Path(stream.name)
                        stream.write(content)
                    try:
                        if current:
                            if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != current:
                                raise FileExistsError("发布期间发生修改")
                            os.replace(tmp, path)
                        else:
                            # 首发不覆盖检查之后新建的同名笔记。
                            os.link(tmp, path)
                    finally:
                        tmp.unlink(missing_ok=True)
                previous[name] = dict(hash=digest, dependencies=deps)
            except OSError as exc:
                data["errors"].append(f"{path.name} 未更新或撤下 · {exc}")
    if withdraw is None and not data["errors"]:
        data["generation"] = generation
    topics.checkpoint(vector, directory, data)


async def publish_topics(app, root, recall):
    directory = os.getenv("MEMHUB_WIKI_DIR")
    if not directory:
        return
    client = app.state.client
    vector = client.factory.vector
    async with app.state.wiki_lock:
        generation = _stamp(client)
        data = topics.manifest(vector, directory)
        tree = topics.load(vector)
        rows = await asyncio.to_thread(_rows, client) if tree else []
        # 先按固定依据撤下停用、更正、归档涉及的旧页，后续召回或归纳失败也不保留旧结论。
        live = {r["memory_id"] for r in rows}
        live.update(sid for r in rows for sid in r["source_ids"])
        live.update(e["file_version"] for r in rows for e in r.get("evidence", []) if "file_version" in e)
        obsolete = [name for name, page in data["pages"].items()
                    if name != "index" and not live.issuperset(page["dependencies"])]
        if obsolete:
            await asyncio.to_thread(_commit_pages, vector, directory, data, {}, generation, withdraw=obsolete)
        base = os.getenv("MEMHUB_HUB_PUBLIC_URL") or (runtime_status(root) or {}).get(
            "base_url", "http://127.0.0.1:8765")
        address = urlsplit(base)
        if (address.scheme not in ("http", "https") or not address.hostname or address.username is not None
                or address.query or address.fragment):
            data["errors"] = [*data["errors"], "Hub 公开地址必须是无凭据的 HTTP(S) 地址"]
            topics.checkpoint(vector, directory, data)
            return
        details = [await _detail(client, tree, key, rows, recall) for key in tree]

        def publish():
            with vector._guard():
                if generation != _stamp(client):
                    return False
                pages = _pages(client, details, base.rstrip("/"))
                _commit_pages(vector, directory, data, pages, generation)
                return True

        if not await asyncio.to_thread(publish):
            app.state.queue.wake()


def install_topic_routes(app, root, verify, recall):
    app.state.wiki_lock = asyncio.Lock()
    auth = [Depends(verify)]

    @app.get("/v1/hub/topics", dependencies=auth)
    def listing():
        client = app.state.client
        return dict(items=list(topics.load(client.factory.vector).values()), publication=_status(client))

    @app.put("/v1/hub/topics/{key}", dependencies=auth)
    async def edit(key: TopicId, body: TopicEdit):
        fields = body.model_dump(exclude_unset=body.revision != 0)
        try:
            result = topics.save(app.state.client.factory.vector, key, fields)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if not result:
            raise HTTPException(409, "专题已变更，请重新加载")
        app.state.queue.wake()
        return result

    @app.get("/v1/hub/topics/{key}", dependencies=auth)
    async def detail(key: TopicId):
        client = app.state.client
        generation = _stamp(client)
        tree = topics.load(client.factory.vector)
        if key not in tree:
            raise HTTPException(404, "专题不存在")
        rows = await asyncio.to_thread(_rows, client)
        result = await _detail(client, tree, key, rows, recall)
        if generation != _stamp(client):
            raise HTTPException(409, "依据已变更，请重新加载")
        return dict(result, publication=_status(client))

    @app.post("/v1/hub/topics:publish", dependencies=auth)
    async def retry():
        await publish_topics(app, root, recall)
        return dict(publication=_status(app.state.client))
