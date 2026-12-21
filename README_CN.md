<p align="center">
  <a href="https://aziily.github.io/agpkg/">
    <img src="docs/assets/agpkg-hero-banner.svg" alt="agpkg — 面向编程智能体的零污染隔离环境" width="100%" />
  </a>
</p>

<p align="center">
  <a href="https://aziily.github.io/agpkg/"><strong>在线文档站</strong></a> ·
  <a href="https://aziily.github.io/agpkg/#launch-demo"><strong>38 秒演示</strong></a> ·
  <a href="#快速开始"><strong>快速开始</strong></a> ·
  <a href="#参考包示例可扩展注册表"><strong>参考包示例</strong></a> ·
  <a href="#与官方方案对比"><strong>与官方方案对比</strong></a> ·
  <a href="docs/ARCHITECTURE.md"><strong>系统架构</strong></a> ·
  <a href="docs/PRIOR_ART.md"><strong>相关工作</strong></a> ·
  <a href="README.md"><strong>English</strong></a>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-0F172A.svg?style=flat-square" alt="License: MIT" /></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.11%2B-009B72.svg?style=flat-square" alt="Python 3.11+" /></a>
  <a href="SECURITY.md"><img src="https://img.shields.io/badge/Platforms-Linux%20%7C%20macOS-4F46E5.svg?style=flat-square" alt="Platforms: Linux | macOS" /></a>
  <a href="#参考包示例可扩展注册表"><img src="https://img.shields.io/badge/Registry-Extensible%205--File%20Packages-059669.svg?style=flat-square" alt="Registry: Extensible 5-File Packages" /></a>
  <a href="SECURITY.md"><img src="https://img.shields.io/badge/Host%20Dotfiles-0%20Edits-334155.svg?style=flat-square" alt="Host Dotfiles: 0 Edits" /></a>
</p>

**零污染上下文与环境隔离，可组合 `FLOW.md` 多代理流水线。**

- **主会话零额外负担：** 每个专业代理安装在 `$AGPKG_HOME` 下，以 40 位 Git SHA（`upstream.lock`）锁定版本，配备独立 `.venv` 与运行级 MCP；经 **6 大原生子代理**（`claude`、`codex`、`cursor`、`opencode`、`dsh`、`agy`）在独立临时 Git 工作树中执行，由宿主机 `O_NOFOLLOW` SHA-256 门禁独立验收，`agpkg apply` 之前对宿主工作区与全局配置文件 **0 改动**。
- **可组合 `FLOW.md` 流水线：** 在同一临时工作树上串联 `[agent]`、`[workflow]` 与确定性 `[tool]`（`loop` / `hook` / `gate::*`）原语，自带 Git 检查点与自动回滚——无后台守护进程，不自研 LLM 循环。

<p align="center">
  <a href="https://aziily.github.io/agpkg/#launch-demo">
    <img src="site/assets/agpkg-launch-poster.png" alt="观看 38 秒 1080p agpkg 演示：主会话到独立环境与临时工作树沙盒再到宿主机 SHA-256 校验合入" width="92%" />
  </a>
  <br />
  <sub>点击封面前往 <a href="https://aziily.github.io/agpkg/#launch-demo">在线文档站</a> 播放 <strong>38 秒 1080p 演示视频</strong>（本地副本：<a href="site/assets/agpkg-launch-demo.mp4"><code>site/assets/agpkg-launch-demo.mp4</code></a>）。</sub>
</p>

---

## 快速开始

前置条件：Python 3.11+、Git 仓库，以及任一已配置工具（`claude`、`codex`、`cursor`、`opencode`、`dsh` 或 `agy`）。仅写入项目本地配置，绝不修改 `~/.claude`、`~/.codex`、`~/.cursor`、`~/.config/opencode`、`~/.dsh` 或 `~/.gemini`。

### 方式 1 · 命令行（3 条命令）

```bash
uv tool install git+https://github.com/Aziily/agpkg.git
agpkg quickstart --target . --harness auto --json
agpkg run agentless --target . --task "修复边界条件缺陷"
agpkg apply <run_id> --branch feat/verified-change   # 建议先用 --check 预检补丁
```

### 方式 2 · 复制一段提示词开始（Start in 1 Prompt）

粘贴到 Claude Code（`claude`）、Codex CLI（`codex`）、Cursor（`cursor`）、OpenCode（`opencode`）、DeepSeek Harness（`dsh`）或 Antigravity（`agy`）：

```text
请在当前项目中初始化并运行 agpkg，不要修改 ~/.claude、~/.codex、~/.cursor、~/.config/opencode、~/.dsh 或 ~/.gemini：

1. 执行 `agpkg quickstart --target . --harness auto --json` 并查看 `agpkg playbook agentless`。
2. 按当前工具（`claude`、`codex`、`cursor`、`opencode`、`dsh` 或 `agy`）准备首阶段工作树并冻结测试：
   `agpkg prepare agentless::localizer --target . --harness <harness> --freeze --json`
3. 使用各阶段返回的 `boot_doc_path` 并复用同一个 `run_id`，依次派发独立的 `agpkg-runner-ro` 与 `agpkg-runner` 子代理。
4. 在宿主机执行 `agpkg verify <run_id> --json` 汇报校验结论，最后执行 `agpkg finish <run_id> --cleanup --json` 清理运行目录。
```

### 固定工作区目录与 Markdown ↔ WebUI 双向同步

`agpkg quickstart` 会在项目内初始化固定的 `.agpkg/` 目录。开发者或主代理可在 `custom/markdown/` 编写 `.flow.md` 流水线，并在 `custom/webui/*.html` 中以可视化画布查看或编辑，通过 `agpkg flow sync` 实现双向同步：

```text
.agpkg/
├── built-in/                  # 内置参考上游包的 SHA 锁定目录
├── custom/markdown/*.flow.md  # 开发者或主代理编写的 Markdown 流水线
└── custom/webui/*.html        # ⇄ 可视化 Draw.io HTML 画布，由 `agpkg flow sync` 双向同步
```

<details>
<summary><strong>更多用法</strong> — <code>FLOW.md</code> 双向同步与运行、模型路由、原生引擎、谱系派生与内置辅助原语</summary>

```bash
# Markdown <-> WebUI 双向同步与多阶段 FLOW.md 执行
agpkg flow sync --target . --direction auto --json
agpkg flow run flows/dev-ship-loop.flow.md --target . --task "完成功能实现并验证"

# 无明文密钥的模型路由 Profile（只保存环境变量名）
agpkg profile add live-flash --provider openai-compatible \
  --base-url https://api.deepseek.com --api-key-env DEEPSEEK_API_KEY \
  --fast deepseek-flash --balanced deepseek-flash --strong deepseek-flash
agpkg profile use live-flash

# 调用上游原生引擎、目录查询与谱系派生检查
agpkg run openevolve --engine native --iterations 5 --target . --model-profile live-flash
agpkg registry --json && agpkg doctor --json
agpkg derive optimize::dagroup-pku::researchboost::main --branch my-domain --overlay-notes "自定义优化"
agpkg lineage --json && agpkg sync-check --strict --json
```

**内置组合辅助原语（供 `FLOW.md` 编排使用）：** `brainstorm`、`coder`、`debugger`、`verifier`、`deep-code-review`，以及面向 SIMD 的派生叠加层 `researchboost::asm-opt`（`optimize::local::researchboost::asm-opt`）。

**CLI 命令速览：** `install`/`uninstall`/`env`/`status` · `quickstart`/`run`/`apply` · `flow run|sync|render|decompile` · `playbook`/`roles`/`recipe`/`derive`/`lineage`/`sync-check`/`rebase` · `project init`/`sync`/`profile` · `prepare`/`mount`/`freeze`/`exec`/`verify`/`inspect-run`/`finish`/`bridge`/`wrap`。

</details>

---

## 参考包示例（可扩展注册表）

`agpkg` 是通用的隔离子代理运行时与包管理框架：**任意**开源专业 Agent 仓库均可通过 5 个声明式文件（`agpkg.toml`、`upstream.lock`、`install.sh`、`workflow.md`、`prompts/`）封装进 `$AGPKG_HOME`，**0 行核心 Python 胶水代码**。以下为内置的参考包示例（用于端到端验证与开箱使用）：

| 上游仓库（`owner/repo`） | CLI 名称 | 领域 | 锁定 SHA | 核心能力 |
|---|---|---|---|---|
| [`NVlabs/nanolize`](https://github.com/NVlabs/nanolize) | `nanolize` | Optimize | `7924214e` | 四角色保能力代码库精简（51 个 MCP 严格限于临时工作树） |
| [`DAGroup-PKU/ResearchBoost-Agent`](https://github.com/DAGroup-PKU/ResearchBoost-Agent) | `researchboost` | Optimize | `f55512ba` | 迭代式数值内核性能优化（含 `asm-opt` SIMD 派生层） |
| [`codelion/openevolve`](https://github.com/codelion/openevolve) | `openevolve` | Optimize | `a183518d` | MAP-Elites 进化优化引擎（`--engine native`，冻结 `evaluator.py`） |
| [`OpenAutoCoder/Agentless`](https://github.com/OpenAutoCoder/Agentless) | `agentless` | Build | `5ce5888b` | 三阶段缺陷定位、精准修复与回归验证 |
| [`trailofbits/skills`](https://github.com/trailofbits/skills) | `trailofbits-skills` | Verify | `c8b88217` | 9 张只读安全审计技能卡，跨 6 端工具统一编译 |
| [`oraios/serena`](https://github.com/oraios/serena) | `serena` | Code-Nav | `09b14b9b` | 21 工具 Pyright LSP 语义重构工具包（隔离 `SERENA_HOME`） |

> 希望 `agpkg` 封装新的专业代理仓库？欢迎直接 **[提交代理集成需求 ↗](https://github.com/Aziily/agpkg/issues/new?template=agent_export.yml)**（无需自己提 PR），或按 [CONTRIBUTING.md](CONTRIBUTING.md) 提交 5 文件声明式 `export` PR。

---

## 与官方方案对比

<p align="center">
  <img src="docs/benchmarks/figures/05_skill_vs_subagent.svg" alt="8/8 Table-1 四方案对比（官方插件 vs Skill vs Direct vs agpkg）与 300s 超时敏感性恢复" width="100%" />
</p>

### 原始上游仓库效果对齐与三方对比总表（`deepseek-flash`）

| 原始上游仓库 | 官方仓库 / 公开基线 | Direct 直接提示 | `agpkg`（隔离子代理） | 主会话峰值（`Off / Dir → agpkg`） | 校验前原仓改动 · 残留（`Off / Dir → agpkg`） |
|---|---|---|---|---|---|
| [`NVlabs/nanolize`](https://github.com/NVlabs/nanolize)<br/>*8 个 Table-1 仓库* | `−45.5%`（`8/8`，`51` MCP）<br/>*论文 `−47.1%` · Skill v1.1 `−22.1%`* | `−45.7%`（`7/8`，破坏 `packaging`） | **`−52.0%`**（`8/8` 通过） | `133.4k` / `80.2k` → **`14.7k`** *（Skill `84.7k`）* | `8/8 · 1` / `8/8 · 14` → **`0/8 · 0`**（`0` MCP） |
| [`DAGroup-PKU/ResearchBoost-Agent`](https://github.com/DAGroup-PKU/ResearchBoost-Agent)<br/>*6 内核，100r 空闲 CPU* | `372.2×` 中位（`344.5×` 几何，`6/6`） | `532.0×` 中位（`400.0×` 几何，`6/6`） | **`473.4×`** 中位（**`394.7×`** 几何，`6/6`） | `17.6k` / `15.6k` → **`13.5k`** | `6/6 · 3` / `6/6 · 2` → **`0/6 · 0`** |
| [`codelion/openevolve`](https://github.com/codelion/openevolve)<br/>*3 任务，8 轮，100r* | `70.59`（`18.4×`，`3/3`） | `36.11`（`2.0×`，`3/3`） | **`70.91`**（**`18.7×`**，`3/3`，原生） | `4.6k` / `20.6k` → **`0`** *（引擎 `5.1k`）* | `3/3 · 6` / `3/3 · 1` → **`0/3 · 0`** |
| [`OpenAutoCoder/Agentless`](https://github.com/OpenAutoCoder/Agentless)<br/>*6 个开源缺陷* | `6/6`（`1` 超时） | `6/6` | `5/6`（`150s`）· **`6/6`**（`300s`） | `22.1k` / `22.1k` → **`16.7k`** | `6/6 · 0` / `6/6 · 0` → **`0/6 · 0`** |
| [`trailofbits/skills`](https://github.com/trailofbits/skills)<br/>*4 仓库，14 漏洞* | `0.93` F1（`3` 超时，仅 Claude，`11` skills） | `0.97` F1（`1` 误报） | **`0.92`** 完成 · **`0.897`** F1（`300s`，6 端） | `40.6k` / `16.3k` → **`16.0k`** | `0/4 · 11 注入` / `0/4 · 0` → **`0/4 · 0`** |
| [`oraios/serena`](https://github.com/oraios/serena)<br/>*4 项 LSP 重构* | `4/4`（`110` LSP，`21` MCP） | `4/4`（`0` LSP） | `3/4`（`180s`）· **`4/4`**（`300s`，`123` LSP） | `37.9k` / `27.0k` → **`20.4k`** | `4/4 · 20` / `4/4 · 0` → **`0/4 · 0`**（`0` MCP） |
| **31 题汇总（93 场）** | `30` 残留 · `83` 主会话 MCP | `17` 残留 · `27/31` 原仓改动 | **对齐上游 · `300s` 下 `4/4` 全恢复** | **稳定 `0–20.4k`** | **`0/31` 改动 · `0` 残留 · `0` MCP 膨胀** |

- **8/8 Table-1 四方案对照（`NVlabs/nanolize`）：** `agpkg` 实现 **`−52.0%`** 中位精简（`8/8` 通过）、**`14.7k`** 主会话峰值（较官方降 `89.0%`）、校验前 **`0`** 原仓改动——对比 `nano-coding` Skill v1.1（`−22.1%`、`84.7k` 峰值、`82` 次原仓改动）与官方 51-MCP 插件（`−45.5%`、`133.4k` 峰值、总消耗 `2.75M` vs `1.43M`）。
- **6 大上游对照 + `300s` 敏感性：** **`0/31`** 校验前原仓改动、**`0`** 残留文件（官方 `30` / Direct `17`）与 **`0`** 主会话 MCP 膨胀（官方 `83`）；`DAGroup-PKU/ResearchBoost-Agent` 实现 **`473.4×`** 中位（**`394.7×`** 几何平均）加速（`6/6`），`codelion/openevolve` 获 `70.91` 分（`18.7×`，主会话 `0` 增长）；放宽至 `300s` 后 **`4/4`** 先前超时全部恢复：`OpenAutoCoder/Agentless` `6/6`、`oraios/serena` `4/4`（`123` LSP）、`trailofbits/skills` `0.897` 微平均 F1。
- **6 端适配实测（5 端真机 E2E + Cursor 真实 CLI）：** OpenCode `1.19.6` 真机运行 `deepseek/deepseek-flash` 通过独立 worktree 缺陷修复（`59.4s`、`0` 校验前原仓改动、宿主机 SHA-256 `verify PASS`、`apply` 后 `pytest` 全绿）与只读 `trailofbits-skills::auditor` 审计（`25.0s`、`2/2 TP`、`0 FP`、`0` 改动）；Cursor `cursor-agent@2026.10.16` 通过真实 CLI/MCP 解析（`cursor-agent mcp list`）与原样恢复且 `~/.cursor/` 零写入（需完成 `cursor-agent login` 或配置 `CURSOR_API_KEY` 后执行真机 LLM 轮次）。详见 [OpenCode/Cursor/Wheel 实测 JSON](docs/benchmarks/e2e_opencode_cursor_20261220.json)。
- **`FLOW.md` Part C（`N=4`，`~24k` Token 多模块服务）：** 三阶段 `安全 -> 加速 -> 精简` 在 **`3/4`** 服务上胜出，产出代码达 **`3.15×`** 中位（**`1.57×`** 几何平均 / `1.45×` 均值）加速（`170.2×` vs `54.1×`），主会话峰值降 `42.3%`（`18.7k` vs `32.5k`），校验前 **`0`** 原仓改动（Direct 为 `67`）。

> *评测数据与权衡说明：* 基于 `deepseek-flash` 实测（`257` 轮核心 + `13` 轮补充 + `3` 次原生冒烟；每次 LLM 提示 `N=1`，内核运行采用 `10w+100r` 空闲 CPU 计测；`OpenEvolve` `N=3` 与 `FLOW.md` Part C `N=4` 为小样本）。`nano-coding` Skill 面向轻量日常/绿地开发；`trailofbits/skills` `300s` 恢复在 `repo4` 有 `1` 例诱饵误报；部分任务上 `agpkg` 总 Token 消耗高于无插件 Direct 直接提示（`1.4×–3.0×`）。前往 **[在线交互对比面板](https://aziily.github.io/agpkg/#benchmarks)** 或阅读 **[完整评测报告](docs/benchmarks/BENCHMARKS.md)**（[核心数据 JSON](docs/benchmarks/benchmark_results_20261218.json) · [补充数据 JSON](docs/benchmarks/benchmark_addendum_20261219.json)）。

---

## 文档导航与参与贡献

| 文档 | 说明 |
|---|---|
| [在线文档与 Studio](https://aziily.github.io/agpkg/) · [评测报告](docs/benchmarks/BENCHMARKS.md) | 38 秒演示、官方方案交互对比、`FLOW.md` 编排视图与完整数据 |
| [系统架构与安全边界](docs/ARCHITECTURE.md) · [SECURITY.md](SECURITY.md) | `$AGPKG_HOME` 隔离、`.agpkg/` 双向同步、临时工作树沙盒与 SHA-256 门禁 |
| [相关工作](docs/PRIOR_ART.md) · [快速上手与适配器](QUICKSTART.md) | 与 `microsoft/apm`/工作树对比、6 端工具配置（[ADAPTER_GUIDE.md](docs/ADAPTER_GUIDE.md)） |
| [路线图](docs/ROADMAP.md) · [贡献指南](CONTRIBUTING.md) · [English](README.md) | 版本规划、[CHANGELOG.md](CHANGELOG.md)、四轨道协作与 [DEVELOPMENT.md](docs/DEVELOPMENT.md) |

Issue 与 PR 按 `bug`、`fix`、`feat`、`export` 四条轨道管理（支持直接提交免 PR 的 [代理集成需求](https://github.com/Aziily/agpkg/issues/new?template=agent_export.yml)），详见 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。

```bash
uv sync --dev && uv run ruff check . && uv run pytest -m "not live_llm and not docker_cleanroom" -q
```

基于 [MIT 协议](LICENSE) 开源。
