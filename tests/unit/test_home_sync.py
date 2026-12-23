"""Unit tests for cross-AGPKG_HOME inspection and secret-safe import (home_sync)."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from agpkg.errors import AgpkgError, RecipeValidationError
from agpkg.harnesses import CustomHarnessSpec, register_custom_harness
from agpkg.home_sync import import_agpkg_home, inspect_agpkg_home
from agpkg.paths import atomic_write_private_text, ensure_agpkg_layout, get_flows_dir
from agpkg.profiles import add_profile, list_profiles, load_profiles_store, use_profile


def _build_standalone_source_home(tmp_path: Path) -> Path:
    src_home = tmp_path / "src-agpkg"
    (src_home / "envs" / "research-opt").mkdir(parents=True, mode=0o700)
    (src_home / "envs" / "research-opt" / "agpkg.toml").write_text(
        'name = "research-opt"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    (src_home / "envs" / "research-opt" / "run.sh").write_text(
        "#!/bin/sh\necho env-ok\n",
        encoding="utf-8",
    )
    os.chmod(src_home / "envs" / "research-opt" / "run.sh", 0o755)

    # Non-secret profile + active selection
    add_profile(
        "magpie",
        provider="openai-compatible",
        base_url="https://vps.example.invalid/magpie/v1",
        api_key_env="MAGPIE_API_KEY",
        fast_model="cursor/gemini-4-neon@300k",
        balanced_model="cursor/gpt-6.3-astra@1m",
        strong_model="cursor/gpt-6.3-astra@1m",
        agpkg_home=src_home,
    )
    use_profile("magpie", agpkg_home=src_home)

    # Isolated harness dsh/{pkg,bin,home} + internal npm-style relative symlink + auth token in home
    h_dir = src_home / "harnesses" / "dsh"
    pkg_dir = h_dir / "pkg"
    pkg_target = pkg_dir / "node_modules" / "@deepseek-ai" / "dsh" / "bin"
    pkg_dot_bin = pkg_dir / "node_modules" / ".bin"
    bin_dir = h_dir / "bin"
    home_dir = h_dir / "home"
    for d in (pkg_target, pkg_dot_bin, bin_dir, home_dir):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)

    cli_js = pkg_target / "dsh-cli.sh"
    cli_js.write_text("#!/bin/sh\necho \"STANDALONE_DSH_OK:$0\"\n", encoding="utf-8")
    os.chmod(cli_js, 0o755)
    # Typical npm relative symlink inside node_modules/.bin
    os.symlink("../@deepseek-ai/dsh/bin/dsh-cli.sh", pkg_dot_bin / "dsh")

    wrapper = bin_dir / "dsh"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'exec "{src_home}/harnesses/dsh/pkg/node_modules/.bin/dsh" "$@"\n',
        encoding="utf-8",
    )
    os.chmod(wrapper, 0o700)

    # Sensitive credential / session cache inside source home/ that MUST NEVER be copied
    (home_dir / ".auth.json").write_text(
        json.dumps({"token": "sk-source-session-secret-must-not-copy"}),
        encoding="utf-8",
    )
    os.chmod(home_dir / ".auth.json", 0o600)

    # Valid shared global flow under $AGPKG_HOME/flows/
    flows_dir = src_home / "flows"
    flows_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(flows_dir, 0o700)
    (flows_dir / "custom-dag.flow.md").write_text(
        "---\n"
        "name: custom-dag\n"
        "---\n\n"
        "# Custom DAG\n\n"
        "## Flow\n\n"
        "1. `[agent] build::local::coder::main` (scope: [src/**])\n",
        encoding="utf-8",
    )
    os.chmod(flows_dir / "custom-dag.flow.md", 0o600)

    register_custom_harness(
        CustomHarnessSpec(
            name="dsh-local",
            isolation_mode="persistent-local",
            base_harness="dsh",
            binary=str(wrapper),
            argv_template=["run", "{prompt}"],
            auth_env_vars=["DEEPSEEK_API_KEY"],
            env_overrides={"DSH_ROOT_REF": f"{src_home}/harnesses/dsh/pkg"},
        ),
        agpkg_home=src_home,
    )
    return src_home


def test_inspect_and_import_agpkg_home_self_contained_and_no_secret_copy(tmp_path: Path) -> None:
    src_home = _build_standalone_source_home(tmp_path)
    tgt_home = tmp_path / "deepstudio-agpkg"

    missing_info = inspect_agpkg_home(tgt_home)
    assert missing_info["exists"] is False
    assert missing_info["envs"] == []

    info = inspect_agpkg_home(src_home)
    assert info["exists"] is True
    assert info["envs"] == ["research-opt"]
    assert info["harnesses"] == ["dsh-local"]
    assert info["isolated_binaries"] == ["dsh"]
    assert info["profiles"] == ["magpie"]
    assert info["flows"] == ["custom-dag.flow.md"]
    assert info["active_profile"] == "magpie"
    assert "sk-source-session-secret-must-not-copy" not in json.dumps(info)

    res = import_agpkg_home(src_home, tgt_home)
    assert res["ok"] is True
    assert res["imported"] == {
        "profiles": ["magpie"],
        "harnesses": ["dsh-local"],
        "envs": ["research-opt"],
        "flows": ["custom-dag.flow.md"],
    }
    assert res["skipped"] == {"profiles": [], "harnesses": [], "envs": [], "flows": []}
    assert stat.S_IMODE(get_flows_dir(tgt_home).stat().st_mode) == 0o700
    assert stat.S_IMODE((get_flows_dir(tgt_home) / "custom-dag.flow.md").stat().st_mode) == 0o600
    assert ensure_agpkg_layout(tgt_home) == tgt_home.resolve()

    # Verify permissions: 0600 stores, 0700 dirs & wrapper
    assert stat.S_IMODE((tgt_home / "profiles.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((tgt_home / "harnesses.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((tgt_home / "harnesses" / "dsh" / "bin" / "dsh").stat().st_mode) == 0o700

    # Verify home/ credentials were NEVER copied and target home/ is clean empty isolation tree
    assert not (tgt_home / "harnesses" / "dsh" / "home" / ".auth.json").exists()
    assert (tgt_home / "harnesses" / "dsh" / "home" / ".xdg" / "config").is_dir()

    # Verify paths inside harnesses.json & bin wrapper point strictly to tgt_home, not src_home
    tgt_h_json = json.loads((tgt_home / "harnesses.json").read_text(encoding="utf-8"))
    dsh_spec = tgt_h_json["harnesses"]["dsh-local"]
    expected_bin = f"{tgt_home.resolve()}/harnesses/dsh/bin/dsh"
    assert dsh_spec["binary"] == expected_bin
    assert dsh_spec["env_overrides"]["DSH_ROOT_REF"] == (
        f"{tgt_home.resolve()}/harnesses/dsh/pkg"
    )
    wrapper_text = (tgt_home / "harnesses" / "dsh" / "bin" / "dsh").read_text(encoding="utf-8")
    assert str(src_home.resolve()) not in wrapper_text
    assert str(tgt_home.resolve()) in wrapper_text

    # Verify profile imported & active_profile inherited cleanly
    tgt_profiles = load_profiles_store(tgt_home)
    assert tgt_profiles.active_profile == "magpie"
    assert tgt_profiles.profiles["magpie"].fast_model == "cursor/gemini-4-neon@300k"

    # Delete source_home completely -> imported bin/dsh MUST still execute cleanly!
    shutil.rmtree(src_home)
    assert not src_home.exists()
    proc = subprocess.run(
        [expected_bin],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "STANDALONE_DSH_OK:" in proc.stdout
    assert (tgt_home / "envs" / "research-opt" / "agpkg.toml").is_file()


def test_import_agpkg_home_overwrite_vs_skip_and_active_profile_preservation(
    tmp_path: Path,
) -> None:
    src_home = _build_standalone_source_home(tmp_path)
    tgt_home = tmp_path / "tgt-agpkg"

    # Pre-seed target with existing items & custom active profile
    add_profile(
        "magpie",
        provider="openai-compatible",
        fast_model="old-fast",
        balanced_model="old-bal",
        strong_model="old-str",
        agpkg_home=tgt_home,
    )
    add_profile(
        "local-custom",
        provider="deepseek",
        fast_model="deepseek-chat",
        balanced_model="deepseek-chat",
        strong_model="deepseek-reasoner",
        agpkg_home=tgt_home,
    )
    use_profile("local-custom", agpkg_home=tgt_home)
    (tgt_home / "envs" / "research-opt").mkdir(parents=True, mode=0o700)
    (tgt_home / "envs" / "research-opt" / "marker.txt").write_text("keep-me", encoding="utf-8")
    (tgt_home / "flows").mkdir(parents=True, mode=0o700, exist_ok=True)
    (tgt_home / "flows" / "custom-dag.flow.md").write_text(
        "---\nname: existing\n---\n\n# Existing\n\n## Flow\n\n1. `[tool] gate::verify`\n",
        encoding="utf-8",
    )

    # overwrite=False skips collisions and preserves non-default target active_profile
    res_skip = import_agpkg_home(src_home, tgt_home, overwrite=False)
    assert res_skip["skipped"]["profiles"] == ["magpie"]
    assert res_skip["skipped"]["envs"] == ["research-opt"]
    assert res_skip["skipped"]["flows"] == ["custom-dag.flow.md"]
    assert res_skip["imported"]["harnesses"] == ["dsh-local"]
    assert load_profiles_store(tgt_home).active_profile == "local-custom"
    assert load_profiles_store(tgt_home).profiles["magpie"].fast_model == "old-fast"
    assert (tgt_home / "envs" / "research-opt" / "marker.txt").read_text(
        encoding="utf-8"
    ) == "keep-me"
    assert "name: existing" in (tgt_home / "flows" / "custom-dag.flow.md").read_text(
        encoding="utf-8"
    )

    # Second run skips dsh-local too when overwrite=False
    res_skip2 = import_agpkg_home(src_home, tgt_home, include=("harnesses",), overwrite=False)
    assert res_skip2["skipped"]["harnesses"] == ["dsh-local"]
    assert res_skip2["imported"]["harnesses"] == []

    # overwrite=True updates collided entries while preserving non-default target active_profile
    res_ow = import_agpkg_home(src_home, tgt_home, overwrite=True)
    assert res_ow["imported"] == {
        "profiles": ["magpie"],
        "harnesses": ["dsh-local"],
        "envs": ["research-opt"],
        "flows": ["custom-dag.flow.md"],
    }
    assert "name: custom-dag" in (tgt_home / "flows" / "custom-dag.flow.md").read_text(
        encoding="utf-8"
    )
    assert (
        load_profiles_store(tgt_home).profiles["magpie"].fast_model
        == "cursor/gemini-4-neon@300k"
    )
    assert load_profiles_store(tgt_home).active_profile == "local-custom"
    assert not (tgt_home / "envs" / "research-opt" / "marker.txt").exists()
    assert (tgt_home / "envs" / "research-opt" / "agpkg.toml").is_file()
    assert list_profiles(tgt_home)["active_profile"] == "local-custom"


def test_home_sync_rejects_symlinks_home_self_import_and_raw_secrets(tmp_path: Path) -> None:
    real_dir = tmp_path / "real-src"
    real_dir.mkdir(mode=0o700)
    sym_dir = tmp_path / "sym-src"
    sym_dir.symlink_to(real_dir)

    with pytest.raises(AgpkgError, match="symlink"):
        inspect_agpkg_home(sym_dir)
    with pytest.raises(AgpkgError, match="user home"):
        inspect_agpkg_home(Path.home())

    with pytest.raises(AgpkgError, match="does not exist"):
        import_agpkg_home(tmp_path / "missing", tmp_path / "tgt")
    with pytest.raises(AgpkgError, match="self-import"):
        import_agpkg_home(real_dir, real_dir)
    with pytest.raises(AgpkgError, match="nested"):
        import_agpkg_home(real_dir, real_dir / "nested")
    with pytest.raises(AgpkgError, match="user home"):
        import_agpkg_home(real_dir, Path.home())
    with pytest.raises(RecipeValidationError, match="Unknown import section"):
        import_agpkg_home(real_dir, tmp_path / "tgt", include=("tokens",))

    # Reject symlink escaping source env boundary atomically (no half-copied env)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("TOP_SECRET", encoding="utf-8")
    evil_env = real_dir / "envs" / "evil-env"
    evil_env.mkdir(parents=True, mode=0o700)
    (evil_env / "normal.txt").write_text("ok", encoding="utf-8")
    (evil_env / "escape.txt").symlink_to(outside)

    tgt_clean = tmp_path / "tgt-clean"
    with pytest.raises(AgpkgError, match="escaping"):
        import_agpkg_home(real_dir, tgt_clean, include=("envs",))
    assert not (tgt_clean / "envs" / "evil-env").exists()

    # Reject symlink escaping harness pkg/ boundary
    evil_pkg_dir = tmp_path / "src-bad-harness"
    pkg_sub = evil_pkg_dir / "harnesses" / "badh" / "pkg"
    pkg_sub.mkdir(parents=True, mode=0o700)
    (pkg_sub / "leak").symlink_to(outside)
    with pytest.raises(AgpkgError, match="escaping"):
        import_agpkg_home(evil_pkg_dir, tgt_clean, include=("harnesses",))
    assert not (tgt_clean / "harnesses" / "badh").exists()

    # Reject plaintext secret poisoned inside source profiles.json
    bad_prof_src = tmp_path / "src-bad-prof"
    bad_prof_src.mkdir(mode=0o700)
    atomic_write_private_text(
        bad_prof_src / "profiles.json",
        json.dumps(
            {
                "schema_version": "1.0",
                "active_profile": "default",
                "profiles": {
                    "evil": {
                        "name": "evil",
                        "provider": "openai",
                        "base_url": "https://api.openai.com/v1",
                        "api_key_env": "OPENAI_API_KEY",
                        "fast_model": "sk-ant-api03-RAWSecretKey12345",
                        "balanced_model": "gpt-5",
                        "strong_model": "gpt-5",
                    }
                },
            }
        ),
    )
    with pytest.raises(AgpkgError, match="Invalid profile"):
        import_agpkg_home(bad_prof_src, tgt_clean, include=("profiles",))

    # Reject symlinked flow and raw-secret poisoned flow
    bad_flow_src = tmp_path / "src-bad-flows"
    (bad_flow_src / "flows").mkdir(parents=True, mode=0o700)
    (bad_flow_src / "flows" / "sym.flow.md").symlink_to(outside)
    with pytest.raises(AgpkgError, match="symlink"):
        import_agpkg_home(bad_flow_src, tgt_clean, include=("flows",))
    (bad_flow_src / "flows" / "sym.flow.md").unlink()
    (bad_flow_src / "flows" / "secret.flow.md").write_text(
        "---\nname: bad\n---\n\n## Flow\n\n1. `[agent] build::local::coder::main`: "
        "sk-ant-api03-RAWSecretKey12345\n",
        encoding="utf-8",
    )
    with pytest.raises(AgpkgError, match="secret"):
        import_agpkg_home(bad_flow_src, tgt_clean, include=("flows",))


def test_import_agpkg_home_migrates_isolated_agy_without_home_secrets(tmp_path: Path) -> None:
    src_home = tmp_path / "src-agy"
    tgt_home = tmp_path / "DeepStudio Home" / "agpkg"

    agy_dir = src_home / "harnesses" / "agy"
    for sub in ("pkg", "bin", "home/.xdg/config"):
        (agy_dir / sub).mkdir(parents=True, mode=0o700)
        os.chmod(agy_dir / sub, 0o700)

    pkg_agy = agy_dir / "pkg" / "agy"
    pkg_agy.write_text(
        "#!/bin/sh\n"
        'if [ "${1:-}" = "--version" ]; then echo "1.6.3:$AGY_ISOLATED_HOME"; fi\n',
        encoding="utf-8",
    )
    os.chmod(pkg_agy, 0o700)

    bin_agy = agy_dir / "bin" / "agy"
    bin_agy.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        f'export AGY_ISOLATED_HOME="{src_home}/harnesses/agy/home"\n'
        f'export XDG_CONFIG_HOME="{src_home}/harnesses/agy/home/.xdg/config"\n'
        f'exec "{src_home}/harnesses/agy/pkg/agy" "$@"\n',
        encoding="utf-8",
    )
    os.chmod(bin_agy, 0o700)

    # Secrets inside source agy home/ must NOT be copied to target.
    (agy_dir / "home" / ".xdg" / "config" / "oauth.json").write_text(
        '{"token":"sk-agy-secret-token"}\n', encoding="utf-8"
    )

    register_custom_harness(
        CustomHarnessSpec(
            name="agy-local",
            isolation_mode="persistent-local",
            base_harness="agy",
            binary=str(bin_agy),
            argv_template=["-p", "{prompt}", "--model", "{model}", "--output-format", "json"],
            readonly_args=["--mode", "plan", "--sandbox"],
            write_args=["--mode", "accept-edits", "--sandbox"],
            auth_env_vars=["GEMINI_API_KEY", "GOOGLE_API_KEY"],
            output_format="json",
            result_json_path="response",
        ),
        agpkg_home=src_home,
    )

    info = inspect_agpkg_home(src_home)
    assert "agy" in info["isolated_binaries"]
    assert "agy-local" in info["harnesses"]

    res = import_agpkg_home(src_home, tgt_home, include=("harnesses",))
    assert res["ok"] is True
    assert res["imported"]["harnesses"] == ["agy-local"]
    assert not (tgt_home / "harnesses" / "agy" / "home" / ".xdg" / "config" / "oauth.json").exists()

    tgt_bin = tgt_home / "harnesses" / "agy" / "bin" / "agy"
    tgt_pkg = tgt_home / "harnesses" / "agy" / "pkg" / "agy"
    assert tgt_pkg.is_file() and stat.S_IMODE(tgt_pkg.stat().st_mode) == 0o700
    assert tgt_bin.is_file() and stat.S_IMODE(tgt_bin.stat().st_mode) == 0o700
    assert str(src_home) not in tgt_bin.read_text(encoding="utf-8")

    # Delete source standalone home and verify migrated target agy wrapper runs cleanly.
    shutil.rmtree(src_home)
    proc = subprocess.run([str(tgt_bin), "--version"], capture_output=True, text=True, check=True)
    expected_tgt_home = str(tgt_home.resolve() / "harnesses" / "agy" / "home")
    assert proc.stdout.strip() == f"1.6.3:{expected_tgt_home}"


def test_import_agpkg_home_rewrites_npm_self_isolated_wrappers_with_spaces(
    tmp_path: Path,
) -> None:
    import sys

    from agpkg.harnesses import _write_isolated_npm_wrapper

    src_home = tmp_path / "src-standalone"
    tgt_home = tmp_path / "Application Support" / "ResearchAllinOne" / "agpkg"

    for h_name in ("dsh", "claude", "codex", "opencode"):
        h_dir = src_home / "harnesses" / h_name
        pkg_dot_bin = h_dir / "pkg" / "node_modules" / ".bin"
        bin_dir = h_dir / "bin"
        home_dir = h_dir / "home"
        for d in (pkg_dot_bin, bin_dir, home_dir):
            d.mkdir(parents=True, mode=0o700)
            os.chmod(d, 0o700)
        cli_bin = pkg_dot_bin / h_name
        cli_bin.write_text(
            f"#!{sys.executable}\n"
            "import json, os\n"
            "keys = ['XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME', "
            "'DSH_HOME', 'DSH_AGENTS_HOME', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME']\n"
            "print(json.dumps({k: os.environ.get(k, '') for k in keys}))\n",
            encoding="utf-8",
        )
        os.chmod(cli_bin, 0o700)
        _write_isolated_npm_wrapper(
            bin_dir / h_name,
            harness_name=h_name,
            home_dir=home_dir,
            installed_cli=cli_bin,
            node_dir=None,
        )
        (home_dir / "stale-token.json").write_text('{"tok":"sk-secret"}', encoding="utf-8")

    res = import_agpkg_home(src_home, tgt_home, include=("harnesses",))
    assert res["ok"] is True
    assert set(res["imported"]["harnesses"]) == {"dsh", "claude", "codex", "opencode"}

    shutil.rmtree(src_home)
    resolved_tgt = tgt_home.resolve()
    clean_env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "empty-home")}

    for h_name, req_map in (
        ("dsh", {"DSH_HOME": ".dsh", "DSH_AGENTS_HOME": ".agents"}),
        ("claude", {"CLAUDE_CONFIG_DIR": ".claude"}),
        ("codex", {"CODEX_HOME": ".codex"}),
        ("opencode", {}),
    ):
        tgt_wrapper = resolved_tgt / "harnesses" / h_name / "bin" / h_name
        tgt_h_home = resolved_tgt / "harnesses" / h_name / "home"
        assert not (tgt_h_home / "stale-token.json").exists()
        assert str(src_home) not in tgt_wrapper.read_text(encoding="utf-8")
        proc = subprocess.run(
            [str(tgt_wrapper)],
            env=clean_env,
            capture_output=True,
            text=True,
            check=True,
        )
        seen = json.loads(proc.stdout)
        assert seen["XDG_CONFIG_HOME"] == str(tgt_h_home / ".xdg" / "config")
        assert seen["XDG_DATA_HOME"] == str(tgt_h_home / ".xdg" / "data")
        assert seen["XDG_CACHE_HOME"] == str(tgt_h_home / ".xdg" / "cache")
        assert seen["XDG_STATE_HOME"] == str(tgt_h_home / ".xdg" / "state")
        for env_k, rel_sub in req_map.items():
            assert seen[env_k] == str(tgt_h_home / rel_sub)
