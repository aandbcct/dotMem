# MemHub：跨 AI 工具共享你的个人记忆

在 Cursor 里交代过的偏好，Codex 并不知道；在 Claude Code 里定下的规范，到了 Hermes 又要重新说明。

**MemHub 让你的 AI 工具共享一份个人记忆。** 记忆是你的长期资产，不被任何单一工具锁定，每次开口都从懂你开始。

```text
 Claude Code  Codex  Cursor  Hermes  Agentica  CodeBuddy  OpenCode  WorkBuddy  Kimi  DeepSeek Harness  Trae  ZCode  Qoder  Copilot  Kiro  Cline  Pi  OpenClaw
      \         \      |       |        |          |         /         /
       ───────────────────────────  MemHub  ───────────────────────────
                                      │
                         你的个人记忆（多台电脑直连同一 Hub）
```

## 你会得到什么

- **说一次，处处生效**：在一个工具里提过的偏好、规范和项目背景，其他工具可按需查询。
- **本机发现**：工具自动发现本机的记忆服务，不用填地址，也不用复制密钥。
- **不拖慢工作**：对话先存下来立刻返回，整理在后台进行。
- **历史不浪费**：已有的会话记录一键导入，第一天就"懂你"。
- **数据归你**：默认只存在你的电脑上；多台电脑可通过可信客户端直连同一个实例。

当前支持：**Claude Code、Codex、Cursor、Hermes、Agentica、CodeBuddy、OpenCode、WorkBuddy、Kimi（kimi-cli / kimi-code）、DeepSeek Harness、Trae、ZCode、Qoder、GitHub Copilot、AWS Kiro、Cline、Pi、OpenClaw**。更多工具正在接入，见 [Roadmap](https://github.com/shibing624/memhub#roadmap)。

## 三步开始

1. 按[服务部署与直连](memhub-server.md)安装本仓、配置模型并启动 Hub。远端客户端无需再起服务。
2. 在宿主继承相同客户端设置、项目环境已激活的终端中按需接入。
3. 仅在需要导入选定工具的既有会话时运行 `scan`。

```bash
# 2. 按需接入你本机正在用的 AI 工具（卸载用 memhub uninstall-host <工具名>）
#    不带参数时会自动探测本机已安装的工具，只接入它们：
memhub install-host
memhub install-host claude-code
memhub install-host codex
memhub install-host cursor
# 如希望由 memhub 独占长期记忆，避免与宿主内置记忆双写和重复注入，可加 --exclusive：
memhub install-host --exclusive
# 支持：claude-code | codex | cursor | agentica | hermes | codebuddy | opencode | workbuddy | kimi-cli | kimi-code | dsh | trae | zcode | qoder | copilot | kiro | cline | pi | openclaw
# 也可以一键接入全部：memhub install-host all

# 3.（可选）导入过去的对话历史
memhub scan --source claude-code   # 或 --source all 导入全部
```

然后就可以问了：

```bash
memhub recall "我之前做过哪些技术选择"
memhub status
memhub ui        # 在浏览器里按项目浏览、搜索、编辑、删除记忆
```

> 自启服务不继承 shell 环境变量，模型 API key 请写在 `~/.memhub/config.yaml`。

## 本机记忆管理页（`memhub ui`）

在终端运行：

```bash
memhub ui
```

会在浏览器打开 `http://127.0.0.1:8765/ui`（页面由本机已经在跑的 Core 提供，无需额外安装；访问令牌放在 URL 的 `#` 片段里，不进服务端日志）。

![memhub ui 记忆管理页](public/ui-mem.png)

- **按主线浏览**：左栏按**项目**（从工程经验的 `workspace_id` 自动推导，同段对话的原文与事实自动继承同一项目）和**类型**（工程经验 / 事实 / 画像 / 待办意图 / 原始对话）筛选；勾选「显示历史版本」可查看已被取代或删除的旧版本。
- **搜索**：顶部输入框边打字边按关键字过滤正文；按回车调用本机 Core 的混合检索（语义 + BM25）。
- **查看详情与溯源**：点开卡片可查看完整方案、涉及文件、适用条件、版本演化链（旧 → 新），以及它最初来自哪段原始对话。
- **编辑与删除**：
  - 点「编辑」保存后会**重新计算向量**、生成一个新的当前版本（旧版本保留在历史里），其他客户端下次查询时可见。
  - 点「删除」会将当前版本归档退役（历史仍保留）。

## 记忆保留与规模

**没有批量清理命令。** 记忆是长期资产，Core 不会因为条数、正文长度、句子格式
或存放时间自动删除任何记录；`memhub doctor` 也只按实测召回延迟告警，不按
「库太大 / 噪声太多」提示清理。曾经试过的 `purge-noise`（按正文、年龄和全库去重
物理删除）已经撤回：这类启发式无法判断一条记忆以后是否有用，物理删除不可逆。

写多了只影响检索时延，不会触发自动删除。要调整内容，用逐条操作：

- 点「编辑」改正一条，会追加新版本，旧版本留在历史里。
- 点「删除」把当前版本归档退役（`is_latest=False`），历史仍可勾选
  「显示历史版本」查看；归档不是物理删除，条目仍在库里。
- `memhub scan` 导入的原始对话（`L0_RAW`）按隐私规则净化后保留，是事实与工程经验的
  溯源依据，也支持 `conversation_search` 回看原话。

## 多台电脑共用一份记忆

只有一个 Hub 持有当前档案。其他客户端按[部署说明](memhub-server.md)配置服务地址、密钥和完整实例号。初次连接核实身份后，所有读取、写入、取证都发往同一实例。

- 提问时，支持定位的钩子只登记本轮出处，不再无条件注入旧记忆。由模型按需使用 Hub MCP 查询。不能核实本人明确指令或所见版本时，不得据工具参数更正、限制或归档。
- 支持采集的工具在轮末异步提交；手动扫描沿用各客户端自己的游标。服务不可达时保留扫描进度。使用 `scan --raw-only` 可先留原话，之后通过 `memhub extract` 补提炼。
- `pending` 或 `running` 只表示已受理。用 `memhub write-status <请求号>` 核实最终结果，确认 `done` 且 `saved` 后再说明保存成功。不能把未决、跳过或更正冲突当成成功。
- 仅本人点名时用 `memhub recall "查询" --purpose explicit`，明确查历史才用 `--purpose history`。普通查询默认按自动用途过滤。更正和归档须使用所见版本，过期时先重查。

## 常用命令

`install-host` 给每个宿主写入的 skill 叫 `memhub-recall`，模板在仓库的 `memhub/skills/memhub-recall/SKILL.md`。
要直接用 SDK（`MemoryClient`、REST、自建 MCP）的开发者，另有一份 `memhub/skills/memhub-sdk/SKILL.md`，需要手动安装。

| 想做什么 | 命令 |
|---|---|
| 自动探测并接入本机已安装的 AI 工具 | `memhub install-host`（或 `memhub install-host cursor` 指定单个，`all` 接入全部） |
| 取消接入 | `memhub uninstall-host cursor` |
| 只导入某个工具的历史 | `memhub scan --source codex` |
| 快速导入、稍后再整理 | `memhub scan --source all --raw-only`，之后 `memhub extract` |
| 按 L0 来源短 ID 展开完整原话与前后上下文 | `memhub recall --source-id 37c85fe9` |
| 诊断配置、Core、写入队列、召回耗时与宿主接入状态 | `memhub doctor` |
| 重试失败的整理任务 | `memhub retry` |
| 查看、搜索、编辑、删除记忆 | `memhub ui` |
| 重启前台 Core | 停止后沿原目录再执行 `memhub serve` |
| 卸载开机自启服务（停止 Core） | `memhub uninstall-service` |

## 隐私：什么会被记住，什么不会

- **片段**：`<private>...</private>` 包住的内容在自动采集发给 Core 前剥离。标签外的提问和回答照常保存：

  ```
  我的数据库密码是 <private>hunter2</private>，连接串是 postgres://db:5432/app
  ```

  标签内的 `hunter2` 丢弃，标签外的连接串入库。未闭合的 `<private>` 会丢弃其后全部内容。**标签只保护包住的内容，不会自动擦除回答或工具输出里对它的复述。** 如果整轮都不应留下记录，请用下面的整轮模式。

- **整轮（MemHub 扩展）**：把整条提问包成 `<private>不想被记录的提问</private>`，本轮不会写入 MemHub，包括回答、工具记录和派生的工程经验。有公开提问文本的同一轮仍按片段处理。该轮不会触发 MemHub 的提问 Hook 注入；已在会话中的上下文不变。Claude Code 的普通提问会在界面显示用法提示，可设 `hub_privacy_hint: false` 关闭。

- **目录或项目**：在本机配置里列出不使用 MemHub 的目录，再重启 Core：

  ```yaml
  # ~/.memhub/config.yaml
  memhub_excluded_projects: "~/Documents/Private/**,/tmp/scratch,remote:example/client-acme"
  ```

  也可通过环境变量 `MEMHUB_MEMHUB_EXCLUDED_PROJECTS` 设置，值同样为逗号分隔的规则。

  普通路径包含自身和子目录；glob 的 `*` 不跨目录，`**` 跨目录。匹配时也检查 Git 项目根及 `remote:组织/仓库`，便于覆盖同仓库的多个 checkout。命中后，Hook 不注入任何 MemHub 内容（含全局画像和用法提示），自动监听、手动扫描均跳过该目录的已完成轮次并推进游标，取消排除不会补录已经跳过的轮次。

  `memhub recall`、`memhub remember` 及其他记忆 CLI 命令会检查当前目录；MCP 检查进程工作目录、宿主提供的 MCP roots 和工具可选的 `workspace`。宿主若既没提供项目路径也没从项目目录启动，MemHub 无法识别该目录；此时应显式提供 `workspace`，或不要在该宿主启用 MemHub。OpenCode 需重新运行 `memhub install-host opencode` 才会更新已有插件。

  这些规则**不改宿主自己的会话日志、不删除既有记忆**，也不是对 SDK 直写、无来源目录的管理 API 或 `/ui` 设置权限。如需避免其他设备采集该项目，每台设备都应配置排除。

- **敏感信息**：不要提交凭据。采集和写入会清除可识别的密钥和内联图片，但并非所有秘密都能自动识别。请用上述隐私标记或排除整个项目。

## 如何卸载

如果不再需要 MemHub 后台服务或某个工具的自动接入，可以按需卸载（**不会删除 `~/.memhub/` 下的本地记忆库和配置文件**）：

```bash
# 1. 停止并移除开机自启的 Hub Core 服务
#    macOS：launchctl unload 并删除 ~/Library/LaunchAgents/com.memhub.hub.plist
#    Linux：systemctl --user disable --now 并删除 ~/.config/systemd/user/memhub-hub.service
memhub uninstall-service

# 2. 移除写入各 AI 工具的 MCP、Skill 和 Hook（恢复原配置文件，保留原有注释）
memhub uninstall-host all          # 或只卸载某一个：memhub uninstall-host agentica
```

远端客户端退出时移除其连接环境变量。停止前台服务可按 Ctrl+C。保留档案和完整备份。

## 运行细节

`memhub install-host` 安装 Hub MCP、Skill 以及宿主支持的采集钩子。MCP 入口是安装时的项目解释器加 `-m memhub.hub.mcp`；独立的 `memhub-mcp` 使用单独的 SDK 存储。首次改写宿主配置时保留备份，卸载时不会自动恢复 `--exclusive` 关闭的宿主内置记忆开关。

前台服务默认模式由配置决定。采用 `memhub serve --mode dual` 时，原有后台归纳沿用 `--digest-every` 设定。使用 `--digest-every 0` 可关闭定期归纳。
