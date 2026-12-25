"""个人原件、固定页和共用版本证据。只接收字节流，不解析调用方路径。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import BinaryIO

import pypdf
from fastapi import Depends, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pypdf.errors import PyPdfError

from memhub.agent.turn import SourceTurn
from memhub.hub import visibility
from memhub.hub.queue import evidence_fingerprint
from memhub.hub.redact import sanitize_text
from memhub.types import Layer, MemoryNode


def _parse(path, name):
    suffix = Path(name).suffix.lower()
    pages = {}
    parser = None
    state = "unsupported"
    try:
        with path.open("rb") as stream:
            magic = stream.read(5)
            stream.seek(0)
            if magic == b"%PDF-" or suffix == ".pdf":
                parser = "pypdf-" + pypdf.__version__
                pdf = pypdf.PdfReader(stream)
                for number, page in enumerate(pdf.pages, 1):
                    pages[number] = page.extract_text()
            elif suffix in (".txt", ".md", ".markdown", ".csv", ".log", ".json", ".jsonl"):
                parser = "utf8-lf-1"
                pages[0] = stream.read().decode("utf-8-sig")
    except (UnicodeDecodeError, PyPdfError, ValueError, KeyError, IndexError):
        state = "failed"
    for number, text in pages.items():
        if sanitize_text(text, redact=True) != text:
            raise HTTPException(422, "remove credentials before uploading")
        pages[number] = text.replace("\r\n", "\n").replace("\r", "\n")
    if state == "failed":
        pages.clear()
    elif any(text.strip() for text in pages.values()):
        state = "ready"
    return state, parser, pages


def _blob(root, digest):
    return Path(root) / "originals" / digest[:2] / digest


def _verified(root, digest):
    path = _blob(root, digest)
    try:
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise HTTPException(503, "original checksum mismatch")
    except FileNotFoundError as exc:
        raise HTTPException(503, "original missing") from exc
    return path


def _stage(root, stream):
    directory = Path(root) / "originals"
    directory.mkdir(exist_ok=True, parents=True)
    digest = hashlib.sha256()
    staged = tempfile.NamedTemporaryFile(dir=directory, delete=False)
    path = Path(staged.name)
    try:
        with staged as dest:
            while chunk := stream.read(1024 * 1024):
                dest.write(chunk)
                digest.update(chunk)
            dest.flush()
            os.fsync(dest.fileno())
            size = dest.tell()
        return path, digest.hexdigest(), size
    except BaseException:
        path.unlink(missing_ok=True)
        raise


async def submit_file(queue, root, stream: BinaryIO, *, request_id, name, media_type="application/octet-stream",
                      file_id=None, expected_version=None, tags="", topic="", origin=None, wait=True):
    """HTTP 与获准的离线导入共用。Git 提交与路径只能由导入工具作为出处传入。"""
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    if not name.strip() or not request_id.strip() or bool(file_id) != bool(expected_version):
        raise HTTPException(422, "invalid file identifiers")
    if any(sanitize_text(v, redact=True) != v for v in (name, tags, topic, media_type)):
        raise HTTPException(422, "remove credentials before uploading")
    path, digest, size = await asyncio.to_thread(_stage, root, stream)
    try:
        # 浏览器上传没有本机路径，按发布页自身的标记排除回流。
        with path.open("rb") as staged:
            if staged.readline(64).strip() == b"<!-- memhub:wiki -->":
                raise HTTPException(422, "generated Wiki pages cannot be imported")
        payload = dict(mode="store_file", raw_only=False, request_id=request_id, name=name,
                       media_type=media_type, file_id=file_id, expected_version=expected_version,
                       sha256=digest, size=size, tags=tags, topic=topic, origin=origin)
        fingerprint = evidence_fingerprint(payload)
        known = queue.lookup(request_id, fingerprint)
        if known and known["status"] == "done":
            return known
        # 入队前先拒绝含凭据的原件；解析出的文字仅随在途任务保留，完成后队列自动缩为请求号。
        state, parser, pages = await asyncio.to_thread(_parse, path, name)
        payload.update(parse_state=state, parser=parser, pages=pages)
        blob = _blob(root, digest)
        blob.parent.mkdir(exist_ok=True)
        if not blob.exists():
            os.replace(path, blob)
        else:
            await asyncio.to_thread(_verified, root, digest)
        job = queue.submit(payload, fingerprint=fingerprint)
    finally:
        path.unlink(missing_ok=True)
    return await queue.wait(request_id) if wait else job


def _register(vector, root, payload):
    version = str(uuid.uuid5(uuid.NAMESPACE_URL, "file:" + payload["request_id"]))
    _verified(root, payload["sha256"])
    # 版本号由原请求号确定，登记后丢失回执也能重放。
    with vector._guard():
        db = vector._journal
        saved = db.execute("SELECT metadata FROM file_versions WHERE version=?", (version,)).fetchone()
        if saved:
            return {"outcome": "saved", "changes": [], "file": json.loads(saved[0])}
    metadata = {k: payload[k] for k in ("name", "media_type", "sha256", "size", "tags", "topic", "origin",
                                        "parse_state", "parser")}
    metadata.update(file_version=version, file_id=payload["file_id"] or version)
    with vector._guard(), db:
        if payload["file_id"]:
            head = db.execute("SELECT version FROM file_versions WHERE file_id=? ORDER BY rowid DESC LIMIT 1",
                              (payload["file_id"],)).fetchone()
            if not head or head[0] != payload["expected_version"]:
                return {"outcome": "conflict", "changes": []}
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS file_pages USING "
                   "fts5(version UNINDEXED, page UNINDEXED, body, tokenize='trigram')")
        db.execute("INSERT INTO file_versions VALUES(?,?,?)",
                   (version, metadata["file_id"], json.dumps(metadata, ensure_ascii=False)))
        db.executemany("INSERT INTO file_pages(version,page,body) VALUES(?,?,?)",
                       ((version, int(number), body) for number, body in payload["pages"].items()))
    return {"outcome": "saved", "changes": [], "file": metadata}


def _metadata(db, version):
    row = db.execute("SELECT metadata FROM file_versions WHERE version=?", (version,)).fetchone()
    if not row:
        raise HTTPException(404, "本机 Hub 没有此版本的原件，请到保存原件的 Hub 查看")
    return json.loads(row[0])


def _claims(vector, version, purpose, page=None, span=None):
    # 单独点名只解锁完全相同的证据区间；普通检索不借邻项扩大权限。
    with vector._guard():
        claims = list(vector._journal.execute(
            "SELECT source_id,memory_id,start,stop,supports FROM source_claims "
            "WHERE source_id >= ? AND source_id < ?", (f"file:{version}:", f"file:{version};")))
        nodes = vector.get_by_ids(list({c[1] for c in claims}))
        normal = visibility.available(vector, nodes.values(), "auto")
        selected = visibility.available(vector, nodes.values(), purpose)
    blocked, visible = [], []
    for sid, mid, start, stop, supports in claims:
        number = int(sid.rsplit(":", 1)[1])
        edge = (number, start, stop, mid)
        if mid in normal or (mid in selected and (purpose == "history" or
                             (page == number and span == [start, stop]) or page == -1)):
            if supports:
                visible.append(edge)
        else:
            blocked.append(edge)
    return visible, blocked


def file_detail(client, version, purpose="auto"):
    vector = client.factory.vector
    with vector._guard():
        info = _metadata(vector._journal, version)
        visible, blocked = _claims(vector, version, purpose, -1)
    return dict(info, memory_ids=sorted({mid for *_, mid in visible}), downloadable=not blocked)


def _pages(db, version, page=None):
    pages = dict(db.execute("SELECT page,body FROM file_pages WHERE version=? "
                            "AND (? IS NULL OR page=?) ORDER BY rowid", (version, page, page)))
    if page is not None and not pages:
        raise HTTPException(422, "unknown file page")
    return pages


def _read(client, version, purpose, page=None, span=None, query=""):
    vector = client.factory.vector
    with vector._guard():
        _metadata(vector._journal, version)
        pages = _pages(vector._journal, version, page)
        visible, blocked = _claims(vector, version, purpose, page or 0, span)
    if span and page is None and 0 not in pages:
        raise HTTPException(422, "PDF span requires a page")
    rows = []
    for number, text in pages.items():
        left, right = span or (0, len(text))
        if span and not 0 <= left < right <= len(text):
            raise HTTPException(422, "invalid file span")
        cuts = sorted((a, b) if a >= 0 else (0, len(text))
                      for p, a, b, _ in blocked if p in (-1, number))
        for begin, stop in cuts + [(right, right)]:
            end = min(begin, right)
            if left < end and query.lower() in text[left:end].lower():
                ids = sorted({mid for p, a, b, mid in visible if p == number and a >= 0 and a < end and b > left})
                row = dict(content=text[left:end], span=[left, end], memory_ids=ids)
                if number:
                    row["page"] = number
                else:
                    row["line"] = text.count("\n", 0, left) + 1
                rows.append(row)
            left = max(left, stop)
    return rows


def _write_selection(client, payload):
    version = payload["file_version"]
    page, span = payload.get("page"), payload.get("span")
    full = payload["mode"] == "attach" and page is None and not span
    info = file_detail(client, version)
    if full:
        if not info["downloadable"]:
            raise HTTPException(404, "unavailable file")
        rows = []
    else:
        if info["parse_state"] != "ready":
            raise HTTPException(422, "no text layer")
        rows = _read(client, version, "auto", page, span)
        if not rows or (span and rows[0]["span"] != span):
            raise HTTPException(404, "unavailable file passage")
        if payload["mode"] == "attach" and not span and not info["downloadable"]:
            raise HTTPException(404, "unavailable page")
    if "excerpt" in payload and (not span or payload["excerpt"] != rows[0]["content"]):
        raise HTTPException(422, "excerpt does not match")
    return rows


def validate_file_write(client, payload):
    _write_selection(client, payload)


def _attach(client, payload, scope):
    vector = client.factory.vector
    mid = payload["target"]
    version = payload["file_version"]
    page = payload.get("page", 0 if payload.get("span") else -1)
    edge = dict(source_id=f"file:{version}:{page}", span=payload.get("span") or [-1, -1], memory_id=mid)
    key = "attach:" + evidence_fingerprint(edge | {"mode": "attach"})
    with vector._guard():
        saved = vector.completed_request(key)
        if saved:
            return dict(saved["result"], reused=True)
        node = vector.get(mid)
        if (not node or node.layer == Layer.L0_RAW or (node.app_id, node.user_id, node.agent_id) != scope
                or mid not in visibility.available(vector, [node], "explicit")):
            return {"outcome": "conflict", "changes": []}
        result = dict(outcome="saved", changes=[dict(memory_id=mid, fact_id=visibility.fact_id(node))])
        shared = dict(mode="attach", request_id=payload["request_id"], target=mid, result=result, evidence=[edge])
        if not vector.apply_version_plan(nodes=[], expected={mid: node.revision}, archives=[], scope=scope,
                                         request_key=key, shared=shared):
            return {"outcome": "conflict", "changes": []}
        return result


async def _extract(client, payload, scope, rows):
    vector = client.factory.vector
    version = payload["file_version"]
    writer = client.writer.inner if client.mode == "dual" else client.writer
    changes, parts = {}, []
    ambiguous = False
    for row in rows:
        page = row.get("page", 0)
        sid = f"file:{version}:{page}"
        key = f"{sid}:{row['span'][0]}:{row['span'][1]}"
        saved = vector.completed_request(key)
        if saved:
            result = saved["result"]
        else:
            # 用固定页作临时提炼输入，不生成第二份可召回的原话。模型只看准许区间。
            with vector._guard():
                text = _pages(vector._journal, version, page)[page]
            raw = MemoryNode(node_id=sid, content=text, layer=Layer.L0_RAW, app_id=scope[0],
                             user_id=scope[1], session_id=f"file:{version}",
                             custom={"source": {"message": sid, "kind": "file", "role": "unknown"}})
            turn = SourceTurn(vector, [raw], dict(mode="remember", request_id=payload["request_id"]),
                              key, row["span"])
            # 不能通过同页其他位置的已有主张把受限内容带进模型上下文。
            turn.claims[sid] = [c for c in turn.claims[sid]
                                if row["span"][0] <= c["span"][0] < c["span"][1] <= row["span"][1]]
            ids, _, _ = await writer.agent.run_system1(
                content=row["content"], raw_node=raw, source_node_ids=[sid],
                request_id=payload["request_id"], turn=turn)
            if ids and client.mode == "dual":
                client.factory.cache.enqueue_s2_task(app_id=scope[0], user_id=scope[1], agent_id=scope[2])
            result = turn.shared["result"]
        ambiguous |= result["outcome"] == "ambiguous"
        for item in result["changes"]:
            changes[item["memory_id"]] = item
        for original in result.get("parts", []):
            part = dict(original)
            part.pop("message")
            if page:
                part["page"] = page
            if saved:
                part["reused"] = True
            parts.append(part)
    result = dict(outcome="ambiguous" if ambiguous else "saved" if changes else "raw",
                  changes=list(changes.values()), parts=parts)
    if parts and all(part.get("reused") for part in parts):
        result["reused"] = True
    return result


async def process_file(client, root, payload):
    if payload["mode"] == "store_file":
        return await asyncio.to_thread(_register, client.factory.vector, root, payload)
    scope = (client.settings.default_app_id, "default", "")
    async with client._user_write_lock(*scope[:2]):
        try:
            rows = _write_selection(client, payload)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            return {"outcome": "conflict", "changes": []}
        if payload["mode"] == "attach":
            return _attach(client, payload, scope)
        return await _extract(client, payload, scope, rows)


def _slice(rows, limit, cursor):
    if cursor > len(rows):
        raise HTTPException(422, "invalid cursor")
    more = len(rows) > cursor + limit
    return dict(items=rows[cursor:cursor+limit], truncated=more, next_cursor=str(cursor+limit) if more else None)


def _search(client, query, purpose, limit, cursor):
    vector = client.factory.vector
    rows = []
    if purpose == "explicit":
        purpose = "auto"
    with vector._guard():
        db = vector._journal
        where = "" if purpose == "history" else "WHERE rowid IN (SELECT max(rowid) FROM file_versions GROUP BY file_id)"
        versions = db.execute(f"SELECT version,metadata FROM file_versions {where} ORDER BY rowid DESC").fetchall()
        hits = None
        if versions and len(query) >= 3:
            phrase = '"' + query.replace('"', '""') + '"'
            hits = {v for (v,) in db.execute("SELECT version FROM file_pages WHERE body MATCH ?", (phrase,))}
        for version, metadata in versions:
            info = json.loads(metadata)
            found = any(query.lower() in info[k].lower() for k in ("name", "tags", "topic"))
            if not found and hits is not None and version not in hits:
                continue
            if not found:
                passages = _read(client, version, purpose, query=query)
                if not passages:
                    continue
                match = passages[0]
                start = match["content"].lower().index(query.lower())
                left, right = max(0, start-70), min(len(match["content"]), start+len(query)+70)
                match.pop("memory_ids")
                if "line" in match:
                    match["line"] += match["content"].count("\n", 0, left)
                match.update(content=match["content"][left:right],
                             span=[match["span"][0]+left, match["span"][0]+right])
            item = file_detail(client, version, purpose)
            if not found:
                item["match"] = match
            rows.append(item)
            if len(rows) > cursor + limit:
                break
    return _slice(rows, limit, cursor)


def install_file_routes(app, root, verify):
    auth = [Depends(verify)]

    @app.post("/v1/hub/files", dependencies=auth)
    async def upload(file: UploadFile, request_id: str = Form(...), file_id: str | None = Form(None),
                     expected_version: str | None = Form(None), tags: str = Form(""), topic: str = Form(""),
                     wait: bool = Form(True)):
        return await submit_file(app.state.queue, root, file.file, request_id=request_id, name=file.filename or "",
                                 media_type=file.content_type or "application/octet-stream", file_id=file_id,
                                 expected_version=expected_version, tags=tags, topic=topic, wait=wait)

    @app.get("/v1/hub/files", dependencies=auth)
    def search(query: str = "", purpose: visibility.Purpose = "auto", limit: int = Query(20, ge=1, le=100),
               cursor: int = Query(0, ge=0)):
        return _search(app.state.client, query, purpose, limit, cursor)

    @app.get("/v1/hub/files/{version}", dependencies=auth)
    def detail(version: str, purpose: visibility.Purpose = "auto"):
        return file_detail(app.state.client, version, purpose)

    @app.get("/v1/hub/files/{version}/content", dependencies=auth)
    def content(version: str, purpose: visibility.Purpose = "auto"):
        info = file_detail(app.state.client, version, purpose)
        if not info["downloadable"]:
            raise HTTPException(404, "unavailable file")
        return FileResponse(_verified(root, info["sha256"]), media_type="application/octet-stream",
                            filename=info["name"], headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/v1/hub/files/{version}/passages", dependencies=auth)
    def passages(version: str, purpose: visibility.Purpose = "auto", page: int | None = Query(None, ge=1),
                 start: int | None = None, end: int | None = None, query: str = "",
                 limit: int = Query(20, ge=1, le=100), cursor: int = Query(0, ge=0)):
        if (start is None) != (end is None):
            raise HTTPException(422, "start and end required together")
        span = [start, end] if start is not None else None
        rows = _read(app.state.client, version, purpose, page, span, query)
        if not rows and not query:
            raise HTTPException(404, "unavailable file passage")
        return dict(file_version=version, **_slice(rows, limit, cursor))
