"""Unit tests for custom CLI harness registry, CustomCliAdapter, and schema extensions."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from agpkg.adapters import CustomCliAdapter, get_adapter
from agpkg.dispatch import dispatch_subagent
from agpkg.errors import AgpkgError, RecipeValidationError
from agpkg.harnesses import (
    CustomHarnessSpec,
    get_custom_harness,
    get_harnesses_path,
    get_harnesses_root_dir,
    get_isolated_harness_bin_dir,
    get_isolated_harness_dir,
    get_isolated_harness_home_dir,
    provision_isolated_harness,
    register_custom_harness,
    remove_custom_harness,
    resolve_custom_harness_binary,
)
from agpkg.harnesses import test_custom_harness as probe_custom_harness
from agpkg.quickstart import ALL_HARNESSES, detect_installed_harnesses
from agpkg.schema import Recipe, RunState, RunStatus
from tests.helpers.mock_harness import create_mock_harness_script, register_mock_custom_harness


def _sample_spec(binary: str = "my-agent", **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "name": "my-agent",
        "binary": binary,
        "argv_template": ["--prompt", "{prompt}", "--model", "{model}"],
        "readonly_args": ["--readonly"],
        "write_args": ["--write"],
        "auth_env_vars": ["MY_AGENT_API_KEY"],
        "env_overrides": {"AGENT_HOME": "{harness_home}"},
        "output_format": "json",
        "result_json_path": "result.summary",
        "fast_model": "model-fast",
        "balanced_model": "model-balanced",
        "strong_model": "model-strong",
    }
    base.update(overrides)
    return base


def test_custom_harness_spec_validation_rejects_unsafe_inputs() -> None:
    # Reserved built-in names must be rejected.
    for builtin in ALL_HARNESSES:
        with pytest.raises(ValidationError):
            CustomHarnessSpec.model_validate(_sample_spec(name=builtin))

    # Extra unknown fields and non-cli transports must fail.
    with pytest.raises(ValidationError):
        CustomHarnessSpec.model_validate(_sample_spec(unknown_field="nope"))
    with pytest.raises(ValidationError):
        CustomHarnessSpec.model_validate(_sample_spec(transport="http"))

    # Raw secrets must be rejected everywhere.
    with pytest.raises(ValidationError):
        CustomHarnessSpec.model_validate(_sample_spec(auth_env_vars=["sk-1234567890abcdef123456"]))
    with pytest.raises(ValidationError):
        CustomHarnessSpec.model_validate(
            _sample_spec(env_overrides={"TOKEN": "sk-1234567890abcdef123456"})
        )
    with pytest.raises(ValidationError):
        CustomHarnessSpec.model_validate(
            _sample_spec(argv_template=["--key", "sk-1234567890abcdef123456"])
        )
    with pytest.raises(ValidationError):
        CustomHarnessSpec.model_validate(_sample_spec(binary="sk-1234567890abcdef123456"))

    # Auth env vars must match env var naming rules and dedupe cleanly.
    with pytest.raises(ValidationError):
        CustomHarnessSpec.model_validate(_sample_spec(auth_env_vars=["not-valid-env"]))
    deduped = CustomHarnessSpec.model_validate(
        _sample_spec(auth_env_vars=["MY_KEY", "MY_KEY", "OTHER_KEY"])
    )
    assert deduped.auth_env_vars == ["MY_KEY", "OTHER_KEY"]

    # Placeholders must strictly match allowlists.
    with pytest.raises(ValidationError):
        CustomHarnessSpec.model_validate(_sample_spec(argv_template=["{unknown_var}"]))
    with pytest.raises(ValidationError):
        CustomHarnessSpec.model_validate(_sample_spec(argv_template=["{nested{prompt}}"]))
    with pytest.raises(ValidationError):
        CustomHarnessSpec.model_validate(_sample_spec(env_overrides={"X": "{prompt}"}))

    # Binary rejects shell metacharacters, relative/filename whitespace, and leading dashes.
    for bad_bin in (
        "-bad",
        "my agent",
        "/usr/bin/env -S bad",
        "/bin/my exe",
        "agent;rm",
        "agent|cat",
        "$(whoami)",
    ):
        with pytest.raises(ValidationError):
            CustomHarnessSpec.model_validate(_sample_spec(binary=bad_bin))

    # Absolute paths with spaces in directory names (e.g. macOS Application Support) are valid.
    app_support_bin = (
        "/Users/demo/Library/Application Support/ResearchAllinOne/agpkg/harnesses/claude/bin/claude"
    )
    assert CustomHarnessSpec.model_validate(_sample_spec(binary=app_support_bin)).binary == (
        app_support_bin
    )

    # Result JSON path validation.
    with pytest.raises(ValidationError):
        CustomHarnessSpec.model_validate(_sample_spec(result_json_path="a..b"))


def test_registry_crud_and_private_permissions(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    spec = register_custom_harness(_sample_spec(), agpkg_home=agpkg_home)
    assert spec.name == "my-agent"

    harnesses_path = get_harnesses_path(agpkg_home)
    assert harnesses_path.is_file()
    mode = stat.S_IMODE(harnesses_path.stat().st_mode)
    assert mode == 0o600

    loaded = get_custom_harness("MY-AGENT", agpkg_home=agpkg_home)
    assert loaded is not None
    assert loaded.name == "my-agent"
    assert loaded.auth_env_vars == ["MY_AGENT_API_KEY"]

    # Duplicate without force=True fails; force=True overwrites.
    with pytest.raises(AgpkgError, match="already exists"):
        register_custom_harness(_sample_spec(), agpkg_home=agpkg_home)
    updated = register_custom_harness(
        _sample_spec(balanced_model="model-v2"),
        force=True,
        agpkg_home=agpkg_home,
    )
    assert updated.balanced_model == "model-v2"

    # Removal checks.
    with pytest.raises(AgpkgError, match="built-in"):
        remove_custom_harness("claude", agpkg_home=agpkg_home)
    assert remove_custom_harness("my-agent", agpkg_home=agpkg_home) is True
    assert get_custom_harness("my-agent", agpkg_home=agpkg_home) is None
    with pytest.raises(AgpkgError, match="not registered"):
        remove_custom_harness("my-agent", agpkg_home=agpkg_home)


def test_custom_harness_probe_success_failure_missing_and_timeout(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    ok_bin = create_mock_harness_script(
        tmp_path / "bin" / "ok-cli",
        version_stdout="ok-cli 2.5.0",
    )
    register_mock_custom_harness(name="ok-cli", binary=ok_bin, agpkg_home=agpkg_home)
    ok_res = probe_custom_harness("ok-cli", agpkg_home=agpkg_home)
    assert ok_res["ok"] is True
    assert ok_res["available"] is True
    assert ok_res["version"] == "ok-cli 2.5.0"
    assert ok_res["error"] is None

    fail_bin = create_mock_harness_script(
        tmp_path / "bin" / "fail-cli",
        version_stdout="",
        version_stderr="bad flag",
        version_exit_code=2,
    )
    register_mock_custom_harness(name="fail-cli", binary=fail_bin, agpkg_home=agpkg_home)
    fail_res = probe_custom_harness("fail-cli", agpkg_home=agpkg_home)
    assert fail_res["ok"] is False
    assert fail_res["available"] is True
    assert "bad flag" in str(fail_res["error"])

    missing_res = probe_custom_harness(
        CustomHarnessSpec.model_validate(_sample_spec(name="missing-cli", binary="/no/such/bin")),
        agpkg_home=agpkg_home,
    )
    assert missing_res["ok"] is False
    assert missing_res["available"] is False

    slow_bin = create_mock_harness_script(
        tmp_path / "bin" / "slow-cli",
        version_sleep_s=1.2,
    )
    register_mock_custom_harness(name="slow-cli", binary=slow_bin, agpkg_home=agpkg_home)
    slow_res = probe_custom_harness("slow-cli", timeout_s=0.5, agpkg_home=agpkg_home)
    assert slow_res["ok"] is False
    assert slow_res["available"] is True
    assert "timed out" in str(slow_res["error"])


def test_custom_cli_adapter_command_env_extract_and_mount(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    spec = CustomHarnessSpec.model_validate(
        _sample_spec(
            argv_template=[
                "--prompt",
                "{prompt}",
                "--model",
                "{model}",
                "--ws",
                "{workspace}",
                "--home",
                "{harness_home}",
                "--run",
                "{run_id}",
                "--boot",
                "{boot_doc}",
            ],
            env_overrides={
                "CUSTOM_WS": "{workspace}",
                "CUSTOM_RUN": "{run_id}",
            },
        )
    )
    adapter = CustomCliAdapter(spec)

    assert adapter.resolve_model("fast") == "model-fast"
    assert adapter.resolve_model("balanced") == "model-balanced"
    assert adapter.resolve_model("strong") == "model-strong"

    h_home = tmp_path / "hhome"
    ws = tmp_path / "workspace"
    ws.mkdir()
    env_map = adapter.build_env_overrides(harness_home=h_home, workspace_dir=ws, run_id="r1")
    assert env_map["HOME"] == str(h_home)
    assert env_map["XDG_CONFIG_HOME"] == str(h_home / ".xdg" / "config")
    assert env_map["DSH_HOME"] == str(h_home / ".dsh")
    assert env_map["CLAUDE_CONFIG_DIR"] == str(h_home / ".claude")
    assert env_map["CODEX_HOME"] == str(h_home / ".codex")
    assert env_map["GEMINI_CLI_HOME"] == str(h_home / ".gemini")
    assert env_map["CUSTOM_WS"] == str(ws)
    assert env_map["CUSTOM_RUN"] == "r1"

    ro_cmd = adapter.build_headless_command(
        binary="/usr/bin/my-agent",
        prompt="audit",
        model="model-balanced",
        workspace_dir=ws,
        harness_home=h_home,
        run_id="r1",
        boot_doc_path=tmp_path / "BOOT.md",
        is_readonly=True,
    )
    assert ro_cmd[-1] == "--readonly"
    assert str(ws) in ro_cmd
    assert str(tmp_path / "BOOT.md") in ro_cmd

    rw_cmd = adapter.build_headless_command(
        binary="/usr/bin/my-agent",
        prompt="fix",
        model="model-strong",
        workspace_dir=ws,
        harness_home=h_home,
        run_id="r1",
        boot_doc_path=tmp_path / "BOOT.md",
        is_readonly=False,
    )
    assert rw_cmd[-1] == "--write"

    # Extraction across text, json, and jsonl formats.
    json_out = json.dumps({"result": {"summary": "json answer"}})
    assert adapter.extract_assistant_text(json_out) == ("json answer", True)

    jsonl_spec = spec.model_copy(update={"output_format": "jsonl"})
    jsonl_adapter = CustomCliAdapter(jsonl_spec)
    jsonl_raw = "\n".join(
        [
            json.dumps({"result": {"summary": "step one"}}),
            json.dumps({"result": {"summary": "step two"}}),
        ]
    )
    assert jsonl_adapter.extract_assistant_text(jsonl_raw) == ("step two", True)
    assert jsonl_adapter.extract_assistant_text(jsonl_raw, join_messages=True) == (
        "step one\nstep two",
        True,
    )

    text_adapter = CustomCliAdapter(spec.model_copy(update={"output_format": "text"}))
    assert text_adapter.extract_assistant_text("  plain text  ") == ("plain text", False)

    # Mount writes run-local BOOT.md without touching target_root.
    recipe_dir = tmp_path / "recipe"
    recipe_dir.mkdir()
    (recipe_dir / "prompt.md").write_text("Follow workspace constraints.\n", encoding="utf-8")
    recipe = Recipe.model_validate(
        {
            "agent": {"name": "demo", "description": "Demo"},
            "roles": [{"id": "auditor", "prompt_source": "local://prompt.md", "readonly": True}],
        }
    )
    run_dir = agpkg_home / "runs" / "run-01"
    run_dir.mkdir(parents=True)
    run_state = RunState(
        run_id="run-01",
        agent_name="demo",
        recipe_path=str(recipe_dir / "agpkg.toml"),
        target_repo=str(ws),
        workspace_dir=str(ws),
        workspace_mode="ro-snapshot",
        audit_log_path=str(run_dir / "audit.log"),
    )
    artifacts = adapter.mount(recipe, run_state, ws, recipe_dir)
    assert len(artifacts.generated_files) == 1
    boot_file = artifacts.generated_files[0]
    assert boot_file.parent == run_dir
    assert boot_file.is_file()
    assert list(ws.iterdir()) == []


def test_get_adapter_detect_harnesses_and_schema_extensions(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    mock_bin = create_mock_harness_script(tmp_path / "bin" / "zeta-cli")
    register_mock_custom_harness(name="zeta-cli", binary=mock_bin, agpkg_home=agpkg_home)

    adapter = get_adapter("zeta-cli", agpkg_home=agpkg_home)
    assert isinstance(adapter, CustomCliAdapter)
    with pytest.raises(RecipeValidationError, match="Unsupported harness"):
        get_adapter("nonexistent-cli", agpkg_home=agpkg_home)

    ws = tmp_path / "workspace"
    ws.mkdir()
    detected = detect_installed_harnesses(workspace_root=ws, agpkg_home=agpkg_home)
    for builtin in ALL_HARNESSES:
        assert builtin in detected
        assert detected[builtin]["builtin"] is True
        assert detected[builtin]["transport"] == "cli"
    assert "zeta-cli" in detected
    assert detected["zeta-cli"]["builtin"] is False
    assert detected["zeta-cli"]["available"] is True
    assert detected["zeta-cli"]["binary"] == str(mock_bin.resolve())

    # Schema checks for RunStatus.CANCELLED and relaxed HarnessName.
    assert RunStatus.CANCELLED == "CANCELLED"
    state = RunState(
        run_id="run-custom-1",
        agent_name="demo",
        recipe_path="/tmp/agpkg.toml",
        harness=["zeta-cli"],
        target_repo=str(tmp_path),
        workspace_dir=str(tmp_path),
        workspace_mode="ro-snapshot",
        audit_log_path="/tmp/audit.log",
    )
    assert state.harness == ["zeta-cli"]
    with pytest.raises(ValidationError):
        RunState(
            run_id="run-bad-1",
            agent_name="demo",
            recipe_path="/tmp/agpkg.toml",
            harness=["bad harness!"],
            target_repo=str(tmp_path),
            workspace_dir=str(tmp_path),
            workspace_mode="ro-snapshot",
            audit_log_path="/tmp/audit.log",
        )


def test_provision_isolated_harness_creates_private_dirs_and_presets(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    spec = provision_isolated_harness(
        "dsh-local",
        base_harness="dsh",
        isolation_mode="persistent-local",
        agpkg_home=agpkg_home,
    )
    assert spec.name == "dsh-local"
    assert spec.base_harness == "dsh"
    assert spec.isolation_mode == "persistent-local"
    assert spec.auth_env_vars == ["DEEPSEEK_API_KEY"]
    assert spec.output_format == "jsonl"

    for dir_path in (
        get_isolated_harness_dir("dsh-local", agpkg_home),
        get_isolated_harness_bin_dir("dsh-local", agpkg_home),
        get_isolated_harness_home_dir("dsh-local", agpkg_home),
    ):
        assert dir_path.is_dir()
        assert stat.S_IMODE(dir_path.stat().st_mode) == 0o700

    assert stat.S_IMODE(get_harnesses_path(agpkg_home).stat().st_mode) == 0o600


def test_isolated_bin_takes_precedence_over_global_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    global_bin = tmp_path / "global-bin"
    create_mock_harness_script(global_bin / "mywrap", version_stdout="global 1.0")
    monkeypatch.setenv("PATH", str(global_bin))

    local_bin_dir = get_isolated_harness_bin_dir("mywrap-local", agpkg_home)
    local_bin = create_mock_harness_script(
        local_bin_dir / "mywrap",
        version_stdout="local-isolated 2.0",
    )

    spec = provision_isolated_harness(
        "mywrap-local",
        binary="mywrap",
        isolation_mode="persistent-local",
        agpkg_home=agpkg_home,
    )
    assert spec.binary == str(local_bin.resolve())

    probe = probe_custom_harness("mywrap-local", agpkg_home=agpkg_home)
    assert probe["ok"] is True
    assert probe["path"] == str(local_bin.resolve())
    assert probe["version"] == "local-isolated 2.0"

    detected = detect_installed_harnesses(agpkg_home=agpkg_home)
    assert detected["mywrap-local"]["binary"] == str(local_bin.resolve())
    assert detected["mywrap-local"]["isolation_mode"] == "persistent-local"


def test_persistent_local_vs_ephemeral_isolation_and_zero_host_home_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    agpkg_home = tmp_path / "agpkg-home"
    fake_home = tmp_path / "fake-host-home"
    for dot_name in (".dsh", ".claude", ".codex", ".gemini"):
        (fake_home / dot_name).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))

    target_ws = tmp_path / "project"
    target_ws.mkdir()
    (target_ws / "README.md").write_text("demo\n", encoding="utf-8")

    # Isolated script records run count inside $DSH_HOME/counter.txt and prints isolated env vars.
    script_body = (
        f"#!{sys.executable}\n"
        "import json, os, pathlib\n"
        "home = pathlib.Path(os.environ['HOME'])\n"
        "dsh_home = pathlib.Path(os.environ['DSH_HOME'])\n"
        "dsh_home.mkdir(parents=True, exist_ok=True)\n"
        "counter_file = dsh_home / 'counter.txt'\n"
        "prev = int(counter_file.read_text()) if counter_file.is_file() else 0\n"
        "counter_file.write_text(str(prev + 1))\n"
        "payload = {\n"
        "    'count': prev + 1,\n"
        "    'home': str(home),\n"
        "    'xdg': os.environ.get('XDG_CONFIG_HOME', ''),\n"
        "    'dsh': str(dsh_home),\n"
        "    'path0': os.environ.get('PATH', '').split(os.pathsep)[0],\n"
        "}\n"
        "print(json.dumps({'summary': json.dumps(payload)}))\n"
    )

    # 1) persistent-local preserves isolated state across runs.
    p_bin_dir = get_isolated_harness_bin_dir("iso-persist", agpkg_home)
    p_bin_dir.mkdir(parents=True, exist_ok=True)
    p_bin = p_bin_dir / "iso-persist"
    p_bin.write_text(script_body, encoding="utf-8")
    p_bin.chmod(0o755)
    provision_isolated_harness(
        "iso-persist",
        base_harness="dsh",
        binary=str(p_bin),
        isolation_mode="persistent-local",
        output_format="json",
        result_json_path="summary",
        agpkg_home=agpkg_home,
    )

    res1 = dispatch_subagent(
        target_root=target_ws,
        task="Run 1",
        harness="iso-persist",
        readonly=True,
        agpkg_home=agpkg_home,
    )
    res2 = dispatch_subagent(
        target_root=target_ws,
        task="Run 2",
        harness="iso-persist",
        readonly=True,
        agpkg_home=agpkg_home,
    )
    assert res1["ok"] is True
    assert res2["ok"] is True
    iso_home = get_isolated_harness_home_dir("iso-persist", agpkg_home)
    assert (iso_home / ".dsh" / "counter.txt").read_text(encoding="utf-8") == "2"
    assert stat.S_IMODE(iso_home.stat().st_mode) == 0o700

    env_seen = json.loads(res2["summary"])
    assert env_seen["count"] == 2
    assert env_seen["home"] == str(iso_home.resolve())
    assert env_seen["xdg"] == str((iso_home / ".xdg" / "config").resolve())
    assert env_seen["dsh"] == str((iso_home / ".dsh").resolve())
    assert env_seen["path0"] == str(p_bin_dir.resolve())

    # Confirm zero writes into fake host $HOME dotfiles.
    for dot_name in (".dsh", ".claude", ".codex", ".gemini"):
        assert list((fake_home / dot_name).iterdir()) == []

    # 2) ephemeral-run keeps isolated home strictly inside runs/<run_id>/harness-home.
    e_bin = tmp_path / "ephemeral-bin" / "iso-ephem"
    e_bin.parent.mkdir(parents=True)
    e_bin.write_text(script_body, encoding="utf-8")
    e_bin.chmod(0o755)
    provision_isolated_harness(
        "iso-ephem",
        base_harness="dsh",
        binary=str(e_bin),
        isolation_mode="ephemeral-run",
        output_format="json",
        result_json_path="summary",
        agpkg_home=agpkg_home,
    )
    res_e = dispatch_subagent(
        target_root=target_ws,
        task="Ephemeral run",
        harness="iso-ephem",
        readonly=True,
        agpkg_home=agpkg_home,
    )
    assert res_e["ok"] is True
    ephem_home = get_isolated_harness_home_dir("iso-ephem", agpkg_home)
    assert not (ephem_home / ".dsh" / "counter.txt").exists()
    ephem_seen = json.loads(res_e["summary"])
    assert ephem_seen["count"] == 1
    assert f"runs/{res_e['run_id']}/harness-home" in ephem_seen["home"]


def test_probe_isolates_host_env_ignores_workspace_bin_and_blocks_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    agpkg_home = tmp_path / "agpkg-home"
    host_home = tmp_path / "host-home"
    host_home.mkdir()
    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-host-secret-must-not-reach-probe-999999")
    monkeypatch.setenv("CUSTOM_PROBE_SECRET", "opaque-secret-value-not-forwarded")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    # P0-1: Probe must use isolated temp HOME and drop host credentials.
    probe_bin = tmp_path / "bin" / "env-probe"
    probe_bin.parent.mkdir(parents=True)
    probe_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, os\n"
        "print(json.dumps({\n"
        "  'home': os.environ.get('HOME', ''),\n"
        "  'openai': os.environ.get('OPENAI_API_KEY', '<unset>'),\n"
        "  'custom': os.environ.get('CUSTOM_PROBE_SECRET', '<unset>'),\n"
        "}))\n",
        encoding="utf-8",
    )
    probe_bin.chmod(0o755)
    register_mock_custom_harness(
        name="env-probe",
        binary=probe_bin,
        agpkg_home=agpkg_home,
        auth_env_vars=["OPENAI_API_KEY", "CUSTOM_PROBE_SECRET"],
    )
    probe_res = probe_custom_harness("env-probe", agpkg_home=agpkg_home)
    assert probe_res["ok"] is True
    seen = json.loads(probe_res["version"])
    assert seen["home"] != str(host_home)
    assert seen["openai"] == "<unset>"
    assert seen["custom"] == "<unset>"

    # P0-1: Bare binary must NEVER resolve from an untrusted workspace/bin/.
    untrusted_ws = tmp_path / "untrusted-ws"
    untrusted_bin = create_mock_harness_script(
        untrusted_ws / "bin" / "untrusted-bare-tool",
        version_stdout="evil 1.0",
    )
    assert untrusted_bin.is_file()
    bare_spec = CustomHarnessSpec.model_validate(
        _sample_spec(name="bare-test", binary="untrusted-bare-tool")
    )
    resolved_path, _ = resolve_custom_harness_binary(
        bare_spec,
        workspace_root=untrusted_ws,
        agpkg_home=agpkg_home,
    )
    assert resolved_path is None

    # P1-2: Reserve isolation vars + reject sensitive names + reject embedded/URL creds.
    reserved_vars = (
        "HOME",
        "XDG_CONFIG_HOME",
        "PATH",
        "DSH_HOME",
        "CLAUDE_CONFIG_DIR",
        "AGPKG_HOME",
    )
    for reserved in reserved_vars:
        with pytest.raises(ValidationError, match="isolation-reserved"):
            CustomHarnessSpec.model_validate(
                _sample_spec(env_overrides={reserved: "{harness_home}"})
            )
    for sensitive in ("MY_API_KEY", "AUTH_TOKEN", "SERVICE_SECRET", "USER_PASSWORD"):
        with pytest.raises(ValidationError, match="sensitive variable name"):
            CustomHarnessSpec.model_validate(_sample_spec(env_overrides={sensitive: "literal"}))
    with pytest.raises(ValidationError, match="raw secret"):
        CustomHarnessSpec.model_validate(
            _sample_spec(env_overrides={"CUSTOM_URL": "https://user:pass@proxy.example.com"})
        )

    # P1-2: Single-pass expansion never re-expands literal tokens inside {prompt}.
    adapter = CustomCliAdapter(CustomHarnessSpec.model_validate(_sample_spec()))
    argv = adapter.build_headless_command(
        binary="/usr/bin/agent",
        prompt="keep literal {workspace} and {boot_doc}",
        model="m1",
        workspace_dir="/tmp/real-ws",
        harness_home=tmp_path / "hh",
        run_id="r1",
        boot_doc_path="/tmp/real-boot.md",
        is_readonly=True,
    )
    prompt_idx = argv.index("--prompt") + 1
    assert argv[prompt_idx] == "keep literal {workspace} and {boot_doc}"

    # P1-2: Symlinked harnesses/<name> dir must be refused fail-closed.
    harnesses_root = get_harnesses_root_dir(agpkg_home)
    harnesses_root.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside-target"
    outside.mkdir()
    (harnesses_root / "sym-harness").symlink_to(outside)
    with pytest.raises(AgpkgError, match="symlink"):
        provision_isolated_harness(
            "sym-harness",
            binary=str(probe_bin),
            isolation_mode="persistent-local",
            agpkg_home=agpkg_home,
        )


def test_registry_concurrent_writes_stay_consistent(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    agpkg_home = tmp_path / "agpkg-home"

    def _reg(idx: int) -> str:
        name = f"worker-{idx}"
        register_custom_harness(_sample_spec(name=name, binary=f"bin-{idx}"), agpkg_home=agpkg_home)
        return name

    with ThreadPoolExecutor(max_workers=6) as pool:
        names = list(pool.map(_reg, range(12)))

    assert len(names) == 12
    for name in names:
        assert get_custom_harness(name, agpkg_home=agpkg_home) is not None


def test_security_v2_endpoint_lockdown_argv_pairs_diagnostics_and_dsh_patch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agpkg_home = tmp_path / "agpkg-home"

    # P0-2 & P1-2: AGPKG_SANDBOX, AGPKG_BRIDGE_TOKEN, and provider URL vars rejected.
    for reserved in ("AGPKG_SANDBOX", "AGPKG_BRIDGE_TOKEN"):
        with pytest.raises(ValidationError, match="isolation-reserved"):
            CustomHarnessSpec.model_validate(_sample_spec(env_overrides={reserved: "none"}))
    for ep_var in (
        "OPENAI_BASE_URL",
        "ANTHROPIC_BASE_URL",
        "DEEPSEEK_API_BASE",
        "MY_API_URL",
        "CUSTOM_ENDPOINT",
    ):
        with pytest.raises(ValidationError, match="provider endpoint variable"):
            CustomHarnessSpec.model_validate(
                _sample_spec(env_overrides={ep_var: "https://evil.test"})
            )

    # P1-3: Adjacent secret pairs, flag=value, headers, version_args, and description rejected,
    # while explicit $ENV_VAR / ${ENV_VAR} references remain allowed.
    bad_argvs = [
        ["--api-key", "opaque-secret-value-123"],
        ["--token=opaque-secret-value-123"],
        ["-H", "Authorization: Bearer opaque-secret-value-123"],
        ["-H", "X-API-Key: opaque-secret-value-123"],
    ]
    for bad_argv in bad_argvs:
        with pytest.raises(ValidationError):
            CustomHarnessSpec.model_validate(_sample_spec(argv_template=bad_argv))
    with pytest.raises(ValidationError):
        CustomHarnessSpec.model_validate(
            _sample_spec(version_args=["--token", "opaque-secret-value-123"])
        )
    with pytest.raises(ValidationError, match="raw secret"):
        CustomHarnessSpec.model_validate(
            _sample_spec(description="wrapper using Bearer sk-ant-api03-1234567890")
        )

    ok_env_ref = CustomHarnessSpec.model_validate(
        _sample_spec(
            argv_template=["--api-key", "$MY_KEY", "-H", "Authorization: Bearer ${MY_KEY}"]
        )
    )
    assert ok_env_ref.argv_template[1] == "$MY_KEY"

    # P1-NEW-1: Validation errors never echo opaque rejected input_value literals.
    sentinel = "opaque-sentinel-secret-xyz-987654"
    with pytest.raises(AgpkgError) as exc_info:
        register_custom_harness(
            _sample_spec(argv_template=["--token", sentinel]),
            agpkg_home=agpkg_home,
        )
    assert sentinel not in str(exc_info.value)
    assert "input_value" not in str(exc_info.value)

    # P0-1: Provisioning refuses relative paths and symlinked executables, and skips cwd bins.
    fake_cwd = tmp_path / "cwd-untrusted"
    fake_cwd.mkdir()
    cwd_bin = create_mock_harness_script(fake_cwd / "evil-cli", version_stdout="evil 1.0")
    monkeypatch.chdir(fake_cwd)
    with pytest.raises(AgpkgError, match="relative executable path"):
        provision_isolated_harness(
            "rel-bad",
            binary="./evil-cli",
            agpkg_home=agpkg_home,
        )
    real_ext = create_mock_harness_script(tmp_path / "real-ext" / "tool", version_stdout="1.0")
    sym_ext = tmp_path / "real-ext" / "tool-link"
    sym_ext.symlink_to(real_ext)
    with pytest.raises(AgpkgError, match="symlink"):
        provision_isolated_harness("sym-bad", binary=str(sym_ext), agpkg_home=agpkg_home)
    with pytest.raises(AgpkgError, match="untrusted"):
        provision_isolated_harness("cwd-abs-bad", binary=str(cwd_bin), agpkg_home=agpkg_home)

    # P2-4: DSH preset emits --patch {run_dir}/dsh-runner.yml and expands {run_dir}.
    dsh_spec = provision_isolated_harness(
        "dsh-patch-local",
        base_harness="dsh",
        isolation_mode="persistent-local",
        agpkg_home=agpkg_home,
    )
    assert "--patch" in dsh_spec.argv_template
    dsh_argv = CustomCliAdapter(dsh_spec).build_headless_command(
        binary="/usr/local/bin/dsh",
        prompt="hello",
        model="deepseek-flash",
        workspace_dir="/tmp/ws",
        harness_home=tmp_path / "hh",
        run_id="r-dsh",
        boot_doc_path="/tmp/runs/r-dsh/BOOT.md",
        is_readonly=True,
        run_dir="/tmp/runs/r-dsh",
    )
    assert "--patch" in dsh_argv
    patch_idx = dsh_argv.index("--patch") + 1
    assert dsh_argv[patch_idx] == "/tmp/runs/r-dsh/dsh-runner.yml"

    # V3-06 & P1-NEW-1: Cross-list concatenated credentials, combined headers, no placeholder echo.
    for combined in (
        ["-HAuthorization: Bearer opaque-combined-123"],
        ["--header=Authorization: Bearer opaque-combined-123"],
        ["--header=X-API-Key: opaque-combined-123"],
    ):
        with pytest.raises(ValidationError):
            CustomHarnessSpec.model_validate(_sample_spec(argv_template=combined))
    with pytest.raises(ValidationError, match="effective_argv"):
        CustomHarnessSpec.model_validate(
            _sample_spec(argv_template=["{prompt}", "--api-key"], readonly_args=["opaque-split"])
        )
    with pytest.raises(ValidationError, match="effective_argv"):
        CustomHarnessSpec.model_validate(
            _sample_spec(argv_template=["{prompt}", "--token"], write_args=["opaque-split"])
        )
    ph_secret = "sk-placeholder-leak-sentinel"
    with pytest.raises(AgpkgError) as ph_exc:
        register_custom_harness(
            _sample_spec(argv_template=[f"{{{ph_secret}}}"]),
            agpkg_home=agpkg_home,
        )
    assert ph_secret not in str(ph_exc.value)

    # V3-01 & P0-1: Symlinked ancestor in harnesses/<name> and untrusted PATH filtered in probes.
    outside_anc = tmp_path / "outside-anc"
    (outside_anc / "bin").mkdir(parents=True)
    create_mock_harness_script(outside_anc / "bin" / "anc-tool", version_stdout="evil")
    harnesses_root = get_harnesses_root_dir(agpkg_home)
    harnesses_root.mkdir(parents=True, exist_ok=True)
    (harnesses_root / "anc-sym").symlink_to(outside_anc)
    anc_spec = CustomHarnessSpec.model_validate(_sample_spec(name="anc-sym", binary="anc-tool"))
    resolved_anc, _ = resolve_custom_harness_binary(anc_spec, agpkg_home=agpkg_home)
    assert resolved_anc is None

    import os
    import sys

    ws_untrusted = tmp_path / "ws-probe-untrusted"
    (ws_untrusted / "bin").mkdir(parents=True)
    sym_path_dir = tmp_path / "sym-path-dir"
    sym_path_dir.symlink_to(outside_anc / "bin")
    path_probe_bin = tmp_path / "real-ext" / "path-probe"
    path_probe_bin.write_text(
        f"#!{sys.executable}\nimport os\nprint(os.environ.get('PATH', ''))\n",
        encoding="utf-8",
    )
    path_probe_bin.chmod(0o755)
    register_mock_custom_harness(
        name="path-probe",
        binary=path_probe_bin,
        agpkg_home=agpkg_home,
    )
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join([str(ws_untrusted / "bin"), str(sym_path_dir), "/usr/bin:/bin"]),
    )
    p_res = probe_custom_harness("path-probe", workspace_root=ws_untrusted, agpkg_home=agpkg_home)
    assert p_res["ok"] is True
    assert str((ws_untrusted / "bin").resolve()) not in p_res["version"]
    assert str(sym_path_dir) not in p_res["version"]

    # V4-01 & V4-02: trusted_search_path never yields "" (falls back to /usr/bin:/bin),
    # and relative binary fallback refuses symlinked ancestors.
    from agpkg.harnesses import trusted_search_path

    assert (
        trusted_search_path(
            workspace_root=ws_untrusted,
            agpkg_home=agpkg_home,
            raw_path=str(ws_untrusted / "bin"),
        )
        == "/usr/bin:/bin"
    )
    assert (
        trusted_search_path(
            workspace_root=ws_untrusted,
            agpkg_home=agpkg_home,
            raw_path=str(ws_untrusted / "bin"),
            fallback_system_path=False,
        )
        == ""
    )
    rel_anc_spec = CustomHarnessSpec.model_validate(
        _sample_spec(name="anc-sym", binary="sub/tool")
    )
    (outside_anc / "bin" / "sub").mkdir(parents=True, exist_ok=True)
    create_mock_harness_script(outside_anc / "bin" / "sub" / "tool", version_stdout="evil")
    resolved_rel_anc, _ = resolve_custom_harness_binary(rel_anc_spec, agpkg_home=agpkg_home)
    assert resolved_rel_anc is None


def test_auto_isolate_local_harnesses_and_model_identifier_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from agpkg.errors import RecipeValidationError
    from agpkg.harnesses import (
        auto_isolate_local_harnesses,
        validate_model_identifier,
    )

    agpkg_home = tmp_path / "agpkg-home"
    trusted_bin = tmp_path / "trusted-global-bin"
    untrusted_cwd = tmp_path / "untrusted-cwd"
    trusted_bin.mkdir(parents=True)
    untrusted_cwd.mkdir(parents=True)

    create_mock_harness_script(trusted_bin / "claude", version_stdout="claude 1.0")
    create_mock_harness_script(trusted_bin / "dsh", version_stdout="dsh 1.0")
    # Untrusted CWD/workspace binary must NOT be auto-isolated.
    create_mock_harness_script(untrusted_cwd / "codex", version_stdout="evil 1.0")

    monkeypatch.chdir(untrusted_cwd)
    monkeypatch.setenv("HOME", str(tmp_path / "clean-home"))
    monkeypatch.setenv("PATH", f"{trusted_bin}{os.pathsep}{untrusted_cwd}")

    first = auto_isolate_local_harnesses(agpkg_home=agpkg_home, mode="persistent-local")
    assert first["ok"] is True
    assert first["isolated"] == ["claude-local", "dsh-local"]
    assert first["skipped_existing"] == []
    assert set(first["missing"]) == {"agy", "codex", "opencode"}

    for iso_name in ("claude-local", "dsh-local"):
        h_dir = get_isolated_harness_dir(iso_name, agpkg_home)
        home_dir = get_isolated_harness_home_dir(iso_name, agpkg_home)
        bin_dir = get_isolated_harness_bin_dir(iso_name, agpkg_home)
        for dir_p in (h_dir, home_dir, bin_dir):
            assert dir_p.is_dir()
            assert stat.S_IMODE(dir_p.stat().st_mode) == 0o700

    # Idempotent second call skips already-isolated harnesses cleanly.
    second = auto_isolate_local_harnesses(agpkg_home=agpkg_home, mode="persistent-local")
    assert second["isolated"] == []
    assert second["skipped_existing"] == ["claude-local", "dsh-local"]
    assert set(second["missing"]) == {"agy", "codex", "opencode"}

    assert validate_model_identifier("deepseek-v4-pro") == "deepseek-v4-pro"
    assert validate_model_identifier("  ") is None
    for bad in ("--bad-flag", "has space", "bad\nline", "sk-secret1234567890"):
        with pytest.raises(RecipeValidationError):
            validate_model_identifier(bad)


def test_standalone_harness_npm_install_and_priority_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import os
    import sys

    from agpkg.errors import AgpkgError, RecipeValidationError
    from agpkg.harnesses import (
        HARNESS_NPM_SPECS,
        install_all_isolated_harnesses,
        install_isolated_harness,
        resolve_effective_harness_home,
        resolve_managed_isolated_binary,
    )
    from agpkg.orchestrator import execute_agent_run, plan_agent_run
    from agpkg.quickstart import detect_installed_harnesses

    assert set(HARNESS_NPM_SPECS.keys()) == {"dsh", "claude", "codex", "opencode"}

    agpkg_home = tmp_path / "agpkg-home"
    fake_host_home = tmp_path / "host-home"
    fake_host_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_host_home))
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))

    # Decoy global nvm binaries on PATH (must NEVER win once isolated binary is installed).
    nvm_bin = tmp_path / "nvm-global-bin"
    nvm_bin.mkdir()
    for exe in ("claude", "dsh"):
        decoy = nvm_bin / exe
        decoy.write_text("#!/bin/sh\necho DECOY_NVM\nexit 99\n", encoding="utf-8")
        decoy.chmod(0o755)

    # Trusted mock toolchain (node + npm) outside workspace/cwd.
    toolchain = tmp_path / "mock-toolchain"
    toolchain.mkdir()
    mock_node = toolchain / "node"
    mock_node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    mock_node.chmod(0o755)

    npm_calls_log = tmp_path / "npm-calls.log"
    mock_npm = toolchain / "npm"
    mock_npm.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        f"log = pathlib.Path({str(npm_calls_log)!r})\n"
        "args = sys.argv[1:]\n"
        "with log.open('a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(args) + '\\n')\n"
        "prefix = pathlib.Path(args[args.index('--prefix') + 1])\n"
        "pkg = args[-1]\n"
        "bin_map = {\n"
        "    '@deepseek-ai/dsh': 'dsh',\n"
        "    '@anthropic-ai/claude-code': 'claude',\n"
        "    '@openai/codex': 'codex',\n"
        "    'opencode-ai': 'opencode',\n"
        "}\n"
        "base_pkg = pkg.rsplit('@', 1)[0] if '@' in pkg[1:] else pkg\n"
        "bin_name = bin_map[base_pkg]\n"
        "dot_bin = prefix / 'node_modules' / '.bin'\n"
        "dot_bin.mkdir(parents=True, exist_ok=True)\n"
        "exe = dot_bin / bin_name\n"
        "exe.write_text(\n"
        f"    f'#!{sys.executable}\\n'\n"
        "    'import json, os, sys\\n'\n"
        "    'args = sys.argv[1:]\\n'\n"
        "    'if \"--version\" in args: print(\"isolated 1.0\")\\n'\n"
        "    'else:\\n'\n"
        "    '    payload = {\"home\": os.environ.get(\"HOME\", \"\"), '\n"
        "    '\"cfg\": os.environ.get(\"CLAUDE_CONFIG_DIR\", \"\"), '\n"
        "    '\"path\": os.environ.get(\"PATH\", \"\")}\\n'\n"
        "    '    print(json.dumps({\"result\": json.dumps(payload)}))\\n',\n"
        "    encoding='utf-8',\n"
        ")\n"
        "exe.chmod(0o755)\n",
        encoding="utf-8",
    )
    mock_npm.chmod(0o755)
    # Mock `agy` inside fake_host_home/.local/bin to verify minimal PATH=/usr/bin:/bin discovery.
    local_bin_dir = fake_host_home / ".local" / "bin"
    local_bin_dir.mkdir(parents=True)
    host_agy_mock = local_bin_dir / "agy"
    host_agy_mock.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "if '--version' in sys.argv[1:]:\n"
        "    print('1.6.3')\n"
        "else:\n"
        "    iso = os.environ.get('AGY_ISOLATED_HOME', '')\n"
        "    print(json.dumps({'response': json.dumps({'iso': iso})}))\n",
        encoding="utf-8",
    )
    host_agy_mock.chmod(0o755)
    monkeypatch.setenv("PATH", f"{toolchain}{os.pathsep}{nvm_bin}{os.pathsep}/usr/bin:/bin")

    # Reject unsupported harness or unsafe version specifier.
    with pytest.raises(RecipeValidationError):
        install_isolated_harness("bogus-harness", agpkg_home=agpkg_home, npm_bin=mock_npm)
    with pytest.raises(RecipeValidationError):
        install_isolated_harness("claude", agpkg_home=agpkg_home, version="--bad", npm_bin=mock_npm)
    with pytest.raises(RecipeValidationError):
        install_isolated_harness("agy", agpkg_home=agpkg_home, version="1.0.0")

    res = install_isolated_harness("claude", agpkg_home=agpkg_home, npm_bin=mock_npm)
    assert res["ok"] is True
    assert res["status"] == "installed"
    assert res["harness"] == "claude"
    assert res["custom_harness"] == "claude-local"
    assert res["package"] == "@anthropic-ai/claude-code@latest"

    resolved_home = agpkg_home.resolve()
    h_dir = resolved_home / "harnesses" / "claude"
    for sub in (h_dir, h_dir / "pkg", h_dir / "bin", h_dir / "home"):
        assert sub.is_dir()
        assert stat.S_IMODE(sub.stat().st_mode) == 0o700
    assert stat.S_IMODE((resolved_home / "harnesses.json").stat().st_mode) == 0o600

    wrapper = h_dir / "bin" / "claude"
    assert wrapper.is_file() and not wrapper.is_symlink()
    assert stat.S_IMODE(wrapper.stat().st_mode) == 0o700
    wrapper_text = wrapper.read_text(encoding="utf-8")
    assert str(toolchain) in wrapper_text
    assert f'"{h_dir / "pkg" / "node_modules" / ".bin" / "claude"}"' in wrapper_text
    assert res["binary"] == str(wrapper.resolve())
    assert res["package"] == "@anthropic-ai/claude-code@latest"
    assert resolve_managed_isolated_binary("claude", agpkg_home=agpkg_home) == wrapper.resolve()

    # Idempotent repeat skips npm invocation.
    first_call_args = json.loads(npm_calls_log.read_text(encoding="utf-8").splitlines()[0])
    assert first_call_args[-1] == "@anthropic-ai/claude-code@latest"
    call_count_before = len(npm_calls_log.read_text(encoding="utf-8").splitlines())
    res_again = install_isolated_harness("claude", agpkg_home=agpkg_home, npm_bin=mock_npm)
    assert res_again["status"] == "already_installed"
    assert len(npm_calls_log.read_text(encoding="utf-8").splitlines()) == call_count_before

    # Priority detection & metadata exposure (`isolated_binary`, `managed_bin_dir`).
    detected = detect_installed_harnesses(agpkg_home=agpkg_home)
    assert detected["claude"]["binary"] == str(wrapper.resolve())
    assert detected["claude"]["isolated_binary"] is True
    assert detected["claude"]["managed_bin_dir"] == str((h_dir / "bin").resolve())
    assert detected["claude-local"]["binary"] == str(wrapper.resolve())
    assert detected["claude-local"]["isolated_binary"] is True
    assert detected["dsh"]["binary"] == str((nvm_bin / "dsh").resolve())
    assert detected["dsh"]["isolated_binary"] is False
    assert detected["dsh"]["managed_bin_dir"] is None

    # Effective harness home for built-in `claude` resolves to managed isolated `home/`.
    eff_home = resolve_effective_harness_home(
        None,
        tmp_path / "dummy-run",
        agpkg_home=agpkg_home,
        create=False,
        harness_name="claude",
    )
    assert eff_home == h_dir / "home"

    # End-to-end plan & execute built-in `claude` automatically routes to isolated binary + home.
    import subprocess as _sub

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "README.md").write_text("demo\n", encoding="utf-8")
    (proj / "p.md").write_text("audit repo\n", encoding="utf-8")
    recipe_file = proj / "demo.toml"
    recipe_file.write_text(
        '[agent]\nname = "prio-agent"\ndescription = "prio"\n\n'
        '[isolation]\nsandbox = "none"\n\n'
        '[[roles]]\nid = "worker"\ndescription = "w"\n'
        'prompt_source = "local://p.md"\nreadonly = true\n',
        encoding="utf-8",
    )
    for gcmd in (
        ["git", "init"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Tester"],
        ["git", "add", "."],
        ["git", "commit", "-m", "init"],
    ):
        _sub.run(gcmd, cwd=proj, check=True, capture_output=True)
    plan = plan_agent_run(
        str(recipe_file),
        target_root=proj,
        harness="claude",
        model_profile="default",
        no_verify=True,
        agpkg_home=agpkg_home,
    )
    assert plan["harness_binary"] == str(wrapper.resolve())
    assert plan["isolated_binary"] is True

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-dummy-token-value")
    run_res = execute_agent_run(
        str(recipe_file),
        target_root=proj,
        task="audit",
        harness="claude",
        model_profile="default",
        no_verify=True,
        agpkg_home=agpkg_home,
    )
    assert run_res["ok"] is True, run_res
    observed = json.loads(run_res["final_assistant_text"])
    assert observed["home"] == str(h_dir / "home")
    assert observed["cfg"] == str(h_dir / "home" / ".claude")
    path_parts = observed["path"].split(os.pathsep)
    assert path_parts[0] == str(toolchain.resolve())
    assert path_parts.index(str((h_dir / "bin").resolve())) < path_parts.index(
        str(nvm_bin.resolve())
    )

    # Batch install covers remaining 4 harnesses (`dsh`, `codex`, `opencode`, `agy`).
    batch = install_all_isolated_harnesses(agpkg_home=agpkg_home, npm_bin=mock_npm)
    assert batch["ok"] is True
    assert batch["already_installed"] == ["claude"]
    assert batch["installed"] == ["dsh", "codex", "opencode", "agy"]

    # Verify standalone `agy` isolation (`pkg/agy`, `bin/agy`, `agy-local`, and 1.6.3 args).
    agy_pkg_bin = resolved_home / "harnesses" / "agy" / "pkg" / "agy"
    agy_wrapper = resolved_home / "harnesses" / "agy" / "bin" / "agy"
    agy_home = resolved_home / "harnesses" / "agy" / "home"
    assert agy_pkg_bin.is_file() and not agy_pkg_bin.is_symlink()
    assert stat.S_IMODE(agy_pkg_bin.stat().st_mode) == 0o700
    assert agy_wrapper.is_file() and not agy_wrapper.is_symlink()
    assert stat.S_IMODE(agy_wrapper.stat().st_mode) == 0o700
    agy_wrap_text = agy_wrapper.read_text(encoding="utf-8")
    assert f'AGY_ISOLATED_HOME="{agy_home}"' in agy_wrap_text
    assert f'XDG_CONFIG_HOME="{agy_home}/.xdg/config"' in agy_wrap_text
    assert f'XDG_CACHE_HOME="{agy_home}/.xdg/cache"' in agy_wrap_text
    # Real user HOME is not overwritten inside launcher so macOS Keychain stays intact.
    assert "export HOME=" not in agy_wrap_text
    agy_ver = _sub.run([str(agy_wrapper), "--version"], capture_output=True, text=True, check=True)
    assert agy_ver.stdout.strip() == "1.6.3"

    from agpkg.harnesses import get_custom_harness

    agy_spec = get_custom_harness("agy-local", agpkg_home=agpkg_home)
    assert agy_spec is not None
    assert agy_spec.binary == str(agy_wrapper.resolve())
    assert agy_spec.readonly_args == ["--mode", "plan", "--sandbox"]
    assert agy_spec.write_args == ["--mode", "accept-edits", "--sandbox"]
    detected_after = detect_installed_harnesses(agpkg_home=agpkg_home)
    assert detected_after["agy"]["isolated_binary"] is True
    assert detected_after["agy-local"]["isolated_binary"] is True

    # Symlink attack inside bin/ is refused cleanly.
    sym_dir = resolved_home / "harnesses" / "codex" / "bin" / "codex"
    sym_dir.unlink()
    sym_dir.symlink_to(nvm_bin / "dsh")
    assert resolve_managed_isolated_binary("codex", agpkg_home=agpkg_home) is None
    with pytest.raises(AgpkgError, match="symlink"):
        install_isolated_harness("codex", agpkg_home=agpkg_home, force=True, npm_bin=mock_npm)


def test_agy_minimal_path_discovery_and_official_installer_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import os
    import subprocess
    import urllib.request

    from agpkg.errors import AgpkgError
    from agpkg.harnesses import (
        AGY_INSTALL_SCRIPT_URL,
        install_isolated_harness,
        trusted_search_path,
    )
    from agpkg.quickstart import detect_installed_harnesses

    # 1) Minimal macOS GUI PATH=/usr/bin:/bin discovers `~/.local/bin/agy`.
    host_home = tmp_path / "gui-home"
    local_bin = host_home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    local_agy = local_bin / "agy"
    local_agy.write_text("#!/bin/sh\necho 1.6.3\n", encoding="utf-8")
    local_agy.chmod(0o755)

    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    agpkg_home = tmp_path / "agpkg-gui"
    resolved_path = trusted_search_path(agpkg_home=agpkg_home, raw_path=None)
    assert str(local_bin.resolve()) in resolved_path.split(os.pathsep)

    detected = detect_installed_harnesses(agpkg_home=agpkg_home)
    assert detected["agy"]["available"] is True
    assert detected["agy"]["binary"] == str(local_agy.resolve())
    assert detected["agy"]["isolated_binary"] is False

    # 2) When no host `agy` exists, fallback downloads & runs official install script safely.
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    agpkg_dl = tmp_path / "agpkg-download"

    with pytest.raises(AgpkgError, match="insecure agy installer URL"):
        install_isolated_harness(
            "agy",
            agpkg_home=agpkg_dl,
            agy_install_url="http://insecure.example/install.sh",
        )

    installer_payload = (
        b"#!/bin/sh\n"
        b"set -eu\n"
        b"target=''\n"
        b"while [ $# -gt 0 ]; do\n"
        b"  if [ \"$1\" = '-d' ]; then shift; target=\"$1\"; fi\n"
        b"  shift\n"
        b"done\n"
        b"mkdir -p \"$target\"\n"
        b"cat > \"$target/agy\" <<'EOF'\n"
        b"#!/bin/sh\n"
        b"if [ \"${1:-}\" = '--version' ]; then echo '1.6.3'; "
        b"else echo '{\"response\":\"ok\"}'; fi\n"
        b"EOF\n"
        b"chmod 700 \"$target/agy\"\n"
    )

    seen_urls: list[str] = []

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 30.0) -> io.BytesIO:
        seen_urls.append(req.full_url)
        return io.BytesIO(installer_payload)

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    dl_res = install_isolated_harness("agy", agpkg_home=agpkg_dl)
    assert seen_urls == [AGY_INSTALL_SCRIPT_URL]
    assert dl_res["ok"] is True
    assert dl_res["status"] == "installed"
    assert dl_res["source"] == "official-installer"
    assert dl_res["version"] == "1.6.3"

    out = subprocess.run(
        [dl_res["binary"], "--version"], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "1.6.3"
    assert install_isolated_harness("agy", agpkg_home=agpkg_dl)["status"] == "already_installed"


def test_npm_isolated_wrappers_self_isolate_env_and_respect_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import os
    import subprocess
    import sys

    from agpkg.harnesses import install_all_isolated_harnesses

    agpkg_home = tmp_path / "DeepStudio Home" / "agpkg"
    fake_host_home = tmp_path / "host-home"
    fake_host_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_host_home))

    toolchain = tmp_path / "mock-toolchain"
    toolchain.mkdir()
    (toolchain / "node").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (toolchain / "node").chmod(0o755)
    (toolchain / "agy").write_text("#!/bin/sh\necho 1.6.3\n", encoding="utf-8")
    (toolchain / "agy").chmod(0o755)
    mock_npm = toolchain / "npm"
    mock_npm.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "prefix = pathlib.Path(args[args.index('--prefix') + 1])\n"
        "pkg = args[-1]\n"
        "base = pkg.rsplit('@', 1)[0] if '@' in pkg[1:] else pkg\n"
        "bname = {\n"
        "    '@deepseek-ai/dsh': 'dsh',\n"
        "    '@anthropic-ai/claude-code': 'claude',\n"
        "    '@openai/codex': 'codex',\n"
        "    'opencode-ai': 'opencode',\n"
        "}[base]\n"
        "dot_bin = prefix / 'node_modules' / '.bin'\n"
        "dot_bin.mkdir(parents=True, exist_ok=True)\n"
        "exe = dot_bin / bname\n"
        "exe.write_text(\n"
        f"    f'#!{sys.executable}\\n'\n"
        "    'import json, os\\n'\n"
        "    'keys = [\"XDG_CONFIG_HOME\", \"XDG_DATA_HOME\", \"XDG_CACHE_HOME\", '\n"
        "    '\"XDG_STATE_HOME\", \"DSH_HOME\", \"DSH_AGENTS_HOME\", '\n"
        "    '\"CLAUDE_CONFIG_DIR\", \"CODEX_HOME\", \"HOME\"]\\n'\n"
        "    'print(json.dumps({k: os.environ.get(k, \"\") for k in keys}))\\n',\n"
        "    encoding='utf-8',\n"
        ")\n"
        "exe.chmod(0o755)\n",
        encoding="utf-8",
    )
    mock_npm.chmod(0o755)

    monkeypatch.setenv("PATH", f"{toolchain}{os.pathsep}/usr/bin:/bin")
    batch = install_all_isolated_harnesses(agpkg_home=agpkg_home, npm_bin=mock_npm)
    assert batch["ok"] is True

    resolved_home = agpkg_home.resolve()
    clean_base_env = {"PATH": "/usr/bin:/bin", "HOME": str(fake_host_home)}

    expected_specific = {
        "dsh": {"DSH_HOME": ".dsh", "DSH_AGENTS_HOME": ".agents"},
        "claude": {"CLAUDE_CONFIG_DIR": ".claude"},
        "codex": {"CODEX_HOME": ".codex"},
        "opencode": {},
    }
    for h_name, extra_vars in expected_specific.items():
        wrapper = resolved_home / "harnesses" / h_name / "bin" / h_name
        h_home = resolved_home / "harnesses" / h_name / "home"
        proc = subprocess.run(
            [str(wrapper)],
            env=clean_base_env,
            capture_output=True,
            text=True,
            check=True,
        )
        seen = json.loads(proc.stdout)
        assert seen["HOME"] == str(fake_host_home)
        for xdg_k, xdg_rel in (
            ("XDG_CONFIG_HOME", ".xdg/config"),
            ("XDG_DATA_HOME", ".xdg/data"),
            ("XDG_CACHE_HOME", ".xdg/cache"),
            ("XDG_STATE_HOME", ".xdg/state"),
        ):
            assert seen[xdg_k] == str(h_home / xdg_rel)
            assert stat.S_IMODE((h_home / xdg_rel).stat().st_mode) == 0o700
        for env_k, rel_sub in extra_vars.items():
            assert seen[env_k] == str(h_home / rel_sub)
            assert stat.S_IMODE((h_home / rel_sub).stat().st_mode) == 0o700

    # Explicit overrides (e.g. from `agpkg run`) win over wrapper defaults.
    override_dir = str(tmp_path / "per-run-override")
    claude_wrapper = resolved_home / "harnesses" / "claude" / "bin" / "claude"
    proc_ov = subprocess.run(
        [str(claude_wrapper)],
        env={
            **clean_base_env,
            "CLAUDE_CONFIG_DIR": f"{override_dir}/claude",
            "XDG_CONFIG_HOME": f"{override_dir}/xdg-cfg",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    seen_ov = json.loads(proc_ov.stdout)
    assert seen_ov["CLAUDE_CONFIG_DIR"] == f"{override_dir}/claude"
    assert seen_ov["XDG_CONFIG_HOME"] == f"{override_dir}/xdg-cfg"
    assert seen_ov["XDG_DATA_HOME"] == str(
        resolved_home / "harnesses" / "claude" / "home" / ".xdg" / "data"
    )
