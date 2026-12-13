# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Unit tests for pre-flight sync, security report extraction, reconciliation, and git hygiene."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from orchestack.agents.antigravity import (
    extract_clean_command_prefix,
    sanitize_agy_allow_rule,
    whitelist_command_in_settings,
)
from orchestack.config import RepoConfig
from orchestack.daemon_state import (
    BilledUsage,
    has_unsynced_stats_against_branch,
    load_daemon_session_state,
    record_conversation_turn,
    save_daemon_session_state,
)
from orchestack.forge.gitlab import GitLabForge
from orchestack.git_hygiene import (
    ForbiddenStagedPathError,
    assert_no_forbidden_staged_paths,
    build_dod_env,
    build_dod_path,
    ensure_git_info_exclude,
    prepend_execution_contract,
    safe_stage_workspace,
)
from orchestack.recovery import (
    MAX_REPAIR_CONTEXT_PACK_BYTES,
    build_repair_context_pack,
    clean_ci_job_trace,
    extract_security_findings_from_trace,
    format_security_findings_section,
    parse_security_report_json,
    run_preflight_origin_sync,
)

WINDOWS_POSIX_PATHS_XFAIL = pytest.mark.xfail(
    sys.platform == "win32",
    reason=(
        "Windows: agy/codex/telemetry path matching still assumes POSIX paths "
        "(see README, Platform Support)"
    ),
    strict=True,
)


def _setup_origin_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    """Create a local bare `origin` repository and a working clone with `main`."""
    bare = tmp_path / "origin.git"
    bare.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "--bare", "-b", "main"], cwd=bare, check=True, capture_output=True
    )

    clone = tmp_path / "work"
    subprocess.run(["git", "clone", str(bare), str(clone)], check=True, capture_output=True)
    for key, val in (("user.email", "test@orchestack.dev"), ("user.name", "Orchestack Test")):
        subprocess.run(["git", "config", key, val], cwd=clone, check=True, capture_output=True)

    (clone / "src").mkdir(parents=True)
    (clone / "prompts" / "implemented").mkdir(parents=True)
    (clone / "prompts" / "queued").mkdir(parents=True)
    (clone / "docs" / "learnings").mkdir(parents=True)
    (clone / "src" / "shared.py").write_text("VALUE = 1\n", encoding="utf-8")
    (clone / "prompts" / "implemented" / "0001-init.md").write_text("# 0001\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=clone, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: initial"], cwd=clone, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "main"], cwd=clone, check=True, capture_output=True
    )
    return bare, clone


def _advance_origin_main(bare: Path, tmp_path: Path, rel_path: str, content: str, msg: str) -> None:
    pusher = tmp_path / f"pusher-{abs(hash((rel_path, msg))) % 100000}"
    subprocess.run(["git", "clone", str(bare), str(pusher)], check=True, capture_output=True)
    for key, val in (("user.email", "upstream@orchestack.dev"), ("user.name", "Upstream")):
        subprocess.run(["git", "config", key, val], cwd=pusher, check=True, capture_output=True)
    target = pusher / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", rel_path], cwd=pusher, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=pusher, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=pusher, check=True, capture_output=True)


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


def test_preflight_origin_sync_diverged_clean_merge_and_conflict_abort(tmp_path: Path) -> None:
    """run_preflight_origin_sync detects divergence, merges cleanly, and aborts conflicts safely."""
    bare, clone = _setup_origin_and_clone(tmp_path)
    subprocess.run(
        ["git", "checkout", "-b", "gemini/0002-feature"],
        cwd=clone,
        check=True,
        capture_output=True,
    )
    (clone / "src" / "feature.py").write_text("FEATURE = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/feature.py"], cwd=clone, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: 0002"], cwd=clone, check=True, capture_output=True
    )

    # 1. Up to date with origin/main
    up_to_date = run_preflight_origin_sync(clone, base_branch="main", auto_merge=False)
    assert up_to_date.fetched is True
    assert up_to_date.diverged is False
    assert up_to_date.commits_behind == 0

    # 2. Advance origin/main with a non-conflicting file
    _advance_origin_main(bare, tmp_path, "docs/UPSTREAM.md", "upstream note\n", "docs: upstream")
    diverged_info = run_preflight_origin_sync(clone, base_branch="main", auto_merge=False)
    assert diverged_info.diverged is True
    assert diverged_info.commits_behind == 1
    assert "docs: upstream" in diverged_info.divergence_log_stat
    assert "docs/UPSTREAM.md" in diverged_info.divergence_log_stat

    # 3. Clean automatic merge when auto_merge=True
    merged_res = run_preflight_origin_sync(clone, base_branch="main", auto_merge=True)
    assert merged_res.diverged is True
    assert merged_res.merge_attempted is True
    assert merged_res.merged_cleanly is True
    assert (clone / "docs" / "UPSTREAM.md").is_file()

    # 4. Conflicting edit on both feature branch and origin/main -> aborts cleanly!
    (clone / "src" / "shared.py").write_text("VALUE = 'branch-edit'\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/shared.py"], cwd=clone, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: branch shared edit"],
        cwd=clone,
        check=True,
        capture_output=True,
    )
    _advance_origin_main(
        bare, tmp_path, "src/shared.py", "VALUE = 'upstream-conflict'\n", "fix: upstream shared"
    )

    conflict_res = run_preflight_origin_sync(clone, base_branch="main", auto_merge=True)
    assert conflict_res.diverged is True
    assert conflict_res.merge_attempted is True
    assert conflict_res.merged_cleanly is False
    assert "src/shared.py" in conflict_res.conflict_files

    # Working tree and index MUST be completely clean after git merge --abort!
    st = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=clone,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert st.strip() == ""
    assert not (clone / ".git" / "MERGE_HEAD").exists()


def test_clean_ci_job_trace_and_gitlab_security_report_extraction(tmp_path: Path) -> None:
    """ANSI/runner boilerplate is stripped and gl-*-report.json + SARIF findings are extracted."""
    raw_trace = (
        "\x1b[0KRunning with gitlab-runner 17.5.0 (abc123)\n"
        "section_start:1700000001:prepare_executor\r\x1b[0KUsing Docker executor...\n"
        "section_end:1700000005:prepare_executor\r\x1b[0K\n"
        + "".join(f"Downloading layer {i}%...\n" for i in range(1, 35))
        + "2026-12-09T12:00:01.1234567Z ##[group]Run verify-security-exclusions\n"
        "\x1b[31mERROR: [verify-security-exclusions] Unapproved exclusion in "
        "terraform/iam.tf:42 (missing ticket reference)\x1b[0m\n"
        "##[endgroup]\n"
    )
    cleaned = clean_ci_job_trace(raw_trace)
    assert "\x1b[" not in cleaned
    assert "section_start" not in cleaned
    assert "Running with gitlab-runner" not in cleaned
    assert "##[group]" not in cleaned
    assert (
        "ERROR: [verify-security-exclusions] Unapproved exclusion in terraform/iam.tf:42" in cleaned
    )
    # Repetitive progress noise stripped completely
    assert "Downloading layer" not in cleaned

    # Parse GitLab gl-sast-report.json
    gl_sast_json = json.dumps(
        {
            "scan": {"scanner": {"name": "KICS"}},
            "vulnerabilities": [
                {
                    "severity": "High",
                    "message": "S3 bucket without server-side encryption",
                    "location": {"file": "terraform/s3.tf", "start_line": 19},
                    "identifiers": [
                        {"type": "kics_id", "name": "S3 Encryption Disabled", "value": "kics-001"}
                    ],
                }
            ],
        }
    )
    findings_gl = parse_security_report_json(gl_sast_json, default_scanner="kics-iac-sast")
    assert len(findings_gl) == 1
    assert findings_gl[0].scanner == "KICS"
    assert findings_gl[0].severity == "HIGH"
    assert findings_gl[0].file == "terraform/s3.tf"
    assert findings_gl[0].start_line == 19
    assert "kics_id:kics-001" in findings_gl[0].identifiers

    # Parse SARIF report (e.g. orca-iac-scan / kics sarif)
    sarif_json = json.dumps(
        {
            "runs": [
                {
                    "tool": {"driver": {"name": "orca-iac-scan"}},
                    "results": [
                        {
                            "ruleId": "ORCA-IAM-009",
                            "level": "error",
                            "message": {"text": "Wildcard IAM action detected"},
                            "locations": [
                                {
                                    "physicalLocation": {
                                        "artifactLocation": {"uri": "terraform/roles.tf"},
                                        "region": {"startLine": 77},
                                    }
                                }
                            ],
                        }
                    ],
                }
            ]
        }
    )
    findings_sarif = parse_security_report_json(sarif_json)
    assert len(findings_sarif) == 1
    assert findings_sarif[0].scanner == "orca-iac-scan"
    assert findings_sarif[0].file == "terraform/roles.tf"
    assert findings_sarif[0].start_line == 77

    # Trace extraction for verify-security-exclusions
    trace_findings = extract_security_findings_from_trace(
        cleaned, scanner_name="verify-security-exclusions"
    )
    assert len(trace_findings) == 1
    assert trace_findings[0].file == "terraform/iam.tf"
    assert trace_findings[0].start_line == 42

    # Format section with security policy doc reminder
    (tmp_path / "docs").mkdir(parents=True)
    (tmp_path / "docs" / "PROTOCOL.md").write_text("# Protocol\n", encoding="utf-8")
    (tmp_path / "docs" / "SECURITY_EXCLUSIONS.md").write_text("# Exclusions\n", encoding="utf-8")
    section = format_security_findings_section(
        findings_gl + findings_sarif + trace_findings,
        repo_root=tmp_path,
    )
    assert "`terraform/s3.tf:19`" in section
    assert "`terraform/roles.tf:77`" in section
    assert "`docs/PROTOCOL.md`" in section
    assert "`docs/SECURITY_EXCLUSIONS.md`" in section

    # Verify GitLabForge downloads and parses gl-*-report.json artifacts via glab api
    job_payload = {
        "id": 901,
        "name": "kics-iac-sast",
        "stage": ".post",
        "status": "failed",
        "artifacts": [{"file_type": "sast", "filename": "gl-sast-report.json"}],
    }

    def fake_glab_cmd(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        endpoint = cmd[-1]
        if "/pipelines?ref=" in endpoint:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps([{"id": 500, "status": "failed", "web_url": "https://gl/p/500"}]),
                stderr="",
            )
        if "/pipelines/500/jobs" in endpoint:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([job_payload]), stderr="")
        if endpoint.endswith("/jobs/901/trace"):
            return subprocess.CompletedProcess(cmd, 0, stdout=raw_trace, stderr="")
        if endpoint.endswith("/jobs/901/artifacts/gl-sast-report.json"):
            return subprocess.CompletedProcess(cmd, 0, stdout=gl_sast_json, stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not found")

    forge = GitLabForge(repo_root=tmp_path, project_path="org/infra", run_cmd_fn=fake_glab_cmd)
    dl_findings = forge.fetch_job_security_findings(job_payload)
    assert len(dl_findings) == 1
    assert dl_findings[0].file == "terraform/s3.tf"

    failed_run = forge.fetch_latest_failed_ci_run("gemini/0001-init")
    assert failed_run is not None
    assert len(failed_run["security_findings"]) >= 1


def test_repair_context_pack_respects_byte_budget_and_execution_contract_idempotent(
    tmp_path: Path,
) -> None:
    """Repair Context Pack stays <= 5.6 KB even on huge inputs; Execution Contract is idempotent."""
    _, clone = _setup_origin_and_clone(tmp_path)
    prompt_path = clone / "prompts" / "implemented" / "0001-init.md"
    (clone / "docs" / "MR_DESCRIPTION.md").write_text(
        "## Summary\n" + ("Detailed architecture paragraph. " * 600),
        encoding="utf-8",
    )
    (clone / "docs" / "learnings" / "0001-init-learnings.md").write_text(
        "# 0001 Learnings\n\n## Summary\n- **What shipped**: VPC and subnets.\n\n## Details\n"
        + ("Extra details. " * 500),
        encoding="utf-8",
    )
    huge_payload = "ERROR: failing test output line\n" * 800

    pack = build_repair_context_pack(
        clone,
        prompt_path=prompt_path,
        branch_name="gemini/0001-init",
        base_branch="main",
        kind="ci_heal",
        failure_or_review_payload=huge_payload,
        prior_attempts=[
            {"kind": "ci_heal", "summary": "Attempt 1: fixed subnet CIDR"},
            {"kind": "ci_heal", "summary": "Attempt 2: updated outputs.tf"},
        ],
    )
    encoded = pack.encode("utf-8")
    assert len(encoded) <= MAX_REPAIR_CONTEXT_PACK_BYTES
    assert "Repair Context Pack" in pack
    assert "gemini/0001-init" in pack
    assert "VPC and subnets" in pack
    assert "Attempt 1: fixed subnet CIDR" in pack

    with_contract = prepend_execution_contract(pack, repo_root=clone)
    assert with_contract.count("[Orchestack Execution Contract:") == 1
    assert "git push" in with_contract
    assert "glab mr create" in with_contract
    assert "gh pr create" in with_contract
    assert prepend_execution_contract(with_contract, repo_root=clone) == with_contract


def test_mid_queue_piggyback_reconciliation_and_end_of_queue_user_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unsynced Phase N stats piggyback onto Phase N+1 and prompt user at end-of-queue."""
    bare, clone = _setup_origin_and_clone(tmp_path)
    daemon_mod = _load_daemon_runner()

    (clone / "prompts" / "implemented" / "0002-auth.md").write_text("# 0002\n", encoding="utf-8")
    cfg = RepoConfig(repo_root=clone, require_pr_description=False)

    saved_globals = _snapshot_daemon_globals(daemon_mod)
    try:
        daemon_mod.configure_runtime(cfg)

        # Phase 0001 had an initial session PLUS an unsynced post-merge Q&A review session!
        state = load_daemon_session_state(cfg.session_state_file)
        record_conversation_turn(
            state,
            prompt_slug="0001-init",
            conversation_id="conv-0001-a",
            kind="initial",
            total_steps_snapshot=40,
            current_context_tokens=50_000,
            usage_snapshot=BilledUsage(
                input_tokens=30_000,
                cache_write_tokens=5_000,
                cache_read_tokens=100_000,
                output_tokens=4_000,
                duration_seconds=120.0,
                cost_usd=0.15,
            ),
            repo_root=clone,
            model="gemini-3.1-pro",
        )
        record_conversation_turn(
            state,
            prompt_slug="0001-init",
            conversation_id="conv-0001-qa",
            kind="review",
            total_steps_snapshot=6,
            current_context_tokens=22_000,
            usage_snapshot=BilledUsage(
                input_tokens=10_000,
                cache_write_tokens=1_000,
                cache_read_tokens=20_000,
                output_tokens=1_000,
                duration_seconds=25.0,
                cost_usd=0.05,
            ),
            repo_root=clone,
            model="gemini-3.1-pro",
        )
        assert state.sessions_by_prompt["0001-init"].stats_synced_to_default_branch is False

        # Phase 0002 runs -> refresh_implementation_stats() renders BOTH 0001 and 0002!
        record_conversation_turn(
            state,
            prompt_slug="0002-auth",
            conversation_id="conv-0002-a",
            kind="initial",
            total_steps_snapshot=25,
            current_context_tokens=45_000,
            usage_snapshot=BilledUsage(
                input_tokens=20_000,
                cache_write_tokens=3_000,
                cache_read_tokens=60_000,
                output_tokens=3_000,
                duration_seconds=90.0,
                cost_usd=0.10,
            ),
            repo_root=clone,
            model="gemini-3.1-pro",
        )
        save_daemon_session_state(cfg.session_state_file, state)

        stats_path = daemon_mod.refresh_implementation_stats()
        assert stats_path is not None and stats_path.is_file()
        md = stats_path.read_text(encoding="utf-8")
        assert "`0001-init`" in md
        assert "40,000" in md  # 30k + 10k reconciled input tokens for 0001-init!
        assert "`0002-auth`" in md
        assert "$0.30" in md  # $0.15 + $0.05 + $0.10 total across 0001..0002!

        # End-of-queue detection: origin/main does NOT yet have this IMPLEMENTATION_STATS.md!
        unsynced, rendered = has_unsynced_stats_against_branch(clone, state, base_branch="main")
        assert unsynced is True
        assert "$0.30" in rendered

        # 1. User declines ("n") -> does not open PR
        monkeypatch.setattr("builtins.input", lambda _: "n")
        assert (
            daemon_mod.prompt_user_reconcile_end_of_queue_stats(
                "gh", base_branch="main", rendered_stats_md=rendered
            )
            is False
        )

        # 2. User accepts ("y") -> commits reconciliation stats & opens PR
        monkeypatch.setattr("builtins.input", lambda _: "y")
        opened_prs: list[tuple[str, str]] = []

        class FakeForge:
            def create_pr_with_body(
                self,
                *,
                branch: str,
                base_branch: str,
                title: str,
                body: str,
            ) -> subprocess.CompletedProcess[str]:
                opened_prs.append((branch, title))
                return subprocess.CompletedProcess(
                    ["gh"], 0, stdout="https://github.com/org/repo/pull/99\n", stderr=""
                )

        with patch.object(daemon_mod, "_make_active_forge", return_value=FakeForge()):
            assert (
                daemon_mod.prompt_user_reconcile_end_of_queue_stats(
                    "gh", base_branch="main", rendered_stats_md=rendered
                )
                is True
            )

        assert len(opened_prs) == 1
        assert opened_prs[0][1] == "docs(telemetry): reconcile implementation stats"
        reloaded = load_daemon_session_state(cfg.session_state_file)
        assert all(p.stats_synced_to_default_branch for p in reloaded.sessions_by_prompt.values())
    finally:
        _restore_daemon_globals(daemon_mod, saved_globals)
        _ = bare


def test_zero_diff_review_qa_posts_reply_without_impl_branch_or_telemetry_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero-substantive-diff review Q&A posts thread reply, records usage, and skips push/-impl."""
    _, clone = _setup_origin_and_clone(tmp_path)
    daemon_mod = _load_daemon_runner()
    cfg = RepoConfig(repo_root=clone, require_pr_description=False)
    prompt_file = clone / "prompts" / "implemented" / "0001-init.md"

    subprocess.run(
        ["git", "checkout", "-b", "gemini/0001-init"],
        cwd=clone,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "gemini/0001-init"],
        cwd=clone,
        check=True,
        capture_output=True,
    )

    saved_globals = _snapshot_daemon_globals(daemon_mod)
    try:
        daemon_mod.configure_runtime(cfg)

        posted_comments: list[tuple[int, str]] = []

        class FakeForge:
            def post_pr_comment(self, pr_number: int, body: str) -> bool:
                posted_comments.append((pr_number, body))
                return True

        def fake_exec_qa(**kwargs: Any) -> bool:
            # Agent answers the reviewer's question and touches NO substantive files
            # (only runtime files exist on disk)
            st = load_daemon_session_state(cfg.session_state_file)
            record_conversation_turn(
                st,
                prompt_slug="0001-init",
                conversation_id="conv-qa-only",
                kind="review",
                total_steps_snapshot=5,
                current_context_tokens=18_000,
                usage_snapshot=BilledUsage(input_tokens=9_000, output_tokens=600, cost_usd=0.03),
                repo_root=clone,
            )
            save_daemon_session_state(cfg.session_state_file, st)
            (clone / "logs").mkdir(parents=True, exist_ok=True)
            (clone / "logs" / "pr_reviews.json").write_text('{"7": ["c-qa-1"]}\n', encoding="utf-8")
            return True

        head_before = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=clone,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        with (
            patch.object(daemon_mod, "execute_prompt_session", side_effect=fake_exec_qa),
            patch.object(
                daemon_mod,
                "extract_latest_agent_summary",
                return_value="Yes — VPC flow logs default to `ALL` traffic in `variables.tf`.",
            ),
            patch.object(daemon_mod, "_make_active_forge", return_value=FakeForge()),
        ):
            ok = daemon_mod.address_pr_feedback(
                gh_bin="gh",
                agy_bin="agy",
                pr_number=7,
                pr_title="feat(0001): init",
                branch_name="gemini/0001-init",
                prompt_path=prompt_file,
                new_comments=[
                    {
                        "id": "c-qa-1",
                        "author": "reviewer",
                        "body": "Question: do VPC flow logs capture ALL traffic by default?",
                        "type": "issue_comment",
                    }
                ],
            )

        assert ok is True
        # Reply posted to PR thread with no bogus commit claim
        assert len(posted_comments) == 1
        assert "VPC flow logs default to `ALL`" in posted_comments[0][1]
        assert "(findings verified without code changes)" in posted_comments[0][1]

        # Zero new commits, branch NOT renamed to -impl, and billed_usage preserved in state!
        head_after = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=clone,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert head_after == head_before
        branch_after = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=clone,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert branch_after == "gemini/0001-init"

        st_after = load_daemon_session_state(cfg.session_state_file)
        assert st_after.sessions_by_prompt[
            "0001-init"
        ].total_billed_usage().cost_usd == pytest.approx(0.03)
        assert st_after.sessions_by_prompt["0001-init"].stats_synced_to_default_branch is False
    finally:
        _restore_daemon_globals(daemon_mod, saved_globals)


def test_zero_diff_red_ci_escalation_and_out_of_band_merged_mr_guards_impl_chaining(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero-diff red CI escalates; out-of-band merge blocks telemetry-only & -impl-impl MRs."""
    _, clone = _setup_origin_and_clone(tmp_path)
    daemon_mod = _load_daemon_runner()
    cfg = RepoConfig(repo_root=clone, require_pr_description=False)
    prompt_file = clone / "prompts" / "implemented" / "0001-init.md"

    subprocess.run(
        ["git", "checkout", "-b", "gemini/0001-init-impl"],
        cwd=clone,
        check=True,
        capture_output=True,
    )

    saved_globals = _snapshot_daemon_globals(daemon_mod)
    try:
        daemon_mod.configure_runtime(cfg)

        # Part A: CI heal produces 0 substantive edits while CI is red -> escalates to user!
        escalations: list[tuple[str, str, str]] = []

        def fake_escalate(
            kind: str, target_label: str, diagnostic_summary: str, failure_details: str = ""
        ) -> tuple[str, str | None]:
            escalations.append((kind, target_label, diagnostic_summary))
            return ("halt", None)

        with (
            patch.object(daemon_mod, "execute_prompt_session", return_value=True),
            patch.object(
                daemon_mod,
                "extract_latest_agent_summary",
                return_value="CI failed due to expired cloud OIDC role in GitLab runner variables.",
            ),
            patch.object(daemon_mod, "escalate_zero_diff_red_failure", side_effect=fake_escalate),
        ):
            ci_res = daemon_mod.address_ci_failure(
                gh_bin="gh",
                agy_bin="agy",
                pr_number=15,
                pr_title="feat: 0001",
                branch_name="gemini/0001-init-impl",
                prompt_path=prompt_file,
                run_info={"databaseId": 777, "name": "deploy-plan"},
            )
        assert ci_res is False
        assert len(escalations) == 1
        assert escalations[0][0] == "ci_heal"
        assert "expired cloud OIDC role" in escalations[0][2]

        # Part B1: Out-of-band MERGED MR where ahead commit ONLY touches IMPLEMENTATION_STATS.md
        # -> MUST NOT open a phantom -impl / -impl-impl MR!
        (clone / "docs" / "IMPLEMENTATION_STATS.md").write_text("# Stats delta\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "docs/IMPLEMENTATION_STATS.md"],
            cwd=clone,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "docs(telemetry): stats delta"],
            cwd=clone,
            check=True,
            capture_output=True,
        )

        with patch.object(
            daemon_mod,
            "get_branch_pr_status",
            return_value={"number": 15, "state": "MERGED", "url": "https://gitlab/mr/15"},
        ):
            pr_ok_telemetry_only = daemon_mod.ensure_pr_opened(
                "gh", "gemini/0001-init-impl", prompt_file, base_branch="main"
            )
        assert pr_ok_telemetry_only is True
        cur_branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=clone,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        # Did NOT chain to gemini/0001-init-impl-impl!
        assert cur_branch == "gemini/0001-init-impl"

        # Part B2: Out-of-band MERGED MR WITH substantive code edit -> pauses & prompts user,
        # and if user chooses "open", normalizes branch name without chaining `-impl-impl`!
        (clone / "src" / "post_merge_fix.py").write_text("FIXED = True\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "src/post_merge_fix.py"],
            cwd=clone,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "fix: substantive post-merge fix"],
            cwd=clone,
            check=True,
            capture_output=True,
        )

        prompted_diffs: list[tuple[str, str]] = []

        def fake_oob_prompt(
            branch_name: str,
            pr_state: str,
            pr_number: int | str | None,
            diff_stat: str,
            commit_summary: str,
        ) -> str:
            prompted_diffs.append((diff_stat, commit_summary))
            return "open_followup"

        created_branches: list[str] = []

        class FakeForgeOOB:
            def create_pr_with_body(
                self,
                *,
                branch: str,
                base_branch: str,
                title: str,
                body: str,
            ) -> subprocess.CompletedProcess[str]:
                created_branches.append(branch)
                return subprocess.CompletedProcess(
                    ["gh"], 0, stdout="https://gitlab/mr/16\n", stderr=""
                )

        def fake_pr_status(gh_bin: str, bname: str) -> dict[str, Any] | None:
            if bname == "gemini/0001-init-impl":
                return {"number": 15, "state": "MERGED", "url": "https://gitlab/mr/15"}
            return None

        with (
            patch.object(daemon_mod, "get_branch_pr_status", side_effect=fake_pr_status),
            patch.object(
                daemon_mod, "prompt_user_out_of_band_merge_action", side_effect=fake_oob_prompt
            ),
            patch.object(daemon_mod, "_make_active_forge", return_value=FakeForgeOOB()),
            patch.object(daemon_mod, "refresh_implementation_stats", return_value=None),
        ):
            pr_ok_substantive = daemon_mod.ensure_pr_opened(
                "gh", "gemini/0001-init-impl", prompt_file, base_branch="main"
            )

        assert pr_ok_substantive is True
        assert len(prompted_diffs) == 1
        assert "src/post_merge_fix.py" in prompted_diffs[0][0]
        assert "fix: substantive post-merge fix" in prompted_diffs[0][1]
        assert len(created_branches) == 1
        # Must NEVER chain `-impl-impl`! Uses `-fix` suffix instead.
        assert "-impl-impl" not in created_branches[0]
        assert created_branches[0] == "gemini/0001-init-fix"
    finally:
        _restore_daemon_globals(daemon_mod, saved_globals)


@WINDOWS_POSIX_PATHS_XFAIL
def test_git_hygiene_info_exclude_forbidden_commit_guard_dod_path_and_agy_settings_sanitization(
    tmp_path: Path,
) -> None:
    """Verify .git/info/exclude, hard ForbiddenStagedPathError guard, DoD PATH, and rule hygiene."""
    repo = tmp_path / "Code" / "clean-repo"
    sibling_repo = tmp_path / "Code" / "other-repo"
    repo.mkdir(parents=True)
    sibling_repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    for k, v in (("user.email", "t@orchestack.dev"), ("user.name", "Test")):
        subprocess.run(["git", "config", k, v], cwd=repo, check=True, capture_output=True)

    # 1. .git/info/exclude populated idempotently without creating .gitignore
    assert ensure_git_info_exclude(repo) is True
    assert ensure_git_info_exclude(repo) is False  # second call is idempotent no-op
    exclude_content = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".daemon/" in exclude_content
    assert "logs/" in exclude_content
    assert not (repo / ".gitignore").exists()

    # 2. safe_stage_workspace excludes .daemon/*, logs/*, PR_DESCRIPTION.md, MR_DESCRIPTION.md
    (repo / ".daemon").mkdir()
    (repo / "logs").mkdir()
    (repo / "docs").mkdir()
    (repo / "src").mkdir()
    (repo / ".daemon" / "session_state.json").write_text("{}\n", encoding="utf-8")
    (repo / "logs" / "pr_reviews.json").write_text("{}\n", encoding="utf-8")
    (repo / "docs" / "PR_DESCRIPTION.md").write_text("ephemeral PR desc\n", encoding="utf-8")
    (repo / "docs" / "MR_DESCRIPTION.md").write_text("ephemeral MR desc\n", encoding="utf-8")
    (repo / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")

    staged = safe_stage_workspace(repo)
    assert staged == ["src/main.py"]

    # Force-staging .daemon/* or logs/* MUST trigger ForbiddenStagedPathError!
    subprocess.run(
        ["git", "add", "-f", ".daemon/session_state.json", "logs/pr_reviews.json"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    with pytest.raises(ForbiddenStagedPathError) as exc_info:
        assert_no_forbidden_staged_paths(repo)
    assert ".daemon/session_state.json" in exc_info.value.forbidden_paths
    assert "logs/pr_reviews.json" in exc_info.value.forbidden_paths

    # 3. Outer DoD PATH prepends repo-local .terraform.bin and .venv/bin
    #    (`.venv/Scripts` on Windows), joined with the platform's PATH separator.
    tf_bin = repo / ".terraform.bin"
    venv_bin = repo / ".venv" / ("Scripts" if sys.platform == "win32" else "bin")
    tf_bin.mkdir(parents=True)
    venv_bin.mkdir(parents=True)
    sep = os.pathsep
    base_path = sep.join(["/usr/bin", "/bin"])

    dod_path = build_dod_path(repo, current_path=base_path)
    parts = dod_path.split(sep)
    assert parts[0] == str(tf_bin)
    assert parts[1] == str(venv_bin)
    dod_env = build_dod_env(repo, base_env={"PATH": base_path, "FOO": "bar"})
    assert dod_env["FOO"] == "bar"
    assert dod_env["PATH"].startswith(f"{tf_bin}{sep}{venv_bin}{sep}")

    # 4. Antigravity settings rule sanitization (UUIDs, scratch, pipes, -c, PR IDs, foreign)
    assert (
        extract_clean_command_prefix(
            "glab api projects/123/merge_requests/45/notes | jq '.[]' > /tmp/out.json"
        )
        == "glab api"
    )
    assert extract_clean_command_prefix('python3 -c "import os; print(os.getcwd())"') == "python3"
    assert extract_clean_command_prefix("gh pr view 88 --json reviews") == "gh pr view"

    # Foreign repo rules dropped completely
    assert sanitize_agy_allow_rule(f"write_file({sibling_repo})", repo) == []
    assert sanitize_agy_allow_rule(f"read_file({sibling_repo}/secrets.env)", repo) == []
    assert sanitize_agy_allow_rule(f"command(pytest {sibling_repo}/tests)", repo) == []

    # Brain / UUID scratch rules dropped completely
    assert (
        sanitize_agy_allow_rule(
            "read_file(/Users/dev/.gemini/antigravity/brain/1d968f92-fd7d-4cae-b5a0-19019ff13c7c/x.md)",
            repo,
        )
        == []
    )

    # whitelist_command_in_settings rewrites one-off command into clean prefix rules
    settings_file = repo / ".daemon" / "agy-settings.json"
    written = whitelist_command_in_settings(
        "gh run view 987654321 --log-failed > /tmp/ci.log",
        settings_file=settings_file,
        repo_root=repo,
    )
    assert written == ["command(gh run view)", "command(gh run view *)"]
    persisted = json.loads(settings_file.read_text(encoding="utf-8"))["permissions"]["allow"]
    assert "command(gh run view *)" in persisted
    assert not any("987654321" in r or "> /tmp/ci.log" in r for r in persisted)
