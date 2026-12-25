# -*- coding: utf-8 -*-
"""
@author:XuMing(xuming624@qq.com)
@description: agentica 集成层。

agentica 的 ``Agent`` 通过 ``workspace`` 对象消费长期记忆，核心协议方法：
- ``get_context_prompt()`` / ``get_frozen_context()`` : 文件型上下文（AGENTS.md /
  PERSONA.md / USER.md 等）
- ``get_relevant_memories(query, limit, already_surfaced)`` : 注入 system prompt 的
  事实召回
- ``get_relevant_experiences(query, limit)`` : 经验召回
- ``save_memory(content)`` / ``write_memory_entry(...)`` : 记忆写入（被内置
  ``BuiltinMemoryTool`` 调用）

本模块提供两层接入：

1. ``MemHubMemory`` —— 继承 ``MemoryBackend`` 的 agentica 记忆模块，暴露
   ``add_messages`` / ``retrieve``（对齐 docs/skill 约定），并可经 ``as_workspace()``
   生成直接喂给 ``Agent`` 的 workspace。
2. ``MemHubWorkspace`` —— 组合一个原生 agentica ``Workspace``（承接文件型上下文 /
   skills / USER.md），仅把「语义记忆」相关方法覆盖为调用 memhub ``MemoryClient``。
   于是直接 ``Agent(workspace=MemHubWorkspace(...))`` 即可，无需改动 agentica 框架代码。

agentica 是可选依赖：本模块在 import 时不强制要求它已安装，仅在真正构建
``MemHubWorkspace`` 时才懒加载。
"""
from __future__ import annotations

import logging
from typing import Any, List, Optional

from memhub.integrations._base import MemoryBackend

logger = logging.getLogger("memhub.integrations.agentica")


def _ensure_agentica():
    """懒加载 agentica 的可选依赖；缺失时给出清晰的报错。"""
    try:
        from agentica.memory.models import MemoryEntry
        from agentica.workspace import Workspace

        return Workspace, MemoryEntry
    except Exception as exc:  # agentica 未安装
        raise RuntimeError(
            "agentica is required for the Workspace adapter. "
            "Install it with `pip install agentica` or `pip install 'memhub[agentica]'`."
        ) from exc


class MemHubMemory(MemoryBackend):
    """agentica 长期记忆模块：基于 memhub 的 MemoryClient。

    两种用法：

    1) 手动把召回结果注入 agentica Agent 的 system prompt::

           mem = get_backend("agentica", user_id="u1")
           ctx = await mem.retrieve("用户偏好什么咖啡？", user_id="u1")
           await agent.aprint_response("...", context=ctx)

    2) 作为 Agent 的原生长期记忆（自动注入 + 自动保存）::

           ws = mem.as_workspace(workspace_dir=".agentica")
           agent = Agent(workspace=ws, enable_long_term_memory=True)
    """

    def __init__(
        self,
        *,
        user_id: str = "",
        agent_id: str = "",
        app_id: Optional[str] = None,
        settings: Optional[Any] = None,
        client: Optional[Any] = None,
        storage_dir: Optional[str] = None,
        mode: Optional[str] = None,
        embed: Optional[Any] = None,
        llm: Optional[Any] = None,
    ) -> None:
        super().__init__(
            settings=settings,
            client=client,
            storage_dir=storage_dir,
            mode=mode,
            embed=embed,
            llm=llm,
        )
        self._user_id = user_id
        self._agent_id = agent_id
        self._app_id = app_id

    async def add_messages(
        self,
        messages: list,
        *,
        user_id: Optional[str] = None,
        app_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        session_id: str = "",
        memory_at: Optional[int] = None,
    ) -> Any:
        """把一轮多轮对话存为记忆（支持 agentica 的 ChatMessage / dict 列表）。"""
        uid = user_id or self._user_id
        if not uid:
            raise ValueError("user_id is required (pass explicitly or set on the backend)")
        return await self.add(
            content="",
            messages=messages,
            user_id=uid,
            app_id=app_id or self._app_id,
            agent_id=agent_id or self._agent_id,
            session_id=session_id,
            memory_at=memory_at,
        )

    async def retrieve(
        self,
        query: str,
        *,
        user_id: Optional[str] = None,
        limit: int = 5,
        min_score: float = 0.4,
        profile_limit: int = -1,
        profile_min_score: float = 0.3,
        intention_limit: int = 0,
        max_chars: int = 2000,
    ) -> str:
        """检索并把相关记忆格式化为 <relevant-memories> 注入块。"""
        uid = user_id or self._user_id
        if not uid:
            raise ValueError("user_id is required (pass explicitly or set on the backend)")
        return await self.render_context(
            query=query,
            user_id=uid,
            limit=limit,
            min_score=min_score,
            profile_limit=profile_limit,
            profile_min_score=profile_min_score,
            intention_limit=intention_limit,
            max_chars=max_chars,
        )

    def as_workspace(
        self,
        *,
        workspace_dir: Optional[str] = None,
        config: Optional[Any] = None,
        agent_id: Optional[str] = None,
        app_id: Optional[str] = None,
        max_recall: int = 5,
        min_score: float = 0.4,
        profile_limit: int = -1,
        profile_min_score: float = 0.3,
        intention_limit: int = 0,
        use_experiences: bool = False,
        frozen_memory: Optional[str] = None,
    ) -> "MemHubWorkspace":
        """生成可直接传给 ``Agent(workspace=...)`` 的 Workspace 适配器。"""
        return MemHubWorkspace(
            self,
            workspace_dir=workspace_dir,
            config=config,
            user_id=self._user_id,
            agent_id=agent_id or self._agent_id,
            app_id=app_id or self._app_id,
            max_recall=max_recall,
            min_score=min_score,
            profile_limit=profile_limit,
            profile_min_score=profile_min_score,
            intention_limit=intention_limit,
            use_experiences=use_experiences,
            frozen_memory=frozen_memory,
        )


class MemHubWorkspace:
    """agentica ``Workspace`` 协议适配器：用 memhub 承接语义长期记忆。

    组合一个原生 agentica ``Workspace``（负责 AGENTS.md / PERSONA.md / USER.md /
    skills 等文件型上下文），仅重写与「语义记忆」相关的几个方法，使其调用 memhub
    的 ``MemoryClient``。对 ``Agent`` 而言它与原生 ``Workspace`` 完全等价，因此
    ``Agent(workspace=MemHubWorkspace(...))`` 即可启用 memhub 作为长期记忆后端。

    内置的 ``BuiltinMemoryTool``（``save_memory`` / ``search_memory``）也会被一并接管：
    - ``save_memory`` / ``write_memory_entry`` → ``MemoryClient.add``
    - ``search_memory`` → 返回最近一次 system-prompt 召回的 memhub 结果
    """

    def __init__(
        self,
        backend_or_client: Any,
        *,
        workspace_dir: Optional[str] = None,
        config: Optional[Any] = None,
        user_id: Optional[str] = None,
        agent_id: str = "",
        app_id: Optional[str] = None,
        max_recall: int = 5,
        min_score: float = 0.4,
        profile_limit: int = -1,
        profile_min_score: float = 0.3,
        intention_limit: int = 0,
        use_experiences: bool = False,
        frozen_memory: Optional[str] = None,
    ) -> None:
        Workspace, _ = _ensure_agentica()
        if isinstance(backend_or_client, MemoryBackend):
            self._backend = backend_or_client
        else:
            self._backend = MemoryBackend(client=backend_or_client)

        self._user_id = user_id
        self._agent_id = agent_id
        self._app_id = app_id
        self._max_recall = max_recall
        self._min_score = min_score
        self._profile_limit = profile_limit
        self._profile_min_score = profile_min_score
        self._intention_limit = intention_limit
        self._use_experiences = use_experiences
        self._frozen_memory = frozen_memory
        self._last_recall: list = []

        # 文件型上下文 / skills / USER.md 仍由原生 Workspace 负责
        self._ws = Workspace(
            path=workspace_dir,
            user_id=user_id,
            config=config,
        )

    # ---- 身份 / 路径（转发或直读） -----------------------------------------
    @property
    def user_id(self) -> Optional[str]:
        return self._user_id or self._ws.user_id

    @property
    def path(self):
        return self._ws.path

    # ---- 语义记忆：覆盖原生 Workspace 方法 ---------------------------------
    async def get_relevant_memories(
        self, query: str = "", limit: int = 5, already_surfaced: Optional[list] = None
    ) -> str:
        query = query.strip()
        if not query:
            return ""
        surfaced: set[str] = set()
        if already_surfaced:
            for item in already_surfaced:
                if isinstance(item, (tuple, list)) and len(item) > 1:
                    surfaced.add((item[1] or "").strip())

        items = await self._search(query, limit)
        kept = [m for m in items if (m.content or "").strip() not in surfaced]
        self._last_recall = self._build_entries(kept)
        return self._format_recall(kept, query, header="## Memory")

    async def get_relevant_experiences(
        self, query: str = "", limit: int = 5, session_id: Optional[str] = None
    ) -> str:
        # 会话号用于原生快照，MemHub 的长期记忆仍按用户和应用跨会话检索。
        if not self._use_experiences or not query:
            return ""
        items = await self._search(query, limit)
        self._last_recall = self._build_entries(items)
        return self._format_recall(items, query, header="## Experience")

    async def save_memory(self, content: str, long_term: bool = False) -> Any:
        return await self._backend.add(
            content=content,
            user_id=self.user_id,
            app_id=self._app_id,
            agent_id=self._agent_id,
        )

    async def write_memory_entry(
        self,
        title: str,
        content: str,
        memory_type: str = "project",
        description: str = "",
        *,
        source: str = "verified",
        evidence_refs: Optional[List[str]] = None,
        origin_work_dir: Optional[str] = None,
    ) -> str:
        """Persist an entry through memhub while keeping the native Workspace signature.

        ``sync_to_global_agent_md`` used to live here as a positional parameter, which both
        widened the public surface and shifted ``source`` / ``evidence_refs`` for every
        caller typed against the native protocol. Those two parameters are still accepted
        and are deliberately not forwarded to :meth:`MemoryClient.add`: the memory index
        maintained by the composed native workspace keeps its own (path, source, evidence)
        bookkeeping, and injecting raw evidence text into the stored memory would pollute
        the fact layer it exists to feed.
        """
        del source, evidence_refs, origin_work_dir
        res = await self._backend.add(
            content=content,
            user_id=self.user_id,
            app_id=self._app_id,
            agent_id=self._agent_id,
        )
        memory_id = res.memory_id if res is not None else None
        return memory_id or f"memhub://{title}"

    def get_frozen_memory(self) -> Optional[str]:
        return self._frozen_memory

    def set_frozen_memory(self, text: Optional[str]) -> None:
        self._frozen_memory = text

    # ---- 让内置 search_memory 工具也能返回 memhub 结果 -------------------
    def _collect_searchable_memory_entries(self) -> list:
        return self._last_recall

    def compute_relevance_score(self, query: str, content: str) -> float:
        # 最近一次召回已由 memhub 完成语义排序；此处直接放行，交给工具排序。
        return 1.0

    # ---- 内部辅助 ----------------------------------------------------------
    async def _search(self, query: str, limit: int) -> list:
        result = await self._backend.search(
            query=query,
            user_id=self.user_id,
            app_ids=[self._app_id] if self._app_id else None,
            agent_ids=[self._agent_id] if self._agent_id else None,
            limit=limit,
            min_score=self._min_score,
            profile_limit=self._profile_limit,
            profile_min_score=self._profile_min_score,
            intention_limit=self._intention_limit,
        )
        return result.memories.flatten(limit=limit)

    def _build_entries(self, items: list) -> list:
        _, MemoryEntry = _ensure_agentica()
        entries = []
        for m in items:
            mid = m.memory_id or ""
            entries.append(
                MemoryEntry(
                    name=mid or m.category,
                    description=(m.content or "")[:80],
                    content=m.content or "",
                    memory_type="project",
                    file_path=f"memhub://{mid}" if mid else "",
                )
            )
        return entries

    @staticmethod
    def _format_recall(items: list, query: str, *, header: str) -> str:
        if not items:
            return ""
        bullets = "\n".join(f"- {(m.content or '').strip()}" for m in items)
        return f"Relevant memories for {query}:\n{header}\n{bullets}"

    # ---- 原生 Workspace 文件型 / 工具型协议：显式转发给组合的原生 Workspace ----
    # 不依赖 __getattr__：明确列出 agentica Workspace 的全部公开接口，覆盖
    # Agent / BuiltinMemoryTool / gateway / hooks / handoff / skill_tool 的调用点。
    # 语义记忆相关方法（get_relevant_memories / get_relevant_experiences /
    # save_memory / write_memory_entry / get_frozen_memory / set_frozen_memory /
    # compute_relevance_score）已在上方覆盖为调用 memhub，不在此转发。
    def sanitize_user_id(self, user_id: Optional[str]) -> str:
        return self._ws.sanitize_user_id(user_id)

    def set_user(self, user_id: Optional[str]) -> None:
        self._ws.set_user(user_id)

    def initialize(self) -> bool:
        """Forward to the native workspace.

        The native ``initialize`` no longer takes a ``force`` flag (the workspace-root
        AGENTS.md template it governed was removed upstream), so passing one raised
        ``TypeError`` at call time.
        """
        return self._ws.initialize()

    def exists(self) -> bool:
        return self._ws.exists()

    async def read_file_async(self, filename: str) -> Optional[str]:
        return await self._ws.read_file_async(filename)

    def read_file(self, filename: str) -> Optional[str]:
        return self._ws.read_file(filename)

    def write_file(self, filename: str, content: str) -> None:
        self._ws.write_file(filename, content)

    def append_file(self, filename: str, content: str) -> None:
        self._ws.append_file(filename, content)

    async def get_context_prompt(self) -> str:
        return await self._ws.get_context_prompt()

    def context_text(self) -> str:
        return self._ws.context_text()

    def refresh_context_snapshot(self) -> None:
        self._ws.refresh_context_snapshot()

    def agents_md_chain(self) -> str:
        return self._ws.agents_md_chain()

    def agents_md_digest(self) -> str:
        return self._ws.agents_md_digest()

    async def freeze_snapshots(
        self, query: str = "", experience_limit: int = 3, session_id: Optional[str] = None
    ) -> None:
        # 旧版工作区只接受 query，普通调用保留原来的参数形式。
        if session_id is None and experience_limit == 3:
            await self._ws.freeze_snapshots(query=query)
        else:
            await self._ws.freeze_snapshots(
                query=query, experience_limit=experience_limit, session_id=session_id
            )

    def get_frozen_context(self) -> Optional[str]:
        return self._ws.get_frozen_context()

    def get_user_learning_reports_dir(self):
        return self._ws.get_user_learning_reports_dir()

    def get_git_context(self, max_status_lines: int = 30) -> Optional[str]:
        return self._ws.get_git_context(max_status_lines=max_status_lines)

    async def sync_memories_to_global_agent_md(self, limit: int = 30) -> str:
        return await self._ws.sync_memories_to_global_agent_md(limit=limit)

    def list_memory_candidates(self) -> list:
        return self._ws.list_memory_candidates()

    async def promote_memory_candidate(
        self,
        filename: str,
    ):
        """Forward to the native workspace (native takes ``filename`` only)."""
        return await self._ws.promote_memory_candidate(filename)

    def reject_memory_candidate(self, filename: str) -> bool:
        return self._ws.reject_memory_candidate(filename)

    def get_skills_dir(self):
        return self._ws.get_skills_dir()

    def list_files(self) -> dict:
        return self._ws.list_files()

    def get_all_memory_files(self) -> list:
        return self._ws.get_all_memory_files()

    # ---- 记忆索引 / AGENTS.md 用户配置：原生 Workspace 已实现，直接转发 ----
    def list_memory_index_entries(self) -> list:
        return self._ws.list_memory_index_entries()

    async def get_memory_index_prompt(self) -> str:
        return await self._ws.get_memory_index_prompt()

    def user_agent_md_path(self):
        return self._ws.user_agent_md_path()

    def memory_index_path(self):
        return self._ws.memory_index_path()

    def get_user_memory_dir(self):
        return self._ws.get_user_memory_dir()

    async def read_memory_entry(self, filename: str) -> tuple[str, str]:
        return await self._ws.read_memory_entry(filename)

    async def read_memory_body(self, filename: str) -> str:
        return await self._ws.read_memory_body(filename)

    async def delete_memory_entry(self, filename: str) -> bool:
        return await self._ws.delete_memory_entry(filename)

    def read_user_agents_md(self) -> str:
        return self._ws.read_user_agents_md()

    def write_user_agents_md(self, content: str):
        return self._ws.write_user_agents_md(content)

    def get_frozen_experiences(self, session_id: Optional[str] = None) -> Optional[str]:
        if session_id is None:
            return self._ws.get_frozen_experiences()
        return self._ws.get_frozen_experiences(session_id=session_id)

    def search_memory(self, query: str, limit: int = 5, min_score: float = 0.1) -> list:
        return self._ws.search_memory(query=query, limit=limit, min_score=min_score)

    def clear_daily_memory(self, keep_days: int = 7) -> None:
        self._ws.clear_daily_memory(keep_days=keep_days)

    async def archive_conversation(
        self, messages: list, session_id: Optional[str] = None
    ) -> str:
        return await self._ws.archive_conversation(messages, session_id=session_id)

    def search_conversations(
        self, query: str, limit: int = 10, max_files: Optional[int] = None
    ) -> list:
        return self._ws.search_conversations(
            query=query, limit=limit, max_files=max_files
        )

    def get_conversation_files(self, max_files: Optional[int] = None) -> list:
        return self._ws.get_conversation_files(max_files=max_files)

    async def write_memory(self, content: str, to_daily: bool = True):
        return await self._ws.write_memory(content, to_daily=to_daily)

    def get_experience_event_store(self):
        return self._ws.get_experience_event_store()

    def get_compiled_experience_store(self):
        return self._ws.get_compiled_experience_store()

    def list_users(self) -> list:
        return self._ws.list_users()

    def get_user_info(self, user_id: Optional[str] = None) -> dict:
        return self._ws.get_user_info(user_id=user_id)

    def delete_user(self, user_id: str, confirm: bool = False) -> bool:
        return self._ws.delete_user(user_id, confirm=confirm)

    @property
    def config(self):
        return self._ws.config


def get_agentica_memory_backend(
    *,
    client: Optional[Any] = None,
    settings: Optional[Any] = None,
    storage_dir: Optional[str] = None,
    mode: Optional[str] = None,
    embed: Optional[Any] = None,
    llm: Optional[Any] = None,
    workspace_dir: Optional[str] = None,
    config: Optional[Any] = None,
    user_id: Optional[str] = None,
    agent_id: str = "",
    app_id: Optional[str] = None,
    max_recall: int = 5,
    min_score: float = 0.4,
    profile_limit: int = -1,
    profile_min_score: float = 0.3,
    intention_limit: int = 0,
    use_experiences: bool = False,
    frozen_memory: Optional[str] = None,
) -> MemHubWorkspace:
    """构建可直接传给 ``Agent(workspace=...)`` 的 memhub Workspace 适配器。

    可传入一个已构造好的 ``MemoryClient``（``client=``），或用 ``settings=`` /
    ``storage_dir=`` / ``mode=`` / ``embed=`` / ``llm=`` 现场构建。
    """
    backend = MemHubMemory(
        user_id=user_id or "",
        agent_id=agent_id,
        app_id=app_id,
        settings=settings,
        client=client,
        storage_dir=storage_dir,
        mode=mode,
        embed=embed,
        llm=llm,
    )
    return backend.as_workspace(
        workspace_dir=workspace_dir,
        config=config,
        agent_id=agent_id or None,
        app_id=app_id,
        max_recall=max_recall,
        min_score=min_score,
        profile_limit=profile_limit,
        profile_min_score=profile_min_score,
        intention_limit=intention_limit,
        use_experiences=use_experiences,
        frozen_memory=frozen_memory,
    )


# 别名：与 get_backend("agentica") 互补，语义更明确。
build_agentica_workspace = get_agentica_memory_backend
