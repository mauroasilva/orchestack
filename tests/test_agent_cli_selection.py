# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Daemon startup resolves the selected agent's CLI and a backend-appropriate default model."""

from __future__ import annotations

import importlib
import logging
import sys
from pathlib import Path
from typing import Any

import pytest

from orchestack.config import load_repo_config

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
    "_LAST_BACKEND_SESSION_ID",
    "_LAST_BACKEND_RESPONSE",
    "_LAST_RECONCILE_OPENED_PR",
)


class _StopAfterSession(Exception):
    """Raised by the fake agent session so `main()` stops right after launching it."""


@pytest.fixture
def daemon_runner(monkeypatch: pytest.MonkeyPatch) -> Any:
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    module: Any = importlib.import_module("daemon_runner")
    for attr in _SNAPSHOT_ATTRS:
        monkeypatch.setattr(module, attr, getattr(module, attr))
    monkeypatch.setattr(module, "SAFE_BASELINE_ALLOW", list(module.SAFE_BASELINE_ALLOW))
    return module


def _forbid_agy(*_args: Any, **_kwargs: Any) -> str:
    raise AssertionError("get_agy_bin() must not be called for a non-agy backend")


def _fake_find_binary(found: dict[str, str]) -> Any:
    def _find(name: str, _extra: list[Path] | None = None) -> str | None:
        return found.get(name)

    return _find


def _make_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    queued = repo / "prompts" / "queued"
    queued.mkdir(parents=True)
    (repo / "prompts" / "implemented").mkdir(parents=True)
    (repo / "docs" / "learnings").mkdir(parents=True)
    prompt = queued / "0001-example.md"
    prompt.write_text("# 0001 — Example\n", encoding="utf-8")
    return repo, prompt


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("claude", "claude"),
        ("claudecode", "claude"),
        ("claude-code", "claude"),
        ("codex", "codex"),
        ("openai_codex", "codex"),
        ("agy", "agy"),
        ("gemini", "agy"),
        ("shell", "agy"),
    ],
)
def test_active_agent_backend_name_normalizes_aliases(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    configured: str,
    expected: str,
) -> None:
    cfg = load_repo_config(repo_root=tmp_path, agent_type=configured)
    monkeypatch.setattr(daemon_runner, "ACTIVE_CONFIG", cfg)
    assert daemon_runner.active_agent_backend_name() == expected


def test_active_agent_backend_name_defaults_to_agy_without_config(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(daemon_runner, "ACTIVE_CONFIG", None)
    assert daemon_runner.active_agent_backend_name() == "agy"


@pytest.mark.parametrize("backend", ["claude", "codex"])
def test_get_agent_bin_finds_backend_cli_without_agy(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    monkeypatch.setattr(daemon_runner, "get_agy_bin", _forbid_agy)
    monkeypatch.setattr(
        daemon_runner, "find_binary", _fake_find_binary({backend: f"/fake/bin/{backend}"})
    )
    assert daemon_runner.get_agent_bin(backend) == f"/fake/bin/{backend}"


def test_get_agent_bin_exits_with_install_hint_when_cli_missing(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(daemon_runner, "get_agy_bin", _forbid_agy)
    monkeypatch.setattr(daemon_runner, "find_binary", _fake_find_binary({}))
    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit):
        daemon_runner.get_agent_bin("claude")
    assert "Agent CLI ('claude') not found" in caplog.text
    assert "@anthropic-ai/claude-code" in caplog.text


def test_get_agent_bin_keeps_agy_lookup_for_agy(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(daemon_runner, "get_agy_bin", lambda: "/fake/bin/agy")
    assert daemon_runner.get_agent_bin("agy") == "/fake/bin/agy"


def _patch_main_startup(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    prompt: Path,
    calls: list[dict[str, Any]],
) -> None:
    def fake_execute(agy_bin: str, prompt_path: Path, **kwargs: Any) -> bool:
        calls.append({"agy_bin": agy_bin, "prompt_path": prompt_path, **kwargs})
        raise _StopAfterSession

    monkeypatch.setattr(daemon_runner, "get_gh_bin", lambda: "gh")
    monkeypatch.setattr(daemon_runner, "initialize_baseline_permissions", lambda: None)
    monkeypatch.setattr(daemon_runner, "get_open_prs", lambda *_a, **_kw: [])
    monkeypatch.setattr(daemon_runner, "reconcile_startup_branch", lambda _gh: ("main", None, None))
    monkeypatch.setattr(daemon_runner, "wait_for_pr_merge", lambda *_a, **_kw: 0.0)
    monkeypatch.setattr(daemon_runner, "update_main", lambda *_a, **_kw: None)
    monkeypatch.setattr(daemon_runner, "get_next_prompt", lambda: prompt)
    monkeypatch.setattr(daemon_runner, "get_current_branch", lambda: "main")
    monkeypatch.setattr(
        daemon_runner, "setup_prompt_branch", lambda *_a, **_kw: "orchestack/0001-example"
    )
    monkeypatch.setattr(daemon_runner, "execute_prompt_session", fake_execute)


def test_main_with_agent_claude_uses_claude_cli_and_its_default_model(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, prompt = _make_repo(tmp_path)
    calls: list[dict[str, Any]] = []
    _patch_main_startup(daemon_runner, monkeypatch, prompt, calls)
    monkeypatch.setattr(daemon_runner, "get_agy_bin", _forbid_agy)
    monkeypatch.setattr(
        daemon_runner, "find_binary", _fake_find_binary({"claude": "/fake/bin/claude"})
    )
    monkeypatch.setattr(
        sys, "argv", ["daemon_runner.py", "--repo", str(repo), "--agent", "claude", "--once"]
    )

    with pytest.raises(_StopAfterSession):
        daemon_runner.main()

    assert len(calls) == 1
    assert calls[0]["agy_bin"] == "/fake/bin/claude"
    assert calls[0]["prompt_path"] == prompt
    assert calls[0]["model"] is None


def test_main_with_agent_claude_passes_explicit_model(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, prompt = _make_repo(tmp_path)
    calls: list[dict[str, Any]] = []
    _patch_main_startup(daemon_runner, monkeypatch, prompt, calls)
    monkeypatch.setattr(daemon_runner, "get_agy_bin", _forbid_agy)
    monkeypatch.setattr(
        daemon_runner, "find_binary", _fake_find_binary({"claude": "/fake/bin/claude"})
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "daemon_runner.py",
            "--repo",
            str(repo),
            "--agent",
            "claude",
            "--model",
            "claude-opus-5-5",
            "--once",
        ],
    )

    with pytest.raises(_StopAfterSession):
        daemon_runner.main()

    assert calls[0]["model"] == "claude-opus-5-5"


def test_main_with_agy_uses_agy_cli_and_its_own_default_model(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, prompt = _make_repo(tmp_path)
    calls: list[dict[str, Any]] = []
    _patch_main_startup(daemon_runner, monkeypatch, prompt, calls)
    monkeypatch.setattr(daemon_runner, "get_agy_bin", lambda: "/fake/bin/agy")
    monkeypatch.setattr(
        sys, "argv", ["daemon_runner.py", "--repo", str(repo), "--agent", "agy", "--once"]
    )

    with pytest.raises(_StopAfterSession):
        daemon_runner.main()

    assert calls[0]["agy_bin"] == "/fake/bin/agy"
    assert calls[0]["model"] is None


@pytest.mark.parametrize("backend", ["agy", "claude", "codex"])
def test_main_uses_model_from_orchestack_toml(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str
) -> None:
    repo, prompt = _make_repo(tmp_path)
    (repo / ".orchestack.toml").write_text(
        f'[agent]\nbackend = "{backend}"\nmodel = "configured-model"\n', encoding="utf-8"
    )
    calls: list[dict[str, Any]] = []
    _patch_main_startup(daemon_runner, monkeypatch, prompt, calls)
    monkeypatch.setattr(daemon_runner, "get_agy_bin", lambda: "/fake/bin/agy")
    monkeypatch.setattr(
        daemon_runner,
        "find_binary",
        _fake_find_binary({"claude": "/fake/bin/claude", "codex": "/fake/bin/codex"}),
    )
    monkeypatch.setattr(sys, "argv", ["daemon_runner.py", "--repo", str(repo), "--once"])

    with pytest.raises(_StopAfterSession):
        daemon_runner.main()

    assert calls[0]["agy_bin"] == f"/fake/bin/{backend}"
    assert calls[0]["model"] == "configured-model"


def test_antigravity_agent_defaults_to_cli_model() -> None:
    from orchestack.agents.antigravity import AntigravityAgent

    assert AntigravityAgent().model is None


def test_dry_run_reports_selected_backend(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo, prompt = _make_repo(tmp_path)
    monkeypatch.setattr(daemon_runner, "get_gh_bin", lambda: "gh")
    monkeypatch.setattr(daemon_runner, "get_open_prs", lambda *_a, **_kw: [])
    monkeypatch.setattr(daemon_runner, "get_next_prompt", lambda: prompt)
    monkeypatch.setattr(daemon_runner, "get_current_branch", lambda: "main")
    monkeypatch.setattr(
        sys,
        "argv",
        ["daemon_runner.py", "--repo", str(repo), "--agent", "claude", "--dry-run", "--once"],
    )

    with caplog.at_level(logging.INFO):
        daemon_runner.main()

    assert "Agent backend     : claude" in caplog.text
    assert "Model             : (CLI default)" in caplog.text
    assert "Would execute prompt '0001-example.md' with claude" in caplog.text
    assert "gemini" not in caplog.text


def test_dry_run_with_agy_does_not_force_a_model(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo, prompt = _make_repo(tmp_path)
    monkeypatch.setattr(daemon_runner, "get_gh_bin", lambda: "gh")
    monkeypatch.setattr(daemon_runner, "get_open_prs", lambda *_a, **_kw: [])
    monkeypatch.setattr(daemon_runner, "get_next_prompt", lambda: prompt)
    monkeypatch.setattr(daemon_runner, "get_current_branch", lambda: "main")
    monkeypatch.setattr(
        sys,
        "argv",
        ["daemon_runner.py", "--repo", str(repo), "--agent", "agy", "--dry-run", "--once"],
    )

    with caplog.at_level(logging.INFO):
        daemon_runner.main()

    assert "Model             : (CLI default)" in caplog.text
    assert "with agy (--sandbox)" in caplog.text
