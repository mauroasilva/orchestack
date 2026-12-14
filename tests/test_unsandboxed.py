# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Unsandboxed agents (`D18`) and help-probed agent CLI flags."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from orchestack.agents import cli_flags
from orchestack.agents.claude_code import CLAUDE_BYPASS_FLAG, ClaudeCodeAgent
from orchestack.agents.codex import CODEX_BYPASS_FLAG, CodexAgent
from orchestack.agents.factory import create_agent_backend
from orchestack.cli import app
from orchestack.config import RepoConfig, load_repo_config

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"

# Long flags of `codex exec --help` and `codex exec resume --help` in codex-cli 0.177.4.
CODEX_EXEC_FLAGS = frozenset(
    {
        "--config",
        "--model",
        "--sandbox",
        "--approve-for-me",
        CODEX_BYPASS_FLAG,
        "--cd",
        "--add-dir",
        "--json",
        "--skip-git-repo-check",
    }
)
CODEX_RESUME_FLAGS = frozenset(
    {"--config", "--last", "--all", "--model", CODEX_BYPASS_FLAG, "--json", "--strict-config"}
)


# --- configuration --------------------------------------------------------------------------


def test_unsandboxed_flag_precedence(tmp_path: Path) -> None:
    assert load_repo_config(repo_root=tmp_path, env={}).unsandboxed is False
    (tmp_path / ".orchestack.toml").write_text(
        "[orchestack]\nunsandboxed = true\n", encoding="utf-8"
    )
    assert load_repo_config(repo_root=tmp_path, env={}).unsandboxed is True
    env_off = {"ORCHESTACK_UNSANDBOXED": "false"}
    assert load_repo_config(repo_root=tmp_path, env=env_off).unsandboxed is False
    cfg = load_repo_config(repo_root=tmp_path, env=env_off, unsandboxed=True)
    assert cfg.unsandboxed is True


def test_factory_passes_unsandboxed_from_config(tmp_path: Path) -> None:
    for agent in ("claude", "codex"):
        cfg = RepoConfig(repo_root=tmp_path, agent_type=agent, unsandboxed=True)
        backend: Any = create_agent_backend(cfg)
        assert backend.unsandboxed is True
        overridden: Any = create_agent_backend(cfg, unsandboxed=False)
        assert overridden.unsandboxed is False
        default: Any = create_agent_backend(RepoConfig(repo_root=tmp_path, agent_type=agent))
        assert default.unsandboxed is False


# --- claude ---------------------------------------------------------------------------------


def test_claude_skips_permissions_only_when_unsandboxed() -> None:
    sandboxed = ClaudeCodeAgent(claude_bin="claude").build_command("go")
    assert CLAUDE_BYPASS_FLAG not in sandboxed
    for session_id in (None, "sess-1"):
        cmd = ClaudeCodeAgent(claude_bin="claude", unsandboxed=True).build_command(
            "go", session_id=session_id
        )
        assert cmd.count(CLAUDE_BYPASS_FLAG) == 1
        assert cmd[:3] == ["claude", "-p", "go"]


# --- codex ----------------------------------------------------------------------------------


def test_codex_unknown_cli_keeps_historical_flags() -> None:
    agent = CodexAgent(codex_bin="codex", repo_root=Path("/r"), add_dirs=["/x"])
    assert agent.build_command("P", repo_root=Path("/r")) == [
        "codex", "exec", "P", "--json", "-C", "/r", "--full-auto", "--add-dir", "/x",
    ]  # fmt: skip
    assert agent.build_command("P", session_id="T", repo_root=Path("/r")) == [
        "codex", "exec", "resume", "T", "P", "--json", "--full-auto", "--add-dir", "/x",
    ]  # fmt: skip


def test_codex_new_cli_uses_approve_for_me_and_config_on_resume() -> None:
    agent = CodexAgent(codex_bin="codex", repo_root=Path("/r"), model="m", add_dirs=["/x", "/y"])
    new = agent.build_command("P", repo_root=Path("/r"), supported_flags=CODEX_EXEC_FLAGS)
    assert new == [
        "codex", "exec", "P", "--json", "-C", "/r", "--approve-for-me", "--model", "m",
        "--add-dir", "/x", "--add-dir", "/y",
    ]  # fmt: skip
    resume = agent.build_command(
        "P", session_id="T", repo_root=Path("/r"), supported_flags=CODEX_RESUME_FLAGS
    )
    assert resume == [
        "codex", "exec", "resume", "T", "P", "--json",
        "-c", 'sandbox_mode="workspace-write"', "--model", "m",
        "-c", 'sandbox_workspace_write.writable_roots=["/x", "/y"]',
    ]  # fmt: skip
    for cmd in (new, resume):
        assert "--full-auto" not in cmd
        assert CODEX_BYPASS_FLAG not in cmd


def test_codex_explicit_sandbox_mode_on_resume_becomes_config() -> None:
    agent = CodexAgent(codex_bin="codex", sandbox_mode="read-only", full_auto=False)
    new = agent.build_command("P", repo_root=Path("/r"), supported_flags=CODEX_EXEC_FLAGS)
    assert new[-2:] == ["--sandbox", "read-only"]
    resume = agent.build_command(
        "P", session_id="T", repo_root=Path("/r"), supported_flags=CODEX_RESUME_FLAGS
    )
    assert resume[-2:] == ["-c", 'sandbox_mode="read-only"']
    # A CLI without --sandbox or --config gets no sandbox flag rather than a rejected one.
    bare = agent.build_command(
        "P", session_id="T", repo_root=Path("/r"), supported_flags=frozenset({"--json"})
    )
    assert bare == ["codex", "exec", "resume", "T", "P", "--json"]


@pytest.mark.parametrize(
    ("session_id", "flags"),
    [(None, None), ("T", None), (None, CODEX_EXEC_FLAGS), ("T", CODEX_RESUME_FLAGS)],
)
def test_codex_unsandboxed_bypasses_on_exec_and_resume(
    session_id: str | None, flags: frozenset[str] | None
) -> None:
    agent = CodexAgent(
        codex_bin="codex", unsandboxed=True, sandbox_mode="workspace-write", add_dirs=["/x"]
    )
    cmd = agent.build_command(
        "P", session_id=session_id, repo_root=Path("/r"), supported_flags=flags
    )
    assert cmd.count(CODEX_BYPASS_FLAG) == 1
    for dropped in ("--full-auto", "--approve-for-me", "--sandbox", "--add-dir", "-c"):
        assert dropped not in cmd


def test_codex_run_turn_probes_help_once_per_subcommand(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []
    help_text = {
        ("exec", "--help"): "Options:\n  --approve-for-me\n  -C, --cd <DIR>\n  --add-dir <DIR>\n",
        ("exec", "resume", "--help"): "Options:\n  -c, --config <key=value>\n  --json\n",
    }

    def fake_run(cmd: list[str], *_a: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        text = help_text.get(tuple(cmd[1:]))
        if text is not None:
            return subprocess.CompletedProcess(cmd, 0, text, "")
        out = json.dumps({"type": "thread.started", "thread_id": "thread-1"})
        return subprocess.CompletedProcess(cmd, 0, out + "\n", "")

    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr("orchestack.agents.codex.prompt_via_stdin", lambda: False)
    agent = CodexAgent(codex_bin="codex", repo_root=tmp_path, sessions_dir=tmp_path / "s")
    for session_id in (None, "T", None, "T"):
        agent.run_turn("P", repo_root=tmp_path, session_id=session_id)

    turns = [c for c in calls if c[-1] != "--help"]
    probes = [c for c in calls if c[-1] == "--help"]
    assert probes == [["codex", "exec", "--help"], ["codex", "exec", "resume", "--help"]]
    assert "--approve-for-me" in turns[0]
    assert turns[1][-2:] == ["-c", 'sandbox_mode="workspace-write"']
    assert all("--full-auto" not in c for c in turns)


# --- flag probing ---------------------------------------------------------------------------


def test_parse_long_flags_reads_options_not_prose() -> None:
    text = (
        "Usage: codex exec [OPTIONS] [PROMPT]\n"
        "  -c, --config <key=value>   Override a key, e.g. foo--bar\n"
        "      --dangerously-bypass-approvals-and-sandbox\n"
        "  -s, --sandbox <SANDBOX_MODE>  [possible values: read-only]\n"
    )
    assert cli_flags.parse_long_flags(text) == {
        "--config",
        "--dangerously-bypass-approvals-and-sandbox",
        "--sandbox",
    }


def test_probe_is_cached_and_failures_are_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert cli_flags.probe_long_flags([str(tmp_path / "missing-cli"), "--help"]) is None
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], *_a: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        code = 2 if "bad" in cmd[0] else 0
        return subprocess.CompletedProcess(cmd, code, "  --yolo  Approve everything\n", "")

    monkeypatch.setattr("subprocess.run", fake_run)
    assert cli_flags.probe_long_flags(["agy", "--help"]) == frozenset({"--yolo"})
    assert cli_flags.probe_long_flags(["agy", "--help"]) == frozenset({"--yolo"})
    assert cli_flags.probe_long_flags(["bad", "--help"]) is None
    assert calls == [["agy", "--help"], ["bad", "--help"]]


# --- daemon ---------------------------------------------------------------------------------


@pytest.fixture
def daemon_runner(monkeypatch: pytest.MonkeyPatch) -> Any:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    module: Any = importlib.import_module("daemon_runner")
    monkeypatch.setattr(module, "ACTIVE_CONFIG", module.ACTIVE_CONFIG)
    return module


def _set_unsandboxed(daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    cfg = RepoConfig(repo_root=daemon_runner.REPO_ROOT, unsandboxed=on)
    monkeypatch.setattr(daemon_runner, "ACTIVE_CONFIG", cfg)


@pytest.mark.parametrize(
    ("help_out", "expected"),
    [
        ("  --dangerously-skip-permissions\n  --yolo\n", ["--dangerously-skip-permissions"]),
        ("  --yolo  approve all\n", ["--yolo"]),
        ("  --model <M>\n", []),
    ],
)
def test_agy_unsandboxed_drops_sandbox_and_uses_listed_bypass_flag(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    help_out: str,
    expected: list[str],
) -> None:
    def fake_run(cmd: list[str], *_a: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        assert cmd == ["/opt/agy", "--help"]
        return subprocess.CompletedProcess(cmd, 0, help_out, "")

    monkeypatch.setattr("subprocess.run", fake_run)
    _set_unsandboxed(daemon_runner, monkeypatch, True)
    cmd = daemon_runner._build_agy_session_cmd("/opt/agy", "do it")
    assert "--sandbox" not in cmd
    assert cmd[1 : 1 + len(expected)] == expected
    assert cmd[-2] == "-p"
    assert daemon_runner._dry_run_backend_label("agy") == "agy (unsandboxed)"
    notes = daemon_runner._unsandboxed_startup_notes("agy", "/opt/agy")
    assert ("lists no known approval-bypass flag" in notes[0]) is (not expected)


def test_agy_stays_sandboxed_by_default(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("subprocess.run", lambda *_a, **_kw: pytest.fail("no probe by default"))
    _set_unsandboxed(daemon_runner, monkeypatch, False)
    cmd = daemon_runner._build_agy_session_cmd("/opt/agy", "do it")
    assert cmd[:2] == ["/opt/agy", "--sandbox"]
    assert daemon_runner._dry_run_backend_label("agy") == "agy (--sandbox)"
    assert daemon_runner._dry_run_backend_label("claude") == "claude"


@pytest.mark.parametrize(
    ("euid", "is_sandbox", "warned"), [(0, "", True), (0, "1", False), (1000, "", False)]
)
def test_claude_root_warning(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    euid: int,
    is_sandbox: str,
    warned: bool,
) -> None:
    monkeypatch.setattr(daemon_runner.os, "geteuid", lambda: euid, raising=False)
    monkeypatch.setenv("IS_SANDBOX", is_sandbox)
    notes = daemon_runner._unsandboxed_startup_notes("claude", "/usr/bin/claude")
    assert notes[0] == f"claude runs with {CLAUDE_BYPASS_FLAG}"
    assert any("refuses --dangerously-skip-permissions" in n for n in notes) is warned


def test_daemon_argparse_accepts_unsandboxed() -> None:
    res = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "daemon_runner.py"), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert res.returncode == 0, res.stderr
    assert "--unsandboxed" in res.stdout
    assert "--no-unsandboxed" in res.stdout


# --- CLI ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "flag"),
    [
        (["run", "--unsandboxed"], "--unsandboxed"),
        (["--unsandboxed", "--dry-run"], "--unsandboxed"),
        (["run", "--no-unsandboxed"], "--no-unsandboxed"),
    ],
)
def test_cli_forwards_unsandboxed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], flag: str
) -> None:
    captured: list[list[str]] = []
    configs: list[RepoConfig] = []

    class FakeDaemonModule:
        @staticmethod
        def main() -> None:
            captured.append(list(sys.argv))

    monkeypatch.setattr("orchestack.cli._load_daemon_runner_module", lambda: FakeDaemonModule)
    monkeypatch.setattr("orchestack.cli.configure_runtime", configs.append)
    res = CliRunner().invoke(app, [*args, "--repo", str(tmp_path)])
    assert res.exit_code == 0, res.output
    assert flag in captured[0]
    assert configs[0].unsandboxed is (flag == "--unsandboxed")


def test_status_reports_agent_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class NoPrs:
        def list_open_prs(self) -> list[Any]:
            return []

    monkeypatch.setattr("orchestack.cli.create_forge_provider", lambda _cfg: NoPrs())
    runner = CliRunner()
    runner.invoke(app, ["init", "--repo", str(tmp_path), "--forge", "github", "--agent", "claude"])
    assert "Agent sandbox   : on" in runner.invoke(app, ["status", "--repo", str(tmp_path)]).stdout
    monkeypatch.setenv("ORCHESTACK_UNSANDBOXED", "1")
    res = runner.invoke(app, ["status", "--repo", str(tmp_path), "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["agent_sandbox"] == "off (unsandboxed)"
