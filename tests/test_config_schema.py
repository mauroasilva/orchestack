# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""`.orchestack.toml` schema validation, `[repo]` path keys and the Phase 0000 schema (`D19`)."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

import pytest

from orchestack import cli
from orchestack.bootstrap import phase_0000_config_problems, scaffold_phase_0000_prompt
from orchestack.config import (
    RepoPaths,
    load_repo_config,
    load_repo_paths,
    normalize_repo_relative_path,
    render_orchestack_toml,
    validate_config_file,
)

# The `.orchestack.toml` a Phase 0000 agent wrote before the schema was in its prompt (A1).
A1_TOML = """\
[project]
name = "sample"
base_branch = "main"

[paths]
prompts_queued = "prompts/queued"
prompts_implemented = "prompts/implemented"
learnings = "docs/learnings"
protocol = "docs/PROTOCOL.md"
plan = "docs/PLAN.md"
brief = "docs/BRIEF.md"
pr_description = "docs/PR_DESCRIPTION.md"

[verify]
check_cmd = "make check"
"""

# Unread key -> the location each warning must name.
A1_EXPECTED_LOCATIONS: dict[tuple[str | None, str | None], str | None] = {
    ("project", "name"): None,
    ("project", "base_branch"): "[repo] base_branch",
    ("paths", "prompts_queued"): "[repo] queued_dir",
    ("paths", "prompts_implemented"): "[repo] implemented_dir",
    ("paths", "learnings"): "[repo] learnings_dir",
    ("paths", "protocol"): None,
    ("paths", "plan"): None,
    ("paths", "brief"): None,
    ("paths", "pr_description"): "[repo] pr_description_path",
    ("verify", "check_cmd"): "[dod] check_cmd",
}


@pytest.fixture(autouse=True)
def _no_orchestack_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("ORCHESTACK_"):
            monkeypatch.delenv(key, raising=False)


def _write_toml(repo: Path, text: str) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    path = repo / ".orchestack.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_a1_toml_reports_one_issue_per_unread_key_with_its_location(tmp_path: Path) -> None:
    config_file = _write_toml(tmp_path, A1_TOML)

    issues = validate_config_file(config_file)

    assert {(i.table, i.key) for i in issues} == set(A1_EXPECTED_LOCATIONS)
    assert len(issues) == len(A1_EXPECTED_LOCATIONS)
    for issue in issues:
        location = A1_EXPECTED_LOCATIONS[(issue.table, issue.key)]
        assert f"[{issue.table}] {issue.key} is not read" in issue.message
        if location is None:
            assert "no such setting" in issue.message
        else:
            assert f"move it to {location}" in issue.message
        assert str(config_file) in str(issue)


def test_a1_toml_is_loaded_with_issues_and_no_aliases(tmp_path: Path) -> None:
    _write_toml(tmp_path, A1_TOML)

    cfg = load_repo_config(repo_root=tmp_path, env={})

    assert len(cfg.config_issues) == len(A1_EXPECTED_LOCATIONS)
    # No aliases: `[project] base_branch` and `[verify] check_cmd` are not read.
    assert cfg.source_of("base_branch") != ".orchestack.toml ([repo] base_branch)"
    assert "project" not in cfg.source_of("base_branch")
    assert cfg.source_of("check_cmd") in {"auto-detected", "default"}


def test_doctor_fails_on_the_a1_toml(tmp_path: Path) -> None:
    _write_toml(tmp_path, A1_TOML)

    all_passed, checks = cli.run_doctor_checks(repo_root=tmp_path)

    assert all_passed is False
    toml_check = next(c for c in checks if c["name"] == "toml_config")
    assert toml_check["passed"] is False
    assert (
        "[project] base_branch is not read; move it to [repo] base_branch" in (toml_check["detail"])
    )
    assert "[verify] check_cmd is not read; move it to [dod] check_cmd" in toml_check["detail"]


def test_status_logs_a_warning_per_unread_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from typer.testing import CliRunner

    _write_toml(tmp_path, A1_TOML)
    with caplog.at_level("WARNING", logger="orchestack.cli"):
        result = CliRunner().invoke(cli.app, ["status", "--repo", str(tmp_path)])

    assert result.exit_code == 0, result.output
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    unread = [w for w in warnings if "is not read" in w]
    assert len(unread) == len(A1_EXPECTED_LOCATIONS)
    assert any(
        "[paths] prompts_queued is not read; move it to [repo] queued_dir" in w for w in unread
    )


def test_valid_repo_and_dod_file_produces_no_issues(tmp_path: Path) -> None:
    _write_toml(
        tmp_path,
        '[repo]\nbase_branch = "main"\nbranch_prefix = "orchestack"\n\n'
        '[dod]\ncheck_cmd = "make check"\nrequire_learnings = true\n',
    )

    cfg = load_repo_config(repo_root=tmp_path, env={})

    assert cfg.config_issues == []
    assert cfg.base_branch == "main"
    assert cfg.source_of("base_branch") == ".orchestack.toml ([repo] base_branch)"
    assert cfg.source_of("check_cmd") == ".orchestack.toml ([dod] check_cmd)"
    _, checks = cli.run_doctor_checks(repo_root=tmp_path)
    assert next(c for c in checks if c["name"] == "toml_config")["passed"] is True


def test_rendered_init_toml_is_valid_and_round_trips(tmp_path: Path) -> None:
    text = render_orchestack_toml(base_branch="trunk", check_cmd='pytest -k "not slow"')
    _write_toml(tmp_path, text)

    raw = tomllib.loads(text)
    assert set(raw) == {"repo", "dod", "forge", "agent"}
    cfg = load_repo_config(repo_root=tmp_path, env={})
    assert cfg.config_issues == []
    assert cfg.base_branch == "trunk"
    assert cfg.check_cmd == 'pytest -k "not slow"'
    assert cfg.session_timeout_minutes == 120


def test_non_default_repo_paths_are_honoured(tmp_path: Path) -> None:
    _write_toml(
        tmp_path,
        "[repo]\n"
        'base_branch = "main"\n'
        'queued_dir = "work/queue"\n'
        'implemented_dir = "work/done"\n'
        'learnings_dir = "notes/learned"\n'
        'pr_description_path = "notes/PR.md"\n'
        'daemon_dir = "state/daemon"\n',
    )

    cfg = load_repo_config(repo_root=tmp_path, env={})
    root = tmp_path.resolve()

    assert cfg.config_issues == []
    assert cfg.queued_dir == root / "work" / "queue"
    assert cfg.implemented_dir == root / "work" / "done"
    assert cfg.learnings_dir == root / "notes" / "learned"
    assert cfg.pr_description_path == root / "notes" / "PR.md"
    assert cfg.daemon_dir == root / "state" / "daemon"
    assert cfg.session_state_file.parent == root / "state" / "daemon"
    assert load_repo_paths(tmp_path) == RepoPaths(
        queued_dir="work/queue",
        implemented_dir="work/done",
        learnings_dir="notes/learned",
        pr_description_path="notes/PR.md",
        daemon_dir="state/daemon",
    )


def test_non_default_queue_is_read_by_status(tmp_path: Path) -> None:
    _write_toml(tmp_path, '[repo]\nbase_branch = "main"\nqueued_dir = "work/queue"\n')
    queue = tmp_path / "work" / "queue"
    queue.mkdir(parents=True)
    (queue / "0001-first.md").write_text("# 0001\n", encoding="utf-8")
    # A prompt in the default location must not be picked up.
    (tmp_path / "prompts" / "queued").mkdir(parents=True)
    (tmp_path / "prompts" / "queued" / "0002-stray.md").write_text("# 0002\n", encoding="utf-8")

    status = cli.collect_repo_status(repo_root=tmp_path)

    assert status["queued_prompts"] == ["0001-first.md"]


@pytest.mark.parametrize(
    ("value", "fragment"),
    [
        ("/etc/queue", "is absolute"),
        ("C:\\queue", "is absolute"),
        ("../outside", "points outside the repository"),
        ("prompts/../../outside", "points outside the repository"),
        (".", "is the repository root itself"),
        ("", "expected a path inside the repository"),
    ],
)
def test_absolute_or_escaping_paths_are_rejected(tmp_path: Path, value: str, fragment: str) -> None:
    with pytest.raises(ValueError, match="queued_dir") as excinfo:
        normalize_repo_relative_path(tmp_path, value, key="queued_dir", source="test")
    assert fragment in str(excinfo.value)


def test_escaping_path_in_toml_fails_load_naming_the_file(tmp_path: Path) -> None:
    config_file = _write_toml(tmp_path, '[repo]\nlearnings_dir = "../elsewhere"\n')

    with pytest.raises(ValueError) as excinfo:
        load_repo_config(repo_root=tmp_path, env={})

    message = str(excinfo.value)
    assert "learnings_dir" in message
    assert str(config_file) in message
    assert "[repo] learnings_dir" in message


def test_symlink_escaping_the_repo_is_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    (repo / "link").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="resolves outside the repository"):
        normalize_repo_relative_path(repo, "link/queue", key="queued_dir", source="test")


# --- Phase 0000 schema -------------------------------------------------------------------------


def test_phase_0000_prompt_contains_the_toml_schema(tmp_path: Path) -> None:
    (tmp_path / "prompts" / "queued").mkdir(parents=True)

    prompt = scaffold_phase_0000_prompt(tmp_path, base_branch="develop", branch_prefix="bot")
    text = prompt.read_text(encoding="utf-8")

    assert "## `.orchestack.toml` schema" in text
    schema = text.split("## `.orchestack.toml` schema", 1)[1].split("```toml", 1)[1]
    schema = schema.split("```", 1)[0]
    raw = tomllib.loads(schema)
    assert raw["repo"]["base_branch"] == "develop"
    assert raw["repo"]["branch_prefix"] == "bot"
    assert raw["agent"]["session_timeout_minutes"] == 120
    assert set(raw) == {"repo", "dod", "forge", "agent"}


def test_phase_0000_prompt_uses_configured_paths(tmp_path: Path) -> None:
    paths = RepoPaths(queued_dir="work/queue", implemented_dir="work/done")
    (tmp_path / "work" / "queue").mkdir(parents=True)

    prompt = scaffold_phase_0000_prompt(tmp_path, paths=paths)

    assert prompt.parent == tmp_path / "work" / "queue"
    text = prompt.read_text(encoding="utf-8")
    assert "work/queue" in text
    assert 'queued_dir = "work/queue"' in text


def test_phase_0000_config_problems_flags_unread_keys(tmp_path: Path) -> None:
    assert phase_0000_config_problems(tmp_path) is None

    _write_toml(tmp_path, A1_TOML)
    problems = phase_0000_config_problems(tmp_path)
    assert problems is not None
    assert "[project] base_branch is not read; move it to [repo] base_branch" in problems

    _write_toml(tmp_path, "[repo\nbroken")
    broken = phase_0000_config_problems(tmp_path)
    assert broken is not None
    assert "not valid TOML" in broken

    _write_toml(tmp_path, render_orchestack_toml(base_branch="main"))
    assert phase_0000_config_problems(tmp_path) is None


def test_invalid_agent_written_toml_fails_the_phase_0000_definition_of_done(
    tmp_path: Path,
) -> None:
    import importlib
    import sys

    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    daemon_runner = importlib.import_module("daemon_runner")
    name = "0000-bootstrap-plan-and-prompts.md"
    (tmp_path / "prompts" / "queued").mkdir(parents=True)
    implemented = tmp_path / "prompts" / "implemented"
    implemented.mkdir(parents=True)
    (implemented / name).write_text("# 0000\n", encoding="utf-8")
    _write_toml(tmp_path, A1_TOML)
    cfg = load_repo_config(repo_root=tmp_path, env={}, base_branch="main")

    ok, problems = daemon_runner.check_definition_of_done(
        tmp_path / "prompts" / "queued" / name, cfg
    )

    assert ok is False
    assert "[paths] prompts_queued is not read; move it to [repo] queued_dir" in problems

    # A file that follows the schema gets past this step (to the learnings check).
    _write_toml(tmp_path, render_orchestack_toml(base_branch="main"))
    ok, problems = daemon_runner.check_definition_of_done(
        tmp_path / "prompts" / "queued" / name, cfg
    )
    assert ok is False
    assert "Learnings file" in problems
