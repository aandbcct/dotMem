<p align="center">
  <a href="https://github.com/shibing624/memhub">
    <img src="https://raw.githubusercontent.com/shibing624/memhub/main/docs/public/logo.png" height="120" alt="memhub Logo" />
  </a>
</p>

# memhub

**多个 Agent 共用一份个人记忆；当场记下事实，事后看出规律。**

- 🔗 **跨工具记忆中枢（Hub）**：[MemHub](memhub.md) 让 Claude Code、Codex、Cursor、Agentica、Hermes、CodeBuddy、OpenCode、WorkBuddy、Kimi、DeepSeek Harness、Trae、ZCode、Qoder、Copilot、Kiro、Cline、Pi、OpenClaw 18 种工具读写同一份本地记忆，支持 `memhub ui` 可视化管理与跨设备直连（[多端直连](memhub-server.md)）。
- 🏆 **生产实测与基准领先**：在线上广告客服两周 A/B 实验中，满意回复率从 64.2% 提至 **72.8%（+13.4%）**、过期引用降低 **79.8%**、人工转接率降低 **9.2%**，同步读中位仅 **38 ms**（P95 92 ms）；在 540 题跨天业务基准 **Ad-MemBench** 上完整率 **93.70%**、过期率仅 **0.46%**；在全量 **LoCoMo（80.84%）**、**LongMemEval-S（88.20%）** 与 **PersonaMem-v2（51.24%）** 上全面第一。详见 [评测与论文实验](https://github.com/shibing624/memhub/blob/main/docs/benchmarks.md) 与 [技术论文 PDF](https://github.com/shibing624/memhub/blob/main/docs/public/Versioned-memory.pdf)（已上传 arXiv，待正式挂出）。
- 🧠 **快慢双系统**：System 1 在对话时实时记住你的事实、偏好和状态变化（旧说法自动保留在历史链）；System 2 在后台跨多次对话归纳你的长期习惯与行事风格。
- 🛠️ **工程排障自动沉淀**：编码会话自动把「问题 → 根因与方案 → 涉及文件」提炼为可复用的工程经验，下次遇到类似问题直接带出。

## 从哪里开始

| 我想… | 看这里 |
|---|---|
| 让我常用的 AI 工具共享记忆（含 `memhub ui` 与跨电脑直连） | [MemHub](memhub.md) · [多端直连](memhub-server.md) |
| 给自己的 Agent / 应用加长期记忆（含 Coding 经验） | [安装](https://github.com/shibing624/memhub/blob/main/docs/getting-started/installation.md) → [快速开始](https://github.com/shibing624/memhub/blob/main/docs/getting-started/quickstart.md) |
| 接入 Agentica、Claude Code、Hermes 等框架 | [生态集成](integrations.md) |
| 通过 MCP 或 REST 接入 | [MCP / REST](https://github.com/shibing624/memhub/blob/main/docs/mcp_integration.md) |
| 看线上 A/B、Ad-MemBench 与公开基准数据 | [评测与论文实验](https://github.com/shibing624/memhub/blob/main/docs/benchmarks.md) · [论文 PDF](https://github.com/shibing624/memhub/blob/main/docs/public/Versioned-memory.pdf) |

## 接入本机 AI 工具

按[部署说明](memhub-server.md)从本仓安装并启动一个 Hub，或直连同一已有实例。激活客户端环境后执行：

```bash
memhub install-host codex
memhub recall "青禾进度"
memhub ui
```

独立 SDK 使用自己的数据目录，不能直写 Hub 档案。

## 三行 Python SDK

```bash
pip install memhub
```

```python
from memhub import SyncMemoryClient

with SyncMemoryClient() as memory:
    memory.add(content="我住在上海，最近开始不吃辣了。", user_id="alice")
    res = memory.search(query="给 alice 推荐一家餐厅", user_id="alice")
```

---

## 可选阅读

使用和接入不用看下面这些。想了解底层原理时再读：

1. [架构说明](https://github.com/shibing624/memhub/blob/main/docs/architecture.md)：SDK 与 Hub、CLI、REST、MCP、Skill 的关系，以及存储层
2. [四层记忆](https://github.com/shibing624/memhub/blob/main/docs/memory_layers.md)：L0 原文、L1 事实与工程经验、L2 画像、L3 推导
3. [写入决策设计](https://github.com/shibing624/memhub/blob/main/docs/jev-memory-design.md)：决策模型的动作与关系、版本链、并发与恢复
4. [技术论文（arXiv pending）](https://github.com/shibing624/memhub/blob/main/docs/public/Versioned-memory.pdf)：*Remembering What Still Holds: Versioned Long-Term Memory for Chat Agents in Deployed Advertising Support*
