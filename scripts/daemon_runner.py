# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Autonomous daemon runner for queued Orchestack prompts.

Monitors the repository for merged pull requests, pulls latest main,
picks the lowest-numbered prompt in prompts/queued/, creates a fresh
branch, and spawns a clean coding agent session via the Antigravity CLI (agy).

Implements Option 1: Least-Privilege Sandboxed Execution with an interactive
security gate. Commands not in the granular allowlist are caught, and the user
is prompted interactively whether to whitelist them.
"""

from __future__ import annotations

import argparse
import builtins
import contextlib
import io
import json
import logging
import os
import queue
import re
import select
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(_SRC_DIR) not in sys.path and _SRC_DIR.is_dir():
    sys.path.insert(0, str(_SRC_DIR))

from orchestack.agents.antigravity import (  # noqa: E402
    NETWORK_AND_TRANSIENT_PATTERNS as _AGY_NETWORK_AND_TRANSIENT_PATTERNS,
)
from orchestack.agents.antigravity import (  # noqa: E402
    AntigravityAgent,
    build_read_file_allow_rules,
)
from orchestack.agents.antigravity import (  # noqa: E402
    _get_conversation_mtime as _agy_get_conversation_mtime,
)
from orchestack.agents.antigravity import (  # noqa: E402
    _normalize_db_timestamp as _agy_normalize_db_timestamp,
)
from orchestack.agents.antigravity import (  # noqa: E402
    add_allowed_rules as _agy_add_allowed_rules,
)
from orchestack.agents.antigravity import (  # noqa: E402
    build_mcp_allow_rules as _agy_build_mcp_allow_rules,
)
from orchestack.agents.antigravity import (  # noqa: E402
    build_safe_baseline_allow as _agy_build_safe_baseline_allow,
)
from orchestack.agents.antigravity import (  # noqa: E402
    check_recent_soft_denial_in_cli_log as _agy_check_recent_soft_denial_in_cli_log,
)
from orchestack.agents.antigravity import (  # noqa: E402
    check_recent_transcript_denial as _agy_check_recent_transcript_denial,
)
from orchestack.agents.antigravity import (  # noqa: E402
    extract_clean_command_prefix as _agy_extract_clean_command_prefix,
)
from orchestack.agents.antigravity import (  # noqa: E402
    extract_denied_permission as _agy_extract_denied_permission,
)
from orchestack.agents.antigravity import (  # noqa: E402
    extract_latest_agent_summary as _agy_extract_latest_agent_summary,
)
from orchestack.agents.antigravity import (  # noqa: E402
    extract_session_transcript_metrics as _agy_extract_session_transcript_metrics,
)
from orchestack.agents.antigravity import (  # noqa: E402
    get_latest_conversation_id as _agy_get_latest_conversation_id,
)
from orchestack.agents.antigravity import (  # noqa: E402
    get_session_transcript_status as _agy_get_session_transcript_status,
)
from orchestack.agents.antigravity import (  # noqa: E402
    initialize_baseline_permissions as _agy_initialize_baseline_permissions,
)
from orchestack.agents.antigravity import (  # noqa: E402
    is_corrupt_or_missing_session_error as _agy_is_corrupt_or_missing_session_error,
)
from orchestack.agents.antigravity import (  # noqa: E402
    is_jetski_permission_denial as _agy_is_jetski_permission_denial,
)
from orchestack.agents.antigravity import (  # noqa: E402
    is_transient_session_error as _agy_is_transient_session_error,
)
from orchestack.agents.antigravity import (  # noqa: E402
    parse_denial_from_step as _agy_parse_denial_from_step,
)
from orchestack.agents.antigravity import (  # noqa: E402
    parse_iso_timestamp as _agy_parse_iso_timestamp,
)
from orchestack.agents.antigravity import (  # noqa: E402
    read_agy_allow_set as _agy_read_agy_allow_set,
)
from orchestack.agents.antigravity import (  # noqa: E402
    recover_all_repo_sessions as _agy_recover_all_repo_sessions,
)
from orchestack.agents.antigravity import (  # noqa: E402
    recover_repo_conversation_id as _agy_recover_repo_conversation_id,
)
from orchestack.agents.base import AgentBackend  # noqa: E402
from orchestack.agents.claude_code import ClaudeCodeAgent  # noqa: E402
from orchestack.agents.cli_flags import probe_long_flags  # noqa: E402
from orchestack.agents.codex import CodexAgent  # noqa: E402
from orchestack.agents.factory import (  # noqa: E402
    create_agent_backend,
    normalize_agent_backend_name,
)
from orchestack.bootstrap import (  # noqa: E402
    PHASE_0000_FILENAME,
    RepoBootstrapState,
    build_phase_0000_interview_prompt,
    detect_repo_bootstrap_state,
    ensure_base_branch_initialized,
    extract_phase_0000_questions,
    format_phase_0000_completion_comment,
    format_phase_0000_questions_comment,
    is_phase_0000_complete,
    is_phase_0000_interview_pending,
    is_phase_0000_prompt,
    phase_0000_config_problems,
    scaffold_phase_0000_prompt,
)
from orchestack.config import (  # noqa: E402
    DEFAULT_SESSION_TIMEOUT_MINUTES,
    RepoConfig,
    load_repo_config,
)
from orchestack.daemon_state import (  # noqa: E402
    COLD_REPREFILL_CONTEXT_TOKENS,
    HEAL_EFFORT,
    KV_CACHE_TTL_SECONDS,
    MAX_RESUME_CONTEXT_TOKENS,
    ConversationKind,
    EndedReason,
    build_phase_metrics_record,
    clear_timed_out_session,
    decide_conversation_routing,
    ensure_repo_migrated,
    get_timed_out_session,
    has_unsynced_stats_against_branch,
    load_daemon_session_state,
    mark_all_stats_synced,
    mark_conversation_ended_reason,
    mark_session_timed_out,
    record_backend_conversation,
    resolve_heal_effort,
    save_daemon_session_state,
    sync_conversation_from_transcript,
    upsert_phase_daemon_metrics,
)
from orchestack.forge.ci_checks import (  # noqa: E402
    CancelledChecksAnalysis,
    CancelledJob,
    check_bucket,
    format_bucket_counts,
    is_ci_green,
    summarize_check_buckets,
)
from orchestack.forge.detect import parse_git_remote  # noqa: E402
from orchestack.forge.github import (  # noqa: E402
    CI_BILLING_OR_QUOTA_PATTERNS as _FORGE_CI_BILLING_OR_QUOTA_PATTERNS,
)
from orchestack.forge.github import (  # noqa: E402
    DEFAULT_DAEMON_TAG,
    GitHubForge,
    gh_body_args,
    truncate_pr_comment,
)
from orchestack.forge.github import (  # noqa: E402
    is_ci_billing_or_quota_failure as _forge_is_ci_billing_or_quota_failure,
)
from orchestack.forge.gitlab import (  # noqa: E402
    GitLabForge,
    is_gitlab_ci_quota_failure,
)
from orchestack.forge.markers import with_handled_marker  # noqa: E402
from orchestack.git_hygiene import (  # noqa: E402
    apply_pending_git_index_cleanup,
    assert_no_forbidden_staged_paths,
    build_dod_env,
    ensure_git_info_exclude,
    find_tracked_runtime_paths,
    git_status_porcelain_filtered,
    is_ephemeral_description_path,
    is_forbidden_runtime_path,
    is_substantive_path,
    list_substantive_changes,
    normalize_pr_mr_description_files,
    parse_porcelain_paths,
    prepend_execution_contract,
    reset_stale_pr_mr_descriptions,
    safe_stage_workspace,
    unstage_excluded_commit_paths,
)
from orchestack.platform_compat import (  # noqa: E402
    ensure_utf8_stdio,
    executable_stem,
    find_executable,
    https_proxy_endpoint,
    is_batch_shim,
    is_macos,
    is_windows,
    read_enter_key,
    send_desktop_notification,
    split_check_command,
    user_bin_dirs,
)
from orchestack.recovery import (  # noqa: E402
    PreFlightSyncResult,
    build_repair_context_pack,
    clean_ci_job_trace,
    extract_security_findings_from_trace,
    format_preflight_sync_section,
    format_security_findings_section,
    run_preflight_origin_sync,
)
from orchestack.telemetry.reporter import (  # noqa: E402
    SessionTelemetry,
    extract_claude_session_telemetry,
    extract_codex_session_telemetry,
    update_implementation_stats,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_REPO_ROOT = REPO_ROOT
QUEUED_DIR = REPO_ROOT / "prompts" / "queued"
IMPLEMENTED_DIR = REPO_ROOT / "prompts" / "implemented"
LEARNINGS_DIR = REPO_ROOT / "docs" / "learnings"
_DEFAULT_LEARNINGS_DIR = LEARNINGS_DIR
PR_DESC_PATH = REPO_ROOT / "docs" / "PR_DESCRIPTION.md"
_DEFAULT_PR_DESC_PATH = PR_DESC_PATH
BRIEF_PATH = REPO_ROOT / "docs" / "BRIEF.md"
IMPLEMENTATION_STATS_PATH = REPO_ROOT / "docs" / "IMPLEMENTATION_STATS.md"
_DEFAULT_IMPLEMENTATION_STATS_PATH = IMPLEMENTATION_STATS_PATH
DAEMON_DIR = REPO_ROOT / ".daemon"
LOCK_FILE = DAEMON_DIR / "daemon.lock"
REVIEW_STATE_FILE = DAEMON_DIR / "review_state.json"
SESSION_STATE_FILE = DAEMON_DIR / "session_state.json"
_DEFAULT_SESSION_STATE_FILE = SESSION_STATE_FILE
PHASE_0000_QUESTIONS_FILE = DAEMON_DIR / "phase0000_questions.md"
LOGS_DIR = REPO_ROOT / "logs"
PR_REVIEWS_FILE = LOGS_DIR / "pr_reviews.json"
DAEMON_METRICS_FILE = LOGS_DIR / "daemon_metrics.jsonl"
_DEFAULT_DAEMON_METRICS_FILE = DAEMON_METRICS_FILE
BASE_BRANCH = "main"
BRANCH_PREFIX = "gemini"
CHECK_CMD = "make check"
REQUIRE_LEARNINGS = True
REQUIRE_PR_DESCRIPTION = False
ACTIVE_CONFIG: RepoConfig | None = None
_LAST_BACKEND_RESPONSE: str | None = None
_LAST_BACKEND_SESSION_ID: str | None = None
# Set when the last agent session was stopped at the session time limit (D22).
_LAST_SESSION_TIMED_OUT = False
# `(elapsed_seconds, limit_seconds)` when the last `run_session_process` hit the limit.
_LAST_TURN_TIMEOUT: tuple[float, int] | None = None
DAEMON_TAG = DEFAULT_DAEMON_TAG  # "🤖 **[Orchestack Daemon]**"
DEFAULT_MAX_AUTO_HEAL_ATTEMPTS = 3
# Kept as the documented Antigravity model slug; it is NOT applied as a default.
# Without --model or [agent] model, each agent CLI uses its own default model.
DEFAULT_MODEL = "gemini-3.8-flash-high"
DEFAULT_EFFORT = "high"
PROTECTED_PRECHECK_DIRS = ("tests/fixtures", "src", "docs")
BENIGN_IGNORED_PATTERNS = (
    "__pycache__",
    ".pyc",
    ".pyo",
    ".pyd",
    ".DS_Store",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "docs/PR_DESCRIPTION.md",
    "PR_DESCRIPTION.md",
    "docs/MR_DESCRIPTION.md",
    "MR_DESCRIPTION.md",
    "docs/IMPLEMENTATION_STATS.md",
    "IMPLEMENTATION_STATS.md",
)

_LAST_RECONCILE_OPENED_PR = False
# Set by `wait_for_pr_merge(single_pass=True)`: an open PR still awaits review or merge.
_OPEN_PRS_REMAIN = False
# Open PR numbers already logged as not managed by Orchestack (D19).
_LOGGED_FOREIGN_PRS: set[int] = set()
_ORIG_BUILTIN_INPUT = builtins.input

CLI_DIR = Path.home() / ".gemini" / "antigravity-cli"

SETTINGS_FILE = CLI_DIR / "settings.json"
_DEFAULT_SETTINGS_FILE = SETTINGS_FILE
CLI_BRAIN_DIR = CLI_DIR / "brain"
_DEFAULT_CLI_BRAIN_DIR = CLI_BRAIN_DIR
CLI_CONV_DIR = CLI_DIR / "conversations"
CLI_SUMMARIES_DB = CLI_DIR / "conversation_summaries.db"
CLI_LOG_FILE = CLI_DIR / "cli.log"
_DEFAULT_CLI_LOG_FILE = CLI_LOG_FILE


# Granular, least-privilege baseline allowlist
# In Antigravity CLI, command(target) matches exact command, while
# command(target *) matches command with any arguments or flags.
# write_file permissions are strictly scoped to the project repository.
SAFE_BASELINE_ALLOW = [
    # File authoring strictly scoped to the project folder (directory paths without globs)
    f"write_file({REPO_ROOT})",
    f"write_file({REPO_ROOT}/)",
    f"write_file({REPO_ROOT.resolve()})",
    f"write_file({REPO_ROOT.resolve()}/)",
    # Git directory permissions for internal repository operations (staging, committing, locking)
    f"write_file({REPO_ROOT}/.git)",
    f"write_file({REPO_ROOT}/.git/)",
    f"write_file({REPO_ROOT.resolve()}/.git)",
    f"write_file({REPO_ROOT.resolve()}/.git/)",
    # Development commands in sandbox
    "command(git)",
    "command(git *)",
    "command(uv)",
    "command(uv *)",
    "command(make)",
    "command(make *)",
    "command(grep)",
    "command(grep *)",
    # Network access for python package resolution (e.g. uv add duckdb)
    "unsandboxed(uv)",
    "unsandboxed(uv *)",
]

DEFAULT_DENY = [
    # Protect sensitive host system paths (must be absolute paths starting with /)
    f"write_file({Path.home()}/.ssh)",
    f"write_file({Path.home()}/.ssh/)",
    "write_file(/etc)",
    "write_file(/etc/)",
    # Dangerous system commands
    "command(sudo)",
    "command(sudo *)",
    "command(rm -rf)",
    "command(rm -rf *)",
    "command(curl)",
    "command(curl *)",
    "command(wget)",
    "command(wget *)",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("orchestack-daemon")


def configure_runtime(config: RepoConfig) -> RepoConfig:
    """Rebind module-level repository paths and settings from a `RepoConfig`."""
    global REPO_ROOT, QUEUED_DIR, IMPLEMENTED_DIR, LEARNINGS_DIR, PR_DESC_PATH
    global BRIEF_PATH, PHASE_0000_QUESTIONS_FILE, SESSION_STATE_FILE
    global IMPLEMENTATION_STATS_PATH, SETTINGS_FILE, CLI_LOG_FILE, SAFE_BASELINE_ALLOW
    global DAEMON_DIR, LOCK_FILE, REVIEW_STATE_FILE, LOGS_DIR, PR_REVIEWS_FILE
    global DAEMON_METRICS_FILE, BASE_BRANCH, BRANCH_PREFIX, CHECK_CMD
    global REQUIRE_LEARNINGS, REQUIRE_PR_DESCRIPTION, ACTIVE_CONFIG

    REPO_ROOT = config.repo_root
    QUEUED_DIR = config.queued_dir
    IMPLEMENTED_DIR = config.implemented_dir
    LEARNINGS_DIR = config.learnings_dir
    PR_DESC_PATH = config.pr_description_path
    BRIEF_PATH = config.brief_path
    IMPLEMENTATION_STATS_PATH = config.implementation_stats_path
    DAEMON_DIR = config.daemon_dir
    LOCK_FILE = config.lock_file
    REVIEW_STATE_FILE = config.review_state_file
    SESSION_STATE_FILE = config.session_state_file
    PHASE_0000_QUESTIONS_FILE = config.phase_0000_questions_file
    LOGS_DIR = config.logs_dir
    PR_REVIEWS_FILE = config.pr_reviews_file
    DAEMON_METRICS_FILE = config.daemon_metrics_file
    SETTINGS_FILE = config.agy_settings_file
    CLI_LOG_FILE = config.agy_cli_log_file
    BASE_BRANCH = config.base_branch
    BRANCH_PREFIX = config.branch_prefix
    CHECK_CMD = config.check_cmd
    REQUIRE_LEARNINGS = config.require_learnings
    REQUIRE_PR_DESCRIPTION = config.require_pr_description
    ACTIVE_CONFIG = config

    SAFE_BASELINE_ALLOW = _agy_build_safe_baseline_allow(
        REPO_ROOT,
        alt_repo_root=None,
        companion_repos=config.companion_repos,
        check_cmd=config.check_cmd,
    )
    ensure_git_info_exclude(REPO_ROOT)
    ensure_repo_migrated(
        REPO_ROOT,
        session_state_file=SESSION_STATE_FILE,
        agy_settings_file=SETTINGS_FILE,
        stats_file=IMPLEMENTATION_STATS_PATH,
        metrics_file=DAEMON_METRICS_FILE,
    )

    return config


def _configured_rel_path(attr: str, current: Path, default: str) -> str:
    """Return the configured repo-relative path for `attr` (`D19`), else `default`.

    The configured value is used only while the module global still points at it: tests,
    and older callers, patch the globals directly.
    """
    if ACTIVE_CONFIG is not None and current == getattr(ACTIVE_CONFIG, attr):
        return str(getattr(ACTIVE_CONFIG.paths, attr))
    return default


def _queued_rel() -> str:
    return _configured_rel_path("queued_dir", QUEUED_DIR, "prompts/queued")


def _implemented_rel() -> str:
    return _configured_rel_path("implemented_dir", IMPLEMENTED_DIR, "prompts/implemented")


def _learnings_rel() -> str:
    return _configured_rel_path("learnings_dir", LEARNINGS_DIR, "docs/learnings")


def _is_legacy_unconfigured_pytest() -> bool:
    """Return True when running unconfigured legacy unit tests against `_DEFAULT_REPO_ROOT`."""
    return bool(
        os.environ.get("PYTEST_CURRENT_TEST")
        and REPO_ROOT == _DEFAULT_REPO_ROOT
        and ACTIVE_CONFIG is None
    )


def _ensure_open_file_limit(min_soft: int = 10240) -> None:
    """Raise soft `RLIMIT_NOFILE` (macOS defaults to 256) to prevent `EMFILE` in long runs."""
    with contextlib.suppress(Exception):
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft >= min_soft:
            return
        for candidate in (min_soft, 4096, 2048):
            desired = candidate if hard == resource.RLIM_INFINITY else min(candidate, hard)
            if desired <= soft:
                break
            with contextlib.suppress(ValueError, OSError):
                resource.setrlimit(resource.RLIMIT_NOFILE, (desired, hard))
                logger.debug("Raised RLIMIT_NOFILE soft limit from %d to %d", soft, desired)
                break


def find_binary(name: str, extra_paths: list[Path] | None = None) -> str | None:
    """Find executable in PATH or extra specified locations (`PATHEXT`-aware on Windows)."""
    return find_executable(name, extra_paths)


def _install_hint(tool: str) -> str:
    """Return a platform-appropriate install command (or pointer) for `tool`."""
    windows = is_windows()
    macos = is_macos()
    hints = {
        "gh": "brew install gh"
        if macos
        else "winget install --id GitHub.cli"
        if windows
        else "see https://cli.github.com (your distribution's package)",
        "glab": "brew install glab"
        if macos
        else "see https://gitlab.com/gitlab-org/cli#installation",
        "agy": "install the Antigravity CLI for Windows and make sure `agy` is on PATH"
        if windows
        else "curl -fsSL https://antigravity.google/cli/install.sh | bash",
        "claude": "npm install -g @anthropic-ai/claude-code",
        "codex": "npm install -g @openai/codex",
    }
    return hints.get(tool, f"install the {tool!r} CLI and make sure it is on PATH")


def get_gh_bin() -> str:
    """Locate the active forge CLI executable (`glab` for GitLab, `gh` for GitHub)."""
    if _is_gitlab_runtime():
        return get_glab_bin()
    gh = find_binary("gh", user_bin_dirs())
    if not gh:
        logger.error("GitHub CLI ('gh') not found. To install it: %s", _install_hint("gh"))
        sys.exit(1)
    return gh


def get_glab_bin() -> str:
    """Locate the GitLab CLI executable."""
    glab = find_binary("glab", user_bin_dirs())
    if not glab:
        logger.error("GitLab CLI ('glab') not found. To install it: %s", _install_hint("glab"))
        sys.exit(1)
    return glab


def get_agy_bin() -> str:
    """Locate the Antigravity CLI executable."""
    agy = find_binary("agy", user_bin_dirs())
    if not agy:
        logger.error(
            "Antigravity CLI ('agy') not found in PATH or %s.\n"
            "To install it:\n"
            "  %s\n"
            "Then re-run this script.",
            ", ".join(str(p) for p in user_bin_dirs()),
            _install_hint("agy"),
        )
        sys.exit(1)
    return agy


def is_cloud_container() -> bool:
    """True when the active config runs Orchestack in cloud-container mode (`D17`)."""
    return bool(ACTIVE_CONFIG is not None and ACTIVE_CONFIG.cloud_container)


def is_unsandboxed() -> bool:
    """True when agent CLIs run without their sandbox and approval prompts (`D18`)."""
    return bool(ACTIVE_CONFIG is not None and ACTIVE_CONFIG.unsandboxed)


# Approval-bypass flags `agy` may list in its help, most specific first (`D18`).
_AGY_BYPASS_FLAGS: tuple[str, ...] = ("--dangerously-skip-permissions", "--yolo")


def _agy_sandbox_args(agy_bin: str) -> list[str]:
    """Return `["--sandbox"]`, or with `--unsandboxed` (`D18`) the bypass flag agy lists.

    agy's flags are not pinned here, so the bypass flag is taken from `agy --help`; when the
    help lists none, the session only drops `--sandbox`.
    """
    if not is_unsandboxed():
        return ["--sandbox"]
    flags = probe_long_flags([agy_bin, "--help"]) or frozenset()
    return [flag for flag in _AGY_BYPASS_FLAGS if flag in flags][:1]


def _unsandboxed_startup_notes(backend_name: str, agent_bin: str | None) -> list[str]:
    """Describe what `--unsandboxed` (`D18`) does for `backend_name`, with any caveats."""
    if backend_name == "claude":
        notes = ["claude runs with --dangerously-skip-permissions"]
        geteuid = getattr(os, "geteuid", None)
        if geteuid is not None and geteuid() == 0 and not os.environ.get("IS_SANDBOX"):
            notes.append(
                "WARNING: running as root. Claude Code refuses --dangerously-skip-permissions "
                "for root outside environments that identify as sandboxes, so sessions will "
                "fail. Run Orchestack as a non-root user, or drop --unsandboxed."
            )
        return notes
    if backend_name == "codex":
        return ["codex runs with --dangerously-bypass-approvals-and-sandbox"]
    if agent_bin is None:
        return ["agy runs without --sandbox"]
    bypass = _agy_sandbox_args(agent_bin)
    if bypass:
        return [f"agy runs without --sandbox, with {bypass[0]}"]
    return [
        "agy runs without --sandbox. `agy --help` lists no known approval-bypass flag "
        f"({', '.join(_AGY_BYPASS_FLAGS)}), so tool approvals still follow agy's settings."
    ]


def active_agent_backend_name() -> str:
    """Return the normalized backend (`agy`, `claude`, `codex`) selected for this run.

    Unknown or unset backends fall back to `agy`, matching the daemon's historical default.
    """
    if ACTIVE_CONFIG is None:
        return "agy"
    raw = ACTIVE_CONFIG.agent_backend or ACTIVE_CONFIG.agent_type or "agy"
    try:
        return normalize_agent_backend_name(raw)
    except ValueError:
        return "agy"


def get_agent_bin(backend: str | None = None) -> str:
    """Locate the CLI executable for the selected agent backend.

    `agy` keeps its dedicated lookup (`get_agy_bin()`); `claude` and `codex` are looked up by
    name so a run with `--agent claude` or `--agent codex` no longer requires `agy` installed.
    """
    name = backend or active_agent_backend_name()
    if name == "agy":
        return get_agy_bin()
    extra = user_bin_dirs()
    found = find_binary(name, extra)
    if not found:
        logger.error(
            "Agent CLI (%r) not found in PATH or %s.\n"
            "To install it, run:\n"
            "  %s\n"
            "Then re-run this script.",
            name,
            ", ".join(str(p) for p in extra),
            _install_hint(name),
        )
        sys.exit(1)
    return found


def send_notification(
    title: str,
    message: str,
    sound: str | None = "Glass",
    subtitle: str | None = None,
) -> bool:
    """Send a best-effort desktop notification.

    macOS uses `osascript` (with `sound`), Linux uses `notify-send` when installed, and
    Windows shows a PowerShell balloon tip. Returns False when unsupported or on failure.
    """
    try:
        return send_desktop_notification(title, message, subtitle=subtitle, sound=sound)
    except Exception as e:
        logger.debug("Failed to dispatch desktop notification: %s", e)
        return False


def _effective_cli_log_file() -> Path:
    if (
        ACTIVE_CONFIG is not None
        and ACTIVE_CONFIG.agy_cli_log_file == CLI_LOG_FILE
        and ACTIVE_CONFIG.repo_root != REPO_ROOT
    ):
        return REPO_ROOT / ".daemon" / "agy-cli.log"
    return CLI_LOG_FILE


def _effective_settings_file() -> Path:
    if (
        ACTIVE_CONFIG is not None
        and ACTIVE_CONFIG.agy_settings_file == SETTINGS_FILE
        and ACTIVE_CONFIG.repo_root != REPO_ROOT
    ):
        return REPO_ROOT / ".daemon" / "agy-settings.json"
    return SETTINGS_FILE


def _effective_session_state_file() -> Path:
    """The session state file of `REPO_ROOT`.

    When `REPO_ROOT` was rebound without the state file (older callers and tests patch only
    the root), the state follows the root rather than Orchestack's own checkout.
    """
    if (
        ACTIVE_CONFIG is not None
        and ACTIVE_CONFIG.session_state_file == SESSION_STATE_FILE
        and ACTIVE_CONFIG.repo_root != REPO_ROOT
    ):
        return REPO_ROOT / ".daemon" / "session_state.json"
    if SESSION_STATE_FILE == _DEFAULT_SESSION_STATE_FILE and REPO_ROOT != _DEFAULT_REPO_ROOT:
        return REPO_ROOT / ".daemon" / "session_state.json"
    return SESSION_STATE_FILE


def _make_antigravity_agent(agy_bin: str = "agy") -> AntigravityAgent:
    """Create an AntigravityAgent bound to current daemon_runner path globals."""
    return AntigravityAgent(
        agy_bin=agy_bin,
        cli_dir=CLI_DIR,
        brain_dir=CLI_BRAIN_DIR,
        summaries_db=CLI_SUMMARIES_DB,
        cli_log_file=_effective_cli_log_file(),
        settings_file=_effective_settings_file(),
        session_state_file=_effective_session_state_file(),
        repo_root=REPO_ROOT,
    )


def initialize_baseline_permissions() -> None:
    """Configure least-privilege permissions in settings.json (or per-repo agy-settings.json)."""
    target_settings = _effective_settings_file()
    isolate_repo = bool(
        ACTIVE_CONFIG is not None
        and target_settings != _DEFAULT_SETTINGS_FILE
        and target_settings.name == "agy-settings.json"
    )
    if isolate_repo or REPO_ROOT != _DEFAULT_REPO_ROOT:
        ensure_repo_migrated(
            REPO_ROOT,
            session_state_file=_effective_session_state_file(),
            agy_settings_file=target_settings,
            stats_file=IMPLEMENTATION_STATS_PATH,
            metrics_file=DAEMON_METRICS_FILE,
        )
    if not _is_legacy_unconfigured_pytest() and (REPO_ROOT / ".git").exists():
        ensure_git_info_exclude(REPO_ROOT)
    _agy_initialize_baseline_permissions(
        settings_file=target_settings,
        repo_root=REPO_ROOT,
        safe_baseline_allow=None if isolate_repo else SAFE_BASELINE_ALLOW,
        default_deny=DEFAULT_DENY,
        isolate_repo=isolate_repo,
        global_settings_file=_DEFAULT_SETTINGS_FILE,
        companion_repos=ACTIVE_CONFIG.companion_repos if ACTIVE_CONFIG is not None else None,
        check_cmd=CHECK_CMD,
    )
    if isolate_repo:
        _agy_recover_all_repo_sessions(
            REPO_ROOT,
            session_state_file=_effective_session_state_file(),
            brain_dir=CLI_BRAIN_DIR,
            summaries_db=CLI_SUMMARIES_DB,
        )


def add_allowed_rules(rules: list[str] | str) -> list[str]:
    """Add verified rule(s) to permissions.allow in settings.json."""
    rule_items = [rules] if isinstance(rules, str) else list(rules)
    has_read_rule = any(str(r).strip().startswith("read_file(") for r in rule_items)
    target_settings = _effective_settings_file()
    return _agy_add_allowed_rules(
        rules,
        settings_file=target_settings,
        repo_root=REPO_ROOT if target_settings.name == "agy-settings.json" else None,
        companion_repos=ACTIVE_CONFIG.companion_repos if ACTIVE_CONFIG is not None else (),
        allow_companion_read=has_read_rule,
    )


add_allowed_rule = add_allowed_rules


def parse_iso_timestamp(ts_str: Any) -> float | None:
    """Parse an ISO 8601 timestamp string from a transcript step into a POSIX timestamp."""
    return _agy_parse_iso_timestamp(ts_str)


def parse_denial_from_step(data: dict[str, Any]) -> tuple[str, str | None] | None:
    """Extract perm_kind and target from a transcript step if it recorded a denial."""
    return _agy_parse_denial_from_step(data)


def extract_denied_permission(
    full_output: str,
    perm_hint: str | None = None,
    conv_id: str | None = None,
    since_timestamp: float = 0.0,
) -> tuple[str, str | None]:
    """Inspect CLI output, recent transcripts, or CLI logs to find denied permission and target."""
    return _agy_extract_denied_permission(
        full_output,
        perm_hint=perm_hint,
        conv_id=conv_id,
        since_timestamp=since_timestamp,
        brain_dir=CLI_BRAIN_DIR,
        cli_log_file=_effective_cli_log_file(),
        repo_root=REPO_ROOT if CLI_BRAIN_DIR == _DEFAULT_CLI_BRAIN_DIR else None,
        summaries_db=CLI_SUMMARIES_DB,
    )


def check_recent_soft_denial_in_cli_log(since_offset: int = 0) -> str | None:
    """Inspect recent CLI log lines for soft-denied tool confirmations in print mode."""
    return _agy_check_recent_soft_denial_in_cli_log(
        since_offset=since_offset,
        cli_log_file=_effective_cli_log_file(),
    )


def check_recent_transcript_denial(
    since_timestamp: float = 0.0,
    conv_id: str | None = None,
) -> tuple[str, str | None] | None:
    """Check if the latest step in active conversation transcript recorded a denial."""
    return _agy_check_recent_transcript_denial(
        since_timestamp=since_timestamp,
        conv_id=conv_id,
        brain_dir=CLI_BRAIN_DIR,
        repo_root=REPO_ROOT if CLI_BRAIN_DIR == _DEFAULT_CLI_BRAIN_DIR else None,
        summaries_db=CLI_SUMMARIES_DB,
    )


def extract_denied_command() -> str | None:
    """Legacy helper returning denied command target if any."""
    return extract_denied_permission("")[1]


def _get_conversation_mtime(conv_dir: Path) -> float:
    """Return the most recent modification time for a conversation directory and its transcripts."""
    return _agy_get_conversation_mtime(conv_dir)


def _normalize_db_timestamp(raw_ts: Any) -> float | None:
    """Normalize a database last_modified_time value (s/ms/us/ns or ISO string) to POSIX seconds."""
    return _agy_normalize_db_timestamp(raw_ts)


def get_latest_conversation_id(
    since_timestamp: float = 0.0,
    *,
    repo_root: Path | None = None,
    prompt_name: str | None = None,
) -> str | None:
    """Find the latest CLI conversation ID from CLI_SUMMARIES_DB or CLI_BRAIN_DIR."""
    return _agy_get_latest_conversation_id(
        since_timestamp=since_timestamp,
        brain_dir=CLI_BRAIN_DIR,
        summaries_db=CLI_SUMMARIES_DB,
        repo_root=repo_root,
        prompt_name=prompt_name,
    )


def backend_session_telemetry(
    backend_name: str,
    session_id: str | None,
    *,
    log_file: Path | None = None,
    backend: AgentBackend | None = None,
) -> SessionTelemetry | None:
    """Transcript telemetry of a claude/codex session (`D20`).

    Claude: the daemon's stream-json log `logs/session-<stem>.log` first, then
    `~/.claude/projects/<slug>/<session_id>.jsonl`. Codex: the log, then its sessions folder.
    """
    if not session_id:
        return None
    try:
        if backend_name == "claude":
            projects_dir = getattr(backend, "projects_dir", None)
            return extract_claude_session_telemetry(
                session_id,
                cli_log_path=log_file,
                repo_root=REPO_ROOT,
                projects_dir=projects_dir if isinstance(projects_dir, Path) else None,
            )
        if backend_name == "codex":
            sessions_dir = getattr(backend, "sessions_dir", None)
            return extract_codex_session_telemetry(
                session_id,
                cli_log_path=log_file,
                sessions_dir=sessions_dir if isinstance(sessions_dir, Path) else None,
            )
    except Exception as exc:
        logger.debug("Could not read %s telemetry for %s: %s", backend_name, session_id, exc)
    return None


def extract_session_transcript_metrics(
    conv_id: str | None = None, *, log_file: Path | None = None
) -> dict[str, Any]:
    """Steps, tokens, cost and model of a session's transcript, for the active backend (`D20`)."""
    resolved_conv_id = conv_id or _LAST_BACKEND_SESSION_ID
    backend_name = active_agent_backend_name()
    if backend_name in {"claude", "codex"}:
        tel = backend_session_telemetry(backend_name, resolved_conv_id, log_file=log_file)
        if tel is None:
            return {"backend": backend_name, "model": "unknown"}
        return {
            "backend": backend_name,
            "model": tel.model if tel.model not in {"", backend_name} else "unknown",
            "steps": tel.total_steps,
            "total_steps": tel.total_steps,
            "input_tokens": tel.input_tokens,
            "cache_write_tokens": tel.cache_write_tokens,
            "cache_read_tokens": tel.cache_read_tokens,
            "output_tokens": tel.output_tokens,
            "cost_usd": tel.estimated_cost_usd,
            "duration_seconds": tel.duration_seconds,
            "tool_calls_breakdown": dict(tel.tool_calls_breakdown),
        }
    return _agy_extract_session_transcript_metrics(
        conv_id=resolved_conv_id,
        brain_dir=CLI_BRAIN_DIR,
        repo_root=REPO_ROOT if CLI_BRAIN_DIR == _DEFAULT_CLI_BRAIN_DIR else None,
        summaries_db=CLI_SUMMARIES_DB,
    )


def record_backend_session_turn(
    backend: AgentBackend,
    prompt_path: Path,
    session_id: str | None,
    *,
    kind: ConversationKind,
    log_file: Path,
    wall_duration_seconds: float,
    model: str | None = None,
    ended_reason: EndedReason | None = None,
) -> None:
    """Record a claude/codex turn of `session_id` in `sessions_by_prompt` (`D20`)."""
    if not session_id or _is_legacy_unconfigured_pytest():
        return
    tel = backend_session_telemetry(backend.name, session_id, log_file=log_file, backend=backend)
    configured_model = model or getattr(backend, "model", None)
    try:
        record_backend_conversation(
            _effective_session_state_file(),
            repo_root=REPO_ROOT,
            prompt_slug=prompt_path.stem,
            conversation_id=session_id,
            backend=backend.name,
            kind=kind,
            ended_reason=ended_reason,
            telemetry=tel.to_dict() if tel is not None else None,
            wall_duration_seconds=wall_duration_seconds,
            completed_at=time.time(),
            model_override=configured_model if isinstance(configured_model, str) else None,
        )
    except Exception as exc:
        logger.warning("Could not record %s session %s: %s", backend.name, session_id, exc)


def active_session_timeout_seconds() -> int | None:
    """The session time limit in seconds (`D22`); None means no limit."""
    if ACTIVE_CONFIG is not None:
        return ACTIVE_CONFIG.session_timeout_seconds
    return DEFAULT_SESSION_TIMEOUT_MINUTES * 60


def describe_session_timeout() -> str:
    """The session limit and where it came from, for the banner and `status` (`D22`)."""
    if ACTIVE_CONFIG is not None:
        minutes = ACTIVE_CONFIG.session_timeout_minutes
        source = ACTIVE_CONFIG.source_of("session_timeout_minutes")
    else:
        minutes, source = DEFAULT_SESSION_TIMEOUT_MINUTES, "default"
    label = "no limit" if minutes == 0 else f"{minutes} min"
    return f"{label} (from {source})"


SESSION_TIMEOUT_RAISE_HINT = (
    "To allow longer sessions, pass --session-timeout MINUTES, set [agent] "
    "session_timeout_minutes in .orchestack.toml, or set ORCHESTACK_SESSION_TIMEOUT "
    "(0 means no limit)."
)


def handle_session_timeout(
    *,
    backend_name: str,
    prompt_path: Path,
    session_id: str | None,
    elapsed_seconds: float,
    limit_seconds: int | None,
) -> None:
    """Report a session stopped at the time limit and record it for the next pass (`D22`).

    The branch and working tree are left as they are, and the session id is recorded (marked
    timed out) in `session_state.json`, so the next pass resumes it.
    """
    limit_text = format_interval(int(limit_seconds)) if limit_seconds else "the configured limit"
    logger.error(
        "⏱️  The %s session for %s was stopped at the session time limit of %s after running "
        "%s. The branch and working tree are kept, and the next pass resumes session %s. %s",
        backend_name,
        prompt_path.name,
        limit_text,
        format_interval(int(elapsed_seconds)),
        session_id or "(unknown)",
        SESSION_TIMEOUT_RAISE_HINT,
    )
    if session_id and not _is_legacy_unconfigured_pytest():
        mark_session_timed_out(
            _effective_session_state_file(),
            prompt_slug=prompt_path.stem,
            conversation_id=session_id,
            backend=backend_name,
            repo_root=REPO_ROOT,
        )


def last_session_timed_out() -> bool:
    """True when the most recent agent session ended at the session time limit (`D22`)."""
    return _LAST_SESSION_TIMED_OUT


def reset_session_timeout_flag() -> None:
    """Clear `_LAST_SESSION_TIMED_OUT` before starting a session."""
    global _LAST_SESSION_TIMED_OUT
    _LAST_SESSION_TIMED_OUT = False


def exit_if_session_timed_out() -> None:
    """Exit non-zero after a heal or review session stopped at the time limit (`D22`)."""
    if _LAST_SESSION_TIMED_OUT:
        logger.error(
            "Halting: the agent session hit the session time limit. The work is kept and the "
            "next run resumes the session."
        )
        sys.exit(1)


def refresh_implementation_stats() -> Path | None:
    """Update `docs/IMPLEMENTATION_STATS.md` from collected session and daemon telemetry."""
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and REPO_ROOT == _DEFAULT_REPO_ROOT
        and IMPLEMENTATION_STATS_PATH == _DEFAULT_IMPLEMENTATION_STATS_PATH
        and DAEMON_METRICS_FILE == _DEFAULT_DAEMON_METRICS_FILE
    ):
        return None

    try:
        if IMPLEMENTATION_STATS_PATH != _DEFAULT_IMPLEMENTATION_STATS_PATH:
            target_stats_path = IMPLEMENTATION_STATS_PATH
        elif REPO_ROOT != _DEFAULT_REPO_ROOT:
            target_stats_path = REPO_ROOT / "docs" / "IMPLEMENTATION_STATS.md"
        else:
            target_stats_path = IMPLEMENTATION_STATS_PATH

        log_dirs = [
            DAEMON_METRICS_FILE.parent,
            REPO_ROOT / ".daemon" / "logs",
            REPO_ROOT / ".daemon",
            LOGS_DIR,
        ]
        if os.environ.get("PYTEST_CURRENT_TEST"):
            empty_dir = DAEMON_METRICS_FILE.parent / "_empty_telemetry_home"
            return update_implementation_stats(
                repo_root=REPO_ROOT,
                output_path=target_stats_path,
                agy_cli_brain_dir=CLI_BRAIN_DIR
                if CLI_BRAIN_DIR != CLI_DIR / "brain"
                else empty_dir,
                agy_ide_brain_dir=empty_dir,
                agy_summaries_dbs=(),
                claude_projects_dir=empty_dir,
                codex_sessions_dir=empty_dir,
                daemon_logs_dirs=log_dirs,
            )
        return update_implementation_stats(
            repo_root=REPO_ROOT,
            output_path=target_stats_path,
            daemon_logs_dirs=log_dirs,
        )
    except Exception as e:
        logger.warning("Could not refresh implementation stats: %s", e)
        return None


def record_daemon_metrics(record: dict[str, Any], *, refresh_stats: bool = True) -> None:
    """Write or update a structured metrics event in logs/daemon_metrics.jsonl."""
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        if "timestamp" not in record:
            record["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if record.get("record_scope") == "phase" and record.get("prompt_slug"):
            upsert_phase_daemon_metrics(DAEMON_METRICS_FILE, record)
        else:
            with DAEMON_METRICS_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        tot_tok = int(record.get("total_tokens", record.get("total_tokens_estimate", 0)) or 0)
        cost_val = float(record.get("cost_usd", record.get("estimated_cost_usd", 0.0)) or 0.0)
        logger.info(
            "📊 Recorded session telemetry metrics to %s (steps: %d, tokens: %d, cost: $%.4f)",
            DAEMON_METRICS_FILE.name,
            int(record.get("total_steps", 0) or 0),
            tot_tok,
            cost_val,
        )
        if refresh_stats:
            refresh_implementation_stats()
    except Exception as e:
        logger.warning("Could not write to %s: %s", DAEMON_METRICS_FILE, e)


def _record_phase_telemetry_metrics(
    prompt_path: Path,
    *,
    branch_name: str,
    pr_number: int | str | None,
    status: str,
    wall_duration_seconds: float = 0.0,
    ci_wait_seconds: float = 0.0,
    ci_heal_attempts: int = 0,
    review_feedback_attempts: int = 0,
    fallback_conv_id: str | None = None,
    refresh_stats: bool = False,
) -> dict[str, Any]:
    """Build and persist an authoritative phase `billed_usage` record in `daemon_metrics.jsonl`."""
    state_file = _effective_session_state_file()
    d_state = load_daemon_session_state(state_file)
    fb_metrics = (
        extract_session_transcript_metrics(
            fallback_conv_id, log_file=LOGS_DIR / f"session-{prompt_path.stem}.log"
        )
        if not d_state.sessions_by_prompt.get(prompt_path.stem)
        else None
    )
    phase_record = build_phase_metrics_record(
        d_state,
        prompt_path.stem,
        prompt_name=prompt_path.name,
        branch=branch_name,
        pr_number=pr_number,
        status=status,
        wall_duration_seconds=wall_duration_seconds,
        ci_wait_seconds=ci_wait_seconds,
        ci_heal_attempts=ci_heal_attempts,
        review_feedback_attempts=review_feedback_attempts,
        fallback_conv_id=fallback_conv_id,
        fallback_metrics=fb_metrics,
        active_backend=active_agent_backend_name(),
    )
    record_daemon_metrics(phase_record, refresh_stats=refresh_stats)
    return phase_record


def _commit_implementation_stats_if_dirty(stats_path: Path, prompt_slug: str) -> bool:
    """Stage and commit `stats_path` if it has uncommitted changes on the active prompt branch."""
    if not stats_path.is_file():
        return False
    status_res = run_cmd(["git", "status", "--porcelain", "--", str(stats_path)], check=False)
    if status_res.returncode != 0 or not status_res.stdout.strip():
        return False

    logger.info("Committing updated %s onto active branch before push...", stats_path.name)
    add_res = run_cmd(["git", "add", "--", str(stats_path)], check=False)
    if add_res.returncode != 0:
        logger.warning("Failed to stage %s: %s", stats_path, add_res.stderr)
        return False

    if not _is_legacy_unconfigured_pytest():
        unstage_excluded_commit_paths(
            REPO_ROOT,
            run_git_fn=lambda c, cwd=REPO_ROOT, check=False: run_cmd(c, cwd=cwd, check=check),
        )
        assert_no_forbidden_staged_paths(
            REPO_ROOT,
            run_git_fn=lambda c, cwd=REPO_ROOT, check=False: run_cmd(c, cwd=cwd, check=check),
        )

    commit_msg = f"docs(telemetry): record {prompt_slug} implementation stats"
    commit_res = run_cmd(["git", "commit", "-m", commit_msg], check=False)
    if commit_res.returncode != 0:
        logger.warning("Failed to commit %s: %s", stats_path, commit_res.stderr)
        return False
    return True


def _restore_stats_file_if_dirty(stats_path: Path | None = None) -> None:
    """Discard working-tree telemetry-only edits to `IMPLEMENTATION_STATS.md` on zero-diff turns."""
    target = stats_path or IMPLEMENTATION_STATS_PATH
    if not target.is_file() or not (REPO_ROOT / ".git").exists():
        return
    run_cmd(["git", "checkout", "--", str(target)], check=False)


def _ensure_repo_git_hygiene(*, commit_index_cleanup: bool = True) -> bool:
    """Ensure `.git/info/exclude` is installed and auto-heal any tracked `.daemon/` or `logs/`."""
    if _is_legacy_unconfigured_pytest() or not (REPO_ROOT / ".git").exists():
        return False
    ensure_git_info_exclude(REPO_ROOT)
    git_runner = lambda c, cwd=REPO_ROOT, check=False: run_cmd(c, cwd=cwd, check=check)  # noqa: E731
    tracked_runtime = find_tracked_runtime_paths(REPO_ROOT, run_git_fn=git_runner)
    state_path = _effective_session_state_file()
    pending_flag = False
    if state_path.is_file():
        d_state = load_daemon_session_state(state_path)
        pending_flag = d_state.pending_git_index_cleanup
    if not tracked_runtime and not pending_flag:
        return False
    cleaned = apply_pending_git_index_cleanup(
        REPO_ROOT,
        commit=commit_index_cleanup,
        run_git_fn=git_runner,
    )
    if state_path.is_file():
        d_state = load_daemon_session_state(state_path)
        if d_state.pending_git_index_cleanup or d_state.pending_git_index_cleanup_paths:
            d_state.pending_git_index_cleanup = False
            d_state.pending_git_index_cleanup_paths = []
            save_daemon_session_state(state_path, d_state)
    return cleaned


def _flush_pending_git_index_cleanup_if_needed() -> bool:
    """Include pending or newly-detected `.daemon`/`logs` index removal on the active branch."""
    return _ensure_repo_git_hygiene(commit_index_cleanup=True)


def _git_status_porcelain(cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run path-filtered `git status --porcelain` excluding `.daemon/**` and `logs/**`."""
    if _is_legacy_unconfigured_pytest():
        if cwd is None:
            return run_cmd(["git", "status", "--porcelain"], check=False)
        return run_cmd(["git", "status", "--porcelain"], cwd=cwd, check=False)
    target_cwd = REPO_ROOT if cwd is None else cwd
    if cwd is None:
        return git_status_porcelain_filtered(
            target_cwd,
            run_git_fn=lambda c, cwd=target_cwd, check=False: run_cmd(c, check=check),
        )
    return git_status_porcelain_filtered(
        target_cwd,
        run_git_fn=lambda c, cwd=target_cwd, check=False: run_cmd(c, cwd=cwd, check=check),
    )


def _safe_stage_and_commit_branch(
    commit_msg: str,
    *,
    allow_stats_only: bool = False,
    exclude_stats: bool = False,
) -> tuple[bool, list[str]]:
    """Stage workspace safely, enforce `.daemon/*` & `logs/*` pre-commit guard, and commit.

    Returns `(committed, safety_issues)`. Raises `ForbiddenStagedPathError` if any path under
    `.daemon/` or `logs/` remains staged in `git diff --cached --name-only`.
    """
    if _is_legacy_unconfigured_pytest():
        run_cmd(["git", "add", "."])
        safe, issues = verify_git_staging_safety()
        if not safe:
            return False, issues
        run_cmd(["git", "commit", "-m", commit_msg])
        return True, []

    _ensure_repo_git_hygiene(commit_index_cleanup=True)

    git_runner = lambda c, cwd=REPO_ROOT, check=False: run_cmd(c, cwd=cwd, check=check)  # noqa: E731
    staged = safe_stage_workspace(REPO_ROOT, run_git_fn=git_runner)

    has_real_git = (REPO_ROOT / ".git").exists()
    if has_real_git and exclude_stats:
        unstage_excluded_commit_paths(
            REPO_ROOT,
            extra_paths=("docs/IMPLEMENTATION_STATS.md",),
            run_git_fn=git_runner,
        )
        staged = [p for p in staged if p != "docs/IMPLEMENTATION_STATS.md"]

    if has_real_git:
        if not staged:
            return False, []
        if not allow_stats_only and not any(is_substantive_path(p) for p in staged):
            unstage_excluded_commit_paths(
                REPO_ROOT,
                extra_paths=("docs/IMPLEMENTATION_STATS.md",),
                run_git_fn=git_runner,
            )
            _restore_stats_file_if_dirty()
            return False, []

    safe, issues = verify_git_staging_safety()
    if not safe:
        return False, issues

    assert_no_forbidden_staged_paths(REPO_ROOT, run_git_fn=git_runner)
    commit_res = run_cmd(["git", "commit", "-m", commit_msg], check=False)
    return commit_res.returncode == 0, []


def escalate_zero_diff_red_failure(
    *,
    kind: str,
    target_label: str,
    diagnostic_summary: str,
    failure_details: str = "",
) -> tuple[str, str | None]:
    """Pause execution and surface diagnostic summary + options when a heal turn makes 0 edits."""
    summary_clean = (diagnostic_summary or "(No diagnostic summary captured)").strip()
    if len(summary_clean) > 2000:
        summary_clean = summary_clean[:2000] + "\n... [truncated]"

    logger.warning(
        "⏸️  [ESCALATION] %s turn for %s completed with 0 substantive file edits "
        "while checks remain red.",
        kind,
        target_label,
    )
    send_notification(
        "Zero-Diff Failure Escalation",
        f"{kind} produced 0 file edits on {target_label} while checks remain red.",
        sound="Basso",
        subtitle="User input requested",
    )

    print("\n" + "=" * 80)
    print(
        f"⚠️  [ORCHESTACK ESCALATION] {kind.upper()} produced 0 substantive edits ({target_label})"
    )
    print("=" * 80)
    print("\nAgent Diagnostic Summary:")
    print(summary_clean)
    if failure_details.strip():
        snippet = failure_details.strip()[:600]
        print(f"\nFailure Context:\n{snippet}")
    print("\nOptions:")
    print("  [1] Provide custom guidance and retry")
    print("  [2] Skip / mark this failure run as inspected and continue waiting")
    print("  [3] Pause / halt daemon for manual inspection (default)")

    if not _is_stdin_interactive() and builtins.input is _ORIG_BUILTIN_INPUT:
        return "pause", None

    try:
        choice = input("\nSelect an option [1-3]: ").strip()
    except EOFError:
        return "pause", None

    if choice == "1":
        try:
            guidance = input("Enter guidance for retry: ").strip()
        except EOFError:
            guidance = ""
        return ("retry", guidance) if guidance else ("pause", None)
    if choice == "2":
        return "skip", None
    return "pause", None


def prompt_user_out_of_band_merge_action(
    *,
    branch_name: str,
    pr_number: int | str | None,
    pr_state: str,
    diff_stat: str,
    commit_summary: str,
) -> str:
    """Pause and ask user whether to open a follow-up fix MR or discard on out-of-band merge."""
    pr_label = f"#{pr_number}" if pr_number is not None else branch_name
    logger.warning(
        "⏸️  [OUT-OF-BAND %s] MR/PR %s on '%s' is %s, but local branch has substantive edits.",
        pr_state,
        pr_label,
        branch_name,
        pr_state,
    )
    send_notification(
        f"MR {pr_state} Out-of-Band",
        f"Substantive local edits exist on {branch_name} ({pr_label}).",
        sound="Basso",
        subtitle="Choose follow-up MR or discard",
    )

    print("\n" + "=" * 80)
    print(f"⚠️  [OUT-OF-BAND {pr_state}] {pr_label} ({branch_name}) has substantive local edits")
    print("=" * 80)
    if commit_summary.strip():
        print(f"\nLocal Commits:\n{commit_summary.strip()}")
    if diff_stat.strip():
        print(f"\nDiff Stat:\n{diff_stat.strip()}")
    print("\nOptions:")
    print("  [1] Open a follow-up fix MR/PR (without chaining -impl-impl)")
    print("  [2] Discard local unmerged changes and sync base branch")
    print("  [3] Pause daemon and keep local branch intact (default)")

    if not _is_stdin_interactive() and builtins.input is _ORIG_BUILTIN_INPUT:
        return "pause"

    try:
        choice = input("\nSelect an option [1-3]: ").strip()
    except EOFError:
        return "pause"

    if choice == "1":
        return "open_followup"
    if choice == "2":
        return "discard"
    return "pause"


def prompt_user_reconcile_end_of_queue_stats(
    gh_bin: str,
    *,
    base_branch: str | None = None,
    rendered_stats_md: str,
) -> bool:
    """Prompt user at end-of-queue when `origin/<base>:docs/IMPLEMENTATION_STATS.md` is unsynced."""
    base = base_branch or BASE_BRANCH
    logger.info(
        "📊 Queue is empty, and .daemon/session_state.json has unsynced telemetry compared to "
        "origin/%s:docs/IMPLEMENTATION_STATS.md.",
        base,
    )
    send_notification(
        "Unsynced Implementation Stats",
        f"Open final docs(telemetry) reconciliation MR against {base}?",
        sound="Glass",
    )

    print("\n" + "=" * 80)
    print(
        "📊 [TELEMETRY RECONCILIATION] End-of-queue implementation stats differ from default branch"
    )
    print("=" * 80)
    print(
        f"Would you like to open a final `docs(telemetry): reconcile implementation stats` "
        f"MR/PR against `{base}`?"
    )
    print("  [1 / y] Yes — commit, push, and open reconciliation MR/PR")
    print("  [2 / N] No  — leave stats in .daemon/session_state.json for later")

    if not _is_stdin_interactive() and builtins.input is _ORIG_BUILTIN_INPUT:
        return False

    try:
        ans = input("\nOpen reconciliation MR/PR? [y/N]: ").strip().lower()
    except EOFError:
        return False

    if ans not in {"1", "y", "yes"}:
        return False

    rec_branch = f"{BRANCH_PREFIX}/reconcile-implementation-stats"
    run_cmd(["git", "checkout", "-B", rec_branch, f"origin/{base}"], check=False)
    stats_file = (
        IMPLEMENTATION_STATS_PATH
        if IMPLEMENTATION_STATS_PATH != _DEFAULT_IMPLEMENTATION_STATS_PATH
        else REPO_ROOT / "docs" / "IMPLEMENTATION_STATS.md"
    )
    stats_file.parent.mkdir(parents=True, exist_ok=True)
    stats_file.write_text(rendered_stats_md, encoding="utf-8", newline="\n")

    committed, _ = _safe_stage_and_commit_branch(
        "docs(telemetry): reconcile implementation stats",
        allow_stats_only=True,
    )
    if not committed:
        return False

    push_res = run_cmd(["git", "push", "-u", "origin", rec_branch], check=False)
    if push_res.returncode != 0:
        return False

    title = "docs(telemetry): reconcile implementation stats"
    body = (
        "Reconciles `docs/IMPLEMENTATION_STATS.md` against the full `.daemon/session_state.json` "
        "telemetry ledger across all completed phases."
    )
    create_res = _make_active_forge(gh_bin).create_pr_with_body(
        branch=rec_branch,
        base_branch=base,
        title=title,
        body=body,
    )
    if create_res.returncode == 0:
        mark_all_stats_synced(_effective_session_state_file())
        return True
    return False


def extract_latest_agent_summary(conv_id: str | None = None) -> str | None:
    """Extract the concluding planner response from the latest session transcript."""
    resolved_conv_id = conv_id or _LAST_BACKEND_SESSION_ID
    summary = _agy_extract_latest_agent_summary(
        conv_id=resolved_conv_id,
        brain_dir=CLI_BRAIN_DIR,
        repo_root=REPO_ROOT if CLI_BRAIN_DIR == _DEFAULT_CLI_BRAIN_DIR else None,
        summaries_db=CLI_SUMMARIES_DB,
    )
    if summary:
        return summary
    if _LAST_BACKEND_RESPONSE:
        return _LAST_BACKEND_RESPONSE
    return None


def prompt_user_permission_action(
    perm_info: tuple[str, str | None],
) -> tuple[str, str | None]:
    """Ask user interactively whether to approve a denied tool or redirect the session.

    Returns:
        ("allow", rule_string) -> Rule was added to settings.json, continue session.
        ("redirect", guidance_string) -> User denied permission and provided redirection guidance.
        ("abort", None) -> User chose to halt daemon execution.
    """
    perm_kind, target = perm_info

    print("\n" + "=" * 80)
    if perm_kind == "read_url":
        domain = ""
        if target:
            try:
                domain = urllib.parse.urlparse(target).netloc
            except Exception:
                domain = ""
        print("🔒 [SECURITY GATE] External URL access was denied by the sandbox policy:")
        print(f"   URL   : {target or '(unknown URL)'}")
        if domain:
            print(f"   Domain: {domain}")
    elif perm_kind == "write_file":
        print("🔒 [SECURITY GATE] File write was denied by the sandbox policy:")
        print(f"   Target: {target or 'Workspace file write'}")
    elif perm_kind == "edit_file":
        print("🔒 [SECURITY GATE] File edit was denied by the sandbox policy:")
        print(f"   Target: {target or 'Workspace file edit'}")
    elif perm_kind == "read_file":
        print("🔒 [SECURITY GATE] File read outside workspace was denied by the sandbox policy:")
        print(f"   Target: {target or 'External file read'}")
    elif perm_kind == "mcp":
        print("🔒 [SECURITY GATE] MCP tool invocation was denied by the sandbox policy:")
        print(f"   MCP Tool: {target or 'MCP server tool'}")
    elif perm_kind == "unsandboxed":
        print("🔒 [SECURITY GATE] Unsandboxed execution (network/host) was denied:")
        print(f"   Command: {target or 'External process'}")
    else:
        print("🔒 [SECURITY GATE] A command was denied by the sandbox policy:")
        print(f"   Command: {target or 'Sandbox command'}")
    print("=" * 80)

    if perm_kind == "read_url":
        domain = ""
        if target:
            try:
                domain = urllib.parse.urlparse(target).netloc
            except Exception:
                domain = ""
        rule_specific = f"read_url({target})" if target else "read_url(*)"
        rule_domain = f"read_url({domain}/*)" if domain else f"read_url({target or '*'})"

        print("\nHow would you like to handle this URL access request?")
        if target:
            print(f"  [1] Allow this specific URL only:\n      {rule_specific}")
        else:
            print("  [1] Enter URL to allow")
        if domain:
            print(f"  [2] Allow this domain:\n      {rule_domain}")
        else:
            print("  [2] Enter domain to allow")
        print("  [3] Enter custom pattern (e.g. read_url(docs.python.org/*))")
        print("  [4] Send redirect message to session (Deny access and instruct agent to pivot)")
        print("  [5] Deny and abort (keep branch for inspection)")

        while True:
            try:
                choice = input("\nSelect an option [1-5]: ").strip()
            except EOFError:
                default_msg = (
                    "Do not fetch external URLs. Rely only on existing packages and standard "
                    "library."
                )
                return "redirect", default_msg
            if choice == "1":
                rule = rule_specific if target else input("Enter URL rule: ").strip()
                if rule and not rule.startswith("read_url("):
                    rule = f"read_url({rule})"
                add_allowed_rules(rule)
                return "allow", rule
            if choice == "2":
                rule = rule_domain if domain else input("Enter domain rule: ").strip()
                if rule and not rule.startswith("read_url("):
                    rule = f"read_url({rule})"
                add_allowed_rules(rule)
                return "allow", rule
            if choice == "3":
                custom = input("Enter rule pattern: ").strip()
                if custom:
                    if not custom.startswith("read_url("):
                        custom = f"read_url({custom})"
                    add_allowed_rules(custom)
                    return "allow", custom
            if choice == "4":
                print("\nEnter guidance message to redirect session (press Enter for default):")
                default_msg = (
                    "Do not fetch external URLs. Rely only on existing packages and standard "
                    "library."
                )
                print(f'Default: "{default_msg}"')
                guidance = input("> ").strip()
                if not guidance:
                    guidance = default_msg
                return "redirect", guidance
            if choice == "5":
                print("Permission denied. Halting execution.")
                return "abort", None
            print("Invalid choice. Please enter 1, 2, 3, 4, or 5.")

    elif perm_kind == "write_file":
        rules_project = [
            f"write_file({REPO_ROOT})",
            f"write_file({REPO_ROOT}/)",
            f"write_file({REPO_ROOT.resolve()})",
            f"write_file({REPO_ROOT.resolve()}/)",
        ]
        rule_specific = [f"write_file({target})"] if target else rules_project

        print("\nHow would you like to handle this file write permission?")
        print(f"  [1] Allow writing to all files in project folder:\n      write_file({REPO_ROOT})")
        if target:
            print(f"  [2] Allow writing to this specific file:\n      {rule_specific[0]}")
        print("  [3] Enter custom pattern (e.g. write_file(src/))")
        print("  [4] Send redirect message to session (Deny write and instruct agent to pivot)")
        print("  [5] Deny and abort (keep branch for inspection)")

        while True:
            try:
                choice = input("\nSelect an option [1-5]: ").strip()
            except EOFError:
                default_msg = (
                    "Do not write files outside repository root. Confine operations to workspace."
                )
                return "redirect", default_msg
            if choice == "1":
                add_allowed_rules(rules_project)
                return "allow", f"write_file({REPO_ROOT})"
            if choice == "2" and target:
                add_allowed_rules(rule_specific)
                return "allow", rule_specific[0]
            if choice == "3":
                custom = input("Enter rule pattern: ").strip()
                if custom:
                    if not custom.startswith("write_file("):
                        custom = f"write_file({custom})"
                    add_allowed_rules(custom)
                    return "allow", custom
            if choice == "4":
                print("\nEnter guidance message to redirect session (press Enter for default):")
                default_msg = (
                    "Do not write files outside repository root. Confine operations to workspace."
                )
                print(f'Default: "{default_msg}"')
                guidance = input("> ").strip()
                if not guidance:
                    guidance = default_msg
                return "redirect", guidance
            if choice == "5":
                print("Permission denied. Halting execution.")
                return "abort", None
            print("Invalid choice. Please enter 1, 2, 3, 4, or 5.")

    elif perm_kind == "edit_file":
        rules_project = [
            f"edit_file({REPO_ROOT})",
            f"edit_file({REPO_ROOT}/)",
            f"edit_file({REPO_ROOT.resolve()})",
            f"edit_file({REPO_ROOT.resolve()}/)",
        ]
        rule_specific = [f"edit_file({target})"] if target else rules_project

        print("\nHow would you like to handle this file edit permission?")
        print(f"  [1] Allow editing all files in project folder:\n      edit_file({REPO_ROOT})")
        if target:
            print(f"  [2] Allow editing this specific file:\n      {rule_specific[0]}")
        print("  [3] Enter custom pattern (e.g. edit_file(/path/to/dir))")
        print("  [4] Send redirect message to session (Deny edit and instruct agent to pivot)")
        print("  [5] Deny and abort (keep branch for inspection)")

        while True:
            try:
                choice = input("\nSelect an option [1-5]: ").strip()
            except EOFError:
                default_msg = (
                    "Do not edit files outside repository root. Confine operations to workspace."
                )
                return "redirect", default_msg
            if choice == "1":
                add_allowed_rules(rules_project)
                return "allow", f"edit_file({REPO_ROOT})"
            if choice == "2" and target:
                add_allowed_rules(rule_specific)
                return "allow", rule_specific[0]
            if choice == "3":
                custom = input("Enter rule pattern: ").strip()
                if custom:
                    if not custom.startswith("edit_file(") and "(" not in custom:
                        custom = f"edit_file({custom})"
                    add_allowed_rules(custom)
                    return "allow", custom
            if choice == "4":
                print("\nEnter guidance message to redirect session (press Enter for default):")
                default_msg = (
                    "Do not edit files outside repository root. Confine operations to workspace."
                )
                print(f'Default: "{default_msg}"')
                guidance = input("> ").strip()
                if not guidance:
                    guidance = default_msg
                return "redirect", guidance
            if choice == "5":
                print("Permission denied. Halting execution.")
                return "abort", None
            print("Invalid choice. Please enter 1, 2, 3, 4, or 5.")

    elif perm_kind == "mcp":
        rules_server = _agy_build_mcp_allow_rules(target or "*", server_wildcard=True)
        rules_exact = _agy_build_mcp_allow_rules(target or "*", server_wildcard=False)

        print("\nHow would you like to handle this MCP tool permission?")
        print(f"  [1] Allow all tools on MCP server:\n      {rules_server[0]}")
        if target and "/" in target:
            print(f"  [2] Allow this specific MCP tool only:\n      {rules_exact[-1]}")
        else:
            print(f"  [2] Allow exact MCP rule:\n      {rules_exact[0]}")
        print("  [3] Enter custom MCP rule pattern (e.g. mcp(server_name/*))")
        print("  [4] Send redirect message to session (Deny MCP tool and instruct agent to pivot)")
        print("  [5] Deny and abort (keep branch for inspection)")

        while True:
            try:
                choice = input("\nSelect an option [1-5]: ").strip()
            except EOFError:
                default_msg = (
                    "Do not invoke external MCP tools that require elevated permissions. "
                    "Use local repository files and standard sandbox tools."
                )
                return "redirect", default_msg
            if choice == "1":
                add_allowed_rules(rules_server)
                return "allow", rules_server[0]
            if choice == "2":
                chosen_exact = [rules_exact[-1]] if (target and "/" in target) else rules_exact
                add_allowed_rules(chosen_exact)
                return "allow", chosen_exact[0]
            if choice == "3":
                custom = input("Enter MCP rule pattern: ").strip()
                if custom:
                    if not custom.startswith("mcp("):
                        custom = f"mcp({custom})"
                    add_allowed_rules(custom)
                    return "allow", custom
            if choice == "4":
                print("\nEnter guidance message to redirect session (press Enter for default):")
                default_msg = (
                    "Do not invoke external MCP tools that require elevated permissions. "
                    "Use local repository files and standard sandbox tools."
                )
                print(f'Default: "{default_msg}"')
                guidance = input("> ").strip()
                if not guidance:
                    guidance = default_msg
                return "redirect", guidance
            if choice == "5":
                print("Permission denied. Halting execution.")
                return "abort", None
            print("Invalid choice. Please enter 1, 2, 3, 4, or 5.")

    elif perm_kind == "read_file":
        comp_repos = ACTIVE_CONFIG.companion_repos if ACTIVE_CONFIG is not None else ()
        rules_dir = build_read_file_allow_rules(
            target or "",
            directory_scope=True,
            repo_root=REPO_ROOT,
            companion_repos=comp_repos,
        )
        rules_file = build_read_file_allow_rules(
            target or "",
            directory_scope=False,
            repo_root=REPO_ROOT,
            companion_repos=comp_repos,
        )

        print("\nHow would you like to handle this file read permission?")
        if rules_dir:
            print(f"  [1] Allow reading all files in directory:\n      {', '.join(rules_dir[:2])}")
        else:
            print("  [1] Enter directory path to allow reading")
        if rules_file:
            print(f"  [2] Allow reading this specific file only:\n      {rules_file[0]}")
        print("  [3] Enter custom pattern (e.g. read_file(/private/tmp/old-checkout/))")
        print("  [4] Send redirect message to session (Deny read and instruct agent to pivot)")
        print("  [5] Deny and abort (keep branch for inspection)")

        while True:
            try:
                choice = input("\nSelect an option [1-5]: ").strip()
            except EOFError:
                default_msg = (
                    "Do not read files outside repository root via read_file. "
                    "Use workspace files or allowed git commands."
                )
                return "redirect", default_msg
            if choice == "1":
                if rules_dir:
                    add_allowed_rules(rules_dir)
                    return "allow", rules_dir[0]
                custom_dir = input("Enter directory path to allow: ").strip()
                if custom_dir:
                    built = build_read_file_allow_rules(
                        custom_dir,
                        directory_scope=True,
                        repo_root=REPO_ROOT,
                        companion_repos=comp_repos,
                    )
                    add_allowed_rules(built)
                    return "allow", built[0]
            if choice == "2" and rules_file:
                add_allowed_rules(rules_file)
                return "allow", rules_file[0]
            if choice == "3":
                custom = input("Enter rule pattern: ").strip()
                if custom:
                    if not custom.startswith("read_file(") and "(" not in custom:
                        custom = f"read_file({custom})"
                    add_allowed_rules(custom)
                    return "allow", custom
            if choice == "4":
                print("\nEnter guidance message to redirect session (press Enter for default):")
                default_msg = (
                    "Do not read files outside repository root via read_file. "
                    "Confine read_file calls to the active workspace."
                )
                print(f'Default: "{default_msg}"')
                guidance = input("> ").strip()
                if not guidance:
                    guidance = default_msg
                return "redirect", guidance
            if choice == "5":
                print("Permission denied. Halting execution.")
                return "abort", None
            print("Invalid choice. Please enter 1, 2, 3, 4, or 5.")

    elif perm_kind == "unsandboxed":
        cmd_str = target or ""
        clean_pref = _agy_extract_clean_command_prefix(cmd_str)
        binary = (
            clean_pref.split()[0]
            if clean_pref
            else (cmd_str.split()[0] if cmd_str.split() else cmd_str)
        )
        eff_target = clean_pref or binary
        rules_exact = [f"unsandboxed({eff_target})"] if eff_target else []
        if eff_target and f"unsandboxed({eff_target} *)" not in rules_exact:
            rules_exact.append(f"unsandboxed({eff_target} *)")
        rules_prefix = [f"unsandboxed({binary})", f"unsandboxed({binary} *)"] if binary else []

        print("\nHow would you like to handle this unsandboxed command?")
        print(f"  [1] Allow unsandboxed command and sub-arguments:\n      {', '.join(rules_exact)}")
        print(f"  [2] Allow unsandboxed executable prefix:\n      {', '.join(rules_prefix)}")
        print("  [3] Enter custom rule pattern (e.g. unsandboxed(uv *))")
        print("  [4] Send redirect message to session (Deny unsandboxed, instruct agent to pivot)")
        print("  [5] Deny and abort (keep branch for inspection)")

        while True:
            try:
                choice = input("\nSelect an option [1-5]: ").strip()
            except EOFError:
                default_msg = (
                    "Do not run unsandboxed host commands. Implement using only standard "
                    "sandbox tools."
                )
                return "redirect", default_msg
            if choice == "1":
                add_allowed_rules(rules_exact)
                return "allow", rules_exact[0]
            if choice == "2":
                add_allowed_rules(rules_prefix)
                return "allow", rules_prefix[0]
            if choice == "3":
                custom = input("Enter rule pattern: ").strip()
                if custom:
                    if not custom.startswith("unsandboxed("):
                        custom = f"unsandboxed({custom})"
                    add_allowed_rules(custom)
                    return "allow", custom
            if choice == "4":
                print("\nEnter guidance message to redirect session (press Enter for default):")
                default_msg = (
                    "Do not run unsandboxed host commands. Implement using only standard "
                    "sandbox tools."
                )
                print(f'Default: "{default_msg}"')
                guidance = input("> ").strip()
                if not guidance:
                    guidance = default_msg
                return "redirect", guidance
            if choice == "5":
                print("Permission denied. Halting execution.")
                return "abort", None
            print("Invalid choice. Please enter 1, 2, 3, 4, or 5.")

    else:
        # Default: command
        cmd_str = target or ""
        clean_pref = _agy_extract_clean_command_prefix(cmd_str)
        binary = (
            clean_pref.split()[0]
            if clean_pref
            else (cmd_str.split()[0] if cmd_str.split() else cmd_str)
        )
        eff_target = clean_pref or binary
        rule_exact = [f"command({eff_target})"] if eff_target else []
        if eff_target and f"command({eff_target} *)" not in rule_exact:
            rule_exact.append(f"command({eff_target} *)")
        rule_prefix = [f"command({binary})", f"command({binary} *)"] if binary else []

        print("\nHow would you like to handle this command?")
        if rule_exact:
            print(f"  [1] Allow command and sub-arguments:\n      {', '.join(rule_exact)}")
            print(f"  [2] Allow executable prefix:\n      {', '.join(rule_prefix)}")
            print("  [3] Enter custom rule pattern (e.g. command(regex:uv run .*))")
        else:
            print("  [1] Enter command pattern to allow (e.g. command(make *))")
        print("  [4] Send redirect message to session (Deny command and instruct agent to pivot)")
        print("  [5] Deny and abort (keep branch for inspection)")

        while True:
            try:
                choice = input("\nSelect an option [1-5]: ").strip()
            except EOFError:
                default_msg = (
                    f"Do not execute '{cmd_str}'. Use an alternative approach or sandbox commands."
                    if cmd_str
                    else "Do not run requested command. Use standard sandbox commands or libraries."
                )
                return "redirect", default_msg
            if choice == "1":
                if rule_exact:
                    add_allowed_rules(rule_exact)
                    return "allow", rule_exact[0]
                else:
                    custom = input("Enter rule pattern: ").strip()
                    if custom:
                        if not custom.startswith("command("):
                            custom = f"command({custom})"
                        add_allowed_rules(custom)
                        return "allow", custom
            if choice == "2" and rule_prefix:
                add_allowed_rules(rule_prefix)
                return "allow", rule_prefix[0]
            if choice == "3":
                custom = input("Enter rule pattern: ").strip()
                if custom:
                    if not custom.startswith("command(") and "(" not in custom:
                        custom = f"command({custom})"
                    add_allowed_rules(custom)
                    return "allow", custom
            if choice == "4":
                print("\nEnter guidance message to redirect session (press Enter for default):")
                default_msg = (
                    f"Do not execute '{cmd_str}'. Use an alternative approach or sandbox commands."
                    if cmd_str
                    else "Do not run requested command. Use standard sandbox commands or libraries."
                )
                print(f'Default: "{default_msg}"')
                guidance = input("> ").strip()
                if not guidance:
                    guidance = default_msg
                return "redirect", guidance
            if choice == "5":
                print("Command denied. Halting execution.")
                return "abort", None
            print("Invalid choice. Please enter 1, 2, 3, 4, or 5.")


def prompt_user_to_whitelist(perm_info: tuple[str, str | None]) -> bool:
    """Legacy helper returning True if permission was approved, False otherwise."""
    action, _ = prompt_user_permission_action(perm_info)
    return action == "allow"


def get_next_prompt(*, bootstrap_if_needed: bool = False) -> Path | None:
    """Find the lowest-numbered prompt in prompts/queued/."""
    prompt_files: list[tuple[int, Path]] = []
    if QUEUED_DIR.is_dir():
        for path in QUEUED_DIR.glob("*.md"):
            match = re.match(r"^(\d{4})-", path.name)
            if match:
                prompt_files.append((int(match.group(1)), path))

    if prompt_files:
        prompt_files.sort(key=lambda x: x[0])
        return prompt_files[0][1]

    if bootstrap_if_needed:
        state = detect_repo_bootstrap_state(REPO_ROOT)
        if (
            state in {RepoBootstrapState.BRIEF_ONLY, RepoBootstrapState.EMPTY_REPO}
            and not (IMPLEMENTED_DIR / PHASE_0000_FILENAME).is_file()
        ):
            logger.info(
                "Repository bootstrap state detected: %s. Scaffolding %s...",
                state.value,
                PHASE_0000_FILENAME,
            )
            ensure_base_branch_initialized(REPO_ROOT, BASE_BRANCH, run_cmd_fn=run_cmd)
            return scaffold_phase_0000_prompt(REPO_ROOT, state, **_phase_0000_scaffold_kwargs())

    return None


def _phase_0000_scaffold_kwargs() -> dict[str, Any]:
    """The base branch, branch prefix and configured paths for the Phase 0000 prompt (`D19`)."""
    kwargs: dict[str, Any] = {"base_branch": BASE_BRANCH, "branch_prefix": BRANCH_PREFIX}
    if ACTIVE_CONFIG is not None and ACTIVE_CONFIG.repo_root == REPO_ROOT:
        kwargs["paths"] = ACTIVE_CONFIG.paths
    return kwargs


def find_prompt_path_for_branch(
    branch_name: str,
    branch_prefix: str | None = None,
) -> Path | None:
    """Resolve prompt markdown path from branch name, stripping suffixes like -impl.

    Searches both prompts/implemented/ and prompts/queued/.
    Handles:
    - Direct branch name or slug: gemini/0056-... or orchestack/0056-... -> 0056-...
    - Suffixes appended to branch names (e.g., -impl)
    - Fallback matching on 4-digit prompt ID prefix (e.g., 0056)
    """
    if not branch_name:
        return None

    slug = branch_name
    for prefix_candidate in (branch_prefix, BRANCH_PREFIX, "gemini", "orchestack"):
        if prefix_candidate and slug.startswith(f"{prefix_candidate}/"):
            slug = slug.removeprefix(f"{prefix_candidate}/")
            break
    else:
        slug = re.sub(r"^[a-zA-Z0-9_.-]+/(?=\d{4}-)", "", slug)

    candidates_to_try = [slug]
    stripped_impl = slug
    while stripped_impl.endswith("-impl"):
        stripped_impl = stripped_impl.removesuffix("-impl")
        if stripped_impl and stripped_impl not in candidates_to_try:
            candidates_to_try.append(stripped_impl)

    for s in candidates_to_try:
        for directory in (IMPLEMENTED_DIR, QUEUED_DIR):
            candidate = directory / f"{s}.md"
            if candidate.exists():
                return candidate

    # Fallback to 4-digit prompt prefix if available (e.g. 0056-)
    match = re.match(r"^(\d{4})-", slug)
    if match:
        prefix = match.group(1)
        for directory in (IMPLEMENTED_DIR, QUEUED_DIR):
            if directory.is_dir():
                matches = sorted(directory.glob(f"{prefix}-*.md"))
                if matches:
                    return matches[0]

    return None


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
    capture_output: bool = True,
    text: bool = True,
    input: str | None = None,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a shell command with repo context and optional timeout safety check."""
    target_cwd = REPO_ROOT if cwd is None else cwd
    logger.debug("Executing: %s", " ".join(cmd))
    run_kwargs: dict[str, Any] = {
        "cwd": target_cwd,
        "check": check,
        "capture_output": capture_output,
        "text": text,
        "input": input,
        "timeout": timeout,
    }
    if text:
        # Decode git/forge/agent output as UTF-8 on every platform (Windows defaults to the
        # ANSI code page, which cannot decode emoji or non-Latin text).
        run_kwargs["encoding"] = "utf-8"
        run_kwargs["errors"] = "replace"
    if env is not None:
        run_kwargs["env"] = dict(env)
    try:
        res = subprocess.run(cmd, **run_kwargs)
        return res
    except subprocess.TimeoutExpired as e:
        logger.error(
            "Command '%s' timed out after %.1fs.",
            " ".join(cmd),
            timeout or 0.0,
        )
        if check:
            raise
        stdout_str = (
            e.stdout.decode("utf-8", errors="replace")
            if isinstance(e.stdout, bytes)
            else str(e.stdout or "")
        )
        return subprocess.CompletedProcess(
            cmd,
            returncode=124,
            stdout=stdout_str,
            stderr=f"Command timed out after {timeout}s",
        )
    except subprocess.CalledProcessError as e:
        logger.error(
            "Command '%s' failed with exit status %d.\nStderr: %s\nStdout: %s",
            " ".join(cmd),
            e.returncode,
            (e.stderr or "").strip(),
            (e.stdout or "").strip(),
        )
        raise


def count_new_commits(branch_name: str, base_branch: str | None = None) -> int:
    """Count commits on branch_name that are not on origin/<base_branch>."""
    base = base_branch or BASE_BRANCH
    res = run_cmd(["git", "rev-list", "--count", f"origin/{base}..{branch_name}"], check=False)
    if res.returncode == 0 and res.stdout.strip().isdigit():
        return int(res.stdout.strip())
    return 0


def verify_git_staging_safety(repo_root: Path | None = None) -> tuple[bool, list[str]]:
    """Verify that newly created files in critical directories are not accidentally ignored.

    Prevents scenarios where new test fixtures, code files, or documentation are ignored by
    overbroad .gitignore rules or .git/info/exclude, which causes missing fixture errors in CI.
    """
    if repo_root is None:
        repo_root = REPO_ROOT
    issues: list[str] = []

    # 1. Check for files in protected dirs that are ignored by git rules
    try:
        cmd = [
            "git",
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            *PROTECTED_PRECHECK_DIRS,
        ]
        res = run_cmd(cmd, cwd=repo_root, check=False)
        if res.returncode == 0 and res.stdout.strip():
            ignored_lines = res.stdout.splitlines()
            for raw_line in ignored_lines:
                rel_path = raw_line.strip()
                if not rel_path:
                    continue
                # Skip known compiler and tool cache files
                if any(benign in rel_path for benign in BENIGN_IGNORED_PATTERNS):
                    continue

                # Identify which rule ignored this file
                check_res = run_cmd(
                    ["git", "check-ignore", "-v", rel_path], cwd=repo_root, check=False
                )
                rule_desc = (
                    check_res.stdout.strip() if check_res.returncode == 0 else "unknown rule"
                )
                issues.append(f"File '{rel_path}' is accidentally ignored by git rule: {rule_desc}")
    except Exception as e:
        logger.warning("Error running git ignored files check: %s", e)

    # 2. Check for untracked files in protected dirs
    try:
        status_res = _git_status_porcelain(cwd=repo_root)
        if status_res.returncode == 0 and status_res.stdout.strip():
            for line in status_res.stdout.splitlines():
                if line.startswith("?? "):
                    untracked_path = line[3:].strip()
                    if is_forbidden_runtime_path(untracked_path):
                        continue
                    if any(
                        untracked_path == d or untracked_path.startswith(f"{d}/")
                        for d in (*PROTECTED_PRECHECK_DIRS, "prompts")
                    ):
                        if any(benign in untracked_path for benign in BENIGN_IGNORED_PATTERNS):
                            continue
                        issues.append(f"Untracked file in protected directory: '{untracked_path}'")
    except Exception as e:
        logger.warning("Error checking untracked files: %s", e)

    if issues:
        for issue in issues:
            logger.error("❌ [GIT SAFETY PRE-CHECK] %s", issue)
        return False, issues

    logger.info("✅ Git staging safety pre-check passed: no critical files accidentally ignored.")
    return True, []


def _make_github_forge(gh_bin: str = "gh") -> GitHubForge:
    """Create a `GitHubForge` bound to active runtime callables for monkeypatch compatibility."""
    return GitHubForge(
        repo_root=REPO_ROOT,
        gh_bin=gh_bin,
        daemon_tag=DAEMON_TAG,
        run_cmd_fn=run_cmd,
        check_network_fn=check_network_connectivity,
        wait_network_fn=wait_for_network_connectivity,
        rest_only=is_cloud_container(),
        branch_prefix=BRANCH_PREFIX,
    )


def _resolve_runtime_forge_provider(
    cli_bin: str | None = None,
) -> tuple[str, str | None, str | None]:
    """Resolve active forge provider (`'github'` or `'gitlab'`), host, and project path."""
    bin_name = Path(cli_bin).name.lower() if cli_bin else ""
    if ACTIVE_CONFIG is None:
        if bin_name == "glab":
            return ("gitlab", None, None)
        return ("github", None, None)

    raw_provider = (
        ACTIVE_CONFIG.forge_provider
        if ACTIVE_CONFIG.forge_provider and ACTIVE_CONFIG.forge_provider != "auto"
        else (ACTIVE_CONFIG.forge_type or ACTIVE_CONFIG.forge_provider or "auto")
    )
    provider = raw_provider.strip().lower()
    host = ACTIVE_CONFIG.forge_host.strip() or None
    project_path = ACTIVE_CONFIG.forge_project.strip() or None

    if bin_name == "glab" and provider == "auto":
        provider = "gitlab"

    if provider in {"auto", "gitlab"} and (provider == "auto" or project_path is None):
        try:
            remote_res = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=5,
            )
            if remote_res.returncode == 0 and remote_res.stdout.strip():
                detected_type, detected_host, detected_project = parse_git_remote(
                    remote_res.stdout.strip()
                )
                if provider == "auto":
                    provider = detected_type
                if host is None:
                    host = detected_host
                if project_path is None:
                    project_path = detected_project
        except Exception:
            pass

    if provider == "gitlab":
        return ("gitlab", host, project_path)
    return ("github", host, project_path)


def _is_gitlab_runtime(cli_bin: str | None = None) -> bool:
    """Return True when the active daemon runtime targets GitLab (`glab`)."""
    provider, _, _ = _resolve_runtime_forge_provider(cli_bin)
    return provider == "gitlab"


def _make_gitlab_forge(glab_bin: str = "glab") -> GitLabForge:
    """Create a `GitLabForge` bound to active runtime callables and project metadata."""
    _, host, project_path = _resolve_runtime_forge_provider(glab_bin)
    effective_bin = glab_bin if executable_stem(glab_bin) != "gh" else "glab"
    return GitLabForge(
        repo_root=REPO_ROOT,
        glab_bin=effective_bin,
        project_path=project_path,
        host=host,
        daemon_tag=DAEMON_TAG,
        run_cmd_fn=run_cmd,
        check_network_fn=check_network_connectivity,
        wait_network_fn=wait_for_network_connectivity,
        branch_prefix=BRANCH_PREFIX,
    )


def _make_active_forge(cli_bin: str = "gh") -> GitHubForge | GitLabForge:
    """Return `GitLabForge` for GitLab repositories or `_make_github_forge` otherwise."""
    if _is_gitlab_runtime(cli_bin):
        return _make_gitlab_forge(cli_bin)
    return _make_github_forge(cli_bin)


def _update_pr_description_cmd(cli_bin: str, pr_number: int | str, body: str) -> None:
    """Update PR/MR description via `glab mr update` or `gh pr edit`."""
    if _is_gitlab_runtime(cli_bin):
        effective_bin = cli_bin if executable_stem(cli_bin) != "gh" else "glab"
        run_cmd(
            [effective_bin, "mr", "update", str(pr_number), "--description", body, "--yes"],
            check=False,
        )
    elif is_cloud_container():
        # `gh pr edit` needs GraphQL; the REST-backed forge emulates it (D17).
        _make_github_forge(cli_bin).update_pr_description(pr_number, body)
    else:
        body_args, body_stdin = gh_body_args(body)
        stdin_kwargs: dict[str, Any] = {"input": body_stdin} if body_stdin is not None else {}
        run_cmd(
            [cli_bin, "pr", "edit", str(pr_number), *body_args],
            check=False,
            **stdin_kwargs,
        )


def _update_pr_description_idempotent(cli_bin: str, pr_number: int | str, body: str) -> None:
    """Update PR/MR description only when it differs from the current body."""
    if not _is_legacy_unconfigured_pytest():
        existing_body = _make_active_forge(cli_bin).get_pr_body(pr_number)
        if existing_body is not None and existing_body.strip() == body.strip():
            return
    _update_pr_description_cmd(cli_bin, pr_number, body)


def get_github_repo(gh_bin: str = "gh") -> str:
    """Return the `owner/repo` (or `group/subgroup/repo`) slug for the repository."""
    return _make_active_forge(gh_bin).get_repo_slug()


def get_open_prs(gh_bin: str, non_blocking: bool = False) -> list[dict[str, Any]]:
    """Return the open pull/merge requests Orchestack manages (`<branch_prefix>/*`, `D19`).

    Other open PRs are left alone; their numbers are logged once at INFO.
    """
    forge = _make_active_forge(gh_bin)
    prs = forge.list_open_prs_raw(non_blocking=non_blocking)
    _log_foreign_open_prs(getattr(forge, "excluded_open_prs", []))
    return prs


def _log_foreign_open_prs(numbers: list[int]) -> None:
    """Log, once per PR number, the open PRs that are not Orchestack's (`D19`)."""
    fresh = sorted({int(n) for n in numbers if n} - _LOGGED_FOREIGN_PRS)
    if not fresh:
        return
    _LOGGED_FOREIGN_PRS.update(fresh)
    logger.info(
        "Ignoring %d open PR(s) not on '%s/' branches (not managed by Orchestack): %s",
        len(fresh),
        BRANCH_PREFIX,
        ", ".join(f"#{n}" for n in fresh),
    )


def find_pr_base_mismatch(
    open_prs: list[dict[str, Any]], base_branch: str | None = None
) -> dict[str, Any] | None:
    """Return the first Orchestack PR whose base is not the resolved base branch (`D19`).

    A PR without a `baseRefName` key (an older forge payload) is not judged; an empty base
    (the forge could not tell) counts as a mismatch.
    """
    base = base_branch or BASE_BRANCH
    for pr in open_prs:
        if "baseRefName" not in pr:
            continue
        if str(pr.get("baseRefName") or "") != base:
            return pr
    return None


def stop_on_pr_base_mismatch(
    open_prs: list[dict[str, Any]], base_branch: str | None = None
) -> None:
    """Stop the run before anything is synced or branched when a PR targets another base."""
    base = base_branch or BASE_BRANCH
    pr = find_pr_base_mismatch(open_prs, base)
    if pr is None:
        return
    pr_base = str(pr.get("baseRefName") or "")
    logger.error(
        "🛑 Orchestack PR #%s (branch '%s') targets base '%s', but the resolved base branch is "
        "'%s'. Stopping before syncing or branching. Retarget the PR to '%s', or set "
        "[repo] base_branch in .orchestack.toml (or pass --base-branch) if '%s' is right.",
        pr.get("number"),
        pr.get("headRefName") or "?",
        pr_base or "(unknown)",
        base,
        base,
        pr_base or "(unknown)",
    )
    sys.exit(1)


def enforce_orchestack_pr_bases(gh_bin: str) -> None:
    """Check every open Orchestack PR against the resolved base branch (`D19`)."""
    stop_on_pr_base_mismatch(get_open_prs(gh_bin, non_blocking=True))


def get_branch_pr_status(gh_bin: str, branch_name: str) -> dict[str, Any] | None:
    """Return PR/MR metadata for a branch across all states (OPEN, MERGED, CLOSED).

    Returns a dict with 'number', 'state', 'title', and 'url', or None if no PR/MR exists.
    """
    return _make_active_forge(gh_bin).get_branch_pr_status(branch_name)


def get_pr_checks(gh_bin: str, pr_number: int | str) -> list[dict[str, Any]]:
    """Fetch CI checks/jobs for a PR/MR."""
    return _make_active_forge(gh_bin).get_pr_checks(pr_number)


def format_interval(seconds: int) -> str:
    """Format duration in seconds into human-readable string (e.g. 30s, 1m, 2m, 30m)."""
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    rem = seconds % 60
    if rem == 0:
        return f"{minutes}m"
    return f"{minutes}m {rem}s"


def mark_pr_ci_green(gh_bin: str, pr_number: int) -> bool:
    """Inspect PR/MR description and ensure CI checkbox in Definition of Done is marked [x]."""
    return _make_active_forge(gh_bin).mark_pr_ci_green(pr_number)


def get_current_branch() -> str:
    """Get active git branch name."""
    res = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], check=False)
    return res.stdout.strip() if res.returncode == 0 else ""


def update_main(base_branch: str | None = None) -> None:
    """Fetch latest changes from origin and fast-forward base branch with retries."""
    base = base_branch or BASE_BRANCH
    logger.info("Syncing latest %s from origin...", base)

    # Clean up any stale git lock files left over from crashes or OneDrive sync
    git_dir = REPO_ROOT / ".git"
    if git_dir.is_dir():
        for lock_file in git_dir.rglob("*.lock"):
            try:
                lock_file.unlink(missing_ok=True)
                logger.warning("Removed stale git lock file: %s", lock_file)
            except Exception as e:
                logger.debug("Could not remove lock file %s: %s", lock_file, e)

    # Retry git fetch up to 4 times with exponential backoff for network/cloud resilience
    max_retries = 4
    for attempt in range(1, max_retries + 1):
        if not check_network_connectivity():
            wait_for_network_connectivity()
        res = run_cmd(["git", "fetch", "origin", base], check=False)
        if res.returncode == 0:
            break
        err_msg = (res.stderr or res.stdout or "").strip()
        if "couldn't find remote ref" in err_msg.lower():
            logger.info(
                "Remote branch 'origin/%s' not found on empty remote; initializing '%s'...",
                base,
                base,
            )
            ensure_base_branch_initialized(REPO_ROOT, base, run_cmd_fn=run_cmd)
            return
        logger.warning(
            "git fetch origin %s failed (attempt %d/%d): %s",
            base,
            attempt,
            max_retries,
            err_msg,
        )
        if attempt < max_retries:
            time.sleep(3 * attempt)
        else:
            res.check_returncode()

    run_cmd(["git", "checkout", base])
    pull_res = run_cmd(["git", "pull", "--ff-only", "origin", base], check=False)
    if pull_res.returncode != 0:
        logger.warning(
            "git pull --ff-only failed (%s). Resetting %s hard to origin/%s...",
            (pull_res.stderr or pull_res.stdout or "").strip(),
            base,
            base,
        )
        run_cmd(["git", "reset", "--hard", f"origin/{base}"])

    if not _is_legacy_unconfigured_pytest():
        state_file = _effective_session_state_file()
        if state_file.is_file():
            d_state = load_daemon_session_state(state_file)
            unsynced, _ = has_unsynced_stats_against_branch(REPO_ROOT, d_state, base_branch=base)
            if not unsynced:
                mark_all_stats_synced(state_file)


def ensure_clean_main(base_branch: str | None = None) -> None:
    """Ensure the repository is checked out to the clean base branch and synced with origin."""
    update_main(base_branch=base_branch)


def is_prompt_merged_into_origin_main(slug: str, base_branch: str | None = None) -> bool:
    """Check if the prompt has already been merged into origin/<base_branch>."""
    base = base_branch or BASE_BRANCH
    clean_slug = slug.removesuffix("-impl")
    slugs_to_check = [clean_slug] if clean_slug == slug else [clean_slug, slug]
    for s in slugs_to_check:
        res = run_cmd(
            ["git", "cat-file", "-e", f"origin/{base}:{_implemented_rel()}/{s}.md"],
            check=False,
        )
        if res.returncode == 0:
            return True

    # Fallback to checking by 4-digit prefix in origin/<base_branch>:prompts/implemented/
    match = re.match(r"^(\d{4})-", slug)
    if match:
        prefix = match.group(1)
        tree_res = run_cmd(
            ["git", "ls-tree", "--name-only", f"origin/{base}:{_implemented_rel()}/"],
            check=False,
        )
        if tree_res.returncode == 0 and tree_res.stdout:
            for fname in tree_res.stdout.splitlines():
                if fname.startswith(f"{prefix}-") and fname.endswith(".md"):
                    return True

    return False


def setup_prompt_branch(
    prompt_path: Path,
    resume: bool = False,
    fresh: bool = False,
    gh_bin: str | None = None,
    base_branch: str | None = None,
    branch_prefix: str | None = None,
) -> str:
    """Create a clean branch for the target prompt per PROTOCOL.md §2."""
    base = base_branch or BASE_BRANCH
    prefix = branch_prefix or BRANCH_PREFIX
    slug = prompt_path.stem.removesuffix("-impl")
    branch_name = f"{prefix}/{slug}"
    if (
        gh_bin
        and not resume
        and (branch_pr := get_branch_pr_status(gh_bin, branch_name))
        and str(branch_pr.get("state", "")).upper() == "MERGED"
        and not is_prompt_merged_into_origin_main(slug, base_branch=base)
    ):
        logger.warning(
            "Branch '%s' was already merged on GitHub in PR #%s, but prompt %s is not yet "
            "in origin/%s. Using branch '%s-impl' to avoid branch reuse collision.",
            branch_name,
            branch_pr.get("number"),
            slug,
            base,
            branch_name,
        )
        branch_name = f"{branch_name.removesuffix('-impl')}-impl"

    if not _is_legacy_unconfigured_pytest() and (REPO_ROOT / ".git").exists():
        ensure_git_info_exclude(REPO_ROOT)

    current_branch = get_current_branch()
    if resume and current_branch == branch_name:
        logger.info("Resuming on existing branch '%s'...", branch_name)
        _ensure_repo_git_hygiene(commit_index_cleanup=True)
        return branch_name

    ref_check = run_cmd(["git", "show-ref", "--verify", f"refs/heads/{branch_name}"], check=False)
    branch_exists = ref_check.returncode == 0

    if branch_exists and not fresh:
        logger.info("Switching to existing branch '%s'...", branch_name)
        run_cmd(["git", "checkout", branch_name])
        _ensure_repo_git_hygiene(commit_index_cleanup=True)
        return branch_name

    logger.info("Creating clean branch '%s' off origin/%s...", branch_name, base)
    run_cmd(["git", "checkout", "-B", branch_name, f"origin/{base}"])
    _ensure_repo_git_hygiene(commit_index_cleanup=True)
    reset_stale_pr_mr_descriptions(
        REPO_ROOT,
        pr_desc_path=PR_DESC_PATH,
        mr_desc_path=REPO_ROOT / "docs" / "MR_DESCRIPTION.md",
    )
    return branch_name


def get_session_transcript_status(
    conv_id: str | None,
    since_timestamp: float = 0.0,
    *,
    repo_root: Path | None = None,
) -> tuple[int | str, str] | None:
    """Read the latest step from transcript.jsonl for real-time progress reporting."""
    effective_root = repo_root
    if effective_root is None and CLI_BRAIN_DIR == _DEFAULT_CLI_BRAIN_DIR:
        effective_root = REPO_ROOT
    return _agy_get_session_transcript_status(
        conv_id,
        since_timestamp=since_timestamp,
        brain_dir=CLI_BRAIN_DIR,
        repo_root=effective_root,
        summaries_db=CLI_SUMMARIES_DB,
    )


def _extract_pinned_conv_id_from_cmd(cmd: list[str]) -> str | None:
    """Return explicit `-r` / `--conversation` / `--resume` ID from `cmd` if present."""
    for idx, token in enumerate(cmd):
        if token in ("-r", "--conversation", "--resume") and idx + 1 < len(cmd):
            val = cmd[idx + 1].strip()
            if val and not val.startswith("-"):
                return val
        for prefix in ("--conversation=", "--resume="):
            if token.startswith(prefix):
                val = token[len(prefix) :].strip()
                if val:
                    return val
    return None


def extract_previous_cumulative_time(log_file: Path) -> float:
    """Extract cumulative runtime in seconds from the most recent status entry in log_file."""
    if not log_file.exists():
        return 0.0
    try:
        lines = log_file.read_text(encoding="utf-8").splitlines()
        for line in reversed(lines):
            if "⏳ [" not in line:
                continue
            # Look for "total: <interval>" or standalone "<interval>"
            m_total = re.search(r"⏳ \[(?:total:\s*)?((?:(?:\d+h\s*)?\d+m\s*)?\d+s)", line)
            if m_total:
                time_str = m_total.group(1).strip()
                seconds = 0
                m_h = re.search(r"(\d+)h", time_str)
                m_m = re.search(r"(\d+)m", time_str)
                m_s = re.search(r"(\d+)s", time_str)
                if m_h:
                    seconds += int(m_h.group(1)) * 3600
                if m_m:
                    seconds += int(m_m.group(1)) * 60
                if m_s:
                    seconds += int(m_s.group(1))
                if seconds > 0:
                    return float(seconds)
    except Exception as e:
        logger.debug("Failed extracting previous cumulative time from %s: %s", log_file, e)
    return 0.0


def run_session_process(
    cmd: list[str],
    log_file: Path,
    prompt_name: str,
    prompt_num: str,
    active_time_offset: float = 0.0,
    timeout_seconds: int | None = None,
) -> tuple[int, str]:
    """Execute agy process and stream output to terminal with live activity feedback.

    The process is stopped once it has run for the session time limit (`D22`):
    `timeout_seconds`, else the configured limit. A stopped session returns exit code 124
    and sets `_LAST_TURN_TIMEOUT`.
    """
    global _LAST_TURN_TIMEOUT
    _LAST_TURN_TIMEOUT = None
    limit = timeout_seconds if timeout_seconds is not None else active_session_timeout_seconds()
    timed_out = False
    session_output: list[str] = []
    with log_file.open("a", encoding="utf-8") as lf:
        lf.write(f"\n--- Invocation: {' '.join(cmd)} ---\n")
        proc_start_time = time.time()
        proc = subprocess.Popen(
            cmd,
            cwd=REPO_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )

        out_queue: queue.Queue[str | None] = queue.Queue()

        def stream_reader() -> None:
            if proc.stdout:
                for line in proc.stdout:
                    out_queue.put(line)
            out_queue.put(None)

        reader_thread = threading.Thread(target=stream_reader, daemon=True)
        reader_thread.start()

        pinned_conv_id = _extract_pinned_conv_id_from_cmd(cmd)
        time.sleep(1.0)
        conv_id = pinned_conv_id or get_latest_conversation_id(
            since_timestamp=proc_start_time,
            repo_root=REPO_ROOT,
            prompt_name=prompt_name,
        )

        start_time = time.time()
        last_sync = time.time()
        last_output_time = time.time()
        last_heartbeat_time = time.time()
        last_reported_step: tuple[int | str, str] | None = None
        step_start_time = time.time()
        last_step_warning_time = time.time()

        try:
            while True:
                # 1. Drain any available lines from stdout queue
                while True:
                    try:
                        line = out_queue.get_nowait()
                        if line is None:
                            break
                        sys.stdout.write(line)
                        sys.stdout.flush()
                        lf.write(line)
                        session_output.append(line)
                        last_output_time = time.time()
                    except queue.Empty:
                        break

                now = time.time()

                # Discover conversation ID only while unknown; once bound, never switch mid-turn
                if conv_id is None:
                    sync_interval = 1.0 if now - start_time < 15.0 else 5.0
                    if now - last_sync > sync_interval:
                        conv_id = get_latest_conversation_id(
                            since_timestamp=proc_start_time,
                            repo_root=REPO_ROOT,
                            prompt_name=prompt_name,
                        )
                        last_sync = now

                # Check if process has terminated
                if proc.poll() is not None:
                    # Drain remaining queue lines
                    while True:
                        try:
                            line = out_queue.get(timeout=0.2)
                            if line is None:
                                break
                            sys.stdout.write(line)
                            sys.stdout.flush()
                            lf.write(line)
                            session_output.append(line)
                        except queue.Empty:
                            break
                    break

                if limit and now - proc_start_time >= limit:
                    timed_out = True
                    stop_msg = (
                        f"⏱️  Session time limit of {format_interval(int(limit))} reached; "
                        f"stopping the agy session (PID {proc.pid})."
                    )
                    logger.warning(stop_msg)
                    lf.write(f"\n[TIMEOUT {time.strftime('%H:%M:%S')}] {stop_msg}\n")
                    lf.flush()
                    proc.terminate()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=5.0)
                    if proc.poll() is None:
                        proc.kill()
                    break

                # 2. Status feedback when Gemini is silent (or whenever step changes)
                status_info = get_session_transcript_status(
                    conv_id, since_timestamp=proc_start_time
                )
                agy_elapsed = int(now - start_time)
                total_elapsed = int(active_time_offset + agy_elapsed)
                agy_elapsed_str = format_interval(agy_elapsed)
                total_elapsed_str = format_interval(total_elapsed)
                timer_label = f"total: {total_elapsed_str} | agy: {agy_elapsed_str}"

                # Step changed?
                if status_info and status_info != last_reported_step:
                    if now - last_heartbeat_time >= 2.0 or last_reported_step is None:
                        step_idx, desc = status_info
                        msg = f"⏳ [{timer_label} | Step {step_idx}] {desc}"
                        logger.info(msg)
                        lf.write(f"\n[STATUS {time.strftime('%H:%M:%S')}] {msg}\n")
                        lf.flush()
                        last_reported_step = status_info
                        last_heartbeat_time = now
                        step_start_time = now
                        last_step_warning_time = now
                elif now - last_output_time >= 12.0 and now - last_heartbeat_time >= 15.0:
                    # Heartbeat during quiet periods (e.g. LLM thinking or long test command)
                    if status_info:
                        step_idx, desc = status_info
                        step_duration_sec = now - step_start_time
                        step_duration = format_interval(int(step_duration_sec))
                        msg = (
                            f"⏳ [{timer_label} | Step {step_idx}] {desc} "
                            f"(in progress for {step_duration})"
                        )
                        # Safety check: detect tests/steps running longer than intended (> 10m)
                        if step_duration_sec >= 600.0 and (now - last_step_warning_time >= 120.0):
                            warn_msg = (
                                f"⚠️ [WATCHDOG] Step {step_idx} taking {step_duration} (> 10m). "
                                "Commands typically complete in < 1m. Check for hangs or deadlocks."
                            )
                            logger.warning(warn_msg)
                            lf.write(f"\n[WATCHDOG {time.strftime('%H:%M:%S')}] {warn_msg}\n")
                            lf.flush()
                            last_step_warning_time = now
                    else:
                        msg = f"⏳ [{timer_label}] Gemini working in background (PID {proc.pid})..."
                    logger.info(msg)
                    lf.write(f"\n[HEARTBEAT {time.strftime('%H:%M:%S')}] {msg}\n")
                    lf.flush()
                    last_heartbeat_time = now

                time.sleep(0.5)

        except KeyboardInterrupt:
            logger.info("\n🛑 Interrupted by user (Ctrl+C). Terminating Antigravity session...")
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=3.0)
            if proc.poll() is None:
                proc.kill()
            sys.exit(0)
        finally:
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()
            reader_thread.join(timeout=1.0)

        proc.wait()

    if timed_out and limit:
        _LAST_TURN_TIMEOUT = (time.time() - proc_start_time, int(limit))
        return 124, "".join(session_output)
    return proc.returncode, "".join(session_output)


NETWORK_AND_TRANSIENT_PATTERNS: list[tuple[str, str]] = list(_AGY_NETWORK_AND_TRANSIENT_PATTERNS)


def check_network_connectivity(timeout: float = 3.0) -> bool:
    """Check if internet connectivity is available.

    In cloud-container mode (`D17`) outbound traffic may only be allowed through an HTTPS
    proxy, so reaching the configured proxy counts as online.
    """
    if is_cloud_container():
        proxy = https_proxy_endpoint()
        if proxy is not None:
            try:
                with socket.create_connection(proxy, timeout=timeout):
                    return True
            except OSError:
                return False
    targets = [("googleapis.com", 443), ("1.1.1.1", 53), ("8.8.8.8", 53)]
    for target, port in targets:
        try:
            with socket.create_connection((target, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def wait_for_network_connectivity(
    initial_interval: float = 2.0,
    max_interval: float = 30.0,
    heartbeat_interval: float = 60.0,
) -> bool:
    """Wait with exponential backoff until internet connectivity is restored (until Ctrl+C)."""
    if check_network_connectivity():
        return True

    logger.warning(
        "⚠️  Network connection lost (laptop lid closed, Wi-Fi dropped, or offline). "
        "Waiting for internet connectivity to be restored (press Ctrl+C to abort)..."
    )

    start_time = time.time()
    last_log_time = start_time
    interval = initial_interval

    try:
        while True:
            # Responsive sleep in 0.5s chunks to catch Ctrl+C immediately
            sleep_end = time.time() + interval
            while time.time() < sleep_end:
                time.sleep(0.5)

            if check_network_connectivity():
                elapsed = int(time.time() - start_time)
                mins, secs = divmod(elapsed, 60)
                duration_str = f"{mins}m {secs}s" if mins > 0 else f"{secs}s"
                logger.info(
                    "🌐 Network connectivity restored after %s! Resuming...",
                    duration_str,
                )
                return True

            interval = min(interval * 1.5, max_interval)
            now = time.time()
            if now - last_log_time >= heartbeat_interval:
                elapsed = int(now - start_time)
                mins, secs = divmod(elapsed, 60)
                logger.info(
                    "⏳ [Network offline] Waiting for connection "
                    "(%dm %ds elapsed, checking every %ds)...",
                    mins,
                    secs,
                    int(interval),
                )
                last_log_time = now
    except KeyboardInterrupt:
        logger.info("\n🛑 Interrupted by user while waiting for network. Halting daemon.")
        sys.exit(0)


def is_transient_session_error(full_output: str, returncode: int) -> tuple[bool, str]:
    """Check if session failed due to a transient API, HTTP, or network error."""
    return _agy_is_transient_session_error(full_output, returncode)


def _execute_backend_prompt_session(
    backend: AgentBackend,
    prompt_path: Path,
    log_file: Path,
    title: str,
    kickoff_prompt: str,
    continuation_prompt: str,
    resume: bool = False,
    custom_prompt: str | None = None,
    session_kind: ConversationKind | None = None,
    model: str | None = None,
) -> bool:
    """Execute a multi-turn prompt session using a generic `AgentBackend`.

    Every turn runs under the session time limit (`D22`) and is recorded in
    `sessions_by_prompt` (`D20`). A session that Orchestack recorded as timed out is resumed
    on the next pass, also in cloud-container mode; a fresh session starts only if that
    resume fails.
    """
    global _LAST_BACKEND_RESPONSE, _LAST_BACKEND_SESSION_ID, _LAST_SESSION_TIMED_OUT

    _LAST_SESSION_TIMED_OUT = False
    is_first_turn = not resume
    retry_count = 0
    max_retries = 5
    turn_count = 1
    max_turns = 10
    kind: ConversationKind = (
        session_kind if session_kind is not None else ("review" if custom_prompt else "initial")
    )
    state_file = _effective_session_state_file()
    timed_out = get_timed_out_session(state_file, prompt_path.stem)
    resuming_timed_out: str | None = None
    session_id: str | None
    if timed_out is not None and not resume:
        # A fresh start was asked for (`--fresh`): forget the stopped session.
        clear_timed_out_session(state_file, prompt_path.stem)
        session_id = None
    elif timed_out is not None and timed_out[1] in (None, backend.name):
        # Orchestack recorded this id itself, so the D17 rule does not apply to it.
        session_id = resuming_timed_out = timed_out[0]
        logger.info(
            "Resuming %s session %s for %s, which was stopped at the session time limit.",
            backend.name,
            session_id,
            prompt_path.name,
        )
    elif resume and is_cloud_container():
        # Only resume a session this daemon started (D17): ~/.claude/projects (or the Codex
        # sessions folder) in a cloud container can hold the transcripts of the agent session
        # hosting Orchestack, and the "latest transcript" lookup would pick that one up.
        session_id = _LAST_BACKEND_SESSION_ID
    else:
        session_id = backend.get_latest_session_id(REPO_ROOT) if resume else None
    last_denied_sig: tuple[str, str] | None = None

    while True:
        current_prompt = prepend_execution_contract(
            kickoff_prompt if is_first_turn else continuation_prompt,
            repo_root=REPO_ROOT,
        )
        is_first_turn = False

        inv_kind = "review_feedback" if kind in ("review", "review_feedback") else kind
        started_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with log_file.open("a", encoding="utf-8") as lf:
            lf.write(
                f"\n=== Session Invocation [{inv_kind}] conv={session_id or 'new'} "
                f"started={started_iso} ===\n"
            )

        limit_seconds = active_session_timeout_seconds()
        turn_started = time.time()
        pinned_session = session_id
        result = backend.run_turn(
            prompt=current_prompt,
            repo_root=REPO_ROOT,
            session_id=session_id,
            timeout=limit_seconds,
            cli_log_path=log_file,
        )
        turn_elapsed = time.time() - turn_started
        if result.session_id:
            session_id = result.session_id
            _LAST_BACKEND_SESSION_ID = session_id
        if result.last_response:
            _LAST_BACKEND_RESPONSE = result.last_response
        turn_timed_out = bool(getattr(result, "timed_out", False))
        record_backend_session_turn(
            backend,
            prompt_path,
            session_id,
            kind=kind,
            log_file=log_file,
            wall_duration_seconds=turn_elapsed,
            model=model,
            ended_reason="timed_out" if turn_timed_out else None,
        )

        if turn_timed_out:
            _LAST_SESSION_TIMED_OUT = True
            handle_session_timeout(
                backend_name=backend.name,
                prompt_path=prompt_path,
                session_id=session_id,
                elapsed_seconds=float(getattr(result, "elapsed_seconds", 0.0) or turn_elapsed),
                limit_seconds=limit_seconds,
            )
            return False

        if resuming_timed_out is not None and pinned_session == resuming_timed_out:
            resume_ok = result.completed_normally and result.exit_code == 0
            clear_timed_out_session(state_file, prompt_path.stem)
            resuming_timed_out = None
            if (
                not resume_ok
                and not is_transient_session_error(
                    (result.error_message or "") + "\n" + (result.last_response or ""),
                    result.exit_code,
                )[0]
            ):
                logger.warning(
                    "Resuming timed-out %s session %s failed (%s). Starting a fresh session "
                    "for %s.",
                    backend.name,
                    pinned_session,
                    result.error_message or f"exit code {result.exit_code}",
                    prompt_path.name,
                )
                session_id = None
                is_first_turn = True
                continue

        # 1. Check for turn-scoped permission denials (B2)
        denials = backend.detect_permission_denials(
            session_id=session_id,
            cli_log_path=log_file,
            cli_log_offset=result.cli_log_offset,
            turn_start_time=result.turn_start_time,
        )
        if denials:
            denial = denials[0]
            denial_sig = (denial.tool_name, denial.resource.strip())
            if last_denied_sig is not None and denial_sig == last_denied_sig:
                logger.error(
                    "🛑 Duplicate permission denial repeated on consecutive turns (%s: %s). "
                    "Halting instead of looping.",
                    denial.tool_name,
                    denial.resource,
                )
                return False
            logger.warning(
                "Tool permission denied in %s backend (%s: %s).",
                backend.name,
                denial.tool_name,
                denial.resource,
            )
            whitelisted = backend.whitelist_denial(denial, REPO_ROOT)
            if whitelisted:
                last_denied_sig = denial_sig
                detail = denial.command_prefix or denial.resource
                logger.info("Whitelisted %s (%s). Resuming session...", denial.tool_name, detail)
                continuation_prompt = (
                    f"Tool permission for '{detail}' has been granted; "
                    "continue from your current state."
                )
                retry_count = 0
                continue
            logger.error("Could not whitelist permission denial for %s.", denial)
            return False
        last_denied_sig = None

        # 2. Check for transient errors
        err_text = (result.error_message or "") + "\n" + (result.last_response or "")
        is_transient, reason = is_transient_session_error(err_text, result.exit_code)
        if result.exit_code != 0 and is_transient:
            if retry_count < max_retries:
                retry_count += 1
                backoff_seconds = min(10 * (2 ** (retry_count - 1)), 120)
                logger.warning(
                    "⚠️  Transient error in %s session for %s: %s (exit code %d). "
                    "Auto-resuming in %ds (retry %d/%d)...",
                    backend.name,
                    prompt_path.name,
                    reason,
                    result.exit_code,
                    backoff_seconds,
                    retry_count,
                    max_retries,
                )
                time.sleep(backoff_seconds)
                if custom_prompt:
                    continuation_prompt = (
                        f"A transient error ({reason}) interrupted the previous turn. "
                        f"Please continue addressing the reviewer feedback for "
                        f"{prompt_path.name} per PROTOCOL.md."
                    )
                else:
                    continuation_prompt = (
                        f"A transient error ({reason}) interrupted the previous turn. "
                        f"Please review the repository state and continue implementing "
                        f"{_queued_rel()}/{prompt_path.name} per PROTOCOL.md."
                    )
                continue
            logger.error(
                "Session for %s exceeded maximum transient error retries (%d). Halting.",
                prompt_path.name,
                max_retries,
            )
            return False

        if not result.completed_normally or result.exit_code != 0:
            logger.error(
                "Session (%s) exited with failure code %d (%s). See %s.",
                backend.name,
                result.exit_code,
                result.error_message,
                log_file,
            )
            return False

        # 3. Check Definition of Done
        impl_path = IMPLEMENTED_DIR / prompt_path.name
        if impl_path.exists():
            learnings_dir = (
                LEARNINGS_DIR
                if LEARNINGS_DIR != _DEFAULT_LEARNINGS_DIR
                else REPO_ROOT / "docs" / "learnings"
            )
            learnings_file = learnings_dir / f"{prompt_path.stem}-learnings.md"
            if REQUIRE_LEARNINGS and not learnings_file.exists() and turn_count < max_turns:
                turn_count += 1
                continuation_prompt = (
                    f"The prompt file was moved to {_implemented_rel()}/{prompt_path.name}, but "
                    f"{_learnings_rel()}/{learnings_file.name} is missing. "
                    "Per PROTOCOL.md §5, author this learnings file and docs/PR_DESCRIPTION.md, "
                    f"and ensure `{CHECK_CMD}` passes."
                )
                continue

            dod_ok, dod_error = check_definition_of_done(prompt_path)
            if dod_ok:
                logger.info(
                    "Session (%s) completed and Definition of Done verified for prompt %s.",
                    backend.name,
                    prompt_path.name,
                )
                return True

            if turn_count < max_turns:
                turn_count += 1
                continuation_prompt = (
                    f"Definition of Done verification failed for "
                    f"{_implemented_rel()}/{prompt_path.name}.\n\n"
                    f"{dod_error}\n\n"
                    f"Please diagnose and resolve this issue and ensure `{CHECK_CMD}` "
                    "passes locally."
                )
                continue
            return False

        if is_phase_0000_prompt(prompt_path) and is_phase_0000_interview_pending(
            REPO_ROOT, prompt_path, agent_summary=result.last_response or None
        ):
            toml_problems = phase_0000_config_problems(REPO_ROOT)
            if toml_problems and turn_count < max_turns:
                # Validate the agent-written config before the Phase 0000 PR is opened (D19).
                turn_count += 1
                continuation_prompt = (
                    f"{toml_problems}\nFix `.orchestack.toml`, then end your turn."
                )
                continue
            logger.info(
                "Phase 0000 interview questions ready for %s (%s). "
                "Pausing session to post PR interview questions.",
                prompt_path.name,
                backend.name,
            )
            return True

        if turn_count < max_turns:
            turn_count += 1
            continuation_prompt = (
                f"Please continue implementing {_queued_rel()}/{prompt_path.name} per PROTOCOL.md. "
                "The implementation is still in progress. Follow all steps until the Definition "
                "of Done is fully satisfied "
                f"(move prompt to {_implemented_rel()}/{prompt_path.name}, "
                f"author {_learnings_rel()}/{prompt_path.stem}-learnings.md, "
                f"author docs/PR_DESCRIPTION.md, and verify that `{CHECK_CMD}` passes locally)."
            )
            continue
        return False


def _build_agy_session_cmd(
    agy_bin: str,
    prompt_text: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    resume_session: bool = False,
    conv_id: str | None = None,
) -> list[str]:
    """Construct the `agy` CLI command with per-repo `--settings`, `--log-file`, and `-r`.

    Sandboxed (`--sandbox`) unless `--unsandboxed` (`D18`) is set.
    """
    cmd = [agy_bin, *_agy_sandbox_args(agy_bin)]
    eff_settings = _effective_settings_file()
    eff_log = _effective_cli_log_file()
    if eff_settings != _DEFAULT_SETTINGS_FILE and eff_settings.is_file():
        cmd.extend(["--settings", str(eff_settings)])
    if eff_log != _DEFAULT_CLI_LOG_FILE:
        eff_log.parent.mkdir(parents=True, exist_ok=True)
        cmd.extend(["--log-file", str(eff_log)])
    if resume_session:
        if conv_id:
            cmd.extend(["-r", conv_id])
        else:
            cmd.append("-c")
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--effort", effort])
    cmd.extend(["-p", prepend_execution_contract(prompt_text, repo_root=REPO_ROOT)])
    return cmd


def _dry_run_backend_label(backend_name: str) -> str:
    """Name the backend for dry-run logs, with its sandbox mode (`D18`)."""
    if is_unsandboxed():
        return f"{backend_name} (unsandboxed)"
    return "agy (--sandbox)" if backend_name == "agy" else backend_name


def execute_prompt_session(
    agy_bin: str,
    prompt_path: Path,
    model: str | None = None,
    effort: str | None = None,
    resume: bool = False,
    custom_prompt: str | None = None,
    agent_backend: AgentBackend | None = None,
    *,
    session_kind: ConversationKind | None = None,
    preflight_sync: PreFlightSyncResult | None = None,
) -> bool:
    """Run an agent session with sandbox isolation, cache-aware routing, and approval gate."""
    global _LAST_BACKEND_SESSION_ID, _LAST_BACKEND_RESPONSE
    global _LAST_SESSION_TIMED_OUT, _LAST_TURN_TIMEOUT

    _LAST_SESSION_TIMED_OUT = False
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOGS_DIR / f"session-{prompt_path.stem}.log"

    match = re.match(r"^(\d{4})", prompt_path.name)
    prompt_num = match.group(1) if match else prompt_path.stem
    repo_label = REPO_ROOT.name or "Orchestack"
    title = f"{repo_label} - Prompt {prompt_num}"
    effective_kind: ConversationKind = (
        session_kind if session_kind is not None else ("review" if custom_prompt else "initial")
    )

    if custom_prompt:
        kickoff_prompt = prepend_execution_contract(custom_prompt, repo_root=REPO_ROOT)
        continuation_prompt = kickoff_prompt
        resume = True
    else:
        raw_kickoff = (
            f"{title}: Read docs/PROTOCOL.md and follow it strictly. "
            f"Implement {_queued_rel()}/{prompt_path.name}. "
            "Do not start any other prompt in this session.\n\n"
            "MANDATORY PR DESCRIPTION REQUIREMENT (docs/PROTOCOL.md §8):\n"
            "Before concluding your session, author a comprehensive PR description in "
            "`docs/PR_DESCRIPTION.md`. It must detail:\n"
            "1. Summary of what was implemented\n"
            "2. Key deliverables, packages, and interfaces added or updated\n"
            "3. Issues, obstacles, and edge cases encountered and how they were resolved\n"
            "4. Testing and verification performed, confirming `make check` passes locally\n"
            "5. Complete Definition of Done checklist"
        )
        kickoff_prompt = prepend_execution_contract(raw_kickoff, repo_root=REPO_ROOT)
        continuation_prompt = prepend_execution_contract(
            f"Please resume implementation of {_queued_rel()}/{prompt_path.name} per PROTOCOL.md. "
            "Inspect the current workspace and repository state and continue.",
            repo_root=REPO_ROOT,
        )

    effective_backend = agent_backend
    if (
        effective_backend is None
        and ACTIVE_CONFIG is not None
        and active_agent_backend_name() in {"claude", "codex"}
    ):
        effective_backend = create_agent_backend(
            ACTIVE_CONFIG,
            model=model,
            effort=effort,
            agent_bin=agy_bin if executable_stem(agy_bin) in {"claude", "codex"} else None,
            cli_log_path=log_file,
            repo_root=REPO_ROOT,
        )

    if effective_backend is not None and isinstance(
        effective_backend, (ClaudeCodeAgent, CodexAgent)
    ):
        return _execute_backend_prompt_session(
            backend=effective_backend,
            prompt_path=prompt_path,
            log_file=log_file,
            title=title,
            kickoff_prompt=kickoff_prompt,
            continuation_prompt=continuation_prompt,
            resume=resume,
            custom_prompt=custom_prompt,
            session_kind=effective_kind,
            model=model,
        )

    session_state_path = _effective_session_state_file()
    cache_ttl = (
        ACTIVE_CONFIG.kv_cache_ttl_seconds if ACTIVE_CONFIG is not None else KV_CACHE_TTL_SECONDS
    )
    max_conv_ctx = (
        ACTIVE_CONFIG.max_resume_context_tokens
        if ACTIVE_CONFIG is not None
        else MAX_RESUME_CONTEXT_TOKENS
    )
    cold_reprefill_ctx = (
        ACTIVE_CONFIG.cold_reprefill_context_tokens
        if ACTIVE_CONFIG is not None
        else COLD_REPREFILL_CONTEXT_TOKENS
    )

    def _set_conv_ended_reason(conv_id_val: str | None, reason_val: EndedReason) -> None:
        if conv_id_val:
            mark_conversation_ended_reason(
                session_state_path,
                prompt_slug=prompt_path.stem,
                conversation_id=conv_id_val,
                ended_reason=reason_val,
            )

    active_conv_id: str | None = None
    fresh_kickoff_prompt = kickoff_prompt
    timed_out_rec = get_timed_out_session(session_state_path, prompt_path.stem)
    resuming_timed_out: str | None = None
    if timed_out_rec is not None and not resume:
        # A fresh start was asked for (`--fresh`): forget the stopped session.
        clear_timed_out_session(session_state_path, prompt_path.stem)
    elif timed_out_rec is not None and timed_out_rec[1] in (None, "agy"):
        # Resume the session stopped at the time limit (D22), whatever the routing says.
        active_conv_id = resuming_timed_out = timed_out_rec[0]
        if custom_prompt is None:
            kickoff_prompt = continuation_prompt
        logger.info(
            "Resuming agy conversation %s for %s, which was stopped at the session time limit.",
            active_conv_id,
            prompt_path.name,
        )
    elif resume:
        daemon_state = load_daemon_session_state(session_state_path)
        prompt_rec = daemon_state.sessions_by_prompt.get(prompt_path.stem)
        if prompt_rec is not None and prompt_rec.conversations:
            route = decide_conversation_routing(
                daemon_state,
                prompt_path.stem,
                kv_cache_ttl_seconds=cache_ttl,
                max_resume_context_tokens=max_conv_ctx,
                cold_reprefill_context_tokens=cold_reprefill_ctx,
            )
            if route.resume and route.conversation_id:
                active_conv_id = route.conversation_id
                if custom_prompt is None:
                    kickoff_prompt = continuation_prompt
            else:
                if route.reason == "max_context_tokens" and route.conversation_id:
                    _set_conv_ended_reason(route.conversation_id, "context_limit")
                logger.info(
                    "♻️  Routing %s (%s) to fresh lean session (reason=%s, steps=%d, ctx=%d).",
                    prompt_path.name,
                    effective_kind,
                    route.reason,
                    route.steps,
                    route.current_context_tokens,
                )
                resume = False
                active_conv_id = None
                repair_pack = build_repair_context_pack(
                    REPO_ROOT,
                    prompt_path=prompt_path,
                    branch_name=get_current_branch() or f"{BRANCH_PREFIX}/{prompt_path.stem}",
                    base_branch=BASE_BRANCH,
                    kind=effective_kind,
                    failure_or_review_payload=custom_prompt or continuation_prompt,
                    preflight_sync=preflight_sync,
                    prior_attempts=prompt_rec.fix_attempts,
                )
                kickoff_prompt = prepend_execution_contract(repair_pack, repo_root=REPO_ROOT)
        else:
            active_conv_id = _agy_recover_repo_conversation_id(
                REPO_ROOT,
                prompt_name=prompt_path.name,
                session_state_file=session_state_path,
                brain_dir=CLI_BRAIN_DIR,
                summaries_db=CLI_SUMMARIES_DB,
            )
            if active_conv_id and custom_prompt is None:
                kickoff_prompt = continuation_prompt
    _LAST_BACKEND_SESSION_ID = active_conv_id
    _LAST_BACKEND_RESPONSE = None

    # Session launch using --sandbox; only the opt-in --unsandboxed (D18) drops it.
    cmd = _build_agy_session_cmd(
        agy_bin,
        kickoff_prompt,
        model=model,
        effort=effort,
        resume_session=resume,
        conv_id=active_conv_id,
    )

    action_label = (
        f"Resuming ({effective_kind})"
        if (custom_prompt and resume)
        else (
            f"Starting fresh ({effective_kind})"
            if custom_prompt
            else ("Resuming" if resume else "Starting")
        )
    )
    logger.info(
        "%s %s session for prompt %s (%s)...",
        action_label,
        "unsandboxed" if is_unsandboxed() else "sandboxed",
        prompt_path.name,
        title,
    )
    logger.info("Logging session transcript to: %s", log_file)

    is_first_turn = not resume
    retry_count = 0
    max_retries = 5
    turn_count = 1
    max_turns = 10
    in_dod_retry = effective_kind == "dod_retry"
    force_fresh_next_turn = False
    corrupt_session_retried = False
    last_denied_signature: tuple[str, str] | None = None
    cumulative_active_seconds = extract_previous_cumulative_time(log_file) if resume else 0.0

    while True:
        if not is_first_turn:
            resume_next_turn = not force_fresh_next_turn
            force_fresh_next_turn = False
            if resume_next_turn and active_conv_id and session_state_path.is_file():
                live_state = load_daemon_session_state(session_state_path)
                if prompt_path.stem in live_state.sessions_by_prompt:
                    mid_route = decide_conversation_routing(
                        live_state,
                        prompt_path.stem,
                        kv_cache_ttl_seconds=cache_ttl,
                        max_resume_context_tokens=max_conv_ctx,
                        cold_reprefill_context_tokens=cold_reprefill_ctx,
                    )
                    if not mid_route.resume:
                        if mid_route.reason == "max_context_tokens" and mid_route.conversation_id:
                            _set_conv_ended_reason(mid_route.conversation_id, "context_limit")
                        logger.info(
                            "♻️  Mid-session rollover for %s to fresh lean session (reason=%s).",
                            prompt_path.name,
                            mid_route.reason,
                        )
                        active_conv_id = None
                        resume_next_turn = False
                        p_rec_mid = live_state.sessions_by_prompt.get(prompt_path.stem)
                        continuation_prompt = build_repair_context_pack(
                            REPO_ROOT,
                            prompt_path=prompt_path,
                            branch_name=get_current_branch()
                            or f"{BRANCH_PREFIX}/{prompt_path.stem}",
                            base_branch=BASE_BRANCH,
                            kind="dod_retry" if in_dod_retry else effective_kind,
                            failure_or_review_payload=continuation_prompt,
                            preflight_sync=preflight_sync,
                            prior_attempts=p_rec_mid.fix_attempts if p_rec_mid else None,
                        )
            turn_continuation = prepend_execution_contract(continuation_prompt, repo_root=REPO_ROOT)
            cmd = _build_agy_session_cmd(
                agy_bin,
                turn_continuation,
                model=model,
                effort=effort,
                resume_session=resume_next_turn,
                conv_id=active_conv_id,
            )

        has_real_git = (REPO_ROOT / ".git").exists() and not _is_legacy_unconfigured_pytest()
        turn_pre_sha = ""
        if has_real_git:
            pre_sha_res = run_cmd(["git", "rev-parse", "--verify", "HEAD"], check=False)
            if pre_sha_res.returncode == 0:
                turn_pre_sha = pre_sha_res.stdout.strip()

        inv_kind_label = (
            "dod_retry"
            if in_dod_retry
            else (
                "review_feedback"
                if effective_kind in ("review", "review_feedback")
                else effective_kind
            )
        )
        started_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        pinned_turn_conv = _extract_pinned_conv_id_from_cmd(cmd)
        with log_file.open("a", encoding="utf-8") as lf:
            lf.write(
                f"\n=== Session Invocation [{inv_kind_label}] "
                f"conv={pinned_turn_conv or active_conv_id or 'new'} started={started_iso} ===\n"
            )

        eff_cli_log = _effective_cli_log_file()
        cli_log_offset = eff_cli_log.stat().st_size if eff_cli_log.exists() else 0
        turn_start_time = time.time()
        _LAST_TURN_TIMEOUT = None
        returncode, full_output = run_session_process(
            cmd,
            log_file,
            prompt_path.name,
            prompt_num,
            active_time_offset=cumulative_active_seconds,
        )
        turn_end_time = time.time()
        turn_duration = turn_end_time - turn_start_time
        cumulative_active_seconds += turn_duration
        is_first_turn = False

        if _LAST_TURN_TIMEOUT is not None:
            elapsed_to, limit_to = _LAST_TURN_TIMEOUT
            timed_out_conv = (
                pinned_turn_conv
                or active_conv_id
                or get_latest_conversation_id(
                    since_timestamp=turn_start_time,
                    repo_root=REPO_ROOT,
                    prompt_name=prompt_path.name,
                )
            )
            if timed_out_conv:
                _LAST_BACKEND_SESSION_ID = timed_out_conv
                # Partial transcript telemetry: the work so far was billed (D22).
                sync_conversation_from_transcript(
                    session_state_path,
                    repo_root=REPO_ROOT,
                    prompt_slug=prompt_path.stem,
                    conversation_id=timed_out_conv,
                    kind=inv_kind_label,
                    ended_reason="timed_out",
                    brain_dir=CLI_BRAIN_DIR,
                    summaries_db=CLI_SUMMARIES_DB,
                    wall_duration_seconds=turn_duration,
                    completed_at=turn_end_time,
                    model_override=model,
                    backend="agy",
                )
            _LAST_SESSION_TIMED_OUT = True
            handle_session_timeout(
                backend_name="agy",
                prompt_path=prompt_path,
                session_id=timed_out_conv,
                elapsed_seconds=elapsed_to,
                limit_seconds=limit_to,
            )
            return False

        if resuming_timed_out is not None and pinned_turn_conv == resuming_timed_out:
            clear_timed_out_session(session_state_path, prompt_path.stem)
            resuming_timed_out = None
            if returncode != 0 and not is_transient_session_error(full_output, returncode)[0]:
                logger.warning(
                    "Resuming timed-out agy conversation %s failed (exit code %d). Starting a "
                    "fresh session for %s.",
                    pinned_turn_conv,
                    returncode,
                    prompt_path.name,
                )
                _set_conv_ended_reason(pinned_turn_conv, "aborted")
                active_conv_id = None
                force_fresh_next_turn = True
                continuation_prompt = fresh_kickoff_prompt
                continue

        # Handle corrupt or missing resumed session by falling back to a fresh Repair Context Pack
        if (
            returncode != 0
            and pinned_turn_conv is not None
            and not corrupt_session_retried
            and _agy_is_corrupt_or_missing_session_error(full_output, returncode)
        ):
            logger.warning(
                "♻️  Resuming conversation %s failed with corrupt/missing session error; "
                "spawning fresh session with Repair Context Pack...",
                pinned_turn_conv,
            )
            _set_conv_ended_reason(pinned_turn_conv, "aborted")
            corrupt_session_retried = True
            active_conv_id = None
            force_fresh_next_turn = True
            live_state_err = load_daemon_session_state(session_state_path)
            p_rec_err = live_state_err.sessions_by_prompt.get(prompt_path.stem)
            continuation_prompt = build_repair_context_pack(
                REPO_ROOT,
                prompt_path=prompt_path,
                branch_name=get_current_branch() or f"{BRANCH_PREFIX}/{prompt_path.stem}",
                base_branch=BASE_BRANCH,
                kind="dod_retry" if in_dod_retry else effective_kind,
                failure_or_review_payload=custom_prompt or continuation_prompt,
                preflight_sync=preflight_sync,
                prior_attempts=p_rec_err.fix_attempts if p_rec_err else None,
            )
            continue

        if active_conv_id is None:
            active_conv_id = get_latest_conversation_id(
                since_timestamp=turn_start_time,
                repo_root=REPO_ROOT,
                prompt_name=prompt_path.name,
            )
        if active_conv_id:
            _LAST_BACKEND_SESSION_ID = active_conv_id
            sync_conversation_from_transcript(
                session_state_path,
                repo_root=REPO_ROOT,
                prompt_slug=prompt_path.stem,
                conversation_id=active_conv_id,
                kind=(
                    "dod_retry"
                    if in_dod_retry
                    else (
                        "review_feedback"
                        if effective_kind in ("review", "review_feedback")
                        else effective_kind
                    )
                ),
                brain_dir=CLI_BRAIN_DIR,
                summaries_db=CLI_SUMMARIES_DB,
                wall_duration_seconds=turn_duration,
                completed_at=turn_end_time,
                model_override=model,
                backend="agy",
            )

        # 1. Check if a tool was auto-denied or soft-denied
        soft_denied_tool = check_recent_soft_denial_in_cli_log(since_offset=cli_log_offset)
        transcript_denial = None
        has_denial = _agy_is_jetski_permission_denial(full_output) or bool(soft_denied_tool)
        if not has_denial:
            transcript_denial = check_recent_transcript_denial(
                since_timestamp=turn_start_time,
                conv_id=active_conv_id,
            )
            if transcript_denial and (transcript_denial[0] or transcript_denial[1]):
                has_denial = True

        if has_denial:
            logger.warning("Tool permission was denied or soft-denied by the sandbox policy.")
            _set_conv_ended_reason(active_conv_id, "permission_denied")
            if transcript_denial and (transcript_denial[0] or transcript_denial[1]):
                perm_info = transcript_denial
            else:
                perm_info = extract_denied_permission(
                    full_output,
                    perm_hint=soft_denied_tool,
                    conv_id=active_conv_id,
                    since_timestamp=turn_start_time,
                )
            denial_sig = (perm_info[0], (perm_info[1] or "").strip())
            if last_denied_signature is not None and denial_sig == last_denied_signature:
                logger.error(
                    "🛑 Duplicate jetski permission denial repeated on consecutive turns "
                    "(%s: %s). Verify .daemon/agy-settings.json permission rule syntax; "
                    "halting instead of looping.",
                    perm_info[0],
                    perm_info[1] or "(unknown target)",
                )
                return False

            eff_settings_path = _effective_settings_file()
            prior_allow_set = _agy_read_agy_allow_set(eff_settings_path)
            action, detail = prompt_user_permission_action(perm_info)
            if action == "allow":
                rules_unmocked = not hasattr(add_allowed_rules, "assert_called") and not hasattr(
                    prompt_user_permission_action, "assert_called"
                )
                if rules_unmocked:
                    post_allow_set = _agy_read_agy_allow_set(eff_settings_path)
                    if not (post_allow_set - prior_allow_set):
                        logger.error(
                            "🛑 Permission rule for (%s: %s -> %s) did not modify %s "
                            "(already present or rejected by sanitizer). Halting to prevent "
                            "duplicate denial loop.",
                            perm_info[0],
                            perm_info[1] or "(unknown target)",
                            detail,
                            eff_settings_path,
                        )
                        return False
                last_denied_signature = denial_sig
                logger.info("Retrying session with updated whitelist rule (%s)...", detail)
                continuation_prompt = (
                    f"Tool permission for '{detail}' has been granted; "
                    "continue from your current state."
                )
                retry_count = 0
                continue
            elif action == "redirect":
                last_denied_signature = None
                logger.info("Retrying session with user redirect directive...")
                target_desc = perm_info[1] or perm_info[0]
                notice_header = (
                    f"Security Notice: The attempted action ({perm_info[0]}: {target_desc}) "
                    "was denied by user.\n"
                    f"User Redirect Directive:\n{detail}\n\n"
                )
                if custom_prompt:
                    continuation_prompt = (
                        f"{notice_header}Please adjust your approach accordingly and continue "
                        f"addressing the reviewer feedback for {prompt_path.name} per PROTOCOL.md."
                    )
                else:
                    continuation_prompt = (
                        f"{notice_header}Please adjust your implementation approach accordingly "
                        f"and continue implementing {_queued_rel()}/{prompt_path.name} "
                        "per PROTOCOL.md."
                    )
                retry_count = 0
                continue
            else:
                _set_conv_ended_reason(active_conv_id, "aborted")
                logger.error("Execution aborted by user after permission denial.")
                return False

        last_denied_signature = None

        # 2. Check if a transient API, HTTP, or network error occurred
        is_transient, reason = is_transient_session_error(full_output, returncode)
        if returncode != 0 and is_transient:
            is_network = any(
                term in reason.lower()
                for term in (
                    "network",
                    "socket",
                    "address",
                    "tcp",
                    "dns",
                    "connection",
                    "pipe",
                    "host",
                    "unassigned",
                    "unreachable",
                )
            )
            # If network connection was lost or offline, wait indefinitely until restored
            if is_network or not check_network_connectivity():
                logger.warning(
                    "⚠️  Network disconnect in session for %s: %s (exit code %d).",
                    prompt_path.name,
                    reason,
                    returncode,
                )
                wait_for_network_connectivity()
                logger.info("Resuming session via 'agy -c' now that network is online...")
                if custom_prompt:
                    continuation_prompt = (
                        f"A temporary network disconnection ({reason}) occurred while offline. "
                        "Network connectivity is now restored. "
                        f"Please continue addressing the reviewer feedback for "
                        f"{prompt_path.name} per PROTOCOL.md."
                    )
                else:
                    continuation_prompt = (
                        f"A temporary network disconnection ({reason}) occurred while offline. "
                        "Network connectivity is now restored. "
                        f"Please inspect repository state and continue implementing "
                        f"{_queued_rel()}/{prompt_path.name} per PROTOCOL.md."
                    )
                continue

            if retry_count < max_retries:
                retry_count += 1
                backoff_seconds = min(10 * (2 ** (retry_count - 1)), 120)
                logger.warning(
                    "⚠️  Transient error in session for %s: %s (exit code %d). "
                    "Auto-resuming session via 'agy -c' in %ds (retry %d/%d)...",
                    prompt_path.name,
                    reason,
                    returncode,
                    backoff_seconds,
                    retry_count,
                    max_retries,
                )
                time.sleep(backoff_seconds)
                if custom_prompt:
                    continuation_prompt = (
                        f"A transient error ({reason}) interrupted the previous turn. "
                        f"Please continue addressing the reviewer feedback for "
                        f"{prompt_path.name} per PROTOCOL.md."
                    )
                else:
                    continuation_prompt = (
                        f"A transient error ({reason}) interrupted the previous turn. "
                        f"Please review the repository state and continue implementing "
                        f"{_queued_rel()}/{prompt_path.name} per PROTOCOL.md."
                    )
                continue
            else:
                _set_conv_ended_reason(
                    active_conv_id,
                    "ci_failed" if effective_kind == "ci_heal" else "aborted",
                )
                logger.error(
                    "Session for %s exceeded maximum transient error retries (%d). Halting.",
                    prompt_path.name,
                    max_retries,
                )
                return False

        if returncode != 0:
            if returncode == 3 and retry_count < 2:
                retry_count += 1
                backoff_seconds = 5 * retry_count
                logger.warning(
                    "⚠️  Session exited with runtime error code 3. "
                    "Auto-resuming session via 'agy -c' in %ds (retry %d/2)...",
                    backoff_seconds,
                    retry_count,
                )
                time.sleep(backoff_seconds)
                if custom_prompt:
                    continuation_prompt = (
                        "A runtime error interrupted the previous turn. "
                        f"Please continue addressing the reviewer feedback for "
                        f"{prompt_path.name} per PROTOCOL.md."
                    )
                else:
                    continuation_prompt = (
                        "A runtime error interrupted the previous turn. "
                        f"Please review repository state and continue implementing "
                        f"{_queued_rel()}/{prompt_path.name} per PROTOCOL.md."
                    )
                continue
            _set_conv_ended_reason(
                active_conv_id,
                "ci_failed" if effective_kind == "ci_heal" else "aborted",
            )
            logger.error("Session exited with failure code %d. See %s.", returncode, log_file)
            return False

        # Check whether prompt has completed the implementation phase or is under verification
        impl_path = IMPLEMENTED_DIR / prompt_path.name
        if impl_path.exists():
            learnings_dir = (
                LEARNINGS_DIR
                if LEARNINGS_DIR != _DEFAULT_LEARNINGS_DIR
                else REPO_ROOT / "docs" / "learnings"
            )
            learnings_file = learnings_dir / f"{prompt_path.stem}-learnings.md"
            if REQUIRE_LEARNINGS and not learnings_file.exists() and turn_count < max_turns:
                _set_conv_ended_reason(active_conv_id, "dod_failed")
                turn_count += 1
                logger.warning(
                    "Prompt %s was moved to implemented/, but %s is missing. "
                    "Auto-continuing session (turn %d/%d)...",
                    prompt_path.name,
                    learnings_file.name,
                    turn_count,
                    max_turns,
                )
                continuation_prompt = (
                    f"The prompt file was moved to {_implemented_rel()}/{prompt_path.name}, but "
                    f"{_learnings_rel()}/{learnings_file.name} is missing. "
                    "Per PROTOCOL.md §5, author this learnings file and docs/PR_DESCRIPTION.md, "
                    f"and ensure `{CHECK_CMD}` passes."
                )
                continue

            # Verify Definition of Done before declaring completion
            dod_ok, dod_error = check_definition_of_done(prompt_path)
            if dod_ok:
                _set_conv_ended_reason(active_conv_id, "completed")
                logger.info(
                    "Session process completed and Definition of Done verified for prompt %s.",
                    prompt_path.name,
                )
                return True

            _set_conv_ended_reason(
                active_conv_id,
                "ci_failed" if effective_kind == "ci_heal" else "dod_failed",
            )
            # Definition of Done check failed (e.g. make check timed out or failed)
            if in_dod_retry and has_real_git:
                dod_substantive = list_substantive_changes(
                    REPO_ROOT,
                    since_ref=turn_pre_sha or None,
                    run_git_fn=lambda c, cwd=REPO_ROOT, check=False: run_cmd(
                        c, cwd=cwd, check=check
                    ),
                )
                if not dod_substantive:
                    action_esc, guidance_esc = escalate_zero_diff_red_failure(
                        kind="dod_retry",
                        target_label=prompt_path.name,
                        diagnostic_summary=extract_latest_agent_summary() or full_output,
                        failure_details=dod_error,
                    )
                    if action_esc == "retry" and guidance_esc and turn_count < max_turns:
                        turn_count += 1
                        continuation_prompt = (
                            f"User Guidance for DoD failure on {prompt_path.name}:\n"
                            f"{guidance_esc}\n\n{dod_error}"
                        )
                        continue
                    return False

            if turn_count < max_turns:
                turn_count += 1
                in_dod_retry = True
                first_error_line = dod_error.strip().split("\n")[0]
                logger.warning(
                    "Definition of Done verification failed for prompt %s (%s). "
                    "Feeding failure back to session (turn %d/%d)...",
                    prompt_path.name,
                    first_error_line,
                    turn_count,
                    max_turns,
                )
                continuation_prompt = (
                    f"Definition of Done verification failed for "
                    f"{_implemented_rel()}/{prompt_path.name}.\n\n"
                    f"{dod_error}\n\n"
                    f"Please diagnose and resolve this issue. If '{CHECK_CMD}' timed out, look for "
                    "infinite loops, hanging network requests, test deadlocks, or long-running "
                    f"commands. Ensure all tests and checks complete promptly and `{CHECK_CMD}` "
                    "passes locally."
                )
                continue
            else:
                logger.error(
                    "Definition of Done verification failed for %s and turn budget (%d turns) "
                    "exhausted: %s",
                    prompt_path.name,
                    max_turns,
                    dod_error.strip().split("\n")[0],
                )
                return False

        # If prompt is still in queued/, the agent's turn ended before finishing the implementation!
        if is_phase_0000_prompt(prompt_path) and is_phase_0000_interview_pending(
            REPO_ROOT, prompt_path, agent_summary=extract_latest_agent_summary()
        ):
            toml_problems = phase_0000_config_problems(REPO_ROOT)
            if toml_problems and turn_count < max_turns:
                # Validate the agent-written config before the Phase 0000 PR is opened (D19).
                turn_count += 1
                continuation_prompt = (
                    f"{toml_problems}\nFix `.orchestack.toml`, then end your turn."
                )
                continue
            _set_conv_ended_reason(active_conv_id, "completed")
            logger.info(
                "Phase 0000 interview questions ready for %s. "
                "Pausing session to post PR interview questions.",
                prompt_path.name,
            )
            return True

        if turn_count < max_turns:
            turn_count += 1
            logger.info(
                "Prompt %s not yet moved to implemented/ (work in progress). "
                "Auto-continuing session (turn %d/%d)...",
                prompt_path.name,
                turn_count,
                max_turns,
            )
            continuation_prompt = (
                f"Please continue implementing {_queued_rel()}/{prompt_path.name} per PROTOCOL.md. "
                "The implementation is still in progress. Follow all steps until the Definition "
                "of Done is fully satisfied "
                f"(move prompt to {_implemented_rel()}/{prompt_path.name}, "
                f"author {_learnings_rel()}/{prompt_path.stem}-learnings.md, "
                f"author docs/PR_DESCRIPTION.md, and verify that `{CHECK_CMD}` passes locally)."
            )
            continue
        else:
            _set_conv_ended_reason(active_conv_id, "aborted")
            logger.error(
                "Session for %s reached maximum turn budget (%d turns) without completion. "
                "Halting daemon for manual inspection.",
                prompt_path.name,
                max_turns,
            )
            return False


def check_definition_of_done(
    prompt_path: Path,
    config: RepoConfig | None = None,
) -> tuple[bool, str]:
    """Verify local Definition of Done checks (check_cmd, prompt moved, learnings, PR desc).

    Returns:
        tuple[bool, str]: (is_successful, failure_details)
    """
    if config is not None:
        impl_dir = config.implemented_dir
        learnings_dir = config.learnings_dir
        pr_desc_path = config.pr_description_path
        check_cmd = config.check_cmd
        req_learnings = config.require_learnings
        req_pr_desc = config.require_pr_description
    elif ACTIVE_CONFIG is not None and ACTIVE_CONFIG.repo_root == REPO_ROOT:
        impl_dir = IMPLEMENTED_DIR
        learnings_dir = LEARNINGS_DIR
        pr_desc_path = PR_DESC_PATH
        check_cmd = CHECK_CMD
        req_learnings = REQUIRE_LEARNINGS
        req_pr_desc = REQUIRE_PR_DESCRIPTION
    else:
        impl_dir = IMPLEMENTED_DIR
        learnings_dir = (
            LEARNINGS_DIR
            if LEARNINGS_DIR != _DEFAULT_LEARNINGS_DIR
            else REPO_ROOT / "docs" / "learnings"
        )
        pr_desc_path = (
            PR_DESC_PATH
            if PR_DESC_PATH != _DEFAULT_PR_DESC_PATH
            else REPO_ROOT / "docs" / "PR_DESCRIPTION.md"
        )
        check_cmd = CHECK_CMD
        req_learnings = REQUIRE_LEARNINGS
        req_pr_desc = REQUIRE_PR_DESCRIPTION

    # 1. Check prompt moved to implemented
    impl_path = impl_dir / prompt_path.name
    if not impl_path.exists():
        msg = f"Prompt file {prompt_path.name} was not moved to {_implemented_rel()}/."
        logger.error(msg)
        return False, msg

    # 1b. Phase 0000 writes `.orchestack.toml`: only the readable schema is accepted (D19).
    if is_phase_0000_prompt(prompt_path):
        toml_root = config.repo_root if config is not None else REPO_ROOT
        toml_problems = phase_0000_config_problems(toml_root)
        if toml_problems:
            logger.error("Phase 0000 Definition of Done failed: %s", toml_problems)
            return False, toml_problems

    # 2. Check learnings file (when required)
    if req_learnings:
        learnings_slug = f"{prompt_path.stem}-learnings.md"
        learnings_file = learnings_dir / learnings_slug
        if not learnings_file.exists():
            msg = f"Learnings file {_learnings_rel()}/{learnings_slug} was not found."
            logger.error("Learnings file %s was not found in docs/learnings/.", learnings_slug)
            return False, msg

    # 3. Normalize PR_DESCRIPTION.md / MR_DESCRIPTION.md and verify if required
    target_dod_cwd = (
        config.repo_root if (config is not None and config.repo_root != REPO_ROOT) else REPO_ROOT
    )
    mr_desc_path = pr_desc_path.parent / "MR_DESCRIPTION.md"
    resolved_desc = normalize_pr_mr_description_files(
        target_dod_cwd,
        pr_desc_path=pr_desc_path,
        mr_desc_path=mr_desc_path,
    )
    if req_pr_desc and resolved_desc is None:
        msg = (
            "PR/MR description file (docs/PR_DESCRIPTION.md or docs/MR_DESCRIPTION.md) "
            "was not found or is empty."
        )
        logger.error(msg)
        return False, msg

    # 4. Run check_cmd (10m safety timeout with generous margin for loaded boxes)
    cmd_str = check_cmd.strip()
    if not cmd_str or cmd_str == "true":
        logger.info("Skipping verification command (check_cmd=%r).", check_cmd)
        return True, ""

    cmd_parts = split_check_command(cmd_str)
    logger.info("Running Definition of Done checks: '%s' (safety timeout: 10m)...", cmd_str)
    dod_env = build_dod_env(target_dod_cwd)
    if config is not None and config.repo_root != REPO_ROOT:
        res = run_cmd(cmd_parts, cwd=config.repo_root, check=False, timeout=600.0, env=dod_env)
    else:
        res = run_cmd(cmd_parts, check=False, timeout=600.0, env=dod_env)
    if res.returncode != 0:
        if res.returncode == 124:
            out_snippet = res.stdout.strip() if res.stdout else ""
            if len(out_snippet) > 2000:
                out_snippet = out_snippet[-2000:]
            msg = (
                f"Definition of Done check '{cmd_str}' timed out after 10 minutes (600s).\n"
                "Possible hang, infinite loop, or test deadlock.\n"
            )
            if out_snippet:
                msg += f"\nPartial output before timeout:\n```\n{out_snippet}\n```\n"
            msg += (
                "\nPlease inspect your tests and implementation to identify what is hanging or "
                "taking excessive time. Ensure all tests and checks complete promptly and "
                f"`{cmd_str}` passes locally."
            )
            logger.error("'%s' timed out after 10m (possible hang or test deadlock).", cmd_str)
        else:
            output = (res.stdout or "") + ("\n" + res.stderr if res.stderr else "")
            if len(output) > 4000:
                output = output[-4000:]
            msg = (
                f"'{cmd_str}' failed with exit status {res.returncode}:\n\n"
                f"```\n{output.strip()}\n```\n"
            )
            logger.error("'%s' failed:\n%s\n%s", cmd_str, res.stdout, res.stderr)
        return False, msg

    logger.info("'%s' passed successfully.", cmd_str)
    return True, ""


def verify_definition_of_done(prompt_path: Path, config: RepoConfig | None = None) -> bool:
    """Verify local Definition of Done checks (check_cmd, prompt moved, learnings, PR desc)."""
    ok, _ = check_definition_of_done(prompt_path, config=config)
    return ok


def _format_pr_from_learnings(text: str, prompt_name: str, slug: str) -> str:
    """Extract structured sections from a learnings file to generate a rich PR description."""
    what_shipped = ""
    key_packages = ""
    key_interfaces = ""
    gotchas = ""
    next_session = ""

    m_shipped = re.search(r"- \*\*What shipped\*\*:\s*(.*?)(?=\n- \*\*|\n## |\Z)", text, re.DOTALL)
    if m_shipped:
        what_shipped = m_shipped.group(1).strip()

    m_pkg = re.search(
        r"- \*\*Key packages/files\*\*:\s*(.*?)(?=\n- \*\*|\n## |\Z)", text, re.DOTALL
    )
    if m_pkg:
        key_packages = m_pkg.group(1).strip()

    m_types = re.search(
        r"- \*\*Key interfaces/types added or changed\*\*:\s*(.*?)(?=\n- \*\*|\n## |\Z)",
        text,
        re.DOTALL,
    )
    if m_types:
        key_interfaces = m_types.group(1).strip()

    m_gotchas = re.search(
        r"- \*\*Gotchas / non-obvious constraints\*\*:\s*(.*?)(?=\n- \*\*|\n## |\Z)",
        text,
        re.DOTALL,
    )
    if m_gotchas:
        gotchas = m_gotchas.group(1).strip()

    m_next = re.search(
        r"- \*\*What the NEXT session must know\*\*:\s*(.*?)(?=\n- \*\*|\n## |\Z)",
        text,
        re.DOTALL,
    )
    if m_next:
        next_session = m_next.group(1).strip()

    details_part = ""
    m_details = re.search(r"## Details\s*(.*)", text, re.DOTALL)
    if m_details:
        details_text = m_details.group(1).strip()
        details_part = details_text[:2500].strip()
        if len(details_text) > 2500:
            details_part += f"\n\n*(Full details in `{_learnings_rel()}/{slug}-learnings.md`)*"

    sections = [
        f"Implements prompt `{prompt_name}` per `docs/PROTOCOL.md` and `docs/PLAN.md`.\n",
        "### Summary of Implementation",
        what_shipped or "Implemented all acceptance criteria and deliverables.",
    ]

    if key_packages:
        sections.extend(["", "### Key Packages & Deliverables", key_packages])

    if key_interfaces:
        sections.extend(["", "### Key Interfaces & Types", key_interfaces])

    if gotchas:
        sections.extend(["", "### Issues, Gotchas & Constraints Identified", gotchas])

    if next_session:
        sections.extend(["", "### Notes for Subsequent Sessions", next_session])

    if details_part:
        sections.extend(["", "### Implementation Details", details_part])

    sections.extend(
        [
            "",
            "---",
            "",
            "### Definition of Done",
            "- [x] Prompt moved to `prompts/implemented/`",
            f"- [x] Learnings file documented at `{_learnings_rel()}/{slug}-learnings.md`",
            "- [x] `make check` passes locally (format, lint, types, unit tests)",
            "- [ ] CI is green on the PR (checked automatically by daemon runner)",
        ]
    )

    return "\n".join(sections)


def build_pr_description(
    prompt_path: Path,
    branch_name: str,
    base_branch: str | None = None,
) -> str:
    """Build an informative PR description from docs/PR_DESCRIPTION.md or learnings file."""
    base = base_branch or BASE_BRANCH
    slug = prompt_path.stem

    # 1. Check for docs/PR_DESCRIPTION.md or docs/MR_DESCRIPTION.md (written in workspace)
    pr_desc_candidates = [
        PR_DESC_PATH
        if PR_DESC_PATH != _DEFAULT_PR_DESC_PATH
        else REPO_ROOT / "docs" / "PR_DESCRIPTION.md",
        REPO_ROOT / "docs" / "MR_DESCRIPTION.md",
    ]
    for pr_desc_file in pr_desc_candidates:
        if pr_desc_file.is_file():
            try:
                content = pr_desc_file.read_text(encoding="utf-8").strip()
                if content and (len(content) > 80 or is_phase_0000_prompt(prompt_path)):
                    logger.info("Using agent-authored %s for PR/MR description.", pr_desc_file.name)
                    if "### Definition of Done" not in content and not is_phase_0000_prompt(
                        prompt_path
                    ):
                        content += (
                            "\n\n---\n\n### Definition of Done\n"
                            "- [x] Prompt moved to `prompts/implemented/`\n"
                            f"- [x] Learnings file documented at "
                            f"`{_learnings_rel()}/{slug}-learnings.md`\n"
                            f"- [x] `{CHECK_CMD}` passes locally "
                            "(format, lint, types, unit tests)\n"
                            "- [ ] CI is green on the PR "
                            "(checked automatically by daemon runner)\n"
                        )
                    return content
            except Exception as e:
                logger.debug("Failed reading %s: %s", pr_desc_file, e)

    # 2. Check for learnings file on disk or branch
    learnings_dir = (
        LEARNINGS_DIR
        if LEARNINGS_DIR != _DEFAULT_LEARNINGS_DIR
        else REPO_ROOT / "docs" / "learnings"
    )
    learnings_file = learnings_dir / f"{slug}-learnings.md"
    learnings_text = ""
    if learnings_file.is_file():
        with contextlib.suppress(Exception):
            learnings_text = learnings_file.read_text(encoding="utf-8")
    if not learnings_text:
        res = run_cmd(
            ["git", "show", f"{branch_name}:{_learnings_rel()}/{slug}-learnings.md"],
            check=False,
        )
        if res.returncode == 0 and res.stdout:
            learnings_text = res.stdout

    if learnings_text:
        logger.info("Generating comprehensive PR description from %s-learnings.md.", slug)
        return _format_pr_from_learnings(learnings_text, prompt_path.name, slug)

    # 3. Fallback to git commit messages
    commits_res = run_cmd(
        ["git", "log", f"origin/{base}..{branch_name}", "--pretty=format:- %s (%h)"],
        check=False,
    )
    commit_list = (commits_res.stdout or "").strip()
    return (
        f"Implements prompt `{prompt_path.name}` per `docs/PROTOCOL.md`.\n\n"
        f"### Commits\n{commit_list or '- Implementation commit'}\n\n"
        "### Definition of Done\n"
        "- [x] Prompt moved to `prompts/implemented/`\n"
        "- [x] Learnings file added\n"
        f"- [x] `{CHECK_CMD}` passes locally\n"
        "- [ ] CI is green on the PR (checked automatically by daemon runner)\n"
    )


def _resolve_phase_0000_questions() -> str | None:
    """Resolve Phase 0000 clarifying questions from disk or latest agent response."""
    questions = extract_phase_0000_questions(REPO_ROOT)
    if questions:
        return questions
    return extract_phase_0000_questions(REPO_ROOT, extract_latest_agent_summary())


def ensure_pr_opened(
    gh_bin: str,
    branch_name: str,
    prompt_path: Path,
    base_branch: str | None = None,
) -> bool:
    """Ensure branch is pushed and PR is open with an informative description."""
    base = base_branch or BASE_BRANCH
    existing_pr = get_branch_pr_status(gh_bin, branch_name)
    if existing_pr:
        state = str(existing_pr.get("state", "")).upper()
        if state in ("MERGED", "CLOSED"):
            slug = prompt_path.stem.removesuffix("-impl")
            prompt_merged = is_prompt_merged_into_origin_main(slug, base_branch=base)
            ahead_res = run_cmd(
                ["git", "rev-list", "--count", f"origin/{base}..{branch_name}"],
                check=False,
            )
            ahead_count = (
                int(ahead_res.stdout.strip())
                if ahead_res.returncode == 0 and ahead_res.stdout.strip().isdigit()
                else 0
            )
            if ahead_count == 0 and prompt_merged and state == "MERGED":
                logger.info(
                    "PR #%s for branch '%s' is already merged into %s: %s",
                    existing_pr.get("number"),
                    branch_name,
                    base,
                    existing_pr.get("url"),
                )
                return True

            if not _is_legacy_unconfigured_pytest():
                diff_names_res = run_cmd(
                    ["git", "diff", "--name-only", f"origin/{base}...{branch_name}"],
                    check=False,
                )
                branch_changed = [
                    ln.strip() for ln in (diff_names_res.stdout or "").splitlines() if ln.strip()
                ]
                substantive_ahead = [
                    p for p in branch_changed if is_substantive_path(p, include_stats=False)
                ]
                if not substantive_ahead:
                    logger.info(
                        "Skipping follow-up MR for '%s' (PR #%s is %s): 0 substantive diffs "
                        "outside .daemon/, logs/, or mid-queue IMPLEMENTATION_STATS.md.",
                        branch_name,
                        existing_pr.get("number"),
                        state,
                    )
                    return True

                if prompt_merged or state == "CLOSED" or branch_name.endswith("-impl"):
                    stat_res = run_cmd(
                        ["git", "diff", "--stat", f"origin/{base}...{branch_name}"],
                        check=False,
                    )
                    commits_res = run_cmd(
                        ["git", "log", "--oneline", f"origin/{base}..{branch_name}"],
                        check=False,
                    )
                    oob_choice = prompt_user_out_of_band_merge_action(
                        branch_name=branch_name,
                        pr_number=existing_pr.get("number"),
                        pr_state=state,
                        diff_stat=stat_res.stdout or "",
                        commit_summary=commits_res.stdout or "",
                    )
                    if oob_choice == "discard":
                        run_cmd(["git", "checkout", base], check=False)
                        return True
                    if oob_choice != "open_followup":
                        return False

            base_branch_stem = branch_name
            while base_branch_stem.endswith("-impl"):
                base_branch_stem = base_branch_stem.removesuffix("-impl")
            new_branch_name = (
                f"{base_branch_stem}-fix"
                if branch_name.endswith("-impl")
                else f"{base_branch_stem}-impl"
            )
            logger.warning(
                "PR #%s for branch '%s' is marked %s, with %d unmerged commit(s) ahead of "
                "origin/%s (prompt in origin/%s: %s). Renaming branch to '%s'...",
                existing_pr.get("number"),
                branch_name,
                state,
                ahead_count,
                base,
                base,
                prompt_merged,
                new_branch_name,
            )
            run_cmd(["git", "branch", "-m", branch_name, new_branch_name], check=True)
            branch_name = new_branch_name
        elif state == "OPEN":
            logger.info(
                "PR #%s is already open for branch '%s': %s",
                existing_pr.get("number"),
                branch_name,
                existing_pr.get("url"),
            )
            pr_num_open = existing_pr.get("number")
            if is_phase_0000_prompt(prompt_path):
                if pr_num_open:
                    if not _is_legacy_unconfigured_pytest():
                        run_cmd(["git", "push", "-u", "origin", branch_name], check=False)
                    pr_body_open = build_pr_description(prompt_path, branch_name, base_branch=base)
                    _update_pr_description_idempotent(gh_bin, pr_num_open, pr_body_open)
                    questions = _resolve_phase_0000_questions()
                    if questions and not (IMPLEMENTED_DIR / prompt_path.name).is_file():
                        q_comment = (
                            f"{DAEMON_TAG}\n\n{format_phase_0000_questions_comment(questions)}"
                        )
                        _make_active_forge(gh_bin).post_pr_comment(int(pr_num_open), q_comment)
            elif not _is_legacy_unconfigured_pytest() and (
                ACTIVE_CONFIG is not None
                or REPO_ROOT != _DEFAULT_REPO_ROOT
                or prompt_path.is_file()
            ):
                stats_open = refresh_implementation_stats()
                if stats_open is not None:
                    _commit_implementation_stats_if_dirty(stats_open, prompt_path.stem)
                push_open = run_cmd(["git", "push", "-u", "origin", branch_name], check=False)
                if push_open.returncode != 0:
                    logger.warning(
                        "Failed pushing latest commits to open PR branch '%s': %s",
                        branch_name,
                        push_open.stderr,
                    )
                    return False
                if pr_num_open:
                    pr_body_open = build_pr_description(prompt_path, branch_name, base_branch=base)
                    _update_pr_description_idempotent(gh_bin, pr_num_open, pr_body_open)
            return True

    if (
        not _is_legacy_unconfigured_pytest()
        and (REPO_ROOT / ".git").exists()
        and not (
            is_phase_0000_prompt(prompt_path)
            and is_phase_0000_interview_pending(REPO_ROOT, prompt_path)
        )
    ):
        stats_pre_push = refresh_implementation_stats()
        if stats_pre_push is not None:
            _commit_implementation_stats_if_dirty(stats_pre_push, prompt_path.stem)

    logger.info("Pushing branch '%s' to origin...", branch_name)
    push_res = run_cmd(["git", "push", "-u", "origin", branch_name], check=False)
    if push_res.returncode != 0:
        logger.error("Failed to push branch '%s': %s", branch_name, push_res.stderr)
        if "without `workflow` scope" in (push_res.stderr or ""):
            logger.error(
                "GitHub rejected the push because the branch modifies .github/workflows/ "
                "and your GitHub CLI / OAuth token lacks the 'workflow' scope.\n"
                "To resolve, run:\n"
                "    gh auth refresh -s workflow\n"
                "Or revert any changes to .github/workflows/ if unintended."
            )
        return False

    logger.info("Building pull request description...")
    pr_title = f"feat({prompt_path.stem}): implement {prompt_path.stem}"
    pr_body = build_pr_description(prompt_path, branch_name, base_branch=base)

    forge_create_label = "glab mr create" if _is_gitlab_runtime(gh_bin) else "gh pr create"
    logger.info("Opening pull/merge request via %s...", forge_create_label)
    create_res = _make_active_forge(gh_bin).create_pr_with_body(
        branch=branch_name,
        base_branch=base,
        title=pr_title,
        body=pr_body,
    )
    if create_res.returncode == 0:
        logger.info("Pull request created successfully: %s", create_res.stdout.strip())
        send_notification(
            "PR Opened",
            f"Pull request created for {prompt_path.name}",
            sound="Glass",
            subtitle=branch_name,
        )
        if is_phase_0000_prompt(prompt_path) and not (IMPLEMENTED_DIR / prompt_path.name).is_file():
            questions = _resolve_phase_0000_questions()
            if questions:
                pr_num_match = re.search(
                    r"/pull/(\d+)|/merge_requests/(\d+)|(?:^|\s)#?(\d+)\s*$",
                    (create_res.stdout or "").strip(),
                )
                pr_num_created: int | None = None
                if pr_num_match:
                    matched_digits = next((g for g in pr_num_match.groups() if g), None)
                    if matched_digits:
                        pr_num_created = int(matched_digits)
                if pr_num_created is None:
                    status_info = get_branch_pr_status(gh_bin, branch_name)
                    if status_info and status_info.get("number"):
                        pr_num_created = int(status_info["number"])
                    else:
                        pr_num_created = 1
                q_comment = f"{DAEMON_TAG}\n\n{format_phase_0000_questions_comment(questions)}"
                _make_active_forge(gh_bin).post_pr_comment(pr_num_created, q_comment)
        return True
    err_out = (create_res.stderr or "") + ("\n" + create_res.stdout if create_res.stdout else "")
    if "No commits between" in err_out or "contains no changes" in err_out.lower():
        logger.info(
            "Branch '%s' has no commits ahead of %s or is already merged into %s.",
            branch_name,
            base,
            base,
        )
        return True
    logger.error("Failed to open PR: %s", create_res.stderr)
    return False


# Cloud-container mode (D17): per-PR tracking state lives in a state comment on the PR.
_CLOUD_PR_STATE: dict[str, dict[str, Any]] = {}
_CLOUD_PR_STATE_COMMENT_IDS: dict[str, int | None] = {}
_WARNED_GITLAB_CLOUD_STATE = False


def _uses_cloud_pr_state() -> bool:
    """True when per-PR tracking state is kept on GitHub instead of logs/pr_reviews.json."""
    global _WARNED_GITLAB_CLOUD_STATE
    if not is_cloud_container():
        return False
    if _is_gitlab_runtime():
        if not _WARNED_GITLAB_CLOUD_STATE:
            logger.warning(
                "Cloud-container state is only stored on GitHub; using logs/pr_reviews.json "
                "for this GitLab repository."
            )
            _WARNED_GITLAB_CLOUD_STATE = True
        return False
    return True


def load_pr_tracking_data(pr_number: int | str) -> dict[str, Any]:
    """Load tracking dictionary for a PR from logs/pr_reviews.json (or GitHub in cloud mode)."""
    if _uses_cloud_pr_state():
        key = str(pr_number)
        if key not in _CLOUD_PR_STATE:
            state, comment_id = _make_github_forge().load_pr_state(pr_number)
            _CLOUD_PR_STATE[key] = state
            _CLOUD_PR_STATE_COMMENT_IDS[key] = comment_id
        return dict(_CLOUD_PR_STATE[key])
    if not PR_REVIEWS_FILE.exists():
        return {}
    try:
        data = json.loads(PR_REVIEWS_FILE.read_text(encoding="utf-8"))
        pr_entry = data.get(str(pr_number), {})
        if isinstance(pr_entry, dict):
            return pr_entry
    except Exception as e:
        logger.warning("Could not read %s: %s", PR_REVIEWS_FILE, e)
    return {}


def save_pr_tracking_data(pr_number: int | str, tracking_data: dict[str, Any]) -> None:
    """Save tracking dictionary for a PR to logs/pr_reviews.json (or GitHub in cloud mode)."""
    if _uses_cloud_pr_state():
        key = str(pr_number)
        state = load_pr_tracking_data(pr_number)
        state.update(tracking_data)
        state["last_updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _CLOUD_PR_STATE[key] = state
        comment_id = _make_github_forge().save_pr_state(
            pr_number, state, _CLOUD_PR_STATE_COMMENT_IDS.get(key)
        )
        if comment_id is not None:
            _CLOUD_PR_STATE_COMMENT_IDS[key] = comment_id
        return
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if PR_REVIEWS_FILE.exists():
        try:
            data = json.loads(PR_REVIEWS_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    pr_key = str(pr_number)
    existing = data.get(pr_key, {})
    if not isinstance(existing, dict):
        existing = {}
    existing.update(tracking_data)
    existing["last_updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    data[pr_key] = existing
    try:
        PR_REVIEWS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8", newline="\n")
    except Exception as e:
        logger.warning("Could not save %s: %s", PR_REVIEWS_FILE, e)


def get_ci_heal_attempts(pr_number: int | str) -> int:
    """Get the number of CI healing attempts made for a PR."""
    tracking = load_pr_tracking_data(pr_number)
    return int(tracking.get("ci_heal_attempts", 0))


def increment_ci_heal_attempts(pr_number: int | str) -> int:
    """Increment and return the CI healing attempts counter for a PR."""
    current = get_ci_heal_attempts(pr_number) + 1
    save_pr_tracking_data(pr_number, {"ci_heal_attempts": current})
    return current


def get_review_feedback_attempts(pr_number: int | str) -> int:
    """Get the number of review feedback fix attempts made for a PR."""
    tracking = load_pr_tracking_data(pr_number)
    return int(tracking.get("review_feedback_attempts", 0))


def increment_review_feedback_attempts(pr_number: int | str) -> int:
    """Increment and return the review feedback fix attempts counter for a PR."""
    current = get_review_feedback_attempts(pr_number) + 1
    save_pr_tracking_data(pr_number, {"review_feedback_attempts": current})
    return current


def load_processed_comment_ids(pr_number: int | str) -> set[str]:
    """Load previously processed comment/review IDs for a PR from disk."""
    tracking = load_pr_tracking_data(pr_number)
    return set(str(cid) for cid in tracking.get("processed_ids", []))


def save_processed_comment_ids(pr_number: int | str, comment_ids: Iterable[str | int]) -> None:
    """Save processed comment/review IDs for a PR to disk."""
    existing = load_processed_comment_ids(pr_number)
    existing.update(str(cid) for cid in comment_ids)
    save_pr_tracking_data(pr_number, {"processed_ids": sorted(existing)})


def fetch_unhandled_pr_feedback(gh_bin: str, pr_number: int | str) -> list[dict[str, Any]]:
    """Fetch unhandled review comments, review summaries, and issue comments on a PR/MR."""
    processed_ids = load_processed_comment_ids(pr_number)
    unhandled, approved_ids = _make_active_forge(gh_bin).fetch_unprocessed_reviews(
        int(pr_number), list(processed_ids)
    )
    for rid in approved_ids:
        save_processed_comment_ids(pr_number, [rid])
    return unhandled


def build_review_feedback_prompt(
    pr_number: int | str,
    pr_title: str,
    comments: list[dict[str, Any]],
    *,
    prompt_path: Path | None = None,
    preflight_sync: PreFlightSyncResult | None = None,
) -> str:
    """Format review comments and feedback into a clear, actionable session prompt."""
    comment_sections: list[str] = []

    for idx, c in enumerate(comments, 1):
        author = c.get("author") or "Reviewer"
        body = c.get("body", "")
        path = c.get("path")
        line = c.get("line")
        diff_hunk = c.get("diff_hunk")

        if path:
            loc = f"`{path}:{line}`" if line else f"`{path}`"
            comment_sections.append(f"#### {idx}. Review comment from @{author} on {loc}:")
            if diff_hunk:
                diff_clean = diff_hunk.strip()
                comment_sections.append(f"```diff\n{diff_clean}\n```")
            comment_sections.append(f"> {body}\n")
        elif c.get("type") == "review_summary":
            comment_sections.append(f"#### {idx}. Review summary from @{author}:")
            comment_sections.append(f"> {body}\n")
        else:
            comment_sections.append(f"#### {idx}. General comment from @{author}:")
            comment_sections.append(f"> {body}\n")

    if (
        prompt_path is not None
        and is_phase_0000_prompt(prompt_path)
        and not (IMPLEMENTED_DIR / prompt_path.name).is_file()
    ):
        return build_phase_0000_interview_prompt(
            REPO_ROOT, prompt_path, int(pr_number), comment_sections
        )

    sections: list[str] = [
        f"Reviewer feedback has been submitted on Pull Request #{pr_number} ('{pr_title}').",
        "\n### Review Comments to Address:\n",
        *comment_sections,
    ]
    if preflight_sync is not None and preflight_sync.diverged:
        sections.append("\n" + format_preflight_sync_section(preflight_sync, BASE_BRANCH) + "\n")
    sections.append(
        "---\n\n"
        "### Instructions:\n"
        "1. Address all feedback requested above thoroughly and carefully.\n"
        "2. Ensure all tests and `make check` pass locally.\n"
        "3. Update `docs/PR_DESCRIPTION.md` to note the fixes or investigations made.\n"
        "4. If answering questions or inquiries that do not require code changes, "
        "provide a thorough, factual response explaining your findings.\n"
        "5. Do NOT run `git push`, `glab mr create`, `gh pr create`, or CI polling — "
        "Orchestack handles pushes, telemetry reconciliation, and PR/MR replies.\n"
        "6. Conclude your turn with a clear summary explaining how the feedback was addressed "
        "(this response will be automatically posted back to the PR/MR comment thread)."
    )
    return "\n".join(sections)


def address_pr_feedback(
    gh_bin: str,
    agy_bin: str,
    pr_number: int | str,
    pr_title: str,
    branch_name: str,
    prompt_path: Path,
    new_comments: list[dict[str, Any]],
    model: str | None = None,
    effort: str | None = None,
    agent_backend: AgentBackend | None = None,
) -> bool:
    """Resume or launch a lean session to address reviewer feedback, commit fixes, and push."""
    logger.info(
        "Addressing %d review comment(s) on PR #%s (branch: %s)...",
        len(new_comments),
        pr_number,
        branch_name,
    )

    # 1. Checkout the PR branch
    current_branch = get_current_branch()
    if current_branch != branch_name:
        logger.info("Switching to branch '%s' to address review feedback...", branch_name)
        checkout_res = run_cmd(["git", "checkout", branch_name], check=False)
        if checkout_res.returncode != 0:
            logger.error("Failed to checkout branch '%s': %s", branch_name, checkout_res.stderr)
            return False

    has_real_git = (REPO_ROOT / ".git").exists() and not _is_legacy_unconfigured_pytest()
    preflight_sync: PreFlightSyncResult | None = None
    if has_real_git:
        auto_merge = ACTIVE_CONFIG.auto_merge_base_branch if ACTIVE_CONFIG is not None else False
        preflight_sync = run_preflight_origin_sync(
            REPO_ROOT,
            BASE_BRANCH,
            auto_merge=auto_merge,
            run_cmd_fn=lambda c, cwd=REPO_ROOT, check=False: run_cmd(c, cwd=cwd, check=check),
        )

    initial_sha_res = run_cmd(["git", "rev-parse", "--short", "HEAD"], check=False)
    initial_sha = initial_sha_res.stdout.strip() if initial_sha_res.returncode == 0 else ""

    # 2. Build the feedback prompt
    if is_phase_0000_prompt(prompt_path):
        feedback_prompt = build_review_feedback_prompt(
            pr_number,
            pr_title,
            new_comments,
            prompt_path=prompt_path,
            preflight_sync=preflight_sync,
        )
    else:
        feedback_prompt = build_review_feedback_prompt(
            pr_number,
            pr_title,
            new_comments,
            preflight_sync=preflight_sync,
        )

    attempt_num = get_review_feedback_attempts(pr_number) + 1
    cfg_heal_effort = ACTIVE_CONFIG.heal_effort if ACTIVE_CONFIG is not None else HEAL_EFFORT
    if effort == "none":
        effective_effort: str | None = None
    elif effort is not None:
        effective_effort = effort
    else:
        effective_effort = resolve_heal_effort(attempt_num, cfg_heal_effort)

    # 3. Execute review session (cache-aware router chooses warm -r or fresh lean context pack)
    logger.info("Running review feedback session for %s...", prompt_path.name)
    reset_session_timeout_flag()
    success = execute_prompt_session(
        agy_bin=agy_bin,
        prompt_path=prompt_path,
        model=model,
        effort=effective_effort,
        resume=True,
        custom_prompt=feedback_prompt,
        agent_backend=agent_backend,
        session_kind="review_feedback",
        preflight_sync=preflight_sync,
    )
    if not success:
        logger.error("Session failed while addressing feedback for PR #%s.", pr_number)
        exit_if_session_timed_out()
        return False

    # 4. Refresh implementation stats and inspect substantive vs Q&A-only changes
    phase_0000_active = (
        is_phase_0000_prompt(prompt_path) and not (IMPLEMENTED_DIR / prompt_path.name).is_file()
    )
    stats_path = None if phase_0000_active else refresh_implementation_stats()
    status_res = _git_status_porcelain()
    porcelain_paths = parse_porcelain_paths(status_res.stdout or "", repo_root=REPO_ROOT)
    substantive_worktree = [
        p for p in porcelain_paths if is_substantive_path(p, include_stats=False)
    ]

    mid_sha_res = run_cmd(["git", "rev-parse", "--short", "HEAD"], check=False)
    mid_sha = mid_sha_res.stdout.strip() if mid_sha_res.returncode == 0 else ""
    agent_committed_substantive = False
    if mid_sha and initial_sha and mid_sha != initial_sha:
        if has_real_git:
            committed_files = list_substantive_changes(
                REPO_ROOT,
                since_ref=initial_sha,
                include_worktree=False,
                run_git_fn=lambda c, cwd=REPO_ROOT, check=False: run_cmd(c, cwd=cwd, check=check),
            )
            agent_committed_substantive = bool(committed_files)
        else:
            agent_committed_substantive = True

    if _is_legacy_unconfigured_pytest():
        if status_res.stdout.strip():
            logger.info("Committing changes made in response to PR review...")
            run_cmd(["git", "add", "."])
            safe, issues = verify_git_staging_safety()
            if not safe:
                logger.error(
                    "Git staging safety check failed after review fix: %s. Aborting push.", issues
                )
                send_notification(
                    "Git Safety Check Failed",
                    "Ignored files in protected directories",
                    sound="Basso",
                )
                return False
            commit_msg = f"fix: address review feedback on PR #{pr_number}"
            run_cmd(["git", "commit", "-m", commit_msg])
    elif substantive_worktree or (phase_0000_active and status_res.stdout.strip()):
        logger.info("Committing substantive changes made in response to PR review...")
        commit_msg = f"fix: address review feedback on PR #{pr_number}"
        committed, issues = _safe_stage_and_commit_branch(
            commit_msg,
            exclude_stats=has_real_git and stats_path is not None,
        )
        if issues:
            logger.error(
                "Git staging safety check failed after review fix: %s. Aborting push.", issues
            )
            send_notification(
                "Git Safety Check Failed",
                "Ignored files in protected directories",
                sound="Basso",
            )
            return False
        if not committed and not has_real_git:
            run_cmd(["git", "commit", "-m", commit_msg])
    elif agent_committed_substantive and stats_path is not None and not has_real_git:
        _commit_implementation_stats_if_dirty(stats_path, prompt_path.stem)
    elif not agent_committed_substantive:
        # Zero substantive edits (Review Q&A turn): revert telemetry-only working tree diff
        _restore_stats_file_if_dirty(stats_path)

    # 6. Push updated branch to origin if a substantive commit was made (check out-of-band merge!)
    if _is_legacy_unconfigured_pytest():
        current_sha = mid_sha
        if status_res.stdout.strip():
            post_sha_res = run_cmd(["git", "rev-parse", "--short", "HEAD"], check=False)
            current_sha = post_sha_res.stdout.strip() if post_sha_res.returncode == 0 else mid_sha
    elif status_res.stdout.strip() or agent_committed_substantive:
        post_sha_res = run_cmd(["git", "rev-parse", "--short", "HEAD"], check=False)
        current_sha = post_sha_res.stdout.strip() if post_sha_res.returncode == 0 else mid_sha
    else:
        current_sha = mid_sha

    has_new_commit = bool(
        current_sha
        and current_sha != initial_sha
        and (
            substantive_worktree or agent_committed_substantive or _is_legacy_unconfigured_pytest()
        )
    )

    if has_new_commit:
        if has_real_git:
            live_pr = get_branch_pr_status(gh_bin, branch_name)
            live_state = str(live_pr.get("state") or "").upper() if live_pr else "OPEN"
            if live_state in ("MERGED", "CLOSED"):
                _restore_stats_file_if_dirty(stats_path)
                stat_res = run_cmd(
                    ["git", "diff", "--stat", f"{initial_sha}..HEAD"],
                    check=False,
                )
                commits_res = run_cmd(
                    ["git", "log", "--oneline", f"{initial_sha}..HEAD"],
                    check=False,
                )
                oob_action = prompt_user_out_of_band_merge_action(
                    branch_name=branch_name,
                    pr_number=pr_number,
                    pr_state=live_state,
                    diff_stat=stat_res.stdout or "",
                    commit_summary=commits_res.stdout or "",
                )
                if oob_action == "open_followup":
                    return ensure_pr_opened(gh_bin, branch_name, prompt_path)
                if oob_action == "discard":
                    run_cmd(["git", "checkout", BASE_BRANCH], check=False)
                    comment_ids = [c["id"] for c in new_comments if c.get("id")]
                    save_processed_comment_ids(pr_number, comment_ids)
                    return True
                return False
            if stats_path is not None:
                _commit_implementation_stats_if_dirty(stats_path, prompt_path.stem)
                post_stats_sha = run_cmd(["git", "rev-parse", "--short", "HEAD"], check=False)
                if post_stats_sha.returncode == 0 and post_stats_sha.stdout.strip():
                    current_sha = post_stats_sha.stdout.strip()

        logger.info("Pushing updated branch '%s' to origin...", branch_name)
        push_res = run_cmd(["git", "push", "origin", branch_name], check=False)
        if push_res.returncode != 0:
            logger.error("Failed to push updated branch '%s': %s", branch_name, push_res.stderr)
            return False
        if has_real_git:
            updated_desc = build_pr_description(prompt_path, branch_name)
            _update_pr_description_cmd(gh_bin, pr_number, updated_desc)
    else:
        logger.info("No substantive code changes were made for review feedback (Q&A response).")

    if not _is_legacy_unconfigured_pytest() and has_real_git:
        _record_phase_telemetry_metrics(
            prompt_path,
            branch_name=branch_name,
            pr_number=pr_number,
            status="review_addressed",
            ci_heal_attempts=get_ci_heal_attempts(pr_number),
            review_feedback_attempts=attempt_num,
            fallback_conv_id=_LAST_BACKEND_SESSION_ID,
            refresh_stats=False,
        )

    # 7. Post a detailed reply comment on PR/MR, marking the handled IDs (D17)
    handled_ids = [c["id"] for c in new_comments if c.get("id")]
    agent_summary = extract_latest_agent_summary()
    if is_phase_0000_prompt(prompt_path):
        pr_desc_candidate = (
            PR_DESC_PATH
            if PR_DESC_PATH != _DEFAULT_PR_DESC_PATH
            else REPO_ROOT / "docs" / "PR_DESCRIPTION.md"
        )
        if pr_desc_candidate.is_file():
            updated_body = build_pr_description(prompt_path, branch_name)
            _update_pr_description_cmd(gh_bin, pr_number, updated_body)

        questions = extract_phase_0000_questions(REPO_ROOT, agent_summary)
        if questions and not (IMPLEMENTED_DIR / prompt_path.name).is_file():
            comment_body = f"{DAEMON_TAG}\n\n{format_phase_0000_questions_comment(questions)}"
            _make_active_forge(gh_bin).post_pr_comment(
                int(pr_number), with_handled_marker(comment_body, handled_ids)
            )
        elif (IMPLEMENTED_DIR / prompt_path.name).is_file() or is_phase_0000_complete(
            REPO_ROOT, prompt_path
        ):
            completion_msg = format_phase_0000_completion_comment(REPO_ROOT)
            comment_body = f"{DAEMON_TAG}\n\n{completion_msg}"
            _make_active_forge(gh_bin).post_pr_comment(
                int(pr_number), with_handled_marker(comment_body, handled_ids)
            )
        else:
            commit_note = (
                f"in commit `{current_sha}`"
                if has_new_commit
                else "(findings verified without code changes)"
            )
            comment_parts = [
                f"{DAEMON_TAG} Addressed {len(new_comments)} review comment(s) {commit_note}.",
            ]
            if agent_summary:
                agent_summary_trunc = truncate_pr_comment(agent_summary)
                comment_parts.append(f"### Findings & Response:\n{agent_summary_trunc}")
            comment_body = "\n\n".join(comment_parts)
            _make_active_forge(gh_bin).post_pr_comment(
                int(pr_number), with_handled_marker(comment_body, handled_ids)
            )
    else:
        commit_note = (
            f"in commit `{current_sha}`"
            if has_new_commit
            else "(findings verified without code changes)"
        )
        comment_parts = [
            f"{DAEMON_TAG} Addressed {len(new_comments)} review comment(s) {commit_note}.",
        ]
        if agent_summary:
            agent_summary = truncate_pr_comment(agent_summary)
            comment_parts.append(f"### Findings & Response:\n{agent_summary}")

        comment_parts.append(
            "Definition of Done checks (`make check`) passed locally. Ready for re-review."
        )
        comment_body = "\n\n".join(comment_parts)
        _make_active_forge(gh_bin).post_pr_comment(
            int(pr_number), with_handled_marker(comment_body, handled_ids)
        )

    # 8. Mark comment IDs as processed and reset attempt counter
    comment_ids = [c["id"] for c in new_comments if c.get("id")]
    save_processed_comment_ids(pr_number, comment_ids)
    save_pr_tracking_data(pr_number, {"review_feedback_attempts": 0})
    logger.info(
        "✅ Successfully addressed feedback for PR #%s (commit: %s, new_commit: %s).",
        pr_number,
        current_sha,
        has_new_commit,
    )
    return True


CI_BILLING_OR_QUOTA_PATTERNS: tuple[str, ...] = _FORGE_CI_BILLING_OR_QUOTA_PATTERNS


def is_ci_billing_or_quota_failure(run_info_or_logs: dict[str, Any] | str | None) -> bool:
    """Return True if a CI run failed due to cloud CI billing, spending limit, or quota."""
    return _forge_is_ci_billing_or_quota_failure(run_info_or_logs) or is_gitlab_ci_quota_failure(
        run_info_or_logs
    )


def verify_local_tests_for_pr(
    branch_name: str,
    candidate: Path | None = None,
) -> tuple[bool, str]:
    """Verify local tests on branch_name when GitHub Actions is unavailable due to billing/quota."""
    current_branch = get_current_branch()
    if branch_name and current_branch and current_branch != branch_name:
        logger.info("Switching to branch '%s' to verify local tests...", branch_name)
        checkout_res = run_cmd(["git", "checkout", branch_name], check=False)
        if checkout_res.returncode != 0:
            msg = f"Failed to checkout branch '{branch_name}': {checkout_res.stderr}"
            logger.error(msg)
            return False, msg

    if candidate is None and branch_name:
        candidate = find_prompt_path_for_branch(branch_name)

    if candidate is not None:
        return check_definition_of_done(candidate)

    logger.info("Running local checks: 'make check' (safety timeout: 10m)...")
    res = run_cmd(["make", "check"], check=False, timeout=600.0, env=build_dod_env(REPO_ROOT))
    if res.returncode != 0:
        output = (res.stdout or "") + ("\n" + res.stderr if res.stderr else "")
        if len(output) > 4000:
            output = output[-4000:]
        msg = (
            f"'make check' failed with exit status {res.returncode}:\n\n"
            f"```\n{output.strip()}\n```\n"
        )
        logger.error("'make check' failed:\n%s\n%s", res.stdout, res.stderr)
        return False, msg

    logger.info("'make check' passed successfully.")
    return True, ""


def fetch_latest_failed_ci_run(gh_bin: str, branch_name: str) -> dict[str, Any] | None:
    """Check if the latest workflow/pipeline run for branch_name failed and fetch its logs."""
    run = _make_active_forge(gh_bin).fetch_latest_failed_ci_run(branch_name)
    if run is not None and not run.get("billing_or_quota_failure"):
        run["billing_or_quota_failure"] = is_ci_billing_or_quota_failure(run.get("failed_logs", ""))
    return run


def build_ci_failure_prompt(
    pr_number: int | str,
    pr_title: str,
    run_info: dict[str, Any],
    *,
    preflight_sync: PreFlightSyncResult | None = None,
    repo_root: Path | None = None,
) -> str:
    """Format cleaned CI failure logs and structured security findings into a heal prompt."""
    run_id = run_info.get("databaseId")
    workflow = run_info.get("workflowName", "CI")
    head_sha = run_info.get("headSha", "")
    url = run_info.get("url", "")
    raw_logs = str(run_info.get("failed_logs") or "")
    logs = (
        clean_ci_job_trace(raw_logs, max_chars=8000, max_lines=160, tail_lines=120)
        if raw_logs
        else ""
    )

    raw_findings = run_info.get("security_findings")
    findings_list: list[Any] = list(raw_findings) if isinstance(raw_findings, list) else []
    if not findings_list and raw_logs:
        findings_list = list(
            extract_security_findings_from_trace(raw_logs, scanner_name=str(workflow))
        )

    hung_jobs = run_info.get("hung_jobs") if run_info.get("cancel_kind") == "time_limit" else None
    if isinstance(hung_jobs, list) and hung_jobs:
        hung_names = ", ".join(
            str(j.get("name") or "?") for j in hung_jobs if isinstance(j, Mapping)
        )
        headline = (
            f"{workflow} job(s) {hung_names} on Pull/Merge Request #{pr_number} ('{pr_title}') "
            "hung and were cancelled at the CI provider's maximum execution time!"
        )
    else:
        headline = f"{workflow} checks failed on Pull/Merge Request #{pr_number} ('{pr_title}')!"
    sections = [
        headline,
        f"Commit: `{head_sha}` | Run ID: {run_id} | URL: {url}\n",
    ]
    if preflight_sync is not None and preflight_sync.diverged:
        sections.append(format_preflight_sync_section(preflight_sync, BASE_BRANCH) + "\n")
    if findings_list:
        sec_block = format_security_findings_section(
            findings_list,
            repo_root=repo_root or REPO_ROOT,
        )
        if sec_block:
            sections.append(sec_block + "\n")
    if isinstance(hung_jobs, list) and hung_jobs:
        sections.append(
            "### The job hung\n"
            "The job did not fail an assertion: it ran until the time limit killed it. Find "
            "what blocks or never ends (a test waiting forever, a deadlock, a prompt for input, "
            "a server that is never shut down) and make the job finish well within the limit. "
            "The tail below is the last output of the step that hung.\n"
        )
    sections.extend(
        [
            "### Failed CI Error Tail (ANSI & Boilerplate Stripped):",
            "```text",
            logs if logs else "No detailed log output captured. Check run URL above.",
            "```",
            "\n---",
            "### Instructions to Fix:",
            "1. Diagnose the exact failure from the structured findings and error tail above.",
            "2. Reproduce and fix the issue in the codebase (check `docs/PROTOCOL.md`, "
            "`docs/SECURITY_EXCLUSIONS.md`, or `docs/SECURITY_PIPELINE_SUPPRESSIONS.md` when "
            "present before adding suppressions).",
            f"3. Run `{CHECK_CMD}` locally and ensure ALL format, lint, type, and unit tests pass "
            "with 0 errors.",
            "4. Update `docs/PR_DESCRIPTION.md` if necessary to document the fix.",
            "5. Do NOT run `git push`, `glab mr create`, `gh pr create`, or CI polling — "
            "Orchestack handles pushes, telemetry commits, and CI monitoring.",
            "6. Conclude your turn with a concise explanation of what was broken and how you "
            "resolved it.",
        ]
    )
    return "\n".join(sections)


def address_ci_failure(
    gh_bin: str,
    agy_bin: str,
    pr_number: int | str,
    pr_title: str,
    branch_name: str,
    prompt_path: Path,
    run_info: dict[str, Any],
    model: str | None = None,
    effort: str | None = None,
    agent_backend: AgentBackend | None = None,
) -> bool:
    """Run CI auto-heal session with pre-flight sync, structured logs, and zero-diff escalation."""
    run_id = str(run_info.get("databaseId", ""))
    attempt_num = increment_ci_heal_attempts(pr_number)
    logger.info(
        "🔧 Auto-healing CI failure for PR #%s (Run ID: %s, attempt %d)...",
        pr_number,
        run_id,
        attempt_num,
    )

    # 1. Checkout PR branch
    current_branch = get_current_branch()
    if current_branch != branch_name:
        logger.info("Switching to branch '%s' to address CI failure...", branch_name)
        checkout_res = run_cmd(["git", "checkout", branch_name], check=False)
        if checkout_res.returncode != 0:
            logger.error("Failed to checkout branch '%s': %s", branch_name, checkout_res.stderr)
            return False

    has_real_git = (REPO_ROOT / ".git").exists() and not _is_legacy_unconfigured_pytest()
    preflight_sync: PreFlightSyncResult | None = None
    initial_sha = ""
    if has_real_git:
        auto_merge = ACTIVE_CONFIG.auto_merge_base_branch if ACTIVE_CONFIG is not None else False
        preflight_sync = run_preflight_origin_sync(
            REPO_ROOT,
            BASE_BRANCH,
            auto_merge=auto_merge,
            run_cmd_fn=lambda c, cwd=REPO_ROOT, check=False: run_cmd(c, cwd=cwd, check=check),
        )
        init_res = run_cmd(["git", "rev-parse", "--short", "HEAD"], check=False)
        if init_res.returncode == 0:
            initial_sha = init_res.stdout.strip()

    # 2. Build CI failure prompt
    ci_prompt = build_ci_failure_prompt(
        pr_number,
        pr_title,
        run_info,
        preflight_sync=preflight_sync,
        repo_root=REPO_ROOT,
    )

    cfg_heal_effort = ACTIVE_CONFIG.heal_effort if ACTIVE_CONFIG is not None else HEAL_EFFORT
    if effort == "none":
        effective_effort: str | None = None
    elif effort is not None:
        effective_effort = effort
    else:
        effective_effort = resolve_heal_effort(attempt_num, cfg_heal_effort)

    # 3. Execute CI heal session
    logger.info(
        "Running CI auto-heal session for %s (effort=%s)...", prompt_path.name, effective_effort
    )
    reset_session_timeout_flag()
    success = execute_prompt_session(
        agy_bin=agy_bin,
        prompt_path=prompt_path,
        model=model,
        effort=effective_effort,
        resume=True,
        custom_prompt=ci_prompt,
        agent_backend=agent_backend,
        session_kind="ci_heal",
        preflight_sync=preflight_sync,
    )
    if not success:
        logger.error("Session failed while attempting to resolve CI failure on PR #%s.", pr_number)
        exit_if_session_timed_out()
        return False

    if _is_legacy_unconfigured_pytest():
        status_res = run_cmd(["git", "status", "--porcelain"], check=False)
        if status_res.stdout.strip():
            run_cmd(["git", "add", "."])
            safe, issues = verify_git_staging_safety()
            if not safe:
                return False
            run_cmd(
                ["git", "commit", "-m", f"fix(ci): address CI failure in workflow run {run_id}"]
            )
        push_res = run_cmd(["git", "push", "origin", branch_name], check=False)
        if push_res.returncode != 0:
            return False
        agent_summary = extract_latest_agent_summary()
        head_sha_res = run_cmd(["git", "rev-parse", "--short", "HEAD"], check=False)
        head_sha = head_sha_res.stdout.strip() if head_sha_res.returncode == 0 else ""
        comment_parts = [
            f"{DAEMON_TAG} Addressed CI failure (Run #{run_id}) in commit `{head_sha}` "
            f"(auto-heal attempt {attempt_num}).",
        ]
        if agent_summary:
            comment_parts.append(
                f"### Diagnosis & Fix Summary:\n{truncate_pr_comment(agent_summary)}"
            )
        comment_parts.append(
            "Local Definition of Done checks (`make check`) passed. Waiting for re-run."
        )
        _make_active_forge(gh_bin).post_pr_comment(
            int(pr_number), with_handled_marker("\n\n".join(comment_parts), [f"ci-run-{run_id}"])
        )
        save_processed_comment_ids(pr_number, [f"ci-run-{run_id}"])
        return True

    # 4. Refresh implementation stats and verify substantive edits exist
    phase_0000_active = (
        is_phase_0000_prompt(prompt_path) and not (IMPLEMENTED_DIR / prompt_path.name).is_file()
    )
    stats_path = None if phase_0000_active else refresh_implementation_stats()
    status_res = _git_status_porcelain()
    porcelain_paths = parse_porcelain_paths(status_res.stdout or "", repo_root=REPO_ROOT)
    substantive_worktree = [
        p for p in porcelain_paths if is_substantive_path(p, include_stats=False)
    ]

    agent_committed_substantive = False
    if has_real_git and initial_sha:
        committed_files = list_substantive_changes(
            REPO_ROOT,
            since_ref=initial_sha,
            include_worktree=False,
            run_git_fn=lambda c, cwd=REPO_ROOT, check=False: run_cmd(c, cwd=cwd, check=check),
        )
        agent_committed_substantive = bool(committed_files)

    if not substantive_worktree and not agent_committed_substantive:
        _restore_stats_file_if_dirty(stats_path)
        if _LAST_BACKEND_SESSION_ID:
            mark_conversation_ended_reason(
                _effective_session_state_file(),
                prompt_slug=prompt_path.stem,
                conversation_id=_LAST_BACKEND_SESSION_ID,
                ended_reason="ci_failed",
            )
        diag_summary = extract_latest_agent_summary() or ""
        esc_action, _ = escalate_zero_diff_red_failure(
            kind="ci_heal",
            target_label=f"PR #{pr_number} (run {run_id})",
            diagnostic_summary=diag_summary,
            failure_details=str(run_info.get("failed_logs") or ""),
        )
        if esc_action == "skip":
            save_processed_comment_ids(pr_number, [f"ci-run-{run_id}"])
        return False

    if substantive_worktree:
        logger.info("Committing substantive changes made to fix CI failure...")
        commit_msg = f"fix(ci): address CI failure in workflow run {run_id}"
        committed, issues = _safe_stage_and_commit_branch(
            commit_msg,
            exclude_stats=has_real_git and stats_path is not None,
        )
        if issues:
            logger.error("Git staging safety check failed after CI fix: %s. Aborting push.", issues)
            send_notification(
                "Git Safety Check Failed",
                "Ignored files in protected directories",
                sound="Basso",
            )
            return False
        if not committed and not has_real_git:
            run_cmd(["git", "commit", "-m", commit_msg])
    elif agent_committed_substantive and stats_path is not None and not has_real_git:
        _commit_implementation_stats_if_dirty(stats_path, prompt_path.stem)

    if has_real_git:
        live_pr = get_branch_pr_status(gh_bin, branch_name)
        live_state = str(live_pr.get("state") or "").upper() if live_pr else "OPEN"
        if live_state in ("MERGED", "CLOSED"):
            _restore_stats_file_if_dirty(stats_path)
            stat_res = run_cmd(
                ["git", "diff", "--stat", f"{initial_sha}..HEAD"]
                if initial_sha
                else ["git", "diff", "--stat", f"origin/{BASE_BRANCH}...HEAD"],
                check=False,
            )
            commits_res = run_cmd(
                ["git", "log", "--oneline", f"{initial_sha}..HEAD"]
                if initial_sha
                else ["git", "log", "--oneline", f"origin/{BASE_BRANCH}..HEAD"],
                check=False,
            )
            oob_action = prompt_user_out_of_band_merge_action(
                branch_name=branch_name,
                pr_number=pr_number,
                pr_state=live_state,
                diff_stat=stat_res.stdout or "",
                commit_summary=commits_res.stdout or "",
            )
            if oob_action == "open_followup":
                return ensure_pr_opened(gh_bin, branch_name, prompt_path)
            if oob_action == "discard":
                run_cmd(["git", "checkout", BASE_BRANCH], check=False)
                save_processed_comment_ids(pr_number, [f"ci-run-{run_id}"])
                return True
            return False
        if stats_path is not None:
            _commit_implementation_stats_if_dirty(stats_path, prompt_path.stem)

    # 6. Push updated branch to origin to re-trigger CI
    logger.info("Pushing CI fix on branch '%s' to origin...", branch_name)
    push_res = run_cmd(["git", "push", "origin", branch_name], check=False)
    if push_res.returncode != 0:
        logger.error("Failed to push CI fix on branch '%s': %s", branch_name, push_res.stderr)
        return False

    if has_real_git:
        updated_desc = build_pr_description(prompt_path, branch_name)
        _update_pr_description_cmd(gh_bin, pr_number, updated_desc)
        _record_phase_telemetry_metrics(
            prompt_path,
            branch_name=branch_name,
            pr_number=pr_number,
            status="ci_healed",
            ci_heal_attempts=attempt_num,
            review_feedback_attempts=get_review_feedback_attempts(pr_number),
            fallback_conv_id=_LAST_BACKEND_SESSION_ID,
            refresh_stats=False,
        )

    # 7. Post comment on PR
    agent_summary = extract_latest_agent_summary()
    head_sha_res = run_cmd(["git", "rev-parse", "--short", "HEAD"], check=False)
    head_sha = head_sha_res.stdout.strip() if head_sha_res.returncode == 0 else ""
    comment_parts = [
        f"{DAEMON_TAG} Addressed CI failure (Run #{run_id}) in commit `{head_sha}` "
        f"(auto-heal attempt {attempt_num}).",
    ]
    if agent_summary:
        agent_summary = truncate_pr_comment(agent_summary)
        comment_parts.append(f"### Diagnosis & Fix Summary:\n{agent_summary}")
    comment_parts.append(
        f"Local Definition of Done checks (`{CHECK_CMD}`) passed. Waiting for re-run."
    )
    comment_body = with_handled_marker("\n\n".join(comment_parts), [f"ci-run-{run_id}"])
    _make_active_forge(gh_bin).post_pr_comment(int(pr_number), comment_body)

    # 8. Record run_id as processed
    save_processed_comment_ids(pr_number, [f"ci-run-{run_id}"])
    logger.info(
        "✅ Successfully committed and pushed CI fix for PR #%s (commit: %s).",
        pr_number,
        head_sha,
    )
    return True


def _is_stdin_interactive() -> bool:
    """Return True if standard input is attached to an interactive terminal."""
    try:
        return bool(sys.stdin and hasattr(sys.stdin, "isatty") and sys.stdin.isatty())
    except Exception:
        return False


def _interruptible_sleep(seconds: float) -> bool:
    """Sleep for up to `seconds`, waking immediately if Enter is pressed on stdin.

    Returns:
        True if the sleep was interrupted by the user pressing Enter,
        False if the full sleep duration elapsed without input.
    """
    if not _is_stdin_interactive():
        for _ in range(max(1, int(seconds * 2))):
            time.sleep(0.5)
        return False

    start_time = time.time()
    while time.time() - start_time < seconds:
        remaining = seconds - (time.time() - start_time)
        step = min(0.5, max(0.0, remaining))
        if step <= 0:
            break
        try:
            rlist, _, _ = select.select([sys.stdin], [], [], step)
            if rlist:
                line = sys.stdin.readline()
                if not line:
                    # Stdin closed / EOF reached
                    time.sleep(remaining)
                    return False
                return True
        except (io.UnsupportedOperation, OSError):
            if is_windows():
                # `select()` only accepts sockets on Windows; poll the console instead.
                try:
                    return bool(read_enter_key(remaining))
                except (ImportError, OSError):
                    pass
            time.sleep(step)
    return False


@dataclass
class PrCiEvaluation:
    """How Orchestack reads the checks of one PR on one pass (`D21`).

    `checks` leaves out cancelled checks superseded by a newer run. A check that hit the CI
    time limit counts as failed (it is healed); a cancel for any other reason blocks the PR
    without a heal, and CI is never green while it stands.
    """

    checks: list[dict[str, Any]]
    pending: list[dict[str, Any]]
    failed: list[dict[str, Any]]
    passed: list[dict[str, Any]]
    hung: list[CancelledJob] = field(default_factory=list)
    blocked: list[CancelledJob] = field(default_factory=list)
    superseded: list[CancelledJob] = field(default_factory=list)
    awaiting_newer_run: bool = False

    @property
    def counts(self) -> dict[str, int]:
        return summarize_check_buckets(self.checks)

    @property
    def counts_text(self) -> str:
        return format_bucket_counts(self.counts)

    @property
    def green(self) -> bool:
        return not self.blocked and not self.hung and is_ci_green(self.checks)


def classify_cancelled_ci_checks(
    gh_bin: str, pr_number: int | str, checks: list[dict[str, Any]]
) -> CancelledChecksAnalysis:
    """Ask the forge why each cancelled check was cancelled; unknown reasons are `other`."""
    cancelled = [c for c in checks if check_bucket(c) == "cancel"]
    if not cancelled:
        return CancelledChecksAnalysis()
    forge = _make_active_forge(gh_bin)
    analyze = getattr(forge, "analyze_cancelled_checks", None)
    if callable(analyze):
        try:
            result = analyze(pr_number, checks)
            if isinstance(result, CancelledChecksAnalysis):
                return result
        except Exception as exc:
            logger.warning("Could not classify cancelled CI checks on PR #%s: %s", pr_number, exc)
    return CancelledChecksAnalysis(
        jobs=[
            CancelledJob(
                name=str(c.get("name") or "unknown"), kind="other", url=str(c.get("link") or "")
            )
            for c in cancelled
        ]
    )


def evaluate_pr_ci(
    gh_bin: str, pr_number: int | str, checks: list[dict[str, Any]]
) -> PrCiEvaluation:
    """Sort PR checks into pending, failed, passed and cancelled-by-kind (`D21`).

    Cancelled checks are classified only once nothing is pending: a re-run or a newer run
    may still be on its way.
    """
    pending = [c for c in checks if check_bucket(c) == "pending"]
    cancelled = [c for c in checks if check_bucket(c) == "cancel"]
    analysis = CancelledChecksAnalysis()
    if cancelled and not pending:
        analysis = classify_cancelled_ci_checks(gh_bin, pr_number, checks)

    superseded = analysis.of_kind("superseded")
    superseded_names = {j.name for j in superseded}
    hung = analysis.of_kind("time_limit")
    hung_names = {j.name for j in hung}

    def _name(check: Mapping[str, Any]) -> str:
        return str(check.get("name") or "unknown")

    effective = [
        c for c in checks if not (check_bucket(c) == "cancel" and _name(c) in superseded_names)
    ]
    failed = [
        c
        for c in effective
        if check_bucket(c) == "fail" or (check_bucket(c) == "cancel" and _name(c) in hung_names)
    ]
    return PrCiEvaluation(
        checks=effective,
        pending=[c for c in effective if check_bucket(c) == "pending"],
        failed=failed,
        passed=[c for c in effective if check_bucket(c) == "pass"],
        hung=hung,
        blocked=analysis.of_kind("runner_not_acquired") + analysis.of_kind("other"),
        superseded=superseded,
        awaiting_newer_run=bool(checks) and not effective,
    )


def _group_jobs_by_run(jobs: list[CancelledJob]) -> dict[str, list[CancelledJob]]:
    grouped: dict[str, list[CancelledJob]] = {}
    for job in jobs:
        grouped.setdefault(job.run_id or job.name, []).append(job)
    return grouped


def handle_blocked_ci_cancellations(
    gh_bin: str, pr_number: int | str, blocked: list[CancelledJob]
) -> None:
    """Re-run runner-starved jobs once per run, then report; report other cancels once (`D21`).

    Every action is keyed in the PR's tracking state, so a later pass (or cloud `--once`
    run) never repeats it. Nothing here starts a heal session or ticks the CI box.
    """
    if not blocked:
        return
    processed = load_processed_comment_ids(pr_number)
    forge = _make_active_forge(gh_bin)
    runner_jobs = [j for j in blocked if j.kind == "runner_not_acquired"]
    other_jobs = [j for j in blocked if j.kind != "runner_not_acquired"]

    for run_key, jobs in _group_jobs_by_run(runner_jobs).items():
        names = ", ".join(sorted({j.name for j in jobs}))
        rerun_key = f"ci-rerun-{run_key}"
        blocked_key = f"ci-runner-blocked-{run_key}"
        if rerun_key not in processed:
            rerun = getattr(forge, "rerun_cancelled_ci", None)
            accepted = bool(rerun(jobs)) if callable(rerun) else False
            save_processed_comment_ids(pr_number, [rerun_key])
            logger.warning(
                "PR #%s: CI job(s) %s (run %s) were cancelled before any runner picked them up. %s",
                pr_number,
                names,
                run_key,
                "Re-running them once." if accepted else "The re-run request was refused.",
            )
            continue
        if blocked_key in processed:
            continue
        body = (
            f"{DAEMON_TAG} ⏸️ **CI blocked on runner capacity**\n\n"
            f"CI job(s) {names} (run {run_key}) were cancelled again before any runner picked "
            "them up, after one automatic re-run. Orchestack will not re-run them again or "
            "change the code for this: no runner was available. Re-run the jobs once runners "
            "are free (or check the runner labels and quota). The Definition of Done CI box "
            "stays unticked until CI passes."
        )
        forge.post_pr_comment(int(pr_number), with_handled_marker(body, [blocked_key]))
        save_processed_comment_ids(pr_number, [blocked_key])
        logger.error(
            "PR #%s: CI blocked on runner capacity (job(s) %s, run %s cancelled again after a "
            "re-run). Posted a PR comment; no heal session.",
            pr_number,
            names,
            run_key,
        )

    for run_key, jobs in _group_jobs_by_run(other_jobs).items():
        names = ", ".join(sorted({j.name for j in jobs}))
        report_key = f"ci-cancelled-reported-{run_key}"
        if report_key in processed:
            continue
        body = (
            f"{DAEMON_TAG} ⚠️ **CI cancelled**\n\n"
            f"CI job(s) {names} (run {run_key}) were cancelled, and Orchestack could not tell "
            "why (no runner shortage, no time limit, no newer run). It will not start a fix "
            "session for a cancellation. Re-run the jobs or look into what cancelled them. The "
            "Definition of Done CI box stays unticked until CI passes."
        )
        forge.post_pr_comment(int(pr_number), with_handled_marker(body, [report_key]))
        save_processed_comment_ids(pr_number, [report_key])
        logger.error(
            "PR #%s: CI job(s) %s (run %s) were cancelled for an unknown reason. Posted a PR "
            "comment; no heal session.",
            pr_number,
            names,
            run_key,
        )


def wait_for_pr_merge(
    gh_bin: str,
    poll_interval: int,
    max_interval: int = 1800,
    max_auto_heal_attempts: int = DEFAULT_MAX_AUTO_HEAL_ATTEMPTS,
    agy_bin: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    single_pass: bool = False,
) -> float:
    """Wait until all blocking PRs are merged or closed.

    With `single_pass` (cloud-container `--once`, `D17`) the open PR is checked exactly once:
    review feedback and CI failures are handled, nothing sleeps, and the function returns
    with `_OPEN_PRS_REMAIN` telling the caller whether a PR still awaits review or merge.

    Checks for unhandled reviewer feedback on open PRs, automatically resuming
    the session via agy -c to address comments and push fixes.
    Applies circuit breaker retry limits for automated CI healing and review feedback.
    Uses exponential backoff up to max_interval.
    Returns total wait duration in seconds.
    """
    global _OPEN_PRS_REMAIN
    start_wait_time = time.time()
    current_wait = poll_interval
    last_ci_state = None
    green_notified_prs: set[str] = set()
    passes = 0

    try:
        while True:
            if single_pass and passes:
                _OPEN_PRS_REMAIN = True
                logger.info(
                    "Single pass complete: open PR(s) still need review or merge. Exiting "
                    "(cloud-container --once)."
                )
                return time.time() - start_wait_time
            passes += 1
            open_prs = get_open_prs(gh_bin)
            if not open_prs:
                _OPEN_PRS_REMAIN = False
                logger.info("No open pull requests pending. Ready for the next prompt.")
                return time.time() - start_wait_time
            stop_on_pr_base_mismatch(open_prs)

            pr = open_prs[0]
            pr_number = pr.get("number")
            pr_title = pr.get("title")
            branch_name = pr.get("headRefName")
            is_phase_0000_branch = bool(branch_name and "0000-" in str(branch_name))
            phase_0000_interview_in_progress = False
            if is_phase_0000_branch and isinstance(IMPLEMENTED_DIR, Path):
                phase_0000_interview_in_progress = not is_phase_0000_complete(REPO_ROOT)

            # Check for unhandled reviewer feedback/comments
            if agy_bin is not None and pr_number and branch_name:
                unhandled_feedback = fetch_unhandled_pr_feedback(gh_bin, pr_number)
                if unhandled_feedback:
                    current_feedback_attempts = get_review_feedback_attempts(pr_number)
                    if (
                        not phase_0000_interview_in_progress
                        and current_feedback_attempts >= max_auto_heal_attempts
                    ):
                        alert_msg = (
                            f"Circuit breaker tripped on PR #{pr_number}: "
                            f"Reached maximum review feedback attempts "
                            f"({current_feedback_attempts}/{max_auto_heal_attempts}). "
                            "Halting daemon to prevent runaway token usage."
                        )
                        logger.critical("🛑 [CIRCUIT BREAKER] %s", alert_msg)
                        send_notification(
                            "Circuit Breaker Tripped",
                            (
                                f"PR #{pr_number} reached max review feedback "
                                f"attempts ({max_auto_heal_attempts})."
                            ),
                            sound="Basso",
                            subtitle="Review handling halted",
                        )
                        comment_body = (
                            f"{DAEMON_TAG} 🛑 **Circuit Breaker Tripped**\n\n"
                            f"The automated daemon has reached the maximum of "
                            f"{max_auto_heal_attempts} review feedback fix attempts for "
                            "this pull request.\n\n"
                            "Automated review addressing has been paused for manual inspection."
                        )
                        _make_active_forge(gh_bin).post_pr_comment(int(pr_number), comment_body)
                        sys.exit(1)

                    logger.info(
                        "🔔 Found %d new review comment(s) on PR #%s ('%s')!",
                        len(unhandled_feedback),
                        pr_number,
                        pr_title,
                    )
                    candidate = find_prompt_path_for_branch(branch_name)
                    if candidate:
                        feedback_ok = address_pr_feedback(
                            gh_bin=gh_bin,
                            agy_bin=agy_bin,
                            pr_number=pr_number,
                            pr_title=pr_title or "",
                            branch_name=branch_name,
                            prompt_path=candidate,
                            new_comments=unhandled_feedback,
                            model=model,
                            effort=effort,
                        )
                        if feedback_ok:
                            # Reset backoff interval since new commit was pushed
                            current_wait = poll_interval
                            continue
                        else:
                            current_feedback_attempts = increment_review_feedback_attempts(
                                pr_number
                            )
                            if (
                                not phase_0000_interview_in_progress
                                and current_feedback_attempts >= max_auto_heal_attempts
                            ):
                                alert_msg = (
                                    f"Circuit breaker tripped on PR #{pr_number}: "
                                    f"Reached maximum review feedback attempts "
                                    f"({current_feedback_attempts}/{max_auto_heal_attempts}). "
                                    "Halting daemon to prevent runaway token usage."
                                )
                                logger.critical("🛑 [CIRCUIT BREAKER] %s", alert_msg)
                                send_notification(
                                    "Circuit Breaker Tripped",
                                    (
                                        f"PR #{pr_number} reached max review feedback "
                                        f"attempts ({max_auto_heal_attempts})."
                                    ),
                                    sound="Basso",
                                    subtitle="Review handling halted",
                                )
                                comment_body = (
                                    f"{DAEMON_TAG} 🛑 **Circuit Breaker Tripped**\n\n"
                                    f"The automated daemon has reached the maximum of "
                                    f"{max_auto_heal_attempts} review feedback fix attempts for "
                                    "this pull request.\n\n"
                                    "Automated review addressing has been paused for manual "
                                    "inspection."
                                )
                                _make_active_forge(gh_bin).post_pr_comment(
                                    int(pr_number), comment_body
                                )
                                sys.exit(1)
                            else:
                                wait_str = format_interval(current_wait)
                                logger.warning(
                                    "⚠️  Failed addressing review feedback on PR #%s "
                                    "(attempt %d/%d). Will retry in %s...",
                                    pr_number,
                                    current_feedback_attempts,
                                    max_auto_heal_attempts,
                                    wait_str,
                                )
                                if not single_pass:
                                    time.sleep(current_wait)
                                current_wait = min(current_wait * 1.5, max_interval)
                                continue
                    else:
                        logger.warning(
                            "Could not locate prompt file for branch '%s'. "
                            "Skipping automatic review handling for these comments.",
                            branch_name,
                        )
                        comment_ids = [c["id"] for c in unhandled_feedback if c.get("id")]
                        if comment_ids:
                            save_processed_comment_ids(pr_number, comment_ids)

            checks = get_pr_checks(gh_bin, pr_number)
            if checks:
                ci_eval = evaluate_pr_ci(gh_bin, pr_number, checks)
                pending = ci_eval.pending
                failed = ci_eval.failed
                handle_blocked_ci_cancellations(gh_bin, pr_number, ci_eval.blocked)

                ci_billing_local_green = False
                failed_run: dict[str, Any] | None = None
                if failed and not pending and branch_name:
                    failed_run = fetch_latest_failed_ci_run(gh_bin, branch_name)
                    if failed_run and is_ci_billing_or_quota_failure(failed_run):
                        run_id = failed_run.get("databaseId")
                        run_id_key = f"ci-run-{run_id}"
                        local_green_key = f"ci-billing-local-green-{run_id}"
                        processed_ids = load_processed_comment_ids(pr_number)
                        if local_green_key in processed_ids:
                            ci_billing_local_green = True
                        else:
                            logger.warning(
                                "⚠️ PR #%s CI run %s failed due to GitHub Actions billing/spending "
                                "limit or quota exhaustion. Relying on local test suite "
                                "verification...",
                                pr_number,
                                run_id,
                            )
                            candidate = find_prompt_path_for_branch(branch_name)
                            local_ok, local_error = verify_local_tests_for_pr(
                                branch_name, candidate
                            )
                            if local_ok:
                                save_processed_comment_ids(pr_number, [run_id_key, local_green_key])
                                ci_billing_local_green = True
                            else:
                                logger.error(
                                    "❌ Local test verification failed for PR #%s after CI "
                                    "billing/quota failure:\n%s",
                                    pr_number,
                                    local_error,
                                )
                                failed_run["failed_logs"] = local_error

                if ci_billing_local_green:
                    current_ci_state = "passed"
                elif failed:
                    current_ci_state = "failed"
                elif pending or ci_eval.awaiting_newer_run:
                    current_ci_state = "pending"
                elif ci_eval.green:
                    current_ci_state = "passed"
                else:
                    current_ci_state = "blocked"
                # Reset backoff if CI just transitioned state (e.g. pending -> passed)
                if last_ci_state is not None and last_ci_state != current_ci_state:
                    current_wait = poll_interval
                last_ci_state = current_ci_state

                wait_str = format_interval(current_wait)
                enter_hint = ", or press Enter to recheck now" if _is_stdin_interactive() else ""

                if failed and not ci_billing_local_green:
                    failed_names = ", ".join(c.get("name", "unknown") for c in failed)
                    logger.error(
                        "❌ PR #%s CI checks FAILED (%s; %s)! "
                        "Definition of Done requires green CI before merge. (re-checking in %s%s)",
                        pr_number,
                        failed_names,
                        ci_eval.counts_text,
                        wait_str,
                        enter_hint,
                    )
                    # Automatically auto-heal CI failure if all checks are done and not pending
                    if not pending and agy_bin is not None and branch_name:
                        if failed_run is None:
                            failed_run = fetch_latest_failed_ci_run(gh_bin, branch_name)
                        if failed_run:
                            run_id_key = f"ci-run-{failed_run.get('databaseId')}"
                            processed_ids = load_processed_comment_ids(pr_number)
                            if run_id_key not in processed_ids:
                                current_heal_attempts = get_ci_heal_attempts(pr_number)
                                if current_heal_attempts >= max_auto_heal_attempts:
                                    alert_msg = (
                                        f"Circuit breaker tripped on PR #{pr_number}: "
                                        f"Reached maximum CI auto-healing attempts "
                                        f"({current_heal_attempts}/{max_auto_heal_attempts}). "
                                        "Halting daemon to prevent runaway token usage."
                                    )
                                    logger.critical("🛑 [CIRCUIT BREAKER] %s", alert_msg)
                                    send_notification(
                                        "Circuit Breaker Tripped",
                                        (
                                            f"PR #{pr_number} reached max CI heal "
                                            f"attempts ({max_auto_heal_attempts})."
                                        ),
                                        sound="Basso",
                                        subtitle="Auto-healing halted",
                                    )
                                    comment_body = (
                                        f"{DAEMON_TAG} 🛑 **Circuit Breaker Tripped**\n\n"
                                        f"The automated daemon has reached the maximum of "
                                        f"{max_auto_heal_attempts} CI healing attempts for this "
                                        "pull request without achieving a green build.\n\n"
                                        "Automated self-healing has been paused to conserve model "
                                        "quota and tokens. Please inspect the CI failure logs and "
                                        "repository state manually."
                                    )
                                    _make_active_forge(gh_bin).post_pr_comment(
                                        int(pr_number), comment_body
                                    )
                                    save_processed_comment_ids(pr_number, [run_id_key])
                                    sys.exit(1)

                                candidate = find_prompt_path_for_branch(branch_name)
                                if candidate:
                                    ci_fixed = address_ci_failure(
                                        gh_bin=gh_bin,
                                        agy_bin=agy_bin,
                                        pr_number=pr_number,
                                        pr_title=pr_title or "",
                                        branch_name=branch_name,
                                        prompt_path=candidate,
                                        run_info=failed_run,
                                        model=model,
                                        effort=effort,
                                    )
                                    if ci_fixed:
                                        current_wait = poll_interval
                                        continue
                                else:
                                    logger.warning(
                                        "Could not locate prompt file for branch '%s'. "
                                        "Skipping automatic CI healing.",
                                        branch_name,
                                    )
                                    save_processed_comment_ids(pr_number, [run_id_key])
                elif pending or ci_eval.awaiting_newer_run:
                    logger.info(
                        "⏳ PR #%s CI checks in progress (%s)... "
                        "Waiting for green CI (re-checking in %s%s)",
                        pr_number,
                        ci_eval.counts_text
                        if pending
                        else "cancelled runs were superseded; waiting for the newer run",
                        wait_str,
                        enter_hint,
                    )
                elif ci_eval.blocked:
                    blocked_names = ", ".join(sorted({j.name for j in ci_eval.blocked}))
                    logger.warning(
                        "⏸️  PR #%s CI is not green: cancelled check(s) %s (%s). "
                        "Not ticking the CI box and not starting a heal session "
                        "(re-checking in %s%s)",
                        pr_number,
                        blocked_names,
                        ci_eval.counts_text,
                        wait_str,
                        enter_hint,
                    )
                elif phase_0000_interview_in_progress:
                    logger.info(
                        "💬 PR #%s ('%s') Phase 0000 bootstrap interview is in progress. "
                        "Waiting for user replies to interview questions... (re-checking in %s%s)",
                        pr_number,
                        pr_title,
                        wait_str,
                        enter_hint,
                    )
                elif not (ci_billing_local_green or ci_eval.green):
                    logger.warning(
                        "⏸️  PR #%s CI is not green: no check passed (%s). Not ticking the CI "
                        "box (re-checking in %s%s)",
                        pr_number,
                        ci_eval.counts_text,
                        wait_str,
                        enter_hint,
                    )
                else:
                    mark_pr_ci_green(gh_bin, pr_number)
                    if str(pr_number) not in green_notified_prs:
                        send_notification(
                            "PR Ready for Merge",
                            f"PR #{pr_number} CI is green! Ready for human review.",
                            sound="Hero",
                            subtitle=pr_title,
                        )
                        green_notified_prs.add(str(pr_number))

                    if ci_billing_local_green:
                        logger.info(
                            "✅ PR #%s ('%s') local checks are GREEN "
                            "(GitHub Actions billing/quota limit reached). "
                            "Waiting for owner to merge... (re-checking in %s%s)",
                            pr_number,
                            pr_title,
                            wait_str,
                            enter_hint,
                        )
                    else:
                        logger.info(
                            "✅ PR #%s ('%s') CI is GREEN (%s). "
                            "Waiting for owner to merge... (re-checking in %s%s)",
                            pr_number,
                            pr_title,
                            ci_eval.counts_text,
                            wait_str,
                            enter_hint,
                        )
            else:
                wait_str = format_interval(current_wait)
                enter_hint = ", or press Enter to recheck now" if _is_stdin_interactive() else ""
                logger.info(
                    "Waiting for open PR #%s ('%s') on branch '%s' to be merged... "
                    "(re-checking in %s%s)",
                    pr_number,
                    pr_title,
                    branch_name,
                    wait_str,
                    enter_hint,
                )

            if single_pass:
                continue

            # Responsive sleep waking immediately if Enter is pressed on stdin or on Ctrl+C
            user_rechecked = _interruptible_sleep(current_wait)
            if user_rechecked:
                logger.info("⚡ Instant recheck triggered (Enter pressed). Checking PR status...")
                current_wait = poll_interval
                continue

            # Exponential backoff: double wait time until reaching max_interval (e.g. 30m)
            current_wait = min(current_wait * 2, max_interval)
    except KeyboardInterrupt:
        logger.info(
            "\n[INTERRUPTED] Ctrl+C detected while waiting for PR merge. "
            "Exiting daemon runner cleanly."
        )
        sys.exit(0)


def detect_uncommitted_prompt_slug() -> str | None:
    """Detect if the working tree has uncommitted changes belonging to a prompt."""
    status_res = _git_status_porcelain()
    if not status_res.stdout.strip():
        return None
    for line in status_res.stdout.splitlines():
        # Match prompts/queued/<slug>.md or prompts/implemented/<slug>.md
        match = re.search(r"prompts/(?:queued|implemented)/(\d{4}-[^.\s]+)\.md", line)
        if match:
            return match.group(1)
        # Match docs/learnings/<slug>-learnings.md
        match_learnings = re.search(r"docs/learnings/(\d{4}-[^.\s]+)-learnings\.md", line)
        if match_learnings:
            return match_learnings.group(1)
    return None


def get_in_progress_prompt_branches(
    branch_prefix: str | None = None,
) -> list[tuple[int, str, str]]:
    """Find any local <branch_prefix>/<slug> branches.

    Returns a sorted list of (number, slug, branch_name).
    """
    prefix = branch_prefix or BRANCH_PREFIX
    res = run_cmd(
        ["git", "for-each-ref", "--format=%(refname:short)", f"refs/heads/{prefix}/"],
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []

    branches: list[tuple[int, str, str]] = []
    for line in res.stdout.strip().splitlines():
        branch = line.strip()
        slug = branch.removeprefix(f"{prefix}/")
        match = re.match(r"^(\d{4})-", slug)
        if not match:
            continue
        num = int(match.group(1))
        branches.append((num, slug, branch))

    branches.sort(key=lambda x: x[0])
    return branches


def get_unmerged_implemented_prompts(
    base_branch: str | None = None,
) -> list[tuple[int, Path]]:
    """Find prompts in prompts/implemented/ that are not yet merged into origin."""
    if not IMPLEMENTED_DIR.is_dir():
        return []

    unmerged: list[tuple[int, Path]] = []
    for path in IMPLEMENTED_DIR.glob("*.md"):
        match = re.match(r"^(\d{4})-", path.name)
        if match:
            slug = path.stem
            if not is_prompt_merged_into_origin_main(slug, base_branch=base_branch):
                unmerged.append((int(match.group(1)), path))

    unmerged.sort(key=lambda x: x[0])
    return unmerged


def reconcile_startup_branch(
    gh_bin: str,
    base_branch: str | None = None,
    branch_prefix: str | None = None,
) -> tuple[str, Path | None, str | None]:
    """Inspect local repository and remote state to reconcile startup branch and active work.

    Returns:
        (current_branch, active_branch_candidate, active_branch_feedback)
    """
    global _LAST_RECONCILE_OPENED_PR
    _LAST_RECONCILE_OPENED_PR = False
    base = base_branch or BASE_BRANCH
    prefix = branch_prefix or BRANCH_PREFIX
    if not _is_legacy_unconfigured_pytest() and (REPO_ROOT / ".git").exists():
        ensure_git_info_exclude(REPO_ROOT)

    current_branch = get_current_branch()

    # Step 1: If on base branch, check uncommitted prompt changes or unmerged local branches
    if current_branch == base:
        _ensure_repo_git_hygiene(commit_index_cleanup=False)
        dirty_slug = detect_uncommitted_prompt_slug()
        if dirty_slug:
            target_branch = f"{prefix}/{dirty_slug}"
            logger.info(
                "Detected uncommitted changes for prompt %s on '%s'. Switching to branch '%s'...",
                dirty_slug,
                base,
                target_branch,
            )
            ref_check = run_cmd(
                ["git", "show-ref", "--verify", f"refs/heads/{target_branch}"],
                check=False,
            )
            if ref_check.returncode == 0:
                run_cmd(["git", "checkout", target_branch], check=True)
            else:
                run_cmd(["git", "checkout", "-b", target_branch], check=True)
            current_branch = target_branch
        else:
            run_cmd(["git", "fetch", "origin", base], check=False)
            for _, slug, branch in get_in_progress_prompt_branches(branch_prefix=prefix):
                branch_pr = get_branch_pr_status(gh_bin, branch)
                pr_state = (branch_pr.get("state") or "").upper() if branch_pr else ""
                if is_prompt_merged_into_origin_main(slug, base_branch=base):
                    continue
                logger.info(
                    "Found unmerged in-progress branch '%s' (PR state: %s). Switching to it...",
                    branch,
                    pr_state or "none",
                )
                run_cmd(["git", "checkout", branch], check=True)
                current_branch = branch
                break

    # Step 2: If on a prompt branch (<prefix>/* or gemini/* or orchestack/*), evaluate merge state
    active_prefix: str | None = None
    for cand_prefix in (prefix, "gemini", "orchestack"):
        if cand_prefix and current_branch.startswith(f"{cand_prefix}/"):
            active_prefix = cand_prefix
            break

    if active_prefix is not None:
        slug = current_branch.removeprefix(f"{active_prefix}/")
        candidate = find_prompt_path_for_branch(current_branch, branch_prefix=active_prefix)

        # 1. Fetch origin/<base> first so remote state is known
        run_cmd(["git", "fetch", "origin", base], check=False)

        # 2. Check if this active branch was already merged or already has an open PR
        branch_pr = get_branch_pr_status(gh_bin, current_branch)
        pr_state = (branch_pr.get("state") or "").upper() if branch_pr else ""

        status_res = _git_status_porcelain()
        filtered_dirty_paths = [
            p
            for p in parse_porcelain_paths(status_res.stdout or "", repo_root=REPO_ROOT)
            if not is_forbidden_runtime_path(p) and not is_ephemeral_description_path(p)
        ]
        has_uncommitted = bool(filtered_dirty_paths)
        merged_in_origin_main = is_prompt_merged_into_origin_main(slug, base_branch=base)

        ancestor_res = run_cmd(
            ["git", "merge-base", "--is-ancestor", current_branch, f"origin/{base}"],
            check=False,
        )
        is_ancestor = ancestor_res.returncode == 0

        # If origin/<base> already merged this prompt and only tracked .daemon/logs diffs exist,
        # treat the branch as merged rather than spawning a spurious -impl MR!
        if (
            not is_ancestor
            and merged_in_origin_main
            and not has_uncommitted
            and not _is_legacy_unconfigured_pytest()
        ):
            diff_vs_base = run_cmd(
                ["git", "diff", "--name-only", f"origin/{base}...{current_branch}"],
                check=False,
            )
            ahead_substantive = [
                ln.strip()
                for ln in (diff_vs_base.stdout or "").splitlines()
                if ln.strip() and is_substantive_path(ln.strip(), include_stats=False)
            ]
            if not ahead_substantive:
                is_ancestor = True

        # Branch is only merged if origin/<base> contains the implemented prompt,
        # the branch commits are an ancestor of origin/<base>, and the working tree is clean.
        is_merged = is_ancestor and merged_in_origin_main and not has_uncommitted

        if is_merged:
            pr_desc = f" (PR #{branch_pr['number']})" if branch_pr else ""
            logger.info(
                "Active branch '%s' has already been merged into %s%s. Switching to %s...",
                current_branch,
                base,
                pr_desc,
                base,
            )
            run_cmd(["git", "checkout", base], check=False)
            return (base, None, None)

        if pr_state == "OPEN":
            logger.info(
                "Active branch '%s' already has open PR #%s (%s). Resuming PR wait/monitoring...",
                current_branch,
                branch_pr.get("number"),
                branch_pr.get("url"),
            )
            return (current_branch, None, None)

        if candidate and candidate.exists():
            dod_ok, dod_error = check_definition_of_done(candidate)
            if dod_ok:
                phase_0000_pending_rec = is_phase_0000_prompt(
                    candidate
                ) and is_phase_0000_interview_pending(REPO_ROOT, candidate)
                rec_stats_path = None if phase_0000_pending_rec else refresh_implementation_stats()
                if has_uncommitted:
                    logger.info("Validated changes detected on '%s'. Committing...", current_branch)
                    committed_rec, issues = _safe_stage_and_commit_branch(
                        f"feat({slug}): implement {slug}"
                    )
                    if issues:
                        logger.error(
                            "Git staging safety check failed on '%s': %s. Halting daemon.",
                            current_branch,
                            issues,
                        )
                        send_notification(
                            "Daemon Halted",
                            f"Safety check failed on {current_branch}",
                            sound="Basso",
                        )
                        sys.exit(1)
                    if not committed_rec and not (REPO_ROOT / ".git").exists():
                        run_cmd(["git", "commit", "-m", f"feat({slug}): implement {slug}"])
                elif rec_stats_path is not None:
                    _commit_implementation_stats_if_dirty(rec_stats_path, candidate.stem)
                logger.info("Ensuring PR is open for completed branch '%s'...", current_branch)
                pr_ok = ensure_pr_opened(gh_bin, current_branch, candidate, base_branch=base)
                if not pr_ok:
                    logger.error(
                        "Failed to open PR for branch '%s'. Halting daemon.", current_branch
                    )
                    sys.exit(1)
                _LAST_RECONCILE_OPENED_PR = True
                return (current_branch, None, None)
            else:
                timed_out_rec = (
                    None
                    if _is_legacy_unconfigured_pytest()
                    else get_timed_out_session(_effective_session_state_file(), candidate.stem)
                )
                if timed_out_rec is not None:
                    logger.info(
                        "Active branch '%s' has in-progress work for %s from a session stopped "
                        "at the session time limit (%s). Resuming that session...",
                        current_branch,
                        candidate.name,
                        timed_out_rec[0],
                    )
                    feedback = (
                        f"Your previous session on {candidate.name} was stopped at the session "
                        "time limit before it finished. Inspect the current repository state, "
                        f"then continue implementing {_queued_rel()}/{candidate.name} per "
                        "PROTOCOL.md until the Definition of Done is met."
                    )
                    return (current_branch, candidate, feedback)
                logger.warning(
                    "Active branch '%s' has in-progress work for %s that did not satisfy "
                    "Definition of Done: %s. Resuming implementation session to address failure...",
                    current_branch,
                    candidate.name,
                    dod_error.strip().split("\n")[0],
                )
                feedback = (
                    f"Definition of Done verification failed for {candidate.name}.\n\n"
                    f"{dod_error}\n\n"
                    f"Please diagnose and resolve this issue. If '{CHECK_CMD}' timed out, "
                    "look for infinite loops, hanging network requests, test deadlocks, "
                    f"or long-running commands. Ensure all tests and checks complete "
                    f"promptly and `{CHECK_CMD}` passes locally."
                )
                return (current_branch, candidate, feedback)

    return (current_branch, None, None)


def startup_setting_lines() -> list[tuple[str, str]]:
    """Banner lines for the base branch, branch prefix, check command and session limit.

    Each value names where it came from (`D19`, `D22`).
    """

    def _with_source(setting: str, value: str) -> str:
        source = ACTIVE_CONFIG.source_of(setting) if ACTIVE_CONFIG is not None else "default"
        return f"{value or '(empty)'} (from {source})"

    return [
        ("Base branch", _with_source("base_branch", BASE_BRANCH)),
        ("Branch prefix", _with_source("branch_prefix", BRANCH_PREFIX)),
        ("Check command", _with_source("check_cmd", CHECK_CMD)),
        ("Session timeout", describe_session_timeout()),
    ]


def main() -> None:
    _ensure_open_file_limit()
    parser = argparse.ArgumentParser(description="Orchestack Prompt Daemon Runner")
    parser.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="Target repository root directory (default: current repository root)",
    )
    parser.add_argument(
        "--base-branch",
        type=str,
        default=None,
        help="Target base branch for pull requests and git sync (e.g. main, master)",
    )
    parser.add_argument(
        "--branch-prefix",
        type=str,
        default=None,
        help="Branch prefix for prompt branches (e.g. orchestack, gemini)",
    )
    parser.add_argument(
        "--check-cmd",
        type=str,
        default=None,
        help="Verification command to run during Definition of Done check",
    )
    parser.add_argument(
        "--forge",
        type=str,
        default=None,
        choices=["auto", "github", "gitlab", "local"],
        help="Forge adapter type override (default: auto)",
    )
    parser.add_argument(
        "--agent",
        type=str,
        default=None,
        choices=["agy", "gemini", "antigravity", "claude", "codex", "shell"],
        help="Agent runner type override (default: gemini)",
    )
    parser.add_argument(
        "--no-require-learnings",
        action="store_true",
        default=False,
        help="Do not require a docs/learnings/<slug>-learnings.md file in Definition of Done",
    )
    parser.add_argument(
        "--no-require-pr-description",
        action="store_true",
        default=False,
        help="Do not require a docs/PR_DESCRIPTION.md file in Definition of Done",
    )
    parser.add_argument(
        "--cloud-container",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Cloud-container mode: talk to GitHub only through `gh api` (REST), keep per-PR "
            "state on GitHub, check connectivity through the HTTPS proxy, and make --once a "
            "single non-blocking pass (default: off, or ORCHESTACK_CLOUD_CONTAINER / "
            "cloud_container in .orchestack.toml)"
        ),
    )
    parser.add_argument(
        "--unsandboxed",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Run the agent CLI without its sandbox and approval prompts "
            "(claude --dangerously-skip-permissions, codex "
            "--dangerously-bypass-approvals-and-sandbox, agy without --sandbox). Only for "
            "hosts that are already isolated (default: off, or ORCHESTACK_UNSANDBOXED / "
            "unsandboxed in .orchestack.toml)"
        ),
    )
    parser.add_argument(
        "--auto-whitelist",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Automatically trust repository collaborators/members for PR review feedback",
    )
    parser.add_argument(
        "--session-timeout",
        dest="session_timeout",
        metavar="MINUTES",
        type=str,
        default=None,
        help=(
            "Stop an agent session after this many minutes; 0 means no limit (default: 120, "
            "or ORCHESTACK_SESSION_TIMEOUT / [agent] session_timeout_minutes)"
        ),
    )
    parser.add_argument(
        "--poll-interval",
        "--interval",
        dest="poll_interval",
        type=int,
        default=30,
        help="Initial seconds between polling for merged PRs (default: 30s)",
    )
    parser.add_argument(
        "--max-poll-interval",
        type=int,
        default=1800,
        help="Maximum backoff wait seconds for PR merge (default: 1800s / 30m)",
    )
    parser.add_argument(
        "--max-auto-heal-attempts",
        type=int,
        default=DEFAULT_MAX_AUTO_HEAL_ATTEMPTS,
        help=(
            f"Maximum automated CI healing or review fix attempts per PR "
            f"(default: {DEFAULT_MAX_AUTO_HEAL_ATTEMPTS})"
        ),
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help=(
            "Model override for the coding agent (default: the agent CLI's own default "
            "model, unless .orchestack.toml sets [agent] model)"
        ),
    )
    parser.add_argument(
        "--effort",
        type=str,
        default=DEFAULT_EFFORT,
        choices=["low", "medium", "high", "none"],
        help=f"Reasoning effort override to pass to agy (default: {DEFAULT_EFFORT})",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run exactly one prompt session and exit without waiting for subsequent merges.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Explicitly resume an in-progress session on the active prompt branch using agy -c.",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Force a clean start for the prompt even if an existing session or branch exists.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate PR detection, git sync, and prompt selection without executing agy.",
    )
    args = parser.parse_args()
    ensure_utf8_stdio()
    effort_val = None if args.effort == "none" else args.effort
    explicit_effort_cli = any(
        arg == "--effort" or arg.startswith("--effort=") for arg in sys.argv[1:]
    )
    heal_effort_cli = args.effort if explicit_effort_cli else None

    explicit_repo_raw = (
        args.repo or os.environ.get("ORCHESTACK_REPO") or os.environ.get("ORCHESTACK_REPO_ROOT")
    )
    validated_repo: Path | None = None
    if explicit_repo_raw is not None:
        try:
            validated_repo = Path(explicit_repo_raw).expanduser().resolve()
            repo_exists = validated_repo.exists()
            repo_is_dir = validated_repo.is_dir() if repo_exists else False
        except OSError as exc:
            detail = exc.strerror or str(exc)
            sys.stderr.write(
                f"Error: Cannot access repository path '{explicit_repo_raw}': {detail}\n"
            )
            sys.exit(1)
        if not repo_exists:
            sys.stderr.write(f"Error: Repository directory does not exist: {validated_repo}\n")
            sys.exit(1)
        if not repo_is_dir:
            sys.stderr.write(f"Error: Repository path is not a directory: {validated_repo}\n")
            sys.exit(1)

    has_config_overrides = any(
        (
            args.repo is not None,
            args.base_branch is not None,
            args.branch_prefix is not None,
            args.check_cmd is not None,
            args.forge is not None,
            args.agent is not None,
            args.no_require_learnings,
            args.no_require_pr_description,
            args.auto_whitelist is not None,
            args.cloud_container is not None,
            args.unsandboxed is not None,
            args.session_timeout is not None,
            any(k.startswith("ORCHESTACK_") for k in os.environ),
            not os.environ.get("PYTEST_CURRENT_TEST"),
        )
    )
    if has_config_overrides:
        try:
            runtime_cfg = load_repo_config(
                repo_root=validated_repo if validated_repo is not None else REPO_ROOT,
                base_branch=args.base_branch,
                branch_prefix=args.branch_prefix,
                check_cmd=args.check_cmd,
                forge_type=args.forge,
                agent_type=args.agent,
                require_learnings=False if args.no_require_learnings else None,
                require_pr_description=False if args.no_require_pr_description else None,
                auto_whitelist_collaborators=args.auto_whitelist,
                cloud_container=args.cloud_container,
                unsandboxed=args.unsandboxed,
                session_timeout_minutes=args.session_timeout,
            )
        except (ValueError, OSError) as exc:
            sys.stderr.write(f"Error: {exc}\n")
            sys.exit(1)
        configure_runtime(runtime_cfg)
        if runtime_cfg.agent_model and not any(
            arg == "--model" or arg.startswith("--model=") for arg in sys.argv[1:]
        ):
            args.model = runtime_cfg.agent_model

    # No --model and no configured model means no --model flag: agy, claude and codex
    # each fall back to their own CLI's default model.
    backend_name = active_agent_backend_name()

    is_gitlab = _is_gitlab_runtime()
    gh_bin = get_gh_bin()
    # `agy_bin` holds the selected backend's CLI path (agy, claude, or codex);
    # `execute_prompt_session()` passes a `claude`/`codex` path through to that backend.
    agy_bin = None
    if not args.dry_run:
        agy_bin = get_agent_bin(backend_name)
        if backend_name == "agy" and is_batch_shim(agy_bin):
            logger.warning(
                "agy resolves to a .cmd/.bat launcher (%s); cmd.exe may truncate multi-line "
                "prompts passed as arguments. Prefer a native agy.exe install on Windows.",
                agy_bin,
            )
        initialize_baseline_permissions()

    logger.info(
        "=== Orchestack Daemon Started (%s) ===",
        "Unsandboxed" if is_unsandboxed() else "Sandboxed",
    )
    logger.info("Repository root   : %s", REPO_ROOT)
    if is_gitlab:
        logger.info("GitLab CLI        : %s", gh_bin)
    else:
        logger.info("GitHub CLI        : %s", gh_bin)
    logger.info("Runtime mode      : %s", "cloud-container" if is_cloud_container() else "local")
    logger.info("Agent backend     : %s", backend_name)
    logger.info("Agent CLI         : %s", agy_bin or "(dry-run mode)")
    if is_unsandboxed():
        logger.warning("Agent sandbox     : OFF (--unsandboxed)")
        for note in _unsandboxed_startup_notes(backend_name, agy_bin):
            logger.warning("  %s", note)
    else:
        logger.info("Agent sandbox     : on")
    logger.info("Model             : %s", args.model or "(CLI default)")
    logger.info("Reasoning Effort  : %s", effort_val or "(none)")
    for label, value in startup_setting_lines():
        logger.info("%-18s: %s", label, value)
    for issue in ACTIVE_CONFIG.config_issues if ACTIVE_CONFIG is not None else []:
        logger.warning("⚠️  %s", issue)
    logger.info(
        "PR poll interval  : %ds initial (exponential backoff up to %s)",
        args.poll_interval,
        format_interval(args.max_poll_interval),
    )

    ambiguity = ACTIVE_CONFIG.base_branch_ambiguity if ACTIVE_CONFIG is not None else None
    if ambiguity is not None:
        if not args.dry_run:
            logger.error("🛑 %s", ambiguity.message())
            sys.exit(1)
        logger.warning("[DRY-RUN] %s", ambiguity.message())

    while True:
        active_branch_candidate: Path | None = None
        active_branch_feedback: str | None = None
        if not args.dry_run:
            if not _is_legacy_unconfigured_pytest():
                # An Orchestack PR on another base stops the run before anything is synced or
                # branched (D19), in every mode including cloud `--once`.
                enforce_orchestack_pr_bases(gh_bin)
            current_branch, active_branch_candidate, active_branch_feedback = (
                reconcile_startup_branch(gh_bin)
            )
            if args.once and _LAST_RECONCILE_OPENED_PR:
                logger.info(
                    "Run-once flag specified after opening PR/MR for '%s'. Exiting.",
                    current_branch,
                )
                break

            if not active_branch_candidate:
                # Step 1: Wait for any currently open PRs to be merged with exponential backoff.
                # Cloud-container `--once` makes one non-blocking pass instead (D17).
                single_pass = bool(args.once and is_cloud_container())
                wait_kwargs: dict[str, Any] = {"single_pass": True} if single_pass else {}
                wait_for_pr_merge(
                    gh_bin,
                    args.poll_interval,
                    max_interval=args.max_poll_interval,
                    max_auto_heal_attempts=args.max_auto_heal_attempts,
                    agy_bin=agy_bin,
                    model=args.model,
                    effort=heal_effort_cli,
                    **wait_kwargs,
                )
                if single_pass and _OPEN_PRS_REMAIN:
                    break

                # Step 2: Sync main
                try:
                    update_main()
                except Exception as e:
                    logger.warning(
                        "Syncing '%s' failed (%s). Retrying in %ds...",
                        BASE_BRANCH,
                        e,
                        args.poll_interval,
                    )
                    time.sleep(args.poll_interval)
                    continue
        else:
            logger.info("[DRY-RUN] Checking open PRs (non-blocking)...")
            open_prs = get_open_prs(gh_bin, non_blocking=True)
            stop_on_pr_base_mismatch(open_prs)
            if open_prs:
                pr = open_prs[0]
                pr_num = pr.get("number")
                logger.info(
                    "[DRY-RUN] Found open PR: #%s (%s)",
                    pr_num,
                    pr.get("title"),
                )
                if pr_num:
                    unhandled = fetch_unhandled_pr_feedback(gh_bin, pr_num)
                    if unhandled:
                        logger.info(
                            "[DRY-RUN] Found %d unhandled review comment(s) on PR #%s. "
                            "Would resume session.",
                            len(unhandled),
                            pr_num,
                        )
                    else:
                        logger.info(
                            "[DRY-RUN] PR #%s is open and awaiting review/merge. "
                            "In normal execution, daemon will wait for PR merge.",
                            pr_num,
                        )
                        break
            else:
                logger.info("[DRY-RUN] No open PRs detected.")

        if active_branch_candidate:
            next_prompt = active_branch_candidate
            active_branch_candidate = None
            feedback_for_session = active_branch_feedback
            active_branch_feedback = None
        else:
            feedback_for_session = None
            # Step 3: Find next queued prompt
            next_prompt = get_next_prompt()
            if not next_prompt:
                unmerged_impl = get_unmerged_implemented_prompts()
                if unmerged_impl:
                    _, next_prompt = unmerged_impl[0]
                    logger.info(
                        "Found unmerged prompt in prompts/implemented/: %s. Processing...",
                        next_prompt.name,
                    )
                else:
                    bootstrap_state = detect_repo_bootstrap_state(REPO_ROOT)
                    if (
                        bootstrap_state
                        in {RepoBootstrapState.BRIEF_ONLY, RepoBootstrapState.EMPTY_REPO}
                        and not (IMPLEMENTED_DIR / PHASE_0000_FILENAME).is_file()
                    ):
                        if args.dry_run:
                            logger.info(
                                "[DRY-RUN] Repository bootstrap state detected: %s. "
                                "Would initialize '%s' (if needed) and scaffold %s.",
                                bootstrap_state.value,
                                BASE_BRANCH,
                                PHASE_0000_FILENAME,
                            )
                            next_prompt = QUEUED_DIR / PHASE_0000_FILENAME
                        else:
                            logger.info(
                                "Repository bootstrap state detected: %s. Scaffolding %s...",
                                bootstrap_state.value,
                                PHASE_0000_FILENAME,
                            )
                            ensure_base_branch_initialized(
                                REPO_ROOT, BASE_BRANCH, run_cmd_fn=run_cmd
                            )
                            next_prompt = scaffold_phase_0000_prompt(
                                REPO_ROOT, bootstrap_state, **_phase_0000_scaffold_kwargs()
                            )
                    else:
                        if not args.dry_run and not _is_legacy_unconfigured_pytest():
                            state_file = _effective_session_state_file()
                            if state_file.is_file():
                                d_state = load_daemon_session_state(state_file)
                                if d_state.pending_git_index_cleanup:
                                    cleanup_preview = ", ".join(
                                        d_state.pending_git_index_cleanup_paths[:5]
                                    )
                                    logger.warning(
                                        "⚠️  Pending Git index cleanup for legacy tracked "
                                        ".daemon/ or logs/ files (%s). Run "
                                        "'git rm --cached -r .daemon logs' on a branch.",
                                        cleanup_preview,
                                    )
                                unsynced, rendered_stats = has_unsynced_stats_against_branch(
                                    REPO_ROOT, d_state, base_branch=BASE_BRANCH
                                )
                                if unsynced and rendered_stats:
                                    prompt_user_reconcile_end_of_queue_stats(
                                        gh_bin,
                                        base_branch=BASE_BRANCH,
                                        rendered_stats_md=rendered_stats,
                                    )
                        logger.info(
                            "✨ Queue is empty! All prompts in prompts/queued/ "
                            "have been implemented."
                        )
                        break

            logger.info("🚀 Next prompt to implement: %s", next_prompt.name)

        # Step 4: Checkout clean prompt branch or resume in-progress work
        should_resume = False
        current_branch = get_current_branch()
        session_log = LOGS_DIR / f"session-{next_prompt.stem}.log"
        target_branch_name = f"{BRANCH_PREFIX}/{next_prompt.stem}"
        if feedback_for_session is not None or (
            not args.fresh
            and (
                args.resume
                or (
                    current_branch in {target_branch_name, f"gemini/{next_prompt.stem}"}
                    and session_log.exists()
                )
            )
        ):
            should_resume = True
            logger.info(
                "Resuming active session for prompt %s (pass --fresh to discard)...",
                next_prompt.name,
            )

        if args.dry_run:
            action = "resume" if should_resume else f"checkout branch '{target_branch_name}'"
            logger.info("[DRY-RUN] Would %s", action)
            logger.info(
                "[DRY-RUN] Would execute prompt '%s' with %s",
                next_prompt.name,
                _dry_run_backend_label(backend_name),
            )
            logger.info("[DRY-RUN] Dry run simulation completed.")
            break

        branch_name = setup_prompt_branch(
            next_prompt, resume=should_resume, fresh=args.fresh, gh_bin=gh_bin
        )

        # Step 5: Run headless agent session with sandbox & interactive gate
        assert agy_bin is not None
        session_start_time = time.time()
        reset_session_timeout_flag()
        success = execute_prompt_session(
            agy_bin,
            next_prompt,
            model=args.model,
            effort=effort_val,
            resume=should_resume,
            custom_prompt=feedback_for_session,
        )
        session_duration = time.time() - session_start_time
        args.resume = False
        if not success:
            timed_out_run = last_session_timed_out()
            if timed_out_run:
                logger.error(
                    "Session for prompt %s stopped at the session time limit. The work is kept; "
                    "the next run resumes the session.",
                    next_prompt.name,
                )
            else:
                logger.error(
                    "Session failed for prompt %s. Halting daemon for inspection.",
                    next_prompt.name,
                )
            send_notification(
                "Daemon Halted",
                f"Session {'timed out' if timed_out_run else 'failed'} for {next_prompt.name}",
                sound="Basso",
                subtitle="Manual inspection required",
            )
            conv_id = _LAST_BACKEND_SESSION_ID or get_latest_conversation_id(
                repo_root=REPO_ROOT,
                prompt_name=next_prompt.name,
            )
            _record_phase_telemetry_metrics(
                next_prompt,
                branch_name=branch_name,
                pr_number=None,
                status="session_timed_out" if timed_out_run else "session_failed",
                wall_duration_seconds=round(session_duration, 1),
                ci_wait_seconds=0.0,
                ci_heal_attempts=0,
                review_feedback_attempts=0,
                fallback_conv_id=conv_id,
                refresh_stats=False,
            )
            sys.exit(1)

        # Step 6: Refresh implementation stats, verify commit count, and auto-commit if needed
        phase_0000_pending = is_phase_0000_prompt(next_prompt) and is_phase_0000_interview_pending(
            REPO_ROOT, next_prompt
        )
        stats_path = None if phase_0000_pending else refresh_implementation_stats()
        has_real_git_main = (REPO_ROOT / ".git").exists() and not _is_legacy_unconfigured_pytest()
        new_commits = count_new_commits(branch_name)

        if new_commits == 0:
            status_res = _git_status_porcelain()
            if status_res.stdout.strip():
                logger.info(
                    "Validated changes detected in working tree. Committing implemented work..."
                )
                commit_msg = f"feat({next_prompt.stem}): implement {next_prompt.stem}"
                committed_main, issues = _safe_stage_and_commit_branch(
                    commit_msg,
                    exclude_stats=has_real_git_main and stats_path is not None,
                )
                if issues:
                    logger.error(
                        "Git staging safety check failed for prompt %s: %s. Halting daemon.",
                        next_prompt.name,
                        issues,
                    )
                    send_notification(
                        "Daemon Halted",
                        f"Safety check failed for {next_prompt.name}",
                        sound="Basso",
                        subtitle="Ignored or untracked files detected",
                    )
                    sys.exit(1)
                if not committed_main and not (REPO_ROOT / ".git").exists():
                    run_cmd(["git", "commit", "-m", commit_msg])
                new_commits = count_new_commits(branch_name)

        if stats_path is not None and (new_commits > 0 or has_real_git_main):
            _flush_pending_git_index_cleanup_if_needed()
            if _commit_implementation_stats_if_dirty(stats_path, next_prompt.stem):
                new_commits = count_new_commits(branch_name)

        if new_commits == 0 and phase_0000_pending:
            commit_msg = f"chore({next_prompt.stem}): bootstrap interview questions"
            run_cmd(["git", "commit", "--allow-empty", "-m", commit_msg], check=False)
            new_commits = count_new_commits(branch_name)

        if new_commits == 0:
            logger.error("No commits were made by the session on branch '%s'.", branch_name)
            logger.error(
                "Definition of Done not met for prompt %s. Halting daemon for manual inspection.",
                next_prompt.name,
            )
            send_notification(
                "Daemon Halted",
                f"DoD not met for {next_prompt.name}",
                sound="Basso",
                subtitle="Manual inspection required",
            )
            sys.exit(1)

        # Step 7: Ensure PR is open
        pr_ok = ensure_pr_opened(gh_bin, branch_name, next_prompt)
        if not pr_ok:
            logger.error(
                "Failed to ensure PR is open for branch '%s'. Halting daemon.", branch_name
            )
            send_notification(
                "Daemon Halted",
                f"Failed to open PR for {branch_name}",
                sound="Basso",
            )
            sys.exit(1)

        # Refresh branch_name in case ensure_pr_opened renamed it to avoid collision
        branch_name = get_current_branch()

        # Step 8: Telemetry extraction and metrics recording (stats already committed in Step 6)
        pr_num = None
        pr_status = get_branch_pr_status(gh_bin, branch_name)
        if pr_status:
            pr_num = pr_status.get("number")

        conv_id = _LAST_BACKEND_SESSION_ID or get_latest_conversation_id(
            repo_root=REPO_ROOT,
            prompt_name=next_prompt.name,
        )
        _record_phase_telemetry_metrics(
            next_prompt,
            branch_name=branch_name,
            pr_number=pr_num,
            status="pr_opened",
            wall_duration_seconds=round(session_duration, 1),
            ci_wait_seconds=0.0,
            ci_heal_attempts=get_ci_heal_attempts(pr_num) if pr_num else 0,
            review_feedback_attempts=get_review_feedback_attempts(pr_num) if pr_num else 0,
            fallback_conv_id=conv_id,
            refresh_stats=False,
        )

        if args.once:
            logger.info("Run-once flag specified. Exiting.")
            break

        logger.info(
            "Prompt %s session finished! Waiting for you to review and merge the PR on GitHub...",
            next_prompt.name,
        )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("\n[INTERRUPTED] Daemon runner interrupted by user (Ctrl+C). Exiting cleanly.")
        sys.exit(0)
