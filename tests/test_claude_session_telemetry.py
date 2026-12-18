# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Claude usage counted once per message, sessions recorded per backend, v1 relabel (`D20`)."""

from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from orchestack.agents.base import AgentSessionResult
from orchestack.agents.claude_code import project_slug_for_repo
from orchestack.config import load_repo_config
from orchestack.daemon_state import (
    build_phase_metrics_record,
    ensure_repo_migrated,
    load_daemon_session_state,
)
from orchestack.telemetry.reporter import (
    collect_multi_agent_telemetry,
    extract_claude_session_telemetry,
    parse_claude_log_sessions,
    parse_claude_session_file,
)

SESSION_ID = "0b6c5c1e-1111-4222-8333-944455556666"
MODEL = "claude-opus-5-5"
USAGE_1 = {
    "input_tokens": 2,
    "cache_creation_input_tokens": 1000,
    "cache_read_input_tokens": 5000,
    "output_tokens": 300,
}
USAGE_2 = {
    "input_tokens": 1,
    "cache_creation_input_tokens": 500,
    "cache_read_input_tokens": 6000,
    "output_tokens": 100,
}
RESULT_USAGE = {
    "input_tokens": 3,
    "cache_creation_input_tokens": 1500,
    "cache_read_input_tokens": 11000,
    "output_tokens": 400,
}
RESULT_COST = 1.2645
RESULT_TURNS = 22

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
)


def _assistant(msg_id: str, usage: dict[str, int], block: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "assistant",
        "sessionId": SESSION_ID,
        "timestamp": "2026-12-01T10:00:00Z",
        "message": {"id": msg_id, "model": MODEL, "usage": dict(usage), "content": [block]},
    }


def _transcript_events() -> list[dict[str, Any]]:
    """A projects transcript: one line per content block, each repeating the usage."""
    return [
        {"type": "user", "sessionId": SESSION_ID, "message": {"content": "Implement 0001"}},
        _assistant("msg_1", USAGE_1, {"type": "thinking", "thinking": "..."}),
        _assistant("msg_1", USAGE_1, {"type": "text", "text": "Reading files."}),
        _assistant("msg_1", USAGE_1, {"type": "tool_use", "name": "Read", "input": {}}),
        {"type": "user", "sessionId": SESSION_ID, "message": {"content": [{"text": "ok"}]}},
        _assistant("msg_2", USAGE_2, {"type": "text", "text": "Done."}),
        {
            "type": "assistant",
            "sessionId": SESSION_ID,
            "message": {
                "id": "msg_3",
                "model": "<synthetic>",
                "usage": {"input_tokens": 0, "output_tokens": 0},
                "content": [{"type": "text", "text": "No response requested."}],
            },
        },
    ]


def _stream_log_events() -> list[dict[str, Any]]:
    """`claude -p --output-format stream-json`: the same messages, then a `result`."""
    events: list[dict[str, Any]] = [
        {"type": "system", "subtype": "init", "session_id": SESSION_ID, "model": MODEL},
    ]
    for ev in _transcript_events()[:6]:
        clone = json.loads(json.dumps(ev))
        clone.pop("sessionId", None)
        clone["session_id"] = SESSION_ID
        events.append(clone)
    events.append(
        {
            "type": "result",
            "subtype": "success",
            "session_id": SESSION_ID,
            "total_cost_usd": RESULT_COST,
            "num_turns": RESULT_TURNS,
            "duration_ms": 252930,
            "usage": dict(RESULT_USAGE),
            "permission_denials": [],
        }
    )
    return events


def _write_jsonl(path: Path, events: list[dict[str, Any]], *, prefix: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(json.dumps(e) for e in events) + "\n"
    path.write_text(prefix + body, encoding="utf-8")
    return path


def _total(usage: dict[str, int]) -> int:
    return sum(usage.values())


# --- reporter ----------------------------------------------------------------------------------


def test_one_message_id_on_three_lines_is_counted_once(tmp_path: Path) -> None:
    transcript = _write_jsonl(tmp_path / f"{SESSION_ID}.jsonl", _transcript_events())

    tel = parse_claude_session_file(transcript)

    assert tel is not None
    assert tel.input_tokens == USAGE_1["input_tokens"] + USAGE_2["input_tokens"]
    assert tel.cache_write_tokens == 1500
    assert tel.cache_read_tokens == 11000
    assert tel.output_tokens == 400
    assert tel.total_tokens == _total(USAGE_1) + _total(USAGE_2)
    # Steps are unique assistant messages (msg_1, msg_2 and the synthetic msg_3), not lines.
    assert tel.total_steps == 3
    assert tel.model == MODEL
    assert tel.has_result_event is False


def test_stream_json_result_event_is_the_authority(tmp_path: Path) -> None:
    log = _write_jsonl(
        tmp_path / "logs" / "session-0001-example.log",
        _stream_log_events(),
        prefix="\n=== Session Invocation [initial] conv=new started=2026-12-01T10:00:00Z ===\n",
    )

    sessions = parse_claude_log_sessions(log)

    assert len(sessions) == 1
    tel = sessions[0]
    assert tel.session_id == SESSION_ID
    assert tel.has_result_event is True
    assert tel.estimated_cost_usd == pytest.approx(RESULT_COST)
    assert tel.total_steps == RESULT_TURNS
    assert tel.num_turns == RESULT_TURNS
    assert tel.total_tokens == _total(RESULT_USAGE)
    assert tel.duration_seconds == pytest.approx(252.9)


def test_session_in_log_and_transcript_is_counted_once(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "prompts" / "queued").mkdir(parents=True)
    (repo / "prompts" / "queued" / "0001-example.md").write_text("# 0001\n", encoding="utf-8")
    projects = tmp_path / "projects"
    _write_jsonl(
        projects / project_slug_for_repo(repo) / f"{SESSION_ID}.jsonl", _transcript_events()
    )
    _write_jsonl(repo / "logs" / "session-0001-example.log", _stream_log_events())
    empty = tmp_path / "empty"
    empty.mkdir()

    sessions, _ = collect_multi_agent_telemetry(
        repo_root=repo,
        agy_cli_brain_dir=empty,
        agy_ide_brain_dir=empty,
        agy_summaries_dbs=(),
        claude_projects_dir=projects,
        codex_sessions_dir=empty,
        daemon_logs_dirs=(repo / "logs",),
    )

    matching = [s for s in sessions if s.session_id == SESSION_ID]
    assert len(matching) == 1
    assert matching[0].estimated_cost_usd == pytest.approx(RESULT_COST)
    assert matching[0].total_tokens == _total(RESULT_USAGE)


def test_extract_prefers_the_log_then_falls_back_to_the_transcript(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    projects = tmp_path / "projects"
    _write_jsonl(
        projects / project_slug_for_repo(repo) / f"{SESSION_ID}.jsonl", _transcript_events()
    )
    log = _write_jsonl(repo / "logs" / "session-0001-example.log", _stream_log_events())

    from_log = extract_claude_session_telemetry(
        SESSION_ID, cli_log_path=log, repo_root=repo, projects_dir=projects
    )
    assert from_log is not None and from_log.has_result_event
    assert from_log.estimated_cost_usd == pytest.approx(RESULT_COST)

    missing_log = repo / "logs" / "session-other.log"
    from_transcript = extract_claude_session_telemetry(
        SESSION_ID, cli_log_path=missing_log, repo_root=repo, projects_dir=projects
    )
    assert from_transcript is not None and not from_transcript.has_result_event
    assert from_transcript.total_tokens == _total(USAGE_1) + _total(USAGE_2)
    assert from_transcript.model == MODEL


# --- daemon session recording -------------------------------------------------------------------


@pytest.fixture
def daemon_runner(monkeypatch: pytest.MonkeyPatch) -> Any:
    for key in list(os.environ):
        if key.startswith("ORCHESTACK_"):
            monkeypatch.delenv(key, raising=False)
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    module: Any = importlib.import_module("daemon_runner")
    for attr in _SNAPSHOT_ATTRS:
        monkeypatch.setattr(module, attr, getattr(module, attr))
    return module


class _FakeClaude:
    """A `claude` backend whose turn writes the session's events where the real CLI would."""

    name = "claude"
    model = None

    def __init__(self, projects_dir: Path, *, write_log: bool) -> None:
        self.projects_dir = projects_dir
        self.write_log = write_log
        self.timeouts: list[int | None] = []

    def get_latest_session_id(self, *_a: Any, **_kw: Any) -> str | None:
        return None

    def run_turn(
        self,
        prompt: str,
        repo_root: Path,
        session_id: str | None = None,
        timeout: int | None = None,
        cli_log_path: Path | None = None,
        **_kw: Any,
    ) -> AgentSessionResult:
        self.timeouts.append(timeout)
        _write_jsonl(
            self.projects_dir / project_slug_for_repo(repo_root) / f"{SESSION_ID}.jsonl",
            _transcript_events(),
        )
        if self.write_log and cli_log_path is not None:
            with cli_log_path.open("a", encoding="utf-8") as f:
                f.write("\n".join(json.dumps(e) for e in _stream_log_events()) + "\n")
        prompt_name = "0001-example.md"
        impl = repo_root / "prompts" / "implemented" / prompt_name
        impl.parent.mkdir(parents=True, exist_ok=True)
        queued = repo_root / "prompts" / "queued" / prompt_name
        if queued.exists():
            queued.rename(impl)
        learnings = repo_root / "docs" / "learnings" / "0001-example-learnings.md"
        learnings.parent.mkdir(parents=True, exist_ok=True)
        learnings.write_text("## Summary\nok\n", encoding="utf-8")
        return AgentSessionResult(
            session_id=SESSION_ID,
            exit_code=0,
            completed_normally=True,
            error_message=None,
            last_response="Done.",
            elapsed_seconds=12.0,
        )

    def detect_permission_denials(self, **_kw: Any) -> list[Any]:
        return []

    def whitelist_denial(self, *_a: Any, **_kw: Any) -> bool:
        return False


@pytest.mark.parametrize("write_log", [True, False], ids=["stream-log", "transcript-only"])
def test_claude_session_is_recorded_with_its_backend_model_and_usage(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, write_log: bool
) -> None:
    repo = tmp_path / "repo"
    prompt = repo / "prompts" / "queued" / "0001-example.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("# 0001 — Example\n", encoding="utf-8")
    cfg = load_repo_config(repo_root=repo, env={}, base_branch="main", agent_type="claude")
    daemon_runner.configure_runtime(cfg)
    monkeypatch.setattr(daemon_runner, "check_definition_of_done", lambda *_a, **_kw: (True, ""))
    backend = _FakeClaude(tmp_path / "projects", write_log=write_log)
    log_file = daemon_runner.LOGS_DIR / "session-0001-example.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)

    ok = daemon_runner._execute_backend_prompt_session(
        backend=backend,
        prompt_path=prompt,
        log_file=log_file,
        title="0001",
        kickoff_prompt="Implement 0001",
        continuation_prompt="Continue",
    )
    assert ok is True

    state = load_daemon_session_state(daemon_runner.SESSION_STATE_FILE)
    entry = state.sessions_by_prompt["0001-example"]
    assert entry.latest_conversation_id == SESSION_ID
    conv = next(c for c in entry.conversations if c.conversation_id == SESSION_ID)
    assert conv.backend == "claude"
    assert conv.model == MODEL
    assert conv.billed_usage.total_tokens > 0
    if write_log:
        assert conv.billed_usage.cost_usd == pytest.approx(RESULT_COST)
        assert conv.steps == RESULT_TURNS
    else:
        assert conv.billed_usage.total_tokens == _total(USAGE_1) + _total(USAGE_2)

    record = daemon_runner._record_phase_telemetry_metrics(
        prompt, branch_name="orchestack/0001-example", pr_number=3, status="success"
    )
    lines = daemon_runner.DAEMON_METRICS_FILE.read_text(encoding="utf-8").splitlines()
    persisted = json.loads(lines[-1])
    for rec in (record, persisted):
        assert rec["backend"] == "claude"
        assert rec["model"] == MODEL
        assert int(rec["total_tokens"]) > 0
    dumped = json.dumps(persisted) + json.dumps(entry.to_dict())
    assert '"agy"' not in dumped
    assert "gemini" not in dumped


def test_phase_record_without_conversations_uses_the_active_backend(tmp_path: Path) -> None:
    state = load_daemon_session_state(tmp_path / "missing.json")

    record = build_phase_metrics_record(
        state, "0001-example", prompt_name="0001-example.md", active_backend="claude"
    )

    assert record["backend"] == "claude"
    assert record["model"] == "unknown"
    assert "gemini" not in json.dumps(record)


# --- migration ---------------------------------------------------------------------------------


@pytest.mark.parametrize("with_metrics", [False, True], ids=["v1-only", "v1-with-metrics"])
def test_v1_claude_only_conversation_migrates_as_claude(tmp_path: Path, with_metrics: bool) -> None:
    repo = tmp_path / "repo"
    daemon_dir = repo / ".daemon"
    daemon_dir.mkdir(parents=True)
    state_file = daemon_dir / "session_state.json"
    state_file.write_text(
        json.dumps(
            {
                "sessions_by_prompt": {
                    "0000-bootstrap": {
                        "latest_conversation_id": "legacy-conv-1",
                        "prompt_name": "0000-bootstrap.md",
                        "updated_at": "2026-11-01T00:00:00Z",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    metrics_file = repo / "logs" / "daemon_metrics.jsonl"
    if with_metrics:
        _write_jsonl(
            metrics_file,
            [
                {
                    "prompt_slug": "0000-bootstrap",
                    "session_id": "legacy-conv-0",
                    "model": f"{MODEL}, <synthetic>, gemini",
                    "input_tokens": 10,
                    "output_tokens": 20,
                    "estimated_cost_usd": 0.5,
                }
            ],
        )
    stats = repo / "docs" / "IMPLEMENTATION_STATS.md"

    ensure_repo_migrated(
        repo, session_state_file=state_file, stats_file=stats, metrics_file=metrics_file
    )

    migrated = load_daemon_session_state(state_file)
    convs = migrated.sessions_by_prompt["0000-bootstrap"].conversations
    if with_metrics:
        metric_conv = next(c for c in convs if c.conversation_id == "legacy-conv-0")
        assert metric_conv.backend == "claude"
        assert metric_conv.model == MODEL
        # Recorded numbers are kept as they were.
        assert metric_conv.billed_usage.input_tokens == 10
        assert metric_conv.billed_usage.output_tokens == 20
        assert metric_conv.billed_usage.cost_usd == pytest.approx(0.5)
    for conv in convs:
        assert "<synthetic>" not in conv.model
        assert conv.model != "gemini" or conv.backend != "claude"
