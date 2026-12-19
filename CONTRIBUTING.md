# Contributing to `agpkg`

Thank you for your interest in contributing to `agpkg`! Please read our [Code of Conduct](CODE_OF_CONDUCT.md), [Architecture Guide](docs/ARCHITECTURE.md), [Community Roadmap](docs/ROADMAP.md), and [Security Policy](SECURITY.md) before opening an issue or pull request.

---

## 0. Contribution Tracks & Commit Conventions (`bug` · `fix` · `feat` · `export`)

All issues and pull requests follow four explicit tracks so reviews stay fast and predictable:

| Track | Issue Template | PR / Commit Prefix | Required Gate |
|---|---|---|---|
| **Bug Report (`bug`)** | [Bug Report](.github/ISSUE_TEMPLATE/bug_report.yml) | — | Redacted `agpkg doctor --json`, OS/Harness info, minimal repro steps, zero secrets. |
| **Bug Fix (`fix`)** | Link to `[Bug]` issue | `fix(<scope>): ...` | Regression unit/integration test reproducing the bug + `ruff` + offline pytest green. |
| **Feature (`feat`)** | [Feature Request](.github/ISSUE_TEMPLATE/feature_request.yml) | `feat(<scope>): ...` | Preserves zero host dotfile pollution & native subagent-first design + unit tests + docs update. |
| **Agent Export (`export`)** | [Agent Export](.github/ISSUE_TEMPLATE/agent_export.yml) | `export(<agent>): ...` | Request an integration (`owner/repo`, no PR required) **or** submit a declarative-only package (`agpkg.toml`, `upstream.lock`, `install.sh`, `workflow.md`, `prompts/`), 40-char SHA pin, per-role `max_turns`, `agpkg recipe validate`, and honest `tier`. |

Other housekeeping PRs use `docs(<scope>): ...`, `refactor(<scope>): ...`, or `chore(<scope>): ...`.

---

## 1. Local Development Setup

`agpkg` targets Python 3.11+ and uses [`uv`](https://docs.astral.sh/uv/) for environment and dependency management.

```bash
git clone https://github.com/Aziily/agpkg.git
cd agpkg

# Create/sync virtual environment with dev dependencies (pytest, ruff)
uv sync --dev

# Verify local prerequisites and sandbox backends
uv run agpkg doctor --json

# Lint and static checks
uv run ruff check .

# Run the fast, zero-API-cost offline test suite
uv run pytest -m "not live_llm and not docker_cleanroom" -q
```

For isolated harness testing (`claude`, `agy`, `codex`, `dsh`), local protocol bridges, and live E2E test guidelines (both Linux and macOS), see [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md). For the full module layout, 5-stage run lifecycle, and 3-pillar `FLOW.md` engine, see [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

### Code Standards & Architecture Guardrails

- **Python 3.11+ & Minimal Core**: Keep core dependencies strictly limited to `pydantic` and `typer`; use `from __future__ import annotations`, full type annotations (`src/agpkg/py.typed`), and Pydantic v2 `extra="forbid"` schemas.
- **Ruff Formatting & Linting**: `uv run ruff check .` (`line-length = 100`, rules `E, F, I, UP, B, SIM`) must exit cleanly with 0 warnings.
- **Zero Global Pollution**: Never read or write `~/.claude`, `~/.codex`, `~/.dsh`, `~/.gemini`, or `~/.config`. Always isolate `AGPKG_HOME` and harness config dirs under `tmp_path` in tests.
- **Secret Redaction**: Route persisted logs, JSON state, and diagnostics through `agpkg.redaction.redact_secrets()` / `SecretRedactingFilter`. Never store raw API keys in `profiles.json` or test fixtures.
- **Declarative-First Packaging**: Keep `recipes/<name>/` and `tools/<name>/` purely declarative; do not add per-repo glue code to `src/agpkg/integrations/`.

---

## 2. Request or Contribute a New Agent Integration (Declarative-First)

You do **not** have to write a PR to propose a new specialist agent — we welcome both community requests and declarative export PRs:

- **Option A · Request an integration (no PR required):** Open an [Agent Export issue](.github/ISSUE_TEMPLATE/agent_export.yml) naming the upstream repo in unified `owner/repo` format (e.g., `NVlabs/nanolize`, `OpenAutoCoder/Agentless`) and briefly describing why `agpkg` isolation helps. Maintainers or community contributors can pick it up from there.
- **Option B · Submit a declarative export PR (`export(<agent>): ...`):** Package multi-step **Workflow Agents** under `recipes/<name>/` (or env-scoped MCP tool packs under `tools/<name>/`) using **pure declarative Schema v1.0 / v1.1 `agpkg.toml`**.

> **Custom `FLOW.md` pipelines:** If you want to compose existing specialists into a custom multi-stage workflow without adding a new upstream recipe, author `.flow.md` files under `.agpkg/custom/markdown/` and run `agpkg flow sync --target .` to keep `.agpkg/custom/webui/*.html` synchronized bidirectionally.

> **Architecture Boundary (Declarative-First):** New upstream recipes **must not** add per-repository Python glue to `src/agpkg/integrations/`. Express isolated dependencies, `.pth` wiring, CLI shims, env-scoped `[[mcp]]` servers, read-only/hidden paths, and verification commands declaratively inside `agpkg.toml`. Core environment isolation stays decoupled from optional modules (`bridges/`, `flow/html_compiler.py`).

### Standard Package Anatomy (`recipes/<name>/` or `tools/<name>/`)

```text
recipes/<name>/               # or tools/<name>/ for reusable env-scoped MCP tool packs
├── agpkg.toml                # Declarative Schema v1.1 config (.venv, shims, [[mcp]], isolation, roles, fidelity)
├── upstream.lock             # Exact 40-char Git commit SHA matching [agent].upstream_ref
├── install.sh                # Zero-pollution 1-command installer (`bash install.sh` == `agpkg install <name>`)
├── workflow.md               # Role topology, handoff artifacts, and orchestration playbook
└── prompts/                  # Role prompt cards (local://prompts/<role>.md or upstream://...)
```

### Step 1: Scaffold with `agpkg recipe new` (or `agpkg wrap`)

Start by scaffolding and auto-pinning an upstream `owner/repo` to a 40-char SHA:

```bash
uv run agpkg recipe new <name> --kind <plan|build|optimize|verify|research> \
  --from-repo github:owner/repo --install --json
```

(Or use `uv run agpkg wrap https://github.com/owner/repo --out recipes/<name>` for deep repo inspection; use `--dry-run` to preview without writing files.)

### Step 2: Complete the Schema v1.1 Checklist

Before submitting a recipe PR, verify every item below:

- **40-character commit SHA pinning**: Any recipe with a remote `[agent].upstream_repo` (`https://`, `ssh://`, `git@`, `git://`) **must** pin an exact 40-hex-character commit SHA in `[agent].upstream_ref` (never a mutable branch like `main` or a tag).
- **4-level `[lineage]` coordinate**: Set `kind`, `source`, `branch = "main"`, and an honest `tier` (`"experimental"`, `"install_tested"`, or `"verified_live"`).
- **Workflow playbook (`workflow.md`)**: Include `recipes/<name>/workflow.md` referenced by `[workflow].guide = "local://workflow.md"`, plus `recommended_flow` and concise orchestration notes explaining stages, handoff artifacts, and checkpoints.
- **Role prompts, `max_turns` & read-only separation**: Define `[[roles]]` with clear `id`, `phase`, `prompt_source` (`local://...` or `upstream://...`), `allowed_tools`, and explicit per-role `max_turns` budgets (e.g., `16–20` for read-only roles, `25–40` for writable/iterative roles; falls back to `[harness].max_turns`). Mark read-only roles (e.g., `reviewer`, `triage`, `localizer`, `auditor`, `verify`) with `readonly = true` so the coordinator dispatches `agpkg-runner-ro`.
- **Standardized package layout (`recipes/<name>/` or `tools/<name>/`)**: Include `agpkg.toml`, `upstream.lock` (matching the pinned 40-char SHA), `install.sh` (zero-pollution 1-command installer), `workflow.md`, and `prompts/`.
- **Sandbox & Frozen Judge protection**:
  - Set `[isolation]` (`workspace_mode`, `sandbox`, `readonly_paths`, `hidden_paths`).
  - Set `[fidelity]` (`hash_protected_globs` for immutable tests/evaluators/judges, `verify_command`, and `cleanup_command` if the workflow spawns background processes).
  - Never weaken or bypass upstream sandboxing, role firewalls, or verification guards.
- **Zero path escapes**: All `local://` and `upstream://` paths must remain strictly inside the recipe directory or pinned upstream store (no `..` traversal or external symlinks).

### Step 3: Test Locally via `agpkg recipe add` & `agpkg playbook`

Validate your recipe end-to-end as an external user would install and inspect it:

```bash
# Install your local recipe directory into an isolated $AGPKG_HOME
AGPKG_HOME=/tmp/agpkg-recipe-test uv run agpkg recipe add ./recipes/<name>

# Inspect the rendered workflow playbook and role topology
AGPKG_HOME=/tmp/agpkg-recipe-test uv run agpkg playbook <name>
AGPKG_HOME=/tmp/agpkg-recipe-test uv run agpkg roles <name> --json

# Run catalog, schema, and playbook unit tests
uv run pytest tests/unit/test_schema.py tests/unit/test_catalog.py tests/unit/test_playbook.py -q
```

If your recipe belongs in the curated bundled catalog under `recipes/`, also add a unit test or verify that existing catalog validation passes cleanly.

---

## 3. How to Contribute a Derivative Recipe

Derivative recipes specialize an existing base workflow (for example, domain-specific optimization rules or language-specific review criteria) **without copying upstream source code or duplicating base invariants**.

### Create a Derivative Branch

```bash
uv run agpkg derive <base_ref> \
  --branch <domain-branch> \
  --overlay-notes "Concise summary of the domain specialization" \
  --prompt-overlay path/to/overlay.md
```

By default, derivatives are written to `recipes/derivatives/<agent>--<branch>/` (or under `$AGPKG_HOME/recipes/derivatives/` when installed from a wheel).

### Check Lineage & Sync Status

Inspect the ancestry graph and verify that every derivative's `parent_upstream_ref` matches its parent's pinned `upstream_ref`:

```bash
uv run agpkg lineage
uv run agpkg sync-check --strict
```

`agpkg sync-check --strict` exits with code `1` if any derivative is `drifted` or `orphaned`.

### Rebase After a Parent SHA Bump

When a base recipe updates its pinned `upstream_ref`, rebase derivatives atomically:

```bash
uv run agpkg rebase <derivative-coord-or-slug>
uv run agpkg sync-check --strict
```

---

## 4. Adding a New Harness Adapter

To add support for a new coding agent harness (such as Cursor, Windsurf, OpenCode, or Gemini CLI), follow the technical checklist in [`docs/ADAPTER_GUIDE.md`](docs/ADAPTER_GUIDE.md).

---

## 5. Pull Request Expectations

Before marking a PR ready for review, verify:

1. **Linting is clean**: `uv run ruff check .` passes with zero warnings or errors.
2. **Offline tests pass**: `uv run pytest -m "not live_llm and not docker_cleanroom" -q` passes 100%.
3. **Zero secret leaks**: Never commit API keys, bearer tokens, `.env.local`, or unredacted transcripts. Route logs, state files, and CLI payloads through `agpkg.redaction.redact_secrets` / `SecretRedactingFilter`.
4. **Zero host dotfile pollution**: Code and tests must never write to `~/.claude`, `~/.gemini`, `~/.codex`, `~/.dsh`, or `~/.config`. Always isolate `AGPKG_HOME` and harness config directories under `tmp_path` in tests.
5. **Reproducible recipes**: Remote upstream recipes pin 40-char commit SHAs, preserve upstream security/fidelity invariants, and pass `agpkg sync-check --strict` if derivatives exist.
6. **Portable documentation**: Never commit machine-specific absolute home paths in docs, rules, tests, or scripts.

---

## 6. Maintainer PyPI Release Process (OIDC Trusted Publishing)

Releases are published automatically via [`.github/workflows/release.yml`](.github/workflows/release.yml) using PyPI Trusted Publishing (OIDC — no long-lived PyPI API tokens):

1. Configure PyPI Trusted Publisher once on PyPI for project `agpkg`:
   - **Owner**: `Aziily`, **Repository**: `agpkg`, **Workflow**: `release.yml`, **Environment**: `pypi`.
2. Bump `version` consistently in both `pyproject.toml` and `src/agpkg/__init__.py`, and move items in `CHANGELOG.md` under the new version heading.
3. Verify locally:
   ```bash
   uv run ruff check .
   uv run pytest tests/unit tests/integration -q
   uv build --out-dir /tmp/agpkg-release-check && rm -rf /tmp/agpkg-release-check
   ```
4. Tag and push `vX.Y.Z` (`git tag -a vX.Y.Z -m "Release vX.Y.Z" && git push origin vX.Y.Z`). The workflow validates tag == `pyproject.toml` == `agpkg.__version__`, runs lint + offline tests, builds sdist & wheel, smoke-tests the wheel in an isolated venv outside the repo, publishes to PyPI via OIDC, and creates the GitHub Release with `SHA256SUMS.txt`.
