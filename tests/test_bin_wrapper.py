"""Guards for the `bin/mdclaw` container wrapper and the agent guides.

A user namespace silently strips the setuid bit from Singularity's starter and
from fusermount3, so the SIF cannot be mounted and every invocation re-extracts
it instead (measured: 0.4 s -> 66 s with a 5.1 GB SIF). Agents reach for
`unshare -Ur` when they hit the NIS/LDAP `unknown userid` warning, so the
wrapper says so out loud.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER = REPO_ROOT / "bin" / "mdclaw"
WARNING_MARKER = "user namespace"


def _host_free_env() -> dict[str, str]:
    """The test process's environment without the host's MDClaw selection."""
    return {key: val for key, val in os.environ.items()
            if not key.startswith(("MDCLAW_", "CLAUDE_PLUGIN_"))}


def _stub_runtime(path: Path) -> None:
    """Record the wrapper's arguments even on hosts with multi-call coreutils."""
    recorder = REPO_ROOT / "tests/data/record-wrapper-args.sh"
    if os.access(recorder, os.X_OK):
        path.symlink_to(recorder)  # Also works on a noexec temporary filesystem.
    else:
        # The checkout may be noexec or unpacked without executable bits.
        shutil.copyfile(recorder, path)
        path.chmod(0o755)


def _run_wrapper(
    tmp_path: Path,
    *,
    user_namespace: bool,
) -> subprocess.CompletedProcess:
    """Run with a deterministic simulated uid_map."""
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    _stub_runtime(stub_bin / "singularity")

    sif = tmp_path / "mdclaw.sif"
    sif.write_text("stub sif")
    uid_map = tmp_path / "uid_map"
    uid_map.write_text(
        "         0     100000      65536\n"
        if user_namespace
        else "         0          0 4294967295\n"
    )

    env = _host_free_env()
    env["PATH"] = f"{stub_bin}{os.pathsep}{env['PATH']}"
    env["MDCLAW_RUNTIME"] = "singularity"
    env["MDCLAW_SIF"] = str(sif)
    env["MDCLAW_UID_MAP_FILE"] = str(uid_map)

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is unavailable on this host")
    # Invoke through Bash so a noexec checkout or lost archive mode bits do
    # not prevent the behavior under test from running.
    command = [bash, str(WRAPPER), "solvate_structure"]
    return subprocess.run(
        command, env=env, cwd=tmp_path, capture_output=True, text=True, check=False
    )


def test_wrapper_is_quiet_outside_a_user_namespace(tmp_path: Path):
    result = _run_wrapper(tmp_path, user_namespace=False)

    assert result.returncode == 0, result.stderr
    assert WARNING_MARKER not in result.stderr
    assert str(tmp_path / "mdclaw.sif") in result.stdout


def test_wrapper_warns_inside_a_user_namespace(tmp_path: Path):
    result = _run_wrapper(tmp_path, user_namespace=True)

    assert WARNING_MARKER in result.stderr
    assert "unshare" in result.stderr
    # The warning must not contaminate stdout: agents parse `--list-json`.
    assert str(tmp_path / "mdclaw.sif") in result.stdout
    assert WARNING_MARKER not in result.stdout


def test_agent_guides_stay_identical():
    """CLAUDE.md and AGENTS.md are mirrors; the guide itself requires it."""
    claude = (REPO_ROOT / "CLAUDE.md").read_text()
    agents = (REPO_ROOT / "AGENTS.md").read_text()

    assert claude == agents, "CLAUDE.md and AGENTS.md have drifted apart"


def test_agent_guides_warn_against_user_namespaces():
    """The `unknown userid` fix must not read as an invitation to unshare."""
    guide = (REPO_ROOT / "CLAUDE.md").read_text()
    userid_section = guide.split("unknown userid", 1)
    assert len(userid_section) == 2, "the unknown-userid guidance disappeared"

    following = userid_section[1]
    assert "unshare" in following
    assert "--no-home" in following


def _route(tmp_path: Path, args: list[str]) -> str:
    """"native" or "container" for one wrapper invocation, with both stubbed."""
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is unavailable on this host")
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir(exist_ok=True)
    for name in ("singularity", "python3"):
        if not (stub_bin / name).exists():
            _stub_runtime(stub_bin / name)
    sif = tmp_path / "mdclaw.sif"
    sif.write_text("stub sif")
    env = _host_free_env()
    env.update(PATH=f"{stub_bin}{os.pathsep}{env['PATH']}", MDCLAW_RUNTIME="singularity",
               MDCLAW_SIF=str(sif))
    out = subprocess.run([bash, str(WRAPPER), *args], env=env, text=True,
                         capture_output=True, timeout=10, check=True).stdout
    if out.startswith("-m mdclaw._cli"):
        return "native"
    assert out.startswith("exec "), out
    return "container"


@pytest.mark.parametrize("args,expected", [
    (["list_tracked_jobs", "--sync"], "native"),
    # Global options may precede the tool; their values are not the tool name.
    (["--output", "full", "list_tracked_jobs", "--sync"], "native"),
    (["--output=full", "check_job", "--job-id", "1"], "native"),
    (["--job-dir", "jd", "--node-id", "min_001", "submit_job", "--script", "x"], "native"),
    (["--job-dir", "jd", "--node-id", "min_001", "run_minimization"], "container"),
    # A Slurm tool name appearing as another tool's value does not reroute it.
    (["solvate_structure", "--label", "check_job"], "container"),
])
def test_slurm_tools_run_natively_wherever_global_options_sit(tmp_path, args, expected):
    assert _route(tmp_path, args) == expected


def _pixi_fixture(tmp_path: Path) -> tuple[Path, dict]:
    """A wrapper copy whose PKG_ROOT is tmp_path, with a stub pixi on PATH."""
    wrapper_dir = tmp_path / "bin"
    wrapper_dir.mkdir()
    wrapper_copy = wrapper_dir / "mdclaw"
    wrapper_copy.write_text(WRAPPER.read_text())
    shutil.copytree(REPO_ROOT / "scripts/_internal", tmp_path / "scripts/_internal")
    (tmp_path / "pixi.toml").write_text("[workspace]\n")
    (tmp_path / ".pixi" / "envs" / "default").mkdir(parents=True)
    stub_bin = tmp_path / "stubs"
    stub_bin.mkdir()
    _stub_runtime(stub_bin / "pixi")
    env = _host_free_env()
    env["PATH"] = f"{stub_bin}{os.pathsep}{env['PATH']}"
    # Hide the host's NVIDIA driver: the pixi environment choice depends on it.
    env["MDCLAW_NVIDIA_VERSION_FILE"] = str(tmp_path / "no-nvidia-driver")
    return wrapper_copy, env


def test_wrapper_autodetects_checkout_pixi_env_first(tmp_path: Path):
    """A .pixi env in the checkout wins the auto-detection for compute tools."""
    wrapper_copy, env = _pixi_fixture(tmp_path)
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is unavailable on this host")

    result = subprocess.run(
        [bash, str(wrapper_copy), "solvate_structure"],
        env=env, cwd=tmp_path, capture_output=True, text=True, check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(
        f"run --frozen --no-install --manifest-path {tmp_path}/pixi.toml -e default python -m mdclaw._cli"
    ), result.stdout


def test_wrapper_explicit_pixi_runtime(tmp_path: Path):
    wrapper_copy, env = _pixi_fixture(tmp_path)
    env["MDCLAW_RUNTIME"] = "pixi"
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is unavailable on this host")

    result = subprocess.run(
        [bash, str(wrapper_copy), "solvate_structure", "--label", "x"],
        env=env, cwd=tmp_path, capture_output=True, text=True, check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "python -m mdclaw._cli solvate_structure --label x" in result.stdout


def test_wrapper_global_value_options_match_the_cli():
    import re

    from mdclaw._cli import _GLOBAL_VALUE_OPTIONS

    declared = re.search(r'^GLOBAL_VALUE_OPTIONS="([^"]*)"', WRAPPER.read_text(), re.M).group(1)
    assert set(declared.split()) == set(_GLOBAL_VALUE_OPTIONS)
