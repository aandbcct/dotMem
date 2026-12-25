# -*- coding: utf-8 -*-
"""Hub CLI, registered as top-level `memhub` commands (there is no `memhub hub` subcommand).

支持直连同一服务，也支持本机服务之间同步基础记忆。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
import uuid
import webbrowser
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from statistics import median
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
import typer
from pydantic import ValidationError

from memhub.config import Settings
from memhub.hub import hosts as hub_hosts
from memhub.hub import service as hub_service
from memhub.hub import sync as hub_sync
from memhub.hub.browse import (
    canonical_workspace,
    current_rows,
    inspect_local_procedure_files,
    is_excluded_workspace,
)
from memhub.hub.client import HubClient
from memhub.hub.config import (
    CursorStore,
    SyncConfig,
    clear_sync_config,
    format_time,
    hub_root,
    hub_settings,
    load_sync_config,
    resolve_hub_config,
    runtime_status,
    save_sync_config,
)
from memhub.hub.redact import sanitize_text
from memhub.hub.sources import in_wiki_directory
from memhub.hub.sources import SOURCES, TRANSCRIPT_HOSTS, locate_transcript, register_prompt, scan_file, scan_sources
from memhub.locking import exclusive_file
from memhub.retrieval.formatter import (
    covered_texts_by_source,
    format_memories,
    format_project_view,
)
from memhub.retrieval.hybrid_engine import novel_source_excerpt, source_excerpt
from memhub.tool_output import (
    ANCHOR_CHARS,
    CONTEXT_MAX_TURNS,
    CONVERSATION_ROW_CHARS,
    clip,
)

hub_app = typer.Typer(help="MemHub：本机共享记忆，支持设备间同步或多端直连同一 Hub")
HubDir = typer.Option(None, "--hub-dir", help="Hub 根目录（默认 ~/.memhub）")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
# Hosts whose hook payload carries the turn itself (prompt on submit, answer on stop),
# so there is no transcript file to scan.
INLINE_SOURCES = ("trae",)
# Hosts that add whatever a prompt hook prints to the context, and read no JSON
# reply: the memories go out as plain text.
PLAIN_CONTEXT_SOURCES = ("kimi-code", "kiro")
HOOK_SOURCES = (*SOURCES, *INLINE_SOURCES)
# Per recalled dialogue in the UserPromptSubmit injection.
RAW_EXCERPT_CHARS = 1600
SAME_SOURCE_EXCERPT_CHARS = 480
# Default experimental thresholds when Core reply omits ``inject_policy``.
PROCEDURE_FULL_SCORE = 0.40
MAX_FULL_PROCEDURES = 2
HUB_INJECT_MAX_CHARS = 1000
HUB_INJECT_MAX_LINES = 40
PROJECT_VIEW_REF_MAX_CHARS = 24000
# Window dedup fallback TTL when the host hook payload carries no transcript path.
HOOK_RECALL_FALLBACK_TTL_SECONDS = 1800
HOOK_RECALL_MAX_TOKENS = 2000
# A prompt hook waits for recall before every turn; past this it is felt.
RECALL_WARN_SECONDS = 3.0
RECALL_WARN_WINDOW = 5
RECALL_WARN_COUNT = 3


def make_client(hub_dir: str | None) -> HubClient:
    """Indirection for tests."""
    return HubClient.from_config(hub_dir)


def _echo(data: Any) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _one_line(text: str, limit: int = 200) -> str:
    """Keep one memory on one line so an agent can read its id without noise."""
    flat = " ".join(str(text).split())
    return flat[:limit] + ("…" if len(flat) > limit else "")


def _targets(host: str, *, home: Path | None = None, path_env: str | None = None) -> list[str]:
    if host == "auto":
        return hub_hosts.detect_installed_hosts(home=home, path_env=path_env)
    if host == "all":
        return list(hub_hosts.HOSTS)
    if host not in hub_hosts.HOSTS:
        raise typer.BadParameter(
            f"unknown host {host!r}; choose from "
            f"{', '.join(hub_hosts.HOSTS)}, auto, or all"
        )
    return [host]


@contextmanager
def _hook_errors_logged(hub_dir: str | None, name: str) -> Iterator[None]:
    """Host hooks fail open; diagnostics stay under the local Hub home."""
    try:
        yield
    except Exception:
        log_dir = hub_root(hub_dir) / "logs"
        log_dir.mkdir(exist_ok=True)
        logger = logging.getLogger("memhub.hub.hooks")
        handler = logging.FileHandler(log_dir / "hooks.log", encoding="utf-8")
        logger.addHandler(handler)
        logger.exception("%s hook failed", name)
        logger.removeHandler(handler)
        handler.close()


def _spawn_detached(argv: list[str], log_path: Path) -> None:
    log_path.parent.mkdir(exist_ok=True)
    with log_path.open("a", encoding="utf-8") as log:
        subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            **(
                {"creationflags": subprocess.CREATE_NO_WINDOW}
                if sys.platform == "win32" else {"start_new_session": True}
            ),
        )


def _validate_base_url(base_url: str) -> str:
    value = base_url.rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise typer.BadParameter("URL must be an absolute http(s) URL")
    if parsed.scheme != "https" and parsed.hostname not in LOOPBACK_HOSTS:
        raise typer.BadParameter(
            "a remote Core must be reached over HTTPS; use `connect ssh` otherwise"
        )
    return value


SYNC_KINDS = ("dir", "git", "http", "ssh")


def _sync_config(
    kind: str, target: str, *, api_key: str, ssh_arg: list[str], remote_command: str
) -> SyncConfig:
    if kind == "dir":
        path = Path(target).expanduser().resolve()
        return SyncConfig(kind="dir", target=str(path))
    if kind == "git":
        return SyncConfig(kind="git", target=target)
    if kind == "http":
        if not api_key:
            raise typer.BadParameter("connect http needs --api-key (the server's runtime-token)")
        return SyncConfig(kind="http", target=_validate_base_url(target), api_key=api_key)
    if kind == "ssh":
        return SyncConfig(
            kind="ssh", target=target, ssh_args=list(ssh_arg), remote_command=remote_command
        )
    raise typer.BadParameter(f"unknown kind {kind!r}; choose from {', '.join(SYNC_KINDS)}")


def _check_target(cfg: SyncConfig, hub_dir: str | None) -> None:
    """Reach the target once before saving it, so a typo fails here, not silently later."""
    if cfg.kind == "dir":
        Path(cfg.target).mkdir(parents=True, exist_ok=True)
        return
    if cfg.kind == "git":
        result = subprocess.run(
            ["git", "ls-remote", cfg.target], capture_output=True, text=True, timeout=120
        )
        if result.returncode != 0:
            raise typer.BadParameter(f"cannot reach {cfg.target}: {result.stderr.strip()}")
        return
    settings = hub_settings(hub_dir)
    try:
        hub_sync.make_backend(cfg, hub_dir).open(
            {"model": settings.embed_model, "dim": settings.embed_dim}, ""
        )
    except hub_sync.SyncError as exc:
        hint = (
            " Is `memhub install-service` running there, and does `ssh` "
            "reach it without a password prompt?"
            if cfg.kind == "ssh"
            else ""
        )
        raise typer.BadParameter(f"{exc}.{hint}") from exc


async def _local_core(hub_dir: str | None, method: str, path: str) -> dict[str, Any] | None:
    """Call the Core on this machine; None when it is not running."""
    if runtime_status(hub_dir) is None:
        return None
    try:
        async with HubClient.from_config(hub_dir, local_only=True) as client:
            return await client.relay(method, path)
    except httpx.TransportError:
        return None


@hub_app.command("connect")
def hub_connect(
    kind: str = typer.Argument(..., help="dir | git | http | ssh"),
    target: str = typer.Argument(
        ...,
        help="dir: 同步文件夹（iCloud Drive / Dropbox / Syncthing / NAS）；"
        "git: 仓库地址；http: 远端 Core 的 https URL；ssh: user@server 或 ~/.ssh/config 的 Host",
    ),
    api_key: str = typer.Option("", "--api-key", help="http：远端 Core 的 runtime-token"),
    ssh_arg: list[str] = typer.Option(
        [], "--ssh-arg", help="ssh：透传给 ssh 的参数，可重复，如 --ssh-arg=-p --ssh-arg=2222"
    ),
    remote_command: str = typer.Option(
        "memhub", "--remote-command", help="ssh：服务器上运行 memhub 的命令"
    ),
    hub_dir: str | None = HubDir,
) -> None:
    """让本机记忆与其它设备同步。记忆始终在本机检索；同步只交换变更日志。"""
    cfg = _sync_config(
        kind, target, api_key=api_key, ssh_arg=ssh_arg, remote_command=remote_command
    )
    _check_target(cfg, hub_dir)
    save_sync_config(cfg, hub_dir)

    async def apply() -> dict[str, Any] | None:
        if await _local_core(hub_dir, "POST", "/v1/hub/sync/reload") is None:
            return None
        try:
            async with HubClient.from_config(hub_dir, local_only=True) as client:
                return await client.sync()
        except httpx.HTTPStatusError as exc:
            return {"error": exc.response.text}

    first = asyncio.run(apply())
    _echo(
        {
            "hub_dir": str(hub_root(hub_dir)),
            "sync": cfg.public_dict(),
            "first_sync": first
            if first is not None
            else "local Core not running; it syncs when `memhub serve` starts",
        }
    )


@hub_app.command("disconnect")
def hub_disconnect(hub_dir: str | None = HubDir) -> None:
    """停止同步。本机记忆保持不变，同步目标上的数据也不删除。"""
    previous = load_sync_config(hub_dir)
    removed = clear_sync_config(hub_dir)
    asyncio.run(_local_core(hub_dir, "POST", "/v1/hub/sync/reload"))
    _echo(
        {
            "hub_dir": str(hub_root(hub_dir)),
            "sync_enabled": False,
            "removed_sync": previous.public_dict() if previous else None,
            "message": "sync disconnected"
            if removed
            else "already disconnected (no sync target was configured)",
        }
    )


@hub_app.command("sync")
def hub_sync_now(
    compact: bool = typer.Option(
        False,
        "--compact",
        help="同时把同步目标上的日志折叠成快照（只在负责 digest 的设备上生效；"
        "平时日志超过阈值会自动折叠）",
    ),
    hub_dir: str | None = HubDir,
) -> None:
    """立刻与同步目标交换一次变更（Core 平时会自动同步）。"""

    async def run() -> dict[str, Any]:
        async with HubClient.from_config(hub_dir, local_only=True) as client:
            return await client.sync(compact=compact)

    _echo(asyncio.run(run()))


@hub_app.command("relay", hidden=True)
def hub_relay(
    method: str = typer.Argument(...),
    path: str = typer.Argument(...),
    hub_dir: str | None = HubDir,
) -> None:
    """`connect ssh` 的服务端入口：把 stdin 的 JSON 请求转给本机 Core。"""
    if not path.startswith("/v1/hub/log/"):
        raise typer.BadParameter("relay only serves /v1/hub/log/*")
    raw = sys.stdin.read()
    body = json.loads(raw) if raw.strip() else None

    async def run() -> Any:
        async with HubClient.from_config(hub_dir, local_only=True) as client:
            return await client.relay(method, path, body)

    typer.echo(json.dumps(asyncio.run(run()), ensure_ascii=False))


@hub_app.command("serve")
def hub_serve(
    host: str = typer.Option("127.0.0.1", "--host", help="默认本机；显式配置固定密钥后允许 0.0.0.0（仅私有网络）"),
    port: int = typer.Option(8765, "--port"),
    api_key: str | None = typer.Option(
        None,
        "--api-key",
        envvar="MEMHUB_HUB_SERVER_API_KEY",
        help="可选固定 Bearer key；默认自动生成 runtime-token",
    ),
    mode: str | None = typer.Option(None, "--mode", help="system1 | dual"),
    digest_every: float = typer.Option(
        24.0,
        "--digest-every",
        help="dual 模式：距上次成功自动 digest 至少多少小时才再跑，0 = 关闭",
    ),
    hub_dir: str | None = HubDir,
) -> None:
    """启动个人档案服务，客户端直连同一实例。"""
    import uvicorn

    from memhub.hub.server import create_hub_app

    if api_key is not None and (not api_key.strip() or api_key.strip() != api_key):
        raise typer.BadParameter("固定密钥不能为空或带有首尾空白")
    if host not in LOOPBACK_HOSTS and not (host == "0.0.0.0" and api_key):
        raise typer.BadParameter("loopback only；私有网络使用 0.0.0.0 时必须指定固定密钥")
    url_host = "127.0.0.1" if host == "0.0.0.0" else (f"[{host}]" if ":" in host else host)
    app = create_hub_app(
        api_key=api_key,
        hub_dir=hub_dir,
        settings=hub_settings(hub_dir, mode=mode),
        published_base_url=f"http://{url_host}:{port}",
        digest_min_hours=digest_every,
    )
    uvicorn.run(app, host=host, port=port)


@hub_app.command("install-service")
def hub_install_service(
    port: int = typer.Option(8765, "--port"),
    hub_dir: str | None = HubDir,
) -> None:
    """开机/登录自动启动 Hub Core（macOS LaunchAgent / Linux systemd --user）。

    服务不继承 shell 环境变量，模型 API key 请写在 ~/.memhub/config.yaml。"""
    if sys.platform == "win32":
        raise typer.BadParameter("Windows 不支持登录自启，请使用 memhub serve")
    _echo(hub_service.install_service(hub_dir=hub_dir, port=port))


@hub_app.command("uninstall-service")
def hub_uninstall_service() -> None:
    """停止并移除 Hub Core 自启动服务（不删除记忆数据）。"""
    if sys.platform == "win32":
        raise typer.BadParameter("Windows 不支持登录自启，请使用 memhub serve")
    _echo(hub_service.uninstall_service())


@hub_app.command("extract")
def hub_extract(hub_dir: str | None = HubDir) -> None:
    """对 --raw-only 导入的 Evidence 补跑抽取（后台排队，复用已存的 L0）。"""

    async def run() -> dict[str, Any]:
        async with make_client(hub_dir) as client:
            return await client.extract_raw()

    _echo(asyncio.run(run()))


@hub_app.command("retry")
def hub_retry(hub_dir: str | None = HubDir) -> None:
    """把重试耗尽而失败的写入重新排队。"""

    async def run() -> dict[str, Any]:
        async with make_client(hub_dir) as client:
            return await client.retry_failed()

    _echo(asyncio.run(run()))


@hub_app.command("status")
def hub_status(hub_dir: str | None = HubDir) -> None:
    """Core 记忆/队列状态，以及本机扫描进度和宿主接入状态。"""

    async def remote() -> dict[str, Any]:
        async with make_client(hub_dir) as client:
            return await client.status()

    data = asyncio.run(remote())
    for section in ("digest", "sync"):
        if isinstance(data.get(section), dict):
            data[section]["last_at"] = format_time(data[section].get("last_at"))
    with CursorStore(hub_dir) as cursors:
        scanned = Counter()
        for cursor in cursors.all():
            scanned[cursor.source] += cursor.turns
    configured = load_sync_config(hub_dir)
    data.update(
        {
            "runtime": runtime_status(hub_dir),
            "sync_config": configured.public_dict() if configured else None,
            "turns_scanned": dict(scanned),
            "hosts": hub_hosts.hosts_status(),
        }
    )
    _echo(data)


@hub_app.command("ui")
def hub_ui(
    target: str = typer.Option("", "--target", help="打开 Wiki 中指定的固定引用"),
    no_open: bool = typer.Option(False, "--no-open", help="只打印地址，不打开浏览器"),
    hub_dir: str | None = HubDir,
) -> None:
    """在浏览器里按项目查看、搜索、编辑、删除记忆（页面由本机 Core 提供）。"""
    cfg = resolve_hub_config(hub_dir)
    # The token rides in the fragment: it never reaches a server log or a referer.
    params = {"token": cfg.api_key}
    if getattr(cfg, "instance_id", ""):
        params.update(instance_id=cfg.instance_id, app_id=cfg.app_id)
    if target:
        if not re.fullmatch(r"(memory|source|file)=[A-Za-z0-9_-]+", target):
            raise typer.BadParameter("请使用 Wiki 页内的 memory、source 或 file 引用")
        key, value = target.split("=")
        params[key] = value
    fragment = urlencode(params)
    url = f"{cfg.base_url}/ui#{fragment}"
    typer.echo(f"{cfg.base_url}/ui")
    if not no_open:
        webbrowser.open(url)


@hub_app.command("install-host")
def hub_install_host(
    host: str = typer.Argument(
        "auto",
        help=f"{' | '.join(hub_hosts.HOSTS)} | auto | all（默认 auto 只接入本机已安装工具）",
    ),
    exclusive: bool = typer.Option(
        False,
        "--exclusive",
        help="同时关闭支持宿主（Claude Code / Codex / Hermes / Agentica）的内置记忆，避免双写与重复注入",
    ),
    hub_dir: str | None = HubDir,
) -> None:
    """安装 Hub MCP 代理、recall skill 与采集 Hook（默认自动探测本机已安装工具）。"""
    kwargs: dict[str, Any] = {"hub_dir": hub_dir}
    if exclusive:
        kwargs["exclusive"] = True
    results = [hub_hosts.install_host(item, **kwargs) for item in _targets(host)]
    _echo(results)
    if any(r.get("native_memory_error") for r in results):
        raise typer.Exit(code=1)


@hub_app.command("uninstall-host")
def hub_uninstall_host(
    host: str = typer.Argument("all", help=f"{' | '.join(hub_hosts.HOSTS)} | auto | all"),
) -> None:
    """移除 Hub 写入的配置，其它宿主配置保持不动。"""
    _echo([hub_hosts.uninstall_host(item) for item in _targets(host)])


@hub_app.command("scan")
def hub_scan(
    source: str = typer.Option(
        "all",
        "--source",
        "-s",
        help=f"{' | '.join(SOURCES)} | all",
    ),
    file: Path | None = typer.Option(None, "--file", help="只扫一个会话文件"),
    complete: bool = typer.Option(False, "--complete", help="最后一轮已经结束"),
    complete_through: int | None = typer.Option(None, "--complete-through", hidden=True),
    raw_only: bool = typer.Option(False, "--raw-only", help="只保留原始 Evidence，之后可用 hub extract 补抽取"),
    limit: int = typer.Option(0, "--limit", help="最多写入轮数，0 = 不限"),
    batch: int = typer.Option(5, "--batch", help="同会话每次提交的轮数"),
    idle: int = typer.Option(300, "--idle", help="静默多少秒视为一轮结束"),
    workspace: str | None = typer.Option(None, "--capture-workspace", hidden=True),
    hub_dir: str | None = HubDir,
) -> None:
    """按本机游标增量读取会话，并提交给唯一 Hub Core。"""
    selected = list(SOURCES) if source == "all" else [source]
    if not set(selected) <= set(SOURCES):
        raise typer.BadParameter(f"unknown source {source!r}")

    async def run() -> Any:
        async with make_client(hub_dir) as client:
            options = {
                "raw_only": raw_only,
                "batch_turns": batch,
                "idle_seconds": idle,
                "excluded_projects": hub_settings(hub_dir).memhub_excluded_projects,
            }
            if file is None:
                return await scan_sources(
                    client,
                    hub_dir=hub_dir,
                    sources=selected,
                    max_turns=limit,
                    **options,
                )
            with CursorStore(hub_dir) as cursors:
                return {
                    selected[0]: await scan_file(
                        client,
                        source=selected[0],
                        path=file,
                        cursors=cursors,
                        complete=complete, complete_through=complete_through,
                        max_turns=limit,
                        fallback_workspace=workspace,
                        **options,
                    )
                }

    _echo(asyncio.run(run()))


def _capture(source: str, payload: dict[str, Any], hub_dir: str | None) -> None:
    """Locate the transcript and scan it in the background; the host returns at once."""
    transcript = locate_transcript(source, payload)
    if transcript is None:
        return
    argv = [
        sys.executable,
        "-m",
        "memhub.cli",
        "scan",
        "--source",
        source,
        "--file",
        str(transcript),
        "--complete",
    ]
    if source in TRANSCRIPT_HOSTS and transcript.is_file():
        # 后台扫描真正开始时，下一轮输入可能已经写入。
        argv += ["--complete-through", str(transcript.stat().st_size)]
    if hub_dir:
        argv += ["--hub-dir", hub_dir]
    workspaces = _hook_workspaces(payload)
    if workspaces:
        argv += ["--capture-workspace", workspaces[0]]
    _spawn_detached(argv, hub_root(hub_dir) / "logs" / "capture.log")


def _pending_prompt(hub_dir: str | None, source: str, session_id: str) -> Path:
    return hub_root(hub_dir) / "pending" / f"{source}-{session_id}.json"


def _hook_workspaces(payload: dict[str, Any]) -> list[str]:
    return [ws for ws in [payload.get("cwd"), *(payload.get("workspace_roots") or [])] if ws]


def _excluded_at_cwd(hub_dir: str | None, *workspaces: str) -> bool:
    rules = hub_settings(hub_dir).memhub_excluded_projects
    return any(is_excluded_workspace(ws, rules) for ws in [str(Path.cwd()), *workspaces])


def _stash_prompt(payload: dict[str, Any], hub_dir: str | None, source: str) -> None:
    """Keep the prompt until the host's ``Stop`` brings the answer."""
    session_id = payload.get("session_id")
    if not session_id:
        return
    path = _pending_prompt(hub_dir, source, session_id)
    workspaces = _hook_workspaces(payload)
    prompt = sanitize_text(payload.get("prompt", ""), redact=hub_settings(hub_dir).redact_secrets).strip()
    if not prompt or _excluded_at_cwd(hub_dir, *workspaces):
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    workspace = next(iter(workspaces), None)
    path.write_text(
        json.dumps(
            {"prompt": prompt, "at": int(time.time()), "workspace": workspace},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _capture_inline(source: str, payload: dict[str, Any], hub_dir: str | None) -> None:
    """A host with no transcript file: the turn is the stashed prompt plus the answer
    its ``Stop`` payload carries."""
    session_id = payload.get("session_id")
    path = _pending_prompt(hub_dir, source, session_id) if session_id else None
    if path is None or not path.is_file():
        return
    pending = json.loads(path.read_text(encoding="utf-8"))
    workspaces = _hook_workspaces(payload)
    if pending["workspace"]:
        workspaces.append(pending["workspace"])
    # Files left by older hook versions can still contain the original prompt.
    redact = hub_settings(hub_dir).redact_secrets
    prompt = sanitize_text(pending["prompt"], redact=redact).strip()
    if not prompt or _excluded_at_cwd(hub_dir, *workspaces):
        path.unlink(missing_ok=True)
        return
    answer = sanitize_text(payload.get("last_assistant_message", ""), redact=redact).strip()
    messages = [{"role": "user", "content": prompt}]
    if answer:
        messages.append({"role": "assistant", "content": answer})
    digest = hashlib.sha256(f"{pending['prompt']}\n{answer}".encode()).hexdigest()[:16]

    async def write() -> None:
        async with make_client(hub_dir) as client:
            await client.write(
                messages=messages,
                session_id=f"{source}:{session_id}",
                memory_at=pending["at"],
                request_id=f"memhub:{source}:{session_id}:{digest}",
                workspace_id=pending["workspace"],
            )

    asyncio.run(write())
    # Only once the Core holds the turn: if the write raises, the prompt stays and
    # a repeated Stop of this turn still has it (same request id, stored once).
    path.unlink()


def _when(item: dict[str, Any]) -> str:
    """The ``[time] `` prefix of a recalled dialogue; none when it carries no time."""
    return f"[{format_time(item['memory_at'])}] " if item.get("memory_at") else ""


def _other_host(source: str, payload: dict[str, Any]) -> bool:
    """Cursor and Trae also run the hooks in ~/.claude/settings.json. Each has its own
    entry that reads its own payload, so every other source leaves theirs alone."""
    if source != "cursor" and "cursor_version" in payload:
        return True
    return source not in ("cursor", "trae") and "workspace_roots" in payload


def _with_local_drift(items: list[dict], workspace: str | None) -> list[dict]:
    """Attach device-local file-presence hints without mutating caller/store dicts."""
    if not items:
        return []
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        drift = inspect_local_procedure_files(it.get("procedure"), workspace)
        out.append({**it, "_local_drift": drift} if drift else dict(it))
    return out


def _item_dedup_token(item: dict[str, Any], *, prefix: str = "full") -> str | None:
    mid = str(item.get("memory_id") or item.get("id") or "").strip()
    if not mid:
        return None
    content = str(item.get("content") or "")
    if prefix == "proc-idx":
        proc = item.get("procedure") if isinstance(item.get("procedure"), dict) else {}
        content = str(proc.get("task") or content)
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}:{mid}:{digest}"


def _hook_recall_state_path(hub_dir: str | None, source: str, session_id: str) -> Path:
    key = hashlib.sha256(f"{source}:{session_id}".encode("utf-8")).hexdigest()[:24]
    return hub_root(hub_dir) / "hook-recall" / f"{key}.json"


def _scan_for_compact_boundary(path: Path, start: int, end: int) -> bool:
    """Check newly appended transcript bytes for a compact_boundary marker."""
    if end <= start:
        return False
    overlap = 64
    read_from = max(0, start - overlap)
    try:
        with path.open("rb") as fh:
            fh.seek(read_from)
            remaining = end - read_from
            tail = b""
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                window = tail + chunk
                if b'"compact_boundary"' in window:
                    return True
                tail = window[-overlap:]
    except OSError:
        return True
    return False


def _load_hook_recall_state(
    hub_dir: str | None,
    source: str,
    payload: dict[str, Any],
    *,
    now: float | None = None,
) -> tuple[set[str], dict[str, Any]]:
    """Load window-scoped seen tokens for this hook session, resetting on compact."""
    session_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
    if not session_id:
        return set(), {}
    ts_now = int(time.time() if now is None else now)
    raw_tp = payload.get("transcript_path") or payload.get("transcriptPath")
    transcript = Path(str(raw_tp)).expanduser() if raw_tp else None
    state_path = _hook_recall_state_path(hub_dir, source, session_id)
    saved: dict[str, Any] = {}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                saved = loaded
        except (OSError, json.JSONDecodeError):
            saved = {}

    seen = set(str(t) for t in (saved.get("tokens") or []) if t)
    meta: dict[str, Any] = {"state_path": state_path, "updated_at": ts_now}

    if transcript is not None and transcript.is_file():
        try:
            size = transcript.stat().st_size
        except OSError:
            size = -1
        meta["transcript_path"] = str(transcript)
        meta["transcript_offset"] = max(0, size)
        prev_path = str(saved.get("transcript_path") or "")
        prev_offset = int(saved.get("transcript_offset") or 0)
        if size < 0 or prev_path != str(transcript) or size < prev_offset:
            seen = set()
        elif _scan_for_compact_boundary(transcript, prev_offset, size):
            seen = set()
    else:
        prev_at = int(saved.get("updated_at") or 0)
        if not prev_at or (ts_now - prev_at) > HOOK_RECALL_FALLBACK_TTL_SECONDS:
            seen = set()
    return seen, meta


def _save_hook_recall_state(
    meta: dict[str, Any], seen: set[str], emitted: set[str]
) -> None:
    state_path = meta.get("state_path")
    if not isinstance(state_path, Path):
        return
    merged = list(dict.fromkeys([*seen, *emitted]))[-HOOK_RECALL_MAX_TOKENS:]
    record: dict[str, Any] = {
        "tokens": merged,
        "updated_at": meta.get("updated_at") or int(time.time()),
    }
    if "transcript_path" in meta:
        record["transcript_path"] = meta["transcript_path"]
        record["transcript_offset"] = meta["transcript_offset"]
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_name(f".{state_path.name}.tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        tmp.replace(state_path)
    except OSError:
        pass


def _compact_procedure_flags(
    items: list[dict[str, Any]],
    *,
    procedure_full_score: float,
    max_full_procedures: int,
) -> list[bool]:
    flags: list[bool] = []
    full_procs = 0
    for it in items:
        compact = False
        if procedure_full_score > 0.0 or max_full_procedures >= 0:
            score = float(it.get("score") or 0.0)
            if max_full_procedures == 0:
                compact = True
            elif max_full_procedures > 0 and full_procs >= max_full_procedures:
                compact = True
            elif procedure_full_score > 0.0 and score < procedure_full_score:
                compact = True
            if not compact:
                full_procs += 1
        flags.append(compact)
    return flags


def _materialize_project_view_ref(
    project_view: dict[str, Any] | None,
    hub_dir: str | None,
    workspace: str | None,
) -> tuple[str | None, str | None]:
    """Write full formatted Project View to a stable local Markdown file and return ``(path, digest)``."""
    if not isinstance(project_view, dict):
        return None, None
    conventions = project_view.get("conventions") or []
    procedures = project_view.get("procedures") or []
    if not conventions and not procedures:
        return None, None
    enriched = {
        **project_view,
        "procedures": _with_local_drift(procedures, workspace),
    }
    rendered, rendered_ids = format_project_view(enriched, max_chars=PROJECT_VIEW_REF_MAX_CHARS)
    if not rendered.strip():
        return None, None
    ws_label = canonical_workspace(workspace or project_view.get("workspace") or "") or "default"
    ws_hash = hashlib.sha1(ws_label.encode("utf-8")).hexdigest()[:8]
    leaf = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in Path(ws_label).name).strip("-") or "workspace"
    target_dir = hub_root(hub_dir) / "project-views"
    target_path = target_dir / f"{leaf}-{ws_hash}.md"
    body = f"# Project View ({ws_label})\n\n{rendered}\n"
    total_items = len(conventions) + len(procedures)
    if len(rendered_ids) < total_items:
        body += (
            f"\n> 注：项目视图已按 {PROJECT_VIEW_REF_MAX_CHARS} 字符上限截断"
            f"（当前展示 {len(rendered_ids)} / 共 {total_items} 条），其余请用 memory_search / memory_list 查询。\n"
        )
    all_ids = [
        str(i.get("memory_id") or i.get("id") or "")
        for i in (*conventions, *procedures)
        if isinstance(i, dict)
    ]
    digest = hashlib.sha1(
        (body + "\n" + ",".join(all_ids)).encode("utf-8")
    ).hexdigest()[:12]
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(target_dir, 0o700)
        # Windows 下另一个钩子读取旧视图时不能替换文件，按项目串行比较和写入。
        with exclusive_file(target_path.with_suffix(".lock")) if os.name == "nt" else nullcontext():
            try:
                existing = target_path.read_text(encoding="utf-8") if target_path.exists() else None
            except (OSError, UnicodeDecodeError):
                existing = None
            if existing != body:
                fd, tmp_name = tempfile.mkstemp(
                    dir=str(target_dir),
                    prefix=f".{target_path.name}.",
                    suffix=".tmp",
                )
                tmp_path = Path(tmp_name)
                try:
                    os.chmod(tmp_path, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(body)
                        fh.flush()
                    os.replace(tmp_path, target_path)
                except Exception:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
            else:
                os.chmod(target_path, 0o600)
        return str(target_path), digest
    except OSError:
        return None, digest


def _resolve_effective_cap(local: int, policy: int | None) -> int:
    """Combine local Settings cap with Hub policy cap while preserving ``0`` (unlimited)."""
    if local <= 0:
        return 0
    if policy is not None and policy > 0:
        return min(local, policy)
    return local


def build_hub_prompt_context(
    result: dict[str, Any],
    prompt: str,
    *,
    workspace: str | None = None,
    raw_excerpt_chars: int = RAW_EXCERPT_CHARS,
    same_source_excerpt_chars: int = SAME_SOURCE_EXCERPT_CHARS,
    max_chars: int | None = None,
    max_lines: int | None = None,
    procedure_full_score: float | None = None,
    seen_tokens: set[str] | None = None,
    emitted_tokens: set[str] | None = None,
    inline_project_view: bool | None = None,
    project_view_ref_path: str | None = None,
    project_view_digest: str | None = None,
) -> str:
    """Budgeted progressive-disclosure context: project view + dynamic recall + novel L0."""
    policy = result.get("inject_policy") if isinstance(result.get("inject_policy"), dict) else {}
    char_cap = HUB_INJECT_MAX_CHARS if max_chars is None else max_chars
    if max_chars is None and isinstance(policy.get("max_chars"), int):
        char_cap = policy["max_chars"]
    line_cap = HUB_INJECT_MAX_LINES if max_lines is None else max_lines
    if max_lines is None and isinstance(policy.get("max_lines"), int):
        line_cap = policy["max_lines"]
    proc_threshold = (
        PROCEDURE_FULL_SCORE if procedure_full_score is None else procedure_full_score
    )
    if procedure_full_score is None and isinstance(
        policy.get("procedure_full_score"), (int, float)
    ):
        proc_threshold = float(policy["procedure_full_score"])
    inline_view = (
        bool(policy.get("inline_project_view", False))
        if inline_project_view is None
        else bool(inline_project_view)
    )

    raw_memories = result.get("memories") or {}
    memories: dict[str, Any] = {
        k: (
            _with_local_drift(v, workspace)
            if k == "procedures" and isinstance(v, list)
            else list(v)
            if isinstance(v, list)
            else v
        )
        for k, v in raw_memories.items()
    }
    seen_set = seen_tokens or set()
    if seen_set:
        for group in ("profile", "proactive", "normal"):
            memories[group] = [
                it
                for it in (memories.get(group) or [])
                if not (
                    isinstance(it, dict)
                    and (_item_dedup_token(it, prefix="full") in seen_set)
                )
            ]
        if isinstance(memories.get("procedures"), list):
            memories["procedures"] = [
                it
                for it in memories["procedures"]
                if not (
                    isinstance(it, dict)
                    and (_item_dedup_token(it, prefix="full") in seen_set)
                )
            ]
    raw_view = result.get("project_view")
    project_view: dict[str, Any] | None = None
    view_ref_line = ""
    view_ref_token = ""
    if isinstance(raw_view, dict):
        raw_conventions = raw_view.get("conventions") or []
        raw_procedures = raw_view.get("procedures") or []
        if not inline_view and (raw_conventions or raw_procedures):
            digest = project_view_digest or hashlib.sha1(
                json.dumps(
                    [
                        [
                            (str(i.get("memory_id") or i.get("id") or ""), str(i.get("content") or ""))
                            for i in raw_conventions
                            if isinstance(i, dict)
                        ],
                        [
                            (
                                str(i.get("memory_id") or i.get("id") or ""),
                                str((i.get("procedure") or {}).get("task") or i.get("content") or ""),
                            )
                            for i in raw_procedures
                            if isinstance(i, dict)
                        ],
                    ],
                    ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()[:12]
            view_ref_token = f"pv-ref:{project_view_ref_path or ''}:{digest}"
            if view_ref_token not in seen_set:
                counts = []
                if raw_conventions:
                    counts.append(f"{len(raw_conventions)} 条约定")
                if raw_procedures:
                    counts.append(f"{len(raw_procedures)} 条流程")
                count_desc = "、".join(counts)
                if project_view_ref_path:
                    view_ref_line = (
                        f"【项目视图 Project View】本工作区有 {count_desc}，"
                        f"按需 read_file `{project_view_ref_path}` 或调用 memory_search / memory_list 查阅。"
                    )
                else:
                    view_ref_line = (
                        f"【项目视图 Project View】本工作区有 {count_desc}，"
                        "按需调用 memory_search / memory_list 查阅。"
                    )
        project_view = {
            **raw_view,
            "procedures": _with_local_drift(raw_view.get("procedures") or [], workspace),
        }
        if seen_set:
            project_view["conventions"] = [
                it
                for it in (project_view.get("conventions") or [])
                if not (
                    isinstance(it, dict)
                    and (_item_dedup_token(it, prefix="full") in seen_set)
                )
            ]
            project_view["procedures"] = [
                it
                for it in (project_view.get("procedures") or [])
                if not (
                    isinstance(it, dict)
                    and (
                        _item_dedup_token(it, prefix="proc-idx") in seen_set
                        or _item_dedup_token(it, prefix="full") in seen_set
                    )
                )
            ]

    # Decide the complete items that fit, then dedupe the project view against
    # only those survivors. Dropping a trailing recall item must put a project
    # rule back into the view; never cut a fact in the middle of its text.
    def _kept_ids(mems: dict[str, Any]) -> set[str]:
        return {
            str(it.get("memory_id") or it.get("id"))
            for group in ("profile", "proactive", "normal", "procedures")
            for it in (mems.get(group) or [])
            if isinstance(it, dict) and (it.get("memory_id") or it.get("id"))
        }

    def _within(text: str) -> bool:
        if char_cap > 0 and len(text) > char_cap:
            return False
        if line_cap > 0 and len(text.splitlines()) > line_cap:
            return False
        return True

    view_budget = 0 if not inline_view else (
        1200 if char_cap <= 0 else min(char_cap, max(int(char_cap * 0.40), 240))
    )
    working_memories = dict(memories)
    chosen_full_procs = MAX_FULL_PROCEDURES
    view_block, view_ids = "", set()
    mem_block = ""
    curated = ""
    for _ in range(64):
        round_memories = working_memories
        if seen_set and working_memories.get("procedures"):
            procs = [it for it in working_memories["procedures"] if isinstance(it, dict)]
            flags = _compact_procedure_flags(
                procs,
                procedure_full_score=proc_threshold,
                max_full_procedures=chosen_full_procs,
            )
            kept_procs = [
                it
                for it, is_compact in zip(procs, flags)
                if not (is_compact and _item_dedup_token(it, prefix="proc-idx") in seen_set)
            ]
            round_memories = {**working_memories, "procedures": kept_procs}
        if inline_view:
            view_block, view_ids = format_project_view(
                project_view,
                exclude_ids=_kept_ids(round_memories),
                max_chars=view_budget if project_view else 0,
            )
        else:
            view_block, view_ids = view_ref_line, set()
        mem_block = format_memories(
            round_memories,
            procedure_full_score=proc_threshold,
            max_full_procedures=chosen_full_procs,
        ).strip()
        curated = "\n\n".join(b for b in (view_block, mem_block) if b).strip()
        if _within(curated):
            working_memories = round_memories
            break
        if chosen_full_procs > 0:
            chosen_full_procs = 0 if chosen_full_procs == 1 else 1
            continue
        reduced = False
        for group in ("normal", "proactive", "profile", "procedures"):
            items = list(working_memories.get(group) or [])
            if items:
                working_memories = {**working_memories, group: items[:-1]}
                reduced = True
                break
        if reduced:
            continue
        if inline_view and view_block and view_budget > 0:
            nxt = len(view_block) - len(view_block.splitlines()[-1]) - 1
            if nxt < view_budget:
                view_budget = max(0, nxt)
                continue
        if not inline_view and view_ref_line:
            view_ref_line = ""
            continue
        break

    covered = covered_texts_by_source(
        working_memories,
        procedure_full_score=proc_threshold,
        max_full_procedures=chosen_full_procs,
    )
    if project_view and view_ids:
        for item in project_view.get("conventions") or []:
            mid = str(item.get("memory_id") or item.get("id") or "")
            if mid in view_ids:
                if emitted_tokens is not None:
                    tok = _item_dedup_token(item, prefix="full")
                    if tok:
                        emitted_tokens.add(tok)
                text = str(item.get("content") or "").strip()
                sids = [item.get("source_node_id"), *(item.get("source_ids") or [])]
                for sid in dict.fromkeys(str(s) for s in sids if s and text):
                    covered.setdefault(sid, []).append(text)
        for item in project_view.get("procedures") or []:
            mid = str(item.get("memory_id") or item.get("id") or "")
            if mid in view_ids:
                if emitted_tokens is not None:
                    tok = _item_dedup_token(item, prefix="proc-idx")
                    if tok:
                        emitted_tokens.add(tok)
                proc = item.get("procedure") if isinstance(item.get("procedure"), dict) else {}
                text = str(proc.get("task") or "").strip()
                sids = [item.get("source_node_id"), *(item.get("source_ids") or [])]
                for sid in dict.fromkeys(str(s) for s in sids if s and text):
                    covered.setdefault(sid, []).append(text)
    if emitted_tokens is not None:
        if not inline_view and view_block and view_ref_token:
            emitted_tokens.add(view_ref_token)
        for group in ("profile", "proactive", "normal"):
            for item in working_memories.get(group) or []:
                if isinstance(item, dict):
                    tok = _item_dedup_token(item, prefix="full")
                    if tok:
                        emitted_tokens.add(tok)
        procs = [it for it in (working_memories.get("procedures") or []) if isinstance(it, dict)]
        flags = _compact_procedure_flags(
            procs,
            procedure_full_score=proc_threshold,
            max_full_procedures=chosen_full_procs,
        )
        for item, is_compact in zip(procs, flags):
            tok = _item_dedup_token(item, prefix="proc-idx" if is_compact else "full")
            if tok:
                emitted_tokens.add(tok)

    conversations = result.get("conversations") or []
    if seen_set and conversations:
        conversations = [
            item
            for item in conversations
            if not (isinstance(item, dict) and (_item_dedup_token(item, prefix="conv") in seen_set))
        ]
    if conversations:
        turns = sorted(conversations, key=lambda item: item.get("memory_at") or 0)
        header = "历史对话（从旧到新，同一件事以最新的为准）：\n"
        rem_chars = (
            char_cap - len(curated) - (2 if curated else 0) - len(header)
            if char_cap > 0
            else raw_excerpt_chars * len(turns)
        )
        rem_lines = (
            line_cap - len(curated.splitlines()) - (2 if curated else 0)
            if line_cap > 0
            else 0
        )
        candidate_excerpts: list[str] = []
        candidate_items: list[dict[str, Any]] = []
        for item in turns:
            if rem_chars <= 40:
                break
            raw_text = str(item.get("content") or "").strip()
            if not raw_text:
                continue
            mid = str(item.get("memory_id") or "")
            retired_claims = [
                str(x) for x in (item.get("retired_claims") or []) if str(x).strip()
            ]
            active_covered = list(covered.get(mid) or [])
            if active_covered or retired_claims:
                snippet = novel_source_excerpt(
                    raw_text,
                    prompt,
                    active_covered,
                    min(same_source_excerpt_chars, max(rem_chars - 24, 0)),
                    retired_texts=retired_claims,
                )
            else:
                per_turn_cap = (
                    min(raw_excerpt_chars, max(rem_chars - 24, 0))
                    if char_cap > 0
                    else raw_excerpt_chars
                )
                snippet = source_excerpt(raw_text, prompt, [], per_turn_cap)
            if snippet.strip():
                candidate_excerpts.append(f"- {_when(item)}{snippet.strip()}")
                candidate_items.append(item)

        if candidate_excerpts:
            if char_cap > 0 or line_cap > 0:
                kept_indices: list[int] = []
                used_chars = 0
                used_lines = 0
                for idx in range(len(candidate_excerpts) - 1, -1, -1):
                    c_cost = len(candidate_excerpts[idx]) + (1 if kept_indices else 0)
                    l_cost = len(candidate_excerpts[idx].splitlines())
                    if char_cap > 0 and used_chars + c_cost > rem_chars:
                        continue
                    if line_cap > 0 and used_lines + l_cost > rem_lines:
                        continue
                    kept_indices.append(idx)
                    used_chars += c_cost
                    used_lines += l_cost
                kept_indices.reverse()
                candidate_items = [candidate_items[i] for i in kept_indices]
                candidate_excerpts = [candidate_excerpts[i] for i in kept_indices]
            if candidate_excerpts:
                if emitted_tokens is not None:
                    for item in candidate_items:
                        tok = _item_dedup_token(item, prefix="conv")
                        if tok:
                            emitted_tokens.add(tok)
                raw = "\n".join(candidate_excerpts)
                curated = f"{curated}\n\n{header}{raw}".strip()

    warnings = result.get("warnings") or []
    if warnings:
        warning_block = "\n".join(str(w) for w in warnings)
        curated = f"{curated}\n\n{warning_block}".strip()
    return curated


def _prompt_memories(
    payload: dict[str, Any], limit: int, hub_dir: str | None, source: str, prompt: str,
    workspace: str | None, settings: Settings, locator: str | None,
) -> str | None:
    """返回可注入的正文，服务端排除的工作区返回 None。"""
    async def search() -> dict[str, Any]:
        async with make_client(hub_dir) as client:
            return await client.recall(
                query=prompt, limit=limit, raw_limit=3, workspace=workspace
            )

    result = asyncio.run(search())
    if result.get("skipped") == "excluded":
        return None
    seen_tokens, state_meta = _load_hook_recall_state(hub_dir, source, payload)
    emitted_tokens: set[str] = set()
    canon_ws = canonical_workspace(workspace) or None
    pv_ref_path, pv_digest = (
        (None, None)
        if settings.hub_inline_project_view
        else _materialize_project_view_ref(result.get("project_view"), hub_dir, canon_ws)
    )
    policy = result.get("inject_policy") if isinstance(result.get("inject_policy"), dict) else {}
    policy_max = policy.get("max_chars") if isinstance(policy.get("max_chars"), int) else None
    effective_max_chars = _resolve_effective_cap(settings.hub_inject_max_chars, policy_max)
    policy_lines = policy.get("max_lines") if isinstance(policy.get("max_lines"), int) else None
    effective_max_lines = _resolve_effective_cap(settings.hub_inject_max_lines, policy_lines)
    context = build_hub_prompt_context(
        result,
        prompt,
        workspace=canon_ws,
        max_chars=effective_max_chars,
        max_lines=effective_max_lines,
        seen_tokens=seen_tokens,
        emitted_tokens=emitted_tokens,
        inline_project_view=settings.hub_inline_project_view,
        project_view_ref_path=pv_ref_path,
        project_view_digest=pv_digest,
    )
    _save_hook_recall_state(state_meta, seen_tokens, emitted_tokens)
    if locator and context:
        # 只登记实际展示的条目，不能将超出预算的候选视为本人已见。
        rows = [
            {"id": row["memory_id"], "use": row.get("use", "normal")}
            for group in ("normal", "profile", "proactive", "procedures")
            for row in (result.get("memories") or {}).get(group) or []
            if row.get("memory_id") and any(
                _item_dedup_token(row, prefix=prefix) in emitted_tokens for prefix in ("full", "proc-idx")
            )
        ]
        with CursorStore(hub_dir) as cursors:
            cursors.observe(locator, rows)
    return context


def _recall(payload: dict[str, Any], limit: int, hub_dir: str | None, source: str) -> None:
    """提交时召回一次，将本轮来源定位和记忆合并为一份宿主响应。"""
    settings = hub_settings(hub_dir)
    prompt = sanitize_text(payload.get("prompt", ""), redact=settings.redact_secrets).strip()
    workspaces = _hook_workspaces(payload)
    if not prompt or any(is_excluded_workspace(ws, settings.memhub_excluded_projects)
                         for ws in [str(Path.cwd()), *workspaces]):
        return
    locator = None
    if source in TRANSCRIPT_HOSTS:
        with _hook_errors_logged(hub_dir, f"register {source}"):
            locator = asyncio.run(register_prompt(source, payload, hub_dir))
    context = ""
    with _hook_errors_logged(hub_dir, f"recall {source}"):
        context = _prompt_memories(payload, limit, hub_dir, source, prompt,
                                   next(iter(workspaces), None), settings, locator)
    if context is None:
        return
    output: dict[str, Any] = {}
    if source == "claude-code" and settings.hub_privacy_hint:
        output["systemMessage"] = "用 <private>…</private> 排除片段；包住整条提问则不记本轮。"
    if locator:
        context = f"MemHub 本轮工具定位号 locator={locator}，仅供本轮工具使用。" + (
            f"\n{context}" if context else ""
        )
    if context:
        # 宿主回显注入内容时，定位号也要随记忆一起清除。
        context = f"<relevant-memories>\n{context}\n</relevant-memories>"
        if source in PLAIN_CONTEXT_SOURCES:
            typer.echo(context)
            return
        output.update(
            {"additional_context": context}
            if source == "cursor"
            else {"additionalContext": context}
            if source == "copilot"
            else {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": context,
                }
            }
        )
    if output:
        typer.echo(json.dumps(output, ensure_ascii=False))


def _is_prompt_event(payload: dict[str, Any]) -> bool:
    event = payload.get("hook_event_name") or payload.get("hookEventName")
    if event in ("UserPromptSubmit", "beforeSubmitPrompt", "userPromptSubmitted"):
        return True
    # Copilot's native userPromptSubmitted stdin carries prompt + sessionId without an event field.
    return event is None and "prompt" in payload


@hub_app.command("hook")
def hub_hook(
    source: str = typer.Argument(..., help=f"{' | '.join(HOOK_SOURCES)}"),
    limit: int = typer.Option(8, "--limit", help="提交提示时自动召回的记忆条数"),
    hub_dir: str | None = HubDir,
) -> None:
    """提交时自动召回并登记可用的消息来源，结束后后台采集。"""
    with _hook_errors_logged(hub_dir, f"hook {source}"):
        payload = json.loads(sys.stdin.read() or "{}")
        if _other_host(source, payload):
            return
        if _is_prompt_event(payload):
            if source in INLINE_SOURCES:
                _stash_prompt(payload, hub_dir, source)
            _recall(payload, limit, hub_dir, source)
        elif source in INLINE_SOURCES:
            _capture_inline(source, payload, hub_dir)
        else:
            _capture(source, payload, hub_dir)


@hub_app.command("recall")
def hub_recall(
    query: str = typer.Argument("", help="检索关键词（传 --source-id 时可省略）"),
    source_id: str = typer.Option(
        "",
        "--source-id",
        "-i",
        help="按 L0 来源短 ID（如 37c85fe9）直接展开完整原始对话与前后上下文",
    ),
    context_turns: int = typer.Option(
        1, "--context-turns", help="按 --source-id 展开时附带同会话前后轮数"
    ),
    span: tuple[int, int] | None = typer.Option(None, "--span", help="原话证据的码点起止位置，右端不含"),
    object_ids: list[str] | None = typer.Option(None, "--object-id", help="已选对象完整 ID，可重复"),
    limit: int = typer.Option(10, "--limit"),
    raw_limit: int = typer.Option(5, "--raw-limit"),
    workspace: str = typer.Option("", "--workspace", "-w", help="限定项目路径并返回项目约定视图"),
    json_out: bool = typer.Option(False, "--json"),
    purpose: str = typer.Option("auto", "--purpose", help="auto、本人点名 explicit 或查历史 history"),
    hub_dir: str | None = HubDir,
) -> None:
    """同时检索当前记忆和历史对话 Evidence，或按 --source-id 展开 L0 原话。"""
    target_id = source_id.strip()
    if span and not target_id:
        raise typer.BadParameter("--span 需要 --source-id")
    if not target_id and not query.strip():
        raise typer.BadParameter("请提供 query 检索词或 --source-id")
    if _excluded_at_cwd(hub_dir, workspace):
        if json_out:
            _echo({"skipped": "excluded", "memories": {}, "conversations": []})
        return

    if target_id:
        async def fetch_source() -> dict[str, Any]:
            async with make_client(hub_dir) as client:
                return await client.get_conversation(
                    target_id, context_turns=max(0, min(context_turns, CONTEXT_MAX_TURNS)),
                    **({"purpose": purpose} if purpose != "auto" else {}),
                    **({"span": span} if span else {}),
                )

        result = asyncio.run(fetch_source())
        if json_out:
            _echo(result)
            return
        lines = []
        for item in result.get("conversations") or []:
            marker = " [当前来源]" if item.get("is_anchor") else ""
            body = clip(
                item["content"].strip(),
                ANCHOR_CHARS if item.get("is_anchor") else CONVERSATION_ROW_CHARS,
            )
            lines.append(
                f"- {_when(item)}[{item.get('session_id', '')}] (L0 {item.get('source_id', '')}){marker}\n"
                f"{body}"
            )
        typer.echo("\n\n".join(lines) or "没有找到对应的原始对话。")
        return

    async def search() -> dict[str, Any]:
        async with make_client(hub_dir) as client:
            kw: dict[str, Any] = {"query": query, "limit": limit, "raw_limit": raw_limit}
            if object_ids:
                kw["context"] = {"objects": object_ids}
            if purpose != "auto":
                kw["purpose"] = purpose
            if workspace:
                kw["workspace"] = workspace
            return await client.recall(**kw)

    result = asyncio.run(search())
    if json_out:
        _echo(result)
        return
    sections = []
    if result.get("truncated"):
        sections.append("结果已截断，不能据此判断唯一或不存在。")
    if "objects" in result:
        sections.append("## 匹配对象\n" + ("\n".join(
            f"- {o['name']} [{o['id']}] {o['snippet']}（{o['basis']}）" for o in result["objects"]
        ) or "本次未返回对象依据。"))
    if result.get("links"):
        sections.append("## 关系与依据\n" + "\n".join(
            f"- {e['from_name']} → {e['relation']} → {e['to_name']}（{', '.join(e['basis'])}）"
            for e in result["links"]
        ))
    view_text, _ = format_project_view(result.get("project_view"))
    if view_text:
        sections.append(f"## 项目约定与目录\n{view_text}")
    memories = format_memories(result["memories"]).strip()
    if memories:
        sections.append(f"## 记忆\n{memories}")
        references = [
            f"- {item['memory_id']} [{item['state']} / {item['use']}] {_one_line(item['content'], 60)}"
            for group in result["memories"].values() for item in group
            if item.get("state") and (result.get("links") or item["state"] != "current" or item["use"] != "normal")
        ]
        if references:
            sections.append("## 版本与状态\n" + "\n".join(references))
    if result["conversations"]:
        sections.append(
            "## 历史对话\n"
            + "\n".join(
                f"- [{item.get('session_id', '')}] (L0 {item.get('source_id') or item['memory_id'][:8]}) "
                f"{clip(item['content'].strip(), CONVERSATION_ROW_CHARS)}"
                for item in result["conversations"]
            )
        )
    typer.echo("\n\n".join(sections) or "没有相关记忆。")


@hub_app.command("memory-get")
def hub_memory_get(
    view: str = typer.Option("exact", "--view", help="exact、current 或 history"),
    cursor: str | None = typer.Option(None, "--cursor"),
    memory_id: str = typer.Argument(..., help="记忆完整 ID 或 >=8 位前缀（如 procedure-index 中的 id）"),
    json_out: bool = typer.Option(False, "--json", help="输出完整 JSON"),
    purpose: str = typer.Option("auto", "--purpose", help="auto、本人点名 explicit 或查历史 history"),
    hub_dir: str | None = HubDir,
) -> None:
    """按记忆 ID 精确展开单条记忆的完整内容（含 procedure 完整方案、适用边界与来源）。"""
    if _excluded_at_cwd(hub_dir):
        if json_out:
            _echo({"skipped": "excluded"})
        return

    async def remote() -> dict[str, Any]:
        async with make_client(hub_dir) as client:
            if view == "exact" and purpose == "auto" and not cursor:
                return await client.get_memory(memory_id)
            return await client.get_memory(memory_id, view=view, purpose=purpose, cursor=cursor)

    item = asyncio.run(remote())
    if json_out or "memory_id" not in item:
        _echo(item)
        return
    proc = item.get("procedure")
    header = f"[{item.get('kind') or item.get('layer')}] id={item.get('memory_id')}"
    if item.get("state"):
        header += f" [{item['state']} / {item['use']}]"
    if not item.get("is_latest", True):
        header += " (历史旧版本)"
    lines = [header]
    if isinstance(proc, dict):
        lines.append(f"Task: {proc.get('task', '')}")
        lines.append(f"Solution:\n{proc.get('solution', '')}")
        if proc.get("boundary_envs"):
            lines.append(f"Boundary: {proc['boundary_envs']} (scope={proc.get('boundary_scope', 'project')})")
        if proc.get("files"):
            lines.append(f"Files: {', '.join(proc['files'])}")
    else:
        lines.append(str(item.get("content") or ""))
    src = item.get("source_node_id") or next(iter(item.get("source_ids") or []), "")
    if src:
        lines.append(f"Source: L0 {str(src)[:8]} ({src})")
    for edge in item.get("relations", []):
        lines.append(("已撤销 " if edge.get("revoked") else "关联 ") + json.dumps(
            {k: v for k, v in edge.items() if k != "revoked"}, ensure_ascii=False))
    typer.echo("\n".join(lines))


def _personal_write(
    hub_dir: str | None, mode: str, content: str, retry: str, *, wait: bool = True, **fields: Any
) -> None:
    content = sanitize_text(content, redact=hub_settings(hub_dir).redact_secrets)
    excluded = _excluded_at_cwd(hub_dir)
    if excluded or not content.strip():
        skipped = {"skipped": "excluded" if excluded else "private"}
        _echo({"result": skipped} if mode == "remember" else skipped)
        return
    if mode == "correct":
        fields["replacement"] = content

    async def submit() -> dict[str, Any]:
        async with make_client(hub_dir) as client:
            # 原号包含时间、随机消息号及目标和载荷摘要，恢复无需另存原文。
            installation = hashlib.sha256(f"{platform.node()}:{hub_root(hub_dir)}".encode()).hexdigest()[:16]
            endpoint = getattr(client, "expected_instance", None)
            fingerprint = json.dumps([endpoint, getattr(client, "expected_scope", None), installation, mode, content, fields], sort_keys=True)
            stamp = hashlib.sha256(fingerprint.encode()).hexdigest()[:24]
            request_id = retry or f"hub-cli:{int(time.time())}:{uuid.uuid4().hex}:{stamp}"
            pieces = request_id.split(":")
            if len(pieces) != 4 or pieces[0] != "hub-cli" or not pieces[1].isdigit() or pieces[3] != stamp:
                raise typer.BadParameter("请使用同一实例、原参数与原请求号恢复")
            source = {"client": "cli-" + installation, "session": "cli", "message": request_id,
                      "role": "user", "at": int(pieces[1])}
            payload = dict(request_id=request_id, source=source, mode=mode, content=content,
                           wait=wait, **fields)
            try:
                return await client.recover_write(payload) if retry else await client.write(**payload)
            except httpx.TransportError as exc:
                typer.echo(f"未确认结果，请用 write-status 查询或原命令加 --retry {request_id}", err=True)
                raise typer.Exit(1) from exc

    receipt = asyncio.run(submit())
    if mode in ("correct", "archive"):
        # 原命令行脚本读取顶层结果，新调用方仍可凭原请求号查详细回执。
        result = receipt.get("result") or {}
        receipt["success"] = result.get("outcome") == "saved"
        if receipt["success"] and mode == "correct":
            receipt["memory_id"] = result["changes"][0]["memory_id"]
    _echo(receipt)


@hub_app.command("files")
def hub_files(
    query: str = "", purpose: str = "auto", cursor: str | None = None,
    limit: int = 20, hub_dir: str | None = HubDir,
) -> None:
    """按名称、标签、专题或可见正文查找原件。"""
    if _excluded_at_cwd(hub_dir):
        _echo({"skipped": "excluded"})
        return

    async def run():
        async with make_client(hub_dir) as client:
            return await client.files(query, purpose=purpose, cursor=cursor, limit=limit)

    _echo(asyncio.run(run()))


@hub_app.command("file-get")
def hub_file_get(
    file_version: str, purpose: str = "auto", passages: bool = False,
    page: int | None = None, span: tuple[int, int] | None = None, query: str = "",
    cursor: str | None = None, output: Path | None = None, hub_dir: str | None = HubDir,
) -> None:
    """查看文件版及关联，按页段取摘录，或用 --output 明确选择原件保存位置。"""
    if _excluded_at_cwd(hub_dir):
        _echo({"skipped": "excluded"})
        return
    passages = passages or page is not None or bool(span or query or cursor)
    if output and passages:
        raise typer.BadParameter("获取片段时不能下载整份原件")

    async def run():
        async with make_client(hub_dir) as client:
            if output:
                data = await client.file_content(file_version, purpose=purpose)
                with output.open("xb") as stream:
                    stream.write(data)
                return {"path": str(output), "size": len(data)}
            return await client.file(file_version, purpose=purpose, passages=passages, page=page,
                                     span=span, query=query, cursor=cursor)

    _echo(asyncio.run(run()))


@hub_app.command("file-add")
def hub_file_add(
    path: Path = typer.Argument(..., exists=True, dir_okay=False),
    file_id: str | None = None, expected_version: str | None = None,
    tags: str = "", topic: str = "", request_id: str | None = None,
    hub_dir: str | None = HubDir,
) -> None:
    """上传指定原件。改版须同时指定 --file-id 和 --expected-version。"""
    if in_wiki_directory(path) or _excluded_at_cwd(hub_dir, str(path.resolve().parent)):
        _echo({"skipped": "excluded"})
        return
    rid = request_id or uuid.uuid4().hex

    async def run():
        async with make_client(hub_dir) as client:
            return await client.upload_file(path, request_id=rid, file_id=file_id,
                                            expected_version=expected_version, tags=tags, topic=topic)

    typer.echo(f"回执查询号 {rid}", err=True)
    _echo(asyncio.run(run()))


@hub_app.command("file-extract")
def hub_file_extract(
    file_version: str, page: int | None = None, span: tuple[int, int] | None = None,
    attach_to: str | None = None, excerpt: str | None = None,
    request_id: str | None = None, hub_dir: str | None = HubDir,
) -> None:
    """提取可读材料，指定 --attach-to 所见记忆版本时仅补证。"""
    if _excluded_at_cwd(hub_dir):
        _echo({"skipped": "excluded"})
        return
    rid = request_id or uuid.uuid4().hex
    params = dict(file_version=file_version, page=page, span=span, target=attach_to, excerpt=excerpt)

    async def run():
        async with make_client(hub_dir) as client:
            return await client.write(request_id=rid, mode="attach" if attach_to else "extract_file",
                                      wait=True, **{k: v for k, v in params.items() if v is not None})

    typer.echo(f"回执查询号 {rid}", err=True)
    _echo(asyncio.run(run()))


@hub_app.command("write-status")
def hub_write_status(request_id: str, hub_dir: str | None = HubDir) -> None:
    """按原号查询写入判定，不重新提交。"""
    if _excluded_at_cwd(hub_dir):
        _echo({"skipped": "excluded"})
        return

    async def lookup() -> dict[str, Any]:
        async with make_client(hub_dir) as client:
            return await client.write_status(request_id)

    _echo(asyncio.run(lookup()))


@hub_app.command("remember")
def hub_remember(
    content: str = typer.Argument(..., help="要长期记住的原文"),
    wait: bool = typer.Option(False, "--wait", help="等到提炼结束，默认受理后即返回请求号"),
    retry: str = typer.Option("", "--retry", help="原请求号，先查后恢复"),
    hub_dir: str | None = HubDir,
) -> None:
    """本人明确保存，按回执判断是否形成记忆。"""
    _personal_write(hub_dir, "remember", content, retry, wait=wait)


@hub_app.command("memory-list")
def hub_memory_list(
    query: str = typer.Argument("", help="可选关键词，按记忆内容子串过滤"),
    limit: int = typer.Option(50, "--limit"),
    json_out: bool = typer.Option(False, "--json", help="输出完整 JSON 行"),
    hub_dir: str | None = HubDir,
) -> None:
    """列出当前生效的记忆及 id，供 memory-update / memory-delete 使用。"""
    if _excluded_at_cwd(hub_dir):
        if json_out:
            _echo([])
        return

    async def remote() -> list[dict[str, Any]]:
        async with make_client(hub_dir) as client:
            return await getattr(client, "list_current_memories", client.list_memories)()

    rows = current_rows(asyncio.run(remote()), query=query, limit=limit)
    if json_out:
        _echo(rows)
        return
    typer.echo(
        "\n".join(
            f"{row['id']}\t{row['layer']}\t{_one_line(row['content'])}"
            for row in rows
        )
        or "没有匹配的当前记忆。"
    )


@hub_app.command("memory-update")
def hub_memory_update(
    memory_id: str = typer.Argument(..., help="memory-list 返回的 id"),
    content: str = typer.Argument(..., help="更正后的完整内容"),
    outdated: bool = typer.Option(False, "--outdated", help="本人已查明所选末版已过时"),
    receipt: bool = typer.Option(False, "--receipt", help="按本人指令记录来源并返回可恢复的详细回执"),
    retry: str = typer.Option("", "--retry", help="原请求号，先查后恢复"),
    hub_dir: str | None = HubDir,
) -> None:
    """更正一条记忆：追加新版本，旧版本保留为历史。"""
    if receipt or retry or outdated:
        _personal_write(hub_dir, "correct", content, retry, target=memory_id,
                        **({"expected_use": "outdated"} if outdated else {}))
        return
    if _excluded_at_cwd(hub_dir):
        _echo({"skipped": "excluded"})
        return

    async def remote() -> dict[str, Any]:
        async with make_client(hub_dir) as client:
            return await client.update_memory(memory_id, content)

    _echo(asyncio.run(remote()))


@hub_app.command("memory-use")
def hub_memory_use(
    memory_id: str = typer.Argument(..., help="本人所见完整版本号"),
    action: str = typer.Argument(..., help="quiet、resume、outdated 或 archive"),
    expected_use: str = typer.Option(..., "--expected-use", help="所见 use，恢复时为 quiet 或 archived"),
    retry: str = typer.Option("", "--retry"),
    hub_dir: str | None = HubDir,
) -> None:
    """按本人所见版本及用途停用、恢复、标记过时或归档。"""
    if action not in ("quiet", "resume", "outdated", "archive"):
        raise typer.BadParameter("无效的用途操作")
    _personal_write(hub_dir, action, f"memory-use {memory_id} {action}", retry,
                    target=memory_id, expected_use=expected_use)


@hub_app.command("memory-relink")
def hub_memory_relink(
    memory_id: str = typer.Argument(..., help="支持此关系的完整版本号"),
    before: str = typer.Option("null", "--before", help="所见单边 JSON，仅恢复时省略"),
    after: str = typer.Option("null", "--after", help="修正后单边 JSON，撤销时省略"),
    retry: str = typer.Option("", "--retry"),
    hub_dir: str | None = HubDir,
) -> None:
    """只修正、撤销或恢复所选版本支持的一条关联。"""
    try:
        old, new = json.loads(before), json.loads(after)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter("关联必须是单边 JSON") from exc
    if old is None and new is None:
        raise typer.BadParameter("请指定所见关联或要恢复的关联")
    _personal_write(hub_dir, "relink", f"memory-relink {memory_id}", retry,
                    target=memory_id, before=old, after=new)


@hub_app.command("archive-project")
def hub_archive_project(
    object_id: str = typer.Argument(..., help="所选项目的实体号，不是工作目录"),
    retry: str = typer.Option("", "--retry"),
    hub_dir: str | None = HubDir,
) -> None:
    """归档项目及专属条目，保留其他项目的独立记录。"""
    _personal_write(hub_dir, "archive_project", f"archive-project {object_id}", retry,
                    object_id=object_id)


@hub_app.command("memory-delete")
def hub_memory_delete(
    memory_id: str = typer.Argument(..., help="memory-list 返回的 id"),
    receipt: bool = typer.Option(False, "--receipt", help="按本人指令记录来源并返回可恢复的详细回执"),
    retry: str = typer.Option("", "--retry", help="原请求号，先查后恢复"),
    hub_dir: str | None = HubDir,
) -> None:
    """删除（归档）一条当前记忆。"""
    if receipt or retry:
        _personal_write(hub_dir, "archive", f"memory-delete {memory_id}", retry,
                        target=memory_id, expected_use="normal")
        return
    if _excluded_at_cwd(hub_dir):
        _echo({"skipped": "excluded"})
        return

    async def remote() -> dict[str, Any]:
        async with make_client(hub_dir) as client:
            return await client.delete_memory(memory_id)

    _echo(asyncio.run(remote()))


def daemon_status(root: Path) -> dict[str, Any] | None:
    """The live Core's ``/v1/hub/status``, or None when no Core answers.

    A plain sync request on purpose: ``memhub doctor`` is a sync CLI command and
    must also work from inside a running event loop (tests, notebooks), where
    ``asyncio.run`` raises.
    """
    try:
        cfg = resolve_hub_config(root, local_only=True)
    except (RuntimeError, ValueError, OSError):
        # No runtime.json or token: the Core was never started on this machine.
        return None
    try:
        response = httpx.get(
            f"{cfg.base_url}/v1/hub/status",
            headers={"Authorization": f"Bearer {cfg.api_key}"},
            timeout=5.0,
        )
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError):
        return None


def run_doctor(hub_dir: str | Path | None = None) -> dict[str, Any]:
    """Read-only diagnostic of configuration, Core, write queue, sync and host wiring.

    Nothing here starts a Core, touches the memory store or edits a host config, so
    it is safe to run while the daemon is serving. A broken ``config.yaml`` is
    reported as a failing check instead of raising, because that is exactly the
    case the command exists for.
    """
    checks: list[dict[str, Any]] = []
    root = hub_root(hub_dir)

    # 1. Model credentials and configuration.
    try:
        settings = hub_settings(root)
    except (ValueError, ValidationError) as exc:
        checks.append(
            {
                "name": "Config & keys",
                "status": "fail",
                "detail": f"~/.memhub/config.yaml is invalid: {_one_line(exc, 200)}",
                "required": True,
            }
        )
        settings = None
    else:
        missing_keys = [
            name
            for name, val in (
                ("jev_api_key", settings.jev_api_key),
                ("llm_api_key", settings.llm_api_key),
                ("embed_api_key", settings.embed_api_key),
            )
            if not (val or "").strip()
        ]
        if missing_keys:
            checks.append(
                {
                    "name": "Config & keys",
                    "status": "fail",
                    "detail": f"missing {', '.join(missing_keys)} — set in ~/.memhub/config.yaml",
                    "required": True,
                }
            )
        else:
            checks.append(
                {
                    "name": "Config & keys",
                    "status": "ok",
                    "detail": (
                        f"mode={settings.mode}, "
                        f"embed={settings.embed_model} ({settings.embed_dim}d)"
                    ),
                    "required": True,
                }
            )

    # 2. Core daemon reachability.
    remote_status = daemon_status(root)

    rt = runtime_status(root)
    if remote_status is not None:
        base_url = (rt or {}).get("base_url", "http://127.0.0.1:8765")
        current = (remote_status.get("memories") or {}).get("current", 0)
        checks.append(
            {
                "name": "Core daemon",
                "status": "ok",
                "detail": f"healthy at {base_url} ({current} current memories)",
                "required": True,
            }
        )
    else:
        checks.append(
            {
                "name": "Core daemon",
                "status": "fail",
                "detail": "not reachable — run `memhub install-service` or `memhub serve`",
                "required": True,
            }
        )

    # 3. Write queue health.
    writes = (remote_status or {}).get("writes") or {}
    failed = int(writes.get("failed", 0))
    last_err = writes.get("last_error")
    if failed > 0:
        checks.append(
            {
                "name": "Write queue",
                "status": "warn",
                "detail": (
                    f"{failed} failed write(s)"
                    + (f" ({last_err})" if last_err else "")
                    + " — run `memhub retry`"
                ),
                "required": False,
            }
        )
    elif remote_status is not None:
        checks.append(
            {
                "name": "Write queue",
                "status": "ok",
                "detail": (
                    f"done={writes.get('done', 0)}, "
                    f"pending={writes.get('pending', 0)}, failed=0"
                ),
                "required": False,
            }
        )

    # 3b. A single slow recall is informative, not a store health warning.
    if remote_status is not None:
        recall = remote_status.get("recall") or {}
        sample_seconds = recall.get("sample_seconds", {})
        emitted = False
        for key, label in (
            ("warm", "Recall warm"),
            ("after_write", "Recall after write"),
            ("cold", "Recall cold"),
            ("embedding", "Recall embedding"),
        ):
            values = sample_seconds.get(key, [])
            if not values:
                continue
            emitted = True
            recent = values[-RECALL_WARN_WINDOW:]
            slow = sum(seconds > RECALL_WARN_SECONDS for seconds in recent)
            warn = slow >= RECALL_WARN_COUNT
            detail = (
                f"last {values[-1]:.2f}s; median {median(values):.2f}s "
                f"({len(values)} in last {recall['window_seconds'] // 60}m)"
            )
            if warn:
                detail += (
                    f"; {slow}/{len(recent)} recent samples > {RECALL_WARN_SECONDS:g}s"
                )
            checks.append(
                {
                    "name": label,
                    "status": "warn" if warn else "ok",
                    "detail": detail,
                    "required": False,
                }
            )
        if not emitted:
            checks.append({
                "name": "Recall latency", "status": "ok",
                "detail": "no recent samples", "required": False,
            })

    # Optional single-host capture is not a global health signal: a healthy or
    # disabled watcher stays out of doctor; only a broken one earns a line.
    dsh_capture = ((remote_status or {}).get("capture") or {}).get("dsh") or {}
    dsh_error = dsh_capture.get("last_error")
    if dsh_error or dsh_capture.get("state") == "failed":
        checks.append({
            "name": "DSH capture", "status": "warn",
            "detail": f"{dsh_capture.get('mode', 'watch')} "
                      f"({dsh_capture.get('state', 'failed')})"
                      + (f"; {dsh_error}" if dsh_error else ""),
            "required": False,
        })

    # 4. Sync configuration and status.
    try:
        sync_cfg = load_sync_config(root)
        sync_cfg_error = None
    except (ValueError, KeyError, TypeError) as exc:
        sync_cfg = None
        sync_cfg_error = f"{type(exc).__name__}: {exc}"
    if sync_cfg_error is not None:
        checks.append(
            {
                "name": "Sync target",
                "status": "fail",
                "detail": (
                    f"hub.json is invalid ({_one_line(sync_cfg_error, 160)}) — "
                    "inventory the old Hub before import"
                ),
                "required": False,
            }
        )
    elif sync_cfg is None:
        checks.append(
            {
                "name": "Sync target",
                "status": "ok",
                "detail": "disabled (local only)",
                "required": False,
            }
        )
    else:
        sync_info = (remote_status or {}).get("sync") or {}
        sync_err = sync_info.get("last_error")
        checks.append(
            {
                "name": "Sync target",
                "status": "warn" if sync_err else "ok",
                "detail": (
                    f"{sync_cfg.kind} ({sync_cfg.target}) — error: {sync_err} — run `memhub sync`"
                    if sync_err
                    else f"{sync_cfg.kind} ({sync_cfg.target})"
                ),
                "required": False,
            }
        )

    # 5. Detected AI hosts and wiring status.
    detected = hub_hosts.detect_installed_hosts()
    h_status = hub_hosts.hosts_status()
    broken = [h for h in detected if h_status[h].get("error")]
    if broken:
        checks.append(
            {
                "name": "Host configs",
                "status": "warn",
                "detail": "; ".join(
                    f"{h}: {_one_line(h_status[h]['error'], 120)}" for h in broken
                )
                + " — fix the file, then run `memhub install-host`",
                "required": False,
            }
        )
    wired = [
        h
        for h in detected
        if h_status[h]["skill"]
        and h_status[h]["mcp"] in (True, None)
        and h_status[h]["hooks"] in (True, None)
    ]
    unwired = [h for h in detected if h not in wired]
    if not detected:
        checks.append(
            {
                "name": "Detected hosts",
                "status": "ok",
                "detail": "no supported AI hosts detected on this machine",
                "required": False,
            }
        )
    elif unwired:
        checks.append(
            {
                "name": "Detected hosts",
                "status": "warn",
                "detail": (
                    f"{len(wired)}/{len(detected)} wired; "
                    f"unwired: {', '.join(unwired)} — run `memhub install-host`"
                ),
                "required": False,
            }
        )
    else:
        checks.append(
            {
                "name": "Detected hosts",
                "status": "ok",
                "detail": f"{len(wired)}/{len(detected)} wired",
                "required": False,
            }
        )

    if wired:
        native_conflicts = hub_hosts.hosts_native_memory_conflicts(wired)
        if native_conflicts:
            checks.append(
                {
                    "name": "Native memory",
                    "status": "warn",
                    "detail": "; ".join(
                        f"{h}: {msg}" for h, msg in native_conflicts.items()
                    )
                    + " — run `memhub install-host --exclusive`",
                    "required": False,
                }
            )

    ok = not any(c["required"] and c["status"] == "fail" for c in checks)
    return {
        "ok": ok,
        "hub_dir": str(root),
        "checks": checks,
        "detected_hosts": detected,
        "wired_hosts": wired,
    }


@hub_app.command("doctor")
def hub_doctor(
    json_out: bool = typer.Option(False, "--json", help="输出结构化 JSON 诊断报告"),
    hub_dir: str | None = HubDir,
) -> None:
    """只读诊断：检查配置密钥、本机 Core、写入队列、跨端同步与已安装宿主工具接入状态。"""
    report = run_doctor(hub_dir)
    if json_out:
        _echo(report)
    else:
        icons = {"ok": "✓", "warn": "!", "fail": "✗"}
        typer.echo("memhub doctor\n")
        for check in report["checks"]:
            icon = icons.get(check["status"], "?")
            typer.echo(f"  {icon} {check['name']:<18} {check['detail']}")
        typer.echo("")
        if report["ok"]:
            typer.echo("All required checks passed.")
        else:
            typer.echo("Required check(s) failed — see remediation above.")
    if not report["ok"]:
        raise typer.Exit(code=1)
