<p align="center">
  <a href="https://aziily.github.io/agpkg/">
    <img src="docs/assets/agpkg-hero-banner.svg" alt="agpkg — Isolated environments for coding agents" width="100%" />
  </a>
</p>

<p align="center">
  <a href="https://aziily.github.io/agpkg/"><strong>Project Page</strong></a> ·
  <a href="https://aziily.github.io/agpkg/#launch-demo"><strong>38s Demo</strong></a> ·
  <a href="#quick-start"><strong>Quick Start</strong></a> ·
  <a href="#reference-packages"><strong>Reference Packages</strong></a> ·
  <a href="#comparison-with-official"><strong>Comparison with Official</strong></a> ·
  <a href="docs/ARCHITECTURE.md"><strong>Architecture</strong></a> ·
  <a href="docs/PRIOR_ART.md"><strong>Prior Art</strong></a> ·
  <a href="README_CN.md"><strong>简体中文</strong></a>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-0F172A.svg?style=flat-square" alt="License: MIT" /></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.11%2B-009B72.svg?style=flat-square" alt="Python 3.11+" /></a>
  <a href="SECURITY.md"><img src="https://img.shields.io/badge/Platforms-Linux%20%7C%20macOS-4F46E5.svg?style=flat-square" alt="Platforms: Linux | macOS" /></a>
  <a href="#reference-packages"><img src="https://img.shields.io/badge/Registry-Extensible%205--File%20Packages-059669.svg?style=flat-square" alt="Registry: Extensible 5-File Packages" /></a>
  <a href="SECURITY.md"><img src="https://img.shields.io/badge/Host%20Dotfiles-0%20Edits-334155.svg?style=flat-square" alt="Host Dotfiles: 0 Edits" /></a>
</p>

**Zero-pollution isolation for coding agents. Composable `FLOW.md` pipelines.**

- **Zero extra burden on your main session:** Each specialist installs into `$AGPKG_HOME` with a pinned 40-char Git SHA (`upstream.lock`), private `.venv`, and run-scoped MCPs — executing via native subagents across **6 harnesses** (`claude`, `codex`, `cursor`, `opencode`, `dsh`, `agy`) in a detached worktree with a host-side `O_NOFOLLOW` SHA-256 tamper gate, leaving **0** host workspace or dotfile edits before `agpkg apply`.
- **Composable `FLOW.md` pipelines:** Chain specialists (`[agent]`, `[workflow]`, and deterministic `[tool]` `loop` / `hook` / `gate::*` primitives) on one shared worktree with git checkpoints and automatic rollback — no background daemon, no custom LLM loop.

<p align="center">
  <a href="https://aziily.github.io/agpkg/#launch-demo">
    <img src="site/assets/agpkg-launch-poster.png" alt="Watch the 38-second 1080p agpkg walkthrough: Host Session to Isolated Env + Worktree Sandbox to SHA-256 Verified Patch" width="92%" />
  </a>
  <br />
  <sub>Click to play the <strong>38s 1080p walkthrough</strong> on the <a href="https://aziily.github.io/agpkg/#launch-demo">Docs Site</a> (local copy: <a href="site/assets/agpkg-launch-demo.mp4"><code>site/assets/agpkg-launch-demo.mp4</code></a>).</sub>
</p>

---

## Quick Start

Requires Python 3.11+, a Git repo, and any configured harness (`claude`, `codex`, `cursor`, `opencode`, `dsh`, or `agy`). Project-local only — never edits `~/.claude`, `~/.codex`, `~/.cursor`, `~/.config/opencode`, `~/.dsh`, or `~/.gemini`.

### Option 1 · CLI (3 commands)

```bash
uv tool install git+https://github.com/Aziily/agpkg.git
agpkg quickstart --target . --harness auto --json
agpkg run agentless --target . --task "Fix failing edge case"
agpkg apply <run_id> --branch feat/verified-change   # inspect first with --check
```

### Option 2 · Start in 1 Prompt

Paste into Claude Code (`claude`), Codex CLI (`codex`), Cursor (`cursor`), OpenCode (`opencode`), DeepSeek Harness (`dsh`), or Antigravity (`agy`):

```text
Initialize agpkg in this project without modifying ~/.claude, ~/.codex, ~/.cursor, ~/.config/opencode, ~/.dsh, or ~/.gemini.

1. Run `agpkg quickstart --target . --harness auto --json` and inspect `agpkg playbook agentless`.
2. Prepare the first role for your active harness (`claude`, `codex`, `cursor`, `opencode`, `dsh`, or `agy`):
   `agpkg prepare agentless::localizer --target . --harness <harness> --freeze --json`
3. Dispatch isolated `agpkg-runner-ro` and `agpkg-runner` subagents using each role's `boot_doc_path` and reusing `run_id`.
4. Run `agpkg verify <run_id> --json` on the host, report the verdict, and finish with `agpkg finish <run_id> --cleanup --json`.
```

### Fixed Workspace Registry & Bidirectional Markdown ↔ WebUI Sync

`agpkg quickstart` initializes a fixed project-local `.agpkg/` layout. Humans or main agents author `.flow.md` pipelines in `custom/markdown/`, then open `custom/webui/*.html` to inspect or edit the flow visually — `agpkg flow sync` keeps both sides synchronized bidirectionally:

```text
.agpkg/
├── built-in/                  # Pinned catalog of reference upstream packages
├── custom/markdown/*.flow.md  # Author multi-agent flows in Markdown (human or main agent)
└── custom/webui/*.html        # ⇄ Visual Draw.io HTML canvas synced via `agpkg flow sync`
```

<details>
<summary><strong>More options</strong> — <code>FLOW.md</code> sync &amp; run, model profiles, native engines, derivation &amp; internal helpers</summary>

```bash
# Bidirectional Markdown <-> WebUI flow sync & multi-stage FLOW.md execution
agpkg flow sync --target . --direction auto --json
agpkg flow run flows/dev-ship-loop.flow.md --target . --task "Implement and verify feature"

# Non-secret model routing profile (stores env var name only, never raw keys)
agpkg profile add live-flash --provider openai-compatible \
  --base-url https://api.deepseek.com --api-key-env DEEPSEEK_API_KEY \
  --fast deepseek-flash --balanced deepseek-flash --strong deepseek-flash
agpkg profile use live-flash

# Native upstream engine, catalog inspection & lineage derivation
agpkg run openevolve --engine native --iterations 5 --target . --model-profile live-flash
agpkg registry --json && agpkg doctor --json
agpkg derive optimize::dagroup-pku::researchboost::main --branch my-domain --overlay-notes "Custom optimization"
agpkg lineage --json && agpkg sync-check --strict --json
```

**Bundled internal helpers (for `FLOW.md` composition):** `brainstorm`, `coder`, `debugger`, `verifier`, `deep-code-review`, plus the derived `researchboost::asm-opt` (`optimize::local::researchboost::asm-opt`) SIMD overlay.

**CLI primitives:** `install`/`uninstall`/`env`/`status` · `quickstart`/`run`/`apply` · `flow run|sync|render|decompile` · `playbook`/`roles`/`recipe`/`derive`/`lineage`/`sync-check`/`rebase` · `project init`/`sync`/`profile` · `prepare`/`mount`/`freeze`/`exec`/`verify`/`inspect-run`/`finish`/`bridge`/`wrap`.

</details>

---

## Reference Packages (Extensible Registry)

`agpkg` is a general-purpose isolation runtime and package manager: **any** upstream specialist agent repository can be packaged via 5 declarative files (`agpkg.toml`, `upstream.lock`, `install.sh`, `workflow.md`, `prompts/`) with **0 lines of core Python glue**. Below are the bundled reference packages pinned inside `$AGPKG_HOME` used to validate the framework:

| Upstream Repo (`owner/repo`) | CLI Slug | Role | Pinned SHA | Capability |
|---|---|---|---|---|
| [`NVlabs/nanolize`](https://github.com/NVlabs/nanolize) | `nanolize` | Optimize | `7924214e` | 4-role capability-preserving codebase compression (`51` worktree-scoped MCPs) |
| [`DAGroup-PKU/ResearchBoost-Agent`](https://github.com/DAGroup-PKU/ResearchBoost-Agent) | `researchboost` | Optimize | `f55512ba` | Iterative numerical kernel optimization (incl. `asm-opt` SIMD overlay) |
| [`codelion/openevolve`](https://github.com/codelion/openevolve) | `openevolve` | Optimize | `a183518d` | MAP-Elites evolutionary optimizer (`--engine native`, frozen `evaluator.py`) |
| [`OpenAutoCoder/Agentless`](https://github.com/OpenAutoCoder/Agentless) | `agentless` | Build | `5ce5888b` | 3-stage fault localization, surgical repair & verification |
| [`trailofbits/skills`](https://github.com/trailofbits/skills) | `trailofbits-skills` | Verify | `c8b88217` | 9 read-only security audit skill cards compiled across 6 harnesses |
| [`oraios/serena`](https://github.com/oraios/serena) | `serena` | Code-Nav | `09b14b9b` | 21-tool Pyright LSP semantic refactoring pack (isolated `SERENA_HOME`) |

> Want another specialist repository packaged in `agpkg`? **[Request an Agent Integration ↗](https://github.com/Aziily/agpkg/issues/new?template=agent_export.yml)** (no PR required) or author a 5-file declarative `export` PR via [CONTRIBUTING.md](CONTRIBUTING.md).

---

## Comparison with Official

<p align="center">
  <img src="docs/benchmarks/figures/05_skill_vs_subagent.svg" alt="8/8 Table-1 4-way comparison (Official vs Skill vs Direct vs agpkg) and 300s timeout recovery" width="100%" />
</p>

### Original Repo Alignment & 3-Way Summary (`deepseek-flash`)

| Upstream Repo | Official Repo / Published Baseline | Direct Prompt | `agpkg` (Isolated Subagent) | Main Peak (`Off / Dir → agpkg`) | Pre-Verify Host Edits · Debris (`Off / Dir → agpkg`) |
|---|---|---|---|---|---|
| [`NVlabs/nanolize`](https://github.com/NVlabs/nanolize)<br/>*8 Table-1 repos* | `−45.5%` (`8/8`, `51` MCP)<br/>*Paper `−47.1%` · Skill v1.1 `−22.1%`* | `−45.7%` (`7/8`, broke `packaging`) | **`−52.0%`** (`8/8` PASS) | `133.4k` / `80.2k` → **`14.7k`** *(Skill `84.7k`)* | `8/8 · 1` / `8/8 · 14` → **`0/8 · 0`** (`0` MCP) |
| [`DAGroup-PKU/ResearchBoost-Agent`](https://github.com/DAGroup-PKU/ResearchBoost-Agent)<br/>*6 kernels, 100r idle-CPU* | `372.2×` med (`344.5×` geo, `6/6`) | `532.0×` med (`400.0×` geo, `6/6`) | **`473.4×`** med (**`394.7×`** geo, `6/6`) | `17.6k` / `15.6k` → **`13.5k`** | `6/6 · 3` / `6/6 · 2` → **`0/6 · 0`** |
| [`codelion/openevolve`](https://github.com/codelion/openevolve)<br/>*3 tasks, 8 iters, 100r* | `70.59` (`18.4×`, `3/3`) | `36.11` (`2.0×`, `3/3`) | **`70.91`** (**`18.7×`**, `3/3`, native) | `4.6k` / `20.6k` → **`0`** *(5.1k eng)* | `3/3 · 6` / `3/3 · 1` → **`0/3 · 0`** |
| [`OpenAutoCoder/Agentless`](https://github.com/OpenAutoCoder/Agentless)<br/>*6 OSS bugs* | `6/6` (`1` TO) | `6/6` | `5/6` (`150s`) · **`6/6`** (`300s`) | `22.1k` / `22.1k` → **`16.7k`** | `6/6 · 0` / `6/6 · 0` → **`0/6 · 0`** |
| [`trailofbits/skills`](https://github.com/trailofbits/skills)<br/>*4 repos, 14 vulns* | `0.93` F1 (`3` TO, Claude-only, `11` skills) | `0.97` F1 (`1` FP) | **`0.92`** comp · **`0.897`** F1 (`300s`, 6 harnesses) | `40.6k` / `16.3k` → **`16.0k`** | `0/4 · 11 bloat` / `0/4 · 0` → **`0/4 · 0`** |
| [`oraios/serena`](https://github.com/oraios/serena)<br/>*4 LSP refactors* | `4/4` (`110` LSP, `21` MCP) | `4/4` (`0` LSP) | `3/4` (`180s`) · **`4/4`** (`300s`, `123` LSP) | `37.9k` / `27.0k` → **`20.4k`** | `4/4 · 20` / `4/4 · 0` → **`0/4 · 0`** (`0` MCP) |
| **Aggregate (`31` runs/arm = `93`)** | `30` debris · `83` main MCP bloat | `17` debris · `27/31` host mut | **Upstream parity · `4/4` recovered at `300s`** | **Flat `0–20.4k`** | **`0/31` mut · `0` debris · `0` MCP bloat** |

- **8/8 Table-1 4-way (`NVlabs/nanolize`):** `agpkg` achieves **`−52.0%`** median shrink (`8/8` pass), **`14.7k`** main peak (`−89.0%` vs Official), and **`0`** pre-verify host edits — vs `nano-coding` Skill v1.1 (`−22.1%`, `84.7k` peak, `82` host edits) and Official 51-MCP plugin (`−45.5%`, `133.4k` peak, `2.75M` total tokens vs `1.43M`).
- **6 matched upstreams + `300s` sensitivity:** **`0/31`** pre-verify host edits, **`0`** debris files (vs `30` Official / `17` Direct), and **`0`** main-session MCP bloat (vs `83` Official); `DAGroup-PKU/ResearchBoost-Agent` **`473.4×`** median (**`394.7×`** geomean) speedup (`6/6`), `codelion/openevolve` `70.91` (`18.7×`, `0` main ctx), and **`4/4`** tight-cap timeouts recovered under `300s` to `OpenAutoCoder/Agentless` `6/6`, `oraios/serena` `4/4` (`123` LSP), and `trailofbits/skills` `0.897` micro-F1.
- **6-Harness Verification (`claude`, `codex`, `opencode`, `dsh`, `agy` live + `cursor` real CLI):** OpenCode `1.19.6` live on `deepseek/deepseek-flash` passed isolated `agentless::repairer` bugfix (`59.4s`, `0` pre-verify host edits, host SHA-256 `verify PASS`, `apply` + host `pytest` green) and read-only `trailofbits-skills::auditor` (`25.0s`, `2/2` TP, `0` FP, `0` edits); Cursor `cursor-agent@2026.10.16` passed real CLI/MCP config parsing (`cursor-agent mcp list`) and verbatim restore with `0` `~/.cursor/` edits (live Cursor LLM turns require `cursor-agent login` / `CURSOR_API_KEY`). See [OpenCode/Cursor/Wheel E2E JSON](docs/benchmarks/e2e_opencode_cursor_20261220.json).
- **`FLOW.md` Part C (`N=4`, `~24k`-tok services):** 3-stage `Security -> Speed -> Shrink` won **`3/4`** services with **`3.15×`** median (**`1.57×`** geomean / `1.45×` mean) speedup (`170.2×` vs `54.1×`), `−42.3%` lower main peak (`18.7k` vs `32.5k`), and **`0`** pre-verify edits (vs `67`).

> *Dataset & trade-offs:* Measured on `deepseek-flash` (`257` core + `13` addendum runs + `3` native smokes; `N=1` per LLM prompt, `10w+100r` idle-CPU kernel timing; small `N` on `OpenEvolve` `N=3` & `FLOW.md` Part C `N=4`). `nano-coding` Skill targets lightweight/greenfield coding; `trailofbits/skills` `300s` recovery had `1` decoy FP on `repo4`; `agpkg` spends `1.4×–3.0×` more combined tokens than bare no-plugin Direct prompting on several tasks. See **[Interactive Comparison](https://aziily.github.io/agpkg/#benchmarks)** and the **[Full Benchmark Report](docs/benchmarks/BENCHMARKS.md)** ([core JSON](docs/benchmarks/benchmark_results_20261218.json) · [addendum JSON](docs/benchmarks/benchmark_addendum_20261219.json)).

---

## Documentation & Contributing

| Guide | Description |
|---|---|
| [Interactive Docs & Studio](https://aziily.github.io/agpkg/) · [Benchmarks](docs/benchmarks/BENCHMARKS.md) | 38s launch demo, Official vs `agpkg` charts, `FLOW.md` studio & full report |
| [Architecture & Security](docs/ARCHITECTURE.md) · [SECURITY.md](SECURITY.md) | `$AGPKG_HOME` isolation, `.agpkg/` flow sync, worktree sandbox & SHA-256 gate |
| [Prior Art](docs/PRIOR_ART.md) · [Quickstart & Adapters](QUICKSTART.md) | Positioning vs `microsoft/apm`/worktrees, 6-harness setup ([ADAPTER_GUIDE.md](docs/ADAPTER_GUIDE.md)) |
| [Roadmap](docs/ROADMAP.md) · [Contributing](CONTRIBUTING.md) · [简体中文](README_CN.md) | Milestones, [CHANGELOG.md](CHANGELOG.md), 4-track PRs (`bug`/`fix`/`feat`/`export`) & [DEVELOPMENT.md](docs/DEVELOPMENT.md) |

Issues and PRs follow four tracks (`bug`, `fix`, `feat`, `export` — including no-PR [integration requests](https://github.com/Aziily/agpkg/issues/new?template=agent_export.yml)); see [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

```bash
uv sync --dev && uv run ruff check . && uv run pytest -m "not live_llm and not docker_cleanroom" -q
```

Released under the [MIT License](LICENSE).
