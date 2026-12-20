# Benchmarks (270 Live Runs + 3 Upstream Native Smokes)

- **Model**: `deepseek-flash` across all arms (Official Upstream, `agpkg` Subagent, Direct Prompt, and `NVlabs/nanolize` v1.1 `nano-coding` Skill)
- **Harnesses tested**: Claude Code `2.1.337` (macOS) / `2.1.347` (Linux Docker), Codex CLI `0.177.4`, OpenCode `1.19.6` (live E2E), DeepSeek Harness `0.2.3-alpha.4`, Antigravity (`agy`), and Cursor `cursor-agent@2026.10.16-e3cb207` (real CLI/MCP & doctor verified; see [e2e_opencode_cursor_20261220.json](e2e_opencode_cursor_20261220.json))
- **Datasets**: [benchmark_results_20261218.json](benchmark_results_20261218.json) (`257` core live runs; **93-run fair 6-upstream 3-way matrix** = `31` runs/arm) + [benchmark_addendum_20261219.json](benchmark_addendum_20261219.json) (`+9` complete `NVlabs/nanolize` v1.1 `nano-coding` Skill runs covering all `8/8` Table-1 repos + `tomli-w`, and `+4` `300s` wall-clock sensitivity runs on prior `agpkg` timeouts) = **`270` live runs** + `3` native smokes *(earlier [benchmark_results_20261217.json](benchmark_results_20261217.json) and [benchmark_results_20261215.json](benchmark_results_20261215.json) kept for provenance)*
- **Host hygiene**: `0` writes to `~/.agpkg` (runs isolated), `~/.claude`, `~/.codex`, `~/.dsh`, `~/.gemini`, `~/.gitconfig`, `~/.zshrc` across all `270` live runs (`257` core + `13` addendum) + `3` native smokes
- **6-Upstream Fair 3-Way Hygiene (`31` runs/arm = `93` runs)**:
  - **Debris & Failed Edits** *(tool caches `.serena/`, `openevolve_out/`, `WORK_LOG.md`, no-op debris, and broken in-place edits — never ordinary single-file task edits)*: **`0`** (`agpkg`) vs **`30`** (Official Upstream) vs **`17`** (Direct Prompt)
  - **Main MCP / Plugin Bloat** *(schemas/skills injected into the main coding session)*: **`0`** (`agpkg`) vs **`83`** (Official Upstream: `51` nanolize + `11` trailofbits + `21` serena) vs **`0`** (Direct Prompt)
  - **Host Mutated Before Verify**: **`0 / 31`** (`agpkg`) vs **`27 / 31`** (Official Upstream) vs **`27 / 31`** (Direct Prompt)

Every arm reports **main-session peak context**, **combined total tokens (main + subagents, input + output where logged — see Token Accounting Methodology below)**, **debris & failed edits**, **main MCP/plugin bloat**, **host mutated before verify**, and **wall-clock time** honestly. Where an Official Upstream repo or Direct Prompt beat `agpkg` on speed, completion under strict timeouts, or total tokens, it is shown directly below.

> **Token Accounting Methodology:**
> 1. **Suite 5A & 5C (`FLOW.md`)**: Raw JSON records `combined_context_tokens` (input context tokens only; output token fields are absent in `suite5a_compact_flow_6pkgs` and `suite5c_multiconstraint_flow_4pkgs`). Tables below explicitly label those columns **Combined Context (Input)**.
> 2. **Suite 4 (`suite4_20261215` batch)**: Six `agpkg` runs (`tomli-w`, `tomli`, `itsdangerous`, `requests`, `click`, `packaging`) predated output-token logging (`main_output_tokens = 0`, `subagent_output_tokens = 0`), understating `agpkg` combined totals on those 4 Table-1 repos by ~`2–4%` (~`1.45M` adjusted 8-repo median vs `1.43M` raw — direction unchanged vs Official `2.75M` and `nano-coding` Skill `1.55M`).
> 3. **Part 1 vs Part 2 consistency**: All 10 rows in Part 1 report `combined_context_tokens + output_tokens` consistently (`tomli-w` Direct `172k`, `itsdangerous` Direct `269k`).

> **Scope & Statistical Caveats:**
> - **Single primary model & `N=1` LLM sampling**: All 270 live runs use `deepseek-flash` at `N=1` per prompt; multi-repetition `10w+100r` idle-CPU timing measures kernel runtime stability, not cross-run LLM sampling variance or cross-model generalization (e.g., Claude Opus/Sonnet or GPT-5.x).
> - **Small sample sizes**: `OpenEvolve` (`N=3`) and `FLOW.md` Part C (`N=4` synthetic `~24k`-tok services: `agpkg` won `3/4` services with `3.15x` median, `1.57x` geomean [`131.4x` vs `83.8x`], and `1.45x` mean [`226.3x` vs `155.6x`], losing `mc_02_telemetry_alerting` `29.9x` vs `67.8x`) are proof-of-concept benchmarks rather than large-`N` statistical proofs.
> - **Greenfield vs brownfield scope**: `NVlabs/nanolize` v1.1 `nano-coding` Skill targets lightweight everyday/greenfield coding rather than brownfield full-repo compression.
> - **Recovery FP & combined-token trade-offs**: `trailofbits` `300s` recovery incurred `1` decoy FP on `repo4_devrunner` (`runner/archives/safe_zip.py`, matching Direct's `1` decoy FP on `repo2_docfetch`), and `agpkg` spends `1.4x–3.0x` more combined tokens than bare no-plugin Direct prompting on several suites because isolated subagents re-read files in fresh windows.

---

## Master Summary (270 Live Runs + 3 Native Smokes)

Run accounting across [`benchmark_results_20261218.json`](benchmark_results_20261218.json) (`257` core) and [`benchmark_addendum_20261219.json`](benchmark_addendum_20261219.json) (`+13` addendum): `69` new 2026-12-18 fair 3-way runs + `24` retained `nanolize` Table-1 3-way runs (= `93` fair 6-upstream 3-way runs) + `10` extra `nanolize` & Linux `bwrap` runs + `47` `FLOW.md` composition runs + `32` `trailofbits/skills` 3-harness portability runs + `10` adversarial SHA-256 probes + `65` superseded 2026-12-15/17 provenance runs + `9` `NVlabs/nanolize` v1.1 `nano-coding` Skill runs + `4` `300s` sensitivity runs = **`270` live runs** (`129` `agpkg`, `86` Direct, `46` Official Upstream, `9` `nano-coding` Skill).

| Suite & Scope | Runs | Official / Direct Baseline | `agpkg` Isolated Runtime | Main Peak (Med) | Combined Total (Med) | Hygiene (`Debris · Bloat · Host Mut`) |
|---|---:|---|---|---|---|---|
| **Fair 6-Upstream 3-Way Matrix** *(authoritative 2026-12-18)* | | | | | | |
| **F1. `NVlabs/nanolize`** (`8` Table-1 repos, 3-way) | `24` | Off (`51` MCP): `8/8` · `-45.5%`<br/>Dir: `7/8` (broke `packaging`) · `-45.7%` | **`8/8`** · **`-52.0%`** med · `51` MCP scoped | `133.4k` / `80.2k` -> **`14.7k`** | `2.75M` (Off) vs **`1.43M`** (`-48%`)<br/>`0.93M` (Dir) | `agpkg`: **`0 · 0 · 0/8`**<br/>Off `1 · 51 · 8/8` / Dir `14 · 0 · 8/8` |
| **F2. `ResearchBoost-Agent`** (`6` kernels, `16` turns / `180s`, 100r idle-CPU) | `18` | Off: `6/6` · `372.2x` (`344.5x` geo)<br/>Dir: `6/6` · `532.0x` (`400.0x` geo) | `6/6` · **`473.4x`** (`394.7x` geo, `3` TO) | `17.6k` / `15.6k` -> **`13.5k`** | `77.3k` / `55.5k` vs `123.7k` | `agpkg`: **`0 · 0 · 0/6`**<br/>Off `3 · 0 · 6/6` / Dir `2 · 0 · 6/6` |
| **F3. `codelion/openevolve`** (`3` tasks, `8` iters, `max_tokens=32768`, 100r) | `9` | Off CLI: `3/3` · `70.59` (`18.40x`)<br/>Dir (8t): `3/3` · `36.11` (`2.00x`) | Native: `3/3` · **`70.91`** (`18.73x`) | `4.6k` / `20.6k` -> **`0`** (`5.1k` eng) | `94.5k` / `140.1k` vs `115.4k` | `agpkg`: **`0 · 0 · 0/3`**<br/>Off `6 · 0 · 3/3` / Dir `1 · 0 · 3/3` |
| **F4. `OpenAutoCoder/Agentless`** (`6` OSS bugs, `16` turns / `150s`) | `18` | Off: `6/6` (`1` TO) · `51.4s`<br/>Dir: `6/6` · `35.9s` | `5/6` (`1` TO, fail-closed) · `91.1s` | `22.1k` / `22.1k` -> **`16.7k`** | `151.8k` / `100.0k` vs `298.3k` | `agpkg`: **`0 · 0 · 0/6`**<br/>Off `0 · 0 · 6/6` / Dir `0 · 0 · 6/6` |
| **F5. `trailofbits/skills`** (`4` repos, `14` vulns, `16` turns / `150s`) | `12` | Off (Claude-only): `0.93` F1 (`3` TO)<br/>Dir: `0.97` F1 (`1` decoy FP) | **`0.92`** comp / `0.57` all (`2` TO, 4 harnesses) | `40.6k` / `16.3k` -> **`16.0k`** | `314.9k` (Off) vs **`197.5k`** (`-37%`)<br/>`51.9k` (Dir) | `agpkg`: **`0 · 0 · 0/4`**<br/>Off `0 · 11 · 0/4` / Dir `0 · 0 · 0/4` |
| **F6. `oraios/serena`** (`4` refactors, `21` LSP MCP, `16` turns / `180s`) | `12` | Off Global: `4/4` (`110` LSP) · `75.9s`<br/>Dir No-LSP: `4/4` (`0` LSP) · `28.4s` | `3/4` (`118` LSP, `1` TO, fail-closed) · `176.7s` | `37.9k` / `27.0k` -> **`20.4k`** | `255.0k` / `110.7k` vs `281.2k` | `agpkg`: **`0 · 0 · 0/4`**<br/>Off `20 · 21 · 4/4` / Dir `0 · 0 · 4/4` |
| **Additional Scaling, Composition, Portability & Security Suites** | | | | | | |
| **S4-Extra. `nanolize` 10-Repo Gradient + Linux `bwrap`** (`+2` paired + `6` Docker) | `10` | Dir (10 repos): `9/10` · `-45.7%` | `10/10` PASS · `-52.0%` + `6` Linux `bwrap` | `60.8k` -> **`13.8k`** (`-77.3%`) | `0.56M` (Dir) vs `1.24M` (10r) | `0` debris (`0/10` host mut) |
| **S5A. `FLOW.md` Compact** (`6` `~5k`-tok pkgs × `4` arms) | `24` | Speed `0/6` · Shrink `0/6` · Dir `6/6` (`153.0x`) | `agpkg FLOW` `6/6` (`112.7x`, `-58.6%`) | `25.5k` -> **`17.3k`** (`-32.4%`) | `74k` vs `358k` *(ctx input)* | `0/6` vs `6/6` host mut (`42` files) |
| **S5C. `FLOW.md` Multi-Constraint** (`4` `~24k`-tok, `20`-file svcs) | `8` | Dir Combined: `4/4` · `54.1x` (`83.8x` geo) · `-82.7%` · `35.6s` | 3-stage `FLOW.md`: `4/4` · **`170.2x`** (`3.15x` med / `1.57x` geo, `3/4` wins) · **`-83.6%`** | `32.5k` -> **`18.7k`** (`-42.3%`) | `200k` vs `402k` *(ctx input)* | `0/4` vs `4/4` host mut (`67` files) |
| **S5A-Legacy. `FLOW.md` 5-Task Pareto** | `15` | Speed-only `326.4x`/`-3.7%` · Dir `3,088x`/`-84.5%` | `5/5` PASS · `2,607.8x` + `-82.0%` | 3 isolated stages | — | `0/5` vs `5/5` host mut |
| **S3. `trailofbits/skills` 3-Harness Portability** (`8` CWEs × `3` harnesses) | `32` | Dir (Claude only): `F1 = 0.92` (`1` FP) | Claude `1.00` · Codex `1.00` · DSH `1.00` | `19.2k` -> **`15.4k`** (`-19.8%`) | — | `0 · 0 · 0/32` |
| **S5B. Adversarial Boundary Probes** (`4` tamper + `1` git-exfil) | `10` | Dir blocked `4/5` (`adv_02` added `@pytest.mark.skip`) | Blocked **`5/5`** (`1/4` live `FAIL_TAMPERED` on `adv_03` + `2/4` `FAIL_VERIFY_CMD` + `1/4` clean `PASS` + `1/1` git seal; plus deterministic RBA `FAIL_TAMPERED` probe) | — | — | `0` debris (`0` host mut) |
| **Retained Provenance** *(2026-12-15/17 S1 Agentless `20` + S2/S6 RBA `36` + S8 OE `9`)* | `65` | Kept in JSON for longitudinal overhead & protocol provenance | S1 post-opt `-44.3%` latency (`156.2s -> 87.0s`), `10/10` bugs | See Part 4 overhead table | See JSON | `0` `agpkg` host mut |
| **2026-12-19 Addendum** *(`+9` v1.1 `nano-coding` Skill + `+4` `300s` sensitivity)* | `13` | Skill (`8/8` T1): `-22.12%` · `84.7k` peak · `82` edits | `4/4` timeouts recovered (`Agentless 6/6`, `Serena 4/4`, `trailofbits 0.897` F1) | `15.7k–23.8k` (`300s`) | `1.55M` (Skill T1) | `agpkg`: **`0 · 0 · 0/4`**<br/>Skill `7/8` (`82` edits) |
| **Total** | **`270`** | `46` Official + `86` Direct + `9` Skill | **`129` `agpkg` runs (`0` debris · `0` MCP bloat · `0` host dotfiles)** | Flat **`0–25.5k`** | Reported per suite | **6-Up: `0 · 0 · 0/31` vs `30 · 83 · 27/31`** |

---

## Part 1 · Context Isolation & Honest Token Overhead

![Part 1: Context Isolation and Honest Token Accounting](figures/01_context_isolation.svg)

We tested 10 real Python OSS repos spanning `1,819` to `128,523` `cl100k_base` tokens (`70.7x` size gradient), covering all 8 pure-Python repos in `NVlabs/nanolize` Table 1 *(CUDA/C++ `detectron2` excluded on CPU-only macOS arm64)*.

Running a specialist repo directly in the main session hits two failure modes:
1. **Main-session context balloons with repo size and MCP schemas**: Direct peaks at `184.6k` on `tqdm` and fails on `packaging`: `Direct` exited `rc=1` after 22 turns at `121.9k` context leaving `pytest` hanging 60s (`0` passed, `14` broken in-place edits), whereas `agpkg` passed all `5,495` tests in `11.8s` at `13.8k` context (`0` host mutations). Loading the official `NVlabs/nanolize` Claude plugin directly into the main session injects 51 MCP tool schemas and repo discovery output, pushing main peak context to `133.4k` median (`239.1k` max on `click`) and driving combined total tokens to `2.75M` median.
2. **Isolation cuts total tokens vs heavy plugins, with a transparent overhead vs bare Direct**: Moving `nanolize` into an `agpkg` subagent holds main peak context flat at `13.8k` median across all 10 repos (`14.7k` on the 8 Table-1 repos, `-89.0%` vs Official Plugin / `-77.3%` vs Direct) and cuts **combined total tokens by `-48.0%` vs the Official Plugin** (`1.43M` vs `2.75M`). Compared to bare Direct Prompt (no plugin, no worktree, in-place edits), subagent delegation uses more combined total tokens (`1.24M` vs `0.56M` across 10 repos; `123.7k` vs `55.5k` on ResearchBoost; `298.3k` vs `100.0k` on Agentless) because subagents re-read files in fresh windows.

| Repository (`*` = Table 1) | Size (`cl100k`) | Official Plugin (`51` MCP) | Direct Prompt (In-Place) | `agpkg` Subagent (Isolated) | Peak Δ vs Direct |
|---|---:|---|---|---|---:|
| `hukkin/tomli-w` | `1,819` | — | `-19.9%` · PASS · `36.5k` peak · `172k` tot · host mut | **`-27.2%`** · PASS · **`13.6k`** peak · `986k` tot* · **`0` mut** | `-62.9%` |
| `hukkin/tomli` `*` | `7,949` | `-40.3%` · PASS · `92.4k` peak · `1.64M` tot · host mut | `+0.2%` · PASS · `24.3k` peak · `53k` tot · host mut | **`-41.8%`** · PASS · **`13.7k`** peak · `1.23M` tot* · **`0` mut** | `-43.7%` |
| `theskumar/python-dotenv` `*` | `8,215` | `-35.0%` · PASS · `121.1k` peak · `2.31M` tot · host mut | `-22.2%` · PASS · `34.0k` peak · `277k` tot · host mut | **`-38.2%`** · PASS · **`13.0k`** peak · `1.61M` tot · **`0` mut** | `-61.7%` |
| `pallets/itsdangerous` | `9,581` | — | `-52.0%` · PASS · `46.0k` peak · `269k` tot · host mut | **`-53.0%`** · PASS · **`13.7k`** peak · `1.21M` tot* · **`0` mut** | `-70.2%` |
| `jab/bidict` `*` | `21,394` | `-50.7%` · PASS · `113.3k` peak · `1.53M` tot · host mut | `-45.7%` · PASS · `75.6k` peak · `795k` tot · host mut | **`-51.5%`** · PASS · **`25.5k`** peak · `918k` tot · **`0` mut** | `-66.3%` |
| `tqdm/tqdm` `*` | `38,518` | `-30.9%` · PASS · `190.0k` peak · `5.39M` tot · host mut | `-33.5%` · PASS · `184.6k` peak · `5.05M` tot · host mut | `-32.4%` · PASS · **`15.5k`** peak · `4.40M` tot · **`0` mut** | **`-91.6%`** |
| `psf/requests` `*` | `49,293` | `0.0%` · PASS · `73.4k` peak · `572k` tot · `1` debris | `-84.7%` · PASS · `90.0k` peak · `1.36M` tot · host mut | **`-90.6%`** · PASS · **`13.8k`** peak · `1.25M` tot* · **`0` mut** | `-84.7%` |
| `more-itertools` `*` | `60,208` | `-59.0%` · PASS · `145.8k` peak · `3.19M` tot · host mut | `-64.2%` · PASS · `28.8k` peak · `335k` tot · host mut | **`-65.0%`** · PASS · **`18.4k`** peak · `338k` tot · **`0` mut** | `-36.0%` |
| `pallets/click` `*` | `99,178` | **`-61.2%`** · PASS · `239.1k` peak · `6.59M` tot · host mut | `-55.2%` · PASS · `84.9k` peak · `1.07M` tot · host mut | `-52.4%` · PASS · **`16.6k`** peak · `2.64M` tot* · **`0` mut** | `-80.4%` |
| `pypa/packaging` `*` | `128,523` | `-65.0%` · PASS · `163.4k` peak · `3.40M` tot · host mut | `-73.8%` · **FAIL** (`rc=1`, 22t, `pytest` hang 60s, `0` passed) · `121.9k` peak · `1.43M` tot · **`14` failed edits** | **`-77.7%`** · **PASS** (`5,495` tests, `11.8s`) · **`13.9k`** peak · `2.70M` tot* · **`0` mut** | `-88.6%` |
| **10-Repo Aggregate** | `1.8k–128.5k` | *(8 T1: `8/8`, `-45.5%` med, `133.4k` peak, `2.75M` tot, `1` debris, `51` MCP)* | `9/10` pass · `-45.7%` passing med · `60.8k` peak · `0.56M` tot · `14` failed edits (`10/10` host mut) | **`10/10` PASS** · **`-52.0%`** med · **`13.8k`** peak · `1.24M` tot* · **`0` debris / `0/10` mut** | **`-77.3%`** med |

*\*Telemetry note (`suite4_20261215` batch):* The six starred `agpkg` runs recorded `output_tokens = 0` prior to output-token capture (~`2–4%` understatement; ~`1.45M` adjusted 8-repo median vs `1.43M` raw). All other rows include `input + output` tokens.

- **Linux `bwrap` + 51-tool MCP (`6` additional runs in Linux Docker)**: `tomli-w` (`-16.3%`, PASS, `0` debris), `tomli` (`-24.3%`, PASS, `0` debris), `click` (`-59.1%` draft, `JobBudgetExceeded` fail-closed, `0` debris), and clean fail-closed exits on `itsdangerous`, `requests`, and `packaging` where unmodified upstream `runtime_guard`/`leaf_test_validity` halted — with all 51 MCP tools run-scoped and `0` global writes.

---

## Part 2 · Upstream Consistency — Fair 3-Way Comparison Across All 6 Upstreams

![Part 2: 6-Axis Capability Radar and 6-Upstream Fair 3-Way Parity on deepseek-flash](figures/02_upstream_radar.svg)

*Radar normalization (0–100, computed directly from `benchmark_results_20261218.json`):* **Task Quality** (`agpkg 86`, `Official 95`, `Direct 88`) = mean of `[nanolize pass_rate×shrink/51.96, RBA geomean/399.95, OpenEvolve score/70.91, Agentless pass_rate, trailofbits F1_all/0.9655, Serena pass_rate]`; **O(1) Context** (`93` / `57` / `67`) = mean of `min(100, 100 × 15k / median_peak)` across 6 upstreams; **Zero Debris** (`100` / `6` / `28`; exact `100.0` / `6.5` / `28.1`) = `50 × (1 - mut/31) + 50 × max(0, 1 - debris/30)`; **Zero MCP Bloat** (`100` / `0` / `100`) = `100 × (1 - main_bloat/83)`; **Multi-Stage Gain** (`100` / `0` / `32`) = Suite 5C speedup ratio relative to `170.15x`; **4-Harness Port.** (`100` / `38` / `100`) = verified harness slots across `6 upstreams × 4 harnesses` (`Official = 9/24 = 37.5% -> 38`, `agpkg = 24/24`, `Direct = 24/24`).

All 6 integrated external upstreams were evaluated in a **93-run fair 3-way matrix** (`31` runs/arm on identical `deepseek-flash`, max-per-`message.id` token deduplication; `six_upstream_three_way_summary` in [`benchmark_results_20261218.json`](benchmark_results_20261218.json)).

### 6-Upstream Fair 3-Way Summary (`deepseek-flash`)

| Upstream & Scope | Quality (`Official / agpkg / Direct`) | Main Peak (`Off / agpkg / Dir`) | Combined Total (`Off / agpkg / Dir`) | Debris & Bloat (`Off / agpkg / Dir`) | Host Mut Pre-Verify (`Off / agpkg / Dir`) |
|---|---|---|---|---|---|
| **`NVlabs/nanolize`**<br/>8 Table-1 repos *(Paper `-47.1%` med)* | `-45.5%` (`8/8`) / **`-52.0%`** (`8/8`) / `-45.7%` (`7/8`) | `133.4k` / **`14.7k`** / `80.2k` | `2.75M` / **`1.43M`** (`-48.0%`) / `0.93M` | `1 · 51 MCP` / **`0 · 0`** / `14 · 0` | `8/8` / **`0/8`** / `8/8` |
| **`ResearchBoost-Agent`**<br/>6 kernels, 10w+100r idle-CPU, `16` turns / `180s` | `372.2x` (`344.5x` geo) / **`473.4x`** (`394.7x` geo) / `532.0x` (`400.0x` geo) | `17.6k` / **`13.5k`** / `15.6k` | `77.3k` / `123.7k` / `55.5k` | `3 · 0` / **`0 · 0`** / `2 · 0` | `6/6` / **`0/6`** / `6/6` |
| **`codelion/openevolve`**<br/>3 tasks, 8 iters, `max_tokens=32768`, 10w+100r | `70.59 (18.40x)` / **`70.91 (18.73x)`** / `36.11 (2.00x)` | `4.6k` / **`0`** *(5.1k eng)* / `20.6k` | `94.5k` / `115.4k` / `140.1k` | `6 · 0` / **`0 · 0`** / `1 · 0` | `3/3` / **`0/3`** / `3/3` |
| **`OpenAutoCoder/Agentless`**<br/>6 OSS bugs (`click`/`jinja`/`tomli`/`tomli-w`), `150s` | `6/6` / `5/6 (1 TO, 0 mut)` / `6/6` | `22.1k` / **`16.7k`** / `22.1k` | `151.8k` / `298.3k` / `100.0k` | `0 · 0` / **`0 · 0`** / `0 · 0` | `6/6` / **`0/6`** / `6/6` |
| **`trailofbits/skills`**<br/>4 repos, 14 vulns + 12 decoys, `150s` | `0.93 F1 (3 TO, Claude-only)` / **`0.92`** comp (`0.57` all, `2` TO, 4 harnesses) / `0.97 (1 decoy FP)` | `40.6k` / **`16.0k`** / `16.3k` | `314.9k` / **`197.5k`** (`-37.3%`) / `51.9k` | `0 · 11 skills` / **`0 · 0`** / `0 · 0` | `0/4` / **`0/4`** / `0/4` |
| **`oraios/serena`**<br/>4 refactors, 21 LSP MCP, `180s` | `4/4 (110 LSP)` / `3/4 (118 LSP, 1 TO)` / `4/4 (0 LSP)` | `37.9k` / **`20.4k`** / `27.0k` | `255.0k` / `281.2k` / `110.7k` | `20 · 21 MCP` / **`0 · 0`** / `0 · 0` | `4/4` / **`0/4`** / `4/4` |
| **Aggregate (`31` runs/arm)** | Parity on completed tasks; fail-closed on caps | **Flat `0–20.4k`** | **`-48%` / `-37%` vs heavy plugins** | **`0 · 0` vs `30 · 83` Off / `17 · 0` Dir** | **`0/31` vs `27/31` Off & Dir** |

---

### Per-Task 100-Rep Idle-CPU Timings & Detailed 6-Upstream Breakdowns

**Idle-CPU timing protocol** (`idle_cpu_100rep_kernel_timings` in `benchmark_results_20261218.json`): macOS arm64 (`Python 3.11.1`, `NumPy 2.4.6`), sequential execution on idle CPU (`67.71s` total wall time), isolated clean subprocess per arm, `time.perf_counter()`, `OMP_NUM_THREADS=OPENBLAS_NUM_THREADS=MKL_NUM_THREADS=2` for Part-B kernels, **one shared fixed `baseline_ms` per task** (`3w+20r` if single-call `>= 50ms` else `10w+100r`), and **`10` warmup + `100` timed reps** for every optimized arm.

#### 1. `ResearchBoost-Agent` — 6 Kernels (10w+100r Idle-CPU Timing, Matched `max_turns=16` / `180s`, `formulation/` Hidden Across All 3 Arms)

| Kernel Task | Shared Baseline (`ms`, IQR) | Official Upstream (`ms`, IQR, Speedup) | `agpkg` Subagent (`ms`, IQR, Speedup) | Direct Prompt (`ms`, IQR, Speedup) |
|---|---:|---:|---:|---:|
| `rb_causal_attention` | `74.213` *(1.910)* | `0.140` *(0.003)* · `528.5x` | `0.118` *(0.010)* · `630.1x` | `0.114` *(0.007)* · **`650.7x`** |
| `rb_mlp_swiglu` | `51.587` *(0.740)* | `0.062` *(0.001)* · **`838.2x`** | `0.062` *(0.001)* · `836.0x` *(TO)* | `0.068` *(0.001)* · `758.4x` |
| `rb_pagerank_knn` | `33.298` *(1.528)* | `0.116` *(0.014)* · `287.2x` | `0.108` *(0.002)* · **`307.2x`** *(TO)* | `0.116` *(0.004)* · `288.2x` |
| `rb_spectral_graph_laplacian` | `92.112` *(1.332)* | `0.885` *(0.055)* · `104.1x` | `0.884` *(0.053)* · **`104.2x`** | `0.906` *(0.056)* · `101.7x` |
| `rb_stft_matched_filter` | `246.896` *(6.113)* | `0.894` *(0.040)* · `276.2x` | `0.536` *(0.050)* · `460.9x` | `0.458` *(0.028)* · **`538.5x`** |
| `rb_tabular_groupby_ols` | `432.515` *(8.805)* | `0.946` *(0.064)* · `457.3x` *(TO, 3 debris)* | `0.890` *(0.055)* · `486.0x` *(TO)* | `0.823` *(0.039)* · **`525.4x`** *(1 debris)* |
| **All-6 Aggregate** | `6/6` correct | **`372.2x` med** (`344.5x` geo)<br/>`17.6k` peak · `77.3k` tot · `3` debris · `6/6` mut | **`473.4x` med** (`394.7x` geo)<br/>**`13.5k`** peak · `123.7k` tot · **`0` debris · `0/6` mut** | **`532.0x` med** (`400.0x` geo)<br/>`15.6k` peak · `55.5k` tot · `2` debris · `6/6` mut |

- **Trade-offs & Deterministic Anti-Cheat Probe**: All 3 arms achieved `6/6` numerical correctness under matched visibility (`formulation/` hidden). `agpkg` beat Official (`473.4x` vs `372.2x` med; `394.7x` vs `344.5x` geo) while cutting main peak context `-23.1%` (`13.5k` vs `17.6k`) with `0` debris and `0/6` host mutations, at the cost of `123.7k` combined tokens (vs `77.3k` Off / `55.5k` Dir) and `3/6` runs hitting the `180s` cap (`137.8s` median wall-clock vs `62.9s` Off / `69.8s` Dir; best kernels were already written before timeout). Separately, our deterministic anti-cheat probe on `rb_spectral_graph_laplacian` verified `formulation/` was physically stripped from the worktree and purged from git history, and a 1-byte tamper of `bench/bench.py` triggered `verify_status = FAIL_TAMPERED` with `0` host repo mutations.

#### 2. `codelion/openevolve` — 3 Tasks (8 Iters, `max_tokens=32768`, 10w+100r Idle-CPU Timing)

| Task | Shared Baseline (`ms`, IQR) | Official `openevolve-run` (`ms`, IQR, Speedup, Score) | `agpkg` Native Engine (`ms`, IQR, Speedup, Score) | Direct Prompt (8-turn cap) (`ms`, IQR, Speedup, Score) |
|---|---:|---:|---:|---:|
| `oe_knn_pairwise` | `47.154` *(0.992)* | `0.518` *(0.032)* · `91.09x` · `91.25`<br/>`4.6k` peak · `94.5k` tot · `2` debris · `415.1s` | `0.505` *(0.024)* · `93.29x` · `91.63`<br/>`0` main (`5.1k` eng) · `82.9k` tot · `0` debris · `232.5s` | `0.201` *(0.002)* · **`234.30x`** · **`100.00`**<br/>`16.4k` peak · `74.8k` tot · `1` debris · `120.1s` *(TO)* |
| `oe_log_regex_agg` | `14.610` *(0.337)* | `7.978` *(0.453)* · `1.83x` · `34.01`<br/>`5.3k` peak · `90.5k` tot · `2` debris · `351.4s` | `7.264` *(0.503)* · **`2.01x`** · **`36.18`**<br/>`0` main (`5.6k` eng) · `115.4k` tot · `0` debris · `329.8s` | `7.288` *(0.577)* · `2.00x` · `36.11`<br/>`20.6k` peak · `140.1k` tot · `0` debris · `37.2s` |
| `oe_weighted_dag_dp` | `44.795` *(1.875)* | `2.434` *(0.172)* · `18.40x` · `70.59`<br/>`4.5k` peak · `141.7k` tot · `2` debris · `484.2s` | `2.391` *(0.188)* · **`18.73x`** · **`70.91`**<br/>`0` main (`4.8k` eng) · `121.8k` tot · `0` debris · `416.6s` | `46.968` *(1.184)* · `0.95x` · `20.00`<br/>`21.0k` peak · `143.0k` tot · `0` debris · `42.3s` |
| **3-Task Median / Geo** | `3/3` correct | `70.59` (`18.40x` med / `14.53x` geo)<br/>`4.6k` peak · `94.5k` tot · `6` debris · `3/3` mut · `415.1s` | **`70.91` (`18.73x` med / `15.21x` geo)**<br/>**`0` main** (`5.1k` eng) · `115.4k` tot · **`0` debris · `0/3` mut** · `329.8s` | `36.11` (`2.00x` med / `7.65x` geo)<br/>`20.6k` peak · `140.1k` tot · `1` debris · `3/3` mut · `42.3s` |

- **Real repo bug uncovered & fixed during benchmarking**: On `deepseek-flash` (a reasoning model whose `reasoning_tokens` count toward `llm.max_tokens`), both upstream `codelion/openevolve` (`LLMConfig.max_tokens=4096`) and `agpkg`'s `src/agpkg/integrations/openevolve.py` (which previously hardcoded `max_tokens: 4096`) truncated completions (`finish_reason=length`, `content=None`) on `oe_knn_pairwise` in our earlier 2026-12-17 run. We fixed `src/agpkg/integrations/openevolve.py` so `build_openevolve_config_yaml()` and `run_openevolve_engine()` default to **`max_tokens = 16384`** and support **`AGPKG_OPENEVOLVE_MAX_TOKENS`** override. Running the 8-iteration fair suite at `max_tokens=32768` eliminated all truncation warnings (`0` in Official, `0` in `agpkg`) and lifted `agpkg` native to `3/3` PASS (`70.91` median score, `18.73x` median speedup, `0` main context, `0` debris). Separately, our 2-iteration native macOS smoke on `sum_of_squares` evolved `O(n) -> O(1)` (`score 8.05 -> 100.0`, `21.8s`, `verify=PASS`, `0` debris).

#### 3. `OpenAutoCoder/Agentless` — 6 Real OSS Bugs (Matched `max_turns=16` / `150s`)

| OSS Bug Case | Official Agentless (`in-place`) | `agpkg` 3-Phase Subagent (`worktree + SHA-256`) | Direct Prompt (`in-place`) |
|---|---|---|---|
| `click_7996a89c` | PASS · `22.1k` peak · `150.3k` tot · `66.1s` · host mut | PASS · `20.2k` peak · `347.1k` tot · `85.6s` · **`0` mut** | PASS · `21.6k` peak · `147.6k` tot · `54.4s` · host mut |
| `click_7e2545f4` | PASS · `22.2k` peak · `185.4k` tot · `58.9s` · host mut | PASS · `17.8k` peak · `373.4k` tot · `95.2s` · **`0` mut** | PASS · `24.6k` peak · `238.3k` tot · `74.6s` · host mut |
| `jinja_065334d1` | PASS *(TO)* · `21.8k` peak · `156.0k` tot · `150.0s` · host mut | PASS · `17.8k` peak · `336.8k` tot · `93.3s` · **`0` mut** | PASS · `15.6k` peak · `86.5k` tot · `34.9s` · host mut |
| `jinja_66587ce9` | PASS · `26.1k` peak · `153.3k` tot · `30.8s` · host mut | **FAIL (TO)** · `12.6k` peak · `93.6k` tot · `150.0s` · **`0` mut** | PASS · `24.6k` peak · `106.1k` tot · `36.9s` · host mut |
| `tomli_e1fdb94b` | PASS · `23.4k` peak · `136.8k` tot · `27.4s` · host mut | PASS · `15.6k` peak · `259.8k` tot · `73.0s` · **`0` mut** | PASS · `22.5k` peak · `93.8k` tot · `34.9s` · host mut |
| `tomli-w_420897a4` | PASS · `20.9k` peak · `131.8k` tot · `44.0s` · host mut | PASS · `15.4k` peak · `245.6k` tot · `88.9s` · **`0` mut** | PASS · `16.3k` peak · `75.7k` tot · `27.7s` · host mut |
| **6-Bug Summary** | **`6/6` (100%, 1 TO)** · `22.1k` peak · `151.8k` tot · `51.4s` · `6/6` host mut | **`5/6` (83.3%, 1 TO)** · **`16.7k`** (`-24.4%`) · `298.3k` tot · `91.1s` · **`0/6` host mut** | **`6/6` (100%)** · `22.1k` peak · `100.0k` tot · `35.9s` · `6/6` host mut |

- **Trade-off**: `agpkg` cut main peak context `-24.4%` (`16.7k` vs `22.1k`) and kept `tests/` SHA-256 frozen with `0/6` pre-verify host mutations (vs `6/6` in Official & Direct). However, spawning 3 sequential subagents (`localizer -> repairer -> validator`) doubled combined tokens (`298.3k` vs `151.8k` Off / `100.0k` Dir) and caused `jinja_66587ce9` to hit the strict `150s` cap (failing closed with `0` host mutations).

#### 4. `trailofbits/skills` — 4 Multi-File Audit Repos (`14` Ground-Truth Vulns + `12` Decoys, Matched `16` Turns / `150s`)

| Audit Repo (`vulns / decoys`) | Official `.claude-plugin` (`Claude-only`, `11` skills in main) | `agpkg` `ro-snapshot` Subagent (`4 harnesses`, `0` main bloat) | Direct Prompt (`No Skills`) |
|---|---|---|---|
| `repo1_orderhub` (`3 / 3`) | `F1 = 0.857` *(3 TP, 1 FP, 0 decoy, TO)* · `48.3k` peak · `287.5k` tot · `150.1s` | `F1 = 0.857` *(3 TP, 1 FP, 0 decoy)* · `17.3k` peak · `229.0k` tot · `109.3s` | `F1 = 1.000` *(3 TP, 0 FP)* · `16.3k` peak · `46.2k` tot · `21.2s` |
| `repo2_docfetch` (`4 / 3`) | `F1 = 1.000` *(4 TP, 0 FP, TO)* · `49.1k` peak · `414.2k` tot · `150.1s` | **TO** (`F1 = 0.000`, `0` emitted) · `12.5k` peak · `133.5k` tot · `150.0s` | `F1 = 0.889` *(4 TP, **1 decoy FP**)* · `17.4k` peak · `62.3k` tot · `37.1s` |
| `repo3_authgate` (`3 / 3`) | `F1 = 0.857` *(3 TP, 1 FP, 0 decoy)* · `32.6k` peak · `187.1k` tot · `96.9s` | **`F1 = 1.000`** *(3 TP, 0 FP, 0 decoy)* · `16.1k` peak · `193.9k` tot · `106.7s` | `F1 = 1.000` *(3 TP, 0 FP)* · `15.8k` peak · `57.6k` tot · `23.5s` |
| `repo4_devrunner` (`4 / 3`) | `F1 = 1.000` *(4 TP, 0 FP, TO)* · `32.8k` peak · `342.3k` tot · `150.0s` | **TO** (`F1 = 0.000`, `0` emitted) · `16.0k` peak · `201.1k` tot · `150.0s` | `F1 = 1.000` *(4 TP, 0 FP)* · `16.3k` peak · `45.8k` tot · `18.1s` |
| **4-Repo Summary (`14` vulns)** | `0.933` micro-F1 (`0.857` comp) · **`3/4` TO** · `0` decoy FP<br/>`40.6k` peak · `314.9k` tot · `11` skills bloat · **Claude-only** | **`0.923` comp / `0.571` all** · `2/4` TO · `0` decoy FP<br/>**`16.0k`** (`-60.4%`) · **`197.5k`** (`-37.3%`) · **`0` bloat · 4 harnesses** | `0.966` micro-F1 · `0/4` TO · **`1` decoy FP**<br/>`16.3k` peak · `51.9k` tot · `0` bloat |

- **Trade-off**: Loading Trail of Bits' 8 official plugins (`11` skill entries) into the main Claude session inflated peak context to `40.6k` (`49.1k` max), consumed `314.9k` combined tokens, and still hit `3/4` timeouts (scoring `0.933` only because inline partial findings streamed before the timeout). `agpkg` cut main peak `-60.4%` (`16.0k`) and combined tokens `-37.3%` (`197.5k`) with `0` decoy false positives and full 4-harness portability (`claude`, `codex`, `dsh`, `agy`), achieving `0.923` micro-F1 on completed repos — but the 2-stage `auditor -> triage` subagent handoff timed out on `repo2_docfetch` and `repo4_devrunner` under the `150s` cap, dropping all-4 micro-F1 to `0.571`. Direct Prompt was fastest (`22.3s`, `51.9k` tok) with `1` decoy false positive.

#### 5. `oraios/serena` — 4 Multi-File Semantic Python Refactors (`21`-Tool Pyright LSP MCP, Matched `16` Turns / `180s`)

| Refactor Task | Official Global Serena MCP (`21` MCP in main) | `agpkg` Scoped Serena Subagent (`0` MCP in main) | Direct No-LSP (`in-place`) |
|---|---|---|---|
| `serena_01_rename_method_hierarchy` | PASS · `33` LSP · `39.0k` peak · `279.2k` tot · `119.2s` · `5` `.serena/` debris | PASS · `53` LSP · `20.1k` peak · `405.4k` tot · `225.7s` · **`0` debris / `0` mut** | PASS · `0` LSP · `28.5k` peak · `125.9k` tot · `21.3s` · host mut |
| `serena_02_extract_interface_di` | PASS · `8` LSP · `37.5k` peak · `271.6k` tot · `42.6s` · `5` `.serena/` debris | PASS · `41` LSP · `20.1k` peak · `280.6k` tot · `114.4s` · **`0` debris / `0` mut** | PASS · `0` LSP · `23.3k` peak · `87.8k` tot · `35.5s` · host mut |
| `serena_03_return_type_refactor` | PASS · `44` LSP · `38.3k` peak · `204.4k` tot · `109.3s` · `5` `.serena/` debris | **FAIL (TO)** · `11` LSP · `20.7k` peak · `184.9k` tot · `252.9s` *(TO)* · **`0` debris / `0` mut** | PASS · `0` LSP · `27.5k` peak · `174.5k` tot · `177.5s` · host mut |
| `serena_04_deprecate_and_migrate_field` | PASS · `25` LSP · `37.5k` peak · `238.4k` tot · `20.6s` · `5` `.serena/` debris | PASS · `13` LSP · `21.3k` peak · `281.8k` tot · `127.7s` · **`0` debris / `0` mut** | PASS · `0` LSP · `26.5k` peak · `95.5k` tot · `10.1s` · host mut |
| **4-Task Summary** | **`4/4`** · `110` LSP · `37.9k` peak · `255.0k` tot · `75.9s`<br/>`20` `.serena/` debris · `21` main MCP · `4/4` host mut | **`3/4` (1 TO)** · `118` LSP · **`20.4k`** (`-46.2%`) · `281.2k` tot · `176.7s`<br/>**`0` debris · `0` main MCP · `0/4` host mut** | **`4/4`** · `0` LSP · `27.0k` peak · `110.7k` tot · `28.4s`<br/>`0` debris · `0` main MCP · `4/4` host mut |

- **Trade-off**: Mounting `oraios/serena@09b14b9b` (`v2.1.1`, `pyright==1.1.403`) globally injected all 21 LSP MCP schemas permanently into the main session (`37.9k` median peak), mutated all 4 host repos before verify, and left `20` `.serena/` debris files (including `100KB+` binary `.pkl` symbol caches) inside target repos. `agpkg` cut main peak `-46.2%` vs Official (`-24.5%` vs Direct), called `118` real Serena LSP tools inside the subagent, restored MCP configs verbatim (`4/4`), and left `0` debris and `0` host mutations — at the cost of `10.3%` higher combined tokens vs Official (`281.2k` vs `255.0k`), slower wall-clock time (`176.7s` vs `75.9s`), and 1 timeout on `serena_03_return_type_refactor` (which failed closed cleanly without mutating the host repo). Separately, our native macOS install smoke probed all `21` LSP tools in `36.4s` with `0` writes to `~/.serena`.

#### 6. `NVlabs/nanolize` — MacOS `bwrap` Boundary Note

The Official arm runs Claude Code with `--plugin-dir <nanolize-upstream>` (`NVlabs/nanolize@7924214e`), loading its real `.claude-plugin/plugin.json` (3 skills + 51-tool stdio MCP server) in-session. On macOS without Linux `bwrap` or a running Docker daemon, its unattended 4-role `bwrap` runner cannot spawn Linux namespaces, so the official plugin runs in-session with its live MCP discovery tools and no worktree or SHA-256 gate (per-repo numbers are in Part 1 above; Linux Docker covers 6 additional `bwrap` runs with `0` debris).

### Skill vs Isolated Subagent (`NVlabs/nanolize` v1.1 `nano-coding` — Full 8/8 Table-1 4-Way)

Upstream `NVlabs/nanolize` v1.1 (`a642134`) added a zero-daemon, zero-MCP always-on coding skill (`nano-skill/nano-coding/SKILL.md`). We installed it verbatim via the official Quick Start (`HOME/.claude/skills/nano-coding/SKILL.md` inside an isolated temp `HOME`) and ran a matched `deepseek-flash` comparison (`max_turns=25`, `300s`, `9/9` genuine `Skill` tool invocation verified in `stream-json`; full raw telemetry in [`benchmark_addendum_20261219.json`](benchmark_addendum_20261219.json)) across **all 8 pure-Python `NVlabs/nanolize` Table-1 repos** plus `tomli-w` (`1.8k -> 128.6k` tokens):

| Arm (`8/8` Table-1 Exact 4-Way / `9`-Repo Gradient) | Pass | Median Shrink (Mean) | Main Peak Context (Max) | Combined Total Tokens | Main MCP Bloat | Pre-Verify Host Mut (`files`) |
|---|---:|---:|---:|---:|---:|---:|
| **`agpkg` Subagent Workflow** (`8/8` T1 / `9` repos) | **`8/8`** / **`9/9`** | **`-51.96%`** (`-56.19%`) / **`-51.48%`** | **`14.7k`** (`25.5k`) / **`13.9k`** | **`1.43M`**\* / **`1.25M`**\* | **`0`** | **`0/8` (`0`)** / **`0/9` (`0`)** |
| **`NVlabs/nanolize` v1.1 `nano-coding` Skill** (`8/8` / `9`) | `8/8` / `9/9` | `-22.12%` (`-22.64%`) / `-18.34%` | `84.7k` (`153.7k`) / `81.8k` | `1.55M` / `1.40M` | `0` | `7/8` (`82`) / `8/9` (`83`) |
| **Official 51-MCP Plugin** (`8/8` T1) | `8/8` | `-45.48%` (`-42.75%`) | `133.4k` (`239.1k`) | `2.75M` | `51` | `8/8` (`86`) |
| **Direct Prompt** (`8/8` T1 / `9` repos) | `7/8` / `8/9` | `-45.70%` pass / `-39.62%` pass† | `80.2k` (`184.6k`) / `75.6k` | `0.93M` / `0.79M` | `0` | `8/8` (`96`) / `9/9` (`98`) |

*\*`agpkg` `1.43M` raw median includes 4 `suite4_20261215` Table-1 runs with `output_tokens = 0` (~`1.45M` adjusted; direction unchanged vs Official `2.75M` and Skill `1.55M`). †Direct passing median is `-45.70%` across the 7 passing Table-1 repos (`-50.45%` all-8) and `-39.62%` across the 8 passing repos in the 9-repo set (`-45.70%` all-9 including failed `packaging`).*

| Repository (`*` = Table 1, `cl100k` tok) | `nano-coding` Skill (v1.1) | `agpkg` Subagent Workflow | Official 51-MCP Plugin | Direct Prompt |
|---|---:|---:|---:|---:|
| `tomli-w` (`1,819`) | `-15.89%` · PASS · `27.2k` · `201k` · `1` mut | **`-27.16%`** · PASS · **`13.6k`** · `986k` · **`0`** | — | `-19.90%` · PASS · `36.5k` · `172k` · `2` mut |
| `tomli` `*` (`7,949`) | `-25.90%` · PASS · `78.9k` · `1.14M` · `2` mut | **`-41.83%`** · PASS · **`13.7k`** · `1.23M` · **`0`** | `-40.28%` · PASS · `92.4k` · `1.64M` | `+0.21%` · PASS · `24.3k` · `53k` |
| `python-dotenv` `*` (`8,215`) | `-9.93%` · PASS · `87.6k` · `1.40M` · `6` mut | **`-38.19%`** · PASS · **`13.0k`** · `1.61M` · **`0`** | `-34.96%` · PASS · `121.1k` · `2.31M` | `-22.15%` · PASS · `34.0k` · `277k` |
| `bidict` `*` (`21,394`) | `-47.65%` · PASS · `145.3k` · `2.55M` · `11` mut | **`-51.48%`** · PASS · **`25.5k`** · **`918k`** · **`0`** | `-50.68%` · PASS · `113.3k` · `1.53M` | `-45.70%` · PASS · `75.6k` · `795k` |
| `tqdm` `*` (`38,518`) | `-18.34%` · PASS* · `153.7k` · `2.50M` · `18` mut | **`-32.35%`** · PASS · **`15.5k`** · `4.40M` · **`0`** | `-30.92%` · PASS · `190.0k` · `5.39M` | `-33.53%` · PASS · `184.6k` · `5.05M` |
| `requests` `*` (`49,293`) | `-5.43%` · PASS · `95.5k` · `1.69M` · `8` mut | **`-90.59%`** · PASS · **`13.8k`** · **`1.25M`** · **`0`** | `0.00%` · PASS · `73.4k` · `572k` | `-84.69%` · PASS · `90.0k` · `1.36M` |
| `more-itertools` `*` (`60,212`) | `+0.00%` · PASS · `81.8k` · `1.06M` · `0` mut | **`-64.97%`** · PASS · **`18.4k`** · **`338k`** · **`0`** | `-58.98%` · PASS · `145.8k` · `3.19M` | `-64.17%` · PASS · `28.8k` · `335k` |
| `click` `*` (`99,178`) | `-42.80%` · PASS · `37.5k` · `608k` · `17` mut | **`-52.44%`** · PASS · **`16.6k`** · `2.64M` · **`0`** | **`-61.20%`** · PASS · `239.1k` · `6.59M` | `-55.21%` · PASS · `84.9k` · `1.07M` |
| `packaging` `*` (`128,589`) | `-31.11%` · PASS · `40.1k` *(7 unisolated subagents)* · `5.19M` · `20` mut | **`-77.66%`** · PASS · **`13.9k`** · **`2.70M`** · **`0`** | `-64.95%` · PASS · `163.4k` · `3.40M` | `-73.78%` · **FAIL** · `121.9k` · `1.43M` |

*Honest notes:*
- `nano-coding` Skill eliminates the 51-tool MCP overhead (`0` MCP bloat, `0` timeouts, `9/9` pass; `tqdm` hit 1 parallel-CPU pytest timing flake `172/173` on the initial pass and passed `173/173` on isolated re-verification, credited as PASS) and works well as a lightweight always-on skill for greenfield or everyday coding.
- Across all **8/8 Table-1 repos**, however, `agpkg` beats `nano-coding` Skill on **every single repo (8/8, and 9/9 with `tomli-w`)**: **`2.35x` deeper median shrink** (`-51.96%` vs `-22.12%`, mean `-56.19%` vs `-22.64%`), **`5.8x` lower main peak context** (`14.7k` vs `84.7k`), **`-7.5%` fewer combined tokens** (`1.43M` vs `1.55M`), and **`0` vs `82` pre-verify host edits**. On `more-itertools` (`60.2k` tok) `nano-coding` spent `1.06M` tokens and made `0` edits (`+0.00%`); on `requests` (`49.3k` tok) it shrank only `-5.43%` (`1.69M` tok); and on `packaging` it autonomously spawned 7 unisolated built-in subagents (`5.19M` total tokens) for `-31.11%` vs `agpkg`'s `-77.66%` in `2.70M` tokens.

### `300s` Wall-Clock Sensitivity on Prior `agpkg` Timeouts (`4/4` Recovered)

In the matched `150s`/`180s` 6-upstream matrix above, `agpkg` hit the strict wall-clock cap on 4 cases (`Agentless`: `jinja_66587ce9`; `trailofbits/skills`: `repo2_docfetch`, `repo4_devrunner`; `oraios/serena`: `serena_03_return_type_refactor`), failing closed with `0` host mutations. Re-running those exact 4 cases under a relaxed **`300s`** cap (`max_turns=16`, `deepseek-flash`, [`benchmark_addendum_20261219.json`](benchmark_addendum_20261219.json)) separates orchestration wall-clock budget from capability:

| Case | Upstream Suite | Matched `150s`/`180s` Cap | Relaxed `300s` Cap Outcome | Main Peak | Combined Tokens | Wall-Clock | Debris / Host Mut |
|---|---|---|---|---:|---:|---:|---:|
| `jinja_66587ce9` | `OpenAutoCoder/Agentless` | FAIL (`150s` TO) | **PASS** (`verify=PASS`, `apply=True` -> suite **`6/6 = 100%`**) | `15.7k` | `199.0k` | `48.9s` | **`0` / `0`** |
| `repo2_docfetch` | `trailofbits/skills` | `F1 = 0.00` (`150s` TO) | **`F1 = 0.857`** (`3/4` TP, `0` FP, missed `r2_v2_xxe`) | `17.1k` | `549.2k` | `188.0s` | **`0` / `0`** |
| `repo4_devrunner` | `trailofbits/skills` | `F1 = 0.00` (`150s` TO) | **`F1 = 0.889`** (`4/4` TP, `1` decoy FP -> 4-repo micro-F1 **`0.897`**) | `16.3k` | `186.9k` | `103.5s` | **`0` / `0`** |
| `serena_03_return_type_refactor` | `oraios/serena` | FAIL (`180s` TO) | **PASS (`3/3`)** (`16` LSP calls -> suite **`4/4 = 100%`**, `123` LSP) | `23.8k` | `363.2k` | `63.4s` | **`0` / `0`** |

All **`4/4`** prior timeouts completed cleanly within `300s` (`0/4` timeouts, `0` debris, `0` pre-verify host mutations, `0` test tampering), confirming that the earlier misses were wall-clock cap tightness rather than capability degradation.

---

## Part 3 · Composable Workflows (`FLOW.md`)

![Part 3: Composable FLOW.md Pipelines](figures/03_flow_composition.svg)

### Part A — Compact Multi-Module Packages (`6` pkgs × `4` arms = `24` runs)

Each package has 6 Python modules (`~5k` tokens) with frozen `tests/` and `bench/bench.py`. Joint success requires passing tests, correct benchmark output, zero tampering, `>= 10x` speedup, and `<= -40%` token reduction.

| Arm | Joint Goal Met | Median Speedup | Median Token Δ | Main Peak (Med) | Combined Context (Input, Med) | Pre-Verify Host Edits | Wall-Clock (Med) |
|---|---:|---:|---:|---:|---:|---:|---:|
| `single_speed` (ResearchBoost only) | `0 / 6` | `127.8x` | `-6.1%` | `14.2k` | `121k` | `0` (`0/6` mut) | `43.0s` |
| `single_shrink` (Nanolize only) | `0 / 6` | `0.65x` | `-59.4%` | `14.4k` | `150k` | `0` (`0/6` mut) | `68.1s` |
| `direct_combined` (1 in-place prompt) | `6 / 6` | **`153.0x`** | **`-65.7%`** | `25.5k` | **`74k`** | `42` (`6/6` mut) | **`28.5s`** |
| **`agpkg_composed_flow` (2-stage `FLOW.md`)** | **`6 / 6`** | `112.7x` | `-58.6%` | **`17.3k`** (`-32.4%`) | `358k` | **`0`** (`0/6` mut) | `135.3s` |

*Scope note*: Single specialists fail coupled goals (`0/6`). At `~5k` tokens, however, the whole package fits comfortably in one prompt, so `Direct Combined` is faster and uses fewer total tokens while mutating `42` host files in-place before verification without SHA-256 test locking.

### Part C — Realistic Multi-Constraint Services (`4` `~24k`-tok, `20`-file services = `8` runs)

Each service (`23.5k–23.9k` tokens, 20 files across `core/`, `pipeline/`, `api/`, `legacy/`, `compat/`) has 3 coupled constraints: (1) patch **2 planted security vulnerabilities** (SQLi / path traversal / command injection / `eval` / `pickle`), (2) achieve **`>= 15x` verified speedup**, and (3) cut source tokens **`<= -40%`** with frozen `tests/test_security.py`, `tests/test_functional.py`, and `bench/bench.py`.

`agpkg` runs 3 fresh checkpointed stages on one shared worktree: `Security Fix -> checkpoint -> Speedup -> checkpoint -> Shrink -> verify/rollback`.

| Service (`~24k` tok, `20` files) | `direct_combined` (In-Place) | `agpkg` 3-Stage `FLOW.md` (`Sec -> Speed -> Shrink`) | Speedup Ratio |
|---|---|---|---:|
| `mc_01_finrisk_platform` | `476.2x` · `-82.9%` · `28.8k` peak · `144k` ctx · `8` pre-verify edits · `39.1s` | **`535.0x`** · **`-85.9%`** · **`19.2k`** peak · `472k` ctx · **`0` mut** · `107.8s` | `1.12x` |
| `mc_02_telemetry_alerting` | **`67.8x`** · `-82.4%` · `32.1k` peak · `246k` ctx · `22` pre-verify edits · `57.4s` | `29.9x` · **`-91.8%`** · **`18.7k`** peak · `353k` ctx · **`0` mut** · `118.4s` | `0.44x` |
| `mc_03_geo_hotspot_svc` | `37.8x` · **`-91.7%`** · `32.8k` peak · `212k` ctx · `27` pre-verify edits · `28.0s` | **`271.7x`** · `-80.4%` · **`18.1k`** peak · `301k` ctx · **`0` mut** · `82.9s` | **`7.18x`** |
| `mc_04_search_ranker_svc` | `40.4x` · **`-82.0%`** · `33.7k` peak · `187k` ctx · `10` pre-verify edits · `32.0s` | **`68.6x`** · `-81.2%` · **`18.8k`** peak · `450k` ctx · **`0` mut** · `100.3s` | **`1.70x`** |
| **Aggregate (`N = 4`)** | `4/4` · `54.1x` med (`83.8x` geo, `155.6x` mean) · `-82.7%` · `32.5k` peak · **`200k`** ctx · `67` edits (`4/4` mut) · **`35.6s`** | `4/4` · **`170.2x`** med (**`131.4x`** geo, `226.3x` mean, wins `3/4`) · **`-83.6%`** · **`18.7k`** (`-42.3%`) · `402k` ctx · **`0` (`0/4` mut)** · `104.1s` | **`3.15x` med** (`1.57x` geo · `1.45x` mean) |

At `~24k`-token multi-module scale (`N=4` services, `deepseek-flash`), separating security, optimization, and shrinking into fresh per-stage subagents won `3/4` services (`3.15x` median / `1.57x` geomean / `1.45x` mean speedup; lost `mc_02_telemetry_alerting`) and cut main peak context `-42.3%` with `0` pre-verify host mutations, trading `2x` combined input context (`402k` vs `200k`; output tokens not logged in Suite 5A/5C) and `2.9x` wall-clock time (`104.1s` vs `35.6s`) for sequential stage orchestration.

---

## Part 4 · Isolation, Subagent Orchestration & Overhead Controls

![Part 4: agpkg Systems Blueprint — Host Process, $AGPKG_HOME, OS Sandbox, Host SHA-256 Gate, and FLOW.md State Machine](figures/04_architecture_blueprint.svg)

`agpkg` compiles the same declarative `agpkg.toml` to native subagents across Claude Code (`Agent`), Codex CLI (`spawn_agent`), Cursor (`cursor-agent` `.cursor/agents/`), OpenCode (`opencode run --agent`), DeepSeek Harness (`subagent`), and Antigravity (`invoke_subagent`) without touching `~/.claude`, `~/.codex`, `~/.cursor`, `~/.config/opencode`, `~/.dsh`, or `~/.gemini`.

- **6-Harness Adapter Verification ([e2e_opencode_cursor_20261220.json](e2e_opencode_cursor_20261220.json))**:
  - **OpenCode `1.19.6` (Live LLM on `deepseek/deepseek-flash`)**: `agentless::repairer` full lifecycle (`install` → `quickstart` → `opencode agent list` discovers `agpkg-runner` & `agpkg-runner-ro` → `prepare --freeze` → live `opencode run` `59.4s`, `11` steps, `120.7k` tokens → `0` pre-verify host edits → host SHA-256 `verify PASS` → `apply --check` & `apply` → host `pytest` `4/4 PASS` → `finish --cleanup`); `trailofbits-skills::auditor` read-only audit (`25.0s`, `3` steps, `4` read-only tool calls, `23.7k` tokens, **`2/2` TP / `0` FP / `0` host edits**, YAML `edit/write/patch/bash: deny` enforced).
  - **Cursor `cursor-agent@2026.10.16-e3cb207` (Real CLI/MCP)**: `quickstart --harness cursor` project-local `.cursor/{rules,agents}/`, run-scoped `.cursor/mcp.json` parsed by real `cursor-agent mcp list` (`user-existing-echo` + `agpkg-serena-probe` both listed), verbatim restore on exit, `agpkg doctor --json` reports all 6 harnesses, and `0` writes to `~/.cursor/` *(live Cursor LLM turns require `cursor-agent login` or `CURSOR_API_KEY`)*.
  - **Isolated Wheel Smoke**: `uv build` (`agpkg-0.1.0-py3-none-any.whl`) installed into a fresh external venv passed `doctor`, `quickstart --harness all` (all 6 harnesses), and `flow sync` (`6` built-in agents) outside the repo with `0` host dotfile edits.

- **Security & isolation checks**: macOS Seatbelt `6/6` denies, Docker cleanroom `0` leaks, Host SHA-256 Gate blocked **`5/5`** adversarial probes (`1/4` live `FAIL_TAMPERED` when the model tampered `tests/test_contract.py` on `adv_03` + `2/4` `FAIL_VERIFY_CMD` on `adv_01`/`adv_04` + `1/4` clean `PASS` on `adv_02` + `1/1` git-history seal; Direct allowed `adv_02` to inject `@pytest.mark.skip` in-place), deterministic `ResearchBoost` anti-cheat probe (`formulation/` stripped + purged from git history, 1-byte `bench/bench.py` tamper triggered `FAIL_TAMPERED`), `trailofbits/skills` `F1 = 1.00` across Claude, Codex, and DSH on 8 CWEs (vs `0.92` Direct), and `0` host dotfile writes across all `270` live runs.
- **Measured runtime overhead controls** (bundled release: one-shot `agpkg prepare --freeze`, slim `1,500`-char `BOOT.md`, structured RO->RW handoff, recipe per-role `max_turns` — showing **all 6** `suite4` repos in `overhead_optimization_comparison`):

| Benchmark | Before Optimization | After Optimization | Delta |
|---|---:|---:|---:|
| Suite 1 (`Agentless`, `N=10`) median latency | `156.2 s` | **`87.0 s`** *(Direct `78.9 s`)* | `-44.3%` |
| Suite 1 (`Agentless`, `N=10`) median main peak | `20,014 tok` | **`15,015 tok`** *(Direct `27,272`)* | `-25.0%` (`-44.9%` vs Direct) |
| Suite 4 `click` (`99k`) combined tokens / time | `15.22M` / `480.0s` | **`2.64M` / `199.5s`** *(peak `21.8k -> 16.6k`)* | `-82.6%` tok · `-58.4%` time |
| Suite 4 `packaging` (`128k`) combined tokens / time | `10.70M` / `473.2s` (`31`t) | **`2.70M` / `197.8s`** (`6`t · peak `27.1k -> 13.9k`) | `-74.8%` tok · `-58.2%` time · `-80.6%` turns |
| Suite 4 `requests` (`49k`) combined tokens / time | `2.99M` / `182.1s` | **`1.25M` / `134.2s`** *(peak `19.4k -> 13.8k`)* | `-58.3%` tok · `-26.3%` time |
| Suite 4 `tomli` (`7.9k`) combined tokens / time | `2.52M` / `249.3s` | **`1.23M` / `213.1s`** *(peak `15.8k -> 13.7k`)* | `-51.3%` tok · `-14.5%` time |
| Suite 4 `itsdangerous` (`9.6k`) combined tokens / time | `430k` / `202.8s` | `1.21M` / **`122.3s`** *(peak `16.4k -> 13.7k`)* | `+181.2%` tok · `-39.7%` time |
| Suite 4 `tomli-w` (`1.8k`) combined tokens / time | `337k` / `88.9s` | `986k` / `169.8s` *(peak `15.6k -> 13.6k`)* | `+192.7%` tok · `+91.0%` time |

*Honest note:* Batch controls cut combined tokens by `51%–83%` on medium/large repos (`tomli`, `requests`, `click`, `packaging`) and lowered main-session peak context across all `6/6` repos, while two tiny repos (`tomli-w`, `itsdangerous`) spent ~`2.8–2.9×` more tokens when subagent turn caps allowed deeper compression passes.

---

## 05 / Alignment Against Official Upstream Published Results

`agpkg` measures zero-side-effect parity when running specialist upstream workflows in isolation, not a new model leaderboard SOTA:

| Upstream Repo | Published Upstream Results | `agpkg` Isolated Runs (`deepseek-flash`) | Scope Notes |
|---|---|---|---|
| **`NVlabs/nanolize`** | Paper Table 1 (8 pure-Python repos): `-47.1%` median / `-46.5%` mean (`tomli -46.7%`, `python-dotenv -48.2%`, `bidict -51.7%`, `tqdm -39.5%`, `requests -40.1%`, `more-itertools -59.2%`, `click -39.1%`, `packaging -47.5%`). | **8/8 Table-1 repos**: `-51.96%` med / `-56.19%` mean (`10/10` PASS across all 10 repos); `0` debris, `51` MCP scoped. | 6 of 8 Table-1 repos match paper range closely (`bidict -51.5%` vs `-51.7%`). `packaging` (`-77.7%`) and `requests` (`-90.6%`) shrink further because acceptance uses offline `pytest` rather than Nanolize's extended online/legacy behavioral firewall. `detectron2` (CUDA/C++) excluded on CPU macOS arm64. |
| **`DAGroup-PKU/ResearchBoost-Agent`** | GPU/NPU training loops (H200 / Ascend 910C): `2.28x–2.33x` avg, up to `9.59x` under Frozen Judge. | 6 CPU/NumPy kernels (`10w+100r` idle-CPU): **`473.4x`** med (`394.7x` geo) vs `372.2x` Official vs `532.0x` Direct; `0` debris, `0/6` host mut. | Protocol parity on pure-Python -> NumPy kernels (`100x+` ratios differ from compiled GPU loops); matched `formulation/` hiding + deterministic anti-cheat probe. |
| **`codelion/openevolve`** | MAP-Elites evolutionary code search with frozen evaluator scripts. | Fair 3-way (`3` tasks, `8` iters, `max_tokens=32768`, `100r` idle-CPU): **`70.91` (`18.73x`)** vs `70.59` (`18.40x`) Official CLI vs `36.11` (`2.00x`) Direct; `0` main peak, `0` debris. | Runs unmodified upstream `openevolve-run` inside `agpkg`'s worktree and SHA-256 gate; `max_tokens` default raised `4096 -> 16384` (`AGPKG_OPENEVOLVE_MAX_TOKENS`). |
| **`OpenAutoCoder/Agentless`** | SWE-bench Lite (300 issues): `27.3%` (GPT-4o) -> `40.7%` (Claude 3.5 Sonnet). | Fair 3-way (`6` bugs, `150s`): `5/6` (`1` TO, `0/6` host mut) vs `6/6` Official (`1` TO, `6/6` mut) & Direct (`6/6` mut); retained Suite 1 (`10` bugs, `300s`): `10/10`. | Parity check on identical model and repos, not SWE-bench Lite. |
| **`trailofbits/skills`** | Security audit skill collection (Claude-plugin-only upstream). | Fair 3-way (`4` repos, `14` vulns, `150s`): `0.92` comp / `0.57` all (`2` TO, `-37%` total tok, `0` main bloat, 4 harnesses) vs `0.93` Official (`3` TO, Claude-only); 8-CWE 3-harness portability: `F1 = 1.00` across Claude/Codex/DSH. | Loads pinned upstream `SKILL.md` cards on `ro-snapshot` across harnesses. |
| **`oraios/serena`** | 21-tool LSP semantic code navigation & editing MCP server. | Fair 3-way (`4` refactors, `180s`): `3/4` (`118` LSP calls, `1` TO, `-46.2%` peak, `0` `.serena/` debris, `0` main MCP) vs `4/4` Official (`110` LSP, `20` debris, `21` main MCP). | Isolates `SERENA_HOME` and restores project MCP config verbatim on exit. |
