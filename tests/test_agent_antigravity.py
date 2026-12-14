# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Unit tests for the AgentBackend protocol and AntigravityAgent implementation."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from orchestack.agents import (
    AgentBackend,
    AgentSessionResult,
    AntigravityAgent,
    HeartbeatInfo,
    HeartbeatSnapshot,
    PermissionDenial,
    _normalize_db_timestamp,
    add_allowed_rules,
    check_recent_soft_denial_in_cli_log,
    check_recent_transcript_denial,
    extract_command_prefix,
    extract_denied_permission,
    extract_last_agent_response,
    extract_latest_agent_summary,
    extract_session_transcript_metrics,
    get_latest_conversation_id,
    get_session_transcript_status,
    initialize_baseline_permissions,
    is_transient_session_error,
    load_repo_session_state,
    parse_denial_from_step,
    parse_iso_timestamp,
    recover_all_repo_sessions,
    recover_repo_conversation_id,
    whitelist_command_in_settings,
    whitelist_url_in_settings,
)

WINDOWS_POSIX_PATHS_XFAIL = pytest.mark.xfail(
    sys.platform == "win32",
    reason=(
        "Windows: agy/codex/telemetry path matching still assumes POSIX paths "
        "(see README, Platform Support)"
    ),
    strict=True,
)


def _write_transcript(
    brain_dir: Path,
    conv_id: str,
    steps: list[dict[str, object]],
    *,
    filename: str = "transcript.jsonl",
    mtime: float | None = None,
) -> Path:
    logs_dir = brain_dir / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    transcript_file = logs_dir / filename
    lines = [json.dumps(step) for step in steps]
    transcript_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(transcript_file, (mtime, mtime))
        os.utime(brain_dir / conv_id, (mtime, mtime))
    return transcript_file


def test_antigravity_agent_satisfies_protocol() -> None:
    """AntigravityAgent satisfies the runtime-checkable AgentBackend protocol."""
    agent = AntigravityAgent()
    assert isinstance(agent, AgentBackend)
    assert agent.name == "antigravity"
    assert HeartbeatInfo is HeartbeatSnapshot


def test_check_available(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """check_available locates agy via shutil.which or extra paths."""
    agent = AntigravityAgent(agy_bin="agy", extra_bin_paths=[])
    monkeypatch.setattr(
        "shutil.which",
        lambda name: "/usr/local/bin/agy" if name == "agy" else None,
    )
    ok, path_or_reason = agent.check_available()
    assert ok is True
    assert path_or_reason == "/usr/local/bin/agy"

    monkeypatch.setattr("shutil.which", lambda _name: None)
    fake_bin = tmp_path / "agy"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    agent_with_path = AntigravityAgent(agy_bin="agy", extra_bin_paths=[tmp_path])
    ok2, path2 = agent_with_path.check_available()
    assert ok2 is True
    assert path2 == str(fake_bin)

    agent_missing = AntigravityAgent(
        agy_bin="nonexistent-agy",
        extra_bin_paths=[tmp_path],
    )
    ok3, reason3 = agent_missing.check_available()
    assert ok3 is False
    assert "not found" in reason3


def test_build_command_b6_compliance() -> None:
    """build_command uses `agy chat -m agent [-r <id>] <prompt>` without `--project` (B6)."""
    with patch(
        "orchestack.agents.antigravity.find_binary",
        return_value="/opt/bin/agy",
    ):
        agent = AntigravityAgent(agy_bin="/opt/bin/agy", model="", effort="")
        cmd_new = agent.build_command("Implement feature X")
        assert cmd_new == ["/opt/bin/agy", "chat", "-m", "agent", "Implement feature X"]
        assert "--project" not in cmd_new

        agent_configured = AntigravityAgent(
            agy_bin="/opt/bin/agy",
            model="gemini-3.8-flash-high",
            effort="high",
        )
        cmd_resume = agent_configured.build_command(
            "Continue feature X",
            session_id="conv-abc-123",
        )
        assert cmd_resume == [
            "/opt/bin/agy",
            "chat",
            "-m",
            "agent",
            "-r",
            "conv-abc-123",
            "--model",
            "gemini-3.8-flash-high",
            "--effort",
            "high",
            "Continue feature X",
        ]
        assert "--project" not in cmd_resume


def test_normalize_db_timestamp_all_units() -> None:
    """_normalize_db_timestamp normalizes s, ms, us, ns, and ISO-8601 strings (B1)."""
    target_sec = 1711800000.0
    assert _normalize_db_timestamp(None) is None
    assert _normalize_db_timestamp(-5) is None
    assert _normalize_db_timestamp(0) is None
    assert _normalize_db_timestamp("not-a-timestamp") is None

    # Seconds
    assert _normalize_db_timestamp(target_sec) == pytest.approx(target_sec)
    assert _normalize_db_timestamp(str(target_sec)) == pytest.approx(target_sec)
    # Milliseconds (> 1e11)
    assert _normalize_db_timestamp(int(target_sec * 1_000)) == pytest.approx(target_sec)
    # Microseconds (> 1e13)
    assert _normalize_db_timestamp(int(target_sec * 1_000_000)) == pytest.approx(target_sec)
    # Nanoseconds (> 1e16)
    assert _normalize_db_timestamp(int(target_sec * 1_000_000_000)) == pytest.approx(target_sec)
    # ISO-8601
    iso_val = _normalize_db_timestamp("2026-03-30T12:00:00Z")
    assert iso_val is not None
    assert iso_val == pytest.approx(parse_iso_timestamp("2026-03-30T12:00:00+00:00"))


def test_get_latest_session_id_prefers_newer_brain_dir_and_filters_stale(
    tmp_path: Path,
) -> None:
    """get_latest_session_id filters by since_timestamp and prefers newer brain/ over DB (B1)."""
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()
    db_file = tmp_path / "conversation_summaries.db"

    with sqlite3.connect(db_file) as con:
        con.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT, last_modified_time INTEGER)"
        )
        # Stale DB entry at t=1000s (in microseconds)
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?)",
            ("conv-stale-db", 1000 * 1_000_000),
        )

    _write_transcript(
        brain_dir,
        "conv-stale-db",
        [{"step_index": 1, "type": "USER_INPUT", "created_at": "1970-01-01T00:16:40Z"}],
        mtime=1000.0,
    )
    _write_transcript(
        brain_dir,
        "conv-fresh-brain",
        [{"step_index": 2, "type": "PLANNER_RESPONSE", "content": "Working..."}],
        mtime=2000.0,
    )

    agent = AntigravityAgent(
        brain_dir=brain_dir,
        summaries_db=db_file,
    )

    # Without since_timestamp, brain_dir is newer than db_conv_brain_mtime
    assert agent.get_latest_session_id(tmp_path) == "conv-fresh-brain"
    assert (
        get_latest_conversation_id(brain_dir=brain_dir, summaries_db=db_file) == "conv-fresh-brain"
    )

    # With since_timestamp=1500.0, conv-stale-db is filtered out
    assert agent.get_latest_session_id(tmp_path, since_timestamp=1500.0) == "conv-fresh-brain"

    # With since_timestamp=2500.0, both are older than since_timestamp - 2.0 -> returns None
    assert agent.get_latest_session_id(tmp_path, since_timestamp=2500.0) is None


def test_get_session_status_and_heartbeat_since_timestamp(tmp_path: Path) -> None:
    """get_session_status and get_heartbeat respect since_timestamp and parse steps (B1)."""
    brain_dir = tmp_path / "brain"
    t_base = 1711800000.0
    iso_old = "2024-03-30T11:50:00Z"  # 1711799400.0
    iso_new = "2024-03-30T12:00:10Z"  # 1711800010.0

    _write_transcript(
        brain_dir,
        "conv-1",
        [
            {"step_index": 1, "type": "USER_INPUT", "created_at": iso_old},
            {
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "created_at": iso_new,
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"CommandLine": "pytest -q", "toolSummary": "Run pytest"},
                    }
                ],
            },
        ],
        mtime=t_base + 15.0,
    )

    agent = AntigravityAgent(brain_dir=brain_dir)
    active, summary = agent.get_session_status("conv-1", since_timestamp=t_base)
    assert active is True
    assert summary == "Step 4: Tool run_command: Run pytest"

    hb = agent.get_heartbeat("conv-1", since_timestamp=t_base)
    assert hb.active is True
    assert hb.summary == "Step 4: Tool run_command: Run pytest"
    assert hb.latest_activity == "Step 4: Tool run_command: Run pytest"

    # If since_timestamp is after the latest step's created_at + 2s tolerance, inactive
    assert agent.get_session_status("conv-1", since_timestamp=t_base + 100.0) == (False, None)
    hb_stale = agent.get_heartbeat("conv-1", since_timestamp=t_base + 100.0)
    assert hb_stale.active is False


def test_get_session_transcript_status_step_variants(tmp_path: Path) -> None:
    """get_session_transcript_status formats command, file, and planner steps."""
    brain_dir = tmp_path / "brain"

    # Command without toolSummary
    _write_transcript(
        brain_dir,
        "conv-cmd",
        [
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "git status --short"}}
                ],
            }
        ],
    )
    assert get_session_transcript_status("conv-cmd", brain_dir=brain_dir) == (
        2,
        "Tool run_command: `git status --short`",
    )

    # File tool call
    _write_transcript(
        brain_dir,
        "conv-file",
        [
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "read_file", "args": {"TargetFile": "/repo/src/main.py"}}],
            }
        ],
    )
    assert get_session_transcript_status("conv-file", brain_dir=brain_dir) == (
        3,
        "Tool read_file: main.py",
    )

    # Planner response with text
    _write_transcript(
        brain_dir,
        "conv-plan",
        [{"step_index": 5, "type": "PLANNER_RESPONSE", "content": "Implemented the protocol."}],
    )
    assert get_session_transcript_status("conv-plan", brain_dir=brain_dir) == (
        5,
        "Gemini: Implemented the protocol.",
    )


def test_extract_command_prefix_multiline_and_env() -> None:
    """extract_command_prefix handles single-line, multiline python -c, comments, and env (B2)."""
    assert extract_command_prefix("") == ""
    assert extract_command_prefix("git status --short") == "git"
    assert extract_command_prefix("ls") == "ls"

    multiline_py = (
        "# comment line\n"
        'PYTHONPATH=src UV_NO_SYNC=1 python3 -c "\n'
        "import sys\n"
        "print(sys.version)\n"
        '"'
    )
    assert extract_command_prefix(multiline_py) == "python3"


def test_parse_denial_from_step_and_turn_scoped_detection(tmp_path: Path) -> None:
    """Turn-scoped permission denial detection handles CLI log offset and transcripts (B2)."""
    brain_dir = tmp_path / "brain"
    cli_log = tmp_path / "cli.log"
    settings_file = tmp_path / "settings.json"

    # 1. Write initial CLI log lines before the turn starts
    cli_log.write_text(
        "2026-03-30T10:00:00Z INFO old log line\n"
        '2026-03-30T10:00:01Z WARN soft-denying tool confirmation "OldTool"\n',
        encoding="utf-8",
    )
    offset_before_turn = cli_log.stat().st_size

    # No new soft denial after offset_before_turn
    assert (
        check_recent_soft_denial_in_cli_log(since_offset=offset_before_turn, cli_log_file=cli_log)
        is None
    )

    # Append a new soft denial during the turn
    with cli_log.open("a", encoding="utf-8") as f:
        f.write('2026-03-30T12:00:05Z WARN soft-denying tool confirmation "ReadUrlContent"\n')

    assert (
        check_recent_soft_denial_in_cli_log(since_offset=offset_before_turn, cli_log_file=cli_log)
        == "ReadUrlContent"
    )

    # Test log truncation recovery (since_offset > current file_size reads from start)
    cli_log.write_text(
        '2026-03-30T12:01:00Z WARN soft-denying tool confirmation "run_command"\n',
        encoding="utf-8",
    )
    assert (
        check_recent_soft_denial_in_cli_log(since_offset=999_999, cli_log_file=cli_log)
        == "run_command"
    )

    # 2. Test multiline denied command block in transcript step
    multiline_err = (
        "permission check failed for unsandboxed\n"
        "user denied permission to run command:\n"
        "python3 -c \"\nimport urllib.request\nprint('hi')\n\"\n"
        "Do not attempt to circumvent"
    )
    step_data = {
        "step_index": 7,
        "type": "GENERIC",
        "created_at": "2026-03-30T12:00:10Z",
        "error": multiline_err,
    }
    parsed = parse_denial_from_step(step_data)
    assert parsed == ("unsandboxed", "python3 -c \"\nimport urllib.request\nprint('hi')\n\"")

    turn_ts = parse_iso_timestamp("2026-03-30T12:00:00Z")
    assert turn_ts is not None
    _write_transcript(brain_dir, "conv-denial", [step_data], mtime=turn_ts + 10.0)

    assert check_recent_transcript_denial(
        since_timestamp=turn_ts,
        conv_id="conv-denial",
        brain_dir=brain_dir,
    ) == ("unsandboxed", "python3 -c \"\nimport urllib.request\nprint('hi')\n\"")

    # Stale transcript denial before turn_ts is ignored
    assert (
        check_recent_transcript_denial(
            since_timestamp=turn_ts + 60.0,
            conv_id="conv-denial",
            brain_dir=brain_dir,
        )
        is None
    )

    # 3. Test AntigravityAgent.detect_permission_denials
    agent = AntigravityAgent(
        brain_dir=brain_dir,
        cli_log_file=cli_log,
        settings_file=settings_file,
    )
    denials = agent.detect_permission_denials(
        session_id="conv-denial",
        cli_log_path=cli_log,
        cli_log_offset=999_999,
        turn_start_time=turn_ts,
    )
    assert len(denials) == 1
    assert denials[0].tool_name == "unsandboxed"
    assert denials[0].resource == "python3 -c \"\nimport urllib.request\nprint('hi')\n\""
    assert denials[0].command_prefix == "python3"


def test_extract_denied_permission_url_normalization(tmp_path: Path) -> None:
    """extract_denied_permission normalizes ReadUrlContent tool calls to read_url."""
    brain_dir = tmp_path / "brain"
    cli_log = tmp_path / "cli.log"
    turn_ts = parse_iso_timestamp("2026-03-30T12:00:00Z")
    assert turn_ts is not None

    _write_transcript(
        brain_dir,
        "conv-url",
        [
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-03-30T12:00:05Z",
                "tool_calls": [
                    {
                        "name": "ReadUrlContent",
                        "args": {"Url": "https://docs.python.org/3/library/typing.html"},
                    }
                ],
            }
        ],
        mtime=turn_ts + 5.0,
    )

    perm_kind, target = extract_denied_permission(
        "jetski: no output produced",
        perm_hint="ReadUrlContent",
        conv_id="conv-url",
        since_timestamp=turn_ts,
        brain_dir=brain_dir,
        cli_log_file=cli_log,
    )
    assert perm_kind == "read_url"
    assert target == "https://docs.python.org/3/library/typing.html"


def test_whitelist_helpers_and_agent_whitelist_denial(tmp_path: Path) -> None:
    """whitelist_command_in_settings, whitelist_url_in_settings, and agent.whitelist_denial."""
    settings_file = tmp_path / "settings.json"
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    initialize_baseline_permissions(
        settings_file=settings_file,
        repo_root=repo_root,
        safe_baseline_allow=["command(git)", "command(git *)"],
        default_deny=["command(sudo)"],
    )
    data = json.loads(settings_file.read_text(encoding="utf-8"))
    assert data["toolPermission"] == "proceed-in-sandbox"
    assert "command(git *)" in data["permissions"]["allow"]
    assert "command(sudo)" in data["permissions"]["deny"]

    # Command prefix whitelisting
    cmd_rules = whitelist_command_in_settings(
        "pytest tests/test_foo.py -k bar",
        prefix_only=True,
        settings_file=settings_file,
    )
    assert cmd_rules == ["command(pytest)", "command(pytest *)"]

    # URL domain whitelisting
    url_rule = whitelist_url_in_settings(
        "https://docs.python.org/3/library/asyncio.html",
        domain_wide=True,
        settings_file=settings_file,
    )
    assert url_rule == "read_url(docs.python.org/*)"

    # Agent.whitelist_denial
    agent = AntigravityAgent(settings_file=settings_file)
    denial = PermissionDenial(
        tool_name="unsandboxed",
        resource="uv run pytest",
        command_prefix="uv",
    )
    assert agent.whitelist_denial(denial, repo_root=repo_root) is True

    updated = json.loads(settings_file.read_text(encoding="utf-8"))
    allow_list = updated["permissions"]["allow"]
    assert "command(pytest *)" in allow_list
    assert "read_url(docs.python.org/*)" in allow_list
    assert "unsandboxed(uv run pytest)" in allow_list

    add_allowed_rules("write_file(/tmp/test)", settings_file=settings_file)
    updated2 = json.loads(settings_file.read_text(encoding="utf-8"))
    assert "write_file(/tmp/test)" in updated2["permissions"]["allow"]


def test_extract_last_response_and_metrics(tmp_path: Path) -> None:
    """extract_last_response and extract_session_transcript_metrics parse transcripts."""
    brain_dir = tmp_path / "brain"
    _write_transcript(
        brain_dir,
        "conv-metrics",
        [
            {
                "step_index": 1,
                "source": "USER",
                "type": "USER_INPUT",
                "content": "Please implement feature Y.",
                "usage": {"input_tokens": 100, "output_tokens": 0},
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "Feature Y is implemented and verified.",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "make check"}}],
                "usage": {"input_tokens": 200, "output_tokens": 50},
            },
        ],
    )

    agent = AntigravityAgent(brain_dir=brain_dir)
    assert agent.extract_last_response("conv-metrics") == "Feature Y is implemented and verified."
    assert (
        extract_last_agent_response("conv-metrics", brain_dir=brain_dir)
        == "Feature Y is implemented and verified."
    )
    assert (
        extract_latest_agent_summary("conv-metrics", brain_dir=brain_dir)
        == "Feature Y is implemented and verified."
    )

    metrics = extract_session_transcript_metrics("conv-metrics", brain_dir=brain_dir)
    assert metrics["total_steps"] == 2
    assert metrics["output_tokens_estimate"] == 50
    assert metrics["tool_calls_breakdown"] == {"run_command": 1}


def test_is_transient_session_error() -> None:
    """is_transient_session_error detects AGY_ERROR payloads and transient patterns."""
    err_payload = (
        'AGY_ERROR: {"error_code": 503, "status": "UNAVAILABLE", '
        '"short_error": "Service overloaded"}'
    )
    ok, reason = is_transient_session_error(err_payload, 1)
    assert ok is True
    assert reason == "Service overloaded"

    ok2, reason2 = is_transient_session_error("Error: connection reset by peer", 1)
    assert ok2 is True
    assert reason2 == "Connection reset"

    ok3, reason3 = is_transient_session_error("Normal completion", 0)
    assert ok3 is False
    assert reason3 == ""


def test_run_turn_success_and_timeout(tmp_path: Path) -> None:
    """AntigravityAgent.run_turn returns AgentSessionResult for normal and timeout runs."""
    brain_dir = tmp_path / "brain"
    cli_log = tmp_path / "cli.log"
    settings_file = tmp_path / "settings.json"

    agent = AntigravityAgent(
        agy_bin="agy",
        brain_dir=brain_dir,
        cli_log_file=cli_log,
        settings_file=settings_file,
    )

    mock_completed = subprocess.CompletedProcess(
        args=["agy", "chat", "-m", "agent", "Hello"],
        returncode=0,
        stdout="Done!\n",
        stderr="",
    )
    with (
        patch("subprocess.run", return_value=mock_completed),
        patch.object(agent, "get_latest_session_id", return_value="conv-run-1"),
    ):
        result = agent.run_turn("Hello", repo_root=tmp_path, cli_log_path=cli_log)

    assert isinstance(result, AgentSessionResult)
    assert result.exit_code == 0
    assert result.completed_normally is True
    assert result.error_message is None
    assert result.last_response == "Done!"
    assert result.session_id == "conv-run-1"

    # Timeout case
    timeout_exc = subprocess.TimeoutExpired(
        cmd=["agy", "chat", "-m", "agent", "Hang"],
        timeout=5,
        output="Partial output\n",
    )
    with (
        patch("subprocess.run", side_effect=timeout_exc),
        patch.object(agent, "get_latest_session_id", return_value="conv-timeout"),
    ):
        timeout_res = agent.run_turn("Hang", repo_root=tmp_path, timeout=5)

    assert timeout_res.exit_code == 124
    assert timeout_res.completed_normally is False
    assert timeout_res.error_message is not None
    assert "timed out" in timeout_res.error_message
    assert "Partial output" in timeout_res.last_response


def test_read_file_denial_extraction_and_security_gate_whitelisting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib
    import sys
    from typing import Any

    from orchestack.agents.antigravity import build_read_file_allow_rules

    dir_rules = build_read_file_allow_rules(
        "/private/tmp/old-checkout/pyproject.toml",
        directory_scope=True,
    )
    assert "read_file(/private/tmp/old-checkout)" in dir_rules
    assert "read_file(/private/tmp/old-checkout/)" in dir_rules
    assert "read_file(/tmp/old-checkout)" in dir_rules
    assert "read_file(/tmp/old-checkout/)" in dir_rules

    file_rules = build_read_file_allow_rules(
        "/private/tmp/old-checkout/pyproject.toml",
        directory_scope=False,
    )
    assert "read_file(/private/tmp/old-checkout/pyproject.toml)" in file_rules
    assert "read_file(/tmp/old-checkout/pyproject.toml)" in file_rules

    brain_dir = tmp_path / "brain"
    conv_logs = brain_dir / "conv-read-1" / ".system_generated" / "logs"
    conv_logs.mkdir(parents=True)
    (conv_logs / "transcript_full.jsonl").write_text(
        json.dumps(
            {
                "created_at": "2026-12-02T08:05:00Z",
                "tool_calls": [
                    {
                        "name": "read_file",
                        "args": {"Path": "/private/tmp/old-checkout/pyproject.toml"},
                    }
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    jetski_out = (
        'jetski: no output produced — a tool required the "read_file" permission '
        "that headless mode cannot prompt for, so it was auto-denied."
    )
    perm_kind, target = extract_denied_permission(
        jetski_out,
        conv_id="conv-read-1",
        brain_dir=brain_dir,
        cli_log_file=tmp_path / "cli.log",
    )
    assert perm_kind == "read_file"
    assert target == "/private/tmp/old-checkout/pyproject.toml"

    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    daemon_mod: Any = importlib.import_module("daemon_runner")

    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(daemon_mod, "SETTINGS_FILE", settings_file)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "1")

    action, detail = daemon_mod.prompt_user_permission_action(
        ("read_file", "/private/tmp/old-checkout/pyproject.toml")
    )
    assert action == "allow"
    assert detail == "read_file(/private/tmp/old-checkout)"

    saved = json.loads(settings_file.read_text(encoding="utf-8"))
    allow_list = saved["permissions"]["allow"]
    assert "read_file(/private/tmp/old-checkout)" in allow_list
    assert "read_file(/tmp/old-checkout)" in allow_list
    assert not any(r.startswith("command(") for r in allow_list)


def test_sqlite_polling_closes_fds_and_ensure_open_file_limit(tmp_path: Path) -> None:
    import contextlib
    import gc
    import importlib
    import os
    import sys
    from typing import Any

    db_file = tmp_path / "conversation_summaries.db"
    with contextlib.closing(sqlite3.connect(db_file)) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT, last_modified_time INTEGER)"
        )
        con.execute("INSERT INTO conversation_summaries VALUES ('conv-wal-1', 1760000000)")
        con.commit()

    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()

    # Disable automatic cyclic GC so unclosed sqlite3 connections cannot be masked by GC sweeps
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        fd_dir = Path("/dev/fd")
        before_fds = len(os.listdir(fd_dir)) if fd_dir.is_dir() else 0
        for _ in range(300):
            cid = get_latest_conversation_id(brain_dir=brain_dir, summaries_db=db_file)
            assert cid == "conv-wal-1"
        after_fds = len(os.listdir(fd_dir)) if fd_dir.is_dir() else 0
    finally:
        if gc_was_enabled:
            gc.enable()

    if Path("/dev/fd").is_dir():
        assert after_fds - before_fds <= 2

    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    daemon_mod: Any = importlib.import_module("daemon_runner")

    if sys.platform == "win32":
        # No `resource` module (RLIMIT_NOFILE) on Windows; the daemon skips the limit there.
        daemon_mod._ensure_open_file_limit(10240)
        return

    import resource

    with (
        patch.object(resource, "getrlimit", return_value=(256, 65536)),
        patch.object(resource, "setrlimit") as mock_setrlimit,
    ):
        daemon_mod._ensure_open_file_limit(10240)
        mock_setrlimit.assert_called_once_with(resource.RLIMIT_NOFILE, (10240, 65536))


@WINDOWS_POSIX_PATHS_XFAIL
def test_multi_repo_conversation_isolation_and_recovery(tmp_path: Path) -> None:
    """Concurrent repos sharing brain/ and conversation_summaries.db never leak status or IDs."""
    import contextlib

    code_dir = tmp_path / "Code"
    legacy_repo = code_dir / "LegacyApp" / "app"
    sim_repo = code_dir / "vmo2-sim-swap-app"
    verify_repo = code_dir / "vmo2-verify-app"
    for r in (legacy_repo, sim_repo, verify_repo):
        (r / "prompts" / "queued").mkdir(parents=True)
        (r / "prompts" / "implemented").mkdir(parents=True)

    (legacy_repo / "prompts" / "implemented" / "0015-canonical-rest-api-auth.md").write_text(
        "# 0015\n", encoding="utf-8"
    )
    (sim_repo / "prompts" / "implemented" / "0003-android-core.md").write_text(
        "# 0003\n", encoding="utf-8"
    )
    (sim_repo / "prompts" / "queued" / "0004-android-compose-ui.md").write_text(
        "# 0004\n", encoding="utf-8"
    )
    (verify_repo / "prompts" / "queued" / "0000-bootstrap-plan-and-prompts.md").write_text(
        "# 0000\n", encoding="utf-8"
    )

    brain_dir = tmp_path / "brain"
    db_file = tmp_path / "conversation_summaries.db"
    with contextlib.closing(sqlite3.connect(db_file)) as con:
        con.execute(
            "CREATE TABLE conversation_summaries ("
            "conversation_id TEXT, "
            "last_modified_time TEXT, "
            "workspace_uris TEXT, "
            "parent_conversation_id TEXT, "
            "nesting_depth INTEGER, "
            "killed INTEGER, "
            "preview TEXT, "
            "title TEXT"
            ")"
        )
        # Verify repo (older)
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "conv-verify-0000",
                "2026-12-02T16:54:29Z",
                json.dumps([verify_repo.resolve().as_uri()]),
                "",
                0,
                0,
                "Definition of Done verification failed for 0000-bootstrap-plan-and-prompts.md.",
                "",
            ),
        )
        # Sim-swap 0003 (older) and 0004 (active at t=3000)
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "conv-sim-0003",
                "2026-12-04T00:39:00Z",
                json.dumps([sim_repo.resolve().as_uri()]),
                "",
                0,
                0,
                "Implement prompts/queued/0003-android-core.md.",
                "",
            ),
        )
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "conv-sim-0004",
                "2026-12-04T00:41:00Z",
                json.dumps([sim_repo.resolve().as_uri()]),
                "",
                0,
                0,
                "Implement prompts/queued/0004-android-compose-ui.md.",
                "",
            ),
        )
        # Subagent inside sim-swap 0004 (newer timestamp, must be ignored as top-level session)
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "conv-sim-subagent",
                "2026-12-04T00:42:30Z",
                json.dumps([sim_repo.resolve().as_uri()]),
                "conv-sim-0004",
                1,
                0,
                "Subagent research task",
                "",
            ),
        )
        # LegacyApp 0015 (NEWEST globally at 00:43:02Z - the exact leak scenario!)
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "conv-legacy-0015",
                "2026-12-04T00:43:02Z",
                json.dumps([legacy_repo.resolve().as_uri()]),
                "",
                0,
                0,
                "Implement prompts/queued/0015-canonical-rest-api-auth.md.",
                "",
            ),
        )
        con.commit()

    t_start = parse_iso_timestamp("2026-12-04T00:40:00Z")
    assert t_start is not None

    _write_transcript(
        brain_dir,
        "conv-verify-0000",
        [
            {
                "step_index": 0,
                "source": "USER",
                "type": "USER_INPUT",
                "content": "Implement prompts/queued/0000-bootstrap-plan-and-prompts.md",
            },
            {
                "step_index": 12,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "Posted Phase 0000 clarifying questions.",
            },
        ],
        mtime=t_start - 3600.0,
    )
    _write_transcript(
        brain_dir,
        "conv-sim-0004",
        [
            {
                "step_index": 0,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-12-04T00:41:00Z",
                "content": "Implement prompts/queued/0004-android-compose-ui.md",
            },
            {
                "step_index": 42,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-04T00:41:30Z",
                "content": "Building Compose eSIM journey screens.",
            },
        ],
        mtime=t_start + 90.0,
    )
    _write_transcript(
        brain_dir,
        "conv-legacy-0015",
        [
            {
                "step_index": 479,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-04T00:43:02Z",
                "content": "Implemented Prompt `0015` (0015-canonical-rest-api-auth).",
            }
        ],
        mtime=t_start + 182.0,
    )

    # 1. Repo-scoped lookup for vmo2-sim-swap-app ignores newer conv-legacy-0015 AND subagent
    assert (
        get_latest_conversation_id(
            since_timestamp=t_start,
            brain_dir=brain_dir,
            summaries_db=db_file,
            repo_root=sim_repo,
        )
        == "conv-sim-0004"
    )

    # 2. Transcript status and summary for vmo2-sim-swap-app never leak Step 479 from LegacyApp
    status = get_session_transcript_status(
        None,
        since_timestamp=t_start,
        brain_dir=brain_dir,
        repo_root=sim_repo,
        summaries_db=db_file,
    )
    assert status == (42, "Gemini: Building Compose eSIM journey screens.")

    sim_summary = extract_latest_agent_summary(
        None,
        brain_dir=brain_dir,
        repo_root=sim_repo,
        summaries_db=db_file,
    )
    assert sim_summary == "Building Compose eSIM journey screens."

    sim_metrics = extract_session_transcript_metrics(
        None,
        brain_dir=brain_dir,
        repo_root=sim_repo,
        summaries_db=db_file,
    )
    assert sim_metrics["total_steps"] == 2

    # 3. State recovery populates per-repo session_state.json for all 3 instances
    sim_state_file = sim_repo / ".daemon" / "session_state.json"
    sim_recovered = recover_all_repo_sessions(
        sim_repo,
        session_state_file=sim_state_file,
        brain_dir=brain_dir,
        summaries_db=db_file,
    )
    assert sim_recovered == {
        "0004-android-compose-ui": "conv-sim-0004",
        "0003-android-core": "conv-sim-0003",
    }
    persisted = load_repo_session_state(sim_state_file)
    assert persisted["active_session_id"] == "conv-sim-0004"

    assert (
        recover_repo_conversation_id(
            verify_repo,
            prompt_name="0000-bootstrap-plan-and-prompts.md",
            session_state_file=verify_repo / ".daemon" / "session_state.json",
            brain_dir=brain_dir,
            summaries_db=db_file,
        )
        == "conv-verify-0000"
    )
    assert (
        recover_repo_conversation_id(
            legacy_repo,
            prompt_name="0015-canonical-rest-api-auth.md",
            session_state_file=legacy_repo / ".daemon" / "session_state.json",
            brain_dir=brain_dir,
            summaries_db=db_file,
        )
        == "conv-legacy-0015"
    )


@WINDOWS_POSIX_PATHS_XFAIL
def test_daemon_runner_pins_conv_id_settings_and_log_per_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """daemon_runner isolates --settings, --log-file, and -r <conv_id> across multi-turn runs."""
    import importlib
    import sys
    import time
    from typing import Any

    from orchestack.config import RepoConfig

    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    daemon_mod: Any = importlib.import_module("daemon_runner")

    code_dir = tmp_path / "Code"
    sim_repo = code_dir / "vmo2-sim-swap-app"
    other_repo = code_dir / "LegacyApp"
    (sim_repo / "prompts" / "queued").mkdir(parents=True)
    (sim_repo / "prompts" / "implemented").mkdir(parents=True)
    (sim_repo / "docs" / "learnings").mkdir(parents=True)
    other_repo.mkdir(parents=True)

    prompt_file = sim_repo / "prompts" / "queued" / "0004-android-ui.md"
    prompt_file.write_text("# 0004 Android UI\n", encoding="utf-8")

    global_settings = tmp_path / "global_settings.json"
    global_settings.write_text(
        json.dumps(
            {
                "permissions": {
                    "allow": [
                        f"write_file({other_repo})",
                        f"write_file({other_repo}/)",
                        f"read_file({other_repo}/secret.py)",
                        "read_file(/Users/dev/.gradle/wrapper/dists)",
                        "unsandboxed(./android/gradlew)",
                        "command(read_file(*))",
                    ],
                    "deny": ["command(sudo)"],
                },
                "trustedWorkspaces": [str(other_repo)],
            }
        ),
        encoding="utf-8",
    )

    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()
    summaries_db = tmp_path / "absent.db"

    saved_globals = {
        k: (list(getattr(daemon_mod, k)) if k == "SAFE_BASELINE_ALLOW" else getattr(daemon_mod, k))
        for k in (
            "REPO_ROOT",
            "QUEUED_DIR",
            "IMPLEMENTED_DIR",
            "LEARNINGS_DIR",
            "PR_DESC_PATH",
            "BRIEF_PATH",
            "PHASE_0000_QUESTIONS_FILE",
            "IMPLEMENTATION_STATS_PATH",
            "DAEMON_DIR",
            "LOCK_FILE",
            "REVIEW_STATE_FILE",
            "SESSION_STATE_FILE",
            "SETTINGS_FILE",
            "CLI_LOG_FILE",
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
        )
    }
    try:
        monkeypatch.setattr(daemon_mod, "_DEFAULT_SETTINGS_FILE", global_settings)
        monkeypatch.setattr(daemon_mod, "CLI_BRAIN_DIR", brain_dir)
        monkeypatch.setattr(daemon_mod, "CLI_SUMMARIES_DB", summaries_db)

        cfg = RepoConfig(repo_root=sim_repo, require_pr_description=False)
        daemon_mod.configure_runtime(cfg)
        daemon_mod.initialize_baseline_permissions()

        # Verify isolated .daemon/agy-settings.json
        assert cfg.agy_settings_file.is_file()
        iso_settings = json.loads(cfg.agy_settings_file.read_text(encoding="utf-8"))
        assert iso_settings["trustedWorkspaces"] == [str(sim_repo.resolve())]
        iso_allow = iso_settings["permissions"]["allow"]
        assert f"write_file({sim_repo.resolve()})" in iso_allow
        assert "unsandboxed(./android/gradlew)" in iso_allow
        assert "read_file(/Users/dev/.gradle/wrapper/dists)" in iso_allow
        assert f"write_file({other_repo})" not in iso_allow
        assert f"read_file({other_repo}/secret.py)" not in iso_allow
        assert "command(read_file(*))" not in iso_allow

        recorded_cmds: list[list[str]] = []

        def fake_run_process(
            cmd: list[str],
            log_file: Path,
            prompt_name: str,
            prompt_num: str,
            active_time_offset: float = 0.0,
        ) -> tuple[int, str]:
            recorded_cmds.append(list(cmd))
            now_ts = time.time()
            if len(recorded_cmds) == 1:
                # Turn 1: create sim-swap conversation AND a newer foreign repo conversation!
                _write_transcript(
                    brain_dir,
                    "conv-sim-turn1",
                    [
                        {
                            "step_index": 0,
                            "source": "USER",
                            "type": "USER_INPUT",
                            "content": (
                                f"[Repository: {sim_repo.resolve()}]\n"
                                "Implement prompts/queued/0004-android-ui.md"
                            ),
                        }
                    ],
                    mtime=now_ts + 1.0,
                )
                _write_transcript(
                    brain_dir,
                    "conv-foreign-newer",
                    [
                        {
                            "step_index": 479,
                            "source": "USER",
                            "type": "USER_INPUT",
                            "content": (
                                f"[Repository: {other_repo.resolve()}]\n"
                                "Implement prompts/queued/0015-auth.md"
                            ),
                        }
                    ],
                    mtime=now_ts + 5.0,
                )
                return (0, "Partial progress")

            # Turn 2: complete DoD
            (sim_repo / "prompts" / "implemented" / prompt_file.name).write_text(
                "# Done\n", encoding="utf-8"
            )
            (sim_repo / "docs" / "learnings" / f"{prompt_file.stem}-learnings.md").write_text(
                "# Learnings\n", encoding="utf-8"
            )
            return (0, "Completed")

        monkeypatch.setattr(daemon_mod, "check_definition_of_done", lambda *_a, **_kw: (True, ""))
        monkeypatch.setattr(daemon_mod, "run_session_process", fake_run_process)

        ok = daemon_mod.execute_prompt_session(agy_bin="agy", prompt_path=prompt_file)
        assert ok is True
        assert len(recorded_cmds) == 2

        # Turn 1 passes --settings, --log-file, and [Repository: ...] header
        cmd1 = recorded_cmds[0]
        assert cmd1[cmd1.index("--settings") + 1] == str(cfg.agy_settings_file)
        assert cmd1[cmd1.index("--log-file") + 1] == str(cfg.agy_cli_log_file)
        assert f"[Repository: {sim_repo.resolve()}]" in cmd1[cmd1.index("-p") + 1]

        # Turn 2 pins -r conv-sim-turn1 (NEVER -c and NEVER conv-foreign-newer!)
        cmd2 = recorded_cmds[1]
        assert "-c" not in cmd2
        assert "-r" in cmd2
        assert cmd2[cmd2.index("-r") + 1] == "conv-sim-turn1"

        state = load_repo_session_state(cfg.session_state_file)
        assert state["sessions_by_prompt"]["0004-android-ui"]["conversation_id"] == "conv-sim-turn1"
    finally:
        for key, val in saved_globals.items():
            setattr(daemon_mod, key, val)


def test_baseline_allow_grants_file_access_only_inside_the_repo(tmp_path: Path) -> None:
    """The agy baseline allowlist names no folder outside the target repo, and no `bth` command."""
    import re

    from orchestack.agents.antigravity import build_safe_baseline_allow

    repo = tmp_path / "target"
    repo.mkdir()
    roots = (str(repo), str(repo.resolve()))
    rules = build_safe_baseline_allow(repo)
    file_rules = [r for r in rules if re.match(r"(read|write|edit)_file\(", r)]
    assert file_rules
    for rule in file_rules:
        path = rule[rule.index("(") + 1 : -1]
        assert path.startswith(roots), rule
    assert not [r for r in rules if r.startswith("command(bth")]
