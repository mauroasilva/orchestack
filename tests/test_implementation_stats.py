# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Unit tests for phase implementation statistics tracking (docs/IMPLEMENTATION_STATS.md)."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from orchestack.cli import app
from orchestack.config import load_repo_config
from orchestack.telemetry import (
    ModelPricing,
    PhaseImplementationStats,
    SessionTelemetry,
    TelemetryReport,
    build_canonical_slug_map,
    calculate_token_cost,
    format_duration,
    get_model_pricing,
    parse_duration_str,
    parse_existing_implementation_stats,
    render_implementation_stats_markdown,
    update_implementation_stats,
)

runner = CliRunner()


def _setup_repo_with_phases(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "prompts" / "implemented").mkdir(parents=True)
    (repo / "prompts" / "queued").mkdir(parents=True)
    (repo / "docs").mkdir(parents=True)

    (repo / "prompts" / "implemented" / "0001-core-package-and-repo-config.md").write_text(
        "# 0001\n", encoding="utf-8"
    )
    (repo / "prompts" / "implemented" / "0002-forge-provider-protocol-and-github.md").write_text(
        "# 0002\n", encoding="utf-8"
    )
    (repo / "prompts" / "queued" / "0003-gitlab-forge-provider.md").write_text(
        "# 0003\n", encoding="utf-8"
    )
    (repo / "docs" / "PLAN.md").write_text(
        "# Plan\n\n## 13. Phased delivery\n\n"
        "| Phase | Slug | Scope | Status |\n"
        "| :--- | :--- | :--- | :--- |\n"
        "| 0001 | `core-package-and-repo-config` | Core | Implemented |\n"
        "| 0002 | `forge-provider-protocol-and-github` | GitHub | Implemented |\n"
        "| 0003 | `gitlab-forge-provider` | GitLab | Queued |\n"
        "| 0004 | `agent-backend-protocol-and-antigravity` | Agent | Queued |\n",
        encoding="utf-8",
    )
    return repo


def test_repo_config_implementation_stats_path(tmp_path: Path) -> None:
    cfg = load_repo_config(tmp_path)
    assert cfg.implementation_stats_path == tmp_path.resolve() / "docs" / "IMPLEMENTATION_STATS.md"


def test_format_and_parse_duration() -> None:
    assert format_duration(0) == "0s"
    assert format_duration(45.2) == "45s"
    assert format_duration(125.0) == "2m 5s"
    assert format_duration(3665.0) == "1h 1m 5s"

    assert parse_duration_str("45s") == 45.0
    assert parse_duration_str("2m 5s") == 125.0
    assert parse_duration_str("1h 1m 5s") == 3665.0
    assert parse_duration_str("**1h 1m 5s**") == 3665.0


def test_build_canonical_slug_map_includes_plan_section_13(tmp_path: Path) -> None:
    repo = _setup_repo_with_phases(tmp_path)
    slug_map = build_canonical_slug_map(repo)
    assert slug_map["0001"] == "0001-core-package-and-repo-config"
    assert slug_map["0002"] == "0002-forge-provider-protocol-and-github"
    assert slug_map["0003"] == "0003-gitlab-forge-provider"
    assert slug_map["0004"] == "0004-agent-backend-protocol-and-antigravity"


def test_render_implementation_stats_markdown_formatting_and_totals(tmp_path: Path) -> None:
    repo = _setup_repo_with_phases(tmp_path)
    slug_map = build_canonical_slug_map(repo)

    sessions = [
        SessionTelemetry(
            session_id="s1",
            backend="agy",
            model="gemini",
            prompt_num="0001",
            prompt_slug="0001-core-package-and-repo-config",
            input_tokens=100_000,
            cache_write_tokens=0,
            cache_read_tokens=10_000,
            output_tokens=25_000,
            total_tokens=135_000,
            estimated_cost_usd=1.25,
            duration_seconds=310.0,
        ),
        SessionTelemetry(
            session_id="s1-review",
            backend="agy",
            model="gemini",
            prompt_num="0001",
            prompt_slug="0001-core-package-and-repo-config",
            input_tokens=20_000,
            cache_write_tokens=0,
            cache_read_tokens=0,
            output_tokens=5_000,
            total_tokens=25_000,
            estimated_cost_usd=0.35,
            duration_seconds=55.0,
        ),
        SessionTelemetry(
            session_id="s2",
            backend="claude",
            model="claude-sonnet-4-5",
            prompt_num="0002",
            prompt_slug="0002-forge-provider-protocol-and-github",
            input_tokens=150_000,
            cache_write_tokens=20_000,
            cache_read_tokens=30_000,
            output_tokens=50_000,
            total_tokens=250_000,
            estimated_cost_usd=2.40,
            duration_seconds=3600.0,
        ),
    ]
    report = TelemetryReport(sessions=sessions, slug_map=slug_map)
    markdown = render_implementation_stats_markdown(report, repo_root=repo)

    assert "# Implementation Statistics" in markdown
    assert "pricing-grouped token breakdown" in markdown
    assert (
        "| Phase | Model | Implementation Time | `input_tokens` | `cache_write_tokens` "
        "| `cache_read_tokens` | `output_tokens` | Total Tokens | Total Cost |"
    ) in markdown
    assert (
        "| `0001-core-package-and-repo-config` | `gemini` | 6m 5s | 120,000 | 0 | 10,000 "
        "| 30,000 | 160,000 | $1.60 |"
    ) in markdown
    assert (
        "| `0002-forge-provider-protocol-and-github` | `claude-sonnet-4-5` | 1h 0m 0s "
        "| 150,000 | 20,000 | 30,000 | 50,000 | 250,000 | $2.40 |"
    ) in markdown
    assert (
        "| **Total** | **—** | **1h 6m 5s** | **270,000** | **20,000** | **40,000** "
        "| **80,000** | **410,000** | **$4.00** |"
    ) in markdown


def test_preserve_existing_stats_and_update_newer_phases(tmp_path: Path) -> None:
    repo = _setup_repo_with_phases(tmp_path)
    stats_path = repo / "docs" / "IMPLEMENTATION_STATS.md"

    # Seed historical stats where 0001 and 0002 were recorded on another machine
    initial_sessions = [
        SessionTelemetry(
            session_id="hist-1",
            backend="agy",
            model="gemini",
            prompt_num="0001",
            prompt_slug="0001-core-package-and-repo-config",
            input_tokens=400_000,
            output_tokens=100_000,
            total_tokens=500_000,
            estimated_cost_usd=3.50,
            duration_seconds=900.0,
        ),
        SessionTelemetry(
            session_id="hist-2",
            backend="agy",
            model="gemini",
            prompt_num="0002",
            prompt_slug="0002-forge-provider-protocol-and-github",
            input_tokens=240_000,
            output_tokens=60_000,
            total_tokens=300_000,
            estimated_cost_usd=2.00,
            duration_seconds=600.0,
        ),
    ]
    update_implementation_stats(repo_root=repo, output_path=stats_path, report=initial_sessions)
    assert stats_path.is_file()

    parsed = parse_existing_implementation_stats(stats_path)
    assert "0001" in parsed
    assert isinstance(parsed["0001"], PhaseImplementationStats)
    assert parsed["0001"].duration_seconds == 900.0
    assert parsed["0001"].input_tokens == 400_000
    assert parsed["0001"].output_tokens == 100_000
    assert parsed["0001"].total_tokens == 500_000
    assert parsed["0001"].estimated_cost_usd == 3.50

    # Now simulate a machine where 0001 logs are absent, 0002 has a new review turn (higher tokens),
    # and 0003 was just implemented.
    newer_sessions = [
        SessionTelemetry(
            session_id="new-2",
            backend="claude",
            model="claude-sonnet-4-5",
            prompt_num="0002",
            prompt_slug="0002-forge-provider-protocol-and-github",
            input_tokens=300_000,
            cache_write_tokens=20_000,
            cache_read_tokens=20_000,
            output_tokens=80_000,
            total_tokens=420_000,
            estimated_cost_usd=2.85,
            duration_seconds=780.0,
        ),
        SessionTelemetry(
            session_id="new-3",
            backend="codex",
            model="gpt-5-codex",
            prompt_num="0003",
            prompt_slug="0003-gitlab-forge-provider",
            input_tokens=120_000,
            cache_write_tokens=0,
            cache_read_tokens=30_000,
            output_tokens=30_000,
            total_tokens=180_000,
            estimated_cost_usd=1.15,
            duration_seconds=420.0,
        ),
    ]
    update_implementation_stats(repo_root=repo, output_path=stats_path, report=newer_sessions)
    updated_md = stats_path.read_text(encoding="utf-8")

    # 0001 preserved
    assert (
        "| `0001-core-package-and-repo-config` | `gemini` | 15m 0s | 400,000 | 0 | 0 "
        "| 100,000 | 500,000 | $3.50 |"
    ) in updated_md
    # 0002 updated to newer higher values
    assert (
        "| `0002-forge-provider-protocol-and-github` | `claude-sonnet-4-5` | 13m 0s "
        "| 300,000 | 20,000 | 20,000 | 80,000 | 420,000 | $2.85 |"
    ) in updated_md
    # 0003 added
    assert (
        "| `0003-gitlab-forge-provider` | `gpt-5-codex` | 7m 0s | 120,000 | 0 | 30,000 "
        "| 30,000 | 180,000 | $1.15 |"
    ) in updated_md
    # Total reflects 900 + 780 + 420 = 2100s (35m 0s), $7.50, 1,100,000 tokens
    assert (
        "| **Total** | **—** | **35m 0s** | **820,000** | **20,000** | **50,000** "
        "| **210,000** | **1,100,000** | **$7.50** |"
    ) in updated_md


def test_parse_legacy_three_column_implementation_stats() -> None:
    legacy_md = (
        "# Implementation Statistics\n\n"
        "| Phase | Implementation Time | Total Token Cost |\n"
        "| :--- | :---: | :---: |\n"
        "| `0001-core-package-and-repo-config` | 24m 18s | $0.42 (189,930 tokens) |\n"
        "| **Total** | **24m 18s** | **$0.42 (189,930 tokens)** |\n"
    )
    parsed = parse_existing_implementation_stats(legacy_md)
    assert "0001" in parsed
    assert parsed["0001"].phase_slug == "0001-core-package-and-repo-config"
    assert parsed["0001"].duration_seconds == 1458.0
    assert parsed["0001"].total_tokens == 189_930
    assert parsed["0001"].estimated_cost_usd == 0.42


def test_model_pricing_and_cost_calculation() -> None:
    claude_pricing = get_model_pricing("claude-sonnet-4-5", backend="claude")
    assert isinstance(claude_pricing, ModelPricing)
    assert claude_pricing.input_per_million == 3.00
    assert claude_pricing.cache_write_per_million == 3.75
    assert claude_pricing.cache_read_per_million == 0.30
    assert claude_pricing.output_per_million == 15.00

    # 1M input ($3.00) + 1M cache_write ($3.75) + 1M cache_read ($0.30) + 100k out ($1.50) = $8.55
    cost = calculate_token_cost(
        "claude-sonnet-4-5",
        backend="claude",
        input_tokens=1_000_000,
        cache_write_tokens=1_000_000,
        cache_read_tokens=1_000_000,
        output_tokens=100_000,
    )
    assert cost == pytest.approx(8.55)

    # Auto-computed cost on SessionTelemetry when estimated_cost_usd is omitted
    sess = SessionTelemetry(
        session_id="auto-cost",
        backend="claude",
        model="claude-sonnet-4-5",
        input_tokens=100_000,
        cache_write_tokens=50_000,
        cache_read_tokens=200_000,
        output_tokens=10_000,
    )
    assert sess.total_tokens == 360_000
    assert sess.cached_input_tokens == 200_000
    # 0.1 * 3.00 + 0.05 * 3.75 + 0.2 * 0.30 + 0.01 * 15.00 = 0.30 + 0.1875 + 0.06 + 0.15 = 0.6975
    assert sess.estimated_cost_usd == pytest.approx(0.6975)


def test_cli_telemetry_update_stats_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _setup_repo_with_phases(tmp_path)
    mock_sessions = [
        SessionTelemetry(
            session_id="cli-s1",
            backend="agy",
            model="gemini",
            prompt_num="0001",
            prompt_slug="0001-core-package-and-repo-config",
            input_tokens=60_000,
            output_tokens=20_000,
            total_tokens=80_000,
            estimated_cost_usd=0.95,
            duration_seconds=185.0,
        ),
        SessionTelemetry(
            session_id="cli-s2",
            backend="claude",
            model="claude-sonnet-4-5",
            prompt_num="0002",
            prompt_slug="0002-forge-provider-protocol-and-github",
            input_tokens=90_000,
            output_tokens=30_000,
            total_tokens=120_000,
            estimated_cost_usd=1.55,
            duration_seconds=245.0,
        ),
    ]
    by_prompt = {"0001": [mock_sessions[0]], "0002": [mock_sessions[1]]}
    monkeypatch.setattr(
        "orchestack.cli.collect_multi_agent_telemetry",
        lambda repo_root=None: (mock_sessions, by_prompt),
    )

    res = runner.invoke(app, ["telemetry", "--repo", str(repo), "--update-stats"])
    assert res.exit_code == 0
    stats_file = repo / "docs" / "IMPLEMENTATION_STATS.md"
    assert stats_file.is_file()
    content = stats_file.read_text(encoding="utf-8")
    assert "# Implementation Statistics" in content
    assert (
        "| `0001-core-package-and-repo-config` | `gemini` | 3m 5s | 60,000 | 0 | 0 "
        "| 20,000 | 80,000 | $0.95 |"
    ) in content
    assert (
        "| `0002-forge-provider-protocol-and-github` | `claude-sonnet-4-5` | 4m 5s "
        "| 90,000 | 0 | 0 | 30,000 | 120,000 | $1.55 |"
    ) in content
    assert (
        "| **Total** | **—** | **7m 10s** | **150,000** | **0** | **0** "
        "| **50,000** | **200,000** | **$2.50** |"
    ) in content


def test_daemon_runner_record_metrics_updates_implementation_stats(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _setup_repo_with_phases(tmp_path)
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    daemon_runner: Any = importlib.import_module("daemon_runner")

    logs_dir = repo / "logs"
    metrics_file = logs_dir / "daemon_metrics.jsonl"
    stats_file = repo / "docs" / "IMPLEMENTATION_STATS.md"

    monkeypatch.setattr(daemon_runner, "REPO_ROOT", repo)
    monkeypatch.setattr(daemon_runner, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(daemon_runner, "DAEMON_METRICS_FILE", metrics_file)
    monkeypatch.setattr(daemon_runner, "IMPLEMENTATION_STATS_PATH", stats_file)

    daemon_runner.record_daemon_metrics(
        {
            "prompt_name": "0001-core-package-and-repo-config.md",
            "prompt_slug": "0001-core-package-and-repo-config",
            "branch": "gemini/0001-core-package-and-repo-config",
            "status": "pr_opened",
            "session_duration_seconds": 300.0,
            "total_steps": 15,
            "input_tokens_estimate": 60_000,
            "output_tokens_estimate": 15_000,
            "total_tokens_estimate": 75_000,
            "estimated_cost_usd": 0.85,
        }
    )

    assert metrics_file.is_file()
    assert stats_file.is_file()
    stats_md = stats_file.read_text(encoding="utf-8")
    assert (
        "| `0001-core-package-and-repo-config` | `gemini` | 5m 0s | 60,000 | 0 | 0 "
        "| 15,000 | 75,000 | $0.85 |"
    ) in stats_md


def test_repository_implementation_stats_doc_exists_and_has_phases_0001_to_0007() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    stats_path = repo_root / "docs" / "IMPLEMENTATION_STATS.md"
    assert stats_path.is_file(), "docs/IMPLEMENTATION_STATS.md must exist in the repository"
    content = stats_path.read_text(encoding="utf-8")
    assert content.startswith("# Implementation Statistics")
    assert (
        "| Phase | Model | Implementation Time | `input_tokens` | `cache_write_tokens` "
        "| `cache_read_tokens` | `output_tokens` | Total Tokens | Total Cost |"
    ) in content
    assert "| **Total** |" in content

    parsed = parse_existing_implementation_stats(stats_path)
    for phase_num in ("0001", "0002", "0003", "0004", "0005", "0006", "0007", "0008"):
        assert phase_num in parsed, f"Phase {phase_num} missing from docs/IMPLEMENTATION_STATS.md"
        assert parsed[phase_num].duration_seconds > 0
        assert parsed[phase_num].input_tokens > 0
        assert parsed[phase_num].output_tokens > 0
        assert parsed[phase_num].total_tokens > 0
        assert parsed[phase_num].estimated_cost_usd > 0


def _snapshot_daemon_globals(monkeypatch: pytest.MonkeyPatch, daemon_runner: Any) -> None:
    for attr in (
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
        "_LAST_BACKEND_SESSION_ID",
        "_LAST_BACKEND_RESPONSE",
        "_LAST_RECONCILE_OPENED_PR",
    ):
        monkeypatch.setattr(daemon_runner, attr, getattr(daemon_runner, attr))
    monkeypatch.setattr(
        daemon_runner, "SAFE_BASELINE_ALLOW", list(daemon_runner.SAFE_BASELINE_ALLOW)
    )


def test_daemon_main_commits_stats_before_pr_when_agent_already_committed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the agent commits its own implementation, stats are committed before PR creation."""
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    daemon_runner: Any = importlib.import_module("daemon_runner")
    _snapshot_daemon_globals(monkeypatch, daemon_runner)

    origin_bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin_bare)], check=True, capture_output=True)

    repo = _setup_repo_with_phases(tmp_path)
    (repo / ".gitignore").write_text("logs/\n.daemon/\ndocs/PR_DESCRIPTION.md\n", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(origin_bare)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: initial commit"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True
    )

    brain_dir = tmp_path / "cli_brain"
    conv_id = "conv-0003-gitlab"
    t_dir = brain_dir / conv_id / ".system_generated" / "logs"
    t_dir.mkdir(parents=True)
    transcript_lines = [
        json.dumps(
            {
                "step_index": 0,
                "source": "USER",
                "type": "USER_INPUT",
                "created_at": "2026-12-04T00:00:00Z",
                "content": (
                    f"[Repository: {repo.resolve()}]\n"
                    "Implement prompts/queued/0003-gitlab-forge-provider.md."
                ),
            }
        ),
        json.dumps(
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-04T00:04:00Z",
                "content": "Implemented 0003.",
                "usage": {"input_tokens": 50_000, "output_tokens": 10_000},
            }
        ),
    ]
    (t_dir / "transcript_full.jsonl").write_text(
        "\n".join(transcript_lines) + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(daemon_runner, "CLI_BRAIN_DIR", brain_dir)

    def fake_execute_prompt_session(
        _agy_bin: str,
        prompt_path: Path,
        **_kwargs: Any,
    ) -> bool:
        daemon_runner._LAST_BACKEND_SESSION_ID = conv_id
        impl_target = repo / "prompts" / "implemented" / prompt_path.name
        prompt_path.rename(impl_target)
        learnings_dir = repo / "docs" / "learnings"
        learnings_dir.mkdir(parents=True, exist_ok=True)
        (learnings_dir / f"{prompt_path.stem}-learnings.md").write_text(
            "## Summary\nShipped 0003.\n", encoding="utf-8"
        )
        (repo / "docs" / "PR_DESCRIPTION.md").write_text(
            "## Summary\nImplemented 0003 cleanly across over eighty characters of detail.\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "prompts", "docs/learnings"], cwd=repo, check=True)
        subprocess.run(
            ["git", "commit", "-m", "feat(gitlab): implement 0003 (0003)"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        return True

    pr_open_snapshots: list[tuple[int, str, str]] = []

    def fake_ensure_pr_opened(
        _gh_bin: str,
        branch_name: str,
        _prompt_path: Path,
        base_branch: str | None = None,
    ) -> bool:
        _ = base_branch
        subprocess.run(
            ["git", "push", "-u", "origin", branch_name],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        commits_ahead = daemon_runner.count_new_commits(branch_name)
        head_stats = subprocess.run(
            ["git", "show", f"{branch_name}:docs/IMPLEMENTATION_STATS.md"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        porcelain = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        pr_open_snapshots.append((commits_ahead, head_stats, porcelain))
        return True

    monkeypatch.setattr(
        sys,
        "argv",
        ["daemon_runner.py", "--repo", str(repo), "--once"],
    )
    monkeypatch.setattr(daemon_runner, "get_gh_bin", lambda: "gh")
    monkeypatch.setattr(daemon_runner, "get_agy_bin", lambda: "agy")
    monkeypatch.setattr(daemon_runner, "initialize_baseline_permissions", lambda: None)
    monkeypatch.setattr(daemon_runner, "check_network_connectivity", lambda *_a, **_kw: True)
    monkeypatch.setattr(daemon_runner, "send_notification", lambda *_a, **_kw: True)
    monkeypatch.setattr(daemon_runner, "get_open_prs", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        daemon_runner,
        "get_branch_pr_status",
        lambda _gh, _b: {"number": 23, "state": "OPEN", "url": "https://example/pr/23"},
    )
    monkeypatch.setattr(daemon_runner, "execute_prompt_session", fake_execute_prompt_session)
    monkeypatch.setattr(daemon_runner, "ensure_pr_opened", fake_ensure_pr_opened)

    daemon_runner.main()

    # 1. At PR creation time, both the agent commit AND the stats commit were already on the branch
    assert len(pr_open_snapshots) == 1
    commits_ahead, head_stats_md, porcelain_at_pr = pr_open_snapshots[0]
    assert commits_ahead == 2
    assert "`0003-gitlab-forge-provider`" in head_stats_md
    assert "4m 0s" in head_stats_md
    assert porcelain_at_pr.strip() == ""

    # 2. Step 8 (record_daemon_metrics) did NOT re-dirty docs/IMPLEMENTATION_STATS.md after push
    post_status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert post_status.strip() == ""

    # 3. Simulate merging the PR on the remote; startup reconciliation switches cleanly to main
    #    without creating a duplicate `<branch>-impl` PR.
    branch_name = "orchestack/0003-gitlab-forge-provider"
    subprocess.run(["git", "checkout", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "merge", "--no-ff", branch_name, "-m", "Merge PR #23"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "checkout", branch_name], cwd=repo, check=True, capture_output=True)

    ensure_spy = MagicMock(return_value=True)
    monkeypatch.setattr(daemon_runner, "ensure_pr_opened", ensure_spy)
    monkeypatch.setattr(
        daemon_runner,
        "get_branch_pr_status",
        lambda _gh, _b: {"number": 23, "state": "MERGED", "url": "https://example/pr/23"},
    )
    reconciled_branch, cand, fb = daemon_runner.reconcile_startup_branch("gh")
    assert reconciled_branch == "main"
    assert cand is None
    assert fb is None
    ensure_spy.assert_not_called()


def test_address_pr_feedback_and_ci_failure_refresh_stats_before_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR review and CI auto-heal turns refresh IMPLEMENTATION_STATS.md before committing."""
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    daemon_runner: Any = importlib.import_module("daemon_runner")
    _snapshot_daemon_globals(monkeypatch, daemon_runner)

    repo = _setup_repo_with_phases(tmp_path)
    prompt_file = repo / "prompts" / "implemented" / "0001-core-package-and-repo-config.md"
    stats_file = repo / "docs" / "IMPLEMENTATION_STATS.md"

    monkeypatch.setattr(daemon_runner, "REPO_ROOT", repo)
    monkeypatch.setattr(daemon_runner, "IMPLEMENTED_DIR", repo / "prompts" / "implemented")
    monkeypatch.setattr(daemon_runner, "LOGS_DIR", repo / "logs")
    monkeypatch.setattr(daemon_runner, "IMPLEMENTATION_STATS_PATH", stats_file)

    call_order: list[str] = []

    def fake_refresh() -> Path:
        call_order.append("refresh_stats")
        stats_file.write_text("# Implementation Statistics\n", encoding="utf-8")
        return stats_file

    def fake_run_cmd(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["git", "status", "--porcelain"]:
            call_order.append("git_status")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=" M src/orchestack/config.py\n M docs/IMPLEMENTATION_STATS.md\n",
                stderr="",
            )
        if cmd[:2] == ["git", "commit"]:
            call_order.append("git_commit")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["git", "rev-parse", "--short"]:
            sha = "1111111" if "git_commit" not in call_order else "2222222"
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{sha}\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    fake_forge = MagicMock()
    monkeypatch.setattr(daemon_runner, "refresh_implementation_stats", fake_refresh)
    monkeypatch.setattr(daemon_runner, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(daemon_runner, "get_current_branch", lambda: "orchestack/0001-core")
    monkeypatch.setattr(daemon_runner, "execute_prompt_session", lambda **_kw: True)
    monkeypatch.setattr(daemon_runner, "verify_git_staging_safety", lambda: (True, []))
    monkeypatch.setattr(daemon_runner, "extract_latest_agent_summary", lambda *_a: "Updated")
    monkeypatch.setattr(daemon_runner, "_make_github_forge", lambda _gh: fake_forge)

    ok_fb = daemon_runner.address_pr_feedback(
        gh_bin="gh",
        agy_bin="agy",
        pr_number=5,
        pr_title="0001",
        branch_name="orchestack/0001-core",
        prompt_path=prompt_file,
        new_comments=[{"id": "c1", "author": "reviewer", "body": "Please tweak docstring"}],
    )
    assert ok_fb is True
    assert call_order == ["refresh_stats", "git_status", "git_commit"]

    call_order.clear()
    ok_ci = daemon_runner.address_ci_failure(
        gh_bin="gh",
        agy_bin="agy",
        pr_number=5,
        pr_title="0001",
        branch_name="orchestack/0001-core",
        prompt_path=prompt_file,
        run_info={"databaseId": 99, "workflowName": "CI"},
    )
    assert ok_ci is True
    assert call_order == ["refresh_stats", "git_status", "git_commit"]


def test_session_telemetry_report_script_scopes_by_repo_and_supports_reset_stats(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """scripts/session_telemetry_report.py isolates repo sessions and supports --reset-stats."""
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    report_script: Any = importlib.import_module("session_telemetry_report")

    repo = _setup_repo_with_phases(tmp_path)
    other_repo = tmp_path / "other_repo"
    (other_repo / "prompts" / "implemented").mkdir(parents=True)
    (other_repo / "prompts" / "implemented" / "0001-other-repo-feature.md").write_text(
        "# 0001\n", encoding="utf-8"
    )

    brain_dir = tmp_path / "brain"
    for cid, target_repo, slug, in_tok in (
        ("conv-target", repo, "0001-core-package-and-repo-config", 40_000),
        ("conv-other", other_repo, "0001-other-repo-feature", 900_000),
    ):
        t_dir = brain_dir / cid / ".system_generated" / "logs"
        t_dir.mkdir(parents=True)
        (t_dir / "transcript_full.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "step_index": 0,
                            "source": "USER",
                            "type": "USER_INPUT",
                            "created_at": "2026-12-04T00:00:00Z",
                            "content": (
                                f"[Repository: {target_repo.resolve()}]\n"
                                f"Implement prompts/queued/{slug}.md."
                            ),
                        }
                    ),
                    json.dumps(
                        {
                            "step_index": 1,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-04T00:02:00Z",
                            "content": "Done.",
                            "usage": {"input_tokens": in_tok, "output_tokens": 10_000},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    empty_dir = tmp_path / "_empty"
    monkeypatch.setattr(report_script, "REPO_ROOT", repo)
    monkeypatch.setattr(report_script, "CLI_BRAIN_DIR", brain_dir)
    monkeypatch.setattr(report_script, "IDE_BRAIN_DIR", empty_dir)
    monkeypatch.setattr(report_script, "CLI_SUMMARIES_DB", empty_dir / "none.db")
    monkeypatch.setattr(report_script, "IDE_SUMMARIES_DB", empty_dir / "none2.db")
    monkeypatch.setattr(report_script, "CLAUDE_PROJECTS_DIR", empty_dir)
    monkeypatch.setattr(report_script, "CODEX_SESSIONS_DIR", empty_dir)

    all_sessions, by_prompt = report_script.collect_telemetry_dataset()
    assert [s["conv_id"] for s in all_sessions] == ["conv-target"]
    assert list(by_prompt.keys()) == ["0001"]

    # Seed an artificially inflated stats row and verify --reset-stats replaces it with live data
    stats_file = repo / "docs" / "IMPLEMENTATION_STATS.md"
    inflated = SessionTelemetry(
        session_id="inflated",
        backend="agy",
        model="gemini",
        prompt_num="0001",
        prompt_slug="0001-core-package-and-repo-config",
        input_tokens=999_000,
        output_tokens=100_000,
        total_tokens=1_099_000,
        estimated_cost_usd=9.99,
        duration_seconds=3600.0,
    )
    update_implementation_stats(repo_root=repo, output_path=stats_file, report=[inflated])
    assert "1,099,000" in stats_file.read_text(encoding="utf-8")

    monkeypatch.setattr(
        "orchestack.telemetry.reporter.CLI_BRAIN_DIR",
        brain_dir,
    )
    monkeypatch.setattr(
        "orchestack.telemetry.reporter.IDE_BRAIN_DIR",
        empty_dir,
    )
    monkeypatch.setattr(
        "orchestack.telemetry.reporter.CLI_SUMMARIES_DB",
        empty_dir / "none.db",
    )
    monkeypatch.setattr(
        "orchestack.telemetry.reporter.IDE_SUMMARIES_DB",
        empty_dir / "none2.db",
    )
    monkeypatch.setattr(
        "orchestack.telemetry.reporter.DEFAULT_CLAUDE_PROJECTS_DIR",
        empty_dir,
    )
    monkeypatch.setattr(
        "orchestack.telemetry.reporter.DEFAULT_CODEX_SESSIONS_DIR",
        empty_dir,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["session_telemetry_report.py", "--repo", str(repo), "--reset-stats"],
    )
    report_script.main()

    reset_md = stats_file.read_text(encoding="utf-8")
    assert "1,099,000" not in reset_md
    assert "| `0001-core-package-and-repo-config` | `gemini` | 2m 0s | 40,000 |" in reset_md
