# 个人 Hub 部署与多端直连

一份档案由一个 `memhub serve` 进程独占。CLI、Hub MCP 和采集钩子通过 HTTP 访问它。第二台设备只配置客户端。不要给独立 SDK、`memhub add`、`memhub-mcp`、`serve-api` 或另一个 Hub 挂同一目录。旧的 `connect` 和 `sync` 复制方式已停用，离线时客户端不会自动切到另一份库。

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

在每个远端可信宿主启动 CLI、MCP 或钩子之前，同时提供下列环境变量。以宿主实际启动进程继承的环境为准。外部网络使用受保护的 HTTPS 反代，明文 HTTP 限于本机或隔离内网。

```text
MEMHUB_HUB_URL=https://hub.example.org
MEMHUB_HUB_API_KEY=<同一服务的 runtime-token>
MEMHUB_HUB_INSTANCE_ID=<同一服务的 instance-id>
MEMHUB_DEFAULT_APP_ID=default
```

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
```

同一私有网络中的客户端以 `http://dotmem-hub:8765` 连接，使用上述实例号以及与服务端固定令牌相同的客户端密钥。模型服务也须在可达的网络内。默认入口为 `memhub serve --host 0.0.0.0 --port 8765 --mode system1`。全接口监听要求固定密钥，容器内运行记录仍指回环地址。无需映射公网端口。使用外接模式时只提供已有实例的客户端配置，省略 Hub 创建步骤。

## 重启、备份与旧库

空目录首次启动后有 `shared-memory.json` 格式标记。正常重启沿用原目录、实例、密钥和模型设置，预置身份不符时停止核查，不能通过替换标记或密钥消除报错。先停服务，再冷备整个目录（含原件、版本日志、向量库和队列），在隔离副本上演练恢复并核对摘要。不要用 Wiki 导出或单个数据库文件恢复整库。

旧个人库、带复制目标的旧目录和未知格式都先停写、保留原件。只在另存的完整冷副本上按[导入与恢复规格](shared-memory/spec.md#82-可撤回的导入演练)盘点和核验；未完成核验前不要将旧目录直接挂成新档案。独立 SDK 仍可使用自己的独立目录。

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
