# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Configurable agent session timeout and resuming a timed-out session (`D22`)."""

from __future__ import annotations

import importlib
import io
import json
import logging
import os
import subprocess
import sys
import time as real_time
from pathlib import Path
from typing import Any, ClassVar

import pytest
from typer.testing import CliRunner

from orchestack import cli
from orchestack.agents.claude_code import ClaudeCodeAgent
from orchestack.agents.codex import CodexAgent
from orchestack.config import load_repo_config
from orchestack.daemon_state import get_timed_out_session, load_daemon_session_state

SESSION_ID = "5d1e0f2a-aaaa-4bbb-8ccc-dddddddddddd"
FAKE_CLAUDE = "/fake/bin/claude"
FAKE_CODEX = "/fake/bin/codex"
FAKE_AGY = "/fake/bin/agy"

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}

_SNAPSHOT_ATTRS = (
    "REPO_ROOT",
    "QUEUED_DIR",
    "IMPLEMENTED_DIR",
    "LEARNINGS_DIR",
    "PR_DESC_PATH",
    "BRIEF_PATH",
    "PHASE_0000_QUESTIONS_FILE",
    "SESSION_STATE_FILE",
    "IMPLEMENTATION_STATS_PATH",
    "SETTINGS_FILE",
    "CLI_LOG_FILE",
    "DAEMON_DIR",
    "LOCK_FILE",
    "REVIEW_STATE_FILE",
    "LOGS_DIR",
    "PR_REVIEWS_FILE",
    "DAEMON_METRICS_FILE",
    "BASE_BRANCH",
    "BRANCH_PREFIX",
    "CHECK_CMD",
    "REQUIRE_LEARNINGS",
    "REQUIRE_PR_DESCRIPTION",
    "ACTIVE_CONFIG",
    "SAFE_BASELINE_ALLOW",
    "_LAST_BACKEND_SESSION_ID",
    "_LAST_BACKEND_RESPONSE",
    "_LAST_SESSION_TIMED_OUT",
    "_LAST_TURN_TIMEOUT",
    "_LAST_RECONCILE_OPENED_PR",
)


class _StopTurn(Exception):
    """Raised by the fake CLI once it has seen the turn's timeout."""


@pytest.fixture(autouse=True)
def _no_orchestack_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("ORCHESTACK_"):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def daemon_runner(monkeypatch: pytest.MonkeyPatch) -> Any:
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    module: Any = importlib.import_module("daemon_runner")
    for attr in _SNAPSHOT_ATTRS:
        monkeypatch.setattr(module, attr, getattr(module, attr))
    return module


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **_GIT_ENV},
    )
    return res.stdout.strip()


def _make_repo(tmp_path: Path, *, git: bool = False) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    prompt = repo / "prompts" / "queued" / "0001-example.md"
    prompt.parent.mkdir(parents=True)
    (repo / "prompts" / "implemented").mkdir(parents=True)
    (repo / "docs" / "learnings").mkdir(parents=True)
    prompt.write_text("# 0001 — Example\n", encoding="utf-8")
    if git:
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "seed")
        _git(repo, "checkout", "-q", "-b", "orchestack/0001-example")
    return repo, prompt


def _configure(
    daemon_runner: Any, repo: Path, *, agent: str, cloud: bool = False, minutes: str = "90"
) -> None:
    cfg = load_repo_config(
        repo_root=repo,
        env={},
        base_branch="main",
        agent_type=agent,
        cloud_container=cloud,
        session_timeout_minutes=minutes,
    )
    daemon_runner.configure_runtime(cfg)


# --- precedence and validation -----------------------------------------------------------------


def test_cli_beats_env_beats_toml_beats_default(tmp_path: Path) -> None:
    (tmp_path / ".orchestack.toml").write_text(
        "[agent]\nsession_timeout_minutes = 90\n", encoding="utf-8"
    )
    env = {"ORCHESTACK_SESSION_TIMEOUT": "60"}

    cfg = load_repo_config(repo_root=tmp_path, env=env, session_timeout_minutes="45")
    assert cfg.session_timeout_minutes == 45
    assert cfg.session_timeout_seconds == 2700
    assert cfg.source_of("session_timeout_minutes") == "CLI flag (--session-timeout)"

    cfg = load_repo_config(repo_root=tmp_path, env=env)
    assert cfg.session_timeout_minutes == 60
    assert cfg.source_of("session_timeout_minutes") == "env ORCHESTACK_SESSION_TIMEOUT"

    cfg = load_repo_config(repo_root=tmp_path, env={})
    assert cfg.session_timeout_minutes == 90
    assert cfg.source_of("session_timeout_minutes") == (
        ".orchestack.toml ([agent] session_timeout_minutes)"
    )

    (tmp_path / ".orchestack.toml").unlink()
    cfg = load_repo_config(repo_root=tmp_path, env={})
    assert cfg.session_timeout_minutes == 120
    assert cfg.session_timeout_seconds == 7200
    assert cfg.source_of("session_timeout_minutes") == "default"


def test_zero_means_no_limit(tmp_path: Path) -> None:
    cfg = load_repo_config(repo_root=tmp_path, env={}, session_timeout_minutes="0")
    assert cfg.session_timeout_minutes == 0
    assert cfg.session_timeout_seconds is None


@pytest.mark.parametrize(
    ("where", "value", "source_fragment"),
    [
        ("cli", "-5", "CLI flag --session-timeout"),
        ("cli", "1.5", "CLI flag --session-timeout"),
        ("env", "abc", "env ORCHESTACK_SESSION_TIMEOUT"),
        ("env", "-1", "env ORCHESTACK_SESSION_TIMEOUT"),
        ("toml", "-3", "[agent] session_timeout_minutes"),
        ("toml", "2.5", "[agent] session_timeout_minutes"),
        ("toml", '"soon"', "[agent] session_timeout_minutes"),
    ],
)
def test_invalid_values_are_rejected_naming_their_source(
    tmp_path: Path, where: str, value: str, source_fragment: str
) -> None:
    kwargs: dict[str, Any] = {"env": {}}
    if where == "cli":
        kwargs["session_timeout_minutes"] = value
    elif where == "env":
        kwargs["env"] = {"ORCHESTACK_SESSION_TIMEOUT": value}
    else:
        (tmp_path / ".orchestack.toml").write_text(
            f"[agent]\nsession_timeout_minutes = {value}\n", encoding="utf-8"
        )

    with pytest.raises(ValueError, match="Invalid session timeout") as excinfo:
        load_repo_config(repo_root=tmp_path, **kwargs)

    assert source_fragment in str(excinfo.value)
    if where == "toml":
        assert ".orchestack.toml" in str(excinfo.value)


# --- banner and status -------------------------------------------------------------------------


def test_status_shows_the_limit_and_its_source(tmp_path: Path) -> None:
    runner = CliRunner()

    result = runner.invoke(cli.app, ["status", "--repo", str(tmp_path), "--session-timeout", "45"])
    assert result.exit_code == 0, result.output
    assert "Session timeout : 45 min (from CLI flag (--session-timeout))" in result.output

    result = runner.invoke(cli.app, ["status", "--repo", str(tmp_path), "--session-timeout", "0"])
    assert "Session timeout : no limit (from CLI flag (--session-timeout))" in result.output

    bad = runner.invoke(cli.app, ["status", "--repo", str(tmp_path), "--session-timeout", "-2"])
    assert bad.exit_code != 0

    status = cli.collect_repo_status(repo_root=tmp_path)
    assert status["session_timeout_minutes"] == 120
    assert status["setting_sources"]["session_timeout_minutes"] == "default"


def test_banner_shows_the_limit_and_its_source(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo, _ = _make_repo(tmp_path)

    class _Stop(Exception):
        pass

    def stop(*_a: Any, **_kw: Any) -> Any:
        raise _Stop

    monkeypatch.setattr(daemon_runner, "get_gh_bin", lambda: "gh")
    monkeypatch.setattr(daemon_runner, "get_agent_bin", lambda _n: FAKE_CLAUDE)
    monkeypatch.setattr(daemon_runner, "initialize_baseline_permissions", lambda: None)
    monkeypatch.setattr(daemon_runner, "get_open_prs", lambda *_a, **_kw: [])
    monkeypatch.setattr(daemon_runner, "reconcile_startup_branch", stop)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "daemon_runner.py",
            "--repo",
            str(repo),
            "--agent",
            "claude",
            "--base-branch",
            "main",
            "--session-timeout",
            "45",
            "--once",
        ],
    )

    with caplog.at_level(logging.INFO), pytest.raises(_Stop):
        daemon_runner.main()

    assert "Session timeout   : 45 min (from CLI flag (--session-timeout))" in caplog.text
    assert daemon_runner.active_session_timeout_seconds() == 2700


# --- the limit reaches every turn --------------------------------------------------------------


_KINDS: dict[str, dict[str, Any]] = {
    "initial": {"resume": False},
    "resume": {"resume": True},
    "ci_heal": {"custom_prompt": "Fix the failing CI job.", "session_kind": "ci_heal"},
    "review": {"custom_prompt": "Address the review comment.", "session_kind": "review"},
}


@pytest.mark.parametrize("kind", list(_KINDS))
@pytest.mark.parametrize("backend_name", ["claude", "codex"])
def test_limit_reaches_run_turn_on_every_kind_of_turn(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    backend_name: str,
    kind: str,
) -> None:
    repo, prompt = _make_repo(tmp_path)
    _configure(daemon_runner, repo, agent=backend_name, minutes="90")
    fake_bin = FAKE_CLAUDE if backend_name == "claude" else FAKE_CODEX
    backend: Any = (
        ClaudeCodeAgent(claude_bin=fake_bin, projects_dir=tmp_path / "projects")
        if backend_name == "claude"
        else CodexAgent(codex_bin=fake_bin, sessions_dir=tmp_path / "codex", repo_root=repo)
    )
    seen: list[Any] = []
    real_run = subprocess.run

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        if cmd and str(cmd[0]) == fake_bin:
            if "--help" in cmd:
                # The CLI flag probe, not a turn.
                return subprocess.CompletedProcess(cmd, 0, "", "")
            seen.append(kwargs.get("timeout"))
            raise _StopTurn
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(_StopTurn):
        daemon_runner.execute_prompt_session(
            fake_bin, prompt, agent_backend=backend, **_KINDS[kind]
        )

    assert seen == [90 * 60]


def test_zero_passes_no_limit_to_run_turn(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, prompt = _make_repo(tmp_path)
    _configure(daemon_runner, repo, agent="claude", minutes="0")
    backend = ClaudeCodeAgent(claude_bin=FAKE_CLAUDE, projects_dir=tmp_path / "projects")
    seen: list[Any] = []
    real_run = subprocess.run

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        if cmd and str(cmd[0]) == FAKE_CLAUDE:
            seen.append(kwargs.get("timeout", "missing"))
            raise _StopTurn
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(_StopTurn):
        daemon_runner.execute_prompt_session(FAKE_CLAUDE, prompt, agent_backend=backend)

    assert seen == [None]


class _HangingProc:
    """A `subprocess.Popen` stand-in for an agy process that never exits by itself."""

    instances: ClassVar[list[_HangingProc]] = []

    def __init__(self, cmd: list[str], *_a: Any, **_kw: Any) -> None:
        self.cmd = cmd
        self.pid = 4242
        self.stdout = io.StringIO("working...\n")
        self.returncode: int | None = None
        self.terminated = False
        _HangingProc.instances.append(self)

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def kill(self) -> None:
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int | None:
        return self.returncode


class _FastClock:
    """`time` stand-in: every `time()` call moves ten minutes on; `sleep()` returns at once."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def time(self) -> float:
        self.now += 600.0
        return self.now

    def sleep(self, _seconds: float) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(real_time, name)


def _patch_agy_process(daemon_runner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    real_popen = subprocess.Popen

    def popen(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        if cmd and str(cmd[0]) == FAKE_AGY:
            return _HangingProc(cmd, *args, **kwargs)
        return real_popen(cmd, *args, **kwargs)

    _HangingProc.instances = []
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(daemon_runner, "time", _FastClock())
    monkeypatch.setattr(daemon_runner, "get_latest_conversation_id", lambda **_kw: "agy-conv-1")
    monkeypatch.setattr(daemon_runner, "get_session_transcript_status", lambda *_a, **_kw: None)


def test_run_session_process_enforces_the_configured_limit_for_agy(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, _ = _make_repo(tmp_path)
    _configure(daemon_runner, repo, agent="agy", minutes="90")
    _patch_agy_process(daemon_runner, monkeypatch)

    code, output = daemon_runner.run_session_process(
        [FAKE_AGY, "-p", "go"], tmp_path / "s.log", "0001-example.md", "0001"
    )

    assert code == 124
    assert "working..." in output
    assert _HangingProc.instances[0].terminated
    assert daemon_runner._LAST_TURN_TIMEOUT is not None
    elapsed, limit = daemon_runner._LAST_TURN_TIMEOUT
    assert limit == 90 * 60
    assert elapsed >= limit


def test_run_session_process_stops_a_real_process(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, _ = _make_repo(tmp_path)
    _configure(daemon_runner, repo, agent="agy")
    monkeypatch.setattr(daemon_runner, "get_latest_conversation_id", lambda **_kw: None)
    monkeypatch.setattr(daemon_runner, "get_session_transcript_status", lambda *_a, **_kw: None)
    started = real_time.monotonic()

    code, _ = daemon_runner.run_session_process(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        tmp_path / "s.log",
        "0001-example.md",
        "0001",
        timeout_seconds=1,
    )

    assert code == 124
    assert real_time.monotonic() - started < 30


@pytest.mark.parametrize("kind", list(_KINDS))
def test_agy_turns_stop_at_the_limit_and_record_the_conversation(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    repo, prompt = _make_repo(tmp_path)
    _configure(daemon_runner, repo, agent="agy", minutes="90")
    _patch_agy_process(daemon_runner, monkeypatch)
    monkeypatch.setattr(
        daemon_runner, "_agy_recover_repo_conversation_id", lambda *_a, **_kw: "agy-conv-1"
    )

    ok = daemon_runner.execute_prompt_session(FAKE_AGY, prompt, **_KINDS[kind])

    assert ok is False
    assert daemon_runner.last_session_timed_out() is True
    assert daemon_runner._LAST_TURN_TIMEOUT is not None
    assert daemon_runner._LAST_TURN_TIMEOUT[1] == 90 * 60
    assert get_timed_out_session(daemon_runner.SESSION_STATE_FILE, prompt.stem) == (
        "agy-conv-1",
        "agy",
    )


# --- a session that hits the limit is kept, recorded and resumed --------------------------------


def _partial_stream(session_id: str) -> bytes:
    events = [
        {"type": "system", "subtype": "init", "session_id": session_id, "model": "claude-opus-5-5"},
        {
            "type": "assistant",
            "session_id": session_id,
            "message": {
                "id": "msg_1",
                "model": "claude-opus-5-5",
                "usage": {
                    "input_tokens": 4,
                    "cache_creation_input_tokens": 2000,
                    "cache_read_input_tokens": 9000,
                    "output_tokens": 700,
                },
                "content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "make check"}}
                ],
            },
        },
    ]
    return ("\n".join(json.dumps(e) for e in events) + "\n").encode("utf-8")


def _final_stream(session_id: str) -> str:
    events = [
        {"type": "system", "subtype": "init", "session_id": session_id, "model": "claude-opus-5-5"},
        {
            "type": "result",
            "subtype": "success",
            "session_id": session_id,
            "is_error": False,
            "result": "Done.",
            "total_cost_usd": 0.42,
            "num_turns": 3,
            "usage": {"input_tokens": 2, "output_tokens": 50},
        },
    ]
    return "\n".join(json.dumps(e) for e in events) + "\n"


class _FakeClaudeCli:
    """`subprocess.run` stand-in for `claude -p`: the first turn hits the time limit."""

    def __init__(self, repo: Path, *, resume_fails: bool = False) -> None:
        self.repo = repo
        self.resume_fails = resume_fails
        self.calls: list[tuple[list[str], Any]] = []
        self.real_run = subprocess.run

    def __call__(self, cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        if not cmd or str(cmd[0]) != FAKE_CLAUDE:
            return self.real_run(cmd, *args, **kwargs)
        self.calls.append((list(cmd), kwargs.get("timeout")))
        if len(self.calls) == 1:
            (self.repo / "src").mkdir(exist_ok=True)
            (self.repo / "src" / "work.py").write_text("print('half done')\n", encoding="utf-8")
            raise subprocess.TimeoutExpired(
                cmd, kwargs.get("timeout") or 0, output=_partial_stream(SESSION_ID)
            )
        if "--resume" in cmd and self.resume_fails:
            return subprocess.CompletedProcess(
                cmd, 1, "", f"No conversation found with session ID: {SESSION_ID}"
            )
        new_id = SESSION_ID if "--resume" in cmd else "fresh-session-2"
        impl = self.repo / "prompts" / "implemented" / "0001-example.md"
        queued = self.repo / "prompts" / "queued" / "0001-example.md"
        if queued.exists():
            queued.rename(impl)
        (self.repo / "docs" / "learnings" / "0001-example-learnings.md").write_text(
            "## Summary\nok\n", encoding="utf-8"
        )
        return subprocess.CompletedProcess(cmd, 0, _final_stream(new_id), "")


def test_timed_out_session_is_kept_recorded_and_resumed_in_cloud_once_mode(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo, prompt = _make_repo(tmp_path, git=True)
    _configure(daemon_runner, repo, agent="claude", cloud=True, minutes="45")
    fake = _FakeClaudeCli(repo)
    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr(daemon_runner, "send_notification", lambda *_a, **_kw: None)
    backend = ClaudeCodeAgent(claude_bin=FAKE_CLAUDE, projects_dir=tmp_path / "projects")

    # Pass 1: the session hits the 45-minute limit.
    with caplog.at_level(logging.INFO):
        ok = daemon_runner.execute_prompt_session(FAKE_CLAUDE, prompt, agent_backend=backend)
    assert ok is False
    assert daemon_runner.last_session_timed_out() is True
    with pytest.raises(SystemExit) as excinfo:
        daemon_runner.exit_if_session_timed_out()
    assert excinfo.value.code == 1
    assert fake.calls[0][1] == 45 * 60

    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    timeout_error = next(e for e in errors if "session time limit of 45m" in e)
    assert SESSION_ID in timeout_error
    assert "--session-timeout" in timeout_error
    assert "session_timeout_minutes" in timeout_error

    # The branch and the working tree are kept.
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "orchestack/0001-example"
    assert (repo / "src" / "work.py").read_text(encoding="utf-8") == "print('half done')\n"
    assert "src/" in _git(repo, "status", "--porcelain")

    # The timed-out session and its partial telemetry are recorded.
    state_file = daemon_runner.SESSION_STATE_FILE
    assert get_timed_out_session(state_file, prompt.stem) == (SESSION_ID, "claude")
    entry = load_daemon_session_state(state_file).sessions_by_prompt[prompt.stem]
    conv = next(c for c in entry.conversations if c.conversation_id == SESSION_ID)
    assert conv.ended_reason == "timed_out"
    assert conv.backend == "claude"
    assert conv.billed_usage.total_tokens == 4 + 2000 + 9000 + 700
    assert conv.billed_usage.cost_usd > 0

    record = daemon_runner._record_phase_telemetry_metrics(
        prompt,
        branch_name="orchestack/0001-example",
        pr_number=None,
        status="session_timed_out",
    )
    assert record["backend"] == "claude"
    assert int(record["total_tokens"]) > 0

    # Pass 2: a fresh cloud `--once` process resumes the recorded session.
    monkeypatch.setattr(daemon_runner, "_LAST_BACKEND_SESSION_ID", None)
    monkeypatch.setattr(daemon_runner, "get_branch_pr_status", lambda *_a, **_kw: None)
    branch, candidate, feedback = daemon_runner.reconcile_startup_branch("gh")
    assert branch == "orchestack/0001-example"
    assert candidate == prompt
    assert feedback is not None and "session time limit" in feedback
    monkeypatch.setattr(daemon_runner, "check_definition_of_done", lambda *_a, **_kw: (True, ""))

    daemon_runner.reset_session_timeout_flag()
    ok = daemon_runner.execute_prompt_session(
        FAKE_CLAUDE, prompt, custom_prompt=feedback, agent_backend=backend
    )

    assert ok is True
    resumed_cmd, resumed_timeout = fake.calls[1]
    assert resumed_cmd[resumed_cmd.index("--resume") + 1] == SESSION_ID
    assert resumed_timeout == 45 * 60
    assert get_timed_out_session(state_file, prompt.stem) is None


def test_a_failed_resume_starts_a_fresh_session_and_says_so(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo, prompt = _make_repo(tmp_path)
    _configure(daemon_runner, repo, agent="claude", cloud=True, minutes="45")
    fake = _FakeClaudeCli(repo, resume_fails=True)
    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr(daemon_runner, "check_definition_of_done", lambda *_a, **_kw: (True, ""))
    backend = ClaudeCodeAgent(claude_bin=FAKE_CLAUDE, projects_dir=tmp_path / "projects")

    assert daemon_runner.execute_prompt_session(FAKE_CLAUDE, prompt, agent_backend=backend) is False
    monkeypatch.setattr(daemon_runner, "_LAST_BACKEND_SESSION_ID", None)

    with caplog.at_level(logging.WARNING):
        ok = daemon_runner.execute_prompt_session(
            FAKE_CLAUDE, prompt, resume=True, agent_backend=backend
        )

    assert ok is True
    assert "--resume" in fake.calls[1][0]
    assert "--resume" not in fake.calls[2][0]
    assert any("Starting a fresh session" in r.getMessage() for r in caplog.records)
    assert get_timed_out_session(daemon_runner.SESSION_STATE_FILE, prompt.stem) is None


@pytest.mark.parametrize("backend_cls", [ClaudeCodeAgent, CodexAgent])
def test_backend_turn_reports_a_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend_cls: type[Any]
) -> None:
    fake_bin = FAKE_CLAUDE if backend_cls is ClaudeCodeAgent else FAKE_CODEX
    backend: Any = (
        ClaudeCodeAgent(claude_bin=fake_bin, projects_dir=tmp_path / "projects")
        if backend_cls is ClaudeCodeAgent
        else CodexAgent(codex_bin=fake_bin, sessions_dir=tmp_path / "codex", repo_root=tmp_path)
    )

    def fake_run(cmd: list[str], *_a: Any, **kwargs: Any) -> Any:
        if "--help" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout") or 0, output=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = backend.run_turn("go", tmp_path, timeout=60, cli_log_path=tmp_path / "turn.log")

    assert result.timed_out is True
    assert result.exit_code == 124
