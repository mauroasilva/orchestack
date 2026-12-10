# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Unit tests for daemon state v1->v2 migration, per-conversation tracking, and routing."""

from __future__ import annotations

import datetime
import importlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from orchestack import DAEMON_STATE_SCHEMA_VERSION, ORCHESTACK_VERSION
from orchestack.agents.antigravity import extract_conversation_turn_metrics
from orchestack.config import RepoConfig
from orchestack.daemon_state import (
    HEAL_EFFORT,
    MAX_CONVERSATION_CONTEXT_TOKENS,
    MAX_CONVERSATION_STEPS,
    PROMPT_CACHE_TTL_SECONDS,
    BilledUsage,
    DaemonSessionState,
    decide_conversation_routing,
    ensure_repo_migrated,
    load_daemon_session_state,
    record_conversation_turn,
    render_full_ledger_stats,
    resolve_heal_effort,
    save_daemon_session_state,
)
from orchestack.git_hygiene import apply_pending_git_index_cleanup
from orchestack.telemetry.reporter import collect_multi_agent_telemetry


def _init_git_repo(repo_root: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@orchestack.dev"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Orchestack Test"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )


_DAEMON_GLOBAL_KEYS: tuple[str, ...] = (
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


def _snapshot_daemon_globals(daemon_mod: Any) -> dict[str, Any]:
    return {
        k: (list(getattr(daemon_mod, k)) if k == "SAFE_BASELINE_ALLOW" else getattr(daemon_mod, k))
        for k in _DAEMON_GLOBAL_KEYS
    }


def _restore_daemon_globals(daemon_mod: Any, saved: dict[str, Any]) -> None:
    for k, v in saved.items():
        setattr(daemon_mod, k, v)


def _load_daemon_runner() -> Any:
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    return importlib.import_module("daemon_runner")


def test_auto_migration_v1_to_v2_backfills_telemetry_schedules_index_cleanup_and_sanitizes_settings(
    tmp_path: Path,
) -> None:
    """v1 repo migrates atomically to v2 with .bak, telemetry backfill, exclude, and cleanup."""
    code_dir = tmp_path / "Code"
    repo = code_dir / "target-infra"
    foreign_repo = code_dir / "unrelated-repo"
    (repo / "prompts" / "implemented").mkdir(parents=True)
    (repo / "prompts" / "queued").mkdir(parents=True)
    (repo / "docs").mkdir(parents=True)
    (repo / ".daemon").mkdir(parents=True)
    (repo / "logs").mkdir(parents=True)
    foreign_repo.mkdir(parents=True)

    _init_git_repo(repo)

    # Create implemented prompt files
    (repo / "prompts" / "implemented" / "0001-vpc-foundation.md").write_text(
        "# 0001 VPC\n", encoding="utf-8"
    )
    (repo / "prompts" / "implemented" / "0002-iam-roles.md").write_text(
        "# 0002 IAM\n", encoding="utf-8"
    )

    # Simulate v1 repository pollution: .daemon/agy-cli.log and logs/pr_reviews.json committed!
    (repo / ".daemon" / "agy-cli.log").write_text("legacy cli log\n", encoding="utf-8")
    (repo / "logs" / "pr_reviews.json").write_text('{"1": ["c1"]}\n', encoding="utf-8")
    (repo / "README.md").write_text("# Target Infra\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md", ".daemon/agy-cli.log", "logs/pr_reviews.json"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "legacy v1 commit with polluted runtime files"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    # Legacy v1 .daemon/session_state.json (no schema_version, single conversation_id)
    v1_state = {
        "active_session_id": "conv-0002-init",
        "sessions_by_prompt": {
            "0001-vpc-foundation": {
                "conversation_id": "conv-0001-review",
                "prompt_name": "0001-vpc-foundation.md",
                "repo_root": str(repo),
                "updated_at": "2026-12-08T10:30:00Z",
            },
            "0002-iam-roles": {
                "conversation_id": "conv-0002-init",
                "prompt_name": "0002-iam-roles.md",
                "repo_root": str(repo),
                "updated_at": "2026-12-08T12:00:00Z",
            },
        },
    }
    raw_v1_json = json.dumps(v1_state, indent=2) + "\n"
    state_path = repo / ".daemon" / "session_state.json"
    state_path.write_text(raw_v1_json, encoding="utf-8")

    # Historical IMPLEMENTATION_STATS.md (including extra review delta on 0001 + phase 0000 row)
    (repo / "docs" / "IMPLEMENTATION_STATS.md").write_text(
        "# Phase Implementation Statistics\n\n"
        "| Phase | Model(s) | Impl. Time | Input (Uncached) | Cache Write | Cache Read | "
        "Output | Total Tokens | Est. Cost |\n"
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |\n"
        "| `0000-bootstrap` | `gemini-3.1-pro` | 2m 00s | 10,000 | 5,000 | 20,000 | "
        "2,000 | 37,000 | $0.06 |\n"
        "| `0001-vpc-foundation` | `gemini-3.1-pro` | 10m 00s | 50,000 | 10,000 | 200,000 | "
        "8,000 | 268,000 | $0.25 |\n"
        "| **Total** | **—** | **12m 00s** | **60,000** | **15,000** | **220,000** | "
        "**10,000** | **305,000** | **$0.31** |\n",
        encoding="utf-8",
    )

    # Historical logs/daemon_metrics.jsonl (initial turn for 0001 + turn for 0002)
    metrics_lines = [
        json.dumps(
            {
                "timestamp": "2026-12-08T10:00:00Z",
                "session_id": "conv-0001-init",
                "prompt_slug": "0001-vpc-foundation",
                "steps": 45,
                "input_tokens": 30000,
                "cache_write_tokens": 10000,
                "cache_read_tokens": 120000,
                "output_tokens": 5000,
                "session_duration_seconds": 420.0,
                "estimated_cost_usd": 0.15,
                "primary_model": "gemini-3.1-pro",
            }
        ),
        json.dumps(
            {
                "timestamp": "2026-12-08T12:00:00Z",
                "session_id": "conv-0002-init",
                "prompt_slug": "0002-iam-roles",
                "steps": 30,
                "input_tokens": 25000,
                "cache_write_tokens": 4000,
                "cache_read_tokens": 80000,
                "output_tokens": 3500,
                "session_duration_seconds": 240.0,
                "estimated_cost_usd": 0.11,
                "primary_model": "gemini-3.1-pro",
            }
        ),
    ]
    (repo / "logs" / "daemon_metrics.jsonl").write_text(
        "\n".join(metrics_lines) + "\n", encoding="utf-8"
    )

    # Tainted .daemon/agy-settings.json with foreign repo paths, UUIDs, pipes, and PR IDs
    settings_path = repo / ".daemon" / "agy-settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "trustedWorkspaces": [str(repo.resolve()), str(foreign_repo.resolve())],
                "permissions": {
                    "allow": [
                        f"write_file({repo.resolve()})",
                        f"write_file({foreign_repo.resolve()})",
                        "read_file(/Users/dev/.gemini/antigravity/brain/1d968f92-fd7d-4cae-b5a0-19019ff13c7c/out.txt)",
                        "command(gh pr view 42 --json body | jq .body)",
                        'command(python3 -c "import json; print(123)")',
                        "command(pytest)",
                    ],
                    "ask": ["command(*)"],
                    "deny": ["command(sudo)"],
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    summary = ensure_repo_migrated(repo)

    assert summary.migrated is True
    assert summary.old_schema_version == 1
    assert summary.new_schema_version == DAEMON_STATE_SCHEMA_VERSION
    assert summary.backup_path == repo / ".daemon" / "session_state.v1.bak.json"
    assert (
        summary.backup_path is not None
        and summary.backup_path.read_text(encoding="utf-8") == raw_v1_json
    )
    assert summary.git_exclude_updated is True
    assert summary.pending_git_index_cleanup is True
    assert ".daemon/agy-cli.log" in summary.tracked_runtime_paths
    assert "logs/pr_reviews.json" in summary.tracked_runtime_paths
    assert summary.pruned_settings_rules >= 4

    # Check .git/info/exclude updated without creating .gitignore
    exclude_text = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".daemon/" in exclude_text
    assert "logs/" in exclude_text
    assert not (repo / ".gitignore").exists()

    # Check migrated v2 state metadata & zero telemetry loss
    migrated = load_daemon_session_state(state_path)
    assert migrated.schema_version == 2
    assert migrated.orchestack_version == ORCHESTACK_VERSION
    assert migrated.migrated_from_schema_version == 1
    assert migrated.migrated_at is not None
    assert migrated.pending_git_index_cleanup is True

    # Phase 0000 backfilled solely from IMPLEMENTATION_STATS.md
    p0000 = migrated.sessions_by_prompt["0000-bootstrap"]
    assert p0000.total_billed_usage().total_tokens == 37_000
    assert p0000.total_billed_usage().cost_usd == pytest.approx(0.06)

    # Phase 0001 combines daemon_metrics.jsonl (conv-0001-init) + remainder on conv-0001-review
    p0001 = migrated.sessions_by_prompt["0001-vpc-foundation"]
    assert p0001.latest_conversation_id == "conv-0001-review"
    assert [c.conversation_id for c in p0001.conversations] == [
        "conv-0001-init",
        "conv-0001-review",
    ]
    u0001 = p0001.total_billed_usage()
    assert u0001.input_tokens == 50_000
    assert u0001.cache_write_tokens == 10_000
    assert u0001.cache_read_tokens == 200_000
    assert u0001.output_tokens == 8_000
    assert u0001.duration_seconds == pytest.approx(600.0)
    assert u0001.cost_usd == pytest.approx(0.25)

    # Phase 0002 backfilled from daemon_metrics.jsonl (not yet in IMPLEMENTATION_STATS.md!)
    p0002 = migrated.sessions_by_prompt["0002-iam-roles"]
    assert p0002.latest_conversation_id == "conv-0002-init"
    assert p0002.stats_synced_to_default_branch is False
    assert p0002.total_billed_usage().total_tokens == 112_500

    # Sanitized agy-settings.json keeps clean rules, rewrites one-offs to prefixes, drops foreign
    sanitized_settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert sanitized_settings["trustedWorkspaces"] == [str(repo.resolve())]
    allow = sanitized_settings["permissions"]["allow"]
    assert f"write_file({foreign_repo.resolve()})" not in allow
    assert not any("1d968f92-fd7d-4cae-b5a0-19019ff13c7c" in r for r in allow)
    assert "command(gh pr view *)" in allow
    assert "command(python3 *)" in allow
    assert "command(pytest)" in allow

    # Idempotency check: second call does not re-migrate or lose data
    summary_second = ensure_repo_migrated(repo)
    assert summary_second.migrated is False
    assert (
        load_daemon_session_state(state_path)
        .sessions_by_prompt["0001-vpc-foundation"]
        .total_billed_usage()
        .total_tokens
        == 268_000
    )

    # Apply pending Git index cleanup: untracks .daemon/* and logs/* while keeping local files!
    cleaned_ok = apply_pending_git_index_cleanup(repo, commit=False)
    assert cleaned_ok is True
    assert (repo / ".daemon" / "agy-cli.log").is_file()
    assert (repo / "logs" / "pr_reviews.json").is_file()
    tracked_after = subprocess.run(
        ["git", "ls-files", "--", ".daemon", "logs"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert tracked_after == ""


def test_extract_conversation_turn_metrics_uses_final_turn_window_not_cumulative_tokens(
    tmp_path: Path,
) -> None:
    """current_context_tokens reflects only the final turn's prompt window, never cumulative sum."""
    brain_dir = tmp_path / "brain"
    conv_id = "conv-window-test"
    logs_dir = brain_dir / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)

    # 3 planner steps in the same conversation:
    # Step 1 window: 20k + 5k + 0 = 25k
    # Step 2 window: 10k + 2k + 25k = 37k
    # Step 3 window: 8k + 0 + 39k = 47k  <-- final turn window MUST be 47,000 (not 109,000!)
    steps = [
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-09T10:00:00Z",
            "model": "gemini-3.1-pro",
            "input_tokens": 20_000,
            "cache_write_tokens": 5_000,
            "cache_read_tokens": 0,
            "output_tokens": 1_000,
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-09T10:01:00Z",
            "model": "gemini-3.1-pro",
            "input_tokens": 10_000,
            "cache_write_tokens": 2_000,
            "cache_read_tokens": 25_000,
            "output_tokens": 1_500,
        },
        {
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-09T10:02:00Z",
            "model": "gemini-3.1-pro",
            "input_tokens": 8_000,
            "cache_write_tokens": 0,
            "cache_read_tokens": 39_000,
            "output_tokens": 900,
        },
    ]
    (logs_dir / "transcript.jsonl").write_text(
        "\n".join(json.dumps(s) for s in steps) + "\n",
        encoding="utf-8",
    )

    metrics = extract_conversation_turn_metrics(
        conv_id,
        brain_dir=brain_dir,
        summaries_db=tmp_path / "missing.db",
    )
    assert metrics["steps"] == 3
    assert metrics["input_tokens"] == 38_000
    assert metrics["cache_write_tokens"] == 7_000
    assert metrics["cache_read_tokens"] == 64_000
    assert metrics["output_tokens"] == 3_400
    # Final turn window = 8,000 + 0 + 39,000 = 47,000 (NOT cumulative 109,000)
    assert metrics["current_context_tokens"] == 47_000


def test_per_conversation_routing_transitions_and_exact_multi_session_summation(
    tmp_path: Path,
) -> None:
    """Verify bloated/cold A -> fresh B -> warm-resumed B -> cold/bloated C & exact summation."""
    repo = tmp_path / "repo"
    (repo / "prompts" / "implemented").mkdir(parents=True)
    (repo / "prompts" / "implemented" / "0003-security-gates.md").write_text(
        "# 0003\n", encoding="utf-8"
    )
    state_file = repo / ".daemon" / "session_state.json"
    state = DaemonSessionState(repo_root=str(repo))

    t0 = datetime.datetime(2026, 12, 9, 12, 0, 0, tzinfo=datetime.UTC)

    # 1. Conversation A: initial implementation turn finishes (175 steps, 122k window)
    record_conversation_turn(
        state,
        prompt_slug="0003-security-gates",
        conversation_id="conv-A",
        kind="initial",
        total_steps_snapshot=175,
        current_context_tokens=122_000,
        usage_snapshot=BilledUsage(
            input_tokens=140_000,
            cache_write_tokens=30_000,
            cache_read_tokens=1_800_000,
            output_tokens=22_000,
            duration_seconds=310.0,
            cost_usd=0.95,
        ),
        repo_root=repo,
        started_at=t0 - datetime.timedelta(seconds=310),
        completed_at=t0,
        model="gemini-3.1-pro",
    )

    # At t + 60s (warm KV cache < 300s, 122k < 350k), A stays warm-resumable (never discarded!)
    r_warm_a = decide_conversation_routing(
        state,
        "0003-security-gates",
        now=t0 + datetime.timedelta(seconds=60),
    )
    assert r_warm_a.resume is True
    assert r_warm_a.conversation_id == "conv-A"
    assert r_warm_a.reason == "warm_lean"

    # Once KV cache cools (>= 300s) and ctx >= 120k (122k) -> start fresh B with Repair Pack!
    r1 = decide_conversation_routing(
        state,
        "0003-security-gates",
        now=t0 + datetime.timedelta(seconds=310),
    )
    assert r1.resume is False
    assert r1.conversation_id is None
    assert r1.reason == "cold_cache"

    # 2. Fresh Fix Session B (`ci_heal`, 18 steps, 41k context window) finishes at t0 + 345s
    t_b1 = t0 + datetime.timedelta(seconds=345)
    record_conversation_turn(
        state,
        prompt_slug="0003-security-gates",
        conversation_id="conv-B",
        kind="ci_heal",
        total_steps_snapshot=18,
        current_context_tokens=41_000,
        usage_snapshot=BilledUsage(
            input_tokens=24_000,
            cache_write_tokens=12_000,
            cache_read_tokens=110_000,
            output_tokens=3_200,
            duration_seconds=35.0,
            cost_usd=0.14,
        ),
        repo_root=repo,
        started_at=t0 + datetime.timedelta(seconds=310),
        completed_at=t_b1,
        model="gemini-3.1-pro",
        fix_summary="ci_heal: suppressed false-positive KICS rule in main.tf",
    )
    assert state.sessions_by_prompt["0003-security-gates"].latest_conversation_id == "conv-B"

    # 3. Second failure arrives 120s later (< 300s TTL, < 350k ctx) -> RESUME B!
    r2 = decide_conversation_routing(
        state,
        "0003-security-gates",
        now=t_b1 + datetime.timedelta(seconds=120),
    )
    assert r2.resume is True
    assert r2.conversation_id == "conv-B"
    assert r2.reason == "warm_lean"

    # B completes its resumed turn in place (now 34 cumulative steps in B, 128k window)
    t_b2 = t_b1 + datetime.timedelta(seconds=150)
    record_conversation_turn(
        state,
        prompt_slug="0003-security-gates",
        conversation_id="conv-B",
        kind="ci_heal",
        total_steps_snapshot=34,
        current_context_tokens=128_000,
        usage_snapshot=BilledUsage(
            input_tokens=36_000,
            cache_write_tokens=14_000,
            cache_read_tokens=290_000,
            output_tokens=5_500,
            duration_seconds=65.0,
            cost_usd=0.24,
        ),
        repo_root=repo,
        completed_at=t_b2,
        model="gemini-3.1-pro",
    )
    assert [
        c.conversation_id for c in state.sessions_by_prompt["0003-security-gates"].conversations
    ] == [
        "conv-A",
        "conv-B",
    ]

    # 4. Human review arrives 25 minutes later (1500s >= 300s TTL, 128k >= 120k) -> COLD CACHE!
    r3 = decide_conversation_routing(
        state,
        "0003-security-gates",
        now=t_b2 + datetime.timedelta(seconds=1500),
    )
    assert r3.resume is False
    assert r3.conversation_id is None
    assert r3.reason == "cold_cache"

    # Fresh Review Session C starts and promotes latest_conversation_id = conv-C
    t_c1 = t_b2 + datetime.timedelta(seconds=1545)
    record_conversation_turn(
        state,
        prompt_slug="0003-security-gates",
        conversation_id="conv-C",
        kind="review_feedback",
        total_steps_snapshot=14,
        current_context_tokens=35_000,
        usage_snapshot=BilledUsage(
            input_tokens=19_000,
            cache_write_tokens=8_000,
            cache_read_tokens=75_000,
            output_tokens=2_100,
            duration_seconds=45.0,
            cost_usd=0.11,
        ),
        repo_root=repo,
        started_at=t_b2 + datetime.timedelta(seconds=1500),
        completed_at=t_c1,
        model="gemini-3.1-pro",
    )
    save_daemon_session_state(state_file, state)

    # Once C is promoted, older A and B are NEVER resumed; if C later hits 350k context -> fresh D
    state.sessions_by_prompt["0003-security-gates"].conversations[
        -1
    ].current_context_tokens = MAX_CONVERSATION_CONTEXT_TOKENS
    r4 = decide_conversation_routing(
        state,
        "0003-security-gates",
        now=t_c1 + datetime.timedelta(seconds=30),
    )
    assert r4.resume is False
    assert r4.reason == "max_context_tokens"
    assert r4.conversation_id is None
    assert PROMPT_CACHE_TTL_SECONDS == 300
    assert MAX_CONVERSATION_STEPS == 160

    # Verify exact multi-conversation summation across A + B + C
    p_rec = state.sessions_by_prompt["0003-security-gates"]
    totals = p_rec.total_billed_usage()
    assert totals.input_tokens == 140_000 + 36_000 + 19_000
    assert totals.cache_write_tokens == 30_000 + 14_000 + 8_000
    assert totals.cache_read_tokens == 1_800_000 + 290_000 + 75_000
    assert totals.output_tokens == 22_000 + 5_500 + 2_100
    assert totals.duration_seconds == pytest.approx(310.0 + 65.0 + 45.0)
    assert totals.cost_usd == pytest.approx(0.95 + 0.24 + 0.11)
    assert p_rec.total_steps() == 175 + 34 + 14

    # Verify full-ledger markdown render and multi-agent telemetry collector match exact sum
    rendered_md = render_full_ledger_stats(repo, state)
    assert "`0003-security-gates`" in rendered_md
    assert "195,000" in rendered_md  # input_tokens
    assert f"{totals.total_tokens:,}" in rendered_md

    sessions, by_prompt = collect_multi_agent_telemetry(
        repo,
        agy_cli_brain_dir=tmp_path / "empty_cli_brain",
        agy_ide_brain_dir=tmp_path / "empty_ide_brain",
        agy_summaries_dbs=[tmp_path / "empty.db"],
        claude_projects_dir=tmp_path / "empty_claude",
        codex_sessions_dir=tmp_path / "empty_codex",
    )
    assert len(sessions) == 3
    assert len(by_prompt["0003"]) == 3
    assert sum(s.total_tokens for s in sessions) == totals.total_tokens
    assert sum(s.estimated_cost_usd for s in sessions) == pytest.approx(totals.cost_usd)


def test_execute_prompt_session_routes_cold_session_to_fresh_repair_pack_and_warm_session_to_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """execute_prompt_session omits -r with Repair Context Pack when cold, passes -r when warm."""
    daemon_mod = _load_daemon_runner()
    repo = tmp_path / "repo"
    (repo / "prompts" / "queued").mkdir(parents=True)
    (repo / "prompts" / "implemented").mkdir(parents=True)
    (repo / "docs" / "learnings").mkdir(parents=True)
    _init_git_repo(repo)

    prompt_file = repo / "prompts" / "implemented" / "0001-core.md"
    prompt_file.write_text("# 0001 Core\n", encoding="utf-8")
    (repo / "docs" / "learnings" / "0001-core-learnings.md").write_text(
        "# 0001 — Core — Learnings\n\n## Summary\n"
        "- **What shipped**: Core config loader.\n\n## Details\nMore.\n",
        encoding="utf-8",
    )
    (repo / "docs" / "PR_DESCRIPTION.md").write_text(
        "### Summary\nImplemented core config loader and schema validation for phase 0001.\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "feat: 0001"], cwd=repo, check=True, capture_output=True)

    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()
    summaries_db = tmp_path / "absent.db"
    cfg = RepoConfig(repo_root=repo, require_pr_description=False)

    saved_globals = _snapshot_daemon_globals(daemon_mod)
    try:
        monkeypatch.setattr(daemon_mod, "CLI_BRAIN_DIR", brain_dir)
        monkeypatch.setattr(daemon_mod, "CLI_SUMMARIES_DB", summaries_db)
        daemon_mod.configure_runtime(cfg)

        # Seed a COLD initial conversation (2 hours old) in .daemon/session_state.json
        two_hours_ago = (
            datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=2)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        init_state = load_daemon_session_state(cfg.session_state_file)
        record_conversation_turn(
            init_state,
            prompt_slug="0001-core",
            conversation_id="conv-cold-init",
            kind="initial",
            total_steps_snapshot=190,
            current_context_tokens=135_000,
            usage_snapshot=BilledUsage(input_tokens=100_000, cost_usd=0.80, duration_seconds=200.0),
            repo_root=repo,
            started_at=two_hours_ago,
            completed_at=two_hours_ago,
        )
        save_daemon_session_state(cfg.session_state_file, init_state)

        captured_cmds: list[list[str]] = []

        def fake_run_process_cold(
            cmd: list[str],
            log_file: Path,
            prompt_name: str,
            prompt_num: str = "",
            active_time_offset: float = 0.0,
        ) -> tuple[int, str]:
            captured_cmds.append(list(cmd))
            logs = brain_dir / "conv-lean-fix-1" / ".system_generated" / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            (logs / "transcript.jsonl").write_text(
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": datetime.datetime.now(datetime.UTC).isoformat(),
                        "model": "gemini-3.1-pro",
                        "input_tokens": 12_000,
                        "cache_write_tokens": 4_000,
                        "cache_read_tokens": 18_000,
                        "output_tokens": 1_200,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            return (0, "Applied review fix.\n")

        with (
            patch.object(daemon_mod, "run_session_process", side_effect=fake_run_process_cold),
            patch.object(daemon_mod, "check_definition_of_done", return_value=(True, "")),
        ):
            ok1 = daemon_mod.execute_prompt_session(
                "agy",
                prompt_file,
                effort="medium",
                resume=True,
                custom_prompt="Reviewer asked to tighten timeout validation.",
                session_kind="review",
            )
        assert ok1 is True
        cmd1 = captured_cmds[0]
        # Must NOT pass -r conv-cold-init or -c!
        assert "-r" not in cmd1
        assert "-c" not in cmd1
        prompt_sent_1 = cmd1[cmd1.index("-p") + 1]
        assert "[Orchestack Execution Contract:" in prompt_sent_1
        assert "Repair Context Pack" in prompt_sent_1
        assert "Core config loader" in prompt_sent_1
        assert "Reviewer asked to tighten timeout validation." in prompt_sent_1

        # Verify conv-lean-fix-1 is now promoted to latest_conversation_id and warm!
        mid_state = load_daemon_session_state(cfg.session_state_file)
        assert mid_state.sessions_by_prompt["0001-core"].latest_conversation_id == "conv-lean-fix-1"

        def fake_run_process_warm(
            cmd: list[str],
            log_file: Path,
            prompt_name: str,
            prompt_num: str = "",
            active_time_offset: float = 0.0,
        ) -> tuple[int, str]:
            captured_cmds.append(list(cmd))
            return (0, "Follow-up fix applied.\n")

        with (
            patch.object(daemon_mod, "run_session_process", side_effect=fake_run_process_warm),
            patch.object(daemon_mod, "check_definition_of_done", return_value=(True, "")),
        ):
            ok2 = daemon_mod.execute_prompt_session(
                "agy",
                prompt_file,
                effort="medium",
                resume=True,
                custom_prompt="One quick follow-up tweak.",
                session_kind="review",
            )
        assert ok2 is True
        cmd2 = captured_cmds[1]
        # Warm & lean (<240s, 1 step, 34k context) -> resumes -r conv-lean-fix-1!
        assert "-r" in cmd2
        assert cmd2[cmd2.index("-r") + 1] == "conv-lean-fix-1"
    finally:
        _restore_daemon_globals(daemon_mod, saved_globals)


def test_heal_effort_defaults_to_medium_on_attempt_1_and_escalates_to_high_on_attempt_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Attempt 1 uses medium effort; attempt 2+ escalates to high unless explicitly overridden."""
    assert HEAL_EFFORT == "medium"
    assert resolve_heal_effort(1) == "medium"
    assert resolve_heal_effort(2) == "high"
    assert resolve_heal_effort(3) == "high"
    assert resolve_heal_effort(1, "low") == "low"
    assert resolve_heal_effort(2, "low") == "high"

    daemon_mod = _load_daemon_runner()
    prompt_file = tmp_path / "0005-ci.md"
    prompt_file.write_text("# 0005\n", encoding="utf-8")

    efforts_seen: list[str | None] = []

    def fake_exec_session(**kwargs: Any) -> bool:
        efforts_seen.append(kwargs.get("effort"))
        return True

    def fake_run_cmd(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=" M src/app.py\n", stderr="")
        if cmd[:2] == ["git", "rev-list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    review_state_file = tmp_path / "review_state.json"
    monkeypatch.setattr(daemon_mod, "REVIEW_STATE_FILE", review_state_file)
    monkeypatch.setattr(daemon_mod, "PR_REVIEWS_FILE", tmp_path / "pr_reviews.json")

    with (
        patch.object(daemon_mod, "execute_prompt_session", side_effect=fake_exec_session),
        patch.object(daemon_mod, "run_cmd", side_effect=fake_run_cmd),
        patch.object(daemon_mod, "extract_latest_agent_summary", return_value="Fixed test."),
        patch.object(daemon_mod, "_safe_stage_and_commit_branch", return_value=(True, [])),
        patch.object(daemon_mod, "refresh_implementation_stats", return_value=None),
    ):
        # Attempt 1 -> "medium"
        assert daemon_mod.address_ci_failure(
            "gh",
            "agy",
            12,
            "feat: 0005",
            "gemini/0005-ci",
            prompt_file,
            {"databaseId": 101, "name": "CI"},
            effort=None,
        )
        # Attempt 2 -> "high"
        assert daemon_mod.address_ci_failure(
            "gh",
            "agy",
            12,
            "feat: 0005",
            "gemini/0005-ci",
            prompt_file,
            {"databaseId": 102, "name": "CI"},
            effort=None,
        )

    assert efforts_seen == ["medium", "high"]
