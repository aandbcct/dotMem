# -*- coding: utf-8 -*-
"""Async HTTP client for the single-writer MemHub Core."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from memhub.hub.config import resolve_hub_config
from memhub.hub.redact import sanitize_text


class HubClient:
    """Thin bearer-authenticated client; it never opens the memory store."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 120,
    ) -> None:
        if not api_key:
            raise ValueError(
                "Hub API key missing: start local `memhub serve` or `memhub install-service`"
            )
        self.expected_instance: str | None = None
        self._connected = False
        self.base_url = base_url.rstrip("/")
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            transport=transport,
        )

    @classmethod
    def from_config(
        cls,
        hub_dir: str | Path | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        local_only: bool = False,
    ) -> HubClient:
        cfg = resolve_hub_config(hub_dir, local_only=local_only)
        client = cls(base_url=cfg.base_url, api_key=cfg.api_key, transport=transport)
        client.expected_instance = cfg.instance_id
        client.expected_scope = {"app_id": cfg.app_id, "user_id": "default", "agent_id": ""}
        return client

    async def __aenter__(self) -> HubClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def _request(self, method: str, path: str, *, binary: bool = False, **kwargs: Any) -> Any:
        if self.expected_instance is not None and not self._connected and path != "/v1/hub/identity":
            await self.identity()
        try:
            response = await self._http.request(method, path, **kwargs)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403) or exc.response.status_code >= 500:
                self._connected = False
            raise
        except httpx.TransportError:
            self._connected = False
            raise
        return response.content if binary else response.json()

    async def identity(self) -> dict[str, Any]:
        data = await self._request("GET", "/v1/hub/identity")
        if self.expected_instance is not None:
            self._connected = False
            if (data.get("instance_id") != self.expected_instance
                    or data.get("scope") != self.expected_scope):
                raise RuntimeError("Hub 实例或个人分区不符")
            capabilities = data.get("capabilities")
            if not isinstance(capabilities, list) or "shared_memory" not in capabilities:
                raise RuntimeError("Hub 尚未启用共享记忆")
            self._connected = True
        return data

    async def write(
        self,
        *,
        content: str = "",
        messages: list[dict] | None = None,
        session_id: str = "",
        memory_at: int | None = None,
        request_id: str,
        raw_only: bool = False,
        wait: bool = False,
        workspace_id: str | None = None,
        branch: str | None = None,
        tool_signals: list[dict] | None = None,
        assistant_models: list[str] | None = None,
        **operation: Any,
    ) -> dict[str, Any]:
        """Submit evidence. Returns once it is durable in the Core (a receipt with
        status ``pending``); ``wait=True`` instead blocks until it is processed."""
        body: dict[str, Any] = {
            "content": content,
            "messages": messages,
            "session_id": session_id,
            "memory_at": memory_at,
            "request_id": request_id,
            "raw_only": raw_only,
            "wait": wait,
            "workspace_id": workspace_id,
            "branch": branch,
        }
        if operation:
            body = {key: value for key, value in body.items() if value is not None and value != ""}
            body.update(operation)
        if tool_signals is not None:
            body["tool_signals"] = tool_signals
        if assistant_models is not None:
            body["assistant_models"] = assistant_models
        return await self._request("POST", "/v1/hub/writes", json=body)

    async def upload_file(
        self, path: Path, *, request_id: str, file_id: str | None = None,
        expected_version: str | None = None, tags: str = "", topic: str = "",
    ) -> dict:
        """只打开本人选定的客户端文件。服务端只接收文件名与字节。"""
        fields = dict(request_id=request_id, file_id=file_id, expected_version=expected_version,
                      tags=tags, topic=topic)
        with path.open("rb") as stream:
            return await self._request("POST", "/v1/hub/files", files={"file": (path.name, stream)},
                                       data={k: v for k, v in fields.items() if v})

    async def files(self, query: str = "", *, purpose: str = "auto", limit: int = 20,
                    cursor: str | None = None) -> dict:
        params = {"query": query, "purpose": purpose, "limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        return await self._request("GET", "/v1/hub/files", params=params)

    async def file(self, file_version: str, *, purpose: str = "auto", passages: bool = False,
                   page: int | None = None, span: tuple[int, int] | None = None,
                   query: str = "", cursor: str | None = None) -> dict:
        path = "/v1/hub/files/" + quote(file_version, safe="")
        params = {"purpose": purpose}
        if passages:
            path += "/passages"
            if page is not None:
                params["page"] = page
            if span:
                params.update(start=span[0], end=span[1])
            if query:
                params["query"] = query
            if cursor is not None:
                params["cursor"] = cursor
        return await self._request("GET", path, params=params)

    async def file_content(self, file_version: str, *, purpose: str) -> bytes:
        path = "/v1/hub/files/" + quote(file_version, safe="") + "/content"
        return await self._request("GET", path, params={"purpose": purpose}, binary=True)

    async def write_status(self, request_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/v1/hub/writes/{quote(request_id, safe='')}")

    async def recover_write(self, payload: dict[str, Any]) -> dict[str, Any]:
        """仅在受控恢复时调用一次。调用方须已核对原请求归属。"""
        try:
            receipt = await self.write_status(payload["request_id"])
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
        else:
            if receipt["status"] != "failed" or not receipt.get("retryable"):
                return receipt
        return await self.write(**payload)

    async def extract_raw(self) -> dict[str, Any]:
        """Queue extraction for every write that was stored raw-only."""
        return await self._request("POST", "/v1/hub/extract")

    async def retry_failed(self) -> dict[str, Any]:
        return await self._request("POST", "/v1/hub/retry")

    async def get_memory(
        self, memory_id: str, *, view: str = "exact", purpose: str = "auto",
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Fetch one Hub memory by full ID or unique >=8-char prefix (for expanding index entries)."""
        path = f"/v1/hub/memories/{quote(memory_id.strip(), safe='')}"
        params = {}
        if view != "exact":
            params["view"] = view
        if purpose != "auto":
            params["purpose"] = purpose
        if cursor:
            params["cursor"] = cursor
        return await self._request("GET", path, params=params)

    async def recall(
        self,
        *,
        query: str,
        limit: int = 10,
        raw_limit: int = 5,
        procedure_limit: int = 3,
        workspace: str | None = None,
        purpose: str = "auto",
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/v1/hub/recall",
            json={
                "query": sanitize_text(query),
                **({"context": context} if context is not None else {}),
                "purpose": purpose,
                "limit": limit,
                "raw_limit": raw_limit,
                "procedure_limit": procedure_limit,
                "workspace": workspace,
            },
        )

    async def get_conversation(
        self, source_id: str, *, context_turns: int = 1, purpose: str = "auto",
        span: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """Fetch an L0_RAW dialogue by full ID or 8-char prefix, plus neighboring turns."""
        path = f"/v1/hub/conversations/{quote(source_id.strip(), safe='')}"
        params = {"context_turns": context_turns, "purpose": purpose}
        if span is not None:
            params.update(start=span[0], end=span[1])
        return await self._request("GET", path, params=params)

    async def status(self) -> dict[str, Any]:
        return await self._request("GET", "/v1/hub/status")

    async def list_memories(self) -> list[dict[str, Any]]:
        """All versions of the personal scope, newest first (browse rows)."""
        return (await self._request("GET", "/v1/hub/memories"))["memories"]

    async def list_current_memories(self) -> list[dict[str, Any]]:
        """按自动用途过滤后才把内容交给工具。"""
        return (await self._request("GET", "/v1/hub/memories", params={"purpose": "auto"}))["memories"]

    async def update_memory(self, memory_id: str, content: str) -> dict[str, Any]:
        """Replace one current memory with a corrected version; history is kept."""
        path = f"/v1/hub/memories/{quote(memory_id, safe='')}"
        return await self._request("PUT", path, json={"content": content})

    async def delete_memory(self, memory_id: str) -> dict[str, Any]:
        """Retire one current memory; the version stays in the history."""
        path = f"/v1/hub/memories/{quote(memory_id, safe='')}"
        return await self._request("DELETE", path)

    async def sync(self, *, compact: bool = False) -> dict[str, Any]:
        """Replicate with the sync target now and return the cycle's counts.

        ``compact`` also folds the target's log into a snapshot (digester only).
        """
        return await self._request(
            "POST", "/v1/hub/sync", params={"compact": "true"} if compact else None
        )

    async def relay(self, method: str, path: str, body: Any = None) -> Any:
        """Forward one Core API call (``memhub relay``: sync over ssh)."""
        return await self._request(method, path, json=body)

    async def aclose(self) -> None:
        await self._http.aclose()

