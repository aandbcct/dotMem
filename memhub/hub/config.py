# -*- coding: utf-8 -*-
"""
@author:XuMing(xuming624@qq.com)
@description: MemHub home (~/.memhub): the local Core's receipt, the sync
target, local scan cursors and the Core-owned memory store.

CLI hosts never open the store. They read local transcripts and send them to the
Core on this machine over loopback HTTP. The Core is the only writer of this
device's store and replicates it to the sync target in ``hub.json``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from memhub.config import Settings
from memhub.locking import exclusive_file

DEFAULT_HUB_DIR = Path.home() / ".memhub"


def format_time(ts: float | int | str | None) -> str | None:
    """Human-readable local timestamp (``YYYY-MM-DD HH:MM:SS``) for status output."""
    if ts is None or isinstance(ts, str):
        return ts
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class HubConfig:
    """Endpoint of the Core on this machine (from ``runtime.json``)."""

    base_url: str = ""
    api_key: str = ""
    instance_id: str = ""
    app_id: str = "default"


@dataclass
class SyncConfig:
    """Where this device replicates its memory, persisted as ``<hub>/hub.json``.

    ``kind`` is ``dir`` (a synced folder), ``git`` (a repository URL), ``http``
    (another Core over HTTPS) or ``ssh`` (another Core through one ``ssh``
    command per sync).
    """

    kind: str = ""
    target: str = ""
    api_key: str = ""
    ssh_args: list[str] = field(default_factory=list)
    # How the server runs memhub when reached over ssh.
    remote_command: str = "memhub"

    def public_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["api_key"] = "***" if data["api_key"] else ""
        return data


def hub_root(hub_dir: str | Path | None = None) -> Path:
    """``hub_dir`` > ``MEMHUB_HUB_DIR`` > ``~/.memhub``."""
    raw = hub_dir or os.environ.get("MEMHUB_HUB_DIR")
    path = Path(raw).expanduser().resolve() if raw else DEFAULT_HUB_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def hub_store_dir(hub_dir: str | Path | None = None) -> Path:
    return hub_root(hub_dir) / "store"


def _config_path(hub_dir: str | Path | None) -> Path:
    return hub_root(hub_dir) / "hub.json"


def _runtime_path(hub_dir: str | Path | None) -> Path:
    return hub_root(hub_dir) / "runtime.json"


def _token_path(hub_dir: str | Path | None) -> Path:
    return hub_root(hub_dir) / "runtime-token"


def save_sync_config(cfg: SyncConfig, hub_dir: str | Path | None = None) -> Path:
    path = _config_path(hub_dir)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"sync": asdict(cfg)}, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def clear_sync_config(hub_dir: str | Path | None = None) -> bool:
    """Stop replicating; the local store stays as it is."""
    path = _config_path(hub_dir)
    if not path.is_file():
        return False
    path.unlink()
    return True


def load_sync_config(hub_dir: str | Path | None = None) -> SyncConfig | None:
    path = _config_path(hub_dir)
    if not path.is_file():
        return None
    return SyncConfig(**json.loads(path.read_text(encoding="utf-8"))["sync"])


def load_or_create_runtime_token(
    hub_dir: str | Path | None = None,
    *,
    token: str | None = None,
) -> str:
    """Return the Core bearer token, creating its 0600 file once."""
    path = _token_path(hub_dir)
    if token is None and path.is_file():
        return path.read_text(encoding="utf-8").strip()
    value = token or secrets.token_urlsafe(32)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value + "\n")
    os.replace(tmp, path)
    return value


def publish_runtime(
    *,
    base_url: str,
    instance_id: str,
    pid: int,
    hub_dir: str | Path | None = None,
) -> None:
    """Publish the running local Core for CLI/MCP auto-discovery."""
    path = _runtime_path(hub_dir)
    tmp = path.with_suffix(".tmp")
    payload = {
        "base_url": base_url.rstrip("/"),
        "instance_id": instance_id,
        "pid": pid,
        "started_at": format_time(time.time()),
    }
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def unpublish_runtime(
    instance_id: str,
    pid: int,
    hub_dir: str | Path | None = None,
) -> None:
    """Remove this Core's receipt, leaving one published by a later process."""
    path = _runtime_path(hub_dir)
    if not path.is_file():
        return
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload["instance_id"] == instance_id and payload["pid"] == pid:
        path.unlink()


def resolve_hub_config(hub_dir: str | Path | None = None) -> HubConfig:
    """明确设置的远端优先，否则使用本机发布的地址及身份。"""
    names = ("MEMHUB_HUB_URL", "MEMHUB_HUB_API_KEY", "MEMHUB_HUB_INSTANCE_ID")
    app_id = hub_settings(hub_dir).default_app_id
    if any(key in os.environ for key in names):
        url, token, instance = (os.environ.get(key, "").strip() for key in names)
        if not (url and token and instance):
            raise RuntimeError("远端 Hub 必须同时配置 " + ", ".join(names))
        return HubConfig(url.rstrip("/"), token, instance, app_id)
    runtime_path = _runtime_path(hub_dir)
    token_path = _token_path(hub_dir)
    if not runtime_path.is_file() or not token_path.is_file():
        raise RuntimeError(
            "local Hub Core is not running; start `memhub serve` "
            "or `memhub install-service`"
        )
    runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
    if not isinstance(runtime.get("instance_id"), str) or not runtime["instance_id"].strip():
        raise RuntimeError("本机 Hub 缺少有效实例号")
    return HubConfig(
        base_url=str(runtime["base_url"]),
        instance_id=runtime["instance_id"], app_id=app_id,
        api_key=token_path.read_text(encoding="utf-8").strip(),
    )


def runtime_status(hub_dir: str | Path | None = None) -> dict[str, Any] | None:
    path = _runtime_path(hub_dir)
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    data["started_at"] = format_time(data.get("started_at"))
    return data


def hub_settings(hub_dir: str | Path | None = None, *, mode: str | None = None) -> Settings:
    """Settings from the usual sources, with storage pinned to the hub store."""
    overrides: dict[str, Any] = {"storage_dir": str(hub_store_dir(hub_dir))}
    if mode is not None:
        overrides["mode"] = mode
    return Settings(**overrides)


@dataclass(frozen=True)
class Cursor:
    source: str
    path: str
    # Byte offset for JSONL transcripts, last message id for Hermes' SQLite.
    position: int
    turns: int
    updated_at: int


class CursorStore:
    """Where each transcript was last read up to, plus a per-transcript scan lock."""

    def __init__(self, hub_dir: str | Path | None = None) -> None:
        self._root = hub_root(hub_dir)
        self._conn = sqlite3.connect(str(self._root / "cursors.db"), timeout=30)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS cursors (source TEXT NOT NULL, path TEXT NOT NULL, "
            "position INTEGER NOT NULL, turns INTEGER NOT NULL, updated_at INTEGER NOT NULL, "
            "PRIMARY KEY (source, path))"
        )
        # 只登记文件边界、当轮定位和已见版本，不缓存原话或工具参数。
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS installation (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS transcripts (
                source TEXT, path TEXT, generation TEXT, file_id TEXT, boundary INTEGER,
                anchor TEXT, pending TEXT, uncertain INTEGER, PRIMARY KEY(source, path));
            CREATE TABLE IF NOT EXISTS prompts (
                source TEXT, session TEXT, path TEXT, generation TEXT, position INTEGER,
                digest TEXT, workspace TEXT, locator TEXT UNIQUE, PRIMARY KEY(source,session));
            CREATE TABLE IF NOT EXISTS seen_versions (
                source TEXT, session TEXT, version TEXT, usage TEXT,
                PRIMARY KEY(source,session,version));
        """)
        with self._conn:
            self._conn.execute("INSERT OR IGNORE INTO installation VALUES (1, ?)", (secrets.token_hex(16),))
        self.installation = self._conn.execute("SELECT name FROM installation").fetchone()[0]

    def transcript(self, source: str, path: Path) -> tuple[str, int, int | None]:
        """识别文件替换及原地截断。正常追加保留同一代次。"""
        stat = path.stat()
        file_id = f"{stat.st_dev}:{stat.st_ino}"
        key = (source, str(path))
        row = self._conn.execute(
            "SELECT generation,file_id,boundary,anchor,uncertain,pending FROM transcripts WHERE source=? AND path=?", key
        ).fetchone()
        if row and row[1] == file_id and stat.st_size >= row[2] and self._anchor(path, row[2]) == row[3]:
            return row[0], row[4], row[2] if row[5] else None
        if row and row[5]:
            raise RuntimeError("在途消息原文件已变更，无法安全补交")
        generation = secrets.token_hex(12)
        uncertain = stat.st_size if row else 0
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO transcripts VALUES (?,?,?,?,?,?,NULL,?)",
                (*key, generation, file_id, stat.st_size, self._anchor(path, stat.st_size), uncertain),
            )
            if row:
                self._conn.execute("DELETE FROM prompts WHERE source=? AND path=?", key)
                # 新文件可能含旧记录的副本，无稳定消息号的存量段不重新灌入。
                self._conn.execute("UPDATE cursors SET position=0 WHERE source=? AND path=?", key)
        return generation, uncertain, None

    @staticmethod
    def _anchor(path: Path, position: int) -> str:
        with path.open("rb") as stream:
            stream.seek(max(0, position - 256))
            return hashlib.sha256(stream.read(min(256, position))).hexdigest()

    def pending(self, source: str, path: str, signature: str, end: int) -> bool:
        """先登记在途请求的实例及载荷摘要，断线后只许按原身份重建。"""
        with self._conn:
            changed = self._conn.execute(
                "UPDATE transcripts SET pending=?,boundary=?,anchor=? "
                "WHERE source=? AND path=? AND pending IS NULL",
                (signature, end, self._anchor(Path(path), end), source, path),
            )
            if changed.rowcount:
                return False
            row = self._conn.execute(
                "SELECT pending FROM transcripts WHERE source=? AND path=?", (source, path)
            ).fetchone()
            if row[0] != signature:
                raise RuntimeError("在途轮次的原实例、分区或内容已改变，未补交")
            return True

    def register(self, source: str, session: str, path: Path, generation: str, position: int,
                 digest: str, workspace: str) -> str:
        locator = secrets.token_urlsafe(24)
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO prompts VALUES (?,?,?,?,?,?,?,?)",
                (source, session, str(path), generation, position, digest, workspace, locator),
            )
        return locator

    def prompt(self, locator: str) -> tuple | None:
        return self._conn.execute(
            "SELECT source,session,path,generation,position,digest,workspace FROM prompts WHERE locator=?",
            (locator,),
        ).fetchone()

    def observe(self, locator: str, rows: list[dict]) -> None:
        with self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO seen_versions SELECT source,session,?,? FROM prompts WHERE locator=?",
                [(row["id"], row.get("use", "normal"), locator) for row in rows if row.get("id")],
            )

    def seen(self, source: str, session: str) -> dict[str, str]:
        return dict(self._conn.execute(
            "SELECT version,usage FROM seen_versions WHERE source=? AND session=?", (source, session)
        ))

    def __enter__(self) -> CursorStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self._conn.close()

    def get(self, source: str, path: str) -> Cursor | None:
        row = self._conn.execute(
            "SELECT source, path, position, turns, updated_at FROM cursors "
            "WHERE source=? AND path=?",
            (source, path),
        ).fetchone()
        return Cursor(*row) if row else None

    def advance(self, source: str, path: str, position: int, turns: int) -> None:
        """Move the cursor to ``position`` and add ``turns`` to its ingested count."""
        with self._conn:
            self._conn.execute(
                "INSERT INTO cursors (source, path, position, turns, updated_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(source, path) DO UPDATE SET "
                "position=excluded.position, turns=cursors.turns + excluded.turns, "
                "updated_at=excluded.updated_at",
                (source, path, position, turns, int(time.time())),
            )

            if source in ("claude-code", "codex"):
                self._conn.execute(
                    "UPDATE transcripts SET boundary=?,anchor=?,pending=NULL WHERE source=? AND path=?",
                    (position, self._anchor(Path(path), position), source, path),
                )
                self._conn.execute(
                    "DELETE FROM prompts WHERE source=? AND path=? AND position<?", (source, path, position)
                )

    def all(self) -> list[Cursor]:
        rows = self._conn.execute(
            "SELECT source, path, position, turns, updated_at FROM cursors "
            "ORDER BY updated_at DESC"
        ).fetchall()
        return [Cursor(*row) for row in rows]

    @asynccontextmanager
    async def lock(self, source: str, path: str) -> AsyncIterator[None]:
        """Serialize scanners of one transcript (two Stop hooks can overlap)."""
        locks = self._root / "locks"
        locks.mkdir(exist_ok=True)
        name = hashlib.sha1(f"{source}\0{path}".encode()).hexdigest()
        stack = ExitStack()
        # 等待进程锁时不能阻塞仍在提交的上一个扫描任务。
        pending = asyncio.get_running_loop().run_in_executor(
            None, stack.enter_context, exclusive_file(locks / f"{name}.lock")
        )
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            # 工作线程可能还在等锁，取得后立即释放。
            def release(done: asyncio.Future[None]) -> None:
                done.result()
                stack.close()

            pending.add_done_callback(release)
            raise
        with stack:
            yield
