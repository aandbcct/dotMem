# 多设备同步

**本仓支持两种跨设备用法。** 下文的 `connect` 让每台设备读写本机 Hub，再交换基础记忆。要让多个客户端直接读写一份完整档案，请看[多客户端连接](#多客户端连接)。首次使用本仓请先看[首次启动](#首次启动)。

同步包含已入库的原话、事实、画像、方法、向量、版本变更及删除标记。两端都运行本仓版本时，增量和快照也保留按事实查版本及过滤原话所需的区间。设备离线时可能各自更新，其他设备在同步后才看到变化。同步目标应由本人独占，能接触目标的人可能读到原话和已归档的历史。

文件和解析页留在导入它们的 Hub。其他设备可以查到由材料提炼的记忆，但取原件时需连接保存它的 Hub。完整关系索引、专题配置和写入回执不保证跨库一致。不要用同步目录代替整库冷备，也不要让旧版程序参与需要遵守停用和归档限制的同步组。

每台电脑都有一份**完整的本地记忆**。检索只查本机：你每次输入提示词，`memhub hook` 都在本机几十毫秒内返回，断网、合盖刚唤醒都不受影响。电脑之间交换的是**变更日志**：已经裁决好的记忆版本、原始 Evidence 和它们的向量。接收方直接写进本地库，不调用任何模型。

```text
 笔记本                                      台式机
 Claude Code / Codex ── 本机 Core ── 本地库    本地库 ── 本机 Core ── Cursor / Hermes
                          │                     │
                          └── 变更日志 ──▶ 同步目标 ◀── 变更日志 ──┘
                    （iCloud 文件夹 / git 仓库 / 服务器上的 Core）
```

## 选哪种同步方式

| 你的情况 | 用法 | 需要什么 |
|---|---|---|
| **推荐**：有 GitHub / GitLab 账号 | `memhub connect git <仓库地址>` | 一个**私有**空仓库，本机 `git` 能免密推送 |
| 几台电脑都登录了同一个网盘 | `memhub connect dir <文件夹>` | iCloud Drive、Dropbox、OneDrive、坚果云、Syncthing、NAS 挂载……任何会自动同步的文件夹 |
| 有一台常开的服务器 | `memhub connect ssh user@server` | 服务器上跑着 `memhub install-service`，SSH 免密登录 |
| 服务器已经有 HTTPS 反代 | `memhub connect http https://... --api-key ...` | 服务器 Core 的 `runtime-token` |

只需要选一种。每台电脑都执行同一条 `connect`，连到同一个目标。

S3 / R2、Cloudflare D1 这类对象存储没有内置：普通用户不会去配 AccessKey 和 Bucket，有这个能力的人用 git 或服务器更简单；把对象存储挂成本地目录（rclone mount 之类）后，也可以直接当 `dir` 用。

## 开始

每台电脑上（先完成 [MemHub 三步开始](memhub.md#三步开始)）：

```bash
# 方式一（推荐）：私有 git 仓库
memhub connect git git@github.com:you/my-vibecoding-memory.git

# 方式二：macOS iCloud Drive 等同步文件夹
memhub connect dir "~/Library/Mobile Documents/com~apple~CloudDocs/memhub"

# 方式三：服务器上的 Core（每次同步是一条 ssh 命令，不常驻隧道）
memhub connect ssh user@your-server
```

`connect` 先访问一次目标确认可用，把配置写进本机 `~/.memhub/hub.json`（权限 `0600`），然后让本机 Core 立刻同步一次。之后 Core 自动同步：

- 本机写入一轮对话之后（几秒内合并成一次）；
- 每 5 分钟一次；
- 检索时发现上次拉取已超过 1 分钟，就在后台拉一次。**这次检索不等它**，新记忆在下一次检索出现。

```bash
memhub sync      # 立刻同步一次，返回 pushed / received / applied / pending
memhub status    # sync 字段：目标、上次时间、上次结果、上次错误、本机是否负责归纳
memhub disconnect  # 停止同步；本机记忆和同步目标上的数据都保留
```

已经用了一段时间、本机已有记忆的电脑，第一次 `connect` 时会把已有的记忆也发出去。

## 私有 Git 仓库（`connect git`，推荐开发者）

不需要任何云服务器，用一个 GitHub / GitLab **私有仓库**就能在多台开发机之间同步，同时作为个人记忆的云端冷备：

```bash
# 1. 创建一个私有空仓库（用 gh CLI 或在 GitHub 网页上新建 Private 仓库）
gh repo create my-vibecoding-memory --private

# 2. 在第一台电脑上接入工具并关联该仓库（确保本机 git 能免密 push）
memhub install-service
memhub install-host agentica   # 或 claude-code / codex / all
memhub connect git git@github.com:<你的用户名>/my-vibecoding-memory.git

# 3. 验证同步状态
memhub status
```

工作原理与多机接入：

- Core 在 `~/.memhub/sync-git/` 下维护该仓库的本地克隆（`main` 分支）。
- 同步只读写 `manifest.json`、`log/<origin>/<seq>.json` 和 `snapshot/`。每台电脑拥有独立的 `origin` UUID，**只往自己的子目录追加新文件**，因此多台电脑并发 `git pull --rebase` + `git push` 不会在日志文件上冲突。
- 仓库里可以另外放 `README.md`、`memory/<项目>.md` 看板或生成脚本（如 GitHub Actions 自动把同步日志渲染成按项目分类的 Markdown 页面）。这些文件不会被导入记忆库，也不会被检索到；同步提交也不会改它们。注意：**不要在 GitHub 上直接手改 Markdown 或 JSON 来修改记忆**（改文字需要重新计算向量并追加版本链），要修改或删除记忆请在本机运行 `memhub ui`。
- `~/.memhub/config.yaml`（含你的 API key）**不会**进入这个仓库。日志文件里是记忆正文、元数据和向量。
- 在第二台电脑上，装好 `memhub`、配好 `~/.memhub/config.yaml` 并启动 `install-service` 后，执行**完全相同**的一行 `memhub connect git git@github.com:<你的用户名>/my-vibecoding-memory.git`，即刻拉回全部记忆与向量。

## 服务器（`connect ssh` / `connect http`）

服务器上就是一台普通的 MemHub：

```bash
pip install "memhub[all]"
memhub install-service
sudo loginctl enable-linger "$USER"   # Linux：SSH 断开后服务继续运行
```

`connect ssh` 的每次同步是一条 `ssh user@server memhub relay ...` 命令，由服务器的 CLI 转给它本机的 Core，用完即断。所以：

- SSH 要能免密登录（key 或 agent）。非默认端口用 `--ssh-arg=-p --ssh-arg=2222`。
- 服务器上 `memhub` 不在 `PATH` 里时，用 `--remote-command /path/to/venv/bin/memhub`。
- Core 仍只监听服务器的 `127.0.0.1`，不开放任何端口。
- 笔记本合盖、换网络都没关系：下一次同步重新 ssh，失败就等下一次，本机记忆照常可用。

已有 HTTPS 反代（Caddy、Nginx、Cloudflare Tunnel）时用 `connect http`：

```bash
memhub connect http https://mem.example.com --api-key "$(ssh user@server 'cat ~/.memhub/runtime-token')"
```

明文 `http://` 只允许 loopback 地址。

## 谁来归纳（dual 模式）

System 2 的 `digest()` 用 LLM 从多条事实归纳 L3。两台电脑各自归纳同一批事实会得到两套不同的 schema，所以**同一组设备只有一台归纳**，其余的接收它的结果：

- `ssh` / `http`：服务器归纳。服务器要配好模型，并且模型地址要**从服务器能访问到**（只在办公内网可达的网关，放到公网服务器上会调不通）。
- `dir` / `git`：第一台同步的电脑归纳，记在同步目标的 `manifest.json`（`digester` 字段）。这台电脑要以 `dual` 模式运行。`memhub status` 的 `sync.digests_here` 显示本机是否负责。

抽取和 JEV 裁决仍然在写入那台电脑上做：在哪台电脑上聊，就由哪台电脑的模型配置处理。

## 两台电脑同时改了同一条记忆

离线时两台电脑可能各自把同一条记忆更新成不同的新版本。同步后的结果在每台电脑上都一样，按下面的规则合并：

- 旧版本被任意一边取代，它就不再是当前版本；`superseded_by` 记下两边的新版本；
- 两个新版本都保留为当前版本，检索时都可能出现，各自带着来源；
- 在一台电脑上删除的记忆，同步后在所有电脑上都删除，不会被另一台带回来；
- 其它字段以最后收到的修改为准。

同步不会丢记忆，最坏的情况是同一件事出现两个当前版本。之后再聊到这件事时，JEV 裁决会看到这两个版本，可以把它们合成一个。

## 要求与限制

- 同步目标上是你的全部记忆原文。git 仓库必须是私有的；网盘目录不要共享给别人。
- 游标（`cursors.db`）在每台电脑本地，各自只采集本机的会话。
- 同步目标的大小跟着当前记忆走，不随写入次数累积：向量以 float16 传输；负责 digest 的设备在日志累积到 400 条后折叠成 `snapshot/state-<epoch>.json`，也可以用 `memhub sync --compact` 手动触发。`git` 目标会用新的根提交强推替换历史，**不要在这个仓库的 `main` 上保留需要长期留存的手工提交历史**；脚本、README 这类文件本身会保留在新根提交里，其它设备下次同步时自动跟随。

## 首次启动

在本仓根目录用 Python 3.11+ 的项目虚拟环境安装本仓版本。下例使用一个**首次创建的空档案目录**，请将它与源码、模型配置、Wiki 和宿主会话分开。下次启动沿用同一目录。先按下表配置服务端模型。

Linux：

```bash
.venv/bin/python -m pip install ".[api,cli,mcp]"
export MEMHUB_HUB_DIR="$HOME/personal-hub"
.venv/bin/memhub serve --mode system1
```

Windows PowerShell：

```powershell
.venv\Scripts\python.exe -m pip install ".[api,cli,mcp]"
$env:MEMHUB_HUB_DIR = Join-Path $HOME 'personal-hub'
.venv\Scripts\memhub.exe serve --mode system1
```

前台服务默认监听 `127.0.0.1:8765`。用另一终端激活同一环境，设置相同的 `MEMHUB_HUB_DIR`，不要设置客户端的远端三项变量。服务在目录中生成 `instance-id`、`runtime-token`，运行期间通过 `runtime.json` 发布地址。本人本机无须复制密钥。Windows 支持前台服务和后台采集，登录服务只适用于已有的 Linux systemd 用户服务或 macOS LaunchAgent。登录服务的环境须单独配置。

| 仅在服务端设置 | 内容 |
|---|---|
| `MEMHUB_LLM_BASE_URL`、`MEMHUB_LLM_MODEL`、`MEMHUB_LLM_API_KEY` | 对话提炼服务的 OpenAI 兼容根地址、模型和密钥 |
| `MEMHUB_EMBED_BASE_URL`、`MEMHUB_EMBED_MODEL`、`MEMHUB_EMBED_DIM`、`MEMHUB_EMBED_API_KEY` | 嵌入服务、模型、输出维数和密钥，已有库保持原模型与维数 |
| `MEMHUB_JEV_ENDPOINT`、`MEMHUB_JEV_MODEL`、`MEMHUB_JEV_API_KEY` | 写入裁决服务的完整接口地址（含 `/v1/systemone`）、模型和密钥 |
| `MEMHUB_WIKI_DIR`（可选） | 专用的已存在生成目录，单独授权写入。省略则不导出 |

模型默认可能连接外部服务。使用本地模型时三组均应明确指定本地地址，容器里使用能从容器访问的地址。不要把模型密钥交给连接 Hub 的客户端。服务端配置也可放在档案目录外，由 `MEMHUB_CONFIG_FILE` 指定。数据目录及备份包含私人原文和服务凭据，应限制访问。

## 多客户端连接

Hub 是 dotMem 自带的服务入口，负责接收客户端请求、管理队列、采集和同步。服务运行时独占档案，其他工具通过接口接入。远端设备只需客户端，服务不可达时不会自动切换到本机库。

**停服后用 Python 直接管理同一份档案**　先确认 Hub 已退出。将 SDK 的 `storage_dir` 指向该档案根目录下已有的 `store`，沿用原模型配置、应用和用户，默认个人用户为 `default`。根目录的 `shared-memory.json` 标识目录格式与实例，实际互斥由 `hub.lock` 负责。使用结束务必在 `finally` 中调用 `await client.aclose()`，再启动 Hub。停服不等于断网，提炼和向量化仍会使用 SDK 配置的模型。

普通查询遵守停用和归档限制。本人维护时可用 `get`、`list(user_id="default", include_history=True)` 或 `search_conversation` 追溯存档。更正保留事实身份和适用的项目关联，不沿用旧证据。删除和确认后的批量删除均为归档，后者按应用、用户和 Agent 分组提交。直接写库不经过 HTTP 队列，不触发实时同步和专题发布。独立 SDK 库的原有用法不变。

`connect http` 只交换变更日志。下面的环境变量让普通客户端把读写请求直接发到远端。两者可同时使用，`connect`、`disconnect`、`sync`、`relay` 始终操作本机 Hub。

在每个远端可信宿主启动 CLI、MCP 或钩子之前，同时提供下列环境变量。以宿主实际启动进程继承的环境为准。外部网络使用受保护的 HTTPS 反代，明文 HTTP 限于本机或隔离内网。

```text
MEMHUB_HUB_URL=https://hub.example.org
MEMHUB_HUB_API_KEY=<同一服务的 runtime-token>
MEMHUB_HUB_INSTANCE_ID=<同一服务的 instance-id>
MEMHUB_DEFAULT_APP_ID=default
MEMHUB_REDACT_SECRETS=true
```

采集端设置 `MEMHUB_REDACT_SECRETS=true`，可在 Hook 暂存和发送前清理可识别的凭据。

前三项缺一即拒绝。地址不带 `/v1/hub`。默认个人分区为 app_id 和 user_id 均为 default、agent_id 为空。首次连接用 Bearer 查询 `GET /v1/hub/identity`，确认实例、分区及 `capabilities` 中的 `shared_memory`。不要将服务端预置实例号单独带入本机客户端终端。每个客户端在自己机器上保留独立扫描游标。远端地址失联或身份不符先修复连接，不向新实例重投旧任务。

在客户端 A 执行 `memhub remember "青禾周五试用"`，以最终回执判断是否形成记忆。若仍在排队，稍后用原正文加 `--retry <请求号>` 查回。客户端 B 用 `memhub recall "青禾试用时间" --json` 和 `memhub memory-get <完整版本号>` 核对同一条，再用 `memhub memory-update <完整版本号> "青禾改为周六试用"` 更正。A 重查应看到新版。并发冲突时先查看当前内容。接入工具见 [Hub 使用指南](memhub.md)。

## Docker 私有网络

在仓库根目录构建。依赖来自 pyproject.toml，服务镜像不含客户机测试、模型、宿主设置或档案。记录实际提交、镜像 ID 和模型版本，重复部署沿用同一镜像。

```bash
docker build -t dotmem-hub:local .
docker image inspect dotmem-hub:local --format '{{.Id}}'
docker network create --internal memory-private
docker volume create personal-hub-data
docker run -d --name dotmem-hub --network memory-private --env-file /secure/hub.env \
  --mount type=volume,src=personal-hub-data,dst=/data dotmem-hub:local
```

`/secure/hub.env` 请放在仓库外并将上述参数改为其实际路径，加入完整的三组模型变量和以下设置。使用独立随机实例号与服务令牌，切勿提交文件。网络和卷名称须确保首次使用；复验需另起全新卷。

```text
MEMHUB_HUB_DIR=/data
MEMHUB_HUB_INSTANCE_ID=<此实例唯一 UUID>
MEMHUB_HUB_SERVER_API_KEY=<此实例的高强度随机令牌>
MEMHUB_DEFAULT_APP_ID=default
MEMHUB_REDACT_SECRETS=true
```

个人部署示例也在服务端开启了凭据脱敏。上游默认关闭，关闭时输入的密钥可能随正文进入队列和模型。两种设置都会清理 `<private>` 标记的内容和内嵌图片。

同一私有网络中的客户端以 `http://dotmem-hub:8765` 连接，使用上述实例号以及与服务端固定令牌相同的客户端密钥。模型服务也须在可达的网络内。默认入口为 `memhub serve --host 0.0.0.0 --port 8765 --mode system1`。全接口监听要求固定密钥，容器内运行记录仍指回环地址。无需映射公网端口。使用外接模式时只提供已有实例的客户端配置，省略 Hub 创建步骤。

## 重启、备份与旧库

空目录首次启动后有 `shared-memory.json` 格式标记。正常重启沿用原目录、实例、密钥和模型设置，预置身份不符时停止核查，不能通过替换标记或密钥消除报错。先停服务，再冷备整个目录（含原件、版本日志、向量库和队列），在隔离副本上演练恢复并核对摘要。不要用 Wiki 导出或单个数据库文件恢复整库。

新版档案重启会加载本机的 `hub.json`。做离线演练前先断开同步并停止服务，避免恢复出的副本连接原目标。完整的上游 Hub 目录可以直接启动。首次启动会核对实例、队列、版本日志和向量库，保留原有数据和回执，补建事实版本与来源索引。首次升级前建议停服做完整冷备。无法识别或不完整的库会拒绝启动，请保留原目录并在冷副本上按[导入与恢复规格](shared-memory/spec.md#82-可撤回的导入演练)盘点。独立 SDK 仍可使用自己的独立目录。

服务启动时不指定密钥会沿用已有密钥。显式传入新的 `--api-key` 会更换服务密钥，应同步更新直连客户端与使用此密钥的同步端。更换密钥不会改变实例号。`memhub doctor` 诊断本机服务和同步配置，远端的记忆与写入状态可用已配置直连的 `memhub status` 查询。

### 隔离演练命令

在源码根目录运行，工具没有打包进服务镜像。先准备已停写、无运行记录和旧复制配置的完整冷副本，另备独立的输出父目录。下例仅用合成资料。所有输出和目标都放在源目录以外，目标目录必须尚不存在。关闭 `MEMHUB_WIKI_DIR`，隔离主目录、配置、临时目录，禁止连接实服。仅在需要提炼或重放在途写入时配置合成模型服务，端点使用 `http://127.0.0.1:<端口>/...`，演练工具使用测试密钥 `offline`。模型与向量维数须匹配冷副本。

```bash
.venv/bin/python -c "import sys; print(sys.executable)"
.venv/bin/python -m tools.shared_memory inventory --root /lab/cold > /lab/inventory.json
# 人工核对来源类型、实例、清单和摘要后继续
.venv/bin/python -m tools.shared_memory import --manifest /lab/inventory.json --dest /lab/staged
.venv/bin/python -m tools.shared_memory verify --manifest /lab/inventory.json --dest /lab/staged
.venv/bin/python -m tools.shared_memory snapshot --root /lab/staged --dest /lab/backup > /lab/snapshot.json
.venv/bin/python -m tools.shared_memory restore --snapshot /lab/snapshot.json --dest /lab/restored
.venv/bin/python -m tools.shared_memory verify --manifest /lab/snapshot.json --dest /lab/restored
```

Windows 换用 `.venv\Scripts\python.exe` 和本机隔离路径，确保清单按 UTF-8 保存。只导入已获授权的本地 Git 材料时，将盘点命令的 `--root /lab/cold` 换成 `--repo /lab/repo --commit "$FULL_COMMIT" --path docs/example.md`。提交号须完整，每个获准普通文件单列一个 `--path`。与冷副本一起演练时两组参数可并用。不要扫描默认分支或未提交内容。

两次核验分别使用各自清单。检查回执、版本、证据和原件，保留待复核项。任一步失败立即停止，保留原件和原目录；恢复只能写入新目录，不能覆盖源或把演练视作已切换。

## 管理历史和追溯原话

管理用 `GET /v1/hub/memories` 默认列出全部版本，含被更正和归档的记录。给 Agent 列出当前可用内容时传 `?purpose=auto`。普通召回只使用当前有效的事实。

查询原话时，`/v1/hub/recall` 和 `/v1/hub/conversations/{source_id}` 可在原文旁返回 `retired_claims`。例如原话说“因为北楼漏水，摄影展改到东楼”，后续改为南楼。原文保留，标注“摄影展在东楼”已失效。这能解释当时为何离开北楼，不能证明后来为何改到南楼。停用、归档的内容仍受原有用途限制。
