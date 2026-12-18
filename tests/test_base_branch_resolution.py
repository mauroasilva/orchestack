# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Safe base-branch resolution with a temporary repository and a bare `origin` (`D19`)."""

from __future__ import annotations

import importlib
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from orchestack import cli
from orchestack.config import detect_base_branch_details, load_repo_config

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
)


class _Synced(Exception):
    """Raised by the fake startup reconciliation: the run got past the base-branch check."""


@pytest.fixture(autouse=True)
def _no_orchestack_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("ORCHESTACK_"):
            monkeypatch.delenv(key, raising=False)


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


def _repo_with_origin(tmp_path: Path, origin_head: str) -> Path:
    """A clone whose `origin` has `main` and `feature/x`, with `origin/HEAD` -> `origin_head`."""
    seed = tmp_path / "seed"
    origin = tmp_path / "origin.git"
    clone = tmp_path / "repo"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("seed\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-q", "origin", "main")
    _git(seed, "checkout", "-q", "-b", "feature/x")
    _git(seed, "push", "-q", "origin", "feature/x")
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _git(clone, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{origin_head}")
    return clone


@pytest.fixture
def ambiguous_repo(tmp_path: Path) -> Path:
    return _repo_with_origin(tmp_path, "feature/x")


@pytest.fixture
def daemon_runner(monkeypatch: pytest.MonkeyPatch) -> Any:
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    module: Any = importlib.import_module("daemon_runner")
    for attr in _SNAPSHOT_ATTRS:
        monkeypatch.setattr(module, attr, getattr(module, attr))
    return module


def _patch_daemon_startup(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, calls: list[str]
) -> None:
    def record(name: str) -> Any:
        def _fn(*_a: Any, **_kw: Any) -> Any:
            calls.append(name)
            raise _Synced(name)

        return _fn

    monkeypatch.setattr(daemon_runner, "get_gh_bin", lambda: "gh")
    monkeypatch.setattr(daemon_runner, "get_agent_bin", lambda _name: "/fake/bin/claude")
    monkeypatch.setattr(daemon_runner, "initialize_baseline_permissions", lambda: None)
    monkeypatch.setattr(daemon_runner, "get_open_prs", lambda *_a, **_kw: [])
    monkeypatch.setattr(daemon_runner, "reconcile_startup_branch", record("reconcile"))
    monkeypatch.setattr(daemon_runner, "update_main", record("update_main"))
    monkeypatch.setattr(daemon_runner, "wait_for_pr_merge", record("wait_for_pr_merge"))


# --- detection ---------------------------------------------------------------------------------


def test_feature_origin_head_with_origin_main_is_ambiguous(ambiguous_repo: Path) -> None:
    detection = detect_base_branch_details(ambiguous_repo)
    assert detection.branch == "feature/x"
    assert detection.source == "origin/HEAD"
    assert detection.is_ambiguous

    cfg = load_repo_config(repo_root=ambiguous_repo, env={})
    assert cfg.base_branch_ambiguity is not None
    message = cfg.base_branch_ambiguity.message()
    assert "'feature/x'" in message
    assert "origin/main" in message
    assert "--base-branch" in message


def test_origin_head_main_is_unchanged(tmp_path: Path) -> None:
    repo = _repo_with_origin(tmp_path, "main")

    cfg = load_repo_config(repo_root=repo, env={})

    assert cfg.base_branch == "main"
    assert cfg.source_of("base_branch") == "origin/HEAD"
    assert cfg.base_branch_ambiguity is None


@pytest.mark.parametrize("how", ["cli", "toml"])
def test_explicit_base_branch_resolves_the_ambiguity(ambiguous_repo: Path, how: str) -> None:
    if how == "toml":
        (ambiguous_repo / ".orchestack.toml").write_text(
            '[repo]\nbase_branch = "main"\n', encoding="utf-8"
        )
        cfg = load_repo_config(repo_root=ambiguous_repo, env={})
        assert cfg.source_of("base_branch") == ".orchestack.toml ([repo] base_branch)"
    else:
        cfg = load_repo_config(repo_root=ambiguous_repo, base_branch="main", env={})
        assert cfg.source_of("base_branch") == "CLI flag (--base-branch)"
    assert cfg.base_branch == "main"
    assert cfg.base_branch_ambiguity is None

    _, checks = cli.run_doctor_checks(
        repo_root=ambiguous_repo, base_branch_override="main" if how == "cli" else None
    )
    base_check = next(c for c in checks if c["name"] == "base_branch")
    assert base_check["passed"] is True


# --- status / doctor / init --------------------------------------------------------------------


def test_status_and_doctor_report_the_ambiguity(
    ambiguous_repo: Path, caplog: pytest.LogCaptureFixture
) -> None:
    status = cli.collect_repo_status(repo_root=ambiguous_repo)
    assert status["base_branch"] == "feature/x"
    assert status["setting_sources"]["base_branch"] == "origin/HEAD"
    assert "origin/main" in status["base_branch_ambiguity"]

    with caplog.at_level(logging.WARNING, logger="orchestack.cli"):
        result = CliRunner().invoke(cli.app, ["status", "--repo", str(ambiguous_repo)])
    assert result.exit_code == 0, result.output
    assert "Base branch     : feature/x (from origin/HEAD)" in result.output
    assert "AMBIGUOUS" in result.output
    assert any("Refusing to guess the base branch" in r.getMessage() for r in caplog.records)

    all_passed, checks = cli.run_doctor_checks(repo_root=ambiguous_repo)
    assert all_passed is False
    base_check = next(c for c in checks if c["name"] == "base_branch")
    assert base_check["passed"] is False
    assert "origin/main" in base_check["detail"]

    doctor = CliRunner().invoke(cli.app, ["doctor", "--repo", str(ambiguous_repo)])
    assert doctor.exit_code != 0


def test_init_refuses_to_write_a_guessed_base_branch(ambiguous_repo: Path) -> None:
    with pytest.raises(ValueError, match="--base-branch") as excinfo:
        cli.init_repository(ambiguous_repo)
    assert "feature/x" in str(excinfo.value)
    assert not (ambiguous_repo / ".orchestack.toml").exists()

    result = CliRunner().invoke(cli.app, ["init", "--repo", str(ambiguous_repo)])
    assert result.exit_code != 0
    assert not (ambiguous_repo / ".orchestack.toml").exists()

    cli.init_repository(ambiguous_repo, base_branch="main")
    text = (ambiguous_repo / ".orchestack.toml").read_text(encoding="utf-8")
    assert 'base_branch = "main"' in text
    assert "feature/x" not in text


# --- run ---------------------------------------------------------------------------------------


def test_run_stops_before_syncing_on_an_ambiguous_base(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    ambiguous_repo: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[str] = []
    _patch_daemon_startup(daemon_runner, monkeypatch, calls)
    monkeypatch.setattr(
        sys,
        "argv",
        ["daemon_runner.py", "--repo", str(ambiguous_repo), "--agent", "claude", "--once"],
    )

    with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as excinfo:
        daemon_runner.main()

    assert excinfo.value.code == 1
    assert calls == []
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("'feature/x'" in e and "origin/main" in e for e in errors)
    assert "Base branch       : feature/x (from origin/HEAD)" in caplog.text


@pytest.mark.parametrize("how", ["cli", "toml"])
def test_run_proceeds_against_main_when_it_is_named(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    ambiguous_repo: Path,
    caplog: pytest.LogCaptureFixture,
    how: str,
) -> None:
    calls: list[str] = []
    _patch_daemon_startup(daemon_runner, monkeypatch, calls)
    argv = ["daemon_runner.py", "--repo", str(ambiguous_repo), "--agent", "claude", "--once"]
    if how == "cli":
        argv += ["--base-branch", "main"]
        expected_source = "CLI flag (--base-branch)"
    else:
        (ambiguous_repo / ".orchestack.toml").write_text(
            '[repo]\nbase_branch = "main"\n', encoding="utf-8"
        )
        expected_source = ".orchestack.toml ([repo] base_branch)"
    monkeypatch.setattr(sys, "argv", argv)

    with caplog.at_level(logging.INFO), pytest.raises(_Synced):
        daemon_runner.main()

    assert calls == ["reconcile"]
    assert daemon_runner.BASE_BRANCH == "main"
    assert f"Base branch       : main (from {expected_source})" in caplog.text
    assert "Branch prefix     : orchestack (from default)" in caplog.text
    assert "Check command     :" in caplog.text
    assert "Session timeout   : 120 min (from default)" in caplog.text


def test_dry_run_only_warns_about_an_ambiguous_base(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    ambiguous_repo: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[str] = []
    _patch_daemon_startup(daemon_runner, monkeypatch, calls)
    monkeypatch.setattr(daemon_runner, "get_next_prompt", lambda: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "daemon_runner.py",
            "--repo",
            str(ambiguous_repo),
            "--agent",
            "claude",
            "--once",
            "--dry-run",
        ],
    )

    with caplog.at_level(logging.WARNING):
        try:
            daemon_runner.main()
        except SystemExit as exc:
            assert exc.code in (0, None)

    assert "update_main" not in calls
    assert any(
        "[DRY-RUN]" in r.getMessage() and "feature/x" in r.getMessage() for r in caplog.records
    )
