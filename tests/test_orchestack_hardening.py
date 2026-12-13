# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Comprehensive unit and integration tests for Orchestack production hardening.

Covers all five required verification domains:
1. KV-cache-aware warm resume vs. cold/bloated/corrupt Repair Context Pack routing & ended_reason.
2. Git working-tree hygiene, .git/info/exclude, tracked runtime auto-heal, and -impl prevention.
3. Headless jetski permission parsing (mcp, unsandboxed, command, edit_file, companion read_file),
   t=0 baseline pre-seeding, and duplicate-denial loop protection.
4. MR_DESCRIPTION.md DoD parity, 500-line Kubernetes CI tail extraction, GitLab async
   /vulnerability_findings StoreScansWorker retry, and append-only session-<prompt>.log headers.
5. Pre-push docs(telemetry) VCS ordering (zero [ahead 1] branches) and 1:1 billed_usage cost parity
   between logs/daemon_metrics.jsonl and docs/IMPLEMENTATION_STATS.md.
"""

from __future__ import annotations

import datetime
import importlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from orchestack.agents.antigravity import (
    build_mcp_allow_rules,
    build_read_file_allow_rules,
    extract_denied_permission,
    initialize_baseline_permissions,
)
from orchestack.config import RepoConfig, load_repo_config
from orchestack.daemon_state import (
    COLD_REPREFILL_CONTEXT_TOKENS,
    KV_CACHE_TTL_SECONDS,
    MAX_RESUME_CONTEXT_TOKENS,
    BilledUsage,
    DaemonSessionState,
    build_phase_metrics_record,
    decide_conversation_routing,
    load_daemon_session_state,
    mark_conversation_ended_reason,
    record_conversation_turn,
    save_daemon_session_state,
    upsert_phase_daemon_metrics,
)
from orchestack.forge.gitlab import GitLabForge
from orchestack.git_hygiene import (
    ensure_git_info_exclude,
    find_tracked_runtime_paths,
)
from orchestack.recovery import build_repair_context_pack, clean_ci_job_trace
from orchestack.telemetry.reporter import (
    calculate_token_cost,
    parse_existing_implementation_stats,
)

WINDOWS_POSIX_PATHS_XFAIL = pytest.mark.xfail(
    sys.platform == "win32",
    reason=(
        "Windows: agy/codex/telemetry path matching still assumes POSIX paths "
        "(see README, Platform Support)"
    ),
    strict=True,
)


def _load_daemon_runner() -> Any:
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    return importlib.import_module("daemon_runner")


def _snapshot_daemon_globals(daemon_mod: Any) -> dict[str, Any]:
    keys = (
        "REPO_ROOT",
        "QUEUED_DIR",
        "IMPLEMENTED_DIR",
        "LEARNINGS_DIR",
        "PR_DESC_PATH",
        "BRIEF_PATH",
        "IMPLEMENTATION_STATS_PATH",
        "DAEMON_DIR",
        "LOCK_FILE",
        "REVIEW_STATE_FILE",
        "SESSION_STATE_FILE",
        "PHASE_0000_QUESTIONS_FILE",
        "LOGS_DIR",
        "PR_REVIEWS_FILE",
        "DAEMON_METRICS_FILE",
        "SETTINGS_FILE",
        "CLI_LOG_FILE",
        "CLI_BRAIN_DIR",
        "CLI_SUMMARIES_DB",
        "SAFE_BASELINE_ALLOW",
        "BASE_BRANCH",
        "BRANCH_PREFIX",
        "CHECK_CMD",
        "REQUIRE_LEARNINGS",
        "REQUIRE_PR_DESCRIPTION",
        "ACTIVE_CONFIG",
        "_LAST_BACKEND_SESSION_ID",
        "_LAST_BACKEND_RESPONSE",
    )
    return {k: getattr(daemon_mod, k) for k in keys}


def _restore_daemon_globals(daemon_mod: Any, snapshot: dict[str, Any]) -> None:
    for k, v in snapshot.items():
        setattr(daemon_mod, k, v)


def _init_git_repo_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    """Create a real local git repository wired to a local bare `origin` remote on `main`."""
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@orchestack.dev"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Orchestack Test"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(origin)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "prompts" / "queued").mkdir(parents=True, exist_ok=True)
    (repo / "prompts" / "implemented").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "learnings").mkdir(parents=True, exist_ok=True)
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: initial commit"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "main"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return repo, origin


def _write_transcript(
    brain_dir: Path,
    conv_id: str,
    steps: list[dict[str, Any]],
) -> Path:
    logs_dir = brain_dir / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    t_path = logs_dir / "transcript_full.jsonl"
    t_path.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
    return t_path


# ==============================================================================
# 1. Warm Resume vs. Cold/Bloated/Corrupt Repair Context Pack Router
# ==============================================================================


def test_kv_cache_router_warm_resume_vs_cold_and_corrupt_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """jetski denial at t+30s resumes -r <conv_id>; >=350k, cold >=120k, or corrupt restarts."""
    assert KV_CACHE_TTL_SECONDS == 300
    assert MAX_RESUME_CONTEXT_TOKENS == 350_000
    assert COLD_REPREFILL_CONTEXT_TOKENS == 120_000

    # Unit matrix on decide_conversation_routing
    state = DaemonSessionState(repo_root=str(tmp_path))
    t0 = datetime.datetime(2026, 12, 10, 12, 0, 0, tzinfo=datetime.UTC)
    record_conversation_turn(
        state,
        prompt_slug="0002-auth",
        conversation_id="conv-warm-159",
        kind="initial",
        ended_reason="permission_denied",
        total_steps_snapshot=159,
        current_context_tokens=240_000,
        completed_at=t0,
    )

    # 1a. At t + 30s (within 300s KV TTL) and 240k (< 350k), MUST resume even at 159 steps!
    warm_decision = decide_conversation_routing(
        state,
        "0002-auth",
        now=t0 + datetime.timedelta(seconds=30),
    )
    assert warm_decision.resume is True
    assert warm_decision.conversation_id == "conv-warm-159"
    assert warm_decision.reason == "warm_lean"

    # 1b. At t + 320s (cold >= 300s) and 240k (>= 120k cold re-prefill threshold) -> fresh pack
    cold_heavy = decide_conversation_routing(
        state,
        "0002-auth",
        now=t0 + datetime.timedelta(seconds=320),
    )
    assert cold_heavy.resume is False
    assert cold_heavy.reason == "cold_cache"

    # 1c. At t + 320s (cold >= 300s) with small 45k context (< 120k) -> resumes cold_lean
    state.sessions_by_prompt["0002-auth"].conversations[-1].current_context_tokens = 45_000
    cold_lean = decide_conversation_routing(
        state,
        "0002-auth",
        now=t0 + datetime.timedelta(seconds=320),
    )
    assert cold_lean.resume is True
    assert cold_lean.conversation_id == "conv-warm-159"
    assert cold_lean.reason == "cold_lean"

    # 1d. At t + 20s (warm) with 350k context (>= max_resume_context_tokens) -> fresh pack
    state.sessions_by_prompt["0002-auth"].conversations[-1].current_context_tokens = 350_000
    over_limit = decide_conversation_routing(
        state,
        "0002-auth",
        now=t0 + datetime.timedelta(seconds=20),
    )
    assert over_limit.resume is False
    assert over_limit.reason == "max_context_tokens"

    # End-to-end execute_prompt_session verification:
    # Phase N-1 (`0001-prev`) left stale PR_DESCRIPTION.md / MR_DESCRIPTION.md on main/disk
    repo, _ = _init_git_repo_with_origin(tmp_path)
    (repo / "prompts" / "implemented" / "0001-prev.md").write_text("# 0001\n", encoding="utf-8")
    (repo / "docs" / "PR_DESCRIPTION.md").write_text(
        "### Phase 0001 Stale Summary\nImplemented legacy 0001 feature that must NEVER leak.\n",
        encoding="utf-8",
    )
    (repo / "docs" / "MR_DESCRIPTION.md").write_text(
        "### Phase 0001 Stale MR Summary\nLegacy 0001 MR text.\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "feat: 0001"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True, capture_output=True)

    prompt_0002 = repo / "prompts" / "queued" / "0002-cloud-iam.md"
    prompt_0002.write_text("# Prompt 0002 — Cloud IAM\nConfigure IAM bindings.\n", encoding="utf-8")

    daemon_mod = _load_daemon_runner()
    saved = _snapshot_daemon_globals(daemon_mod)
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()
    try:
        cfg = load_repo_config(repo_root=repo, check_cmd="true")
        daemon_mod.configure_runtime(cfg)
        monkeypatch.setattr(daemon_mod, "CLI_BRAIN_DIR", brain_dir)
        monkeypatch.setattr(daemon_mod, "CLI_SUMMARIES_DB", tmp_path / "absent.db")

        # setup_prompt_branch resets leftover PR_DESCRIPTION.md and MR_DESCRIPTION.md
        branch = daemon_mod.setup_prompt_branch(prompt_0002, fresh=True)
        assert branch == "orchestack/0002-cloud-iam"
        assert not (repo / "docs" / "PR_DESCRIPTION.md").exists()
        assert not (repo / "docs" / "MR_DESCRIPTION.md").exists()

        # Also verify build_repair_context_pack excludes stale PR_DESCRIPTION.md matching Phase 0001
        (repo / "docs" / "PR_DESCRIPTION.md").write_text(
            "Implements prompt `0001-prev.md` stale summary that should be filtered out.\n",
            encoding="utf-8",
        )
        pack_check = build_repair_context_pack(
            repo,
            prompt_path=prompt_0002,
            branch_name=branch,
            base_branch="main",
            kind="dod_retry",
            failure_or_review_payload="Check failed",
        )
        assert "0001-prev.md" not in pack_check
        (repo / "docs" / "PR_DESCRIPTION.md").unlink()

        # Run execute_prompt_session where:
        # - Turn 1 (`conv-0002-init`, 150 steps, 210k ctx) hits a jetski MCP permission denial
        # - User approves 30s later (still warm < 300s) -> Turn 2 resumes `-r conv-0002-init`!
        recorded_cmds: list[list[str]] = []
        mid_ended_reasons: list[str] = []

        def fake_session_warm_denial(
            cmd: list[str],
            log_file: Path,
            prompt_name: str,
            prompt_num: str = "",
            active_time_offset: float = 0.0,
        ) -> tuple[int, str]:
            recorded_cmds.append(list(cmd))
            now_iso = datetime.datetime.now(datetime.UTC).isoformat()
            if len(recorded_cmds) == 1:
                _write_transcript(
                    brain_dir,
                    "conv-0002-init",
                    [
                        {
                            "step_index": 0,
                            "type": "USER_INPUT",
                            "created_at": now_iso,
                            "content": f"[Repository: {repo.resolve()}]\n0002-cloud-iam.md",
                        },
                        {
                            "step_index": 150,
                            "type": "PLANNER_RESPONSE",
                            "created_at": now_iso,
                            "model": "gemini-4-carbon-high",
                            "billed_usage": {
                                "input_tokens": 20_000,
                                "cache_write_tokens": 30_000,
                                "cache_read_tokens": 160_000,
                                "output_tokens": 4_000,
                            },
                            "tool_calls": [
                                {
                                    "name": "call_mcp_tool",
                                    "args": {
                                        "ServerName": "google-cloud-developer_developer-knowledge",
                                        "ToolName": "search_documents",
                                    },
                                }
                            ],
                        },
                    ],
                )
                return (
                    1,
                    'jetski: no output produced — a tool required the "mcp" permission '
                    "that headless mode cannot prompt for, so it was auto-denied.",
                )

            # Inspect session_state right before Turn 2 completes: Turn 1 recorded permission_denied
            st_mid = load_daemon_session_state(cfg.session_state_file)
            mid_ended_reasons.append(
                st_mid.sessions_by_prompt["0002-cloud-iam"].conversations[-1].ended_reason
            )
            if prompt_0002.exists():
                prompt_0002.rename(repo / "prompts" / "implemented" / prompt_0002.name)
            (repo / "docs" / "learnings" / "0002-cloud-iam-learnings.md").write_text(
                "# 0002 — Cloud IAM — Learnings\n\n## Summary\n- **What shipped**: IAM roles.\n",
                encoding="utf-8",
            )
            (repo / "docs" / "PR_DESCRIPTION.md").write_text(
                "## Summary\nImplemented Cloud IAM bindings and permissions for phase 0002.\n",
                encoding="utf-8",
            )
            return (0, "Implemented 0002.\n")

        monkeypatch.setattr("builtins.input", lambda _p="": "1")
        with patch.object(daemon_mod, "run_session_process", side_effect=fake_session_warm_denial):
            assert daemon_mod.execute_prompt_session(
                "agy", prompt_0002, model="gemini-4-carbon-high"
            )

        assert len(recorded_cmds) == 2
        assert mid_ended_reasons == ["permission_denied"]

        # Turn 2 MUST resume -r conv-0002-init with concise continuation + Execution Contract!
        cmd_turn2 = recorded_cmds[1]
        assert "-r" in cmd_turn2
        assert cmd_turn2[cmd_turn2.index("-r") + 1] == "conv-0002-init"
        prompt_turn2 = cmd_turn2[cmd_turn2.index("-p") + 1]
        assert "[Orchestack Execution Contract:" in prompt_turn2
        assert (
            "Tool permission for 'mcp(google-cloud-developer_developer-knowledge/*)' "
            "has been granted; continue from your current state."
        ) in prompt_turn2

        state_after = load_daemon_session_state(cfg.session_state_file)
        conv_rec = state_after.sessions_by_prompt["0002-cloud-iam"].conversations[-1]
        assert conv_rec.ended_reason == "completed"

        # Verify corrupt/missing session error on -r falls back to a fresh Repair Context Pack!
        corrupt_cmds: list[list[str]] = []

        def fake_corrupt_then_ok(
            cmd: list[str],
            log_file: Path,
            prompt_name: str,
            prompt_num: str = "",
            active_time_offset: float = 0.0,
        ) -> tuple[int, str]:
            corrupt_cmds.append(list(cmd))
            if len(corrupt_cmds) == 1:
                return (
                    1,
                    "Error: failed to resume session: conversation not found: conv-0002-init",
                )
            now_iso = datetime.datetime.now(datetime.UTC).isoformat()
            _write_transcript(
                brain_dir,
                "conv-0002-fresh-after-corrupt",
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": now_iso,
                        "content": f"[Repository: {repo.resolve()}]\n0002-cloud-iam.md",
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": now_iso,
                        "model": "gemini-4-carbon-high",
                        "input_tokens": 5_000,
                        "output_tokens": 500,
                    },
                ],
            )
            return (0, "Recovered cleanly in fresh session.")

        with patch.object(daemon_mod, "run_session_process", side_effect=fake_corrupt_then_ok):
            assert daemon_mod.execute_prompt_session(
                "agy",
                repo / "prompts" / "implemented" / prompt_0002.name,
                resume=True,
                custom_prompt="Fix minor lint issue",
                session_kind="review_feedback",
            )

        assert len(corrupt_cmds) == 2
        assert "-r" in corrupt_cmds[0]
        assert "-r" not in corrupt_cmds[1]
        assert "-c" not in corrupt_cmds[1]
        fallback_prompt = corrupt_cmds[1][corrupt_cmds[1].index("-p") + 1]
        assert "[Orchestack Execution Contract:" in fallback_prompt
        assert "Repair Context Pack" in fallback_prompt
        assert "0001-prev" not in fallback_prompt

        final_state = load_daemon_session_state(cfg.session_state_file)
        convs_0002 = final_state.sessions_by_prompt["0002-cloud-iam"].conversations
        assert convs_0002[0].ended_reason == "aborted"
        assert convs_0002[1].conversation_id == "conv-0002-fresh-after-corrupt"
        assert convs_0002[1].ended_reason == "completed"
    finally:
        _restore_daemon_globals(daemon_mod, saved)


# ==============================================================================
# 2. Git Working-Tree Hygiene, Tracked Runtime Auto-Heal & -impl Prevention
# ==============================================================================


def test_git_hygiene_untracks_polluted_runtime_files_and_never_spawns_impl_mr(
    tmp_path: Path,
) -> None:
    """Post-MR writes to logs/ and .daemon/ (even if previously tracked) never trigger -impl MRs."""
    repo, _ = _init_git_repo_with_origin(tmp_path)

    # Simulate Failure Mode #2: an earlier agent accidentally force-committed .daemon/* and logs/*
    (repo / ".daemon").mkdir(parents=True, exist_ok=True)
    (repo / "logs").mkdir(parents=True, exist_ok=True)
    (repo / ".daemon" / "session_state.json").write_text(
        '{"schema_version": 1}\n', encoding="utf-8"
    )
    (repo / "logs" / "pr_reviews.json").write_text("{}\n", encoding="utf-8")
    (repo / "logs" / "daemon_metrics.jsonl").write_text("", encoding="utf-8")
    (repo / "prompts" / "implemented" / "0001-foundation.md").write_text(
        "# 0001\n", encoding="utf-8"
    )
    subprocess.run(
        ["git", "add", "-f", ".daemon", "logs", "prompts"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "feat: 0001 with accidental runtime files"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True, capture_output=True)
    assert find_tracked_runtime_paths(repo) != []

    daemon_mod = _load_daemon_runner()
    saved = _snapshot_daemon_globals(daemon_mod)
    try:
        cfg = load_repo_config(repo_root=repo, check_cmd="true")
        daemon_mod.configure_runtime(cfg)

        # 1. Verify .git/info/exclude contains .daemon/, logs/, .terraform/, and .terraform.*
        ensure_git_info_exclude(repo)
        exclude_content = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        for expected_entry in (".daemon/", "logs/", ".terraform/", ".terraform.*"):
            assert expected_entry in exclude_content
        assert not (repo / ".gitignore").exists()

        # 2. Creating Phase 0002 branch auto-heals tracked .daemon/ and logs/ from the index
        #    while keeping the runtime files intact on disk!
        prompt_0002 = repo / "prompts" / "queued" / "0002-service.md"
        prompt_0002.write_text("# 0002 Service\n", encoding="utf-8")
        branch_0002 = daemon_mod.setup_prompt_branch(prompt_0002, fresh=True)
        assert branch_0002 == "orchestack/0002-service"
        assert find_tracked_runtime_paths(repo) == []
        assert (repo / ".daemon" / "session_state.json").is_file()
        assert (repo / "logs" / "pr_reviews.json").is_file()

        # Complete and merge 0002 into origin/main
        prompt_0002.rename(repo / "prompts" / "implemented" / prompt_0002.name)
        (repo / "src" / "service.py").write_text("VALUE = 1\n", encoding="utf-8")
        committed, issues = daemon_mod._safe_stage_and_commit_branch(
            "feat(0002): implement service"
        )
        assert committed is True
        assert issues == []
        subprocess.run(["git", "checkout", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "merge", "--no-ff", branch_0002, "-m", "Merge MR !2"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "checkout", branch_0002], cwd=repo, check=True, capture_output=True)

        # 3. Simulate post-MR Orchestack writes to logs/pr_reviews.json, logs/daemon_metrics.jsonl,
        #    and .daemon/session_state.json after merge!
        daemon_mod.save_pr_tracking_data(2, {"ci_heal_attempts": 1})
        daemon_mod.record_daemon_metrics(
            {"prompt_slug": "0002-service", "total_steps": 10},
            refresh_stats=False,
        )
        (repo / ".daemon").mkdir(parents=True, exist_ok=True)
        (repo / ".daemon" / "session_state.json").write_text(
            json.dumps({"schema_version": 2, "updated": True}) + "\n",
            encoding="utf-8",
        )

        ensure_pr_spy = MagicMock(return_value=True)
        with (
            patch.object(daemon_mod, "ensure_pr_opened", ensure_pr_spy),
            patch.object(
                daemon_mod,
                "get_branch_pr_status",
                return_value={"number": 2, "state": "MERGED", "url": "https://gitlab.example/mr/2"},
            ),
        ):
            reconciled_branch, cand, fb = daemon_mod.reconcile_startup_branch("glab")

        assert reconciled_branch == "main"
        assert cand is None
        assert fb is None
        ensure_pr_spy.assert_not_called()
        branches_out = subprocess.run(
            ["git", "branch", "--list", "*-impl*"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert branches_out == ""
    finally:
        _restore_daemon_globals(daemon_mod, saved)


# ==============================================================================
# 3. Headless jetski Permission Synthesis, Pre-Seeding & Duplicate Denial Halt
# ==============================================================================


@WINDOWS_POSIX_PATHS_XFAIL
def test_jetski_permission_synthesis_companion_repo_preseeding_and_duplicate_halt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify mcp/unsandboxed/command/read_file rules, pre-seeding, and duplicate-denial halt."""
    workspace_parent = tmp_path / "workspace"
    infra_repo = workspace_parent / "infra"
    companion_app = workspace_parent / "app"
    for r in (infra_repo, companion_app):
        (r / ".git").mkdir(parents=True)
        (r / "prompts" / "queued").mkdir(parents=True)
        (r / "prompts" / "implemented").mkdir(parents=True)
    tf_bin = infra_repo / ".terraform.bin" / "terraform"
    tf_bin.parent.mkdir(parents=True)
    tf_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    tf_bin.chmod(0o755)

    nested_companion_file = companion_app / "src" / "bth" / "cloud" / "gcp.py"
    nested_companion_file.parent.mkdir(parents=True)
    nested_companion_file.write_text("PROJECT = 'demo'\n", encoding="utf-8")

    # 3a. Upfront t=0 pre-seeding in .daemon/agy-settings.json
    settings_path = infra_repo / ".daemon" / "agy-settings.json"
    initialize_baseline_permissions(
        settings_file=settings_path,
        repo_root=infra_repo,
        isolate_repo=True,
        global_settings_file=tmp_path / "no-global-settings.json",
        check_cmd="make check",
    )
    seeded = json.loads(settings_path.read_text(encoding="utf-8"))
    allow = seeded["permissions"]["allow"]
    deny = seeded["permissions"]["deny"]

    assert f"read_file({infra_repo.resolve()})" in allow
    assert f"write_file({infra_repo.resolve()})" in allow
    assert f"edit_file({infra_repo.resolve()})" in allow
    # Auto-discovered sibling companion git repo pre-seeded at root!
    assert f"read_file({companion_app.resolve()})" in allow
    assert "command(make check)" in allow
    assert f"command({tf_bin.resolve()} *)" in allow
    # Destructive & network-exfiltrating commands remain gated in deny
    assert "command(sudo)" in deny
    assert "command(rm -rf)" in deny
    assert "command(curl)" in deny
    assert "command(wget)" in deny

    # 3b. Sibling git repo read_file generalization (nested subdir -> sibling repo root!)
    comp_rules = build_read_file_allow_rules(
        str(nested_companion_file),
        directory_scope=True,
        repo_root=infra_repo,
    )
    assert comp_rules[0] == f"read_file({companion_app.resolve()})"
    assert not any("src/bth/cloud" in r for r in comp_rules)

    # 3c. jetski stderr fixtures across mcp, unsandboxed, command, edit_file, read_file
    brain_dir = tmp_path / "brain"
    _write_transcript(
        brain_dir,
        "conv-mcp",
        [
            {
                "created_at": "2026-12-10T10:00:00Z",
                "tool_calls": [
                    {
                        "name": "mcp_google-cloud-developer_developer-knowledge_search_documents",
                        "args": {"query": "Cloud Run"},
                    }
                ],
            }
        ],
    )
    mcp_kind, mcp_target = extract_denied_permission(
        'jetski: no output produced — a tool required the "mcp" permission '
        "that headless mode cannot prompt for, so it was auto-denied.",
        conv_id="conv-mcp",
        brain_dir=brain_dir,
        cli_log_file=tmp_path / "empty.log",
    )
    assert mcp_kind == "mcp"
    assert mcp_target == "google-cloud-developer_developer-knowledge/search_documents"
    mcp_rules = build_mcp_allow_rules(mcp_target, server_wildcard=True)
    assert mcp_rules == [
        "mcp(google-cloud-developer_developer-knowledge/*)",
        "mcp(google-cloud-developer_developer-knowledge/search_documents)",
    ]
    assert not any(r.startswith("command(") for r in mcp_rules)

    unsandboxed_kind, unsandboxed_target = extract_denied_permission(
        'jetski: no output produced — a tool required the "unsandboxed" permission '
        'for command "glab api projects/123/pipelines" so it was auto-denied.',
        cli_log_file=tmp_path / "empty.log",
    )
    assert unsandboxed_kind == "unsandboxed"
    assert unsandboxed_target == "glab api projects/123/pipelines"

    cmd_kind, cmd_target = extract_denied_permission(
        'jetski: no output produced — a tool required the "command" permission '
        'to execute "pytest -q tests/unit" so it was auto-denied.',
        cli_log_file=tmp_path / "empty.log",
    )
    assert cmd_kind == "command"
    assert cmd_target == "pytest -q tests/unit"

    # 3d. Interactive gate writes mcp(...) (never command(...)) and duplicate denial halts cleanly
    daemon_mod = _load_daemon_runner()
    saved = _snapshot_daemon_globals(daemon_mod)
    try:
        cfg = RepoConfig(repo_root=infra_repo, companion_repos=[companion_app], check_cmd="true")
        daemon_mod.configure_runtime(cfg)
        monkeypatch.setattr(daemon_mod, "CLI_BRAIN_DIR", brain_dir)
        monkeypatch.setattr(daemon_mod, "CLI_SUMMARIES_DB", tmp_path / "absent.db")

        # Approve MCP server wildcard via option [1]
        monkeypatch.setattr("builtins.input", lambda _p="": "1")
        act, rule_detail = daemon_mod.prompt_user_permission_action((mcp_kind, mcp_target))
        assert act == "allow"
        assert rule_detail == "mcp(google-cloud-developer_developer-knowledge/*)"
        updated_allow = json.loads(cfg.agy_settings_file.read_text(encoding="utf-8"))[
            "permissions"
        ]["allow"]
        assert "mcp(google-cloud-developer_developer-knowledge/*)" in updated_allow
        assert not any(
            "developer-knowledge" in r and r.startswith("command(") for r in updated_allow
        )

        # Now if the EXACT same MCP denial repeats when the rule is already in agy-settings.json,
        # execute_prompt_session MUST halt cleanly (False) on Turn 1 without looping or calling DoD!
        prompt_dup = infra_repo / "prompts" / "queued" / "0001-mcp-dup.md"
        prompt_dup.write_text("# 0001\n", encoding="utf-8")
        invocations = 0
        dod_spy = MagicMock(return_value=(True, ""))

        def fake_repeating_denial(*_a: Any, **_kw: Any) -> tuple[int, str]:
            nonlocal invocations
            invocations += 1
            return (
                1,
                'jetski: no output produced — a tool required the "mcp" permission '
                "that headless mode cannot prompt for, so it was auto-denied.",
            )

        with (
            patch.object(daemon_mod, "run_session_process", side_effect=fake_repeating_denial),
            patch.object(
                daemon_mod, "extract_denied_permission", return_value=(mcp_kind, mcp_target)
            ),
            patch.object(daemon_mod, "check_definition_of_done", dod_spy),
        ):
            ok = daemon_mod.execute_prompt_session("agy", prompt_dup)

        assert ok is False
        assert invocations == 1  # Halted immediately when allowlist did not change!
        dod_spy.assert_not_called()
    finally:
        _restore_daemon_globals(daemon_mod, saved)


# ==============================================================================
# 4. MR_DESCRIPTION.md DoD Parity, 500-Line K8s CI Tail, Async Security & Logs
# ==============================================================================


def test_gitlab_mr_description_dod_k8s_trace_tail_async_vuln_and_append_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify MR_DESCRIPTION DoD, 500-line K8s trace tail, StoreScansWorker retry & append logs."""
    daemon_mod = _load_daemon_runner()
    saved = _snapshot_daemon_globals(daemon_mod)
    repo, _ = _init_git_repo_with_origin(tmp_path)
    try:
        # 4a. MR_DESCRIPTION.md satisfies check_definition_of_done without dod_retry
        cfg = RepoConfig(
            repo_root=repo,
            forge_provider="gitlab",
            forge_project="sec/platform",
            require_pr_description=True,
            check_cmd="true",
        )
        daemon_mod.configure_runtime(cfg)
        prompt_path = repo / "prompts" / "implemented" / "0003-gitlab-mr.md"
        prompt_path.write_text("# 0003\n", encoding="utf-8")
        (repo / "docs" / "learnings" / "0003-gitlab-mr-learnings.md").write_text(
            "# 0003 — Learnings\n\n## Summary\n- **What shipped**: GitLab MR parity.\n",
            encoding="utf-8",
        )
        mr_body_text = (
            "## Summary\nImplemented GitLab MR description parity without triggering dod_retry.\n"
        )
        (repo / "docs" / "MR_DESCRIPTION.md").write_text(mr_body_text, encoding="utf-8")
        assert not (repo / "docs" / "PR_DESCRIPTION.md").exists()

        dod_ok, dod_err = daemon_mod.check_definition_of_done(prompt_path, config=cfg)
        assert dod_ok is True
        assert dod_err == ""
        # Synced automatically so downstream PR/MR body builders work seamlessly
        assert (repo / "docs" / "PR_DESCRIPTION.md").read_text(encoding="utf-8") == mr_body_text

        # 4b. 500-line Kubernetes GitLab trace extracts failure traceback + tail, NOT lines 1-50
        k8s_startup = [
            f'\x1b[32;1mPreparing the "kubernetes" executor\x1b[0;m (line {i})'
            if i == 1
            else (
                "Using Kubernetes namespace: gitlab-runner-builds"
                if i == 2
                else (
                    "Waiting for pod gitlab-runner-builds/runner-xyz to be running, "
                    "status is Pending"
                    if i < 25
                    else (
                        "Getting source from Git repository"
                        if i == 26
                        else f"Pulling docker image registry.gitlab.com/sec/ci:latest ... ({i})"
                    )
                )
            )
            for i in range(1, 61)
        ]
        middle_lines = [f"tests/unit/test_mod_{i:03d}.py .... [PASS]" for i in range(61, 461)]
        failure_tail = [f"context_tail_line_{i}" for i in range(461, 495)] + [
            "Traceback (most recent call last):",
            '  File "/builds/sec/platform/tests/test_auth.py", line 88, in test_token_scope',
            "    assert resp.status_code == 200",
            "AssertionError: expected 200 got 403 (missing read_api scope)",
            "FAILED tests/test_auth.py::test_token_scope - AssertionError",
            "ERROR: Job failed: command terminated with exit code 1",
        ]
        raw_500_line_trace = "\n".join(k8s_startup + middle_lines + failure_tail)
        assert len(raw_500_line_trace.splitlines()) == 500

        cleaned = clean_ci_job_trace(raw_500_line_trace)
        assert 'Preparing the "kubernetes" executor' not in cleaned
        assert "Using Kubernetes namespace" not in cleaned
        assert "Waiting for pod" not in cleaned
        assert "Traceback (most recent call last):" in cleaned
        assert "AssertionError: expected 200 got 403" in cleaned
        assert "context_tail_line_461" in cleaned

        # 4c. GitLab .post security gate (verify-security-exclusions) retries empty [] for
        #     Security::StoreScansWorker lag and injects structured findings table into ci_heal
        poll_count = 0

        def fake_gitlab_cmd(
            cmd: list[str],
            *,
            check: bool = False,
            **_kw: Any,
        ) -> subprocess.CompletedProcess[str]:
            nonlocal poll_count
            _ = check
            joined = " ".join(cmd)
            if "pipelines?ref=" in joined:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        [
                            {
                                "id": 9901,
                                "status": "failed",
                                "sha": "deadbeef1234",
                                "web_url": "https://gitlab.example/sec/platform/-/pipelines/9901",
                            }
                        ]
                    ),
                    stderr="",
                )
            if "/pipelines/9901/jobs" in joined:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        [
                            {
                                "id": 7701,
                                "name": "verify-security-exclusions",
                                "stage": ".post",
                                "status": "failed",
                                "failure_reason": "script_failure",
                            }
                        ]
                    ),
                    stderr="",
                )
            if "/jobs/7701/trace" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout=raw_500_line_trace, stderr="")
            if "/pipelines/9901/vulnerability_findings" in joined:
                poll_count += 1
                if poll_count == 1:
                    # Simulate async Security::StoreScansWorker lag on 1st poll!
                    return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        [
                            {
                                "report_type": "sast",
                                "severity": "High",
                                "name": "Improper neutralization of SQL elements",
                                "scanner": {"name": "Semgrep"},
                                "location": {"file": "src/db/query.py", "start_line": 42},
                                "identifiers": [{"name": "B608"}, {"value": "CWE-89"}],
                            }
                        ]
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not found")

        forge = GitLabForge(
            repo_root=repo,
            project_path="sec/platform",
            run_cmd_fn=fake_gitlab_cmd,
            check_network_fn=lambda: True,
            vuln_findings_retry_seconds=0.0,
        )
        failed_run = forge.fetch_latest_failed_ci_run("orchestack/0003-gitlab-mr")
        assert failed_run is not None
        assert poll_count == 2  # Retried after initial empty []!
        ci_heal_prompt = daemon_mod.build_ci_failure_prompt(
            14,
            "feat(0003): gitlab mr",
            failed_run,
            repo_root=repo,
        )
        expected_row_prefix = (
            "| `Semgrep` | **HIGH** | Improper neutralization of SQL elements "
            "| `src/db/query.py:42`"
        )
        assert expected_row_prefix in ci_heal_prompt
        assert "`B608`, `CWE-89`" in ci_heal_prompt
        assert "AssertionError: expected 200 got 403" in ci_heal_prompt
        assert 'Preparing the "kubernetes" executor' not in ci_heal_prompt

        # Also verify Repair Context Pack preserves the bottom failure tail even when truncated
        ci_pack = build_repair_context_pack(
            repo,
            prompt_path=prompt_path,
            branch_name="orchestack/0003-gitlab-mr",
            base_branch="main",
            kind="ci_heal",
            failure_or_review_payload=ci_heal_prompt,
        )
        assert "AssertionError: expected 200 got 403" in ci_pack

        # 4d. Append-only logs/session-<prompt>.log across initial -> ci_heal -> review_feedback
        brain_dir = tmp_path / "brain"
        brain_dir.mkdir()
        monkeypatch.setattr(daemon_mod, "CLI_BRAIN_DIR", brain_dir)
        monkeypatch.setattr(daemon_mod, "CLI_SUMMARIES_DB", tmp_path / "absent.db")

        prompt_0004 = repo / "prompts" / "queued" / "0004-append-log.md"
        prompt_0004.write_text("# 0004\n", encoding="utf-8")
        turn_counter = 0

        def fake_multi_phase_proc(
            cmd: list[str],
            log_file: Path,
            prompt_name: str,
            prompt_num: str = "",
            active_time_offset: float = 0.0,
        ) -> tuple[int, str]:
            nonlocal turn_counter
            turn_counter += 1
            cid = f"conv-log-{turn_counter}"
            with log_file.open("a", encoding="utf-8") as lf:
                lf.write(f"OUTPUT_MARKER_TURN_{turn_counter}\n")
            _write_transcript(
                brain_dir,
                cid,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": datetime.datetime.now(datetime.UTC).isoformat(),
                        "model": "gemini-4-carbon-high",
                        "current_context_tokens": 200_000,
                        "input_tokens": 200_000,
                        "output_tokens": 1_000,
                    }
                ],
            )
            if prompt_0004.exists():
                prompt_0004.rename(repo / "prompts" / "implemented" / prompt_0004.name)
                (repo / "docs" / "learnings" / "0004-append-log-learnings.md").write_text(
                    "# 0004 — Learnings\n\n## Summary\n- **What shipped**: Logs.\n",
                    encoding="utf-8",
                )
                (repo / "docs" / "MR_DESCRIPTION.md").write_text(
                    "## Summary\nImplemented append-only logs across multiple turns cleanly.\n",
                    encoding="utf-8",
                )
            return (0, f"Done turn {turn_counter}")

        with patch.object(daemon_mod, "run_session_process", side_effect=fake_multi_phase_proc):
            # 1) Initial session
            assert daemon_mod.execute_prompt_session("agy", prompt_0004)
            # Age session_state so next ci_heal rolls over to a fresh session (prev opened "w"!)
            st = load_daemon_session_state(cfg.session_state_file)
            st.sessions_by_prompt["0004-append-log"].conversations[-1].last_active_at = (
                datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=20)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            save_daemon_session_state(cfg.session_state_file, st)

            # 2) Cold-rollover ci_heal session
            impl_0004 = repo / "prompts" / "implemented" / prompt_0004.name
            assert daemon_mod.execute_prompt_session(
                "agy",
                impl_0004,
                resume=True,
                custom_prompt=ci_heal_prompt,
                session_kind="ci_heal",
            )
            # 3) Warm review_feedback session
            assert daemon_mod.execute_prompt_session(
                "agy",
                impl_0004,
                resume=True,
                custom_prompt="Reviewer requested minor docstring clarification.",
                session_kind="review_feedback",
            )

        session_log_text = (cfg.logs_dir / "session-0004-append-log.log").read_text(
            encoding="utf-8"
        )
        assert "OUTPUT_MARKER_TURN_1" in session_log_text
        assert "OUTPUT_MARKER_TURN_2" in session_log_text
        assert "OUTPUT_MARKER_TURN_3" in session_log_text
        assert "=== Session Invocation [initial] conv=new started=" in session_log_text
        assert "=== Session Invocation [ci_heal] conv=new started=" in session_log_text
        assert (
            "=== Session Invocation [review_feedback] conv=conv-log-2 started=" in session_log_text
        )
    finally:
        _restore_daemon_globals(daemon_mod, saved)


# ==============================================================================
# 5. Telemetry Cost Parity & Zero Stranded [ahead 1] Commits
# ==============================================================================


def test_telemetry_billed_usage_parity_and_zero_ahead_commits_across_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """daemon_metrics.jsonl and IMPLEMENTATION_STATS.md reconcile 1:1 with 0 [ahead 1] commits."""
    repo, _ = _init_git_repo_with_origin(tmp_path)
    prompt_0005 = repo / "prompts" / "queued" / "0005-telemetry-parity.md"
    prompt_0005.write_text("# 0005 Telemetry Parity\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: queue 0005"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True, capture_output=True)

    daemon_mod = _load_daemon_runner()
    saved = _snapshot_daemon_globals(daemon_mod)
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()
    try:
        cfg = load_repo_config(repo_root=repo, check_cmd="true")
        daemon_mod.configure_runtime(cfg)
        monkeypatch.setattr(daemon_mod, "CLI_BRAIN_DIR", brain_dir)
        monkeypatch.setattr(daemon_mod, "CLI_SUMMARIES_DB", tmp_path / "absent.db")

        branch_name = daemon_mod.setup_prompt_branch(prompt_0005, fresh=True)
        model_slug = "gemini-4-carbon-high"

        # Record 3 conversations during initial phase execution:
        # 1) Discarded initial conversation (hit context_limit)
        # 2) Completed initial conversation
        # 3) DoD retry conversation
        def _mk_usage(
            in_t: int,
            cw_t: int,
            cr_t: int,
            out_t: int,
            dur: float,
        ) -> BilledUsage:
            return BilledUsage(
                input_tokens=in_t,
                cache_write_tokens=cw_t,
                cache_read_tokens=cr_t,
                output_tokens=out_t,
                duration_seconds=dur,
                cost_usd=round(
                    calculate_token_cost(
                        model_slug,
                        backend="agy",
                        input_tokens=in_t,
                        cache_write_tokens=cw_t,
                        cache_read_tokens=cr_t,
                        output_tokens=out_t,
                    ),
                    4,
                ),
            )

        u_discarded = _mk_usage(120_000, 40_000, 800_000, 10_000, 180.0)
        u_initial = _mk_usage(90_000, 30_000, 1_200_000, 18_000, 240.0)
        u_dod = _mk_usage(25_000, 10_000, 300_000, 4_000, 45.0)
        u_ci_heal = _mk_usage(35_000, 15_000, 400_000, 6_000, 60.0)
        u_review = _mk_usage(20_000, 8_000, 250_000, 3_000, 35.0)

        st = load_daemon_session_state(cfg.session_state_file)
        t_base = datetime.datetime(2026, 12, 10, 12, 0, 0, tzinfo=datetime.UTC)
        record_conversation_turn(
            st,
            prompt_slug="0005-telemetry-parity",
            conversation_id="conv-0005-discarded",
            kind="initial",
            ended_reason="context_limit",
            total_steps_snapshot=80,
            current_context_tokens=360_000,
            usage_snapshot=u_discarded,
            repo_root=repo,
            completed_at=t_base,
            model=model_slug,
        )
        record_conversation_turn(
            st,
            prompt_slug="0005-telemetry-parity",
            conversation_id="conv-0005-initial",
            kind="initial",
            ended_reason="dod_failed",
            total_steps_snapshot=65,
            current_context_tokens=140_000,
            usage_snapshot=u_initial,
            repo_root=repo,
            completed_at=t_base + datetime.timedelta(minutes=5),
            model=model_slug,
        )
        record_conversation_turn(
            st,
            prompt_slug="0005-telemetry-parity",
            conversation_id="conv-0005-dod",
            kind="dod_retry",
            ended_reason="completed",
            total_steps_snapshot=15,
            current_context_tokens=55_000,
            usage_snapshot=u_dod,
            repo_root=repo,
            completed_at=t_base + datetime.timedelta(minutes=6),
            model=model_slug,
        )
        save_daemon_session_state(cfg.session_state_file, st)

        # Agent implemented feature in working tree without pushing
        prompt_0005.rename(repo / "prompts" / "implemented" / prompt_0005.name)
        impl_0005 = repo / "prompts" / "implemented" / prompt_0005.name
        (repo / "src" / "feature.py").write_text("ENABLED = True\n", encoding="utf-8")
        (repo / "docs" / "learnings" / "0005-telemetry-parity-learnings.md").write_text(
            "# 0005 — Learnings\n\n## Summary\n- **What shipped**: Telemetry parity.\n",
            encoding="utf-8",
        )
        (repo / "docs" / "PR_DESCRIPTION.md").write_text(
            "## Summary\nImplemented authoritative billed_usage telemetry parity for phase 0005.\n",
            encoding="utf-8",
        )

        # Commit feature + docs(telemetry) stats and open PR via ensure_pr_opened
        stats_p = daemon_mod.refresh_implementation_stats()
        assert stats_p is not None
        committed_feat, issues = daemon_mod._safe_stage_and_commit_branch(
            "feat(0005-telemetry-parity): implement 0005-telemetry-parity",
            exclude_stats=True,
        )
        assert committed_feat is True
        assert issues == []
        assert daemon_mod._commit_implementation_stats_if_dirty(stats_p, "0005-telemetry-parity")

        fake_forge = MagicMock()
        fake_forge.create_pr_with_body.return_value = subprocess.CompletedProcess(
            ["gh", "pr", "create"], 0, stdout="https://github.com/org/repo/pull/55\n", stderr=""
        )
        with (
            patch.object(daemon_mod, "get_branch_pr_status", return_value=None),
            patch.object(daemon_mod, "_make_active_forge", return_value=fake_forge),
            patch.object(daemon_mod, "send_notification", return_value=True),
        ):
            assert daemon_mod.ensure_pr_opened("gh", branch_name, impl_0005) is True

        # Zero commits ahead of origin/<branch> after PR open!
        ahead_after_open = subprocess.run(
            ["git", "rev-list", "--count", f"origin/{branch_name}..{branch_name}"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert ahead_after_open == "0"

        # Now run CI auto-heal (`ci_heal`) and code-modifying `review_feedback`, verifying each
        # commits updated docs(telemetry) BEFORE pushing so origin/<branch> stays 0 ahead!
        def fake_ci_heal_exec(**_kw: Any) -> bool:
            st_ci = load_daemon_session_state(cfg.session_state_file)
            record_conversation_turn(
                st_ci,
                prompt_slug="0005-telemetry-parity",
                conversation_id="conv-0005-ci-heal",
                kind="ci_heal",
                ended_reason="completed",
                total_steps_snapshot=20,
                current_context_tokens=62_000,
                usage_snapshot=u_ci_heal,
                repo_root=repo,
                completed_at=t_base + datetime.timedelta(minutes=12),
                model=model_slug,
            )
            save_daemon_session_state(cfg.session_state_file, st_ci)
            (repo / "src" / "feature.py").write_text("ENABLED = True\nSTRICT = True\n")
            return True

        with (
            patch.object(daemon_mod, "execute_prompt_session", side_effect=fake_ci_heal_exec),
            patch.object(
                daemon_mod,
                "get_branch_pr_status",
                return_value={"number": 55, "state": "OPEN", "url": "https://example/pr/55"},
            ),
            patch.object(daemon_mod, "_make_active_forge", return_value=fake_forge),
            patch.object(daemon_mod, "_update_pr_description_cmd"),
        ):
            assert daemon_mod.address_ci_failure(
                "gh",
                "agy",
                55,
                "feat(0005): telemetry parity",
                branch_name,
                impl_0005,
                {"databaseId": 501, "workflowName": "CI", "failed_logs": "AssertionError: strict"},
                model=model_slug,
            )

        ahead_after_ci = subprocess.run(
            ["git", "rev-list", "--count", f"origin/{branch_name}..{branch_name}"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert ahead_after_ci == "0"

        def fake_review_exec(**_kw: Any) -> bool:
            st_rev = load_daemon_session_state(cfg.session_state_file)
            record_conversation_turn(
                st_rev,
                prompt_slug="0005-telemetry-parity",
                conversation_id="conv-0005-review",
                kind="review_feedback",
                ended_reason="completed",
                total_steps_snapshot=12,
                current_context_tokens=48_000,
                usage_snapshot=u_review,
                repo_root=repo,
                completed_at=t_base + datetime.timedelta(minutes=20),
                model=model_slug,
            )
            save_daemon_session_state(cfg.session_state_file, st_rev)
            (repo / "src" / "feature.py").write_text(
                "ENABLED = True\nSTRICT = True\nREVIEWED = True\n"
            )
            return True

        with (
            patch.object(daemon_mod, "execute_prompt_session", side_effect=fake_review_exec),
            patch.object(
                daemon_mod,
                "get_branch_pr_status",
                return_value={"number": 55, "state": "OPEN", "url": "https://example/pr/55"},
            ),
            patch.object(daemon_mod, "_make_active_forge", return_value=fake_forge),
            patch.object(daemon_mod, "_update_pr_description_cmd"),
        ):
            assert daemon_mod.address_pr_feedback(
                "gh",
                "agy",
                55,
                "feat(0005): telemetry parity",
                branch_name,
                impl_0005,
                [{"id": "rev-1", "author": "reviewer", "body": "Add REVIEWED constant."}],
                model=model_slug,
            )

        # Verify ZERO unpushed commits on local branch AND clean working tree!
        ahead_final = subprocess.run(
            ["git", "rev-list", "--count", f"origin/{branch_name}..{branch_name}"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert ahead_final == "0"

        remote_log = subprocess.run(
            ["git", "log", "--oneline", f"origin/main..origin/{branch_name}"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert "docs(telemetry): record 0005-telemetry-parity implementation stats" in remote_log

        # Verify 1:1 parity between logs/daemon_metrics.jsonl and remote IMPLEMENTATION_STATS.md
        metrics_rows = [
            json.loads(ln)
            for ln in cfg.daemon_metrics_file.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        assert len(metrics_rows) == 1  # Upserted single authoritative phase row!
        m_row = metrics_rows[0]

        expected_usages = [u_discarded, u_initial, u_dod, u_ci_heal, u_review]
        exp_in = sum(u.input_tokens for u in expected_usages)
        exp_cw = sum(u.cache_write_tokens for u in expected_usages)
        exp_cr = sum(u.cache_read_tokens for u in expected_usages)
        exp_out = sum(u.output_tokens for u in expected_usages)
        exp_total_tokens = exp_in + exp_cw + exp_cr + exp_out
        exp_cost = round(sum(u.cost_usd for u in expected_usages), 4)
        exp_discarded_cost = round(u_discarded.cost_usd, 4)
        exp_heal_cost = round(u_dod.cost_usd + u_ci_heal.cost_usd + u_review.cost_usd, 4)
        exp_hit_ratio = round(exp_cr / (exp_in + exp_cw + exp_cr), 4)

        assert m_row["conversation_count"] == 5
        assert m_row["input_tokens"] == exp_in
        assert m_row["cache_write_tokens"] == exp_cw
        assert m_row["cache_read_tokens"] == exp_cr
        assert m_row["output_tokens"] == exp_out
        assert m_row["total_tokens"] == exp_total_tokens
        assert m_row["cache_hit_ratio"] == pytest.approx(exp_hit_ratio)
        assert m_row["discarded_cost_usd"] == pytest.approx(exp_discarded_cost)
        assert m_row["heal_cost_usd"] == pytest.approx(exp_heal_cost)
        assert m_row["cost_usd"] == pytest.approx(exp_cost)

        remote_stats_md = subprocess.run(
            ["git", "show", f"origin/{branch_name}:docs/IMPLEMENTATION_STATS.md"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        parsed_stats = parse_existing_implementation_stats(remote_stats_md)
        s0005 = parsed_stats["0005"]
        assert s0005.input_tokens == m_row["input_tokens"]
        assert s0005.cache_write_tokens == m_row["cache_write_tokens"]
        assert s0005.cache_read_tokens == m_row["cache_read_tokens"]
        assert s0005.output_tokens == m_row["output_tokens"]
        assert s0005.total_tokens == m_row["total_tokens"]
        # Reconciles to the exact cent ($X.XX)!
        assert round(s0005.estimated_cost_usd, 2) == round(m_row["cost_usd"], 2)
        assert (
            round(m_row["cost_usd"], 2) > 1.50
        )  # Real gemini-4-carbon-high pricing, never ~$0.03!

        # Unused helper smoke-check on mark_conversation_ended_reason & upsert_phase_daemon_metrics
        mark_conversation_ended_reason(
            cfg.session_state_file,
            prompt_slug="0005-telemetry-parity",
            conversation_id="conv-0005-review",
            ended_reason="completed",
        )
        rebuilt = build_phase_metrics_record(
            load_daemon_session_state(cfg.session_state_file),
            "0005-telemetry-parity",
        )
        upsert_phase_daemon_metrics(cfg.daemon_metrics_file, rebuilt)
        assert (
            len(
                [
                    ln
                    for ln in cfg.daemon_metrics_file.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
            )
            == 1
        )
    finally:
        _restore_daemon_globals(daemon_mod, saved)
