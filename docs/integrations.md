# 生态集成

memhub 可以接进你已经在用的 Agent 框架和 AI 工具。接入同一 Hub 的可信客户端可跨工具共享个人档案。独立 SDK、独立 MCP 和框架插件使用各自配置的存储，不能直写 Hub 数据目录。

| 你在用 | 推荐方式 | 效果 |
|---|---|---|
| Claude Code、Codex、Cursor、Hermes、Agentica、CodeBuddy、OpenCode、WorkBuddy、Kimi、DeepSeek Harness、Trae、ZCode、Qoder、Copilot、Kiro、Cline、Pi、OpenClaw 中的几个 | [MemHub](memhub.md) | 一条命令接入全部，跨工具共享记忆 |
| Agentica 框架开发 Agent | `MemHubWorkspace` | Agent 自动召回、自动保存长期记忆 |
| Claude Code（不用 MemHub） | `memhub-hook` | 提问前自动带出相关记忆，会话结束自动保存 |
| Hermes / OpenClaw | 记忆插件 | 被动注入记忆，后台异步写入 |
| 支持 MCP 的工具 | `memhub-mcp` | 工具按需调用记忆读写，见 [MCP 接入](mcp_integration.md) |

---

## 各集成的接入代码

### Agentica

#### 方式一：Agentica CLI（Hub MCP + Hook）

按[部署说明](memhub-server.md)安装本仓并启动或直连一个个人 Hub。激活客户端环境后执行：

```bash
memhub install-host agentica
memhub scan --source agentica  # 可选，仅导入已授权的历史会话
```

安装器提供 Hub MCP 查询和采集钩子。查询由模型按需发起，提问阶段不会无条件注入召回结果。已完成轮次在后台提交到同一 Hub。撤销接入用 `memhub uninstall-host agentica`。

#### 方式二：Agentica Python SDK（`MemHubWorkspace`）

用 Agentica 框架在代码里构建自定义 Agent 时，可用 `MemHubWorkspace` 适配器：

```bash
pip install "memhub[agentica]"
```

```python
from agentica import Agent
from memhub.integrations.agentica import MemHubMemory

mem = MemHubMemory(user_id="alice")
agent = Agent(workspace=mem.as_workspace(workspace_dir=".agentica"), enable_long_term_memory=True)
```

`MemHubWorkspace` 只接管语义长期记忆。`AGENTS.md`、`USER.md`、skills 等文件型上下文仍由原生 Workspace 管理。内置的 `save_memory` / `search_memory` 工具会转到 memhub。

### Claude Code Hook

在 Claude Code 的 hooks 配置里注册两条命令：

| Hook | 命令 | 作用 |
|---|---|---|
| `UserPromptSubmit` | `memhub-hook search` | 搜索相关记忆，以 `additionalContext` 注入 |
| `Stop` | `memhub-hook ingest` | 把本轮对话写入记忆 |

需要设置环境变量 `MEMHUB_USER_ID`。可选 `MEMHUB_MODE`（`system1` / `dual`）、`MEMHUB_STORAGE_DIR` 和 `MEMHUB_AGENT_ID`（默认 `claude-code`）。Hook 失败只记日志，不会阻断会话。

使用 MemHub 时不需要手动配置，`memhub install-host claude-code` 会自动装好。

### Hermes / OpenClaw

`MemHubHermesProvider` 和 `MemHubOpenClawProvider` 实现两边的 MemoryProvider 契约：对话前 prefetch 注入记忆，对话后 `sync_turn` 异步写入。设置了 `MEMHUB_USER_ID` 时插件才会启用。

### 统一的记忆注入格式

所有集成注入的记忆块都由同一个格式化器生成，包在 `<relevant-memories>` 标签里，所以不同宿主看到的上下文结构一致。
