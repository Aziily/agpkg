# Roadmap

`agpkg` is an environment manager and subagent runtime for specialist coding workflows (speedup, code shrinking, evolutionary search, security audit). We do not plan to wrap generic coding agents; the focus is on harness adapters, env-scoped MCP tooling, and runtime stability for `v0.2.x`.

Open a [Feature Request](../.github/ISSUE_TEMPLATE/feature_request.yml) (`feat`) or [Agent Export](../.github/ISSUE_TEMPLATE/agent_export.yml) (`export`) issue if you want to pick up an item, and read [CONTRIBUTING.md](../CONTRIBUTING.md) before opening a PR.

---

## Shipped (`v0.1.0`)

- [x] **Declarative Recipe Schema (`v1.0` / `v1.1`)**: `agpkg.toml` with 40-char Git SHA pinning (`upstream.lock`), 4-level coordinates (`<kind>::<source>::<agent>::<branch>`), `lineage.tier`, and per-role `readonly` / `max_turns` budgets.
- [x] **5 Native Harness Adapters (5/5 Live-LLM Verified)**: Claude Code (`claude`), Codex CLI (`codex`), OpenCode (`opencode`), DeepSeek Harness (`dsh`), and Antigravity (`agy`), plus loopback protocol bridges (`responses`, `gemini`) and zero writes to global dotfiles (live OpenCode E2E & wheel smoke in [`e2e_opencode_20261220.json`](benchmarks/e2e_opencode_20261220.json)).
- [x] **11 Built-in Recipes + `serena` Env Tool Pack**: `brainstorm`, `coder`, `debugger`, `verifier`, `deep-code-review`, `agentless`, `researchboost`, `researchboost--asm-opt`, `nanolize`, `openevolve`, `trailofbits-skills`, and `tools/serena`.
- [x] **Isolation & Verification Plane**: Ephemeral `git-worktree` / `ro-snapshot`, physical `hidden_paths` stripping with git-history sealing, host-side SHA-256 `freeze`/`verify` (`FAIL_TAMPERED`), fail-closed `agpkg apply`, and secret redaction.
- [x] **`FLOW.md` Composition & Offline Canvas**: `[agent]`, `[workflow]`, and `[tool]` (`loop`, `hook`, `gate::*`) on one shared worktree, with round-trip Draw.io HTML rendering (`agpkg flow render` / `decompile`).
- [x] **Project Lockfiles & Benchmarks**: `agpkg install`, `agpkg project init`, `agpkg sync --frozen` (`agpkg.project.toml` + `agpkg.lock.json`), non-secret `agpkg profile`, and 257 live benchmark runs (including 93 fair 6-upstream 3-way runs) + 3 native smokes ([`benchmark_results_20261218.json`](benchmarks/benchmark_results_20261218.json)).

---

## Planned (`v0.2.x`)

### 1. Harness Adapters (`src/agpkg/adapters/`)

Following [docs/ADAPTER_GUIDE.md](ADAPTER_GUIDE.md) with project-local bootloaders and zero global dotfile edits:

- [x] **OpenCode (`opencode`)**: Native read-only (`edit`/`write`/`patch`/`bash: deny`) & writable role compilation (`.opencode/agents/`, `opencode.json`) with live E2E verified on `opencode@1.19.6` + `deepseek/deepseek-flash`.
- [ ] **Future community adapters**: Additional harnesses with native subagent / headless execution support can be added declaratively following [docs/ADAPTER_GUIDE.md](ADAPTER_GUIDE.md).
- [ ] **Custom Harness Transport Extensions (`CustomHarnessSpec` in `src/agpkg/harnesses.py`)**:
  - `transport: "http"`: Remote HTTP/Webhook subagent transport with fail-closed SSRF guardrails (DNS/IP private-network & loopback blocklists unless explicitly opt-in, scheme/redirect validation) and strict Bearer token `auth_env_vars` indirection (zero plaintext keys stored in `harnesses.json`).
  - `transport: "mcp-stdio"`: Native `mcp-stdio` subagent/tool-server adapter transport reusing isolated per-run process bounds (`shell=False`, explicit env allowlisting, and deterministic teardown).

### 2. Registry & PyPI `0.2.x`

- [ ] **Env-Scoped MCP Registry (`tools/`)**: Expand `tools/` beyond `serena` with isolated, SHA-pinned MCP tool packs (AST search, DB/container inspection, doc indexing) mounted strictly per run and restored on `agpkg finish`, plus `agpkg tools list/inspect` capability metadata.
- [ ] **Parallel `FLOW.md` Branches**: Run independent read-only stages concurrently (e.g., security audit + performance profiling on a shared `ro-snapshot`) with deterministic merge checkpoints.
- [ ] **Signed OIDC PyPI Releases (`0.2.x`)**: Stable `pip install agpkg` / `uv tool install agpkg` wheels and sdists published via GitHub Actions OIDC with `SHA256SUMS.txt`.
- [ ] **Per-Stage Telemetry (`agpkg inspect-run --metrics`)**: Standardized wall-clock, peak context, combined token, and turn-budget summaries across harnesses.
- [ ] **Opt-In Container Profile (`--isolation container`)**: Optional container wrapper around `agpkg run` for untrusted repos that require strict syscall and network egress confinement.

---

## Non-Goals

To keep the core small (`pydantic` + `typer`, no daemon):

- **Wrapping generic coding agents**: `agpkg` targets specialist capability workflows (such as speedup, shrinking, evolutionary search, and auditing), not wrapping general-purpose coding agents. No new agent exports are planned right now.
- **Building another LLM loop**: Reasoning loops and tool execution stay inside your existing harness.
- **Global state or background daemons**: `agpkg` does not run a daemon and never edits `~/.claude`, `~/.codex`, `~/.dsh`, `~/.gemini`, or `~/.config`.
- **Per-repo Python glue**: Community recipes under `recipes/` must stay declarative (`agpkg.toml` + `upstream.lock` + `install.sh` + `prompts/`), not custom Python modules in `src/agpkg/integrations/`.
