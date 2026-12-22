"""离线演练。inventory/snapshot 的标准输出重定向到源目录外，人工核对后传给 import/restore。"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
from collections import Counter
from contextlib import closing
from pathlib import Path

from memhub.client import MemoryClient
from memhub.hub.config import hub_settings
from memhub.hub.files import _verified, submit_file
from memhub.hub.server import create_hub_app
from memhub.hub.visibility import fact_id, use
from memhub.types import Layer


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _digest(value):
    return _hash(json.dumps(value, ensure_ascii=False, sort_keys=True).encode())


def _files(root):
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError(f"不可复制链接 {path}")
        if path.is_file():
            with path.open("rb") as stream:
                result[path.relative_to(root).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
    return result


def _git(repo, *args):
    return subprocess.run(["git", "--no-replace-objects", "--literal-pathspecs", "-C", str(repo), *args],
                          check=True, stdout=subprocess.PIPE, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"}).stdout


def _blobs(repo, commit, paths):
    if not paths or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise ValueError("须逐项给出允许路径和完整提交号")
    if _git(repo, "cat-file", "-t", commit) != b"commit\n":
        raise ValueError("不是提交")
    for name in sorted(set(paths)):
        row = _git(repo, "ls-tree", "-z", commit, "--", name)
        meta, _, filename = row.removesuffix(b"\0").partition(b"\t")
        if filename != name.encode() or not meta.startswith((b"100644 blob ", b"100755 blob ")):
            raise ValueError(f"未找到获准的普通文件 {name}")
        blob = meta.split()[2].decode()
        data = _git(repo, "cat-file", "blob", blob)
        yield dict(commit=commit, path=name, blob=blob, sha256=_hash(data)), data


def inventory(root=None, *, repo=None, commit=None, paths=()):
    manifest = {"kind": "empty"}
    if root is not None:
        root = root.resolve(strict=True)
        files = _files(root)
        kind = "unknown" if {"instance-id", "store", "hub.db", "shared-memory.json"} & {
            p.name for p in root.iterdir()} else "files"
        if {"instance-id", "hub.db", "store/versions.db", "store/chroma/chroma.sqlite3"} <= files.keys():
            instance = (root / "instance-id").read_text().strip()
            if not instance:
                kind = "unknown"
            elif "shared-memory.json" not in files:
                kind = "upstream"
            elif json.loads((root / "shared-memory.json").read_bytes()) == {
                    "format": 1, "instance_id": instance}:
                kind = "shared"
        manifest.update(kind=kind, root=str(root), files=files)
    if repo is not None:
        repo = repo.resolve(strict=True)
        manifest["git"] = dict(repo=str(repo), commit=commit,
                               entries=[entry for entry, _ in _blobs(repo, commit, paths)])
    elif paths or commit:
        raise ValueError("缺少仓库")
    return manifest


def snapshot(root, dest):
    manifest = inventory(root)
    if (manifest["kind"] != "shared" or dest.resolve().is_relative_to(root.resolve())
            or {"runtime.json", "hub.json"} & manifest["files"].keys()):
        raise ValueError("需要独立的停写档案快照目录")
    shutil.copytree(root, dest)
    copied = inventory(dest)
    if copied["files"] != manifest["files"] or _files(root) != manifest["files"]:
        raise ValueError("复制期间源目录变化")
    return copied


def _upgrade(vector):
    # 只为双向能核对的一对一链延续身份。上游没有句内定位时整条受限，不伪造逐字证据。
    nodes = {n.node_id: n for n in vector.get_many({}, limit=None)}
    patches, claims, versions, review = {}, [], [], {}
    for mid, node in nodes.items():
        custom = node.custom or {}
        patches[mid] = {key: bool(custom.get(key)) for key in ("quiet", "outdated", "archived")}
        if node.layer == Layer.L0_RAW:
            patches[mid]["has_claims"] = False
            continue
        if node.layer != Layer.L1_FACT:
            continue
        head = node
        seen = set()
        while head.supersedes:
            previous = nodes.get(head.supersedes[0])
            if (len(head.supersedes) != 1 or not previous or previous.superseded_by != [head.node_id]
                    or previous.layer != node.layer or previous.node_id in seen
                    or (previous.app_id, previous.user_id, previous.agent_id) !=
                    (node.app_id, node.user_id, node.agent_id)):
                review.setdefault(mid, []).append("ambiguous_predecessor")
                break
            seen.add(head.node_id)
            head = previous
        if len(node.superseded_by) > 1:
            review.setdefault(mid, []).append("multiple_successors")
        versions.append((mid, head.node_id))
        patches[mid]["custom"] = json.dumps(dict(custom, fact_id=head.node_id), ensure_ascii=False)
        review.setdefault(mid, []).append("no_exact_span")
        sources = set(custom.get("raw_source_ids", custom.get("source_ids", [])))
        if custom.get("source_node_id"):
            sources.add(custom["source_node_id"])
        for sid in sorted(sources):
            if sid in nodes and nodes[sid].layer == Layer.L0_RAW:
                claims.append((mid, sid, 0, len(nodes[sid].content), 0))
    for _, sid, *_ in claims:
        patches[sid]["has_claims"] = True
    ids = list(patches)
    for i in range(0, len(ids), 500):
        vector.update_payload_many({mid: patches[mid] for mid in ids[i:i + 500]})
    with vector._journal as db:
        db.executemany("INSERT INTO fact_versions VALUES(?,?)", versions)
        db.executemany("INSERT OR IGNORE INTO source_claims VALUES(?,?,?,?,?)", claims)
    return review


def _finished(job):
    if job["status"] != "done":
        raise ValueError(f"作业未成功 {job['request_id']}: {job['error']}")
    return job["result"]


async def _import_git(root, queue, git):
    mapping = []
    paths = [item["path"] for item in git["entries"]]
    for entry, data in _blobs(Path(git["repo"]), git["commit"], paths):
        if entry not in git["entries"]:
            raise ValueError("Git 清单不匹配")
        key = "git-" + _digest(entry)
        name = entry["path"].rsplit("/", 1)[-1]
        origin = dict(entry)
        spans = []
        if Path(name).suffix.lower() in (".md", ".markdown"):
            text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
            title = re.search(r"(?m)^#\s+(.+)$", text)
            origin["title"] = title[1] if title else name
            for part in re.finditer(r"(?m)^(?![ \t]*$).+(?:\n(?![ \t]*$).+)*", text):
                left, right = part.span()
                spans.append(dict(span=[left, right], lines=[1 + text.count("\n", 0, pos) for pos in (left, right)]))
            origin["sections"] = spans
        job = await submit_file(queue, root, io.BytesIO(data), request_id=key, name=name, origin=origin)
        info = _finished(job)["file"]
        mapping.append(dict(path=entry["path"], file_version=info["file_version"], parse_state=info["parse_state"]))
        for section in spans:
            rid = key + "-" + str(section["span"][0])
            queue.submit(dict(mode="extract_file", request_id=rid, raw_only=False,
                              file_version=info["file_version"], span=section["span"]))
            result = _finished(await queue.wait(rid))
            mapping.append(dict(path=entry["path"], **section, outcome=result["outcome"], changes=result["changes"],
                                parts=result.get("parts", [])))
    return mapping


def _audit(vector, root):
    nodes = vector.get_many({}, limit=None)
    db = vector._journal
    files = {}
    for version, metadata in db.execute("SELECT version,metadata FROM file_versions"):
        info = json.loads(metadata)
        _verified(root, info["sha256"])
        files[version] = info["sha256"]
    for mid, sid, *_ in db.execute("SELECT * FROM source_claims WHERE source_id GLOB 'file:*'"):
        if sid.split(":")[1] not in files:
            raise ValueError(f"证据缺原件 {mid}")
    for name, table in (("store/history.db", "history"), ("cursors.db", "cursors")):
        if (root / name).exists():
            with closing(sqlite3.connect(root / name)) as side:
                files[name] = _digest(side.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall())
    rows = {n.node_id: dict(fact_id=fact_id(n), layer=n.layer.value, use=use(n), latest=n.is_latest,
                            successors=n.superseded_by, digest=_digest([n.content, n.to_metadata()])) for n in nodes}
    indices = {table: _digest(db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall())
               for table in ("fact_versions", "source_claims", "entities", "entity_terms", "relations",
                             "topics", "file_versions", "requests", "plans")}
    with closing(sqlite3.connect(root / "hub.db")) as queue:
        receipts = {rid: [status, _digest(fields)] for rid, status, *fields in
                    queue.execute("SELECT request_id,status,result,fingerprint,raw_only,payload FROM hub_writes")}
    return dict(layers=dict(Counter(n.layer.value for n in nodes)), nodes=rows,
                files=files, indices=indices, receipts=receipts)


def _new_client(root):
    settings = hub_settings(root)
    settings.hub_capture_dsh = False
    settings.persist_history = (root / "store/history.db").exists() or settings.persist_history
    # 纯恢复无需模型。只有显式配置回环端点时才允许实际推理。
    for field in ("llm_base_url", "embed_base_url", "jev_endpoint"):
        url = getattr(settings, field)
        if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]+(?:/.*)?", url):
            setattr(settings, field, "http://127.0.0.1:0")
    settings.llm_api_key = settings.embed_api_key = settings.jev_api_key = "offline"
    return MemoryClient(settings=settings)


async def rehearse(manifest, dest, *, restore=False, client_factory=_new_client):
    kind = manifest["kind"]
    if kind not in ("shared", "upstream", "empty") or (restore and (kind != "shared" or "git" in manifest)):
        raise ValueError("不支持的来源格式")
    if dest.exists() or os.getenv("MEMHUB_WIKI_DIR"):
        raise ValueError("须使用全新目录并关闭发布")
    if kind != "empty":
        root = Path(manifest["root"])
        original = inventory(root)
        if dest.resolve().is_relative_to(root.resolve()) or original["files"] != manifest["files"]:
            raise ValueError("目录重叠或源摘要变化")
        if original["kind"] != kind or {"runtime.json", "hub.json"} & manifest["files"].keys():
            raise ValueError("实例格式、运行或同步状态异常")
    elif "git" not in manifest:
        raise ValueError("没有获准材料")
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "hub"
        if kind == "empty":
            stage.mkdir()
            (stage / "instance-id").write_text(str(uuid.uuid4()))
        else:
            shutil.copytree(root, stage)
            if _files(stage) != manifest["files"]:
                raise ValueError("冷副本不完整")
            (stage / "shared-memory.json").unlink(missing_ok=True)
            # 在副本核对上游真实表结构，避免把名称相同的空文件初始化为一份新档案。
            with closing(sqlite3.connect(stage / "store/versions.db")) as journal:
                journal.execute("SELECT id,scope,epoch,payload,done FROM plans LIMIT 0")
                if kind == "upstream" and journal.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='fact_versions'").fetchone():
                    raise ValueError("已扩展的版本日志缺少格式标记")
            with closing(sqlite3.connect(stage / "hub.db")) as jobs:
                jobs.execute("SELECT request_id,status,payload FROM hub_writes LIMIT 0")
        instance = (stage / "instance-id").read_text().strip()
        client = client_factory(stage)
        try:
            vector = client.factory.vector
            review = _upgrade(vector) if kind == "upstream" else {}
            before = {n.node_id: _hash(n.content.encode()) for n in vector.get_many({}, limit=None)}
            app = create_hub_app(hub_dir=stage, client=client, digest_min_hours=0, queue_retry_seconds=0)
            async with app.state.running_core(app):
                queue = app.state.queue
                pending = [r[0] for r in queue._conn.execute(
                    "SELECT request_id FROM hub_writes WHERE status IN ('pending','running')")]
                for rid in pending:
                    _finished(await queue.wait(rid))
                imported = await _import_git(stage, queue, manifest["git"]) if "git" in manifest else []
            audit = _audit(vector, stage)
            after = {n.node_id: _hash(n.content.encode()) for n in vector.get_many({}, limit=None)}
            if not before.items() <= after.items():
                raise ValueError("原有版本缺失或正文变化")
            if any(row[0] in ("running", "pending") for row in audit["receipts"].values()):
                raise ValueError("仍有未完成回执")
            report = dict(manifest=_digest(manifest), review=review, replayed=pending, imported=imported, audit=audit)
        finally:
            await client.aclose()
        # 保留核对基准，不复制第二份正文。失败的暂存目录不会成为可启动实例。
        from memhub.storage.vector_store import ChromaVectorStore
        with closing(ChromaVectorStore(str(stage / "store"))) as reopened:
            if _audit(reopened, stage) != audit:
                raise ValueError("重启后核对失败")
        (stage / "rehearsal.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        (stage / "shared-memory.json").write_text(json.dumps(dict(format=1, instance_id=instance)))
        stage.rename(dest)
        return report


def verify(manifest, dest):
    from memhub.storage.vector_store import ChromaVectorStore

    report = json.loads((dest / "rehearsal.json").read_bytes())
    if inventory(dest)["kind"] != "shared" or report["manifest"] != _digest(manifest):
        raise ValueError("档案与导入清单不符")
    # 即便核验也只在临时副本打开存储，避免原目录自动恢复。
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = shutil.copytree(dest, Path(tmp) / "hub")
        (stage / "shared-memory.json").unlink()
        with closing(ChromaVectorStore(str(stage / "store"))) as vector:
            if _audit(vector, stage) != report["audit"]:
                raise ValueError("节点、依据、索引或回执不一致")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    inv = commands.add_parser("inventory")
    inv.add_argument("--root", type=Path)
    inv.add_argument("--repo", type=Path)
    inv.add_argument("--commit")
    inv.add_argument("--path", dest="paths", action="append", default=[])
    for action in ("snapshot", "import", "verify", "restore"):
        sub = commands.add_parser(action)
        sub.add_argument("--dest", type=Path, required=True)
        sub.add_argument({"snapshot": "--root", "restore": "--snapshot"}.get(action, "--manifest"),
                         type=Path, required=True)
    args = parser.parse_args()
    if args.action == "inventory":
        result = inventory(args.root, repo=args.repo, commit=args.commit, paths=args.paths)
    elif args.action == "snapshot":
        result = snapshot(args.root, args.dest)
    else:
        manifest = json.loads((args.snapshot if args.action == "restore" else args.manifest).read_bytes())
        result = verify(manifest, args.dest) if args.action == "verify" else asyncio.run(
            rehearse(manifest, args.dest, restore=args.action == "restore"))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
