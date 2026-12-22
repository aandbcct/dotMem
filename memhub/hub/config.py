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
        self._conn.commit()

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
