<p align="center">
  <a href="https://github.com/shibing624/memhub">
    <img src="https://raw.githubusercontent.com/shibing624/memhub/main/docs/public/logo.png" height="130" alt="memhub Logo" />
  </a>
</p>

<h1 align="center">memhub</h1>

<p align="center">
  <b>Local-first Personal Memory Hub &amp; Python Memory SDK across 18 AI Tools</b><br />
  Give Claude Code, Codex, Cursor, Agentica, OpenClaw, and 13 more tools one shared long-term memory that <b>evolves versions, distills coding fixes, and syncs via Git</b>.<br />
  <sub>100% Open-Source &amp; Local-First · Zero Account or Telemetry · #1 on LoCoMo, LongMemEval-S &amp; PersonaMem-v2 · −79.8% Stale Answers Online</sub>
</p>

<p align="center">
  <a href="https://arxiv.org/abs/2612.30884"><img src="https://img.shields.io/badge/arXiv-2612.30884-b31b1b.svg" alt="arXiv:2612.30884" /></a>
  <a href="https://huggingface.co/papers/2612.30884"><img src="https://img.shields.io/badge/HF%20Papers-Daily%20Papers-ffd21e.svg" alt="Hugging Face Daily Papers" /></a>
  <a href="https://badge.fury.io/py/memhub"><img src="https://badge.fury.io/py/memhub.svg" alt="PyPI version" /></a>
  <a href="https://github.com/shibing624/memhub/stargazers"><img src="https://img.shields.io/github/stars/shibing624/memhub?style=flat&color=yellow" alt="GitHub stars" /></a>
  <a href="https://github.com/shibing624/memhub/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-blue.svg" alt="License Apache 2.0" /></a>
  <a href="https://github.com/shibing624/memhub/blob/main/pyproject.toml"><img src="https://img.shields.io/badge/Python-3.11%2B-green.svg" alt="Python 3.11+" /></a>
  <a href="https://github.com/shibing624/memhub/issues"><img src="https://img.shields.io/github/issues/shibing624/memhub.svg" alt="GitHub issues" /></a>
  <a href="#community--support"><img src="https://img.shields.io/badge/wechat-group-green.svg?logo=wechat" alt="Wechat Group" /></a>
</p>

<p align="center">
  <a href="https://github.com/shibing624/memhub/blob/main/README.md">简体中文</a> | English | <a href="https://shibing624.github.io/memhub">Documentation</a> | <a href="https://arxiv.org/abs/2612.30884">arXiv</a> | <a href="https://arxiv.org/pdf/2612.30884">Paper PDF</a>
</p>

<p align="center">
  <a href="#why-memhub">Why memhub</a> •
  <a href="#quickstart">Quickstart</a> •
  <a href="#benchmarks">Benchmarks</a> •
  <a href="#for-developers">Python SDK / MCP</a>
</p>

https://github.com/user-attachments/assets/1fba5e03-219d-414e-8c96-8e63a11200fd

---

## Why memhub

Project rules set in Cursor don't carry over to Claude Code or Codex. When your architecture or preferences change, append-only activity plugins keep feeding both outdated and current claims into the prompt. And hard-won bug fixes get buried inside raw terminal logs instead of becoming reusable knowledge.

`memhub` is not a tool-call activity logger — it maintains **one local, version-evolving memory** shared across your coding agents and applications:

| Dimension | `memhub` | `claude-mem` | `mem0` |
|---|---|---|---|
| **Memory model** | **Versioned memory**: new facts supersede stale claims with history preserved | Append-only tool observations; old and new claims accumulate | Generic chat CRUD without version chains or validity windows |
| **Coding awareness** | **Distills reusable bug fixes + live project rules** with file/branch drift checks | Logs file reads, edits, and session summaries | Plain-text snippets unaware of coding traces or branches |
| **Cold start & sync** | **`memhub scan` imports past chats across 18 tools**; serverless Git / cloud-folder sync | Captures sessions after install; cloud sync tied to official account | Custom ingestion scripts; sync requires hosted cloud or server |
| **Privacy & evals** | **100% local-first, no account or telemetry**; #1 across 3 public benchmarks, **−79.8%** stale answers online | Installer prompts cloud trial & opt-out telemetry; no public memory eval | LoCoMo 69.61 (vs **80.84**) |

### Highlights

- **Shared across 18 AI tools, useful on Day 1**: Connects Claude Code, Codex, Cursor, Agentica, OpenClaw, and more to one local store. Incrementally imports existing local transcripts so past work isn't lost.
- **Automatic state evolution**: When preferences or technical decisions change, write-time adjudication automatically retires outdated claims, keeps version chains, and surfaces only current truth (see [Architecture](https://github.com/shibing624/memhub/blob/main/docs/architecture.md) & [arXiv:2612.30884](https://arxiv.org/abs/2612.30884)).
- **Purpose-built for coding**: Distills debugging sessions into *symptom → root cause & fix → touched files* while stripping noisy command output and automated background callbacks. Project-wide rules stay pinned, and renamed/deleted files trigger drift warnings.
- **Sub-100ms reads & full ownership**: Production memory reads take **38 ms** median (`~0.17s` lexical recall on 5k+ facts, **88.9%** prefix cache hit rate) with budgeted progressive disclosure. Includes `memhub ui` browser management, `<private>...</private>` redaction tags, and secret scrubbing.

---

## Quickstart

### 1. Connect your local AI tools

**Using this checkout**  Follow the [source installation instructions](docs/memhub-server.md#首次启动) first. On Windows run `memhub.exe serve` from the project environment. The package commands below install the upstream release.

Local tools share the local Hub. For multiple computers, sync basic memories as described below or [connect clients to one Hub](docs/memhub-server.md#多客户端连接) to share original files and the full archive. Prompt hooks recall automatically. Configure Hub MCP alone for on-demand queries.

```bash
pip install "memhub[all]"

# 1. Start the background local Core (auto-starts at login, binds 127.0.0.1 only)
memhub install-service

# 2. Auto-detect and connect AI tools installed on this machine
memhub install-host
# Or target one tool: memhub install-host claude-code / codex / cursor / agentica / ...
# Turn off overlapping built-in host memory: memhub install-host --exclusive

# 3. (Optional) Import existing local session history
memhub scan --source all

# 4. Search from CLI or manage memories visually in your browser
memhub recall "what technical decisions did we make"
memhub ui                          # Opens http://127.0.0.1:8765/ui
```

<p align="center">
  <img src="https://raw.githubusercontent.com/shibing624/memhub/main/docs/public/ui-mem.png" width="840" alt="memhub ui browser dashboard" />
</p>

Once connected, `memhub` runs invisibly: completed turns are distilled asynchronously in the background, and relevant project conventions, user preferences, and verified fixes are injected before each prompt (agents can also query/update via MCP).

<details>
<summary>Supported 18 AI tools &amp; integration matrix</summary>

| Host Tools | Prompt Recall | Auto Capture | MCP Tools | History Import (`scan`) |
|---|:---:|:---:|:---:|:---:|
| **Claude Code** / **Codex** / **Cursor** / **Agentica** | ✅ | ✅ | ✅ | ✅ |
| **OpenCode** / **CodeBuddy** / **WorkBuddy** / **Kimi Code** | ✅ | ✅ | ✅ | ✅ |
| **ZCode** / **Qoder** / **GitHub Copilot** / **AWS Kiro** | ✅ | ✅ | ✅ | ✅ |
| **Trae** | ✅ | ✅ | ✅ | — |
| **Kimi CLI** | MCP + Skill | ✅ | ✅ | ✅ |
| **DeepSeek Harness** | MCP + Skill | `scan`, or `hub_capture_dsh` | ✅ | ✅ |
| **Hermes** / **Cline** / **Pi** | MCP + Skill | `scan` | ✅ | ✅ |
| **OpenClaw** | Skill + CLI | `scan` | — | ✅ |

</details>

### 2. Sync across machines (zero server, zero re-embedding)

Every machine keeps a full local index for offline recall; devices exchange compressed change logs with zero LLM or embedding calls on the receiving machine:

```bash
memhub connect git git@github.com:you/my-memory.git                          # Recommended: private Git repo
memhub connect dir "~/Library/Mobile Documents/com~apple~CloudDocs/memhub"   # Or: iCloud / Dropbox / Syncthing folder
memhub connect ssh user@your-server                                          # Or: your own SSH server
```

See [Cross-Tool Memory Hub](https://github.com/shibing624/memhub/blob/main/docs/memhub.md) and [Multi-Device Sync](https://github.com/shibing624/memhub/blob/main/docs/memhub-server.md).

---

## Benchmarks

### 1. Public Memory Benchmarks (Same LLM & Embeddings)

Evaluated from empty stores using **Qwen3.8-27B** and **bge-m3** across all systems:

| System | LoCoMo (1,540 q) | LongMemEval-S (100 q / 500 q) | PersonaMem-v2 (964 q) |
|---|:---:|:---:|:---:|
| **memhub** | **80.84%** | **89.00%** / **88.20%** | **51.24%** |
| Raw turns | 78.25% | 83.00% / 82.60% | 47.30% |
| Hy-Memory 2.0.4 | 72.73% | 73.00% / — | 45.44% |
| Mem0 2.2.1 | 69.61% | 69.00% / — | 49.90% |

- **Large-Scale Production Validation**: In a two-week online A/B test on a deployed advertising support assistant, versioned memory raised satisfactory replies from `64.2%` to **`72.8%` (+13.4%)**, cut outdated-fact answers by **`−79.8%`**, repeated questions by **`−58.8%`**, and human handoffs by **`−9.2%`**, at a **`38 ms`** median memory read (and achieved **`93.70%`** completeness / **`0.46%`** stale rate on the 540-question cross-day benchmark).

> Full online A/B metrics, 540-question cross-day results, ablations, and ingestion throughput are in [docs/benchmarks.md](https://github.com/shibing624/memhub/blob/main/docs/benchmarks.md) and our paper [arXiv:2612.30884](https://arxiv.org/abs/2612.30884) ([PDF](https://arxiv.org/pdf/2612.30884)).

### 2. End-to-End CLI Host Evaluation

Tested in an empty workspace on project codenames, timeouts, and pre-merge checks stored only in memory ([details](https://github.com/shibing624/memhub/blob/main/docs/host-eval.md)):

| Mode | Claude Code | Codex | OpenCode | kimi-cli | kimi-code |
|---|:---:|:---:|:---:|:---:|:---:|
| Native (without memhub) | 0/5 | 0/5 | 0/5 | 0/5 | 0/5 |
| **With memhub** | **5/5** | **5/5** | **5/5** | **5/5** | **5/5** |

---

## For Developers

Embed `memhub` directly in your own agents or backends via the standalone Python SDK, MCP server, or multi-tenant FastAPI REST service:

```bash
pip install memhub
```

```python
from memhub import SyncMemoryClient

with SyncMemoryClient() as memory:
    memory.add(content="I live in Shanghai and recently stopped eating spicy food.", user_id="alice")
    res = memory.search(query="recommend a restaurant for alice", user_id="alice")
```

The first run generates `~/.memhub/config.yaml` — plug in any OpenAI-compatible endpoints:

```yaml
jev_api_key: ""    # Write-decision model key (default: https://api.typesafe.ai/v1/systemone)
llm_api_key: ""    # Extraction & synthesis LLM key (supports custom llm_base_url)
embed_api_key: ""  # Embedding model key (supports custom embed_base_url)
```

- [Installation & Config](https://github.com/shibing624/memhub/blob/main/docs/getting-started/installation.md) · [Python SDK Quickstart](https://github.com/shibing624/memhub/blob/main/docs/getting-started/quickstart.md) · [Framework Integrations](https://github.com/shibing624/memhub/blob/main/docs/integrations.md) · [MCP & REST Server](https://github.com/shibing624/memhub/blob/main/docs/mcp_integration.md) · [Runnable `examples/`](https://github.com/shibing624/memhub/tree/main/examples)

---

## Roadmap

- [x] Dual-system layered memory + write-adjudicated version evolution
- [x] Cross-tool Memory Hub across 18 AI tools, history import & `memhub ui` dashboard
- [x] Serverless multi-device sync (private Git / cloud folder / SSH)
- [x] Coding procedure distillation, pinned project rules & file drift checks
- [x] #1 on LoCoMo / LongMemEval-S / PersonaMem-v2 & production A/B validation & 5/5 real CLI host eval
- [ ] Hosted HTTP MCP for stateless remote agents
- [ ] Multi-hop retrieval enhancements (LoCoMo multi-hop)
- [ ] Code-memory benchmark evaluations (CodeMemoryBench, etc.)

Feedback and feature requests welcome in [Issues](https://github.com/shibing624/memhub/issues).

## News

- [2026/12/21] **Paper Live on arXiv & Hugging Face Daily Papers**: [*Remembering What Still Holds: Deploying Versioned Memory for Advertiser Support*](https://arxiv.org/abs/2612.30884) ([PDF](https://arxiv.org/pdf/2612.30884) · [HF Daily Papers](https://huggingface.co/papers/2612.30884)).
- [2026/12/09] **v0.2.6**: `memhub doctor` reports host memory that overlaps MemHub; `memhub install-host --exclusive` turns that built-in memory off. Procedure extraction now sees compact tool receipts, and a stuck write can no longer block the queue. See [Release-v0.2.6](https://github.com/shibing624/memhub/releases/tag/v0.2.6).
- [2026/12/03] **Technical Paper Released**: Published the preprint [*Remembering What Still Holds: Deploying Versioned Memory for Advertiser Support*](https://arxiv.org/abs/2612.30884), with full benchmark and production A/B results updated in [docs/benchmarks.md](https://github.com/shibing624/memhub/blob/main/docs/benchmarks.md).
- [2026/11/22] **v0.2.5**: Whole-turn `<private>` blocks and `memhub_excluded_projects`; optional DeepSeek Harness live capture; scheduled tasks and background reports stay out of memory; memory tool replies are size-capped. See [Release-v0.2.5](https://github.com/shibing624/memhub/releases/tag/v0.2.5).
- [2026/11/12] **v0.2.4**: Expanded to 18 AI hosts; `memhub install-host` auto-detects installed tools; added `memhub doctor` and budgeted progressive disclosure; unified Agentica CLI/Web/Desktop/IM capture. See [Release-v0.2.4](https://github.com/shibing624/memhub/releases/tag/v0.2.4).

<details>
<summary>Earlier releases</summary>

- [2026/11/03] **v0.2.3**: Automatic Cursor capture & prompt recall; added `memhub remember`; refreshed light-theme `memhub ui` and compact vector storage. See [Release-v0.2.3](https://github.com/shibing624/memhub/releases/tag/v0.2.3).
- [2026/11/02] **v0.2.2**: Unified package & CLI under `memhub`; launched `memhub ui` dashboard and float16 snapshot sync. See [Release-v0.2.2](https://github.com/shibing624/memhub/releases/tag/v0.2.2).
- [2026/11/01] **v0.2.1**: Local-first multi-device change-log sync, removing persistent SSH tunnels. See [Release-v0.2.1](https://github.com/shibing624/memhub/releases/tag/v0.2.1).
- [2026/10/24] **v0.2.0**: Unified chat and coding memory APIs with automatic procedure distillation from tool traces. See [Release-v0.2.0](https://github.com/shibing624/memhub/releases/tag/v0.2.0).
- [2026/10/23] **v0.1.4**: Local cross-tool Memory Hub & #1 across LoCoMo / LongMemEval / PersonaMem-v2. See [Release-v0.1.4](https://github.com/shibing624/memhub/releases/tag/v0.1.4).
- [2026/06/18] **v0.1.0**: Initial open-source release. Full history in [CHANGELOG](https://github.com/shibing624/memhub/blob/main/CHANGELOG.md).

</details>

## Documentation

Full documentation: **[https://shibing624.github.io/memhub](https://shibing624.github.io/memhub)**

| User & Developer Guides | Architecture & Design Deep Dives |
|---|---|
| [Cross-Tool Memory Hub](https://github.com/shibing624/memhub/blob/main/docs/memhub.md) · [Multi-Device Sync](https://github.com/shibing624/memhub/blob/main/docs/memhub-server.md) | [System Architecture](https://github.com/shibing624/memhub/blob/main/docs/architecture.md) |
| [Installation & Config](https://github.com/shibing624/memhub/blob/main/docs/getting-started/installation.md) · [SDK Quickstart](https://github.com/shibing624/memhub/blob/main/docs/getting-started/quickstart.md) | [Four-Layer Cognitive Memory](https://github.com/shibing624/memhub/blob/main/docs/memory_layers.md) |
| [Framework Integrations](https://github.com/shibing624/memhub/blob/main/docs/integrations.md) · [MCP & REST API](https://github.com/shibing624/memhub/blob/main/docs/mcp_integration.md) | [JEV Write Adjudication & Version Chains](https://github.com/shibing624/memhub/blob/main/docs/jev-memory-design.md) |
| [Benchmarks & Paper Experiments](https://github.com/shibing624/memhub/blob/main/docs/benchmarks.md) · [CLI Host Evaluation](https://github.com/shibing624/memhub/blob/main/docs/host-eval.md) | [Paper arXiv:2612.30884](https://arxiv.org/abs/2612.30884) ([PDF](https://arxiv.org/pdf/2612.30884)) · [Runnable Examples](https://github.com/shibing624/memhub/blob/main/examples/README.md) |

## Community & Support

> If `memhub` saves you from repeating yourself across AI tools, please give it a ⭐ Star!

- **GitHub Issues**: [Report bugs or request features](https://github.com/shibing624/memhub/issues)
- **WeChat Group**: Add `xuming624` with note `llm`

<img src="https://github.com/shibing624/agentica/blob/main/docs/assets/wechat.jpeg" width="200" alt="WeChat Group QR" />

## Citation

```bibtex
@misc{xu2026versionedmemory,
  title         = {Remembering What Still Holds: Deploying Versioned Memory for Advertiser Support},
  author        = {Ming Xu and Yiding Sun and Linfang Shang and Lingxiang Hu and Ning Zheng and Wei Xu},
  year          = {2026},
  eprint        = {2612.30884},
  archivePrefix = {arXiv},
  primaryClass  = {cs.CL},
  doi           = {10.48550/arXiv.2612.30884},
  url           = {https://arxiv.org/abs/2612.30884}
}

@misc{xu2026memhub,
  author    = {Xu, Ming},
  title     = {memhub: Personal Memory Hub and Dual-System Layered Memory SDK for AI Agents},
  year      = {2026},
  publisher = {GitHub},
  url       = {https://github.com/shibing624/memhub}
}
```

## License & Acknowledgements

[Apache License 2.0](https://github.com/shibing624/memhub/blob/main/LICENSE) · Contributions welcome ([CONTRIBUTING.md](https://github.com/shibing624/memhub/blob/main/CONTRIBUTING.md)) · Built with thanks to [Chroma](https://github.com/chroma-core/chroma), [Kuzu](https://github.com/kuzudb/kuzu), [FastAPI](https://github.com/tiangolo/fastapi), [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk), and [mem0](https://github.com/mem0ai/mem0).
