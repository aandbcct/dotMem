# -*- coding: utf-8 -*-
"""个人档案服务。支持多端直连和基础记忆同步，整库恢复使用冷副本。"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sqlite3
import time
import uuid
from collections import Counter, deque
from contextlib import ExitStack, asynccontextmanager, closing
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, Literal

import portalocker
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from memhub import __version__
from memhub.client import MemoryClient, _format_dialogue, _opening_hub_store, _prepare_write_text
from memhub.coding.preproc import has_any_tool_message
from memhub.coding.types import PROCEDURE_KIND
from memhub.config import Settings
from memhub.errors import IdempotencyConflictError
from memhub.hub.browse import (
    browse_rows,
    canonical_workspace,
    git_remote_slug,
    is_excluded_workspace,
    matching_workspace_nodes,
    node_matches_workspace,
    source_boundaries,
    workspace_sessions,
)
from memhub.hub.capture import DshCapture
from memhub.hub.config import (
    SyncConfig,
    load_sync_config,
    format_time,
    hub_root,
    hub_settings,
    load_or_create_runtime_token,
    publish_runtime,
    unpublish_runtime,
)
from memhub.hub.queue import HubWriteQueue, evidence_fingerprint
from memhub.hub.intake import HubContext, HubWriteRequest, is_shared, locate_unattributed, prepare_write
from memhub.hub.sync import HubSyncer, SyncBackend, project_received
from memhub.hub.redact import sanitize_text
from memhub.hub import lookup, visibility
from memhub.retrieval.hybrid_engine import hub_query
from memhub.isolation import build_filter
from memhub.locking import exclusive_file
from memhub.retrieval.reader import Reader
from memhub.retrieval.telemetry import (
    RecallBucket,
    RecallTiming,
    capture_recall_timing,
    record_cache_rebuild,
)
from memhub.sdk_models import MemoryItem, SearchMemories
from memhub.types import Layer, MemoryNode, MemoryStatus

HUB_USER_ID = "default"
# Project view keeps L1 rules from being crowded out by cross-cutting profiles.
_PROJECT_CONVENTION_LIMIT = 12
_PROJECT_PROFILE_QUOTA = 4
_HUB_READ_LAYERS = (Layer.L1_FACT, Layer.L2_PROFILE, Layer.L3_DERIVED)


# A coding question rarely shares wording with the fact that answers it, so the
# fused scores of real matches sit well below the SDK default.
HUB_RECALL_MIN_SCORE = 0.2
# Profile items (who the user is, how they want the work done) are recalled as
# their own group and for every project.
HUB_RECALL_PROFILE_LIMIT = 3
# One-off intentions without a future valid_until older than this are dropped
# from Hub prompt recall so transient plans ("attach tmux") stop crowding out
# durable facts/rules weeks later.
HUB_STALE_INTENTION_SECONDS = 86400


def _is_stale_intention(item: MemoryItem, now: float) -> bool:
    if item.category != "intention":
        return False
    if item.valid_until is not None and item.valid_until > now:
        return False
    ts = item.memory_at or item.gmt_created
    return ts is not None and (now - ts) > HUB_STALE_INTENTION_SECONDS


def _drop_stale_intentions(items: list[MemoryItem], now: float) -> list[MemoryItem]:
    return [item for item in items if not _is_stale_intention(item, now)]


class HubRecallRequest(BaseModel):
    purpose: visibility.Purpose = "auto"
    context: HubContext | None = None
    query: str
    limit: int = 10
    raw_limit: int = 5
    # MemHub serves coding CLIs: engineering experience is recalled by default.
    procedure_limit: int = 3
    # The project the prompt comes from; evidence is limited to its sessions.
    workspace: str | None = None
    include_stale_intentions: bool = False


class HubLogExport(BaseModel):
    after: dict[str, int] = {}
    limit: int = 200


class HubLogImport(BaseModel):
    entries: list[dict]


class HubMemoryEdit(BaseModel):
    content: str


UI_PAGE = Path(__file__).with_name("ui.html")


def _instance_id(root: Path, client: MemoryClient | None) -> str:
    """独占锁内识别新目录、上游实例和已标记档案。"""
    path = root / "instance-id"
    marker = root / "shared-memory.json"
    expected = os.environ.get("MEMHUB_HUB_INSTANCE_ID")
    if expected is not None and (not expected or expected.strip() != expected):
        raise RuntimeError("invalid Hub instance id")
    value = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    if path.exists() and (not value or (expected and expected != value)):
        raise RuntimeError("Hub instance mismatch")
    if marker.exists():
        info = json.loads(marker.read_text(encoding="utf-8"))
        if not value or info != {"format": 1, "instance_id": value}:
            raise RuntimeError("shared memory format or instance mismatch")
        return value

    if value:
        # 上游没有格式标记。只读核对队列、版本日志和记忆集合，不能把残缺副本初始化为空库。
        try:
            with closing(sqlite3.connect((root / "hub.db").as_uri() + "?mode=ro", uri=True)) as jobs:
                jobs.execute("SELECT request_id,status,payload FROM hub_writes LIMIT 0")
            store = root / "store"
            with closing(sqlite3.connect((store / "versions.db").as_uri() + "?mode=ro", uri=True)) as log:
                log.execute("SELECT id,scope,epoch,payload,done FROM plans LIMIT 0")
                if log.execute("SELECT 1 FROM sqlite_master WHERE name='fact_versions'").fetchone():
                    raise RuntimeError("shared memory marker missing; inventory before import")
                if not log.execute("SELECT value FROM meta WHERE key='origin'").fetchone():
                    raise RuntimeError("missing store identity; inventory before import")
            chroma = store / "chroma/chroma.sqlite3"
            with closing(sqlite3.connect(chroma.as_uri() + "?mode=ro", uri=True)) as db:
                if not db.execute("SELECT id FROM collections WHERE name='memories'").fetchone():
                    raise RuntimeError("missing memory collection; inventory before import")
        except sqlite3.Error as exc:
            raise RuntimeError("unrecognized Hub data directory; inventory before import") from exc
    else:
        # 调用方已打开的独立存储可以和输入文件共存；服务自己打开时仍拒绝未知库。
        opened = Path(client.settings.storage_dir).resolve() if client is not None else None
        allowed = {"hub.lock", "logs", "config.yaml", "cursors.db", "locks", "pending",
                   "hook-recall", "project-views", "hub.json", DIGEST_AT_NAME}
        for entry in root.iterdir():
            if entry.name in allowed or entry == opened:
                continue
            if opened and entry.is_file() and entry.suffix == ".jsonl":
                continue
            raise RuntimeError("unrecognized Hub data directory; inventory before import")
        value = expected or str(uuid.uuid4())
        path.write_text(value + "\n", encoding="utf-8")
    tmp = marker.with_suffix(".tmp")
    tmp.write_text(json.dumps({"format": 1, "instance_id": value}), encoding="utf-8")
    os.replace(tmp, marker)
    return value


DIGEST_AT_NAME = "digest-at"


def read_last_digest_at(root: Path) -> float | None:
    """Unix time of the last successful automatic digest, or None if none yet."""
    path = root / DIGEST_AT_NAME
    if not path.is_file():
        return None
    return float(path.read_text(encoding="utf-8").strip())


def write_last_digest_at(root: Path, when: float) -> None:
    (root / DIGEST_AT_NAME).write_text(f"{when:.3f}\n", encoding="utf-8")


def last_digest_due(root: Path, *, min_hours: float, now: float | None = None) -> bool:
    """True when no successful auto-digest is on record, or the interval has elapsed.

    ``min_hours <= 0`` turns automatic digest off. A missing stamp is due: the
    first drain after evidence exists consolidates once, then the clock starts.
    """
    if min_hours <= 0:
        return False
    last = read_last_digest_at(root)
    if last is None:
        return True
    current = time.time() if now is None else now
    return current - last >= min_hours * 3600.0


def _is_active_head(node: MemoryNode, now: int) -> bool:
    if not node.is_latest or visibility.use(node) != "normal":
        return False
    if node.valid_until is not None and node.valid_until < now:
        return False
    if node.valid_from is not None and node.valid_from > now:
        return False
    return True


def project_sessions_and_view(
    client: MemoryClient, workspace: str
) -> tuple[list[str], dict[str, Any] | None]:
    """Session ids of ``workspace``, plus a query-independent live project view.

    Built directly from current (``is_latest``) store versions so updates, negations,
    and deletions take effect immediately without waiting for an offline digest.
    """
    vector = client.factory.vector
    scope = {
        "app_ids": [client.settings.default_app_id],
        "user_id": HUB_USER_ID,
        "agent_ids": [""],
        "statuses": [MemoryStatus.ACTIVE],
    }
    # Session boundaries need L0 metadata only; pulling every dialogue text into
    # Python here was the dominant cost of rebuilding the project view after a write.
    raw_nodes = vector.get_metadata_nodes(
        build_filter(**scope, layers=[Layer.L0_RAW])
    )
    proc_nodes = vector.get_many(build_filter(**scope, kinds=[PROCEDURE_KIND]), None)
    boundaries = source_boundaries([*raw_nodes, *proc_nodes])
    sessions = workspace_sessions([*raw_nodes, *proc_nodes], workspace)
    session_set = set(sessions)
    now = int(time.time())

    live_procs = [
        n
        for n in matching_workspace_nodes(
            proc_nodes, workspace, session_ids=session_set, boundaries=boundaries
        )
        if _is_active_head(n, now)
    ]
    live_procs = list(visibility.available(vector, live_procs, "auto").values())
    live_procs.sort(
        key=lambda n: (n.memory_at or n.gmt_created or 0, n.node_id), reverse=True
    )

    conventions: list[MemoryNode] = []
    if sessions:
        project_facts = vector.get_many(
            build_filter(
                **scope,
                layers=[Layer.L1_FACT, Layer.L2_PROFILE],
                session_ids=sessions,
                latest_only=True,
                exclude_kinds=[PROCEDURE_KIND],
            ),
            None,
        )
        conventions = [
            n
            for n in project_facts
            if _is_active_head(n, now)
            and n.kind != "intention"
            and n.owner not in ("agent", "assistant")
            and node_matches_workspace(
                n, workspace, session_ids=session_set, boundaries=boundaries
            )
        ]
        conventions = _select_project_conventions(visibility.available(vector, conventions, "auto").values())

    if not conventions and not live_procs:
        return sessions, None
    view = {
        "workspace": canonical_workspace(workspace),
        "conventions": [Reader.memory_node_to_item(n).to_dict() for n in conventions],
        "procedures": [Reader.memory_node_to_item(n).to_dict() for n in live_procs[:20]],
    }
    return sessions, view


def _select_project_conventions(nodes: list[MemoryNode]) -> list[MemoryNode]:
    """Newest user rules first, with a separate profile quota.

    A current ``ADD_NEGATE`` head is the live conclusion (``negation=True``) and
    stays. Profiles cannot fill the directory and drop an explicit L1 rule.
    """

    def recency(node: MemoryNode) -> tuple[int, str]:
        return (node.memory_at or node.gmt_created or 0, node.node_id)

    facts = sorted(
        (n for n in nodes if n.layer != Layer.L2_PROFILE), key=recency, reverse=True
    )
    profiles = sorted(
        (n for n in nodes if n.layer == Layer.L2_PROFILE), key=recency, reverse=True
    )
    profile_take = min(len(profiles), _PROJECT_PROFILE_QUOTA)
    fact_take = min(len(facts), _PROJECT_CONVENTION_LIMIT - profile_take)
    return facts[:fact_take] + profiles[:profile_take]


def _source_ids_for_claim(node: MemoryNode) -> set[str]:
    custom = node.custom or {}
    ids = custom.get("raw_source_ids", custom.get("source_ids")) or []
    return {str(s) for s in [custom.get("source_node_id"), *ids] if s}


def _retired_index(
    nodes: list[MemoryNode], raw_ids: set[str] | None = None
) -> dict[str, dict[str, str]]:
    """按旧原话来源索引失效及停用措辞，供服务内部定位，不随召回下发。"""
    retired: dict[str, dict[str, str]] = {}
    for node in nodes:
        if node.is_latest and visibility.use(node) == "normal":
            continue
        refs = _source_ids_for_claim(node)
        if raw_ids is not None:
            refs &= raw_ids
        for rid in refs:
            retired.setdefault(rid, {})[node.node_id] = node.content
    return retired


def retired_claims_by_source(
    nodes: list[MemoryNode], raw_ids: set[str] | None = None
) -> dict[str, list[str]]:
    index = _retired_index([node for node in nodes if node.content.strip()], raw_ids)
    return {rid: list(claims.values()) for rid, claims in index.items()}


class _RetiredClaimsIndex:
    """Reverse provenance for superseded and archived claims in the Hub scope."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._snapshot: tuple[int, dict[str, dict[str, str]]] | None = None

    def get(self, client: MemoryClient, raws) -> dict[str, dict[str, str]]:
        # 新原话有证据区间，旧原话沿用反向来源索引。
        raw_ids = {n.node_id for n in raws if n.layer == Layer.L0_RAW and not (n.custom or {}).get("source")}
        if not raw_ids:
            return {}
        vector = client.factory.vector
        with self._lock:
            generation = vector.generation
            if self._snapshot is None or self._snapshot[0] != generation:
                where = build_filter(
                    app_ids=[client.settings.default_app_id],
                    user_id=HUB_USER_ID,
                    agent_ids=[""],
                    statuses=[MemoryStatus.ACTIVE],
                    layers=[Layer.L1_FACT, Layer.L2_PROFILE],
                )
                where["$or"] = [{"is_latest": False}, {"quiet": True}, {"outdated": True}, {"archived": True}]
                nodes = vector.get_metadata_nodes(where)
                record_cache_rebuild(after_write=self._snapshot is not None)
                self._snapshot = generation, _retired_index(nodes)
            _, by_source = self._snapshot
            # 旧库没有句内位置。仅在实际命中该来源时按需补齐失效措辞，不读向量。
            selected = {rid: by_source[rid] for rid in raw_ids if rid in by_source}
            missing = {mid for claims in selected.values() for mid, text in claims.items() if not text}
            if missing:
                for node in vector.get_many({"node_id": {"$in": list(missing)}}, limit=None):
                    for rid in _source_ids_for_claim(node):
                        if rid in by_source and node.node_id in by_source[rid]:
                            by_source[rid][node.node_id] = node.content
            return selected


def _hub_readable(node: MemoryNode, app_id: str) -> bool:
    """Same scope as the short-prefix scan: this hub, non-raw, personal agent."""
    return (
        node.layer in _HUB_READ_LAYERS
        and node.app_id == app_id
        and node.user_id == HUB_USER_ID
        and node.agent_id == ""
        and node.status == MemoryStatus.ACTIVE
    )


def project_sessions(client: MemoryClient, workspace: str) -> list[str]:
    """Session ids of the dialogues written from ``workspace``, read from the store."""
    sessions, _ = project_sessions_and_view(client, workspace)
    return sessions


class ProjectViewCache:
    """``project_sessions_and_view`` per workspace, reused until the store changes.

    Every recall of a coding host asks for it, and building it reads every raw
    dialogue and procedure of the store: the cost grows with the store. The key is
    the store's write generation, so any write (local, replicated, from another
    process) rebuilds it. ``max_age`` bounds the inputs the generation does not
    see: validity windows passing with the clock, and a checkout's git layout.
    """

    def __init__(self, *, max_age: float = 300.0, max_entries: int = 64) -> None:
        self.max_age = max_age
        self.max_entries = max_entries
        self._entries: dict[str, tuple[int, float, tuple[list[str], dict | None]]] = {}

    def get(
        self, client: MemoryClient, workspace: str
    ) -> tuple[list[str], dict[str, Any] | None]:
        workspace = canonical_workspace(workspace)
        generation = client.factory.vector.generation
        hit = self._entries.get(workspace)
        now = time.monotonic()
        if hit is not None and hit[0] == generation and now - hit[1] < self.max_age:
            return hit[2]
        value = project_sessions_and_view(client, workspace)
        record_cache_rebuild(after_write=hit is not None and hit[0] != generation)
        if len(self._entries) >= self.max_entries:
            self._entries.pop(min(self._entries, key=lambda k: self._entries[k][1]))
        self._entries[workspace] = (generation, now, value)
        return value


@dataclass(frozen=True)
class _RecallSample:
    at: int
    finished: float
    seconds: float
    bucket: RecallBucket
    embedding_seconds: float


class _RecallHistory:
    """Bounded in-process history; the status check does not issue a recall."""

    WINDOW_SECONDS = 15 * 60

    def __init__(self) -> None:
        self._samples: deque[_RecallSample] = deque(maxlen=60)

    def record(self, seconds: float, timing: RecallTiming) -> None:
        self._samples.append(
            _RecallSample(
                at=int(time.time()),
                finished=time.monotonic(),
                seconds=round(seconds, 3),
                bucket=timing.bucket,
                embedding_seconds=round(timing.embedding_seconds, 3),
            )
        )

    def status(self) -> dict[str, Any] | None:
        if not self._samples:
            return None
        last = self._samples[-1]
        cutoff = time.monotonic() - self.WINDOW_SECONDS
        samples: dict[str, list[float]] = {
            key: [] for key in ("warm", "after_write", "cold", "embedding")
        }
        for sample in self._samples:
            if sample.finished >= cutoff:
                samples[sample.bucket].append(sample.seconds)
                samples["embedding"].append(sample.embedding_seconds)
        return {
            "at": last.at,
            "seconds": last.seconds,
            "window_seconds": self.WINDOW_SECONDS,
            "sample_seconds": samples,
        }


def create_hub_app(
    *,
    api_key: str | None = None,
    hub_dir: str | Path | None = None,
    client: MemoryClient | None = None,
    settings: Settings | None = None,
    published_base_url: str = "http://127.0.0.1:8765",
    queue_retry_seconds: float = 30.0,
    digest_min_hours: float = 24.0,
    sync: SyncConfig | None = None,
    sync_backend: SyncBackend | None = None,
    sync_interval_seconds: float = 300.0,
    sync_pull_seconds: float = 60.0,
) -> FastAPI:
    """Create the personal Hub Core; one process owns one local store.

    ``api_key`` (else the persisted runtime token, created on first start) is
    written to the token file inside the lifespan, after the exclusive lock, so a
    second ``memhub serve`` cannot replace the running Core's token on its way out.

    In ``dual`` mode, once the write queue drains, the Core calls ``digest()``
    when pending System 2 evidence exists and the last successful auto-digest
    was at least ``digest_min_hours`` ago. ``digest_min_hours <= 0`` turns that
    off. The stamp is ``digest-at`` in the Hub root; a failed run does not write it.
    """
    root = hub_root(hub_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        with ExitStack() as stack:
            try:
                stack.enter_context(exclusive_file(root / "hub.lock", wait=False))
            except portalocker.exceptions.AlreadyLocked as exc:
                raise RuntimeError(f"another MemHub Core already owns {root}") from exc
            # 在此校验目录格式，持锁后才可初始化身份。
            cfg = sync if sync is not None else load_sync_config(root)
            if client is None:
                config = settings or hub_settings(root)
                if Path(config.storage_dir).resolve() != root / "store":
                    raise RuntimeError("Hub store must be inside the locked directory")
            app.state.instance_id = _instance_id(root, client)
            resolved_key = load_or_create_runtime_token(root, token=api_key)
            app.state.api_key = resolved_key
            publish_runtime(
                base_url=published_base_url,
                instance_id=app.state.instance_id,
                pid=os.getpid(),
                hub_dir=root,
            )
            stack.callback(unpublish_runtime, app.state.instance_id, os.getpid(), root)
            core_client = client
            if core_client is None:
                token = _opening_hub_store.set(root / "store")
                try:
                    core_client = MemoryClient(settings=config)
                finally:
                    _opening_hub_store.reset(token)
            async with running_core(app, core_client, cfg):
                yield

    @asynccontextmanager
    async def running_core(app: FastAPI, core_client: MemoryClient = client, cfg: SyncConfig | None = None):
        syncer: HubSyncer | None = None
        queue: HubWriteQueue | None = None
        capture: DshCapture | None = None
        app.state.recall_history = _RecallHistory()
        try:
            app.state.client = core_client
            app.state.project_views = ProjectViewCache()
            app.state.retired_claims = _RetiredClaimsIndex()

            async def configure_sync(cfg: SyncConfig | None, backend=None) -> None:
                """(Re)start replication for ``cfg``; None stops it."""
                nonlocal syncer
                if syncer is not None:
                    await syncer.close()
                syncer = None
                if cfg is not None and cfg.kind:
                    syncer = HubSyncer(
                        core_client,
                        cfg,
                        hub_dir=root,
                        backend=backend,
                        interval_seconds=sync_interval_seconds,
                        pull_seconds=sync_pull_seconds,
                    )
                app.state.syncer = syncer

            await configure_sync(cfg, sync_backend)
            app.state.configure_sync = configure_sync

            async def process(payload: dict[str, Any]) -> dict[str, Any]:
                result = await process_write_job(payload)
                if syncer is not None:
                    syncer.kick()
                return result

            async def process_write_job(payload: dict[str, Any]) -> dict[str, Any]:
                if payload.get("mode") in ("store_file", "extract_file", "attach"):
                    return await process_file(core_client, root, payload)
                if payload.get("mode"):
                    from memhub.writer.shared import process_write
                    if payload["mode"] == "auto" and not (payload.get("source") or payload.get("raw_ids")):
                        locate_unattributed(payload)
                    return await process_write(core_client, payload)
                if payload.get("legacy_raw"):
                    raw = await asyncio.to_thread(core_client.factory.vector.get, payload["legacy_raw"])
                    if not visibility.visible(raw, "auto"):
                        return {"skipped": "archived"}
                    if not payload.get("messages"):
                        payload["content"] = "" if payload.get("turns") else raw.content
                        payload["messages"] = [
                            {"role": role, "content": raw.content[start:end]}
                            for role, start, end in payload.get("turns", [])
                        ] or None
                kwargs = {
                    "content": payload["content"],
                    "messages": payload["messages"],
                    "user_id": HUB_USER_ID,
                    "agent_id": "",
                    "session_id": payload["session_id"],
                    "memory_at": payload.get("memory_at"),
                    "request_id": payload["request_id"],
                    "assistant_models": payload.get("assistant_models"),
                }
                # Rows queued before boundaries existed carry none.
                workspace_id = payload.get("workspace_id")
                workspace_remote = payload.get("workspace_remote")
                tool_signals = payload.get("tool_signals")
                if payload["raw_only"]:
                    result = await core_client.add_raw(
                        **kwargs,
                        workspace_id=workspace_id,
                        workspace_remote=workspace_remote,
                        tool_signals=tool_signals,
                    )
                else:
                    result = await core_client.add(
                        **kwargs,
                        workspace_id=workspace_id,
                        branch=payload.get("branch"),
                        workspace_remote=workspace_remote,
                        tool_signals=tool_signals,
                    )
                response = result.to_dict()
                if payload["raw_only"] and response.get("memory_id"):
                    # 旧 SDK 用单个 L0 存格式化对话。保留实际位置，不按正文中可能出现的角色前缀拆句。
                    refs = {k: v for k, v in payload.items() if k not in ("content", "messages")}
                    refs["legacy_raw"] = response["memory_id"]
                    if has_any_tool_message(payload["messages"] or []):
                        # 工程方法需要原工具轨迹，L0 只保留用户可见对话，无法反推工具参数。
                        refs.update(content="", messages=payload["messages"])
                    elif payload["messages"]:
                        _, turns, _ = _prepare_write_text("", payload["messages"], settings=core_client.settings)
                        refs["turns"] = []
                        offset = 0
                        for turn in turns:
                            end = offset + len(_format_dialogue([turn]))
                            start = end - len(turn.content)
                            refs["turns"].append([turn.role, start, end])
                            offset = end + 1
                    response["_payload_refs"] = refs
                return response

            async def digest() -> None:
                # The queue just drained. The day interval and the pending list
                # decide whether this spends a model call.
                if not last_digest_due(root, min_hours=digest_min_hours):
                    return
                if syncer is not None and not syncer.digests_here():
                    return
                if not core_client.factory.cache.list_pending_s2_scopes():
                    return
                result = await core_client.digest()
                if result.processed > 0:
                    write_last_digest_at(root, time.time())
                    if syncer is not None:
                        syncer.kick()

            auto_digest = core_client.settings.mode == "dual" and digest_min_hours > 0

            async def on_idle() -> None:
                try:
                    if auto_digest:
                        await digest()
                finally:
                    # 原归纳失败也不能阻止撤下已失效的专题。
                    await publish_topics(app, root, recall_payload)

            queue = HubWriteQueue(
                root / "hub.db",
                process,
                retry_base_seconds=queue_retry_seconds,
                on_idle=on_idle if auto_digest or os.getenv("MEMHUB_WIKI_DIR") else None,
                idle_seconds=0,
                job_timeout_seconds=core_client.settings.write_job_timeout_seconds,
            )
            app.state.queue = queue
            queue.start()
            if syncer is not None:
                syncer.start()
            if core_client.settings.hub_capture_dsh:
                async def submit_capture(**payload: Any) -> dict[str, Any]:
                    return await submit_write(HubWriteRequest(**payload))

                capture = DshCapture(
                    root, submit_capture, excluded_projects=core_client.settings.memhub_excluded_projects,
                )
            app.state.dsh_capture = capture
            yield
        finally:
            if capture is not None:
                await capture.close()
            if queue is not None:
                await queue.close()
            if syncer is not None:
                await syncer.close()
            if client is None:
                await core_client.aclose()

    app = FastAPI(
        title="memhub MemHub Core",
        version=__version__,
        lifespan=lifespan,
    )
    # 冷副本演练沿用同一队列，不发布运行地址。
    app.state.running_core = running_core
    app.state.api_key = api_key or ""

    def verify(
        authorization: str | None = Header(default=None),
    ) -> None:
        expected = app.state.api_key
        if not expected:
            raise HTTPException(status_code=503, detail="Hub Core is starting")
        prefix = "Bearer "
        if not authorization or not authorization.startswith(prefix):
            raise HTTPException(status_code=401, detail="missing Hub bearer token")
        supplied = authorization[len(prefix) :].strip()
        if not secrets.compare_digest(supplied, expected):
            raise HTTPException(status_code=403, detail="invalid Hub bearer token")

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, exc: RequestValidationError):
        # 默认校验错误会带回未净化的整段输入。
        return JSONResponse(status_code=422, content={"detail": [
            {"loc": error["loc"], "type": error["type"]} for error in exc.errors()
        ]})

    @app.exception_handler(IdempotencyConflictError)
    async def idempotency_conflict(_request, exc: IdempotencyConflictError):
        return JSONResponse(
            status_code=409,
            content={"success": False, "error": str(exc)},
        )

    @app.get("/health")
    async def health():
        return {"status": "SERVING"}

    @app.get("/v1/hub/identity", dependencies=[Depends(verify)])
    async def identity():
        resolved = settings or (client.settings if client else hub_settings(root))
        return {
            "instance_id": app.state.instance_id,
            "sdk_version": __version__,
            "capabilities": ["shared_memory"],
            "scope": {
                "app_id": resolved.default_app_id,
                "user_id": HUB_USER_ID,
                "agent_id": "",
            },
        }

    from memhub.hub.files import install_file_routes, process_file, validate_file_write
    from memhub.hub.wiki import install_topic_routes, publish_topics

    install_file_routes(app, root, verify)

    @app.post("/v1/hub/writes", dependencies=[Depends(verify)])
    async def submit_write(body: HubWriteRequest):
        if not body.file_version and not body.content.strip() and not body.messages:
            raise HTTPException(
                status_code=400,
                detail="content and messages cannot both be empty",
            )
        original = body.model_dump(mode="json", exclude={"wait"}, exclude_unset=True, by_alias=True)
        fingerprint = evidence_fingerprint(original)
        queue = app.state.queue
        client = app.state.client
        known = queue.lookup(body.request_id, fingerprint)
        if known is not None:
            # 同号查回优先，不能按新排除配置或当前版本改判旧请求。
            payload = {"request_id": body.request_id, "raw_only": body.raw_only}
        elif body.file_version:
            payload = {k: v for k, v in original.items() if v is not None}
            await asyncio.to_thread(validate_file_write, client, payload)
            # 引句只用于核对原件，回执与队列仅需定位。
            payload.pop("excerpt", None)
            payload["raw_only"] = False
        else:
            excluded = await asyncio.to_thread(
                is_excluded_workspace, body.workspace_id, client.settings.memhub_excluded_projects
            )
            payload = None if excluded else await asyncio.to_thread(prepare_write, original)
            if payload is None:
                outcome = ({"outcome": "skipped", "changes": []} if is_shared(original)
                           else {"skipped": "excluded" if excluded else "private"})
                return queue.skip(body.request_id, fingerprint, outcome, raw_only=body.raw_only)
            if body.workspace_id:
                payload["workspace_remote"] = await asyncio.to_thread(git_remote_slug, body.workspace_id)
                payload["workspace_id"] = await asyncio.to_thread(canonical_workspace, body.workspace_id) or None
            if body.source:
                from memhub.writer.shared import source_conflict
                scope = (client.settings.default_app_id, HUB_USER_ID, "")
                if await asyncio.to_thread(source_conflict, client.factory.vector, scope, payload):
                    raise HTTPException(409, "source already used with different evidence")
        job = queue.submit(payload, fingerprint=fingerprint)
        if body.wait:
            job = await queue.wait(body.request_id)
        return await public_receipt(job)

    async def public_receipt(job):
        result = job["result"]
        if result and result.get("current"):
            current = result.pop("current")
            client = app.state.client
            node = await asyncio.to_thread(client.factory.vector.get, current["memory_id"])
            if (node and _hub_readable(node, client.settings.default_app_id)
                    and await asyncio.to_thread(visibility.available, client.factory.vector, [node], "auto")):
                result["current"] = {"memory_id": node.node_id, "content": node.content[:240],
                                     "use": visibility.use(node)}
        return job

    @app.get("/v1/hub/writes/{request_id}", dependencies=[Depends(verify)])
    async def write_status(request_id: str):
        try:
            job = app.state.queue.get(request_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Hub write not found") from exc
        return await public_receipt(job)

    @app.post("/v1/hub/extract", dependencies=[Depends(verify)])
    async def extract_raw():
        """Queue extraction for evidence stored with ``raw_only``."""
        return {"queued": app.state.queue.extract_raw()}

    @app.post("/v1/hub/retry", dependencies=[Depends(verify)])
    async def retry_failed():
        return {"queued": app.state.queue.retry_failed()}

    def health_warnings() -> list[str]:
        warnings: list[str] = []
        failed, last_error = app.state.queue.failure_summary()
        if failed > 0:
            err = last_error or "unknown error"
            warnings.append(
                f"⚠️ MemHub 后台有 {failed} 条记忆写入失败（最近原因：{err[:160]}）。"
                "请在回复开头提醒用户运行 `memhub doctor` 排查或运行 `memhub retry` 重试。"
            )
        if app.state.syncer is not None:
            sync_err = app.state.syncer.status().get("last_error")
            if sync_err:
                warnings.append(
                    f"⚠️ MemHub 跨设备同步异常（{str(sync_err)[:160]}）。"
                    "请提醒用户运行 `memhub doctor` 检查同步状态。"
                )
        return warnings

    @app.get("/v1/hub/conversations/{source_id}", dependencies=[Depends(verify)])
    async def get_conversation(source_id: str, context_turns: int = 1, purpose: visibility.Purpose = "auto",
                               start: int | None = None, end: int | None = None):
        """Progressive disclosure: fetch an L0_RAW dialogue by full ID or short prefix
        (such as the 8-char ``(来源: L0 37c85fe9)`` tag), plus surrounding turns in
        the same session."""
        needle = source_id.strip()
        if (start is None) != (end is None):
            raise HTTPException(422, "source span requires both start and end")
        if not needle:
            raise HTTPException(status_code=400, detail="source_id cannot be empty")
        core_client: MemoryClient = app.state.client
        vector = core_client.factory.vector

        # A full id is one record read. A short prefix is matched against the L0
        # ids alone; only the matching records are then read.
        anchor = await asyncio.to_thread(vector.get, needle)
        if anchor is not None and (
            anchor.layer != Layer.L0_RAW
            or anchor.app_id != core_client.settings.default_app_id
            or anchor.user_id != HUB_USER_ID or anchor.agent_id != ""
        ):
            anchor = None
        if anchor is None:
            ids = await asyncio.to_thread(
                vector.get_ids,
                build_filter(
                    app_ids=[core_client.settings.default_app_id],
                    user_id=HUB_USER_ID,
                    agent_ids=[""],
                    statuses=[MemoryStatus.ACTIVE],
                    layers=[Layer.L0_RAW],
                ),
            )
            hits = [i for i in ids if len(needle) >= 6 and i.startswith(needle)]
            matches = list(
                (await asyncio.to_thread(vector.get_by_ids, hits)).values()
            )
            if not matches:
                raise HTTPException(
                    status_code=404, detail=f"L0 conversation {needle!r} not found"
                )
            if len(matches) != 1:
                raise HTTPException(409, "ambiguous source prefix")
            anchor = matches[0]

        span = max(0, min(context_turns, 20))
        if span > 0 and anchor.session_id:
            peers = await asyncio.to_thread(
                vector.get_many,
                build_filter(
                    app_ids=[core_client.settings.default_app_id],
                    user_id=HUB_USER_ID,
                    agent_ids=[""],
                    statuses=[MemoryStatus.ACTIVE],
                    layers=[Layer.L0_RAW],
                    session_ids=[anchor.session_id],
                ),
                None,
            )
            peers = [p for p in peers if visibility.visible(p, "auto") or p.node_id == anchor.node_id]
            selected = sorted(
                peers,
                key=lambda n: (n.memory_at or n.gmt_created or 0, n.node_id),
            )
            idx = next(
                (i for i, n in enumerate(selected) if n.node_id == anchor.node_id),
                0,
            )
            selected = selected[max(0, idx - span) : idx + span + 1]
        else:
            selected = [anchor]

        def rows() -> list[dict[str, Any]]:
            # canonical_workspace walks the filesystem; one walk per workspace.
            canon: dict[str, str] = {}
            out = []
            retired = app.state.retired_claims.get(core_client, selected)
            for n in selected:
                is_anchor = n.node_id == anchor.node_id
                mode = purpose if is_anchor else "auto"
                raw_ws = str((n.custom or {}).get("workspace_id") or "")
                if raw_ws not in canon:
                    canon[raw_ws] = canonical_workspace(raw_ws)
                for row in visibility.fragments(vector, n, mode, start if is_anchor else None,
                                                end if is_anchor else None, retired=retired.get(n.node_id)):
                    out.append(dict(row, is_anchor=is_anchor, workspace_id=canon[raw_ws]))
            return out

        conversations = await asyncio.to_thread(rows)
        if not any(row["is_anchor"] for row in conversations):
            raise HTTPException(404, "source not found")
        return {
            "source_id": anchor.node_id if needle == anchor.node_id else anchor.node_id[:8],
            "memory_id": anchor.node_id,
            "session_id": anchor.session_id,
            "conversations": conversations,
        }

    @app.post("/v1/hub/recall", dependencies=[Depends(verify)])
    async def recall(body: HubRecallRequest):
        body.query = sanitize_text(body.query, redact=True)
        if not body.query.strip() and max(body.limit, body.procedure_limit, body.raw_limit) > 0:
            raise HTTPException(422, "empty query")
        if await asyncio.to_thread(
            is_excluded_workspace, body.workspace, app.state.client.settings.memhub_excluded_projects,
        ):
            return {"skipped": "excluded", "memories": SearchMemories().to_dict(), "conversations": []}
        if max(body.limit, body.procedure_limit, body.raw_limit) <= 0:
            return await recall_payload(body)
        started = time.perf_counter()
        token = hub_query.set({})
        try:
            with capture_recall_timing() as timing:
                out = await recall_payload(body)
        finally:
            hub_query.reset(token)
        app.state.recall_history.record(time.perf_counter() - started, timing)
        return out

    async def recall_payload(body: HubRecallRequest) -> dict[str, Any]:
        core_client: MemoryClient = app.state.client
        if app.state.syncer is not None:
            app.state.syncer.pull_if_stale()
        memories = SearchMemories()
        conversations = SearchMemories()
        sessions: list[str] = []
        project_view: dict[str, Any] | None = None
        if body.workspace:
            sessions, project_view = await asyncio.to_thread(
                app.state.project_views.get, core_client, body.workspace
            )
        scope = sessions or None
        if body.limit > 0 or body.procedure_limit > 0:
            now = time.time()
            search_limit = (
                min(max(body.limit * 2, body.limit + 4), 50)
                if (body.limit > 0 and not body.include_stale_intentions)
                else body.limit
            )
            memories = (
                await core_client.search(
                    query=body.query,
                    user_id=HUB_USER_ID,
                    agent_ids=[""],
                    limit=search_limit,
                    as_of=int(now),
                    procedure_limit=body.procedure_limit,
                    procedure_min_score=HUB_RECALL_MIN_SCORE,
                    profile_limit=0 if scope else HUB_RECALL_PROFILE_LIMIT,
                    min_score=HUB_RECALL_MIN_SCORE,
                    profile_min_score=HUB_RECALL_MIN_SCORE,
                    session_ids=scope,
                )
            ).memories
            if not body.include_stale_intentions:
                memories.normal = lookup.fresh(core_client.factory.vector, memories.normal, now, _is_stale_intention)
                memories.proactive = _drop_stale_intentions(memories.proactive, now)
            if scope:
                # The profile holds for every project. Another project's fact comes
                # in only when it matches better than anything of this project: the
                # prompt is then about that project. The query vector is cached by
                # the embed service, so this second pass costs no embedding call.
                wider = (
                    await core_client.search(
                        query=body.query,
                        user_id=HUB_USER_ID,
                        agent_ids=[""],
                        limit=search_limit,
                        as_of=int(now),
                        procedure_limit=0,
                        profile_limit=HUB_RECALL_PROFILE_LIMIT,
                        min_score=HUB_RECALL_MIN_SCORE,
                        profile_min_score=HUB_RECALL_MIN_SCORE,
                    )
                ).memories
                memories.profile = wider.profile
                wider_normal = (
                    wider.normal
                    if body.include_stale_intentions
                    else lookup.fresh(core_client.factory.vector, wider.normal, now, _is_stale_intention)
                )
                best = max((item.score for item in memories.normal), default=0.0)
                seen = {item.memory_id for item in memories.normal}
                memories.normal = sorted(
                    memories.normal
                    + [
                        item
                        for item in wider_normal
                        if item.memory_id not in seen and item.score > best
                    ],
                    key=lambda item: item.score,
                    reverse=True,
                )
        if body.raw_limit > 0:
            conversations = (
                await core_client.search_conversation(
                    query=body.query,
                    user_id=HUB_USER_ID,
                    agent_ids=[""],
                    limit=body.raw_limit,
                    session_ids=scope,
                )
            ).memories
        out = await asyncio.to_thread(
            lookup.result, core_client, body, memories.to_dict(), conversations.normal,
            scope, app.state.retired_claims,
        )
        out.update({
            "inject_policy": {
                "max_chars": core_client.settings.hub_inject_max_chars,
                "max_lines": core_client.settings.hub_inject_max_lines,
                "procedure_full_score": core_client.settings.hub_procedure_full_score,
                "inline_project_view": core_client.settings.hub_inline_project_view,
            },
        })
        if project_view is not None:
            out["project_view"] = project_view
        warnings = health_warnings()
        if warnings:
            out["warnings"] = warnings
        return out

    install_topic_routes(app, root, verify, recall_payload)

    @app.get("/ui", response_class=HTMLResponse)
    async def ui():
        """The memory browser; it calls the API below with the token from its URL."""
        return UI_PAGE.read_text(encoding="utf-8")

    @app.get("/v1/hub/memories", dependencies=[Depends(verify)])
    async def list_memories(purpose: Literal["auto", "history"] = "auto"):
        """默认仅列出当前可用条目，本人明确查看历史时返回完整版本列表。"""
        core_client: MemoryClient = app.state.client
        nodes = await asyncio.to_thread(
            core_client.factory.vector.get_many,
            build_filter(
                app_ids=[core_client.settings.default_app_id],
                user_id=HUB_USER_ID,
                agent_ids=[""],
                statuses=[MemoryStatus.ACTIVE],
            ),
            None,
        )
        def rows():
            if purpose == "history":
                return browse_rows(nodes)
            retired = app.state.retired_claims.get(core_client, nodes)
            result = []
            for n in visibility.available(core_client.factory.vector, nodes, "auto").values():
                if n.layer == Layer.L0_RAW:
                    fragments = visibility.fragments(
                        core_client.factory.vector, n, "auto", retired=retired.get(n.node_id)
                    )
                    if not fragments:
                        continue
                    n.content = " … ".join(row["content"] for row in fragments)
                result.append(n)
            return browse_rows(result)

        return {"memories": await asyncio.to_thread(rows)}

    @app.get("/v1/hub/memories/{memory_id}", dependencies=[Depends(verify)])
    async def get_memory(memory_id: str, view: Literal["exact", "current", "history"] = "exact",
                         purpose: visibility.Purpose = "auto", limit: int = Query(20, ge=1),
                         cursor: str | None = None):
        """Fetch one memory by full ID or unique >=8-char prefix (progressive disclosure)."""
        needle = memory_id.strip()
        if not needle:
            raise HTTPException(status_code=400, detail="memory_id cannot be empty")
        core_client: MemoryClient = app.state.client
        vector = core_client.factory.vector

        app_id = core_client.settings.default_app_id
        node = await asyncio.to_thread(vector.get, needle)
        if node is not None and not _hub_readable(node, app_id):
            node = None
        if node is None:
            ids = await asyncio.to_thread(
                vector.get_ids,
                build_filter(
                    app_ids=[core_client.settings.default_app_id],
                    user_id=HUB_USER_ID,
                    agent_ids=[""],
                    statuses=[MemoryStatus.ACTIVE],
                    layers=[Layer.L1_FACT, Layer.L2_PROFILE, Layer.L3_DERIVED],
                ),
            )
            hits = [i for i in ids if len(needle) >= 8 and i.startswith(needle)]
            if len(hits) > 1:
                raise HTTPException(
                    status_code=409,
                    detail=f"memory id prefix {needle!r} matches {len(hits)} items; pass more characters",
                )
            if not hits:
                raise HTTPException(
                    status_code=404, detail=f"memory {needle!r} not found"
                )
            node = await asyncio.to_thread(vector.get, hits[0])
            if node is None or not _hub_readable(node, app_id):
                raise HTTPException(
                    status_code=404, detail=f"memory {needle!r} not found"
                )

        return await asyncio.to_thread(visibility.detail, vector, node, view, purpose, limit, cursor)

    async def legacy_edit(memory_id, replacement=None):
        client = app.state.client
        target = await asyncio.to_thread(client.factory.vector.get, memory_id)
        if (not target or target.status != MemoryStatus.ACTIVE or
                (target.app_id, target.user_id, target.agent_id) != (client.settings.default_app_id, HUB_USER_ID, "")
                or (target.layer == Layer.L0_RAW and replacement is not None)):
            raise HTTPException(404, "memory not found")
        payload = {"request_id": str(uuid.uuid4()), "target": memory_id, "legacy_edit": True,
                   "mode": "correct" if replacement is not None else "archive", "raw_only": False}
        if replacement is not None:
            payload["replacement"] = replacement
        else:
            payload["expected_use"] = "normal"
        app.state.queue.submit(payload)
        job = await app.state.queue.wait(payload["request_id"])
        if job["status"] == "failed":
            raise HTTPException(503, "memory operation failed")
        if job["result"]["outcome"] == "conflict":
            raise HTTPException(409, "memory is not the current version")
        if replacement is None:
            return {"success": True}
        return {"success": True, "memory_id": job["result"]["changes"][0]["memory_id"]}

    @app.put("/v1/hub/memories/{memory_id}", dependencies=[Depends(verify)])
    async def edit_memory(memory_id: str, body: HubMemoryEdit):
        """A user correction: a new current version; the old one stays as history."""
        content = sanitize_text(
            body.content, redact=True
        )
        if not content.strip():
            raise HTTPException(
                status_code=400, detail="content is empty after removing <private>"
            )
        return await legacy_edit(memory_id, content)

    @app.delete("/v1/hub/memories/{memory_id}", dependencies=[Depends(verify)])
    async def delete_memory(memory_id: str):
        """Retire the current version; it stays in the history."""
        return await legacy_edit(memory_id)

    def embed_identity() -> dict[str, Any]:
        resolved = app.state.client.settings
        return {"model": resolved.embed_model, "dim": resolved.embed_dim}

    @app.get("/v1/hub/log/heads", dependencies=[Depends(verify)])
    async def log_heads():
        vector = app.state.client.factory.vector
        return {
            "origin": vector.origin,
            "embed": embed_identity(),
            "heads": await asyncio.to_thread(vector.log_heads),
        }

    @app.post("/v1/hub/log/export", dependencies=[Depends(verify)])
    async def log_export(body: HubLogExport):
        vector = app.state.client.factory.vector
        entries = await asyncio.to_thread(
            vector.export_log, body.after, limit=min(body.limit, 1000)
        )
        return {"entries": entries}

    @app.post("/v1/hub/log/import", dependencies=[Depends(verify)])
    async def log_import(body: HubLogImport):
        """Another device's changes; this Core relays them and digests for it."""
        core_client: MemoryClient = app.state.client
        result = await asyncio.to_thread(core_client.factory.vector.import_log, body.entries)
        await project_received(core_client)
        syncer = app.state.syncer
        if core_client.settings.mode == "dual" and (syncer is None or syncer.digests_here()):
            for app_id, user_id, agent_id in result["scopes"]:
                core_client.factory.cache.enqueue_s2_task(
                    user_id=user_id, app_id=app_id, agent_id=agent_id
                )
        if result["applied"]:
            app.state.queue.wake()
        return {k: v for k, v in result.items() if k != "scopes"}

    @app.post("/v1/hub/sync/reload", dependencies=[Depends(verify)])
    async def sync_reload():
        """Pick up ``hub.json`` after ``memhub connect`` / ``memhub disconnect``."""
        await app.state.configure_sync(load_sync_config(root))
        if app.state.syncer is not None:
            app.state.syncer.start()
        return {"sync": app.state.syncer.status() if app.state.syncer else None}

    @app.post("/v1/hub/sync", dependencies=[Depends(verify)])
    async def sync_now(compact: bool = False):
        """One sync cycle; ``compact=true`` also folds the log into a snapshot."""
        if app.state.syncer is None:
            raise HTTPException(
                status_code=400, detail="no sync target; run `memhub connect`"
            )
        try:
            return await app.state.syncer.run_once(compact=True if compact else None)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/v1/hub/status", dependencies=[Depends(verify)])
    async def status():
        core_client: MemoryClient = app.state.client
        nodes = core_client.factory.vector.get_many(
            build_filter(
                app_ids=[core_client.settings.default_app_id],
                user_id=HUB_USER_ID,
                agent_ids=[""],
                statuses=[MemoryStatus.ACTIVE],
            ),
            limit=None,
        )
        latest = [node for node in nodes if node.is_latest]
        return {
            "instance_id": app.state.instance_id,
            "root": str(root),
            "memories": {
                "versions": len(nodes),
                "current": len(latest),
                "by_layer": dict(Counter(node.layer.value for node in latest)),
                "raw_by_source": dict(
                    Counter(
                        node.session_id.partition(":")[0]
                        for node in latest
                        if node.layer == Layer.L0_RAW
                    )
                ),
            },
            "writes": {
                **app.state.queue.counts(),
                **(
                    {"last_error": err}
                    if (err := app.state.queue.last_failed_error())
                    else {}
                ),
            },
            "warnings": health_warnings(),
            "capture": {
                "dsh": app.state.dsh_capture.status() if app.state.dsh_capture else {
                    "mode": "manual", "state": "disabled", "last_at": None, "last_error": None,
                },
            },
            "digest": {
                "auto": app.state.client.settings.mode == "dual" and digest_min_hours > 0,
                "min_hours": digest_min_hours,
                "last_at": format_time(read_last_digest_at(root)),
                "last_error": app.state.queue.last_idle_error,
            },
            "sync": app.state.syncer.status() if app.state.syncer is not None else None,
            "recall": app.state.recall_history.status(),
        }

    return app
