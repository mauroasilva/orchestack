# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Repository configuration and runtime path resolution for Orchestack."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

_MAKEFILE_NAMES = ("Makefile", "makefile", "GNUmakefile")
_CHECK_TARGET_RE = re.compile(r"^check\s*:", re.MULTILINE)


def _parse_bool_env(value: str, var_name: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    msg = f"Invalid boolean value for {var_name}: {value!r}"
    raise ValueError(msg)


def _parse_int_env(value: str, var_name: str) -> int:
    try:
        return int(value.strip().replace("_", ""))
    except ValueError as exc:
        msg = f"Invalid integer value for {var_name}: {value!r}"
        raise ValueError(msg) from exc


def _parse_path_list_env(value: str, base_dir: Path) -> list[Path]:
    items: list[Path] = []
    sep = "," if "," in value else os.pathsep
    for raw_part in value.split(sep):
        cleaned = raw_part.strip()
        if not cleaned:
            continue
        cand = Path(cleaned).expanduser()
        resolved = cand.resolve() if cand.is_absolute() else (base_dir / cand).resolve()
        if resolved not in items:
            items.append(resolved)
    return items


def detect_base_branch(repo_root: Path) -> str:
    """Auto-detect the repository's default base branch (`main`, `master`, etc.)."""
    try:
        res = subprocess.run(
            ["git", "symbolic-ref", "refs/remotes/origin/HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            ref = res.stdout.strip()
            prefix = "refs/remotes/origin/"
            if ref.startswith(prefix):
                branch = ref[len(prefix) :].strip()
                if branch:
                    return branch
    except (OSError, subprocess.SubprocessError):
        pass

    for candidate_ref, branch_name in (
        ("refs/remotes/origin/main", "main"),
        ("refs/remotes/origin/master", "master"),
        ("refs/heads/main", "main"),
        ("refs/heads/master", "master"),
    ):
        try:
            res = subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", candidate_ref],
                cwd=repo_root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=5,
            )
            if res.returncode == 0:
                return branch_name
        except (OSError, subprocess.SubprocessError):
            break

    return "main"


# Branches that `origin/HEAD` may name without Orchestack second-guessing it (`D19`).
CONVENTIONAL_BASE_BRANCHES: tuple[str, ...] = ("main", "master")


@dataclass(frozen=True)
class BaseBranchDetection:
    """Result of auto-detecting the base branch, with where the answer came from (`D19`)."""

    branch: str
    source: str
    origin_head: str | None = None
    conventional_remote_branches: tuple[str, ...] = ()

    @property
    def is_ambiguous(self) -> bool:
        """True when `origin/HEAD` names a feature branch while `origin/main|master` exists."""
        return bool(
            self.origin_head
            and self.origin_head not in CONVENTIONAL_BASE_BRANCHES
            and self.conventional_remote_branches
        )

    def ambiguity(self) -> BaseBranchAmbiguity | None:
        """The ambiguity to report, or None when the detection can be trusted."""
        if not self.is_ambiguous or not self.origin_head:
            return None
        return BaseBranchAmbiguity(
            origin_head=self.origin_head, candidates=self.conventional_remote_branches
        )


@dataclass(frozen=True)
class BaseBranchAmbiguity:
    """`origin/HEAD` names a non-conventional branch while `origin/main|master` also exists."""

    origin_head: str
    candidates: tuple[str, ...]

    def message(self) -> str:
        """Explain both candidates and how to choose one."""
        others = " and ".join(f"origin/{c}" for c in self.candidates)
        return (
            f"Refusing to guess the base branch: origin/HEAD points at "
            f"'{self.origin_head}', but {others} also exists. Set [repo] base_branch in "
            f".orchestack.toml or pass --base-branch (for example "
            f"--base-branch {self.candidates[0]}, or --base-branch {self.origin_head} if that "
            "feature branch really is the base)."
        )


def _git_ok(repo_root: Path, args: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def detect_base_branch_details(repo_root: Path) -> BaseBranchDetection:
    """Auto-detect the base branch like `detect_base_branch()`, recording its source.

    When `origin/HEAD` names a branch other than `main`/`master`, also record which of
    `origin/main` and `origin/master` exist, so callers can refuse to guess (`D19`).
    """
    res = _git_ok(repo_root, ["symbolic-ref", "refs/remotes/origin/HEAD"])
    if res is not None and res.returncode == 0 and res.stdout.strip():
        ref = res.stdout.strip()
        prefix = "refs/remotes/origin/"
        if ref.startswith(prefix) and ref[len(prefix) :].strip():
            head = ref[len(prefix) :].strip()
            conventional: list[str] = []
            if head not in CONVENTIONAL_BASE_BRANCHES:
                for name in CONVENTIONAL_BASE_BRANCHES:
                    probe = _git_ok(
                        repo_root,
                        ["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{name}"],
                    )
                    if probe is not None and probe.returncode == 0:
                        conventional.append(name)
            return BaseBranchDetection(
                branch=head,
                source="origin/HEAD",
                origin_head=head,
                conventional_remote_branches=tuple(conventional),
            )

    for candidate_ref, branch_name in (
        ("refs/remotes/origin/main", "main"),
        ("refs/remotes/origin/master", "master"),
        ("refs/heads/main", "main"),
        ("refs/heads/master", "master"),
    ):
        probe = _git_ok(repo_root, ["rev-parse", "--verify", "--quiet", candidate_ref])
        if probe is None:
            break
        if probe.returncode == 0:
            short = candidate_ref.removeprefix("refs/remotes/").removeprefix("refs/heads/")
            return BaseBranchDetection(branch=branch_name, source=f"fallback ({short} exists)")

    return BaseBranchDetection(branch="main", source="fallback (default)")


def detect_check_cmd(repo_root: Path) -> str:
    """Auto-detect the verification command for the target repository.

    A Makefile `check` target is only used when `make` is installed (often not the case on
    Windows); otherwise detection falls through to the project-type defaults below.
    """
    has_make = shutil.which("make") is not None
    for name in _MAKEFILE_NAMES if has_make else ():
        makefile = repo_root / name
        if makefile.is_file():
            try:
                content = makefile.read_text(encoding="utf-8", errors="replace")
                if _CHECK_TARGET_RE.search(content):
                    return "make check"
            except OSError:
                pass

    if (repo_root / "pyproject.toml").is_file():
        return "pytest"
    if (repo_root / "package.json").is_file():
        return "npm test"
    if (repo_root / "Cargo.toml").is_file():
        return "cargo test"
    if (repo_root / "go.mod").is_file():
        return "go test ./..."
    return "true"


DEFAULT_SESSION_TIMEOUT_MINUTES = 120

# Tables whose scalar keys `load_repo_config()` reads (`D19`). Keys are flattened across these
# tables, so `[repo] base_branch` and a top-level `base_branch` are the same setting.
KNOWN_TOML_TABLES: tuple[str, ...] = ("orchestack", "repo", "dod", "agent", "forge")

# Every key `load_repo_config()` reads, mapped to its documented location (`D19`).
READABLE_TOML_KEYS: dict[str, str] = {
    "base_branch": "[repo] base_branch",
    "branch_prefix": "[repo] branch_prefix",
    "queued_dir": "[repo] queued_dir",
    "implemented_dir": "[repo] implemented_dir",
    "learnings_dir": "[repo] learnings_dir",
    "pr_description_path": "[repo] pr_description_path",
    "daemon_dir": "[repo] daemon_dir",
    "companion_repos": "[repo] companion_repos",
    "auto_merge_base_branch": "[repo] auto_merge_base_branch",
    "check_cmd": "[dod] check_cmd",
    "require_learnings": "[dod] require_learnings",
    "require_pr_description": "[dod] require_pr_description",
    "provider": "[forge] provider",
    "forge": "[forge] provider",
    "forge_type": "[forge] provider",
    "forge_provider": "[forge] provider",
    "host": "[forge] host",
    "forge_host": "[forge] host",
    "project": "[forge] project",
    "forge_project": "[forge] project",
    "auto_whitelist_collaborators": "[forge] auto_whitelist_collaborators",
    "trusted_authors": "[forge] trusted_authors",
    "backend": "[agent] backend",
    "agent": "[agent] backend",
    "agent_type": "[agent] backend",
    "agent_backend": "[agent] backend",
    "model": "[agent] model",
    "agent_model": "[agent] model",
    "session_timeout_minutes": "[agent] session_timeout_minutes",
    "heal_effort": "[agent] heal_effort",
    "kv_cache_ttl_seconds": "[agent] kv_cache_ttl_seconds",
    "prompt_cache_ttl_seconds": "[agent] prompt_cache_ttl_seconds",
    "max_conversation_steps": "[agent] max_conversation_steps",
    "max_resume_context_tokens": "[agent] max_resume_context_tokens",
    "max_conversation_context_tokens": "[agent] max_conversation_context_tokens",
    "cold_reprefill_context_tokens": "[agent] cold_reprefill_context_tokens",
    "cloud_container": "[orchestack] cloud_container",
    "unsandboxed": "[orchestack] unsandboxed",
}

# Unread key names whose intended setting is obvious, mapped to the readable key (`D19`).
_UNREAD_KEY_HINTS: dict[str, str] = {
    "prompts_queued": "queued_dir",
    "queued": "queued_dir",
    "queue_dir": "queued_dir",
    "prompts_queued_dir": "queued_dir",
    "prompts_implemented": "implemented_dir",
    "implemented": "implemented_dir",
    "prompts_implemented_dir": "implemented_dir",
    "learnings": "learnings_dir",
    "learnings_path": "learnings_dir",
    "pr_description": "pr_description_path",
    "pr_description_file": "pr_description_path",
    "daemon": "daemon_dir",
    "state_dir": "daemon_dir",
    "check": "check_cmd",
    "check_command": "check_cmd",
    "verify_cmd": "check_cmd",
    "test_cmd": "check_cmd",
    "default_branch": "base_branch",
    "main_branch": "base_branch",
    "base": "base_branch",
    "prefix": "branch_prefix",
    "session_timeout": "session_timeout_minutes",
    "timeout_minutes": "session_timeout_minutes",
    "timeout_seconds": "session_timeout_minutes",
}

_PATH_KEYS: tuple[str, ...] = (
    "queued_dir",
    "implemented_dir",
    "learnings_dir",
    "pr_description_path",
    "daemon_dir",
)


@dataclass(frozen=True)
class ConfigIssue:
    """An `.orchestack.toml` table or key that Orchestack does not read (`D19`)."""

    file: Path
    table: str | None
    key: str | None
    message: str

    def __str__(self) -> str:
        return f"{self.file}: {self.message}"


def _qualified(table: str | None, key: str | None) -> str:
    if table is None:
        return f"top-level {key}"
    return f"[{table}] {key}" if key is not None else f"[{table}]"


def _suggest_location(key: str) -> str | None:
    target = key if key in READABLE_TOML_KEYS else _UNREAD_KEY_HINTS.get(key)
    if target is None:
        return None
    location = READABLE_TOML_KEYS[target]
    if key == "timeout_seconds":
        return f"{location} (in minutes)"
    return location


def _unread_issue(file: Path, table: str | None, key: str, *, in_known_table: bool) -> ConfigIssue:
    where = _qualified(table, key)
    suggestion = None if in_known_table and key in READABLE_TOML_KEYS else _suggest_location(key)
    if suggestion is not None:
        message = f"{where} is not read; move it to {suggestion}"
    else:
        message = f"{where} is not read; Orchestack has no such setting"
    return ConfigIssue(file=file, table=table, key=key, message=message)


def validate_toml_config(raw: Mapping[str, Any], config_file: Path) -> list[ConfigIssue]:
    """Report every top-level table, and every key in a known table, that is not read (`D19`)."""
    issues: list[ConfigIssue] = []
    for key, value in raw.items():
        if not isinstance(value, dict):
            if key not in READABLE_TOML_KEYS:
                issues.append(_unread_issue(config_file, None, key, in_known_table=False))
            continue
        if key in KNOWN_TOML_TABLES:
            for sub_key, sub_value in value.items():
                if isinstance(sub_value, dict):
                    issues.append(
                        ConfigIssue(
                            file=config_file,
                            table=key,
                            key=sub_key,
                            message=f"[{key}.{sub_key}] table is not read",
                        )
                    )
                elif sub_key not in READABLE_TOML_KEYS:
                    issues.append(_unread_issue(config_file, key, sub_key, in_known_table=True))
            continue
        flat_items = [(k, v) for k, v in value.items()]
        if not flat_items:
            issues.append(
                ConfigIssue(
                    file=config_file, table=key, key=None, message=f"[{key}] table is not read"
                )
            )
        for sub_key, sub_value in flat_items:
            if isinstance(sub_value, dict):
                issues.append(
                    ConfigIssue(
                        file=config_file,
                        table=key,
                        key=sub_key,
                        message=f"[{key}.{sub_key}] table is not read",
                    )
                )
            else:
                issues.append(_unread_issue(config_file, key, sub_key, in_known_table=False))
    return issues


def validate_config_file(config_file: Path) -> list[ConfigIssue]:
    """Parse `config_file` and return its unread tables and keys (empty when absent)."""
    if not config_file.is_file():
        return []
    with config_file.open("rb") as f:
        raw = tomllib.load(f)
    return validate_toml_config(raw, config_file)


def _toml_str(value: str) -> str:
    """Quote `value` as a TOML basic string."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_orchestack_toml(
    *,
    base_branch: str,
    branch_prefix: str = "orchestack",
    check_cmd: str = "make check",
    forge: str = "auto",
    agent: str = "agy",
    paths: RepoPaths | None = None,
    session_timeout_minutes: int = DEFAULT_SESSION_TIMEOUT_MINUTES,
) -> str:
    """Render the `.orchestack.toml` schema `orchestack init` writes (`D19`).

    Every table and key here is read by `load_repo_config()`; anything else in the file is
    reported as unread. The Phase 0000 prompt shows this same text to the agent.
    """
    p = paths or RepoPaths()
    return (
        "# Orchestack repository configuration\n"
        "[repo]\n"
        f"base_branch = {_toml_str(base_branch)}\n"
        f"branch_prefix = {_toml_str(branch_prefix)}\n"
        f"queued_dir = {_toml_str(p.queued_dir)}\n"
        f"implemented_dir = {_toml_str(p.implemented_dir)}\n"
        f"learnings_dir = {_toml_str(p.learnings_dir)}\n"
        f"pr_description_path = {_toml_str(p.pr_description_path)}\n"
        f"daemon_dir = {_toml_str(p.daemon_dir)}\n"
        "\n"
        "[dod]\n"
        f"check_cmd = {_toml_str(check_cmd)}\n"
        "require_learnings = true\n"
        "require_pr_description = true\n"
        "\n"
        "[forge]\n"
        f"provider = {_toml_str(forge)}\n"
        "\n"
        "[agent]\n"
        f"backend = {_toml_str(agent)}\n"
        f"session_timeout_minutes = {int(session_timeout_minutes)}\n"
    )


def _flatten_toml_config_with_locations(
    raw: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Flatten readable keys and remember where each final value was written."""
    merged: dict[str, Any] = {}
    locations: dict[str, str] = {}

    for key, value in raw.items():
        if not isinstance(value, dict):
            merged[key] = value
            locations[key] = key

    for section_name in KNOWN_TOML_TABLES:
        section = raw.get(section_name)
        if isinstance(section, dict):
            for key, value in section.items():
                if not isinstance(value, dict):
                    merged[key] = value
                    locations[key] = f"[{section_name}] {key}"

    def _alias(src: str, dst: str) -> None:
        if src in merged and dst not in merged and isinstance(merged[src], str):
            merged[dst] = merged.pop(src)
            locations[dst] = locations.pop(src, src)

    # Normalize aliases
    _alias("forge", "forge_type")
    _alias("provider", "forge_type")
    _alias("forge_provider", "forge_type")
    _alias("host", "forge_host")
    _alias("project", "forge_project")
    _alias("agent", "agent_type")
    _alias("backend", "agent_type")
    _alias("agent_backend", "agent_type")
    _alias("model", "agent_model")

    return merged, locations


def _flatten_toml_config(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Extract normalized config keys from top-level and optional section tables."""
    return _flatten_toml_config_with_locations(raw)[0]


@dataclass(frozen=True)
class RepoPaths:
    """Repository-relative locations of the prompt queue, learnings and daemon state (`D19`)."""

    queued_dir: str = "prompts/queued"
    implemented_dir: str = "prompts/implemented"
    learnings_dir: str = "docs/learnings"
    pr_description_path: str = "docs/PR_DESCRIPTION.md"
    daemon_dir: str = ".daemon"


def normalize_repo_relative_path(repo_root: Path, raw: Any, *, key: str, source: str) -> str:
    """Return `raw` as a normalized POSIX path inside `repo_root`, or raise `ValueError`.

    Absolute paths, drive-qualified paths and paths that leave the repository (through `..`
    or a symlink) are rejected, naming `key` and the `source` of the value.
    """
    if not isinstance(raw, str) or not raw.strip():
        msg = f"Invalid {key} from {source}: {raw!r} (expected a path inside the repository)"
        raise ValueError(msg)
    text = raw.strip()
    if PurePosixPath(text).is_absolute() or PureWindowsPath(text).is_absolute():
        msg = (
            f"Invalid {key} from {source}: {raw!r} is absolute; "
            "use a path relative to the repository root"
        )
        raise ValueError(msg)
    if PureWindowsPath(text).drive:
        msg = (
            f"Invalid {key} from {source}: {raw!r} names a drive; "
            "use a path relative to the repository root"
        )
        raise ValueError(msg)
    parts: list[str] = []
    for part in text.replace("\\", "/").split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                msg = f"Invalid {key} from {source}: {raw!r} points outside the repository"
                raise ValueError(msg)
            parts.pop()
            continue
        parts.append(part)
    if not parts:
        msg = f"Invalid {key} from {source}: {raw!r} is the repository root itself"
        raise ValueError(msg)
    normalized = "/".join(parts)
    root = Path(repo_root).resolve()
    try:
        (root / normalized).resolve().relative_to(root)
    except ValueError as exc:
        msg = f"Invalid {key} from {source}: {raw!r} resolves outside the repository"
        raise ValueError(msg) from exc
    return normalized


def parse_session_timeout_minutes(raw: Any, *, source: str) -> int:
    """Parse a session timeout in whole minutes (`0` = no limit), naming `source` on error."""
    value: int | None = None
    if isinstance(raw, bool):
        value = None
    elif isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and re.fullmatch(r"\s*[+-]?\d+\s*", raw):
        value = int(raw.strip())
    if value is None or value < 0:
        msg = (
            f"Invalid session timeout from {source}: {raw!r} "
            "(expected a whole number of minutes, 0 or more; 0 means no limit)"
        )
        raise ValueError(msg)
    return value


def load_repo_paths(repo_root: Path) -> RepoPaths:
    """Read only the `[repo]` path keys of `repo_root/.orchestack.toml`.

    For callers that know only the repository root (bootstrap, telemetry). An unreadable file
    or an invalid value yields the defaults: `load_repo_config()` reports those errors.
    """
    config_file = Path(repo_root) / ".orchestack.toml"
    if not config_file.is_file():
        return RepoPaths()
    try:
        with config_file.open("rb") as f:
            flat = _flatten_toml_config(tomllib.load(f))
        values = {
            key: normalize_repo_relative_path(
                Path(repo_root), flat[key], key=key, source=str(config_file)
            )
            for key in _PATH_KEYS
            if key in flat
        }
        return RepoPaths(**values)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return RepoPaths()


@dataclass
class RepoConfig:
    """Configuration for a target repository managed by Orchestack."""

    repo_root: Path
    base_branch: str = "main"
    branch_prefix: str = "orchestack"
    check_cmd: str = "make check"
    forge_type: str = "auto"  # "auto" | "github" | "gitlab" | "local"
    agent_type: str = "gemini"  # "gemini" | "agy" | "claude" | "codex" | "shell"
    require_learnings: bool = True
    require_pr_description: bool = True
    auto_whitelist_collaborators: bool = True
    trusted_authors: list[str] = field(default_factory=list)
    forge_provider: str = ""
    forge_host: str = ""
    forge_project: str = ""
    agent_backend: str = ""
    agent_model: str = ""
    kv_cache_ttl_seconds: int = 300
    prompt_cache_ttl_seconds: int = 300
    max_conversation_steps: int = 160
    max_resume_context_tokens: int = 350_000
    max_conversation_context_tokens: int = 350_000
    cold_reprefill_context_tokens: int = 120_000
    companion_repos: list[Path] = field(default_factory=list)
    heal_effort: str = "medium"
    auto_merge_base_branch: bool = False
    # Cloud-container mode (D17): GitHub via `gh api` REST only, per-PR state on GitHub,
    # proxy-aware connectivity checks, and a non-blocking `--once`.
    cloud_container: bool = False
    # Unsandboxed agents (D18): run the agent CLI with its permission/sandbox bypass flag
    # (`claude --dangerously-skip-permissions`, `codex --dangerously-bypass-approvals-and-sandbox`,
    # `agy` without `--sandbox`). Opt-in only; meant for hosts that are already isolated.
    unsandboxed: bool = False
    # Repository-relative paths from `[repo]` (`D19`); `queued_dir` etc. resolve against them.
    paths: RepoPaths = field(default_factory=RepoPaths)
    # Agent turn limit in minutes (`D22`); 0 means no limit.
    session_timeout_minutes: int = DEFAULT_SESSION_TIMEOUT_MINUTES
    # Where each reported setting came from: "CLI flag (--base-branch)", "origin/HEAD", ...
    setting_sources: dict[str, str] = field(default_factory=dict)
    # Unread `.orchestack.toml` tables and keys (`D19`).
    config_issues: list[ConfigIssue] = field(default_factory=list)
    # Set when the base branch was auto-detected and `origin/HEAD` is not main/master while
    # `origin/main` or `origin/master` exists (`D19`).
    base_branch_ambiguity: BaseBranchAmbiguity | None = None

    def __post_init__(self) -> None:
        self.repo_root = Path(self.repo_root).resolve()
        self.paths = RepoPaths(
            **{
                key: normalize_repo_relative_path(
                    self.repo_root, getattr(self.paths, key), key=key, source="RepoConfig"
                )
                for key in _PATH_KEYS
            }
        )
        self.session_timeout_minutes = parse_session_timeout_minutes(
            self.session_timeout_minutes, source="RepoConfig.session_timeout_minutes"
        )
        if self.forge_provider and self.forge_type == "auto":
            self.forge_type = self.forge_provider
        elif not self.forge_provider:
            self.forge_provider = self.forge_type
        if self.agent_backend and self.agent_type == "gemini":
            self.agent_type = self.agent_backend
        elif not self.agent_backend:
            self.agent_backend = self.agent_type
        if self.kv_cache_ttl_seconds != 300 and self.prompt_cache_ttl_seconds == 300:
            self.prompt_cache_ttl_seconds = self.kv_cache_ttl_seconds
        elif self.prompt_cache_ttl_seconds != 300 and self.kv_cache_ttl_seconds == 300:
            self.kv_cache_ttl_seconds = self.prompt_cache_ttl_seconds
        if (
            self.max_resume_context_tokens != 350_000
            and self.max_conversation_context_tokens == 350_000
        ):
            self.max_conversation_context_tokens = self.max_resume_context_tokens
        elif (
            self.max_conversation_context_tokens != 350_000
            and self.max_resume_context_tokens == 350_000
        ):
            self.max_resume_context_tokens = self.max_conversation_context_tokens
        self.companion_repos = [
            (
                Path(p).expanduser().resolve()
                if Path(p).is_absolute()
                else (self.repo_root / p).resolve()
            )
            for p in self.companion_repos
        ]

    @property
    def session_timeout_seconds(self) -> int | None:
        """The agent turn limit in seconds, or None when `session_timeout_minutes` is 0."""
        return self.session_timeout_minutes * 60 if self.session_timeout_minutes > 0 else None

    def source_of(self, setting: str) -> str:
        """Where `setting` came from (`D19`); `default` when nothing set it."""
        return self.setting_sources.get(setting, "default")

    @property
    def queued_dir(self) -> Path:
        return self.repo_root / self.paths.queued_dir

    @property
    def implemented_dir(self) -> Path:
        return self.repo_root / self.paths.implemented_dir

    @property
    def learnings_dir(self) -> Path:
        return self.repo_root / self.paths.learnings_dir

    @property
    def pr_description_path(self) -> Path:
        return self.repo_root / self.paths.pr_description_path

    @property
    def mr_description_path(self) -> Path:
        return self.repo_root / "docs" / "MR_DESCRIPTION.md"

    @property
    def brief_path(self) -> Path:
        return self.repo_root / "docs" / "BRIEF.md"

    @property
    def implementation_stats_path(self) -> Path:
        return self.repo_root / "docs" / "IMPLEMENTATION_STATS.md"

    @property
    def daemon_dir(self) -> Path:
        return self.repo_root / self.paths.daemon_dir

    @property
    def phase_0000_questions_file(self) -> Path:
        return self.daemon_dir / "phase0000_questions.md"

    @property
    def logs_dir(self) -> Path:
        return self.repo_root / "logs"

    @property
    def lock_file(self) -> Path:
        return self.daemon_dir / "daemon.lock"

    @property
    def review_state_file(self) -> Path:
        return self.daemon_dir / "review_state.json"

    @property
    def session_state_file(self) -> Path:
        return self.daemon_dir / "session_state.json"

    @property
    def agy_cli_log_file(self) -> Path:
        return self.daemon_dir / "agy-cli.log"

    @property
    def agy_settings_file(self) -> Path:
        return self.daemon_dir / "agy-settings.json"

    @property
    def pr_reviews_file(self) -> Path:
        return self.logs_dir / "pr_reviews.json"

    @property
    def daemon_metrics_file(self) -> Path:
        return self.logs_dir / "daemon_metrics.jsonl"


def load_repo_config(
    repo_root: Path | str | None = None,
    *,
    base_branch: str | None = None,
    branch_prefix: str | None = None,
    check_cmd: str | None = None,
    forge_type: str | None = None,
    forge_provider: str | None = None,
    forge_host: str | None = None,
    forge_project: str | None = None,
    agent_type: str | None = None,
    agent_backend: str | None = None,
    agent_model: str | None = None,
    require_learnings: bool | None = None,
    require_pr_description: bool | None = None,
    auto_whitelist_collaborators: bool | None = None,
    trusted_authors: list[str] | None = None,
    kv_cache_ttl_seconds: int | None = None,
    prompt_cache_ttl_seconds: int | None = None,
    max_conversation_steps: int | None = None,
    max_resume_context_tokens: int | None = None,
    max_conversation_context_tokens: int | None = None,
    cold_reprefill_context_tokens: int | None = None,
    companion_repos: list[Path | str] | None = None,
    heal_effort: str | None = None,
    auto_merge_base_branch: bool | None = None,
    cloud_container: bool | None = None,
    unsandboxed: bool | None = None,
    session_timeout_minutes: int | str | None = None,
    env: Mapping[str, str] | None = None,
) -> RepoConfig:
    """Load `RepoConfig` with precedence: CLI > `ORCHESTACK_*` env > `.orchestack.toml`.

    Records where `base_branch`, `branch_prefix`, `check_cmd` and `session_timeout_minutes`
    came from (`RepoConfig.setting_sources`), the unread tables and keys of
    `.orchestack.toml` (`RepoConfig.config_issues`), and an ambiguous auto-detected base
    branch (`RepoConfig.base_branch_ambiguity`) (`D19`, `D22`).
    """
    environ = os.environ if env is None else env

    # 1. Resolve repo_root (CLI > env > cwd)
    resolved_root_raw: Path | str
    if repo_root is not None:
        resolved_root_raw = repo_root
    elif environ.get("ORCHESTACK_REPO"):
        resolved_root_raw = environ["ORCHESTACK_REPO"]
    elif environ.get("ORCHESTACK_REPO_ROOT"):
        resolved_root_raw = environ["ORCHESTACK_REPO_ROOT"]
    else:
        resolved_root_raw = Path.cwd()
    resolved_root = Path(resolved_root_raw).expanduser().resolve()

    # 2. Load .orchestack.toml if present
    toml_data: dict[str, Any] = {}
    toml_locations: dict[str, str] = {}
    config_issues: list[ConfigIssue] = []
    config_file = resolved_root / ".orchestack.toml"
    if config_file.is_file():
        with config_file.open("rb") as f:
            raw_toml = tomllib.load(f)
        toml_data, toml_locations = _flatten_toml_config_with_locations(raw_toml)
        config_issues = validate_toml_config(raw_toml, config_file)

    def _toml_source(key: str) -> str:
        return f".orchestack.toml ({toml_locations.get(key, key)})"

    sources: dict[str, str] = {}
    ambiguity: BaseBranchAmbiguity | None = None

    # 3. Resolve each setting: CLI > env > TOML > auto-detected / default
    if base_branch is not None:
        final_base_branch = base_branch
        sources["base_branch"] = "CLI flag (--base-branch)"
    elif environ.get("ORCHESTACK_BASE_BRANCH"):
        final_base_branch = environ["ORCHESTACK_BASE_BRANCH"]
        sources["base_branch"] = "env ORCHESTACK_BASE_BRANCH"
    elif "base_branch" in toml_data and str(toml_data["base_branch"]):
        final_base_branch = str(toml_data["base_branch"])
        sources["base_branch"] = _toml_source("base_branch")
    else:
        detection = detect_base_branch_details(resolved_root)
        final_base_branch = detection.branch
        sources["base_branch"] = detection.source
        if detection.is_ambiguous and detection.origin_head:
            ambiguity = BaseBranchAmbiguity(
                origin_head=detection.origin_head,
                candidates=detection.conventional_remote_branches,
            )

    if branch_prefix is not None:
        final_branch_prefix = branch_prefix
        sources["branch_prefix"] = "CLI flag (--branch-prefix)"
    elif environ.get("ORCHESTACK_BRANCH_PREFIX"):
        final_branch_prefix = environ["ORCHESTACK_BRANCH_PREFIX"]
        sources["branch_prefix"] = "env ORCHESTACK_BRANCH_PREFIX"
    elif "branch_prefix" in toml_data and str(toml_data["branch_prefix"]):
        final_branch_prefix = str(toml_data["branch_prefix"])
        sources["branch_prefix"] = _toml_source("branch_prefix")
    else:
        final_branch_prefix = "orchestack"
        sources["branch_prefix"] = "default"

    if check_cmd is not None:
        final_check_cmd = check_cmd
        sources["check_cmd"] = "CLI flag (--check-cmd)"
    elif environ.get("ORCHESTACK_CHECK_CMD"):
        final_check_cmd = environ["ORCHESTACK_CHECK_CMD"]
        sources["check_cmd"] = "env ORCHESTACK_CHECK_CMD"
    elif "check_cmd" in toml_data and str(toml_data["check_cmd"]):
        final_check_cmd = str(toml_data["check_cmd"])
        sources["check_cmd"] = _toml_source("check_cmd")
    else:
        final_check_cmd = detect_check_cmd(resolved_root)
        sources["check_cmd"] = "auto-detected"

    if session_timeout_minutes is not None:
        final_session_timeout = parse_session_timeout_minutes(
            session_timeout_minutes, source="CLI flag --session-timeout"
        )
        sources["session_timeout_minutes"] = "CLI flag (--session-timeout)"
    elif "ORCHESTACK_SESSION_TIMEOUT" in environ:
        final_session_timeout = parse_session_timeout_minutes(
            environ["ORCHESTACK_SESSION_TIMEOUT"], source="env ORCHESTACK_SESSION_TIMEOUT"
        )
        sources["session_timeout_minutes"] = "env ORCHESTACK_SESSION_TIMEOUT"
    elif "session_timeout_minutes" in toml_data:
        final_session_timeout = parse_session_timeout_minutes(
            toml_data["session_timeout_minutes"],
            source=f"{config_file} {toml_locations.get('session_timeout_minutes')}",
        )
        sources["session_timeout_minutes"] = _toml_source("session_timeout_minutes")
    else:
        final_session_timeout = DEFAULT_SESSION_TIMEOUT_MINUTES
        sources["session_timeout_minutes"] = "default"

    final_paths = RepoPaths(
        **{
            key: normalize_repo_relative_path(
                resolved_root,
                toml_data[key],
                key=key,
                source=f"{config_file} {toml_locations.get(key, key)}",
            )
            for key in _PATH_KEYS
            if key in toml_data
        }
    )

    explicit_forge = forge_type if forge_type is not None else forge_provider
    final_forge_type = (
        explicit_forge
        if explicit_forge is not None
        else environ.get("ORCHESTACK_FORGE")
        or environ.get("ORCHESTACK_FORGE_TYPE")
        or environ.get("ORCHESTACK_FORGE_PROVIDER")
        or (str(toml_data["forge_type"]) if "forge_type" in toml_data else None)
        or "auto"
    )

    final_forge_host = (
        forge_host
        if forge_host is not None
        else environ.get("ORCHESTACK_FORGE_HOST")
        or (str(toml_data["forge_host"]) if "forge_host" in toml_data else None)
        or ""
    )

    final_forge_project = (
        forge_project
        if forge_project is not None
        else environ.get("ORCHESTACK_FORGE_PROJECT")
        or (str(toml_data["forge_project"]) if "forge_project" in toml_data else None)
        or ""
    )

    explicit_agent = agent_type if agent_type is not None else agent_backend
    final_agent_type = (
        explicit_agent
        if explicit_agent is not None
        else environ.get("ORCHESTACK_AGENT")
        or environ.get("ORCHESTACK_AGENT_TYPE")
        or environ.get("ORCHESTACK_AGENT_BACKEND")
        or (str(toml_data["agent_type"]) if "agent_type" in toml_data else None)
        or "gemini"
    )

    final_agent_model = (
        agent_model
        if agent_model is not None
        else environ.get("ORCHESTACK_MODEL")
        or environ.get("ORCHESTACK_AGENT_MODEL")
        or (str(toml_data["agent_model"]) if "agent_model" in toml_data else None)
        or ""
    )

    if require_learnings is not None:
        final_require_learnings = require_learnings
    elif "ORCHESTACK_REQUIRE_LEARNINGS" in environ:
        final_require_learnings = _parse_bool_env(
            environ["ORCHESTACK_REQUIRE_LEARNINGS"],
            "ORCHESTACK_REQUIRE_LEARNINGS",
        )
    elif "require_learnings" in toml_data:
        final_require_learnings = bool(toml_data["require_learnings"])
    else:
        final_require_learnings = True

    if require_pr_description is not None:
        final_require_pr_description = require_pr_description
    elif "ORCHESTACK_REQUIRE_PR_DESCRIPTION" in environ:
        final_require_pr_description = _parse_bool_env(
            environ["ORCHESTACK_REQUIRE_PR_DESCRIPTION"],
            "ORCHESTACK_REQUIRE_PR_DESCRIPTION",
        )
    elif "require_pr_description" in toml_data:
        final_require_pr_description = bool(toml_data["require_pr_description"])
    else:
        final_require_pr_description = True

    if auto_whitelist_collaborators is not None:
        final_auto_whitelist = auto_whitelist_collaborators
    elif "ORCHESTACK_AUTO_WHITELIST_COLLABORATORS" in environ:
        final_auto_whitelist = _parse_bool_env(
            environ["ORCHESTACK_AUTO_WHITELIST_COLLABORATORS"],
            "ORCHESTACK_AUTO_WHITELIST_COLLABORATORS",
        )
    elif "auto_whitelist_collaborators" in toml_data:
        final_auto_whitelist = bool(toml_data["auto_whitelist_collaborators"])
    else:
        final_auto_whitelist = True

    if trusted_authors is not None:
        final_trusted_authors = list(trusted_authors)
    elif "ORCHESTACK_TRUSTED_AUTHORS" in environ:
        raw_authors = environ["ORCHESTACK_TRUSTED_AUTHORS"]
        final_trusted_authors = [a.strip() for a in raw_authors.split(",") if a.strip()]
    elif "trusted_authors" in toml_data and isinstance(toml_data["trusted_authors"], list):
        final_trusted_authors = [str(a) for a in toml_data["trusted_authors"]]
    else:
        final_trusted_authors = []

    if kv_cache_ttl_seconds is not None:
        final_cache_ttl = kv_cache_ttl_seconds
    elif prompt_cache_ttl_seconds is not None:
        final_cache_ttl = prompt_cache_ttl_seconds
    elif "ORCHESTACK_KV_CACHE_TTL_SECONDS" in environ:
        final_cache_ttl = _parse_int_env(
            environ["ORCHESTACK_KV_CACHE_TTL_SECONDS"],
            "ORCHESTACK_KV_CACHE_TTL_SECONDS",
        )
    elif "ORCHESTACK_PROMPT_CACHE_TTL_SECONDS" in environ:
        final_cache_ttl = _parse_int_env(
            environ["ORCHESTACK_PROMPT_CACHE_TTL_SECONDS"],
            "ORCHESTACK_PROMPT_CACHE_TTL_SECONDS",
        )
    elif "kv_cache_ttl_seconds" in toml_data:
        final_cache_ttl = int(toml_data["kv_cache_ttl_seconds"])
    elif "prompt_cache_ttl_seconds" in toml_data:
        final_cache_ttl = int(toml_data["prompt_cache_ttl_seconds"])
    else:
        final_cache_ttl = 300

    if max_conversation_steps is not None:
        final_max_steps = max_conversation_steps
    elif "ORCHESTACK_MAX_CONVERSATION_STEPS" in environ:
        final_max_steps = _parse_int_env(
            environ["ORCHESTACK_MAX_CONVERSATION_STEPS"],
            "ORCHESTACK_MAX_CONVERSATION_STEPS",
        )
    elif "max_conversation_steps" in toml_data:
        final_max_steps = int(toml_data["max_conversation_steps"])
    else:
        final_max_steps = 160

    if max_resume_context_tokens is not None:
        final_max_ctx_tokens = max_resume_context_tokens
    elif max_conversation_context_tokens is not None:
        final_max_ctx_tokens = max_conversation_context_tokens
    elif "ORCHESTACK_MAX_RESUME_CONTEXT_TOKENS" in environ:
        final_max_ctx_tokens = _parse_int_env(
            environ["ORCHESTACK_MAX_RESUME_CONTEXT_TOKENS"],
            "ORCHESTACK_MAX_RESUME_CONTEXT_TOKENS",
        )
    elif "ORCHESTACK_MAX_CONVERSATION_CONTEXT_TOKENS" in environ:
        final_max_ctx_tokens = _parse_int_env(
            environ["ORCHESTACK_MAX_CONVERSATION_CONTEXT_TOKENS"],
            "ORCHESTACK_MAX_CONVERSATION_CONTEXT_TOKENS",
        )
    elif "max_resume_context_tokens" in toml_data:
        final_max_ctx_tokens = int(toml_data["max_resume_context_tokens"])
    elif "max_conversation_context_tokens" in toml_data:
        final_max_ctx_tokens = int(toml_data["max_conversation_context_tokens"])
    else:
        final_max_ctx_tokens = 350_000

    if cold_reprefill_context_tokens is not None:
        final_cold_reprefill_tokens = cold_reprefill_context_tokens
    elif "ORCHESTACK_COLD_REPREFILL_CONTEXT_TOKENS" in environ:
        final_cold_reprefill_tokens = _parse_int_env(
            environ["ORCHESTACK_COLD_REPREFILL_CONTEXT_TOKENS"],
            "ORCHESTACK_COLD_REPREFILL_CONTEXT_TOKENS",
        )
    elif "cold_reprefill_context_tokens" in toml_data:
        final_cold_reprefill_tokens = int(toml_data["cold_reprefill_context_tokens"])
    else:
        final_cold_reprefill_tokens = 120_000

    final_companion_repos: list[Path] = []
    if companion_repos is not None:
        for cp in companion_repos:
            p_obj = Path(cp).expanduser()
            resolved_cp = (
                p_obj.resolve() if p_obj.is_absolute() else (resolved_root / p_obj).resolve()
            )
            if resolved_cp not in final_companion_repos:
                final_companion_repos.append(resolved_cp)
    elif "ORCHESTACK_COMPANION_REPOS" in environ:
        final_companion_repos = _parse_path_list_env(
            environ["ORCHESTACK_COMPANION_REPOS"],
            resolved_root,
        )
    elif "companion_repos" in toml_data and isinstance(toml_data["companion_repos"], list):
        for raw_cp in toml_data["companion_repos"]:
            s_cp = str(raw_cp).strip()
            if not s_cp:
                continue
            p_obj = Path(s_cp).expanduser()
            resolved_cp = (
                p_obj.resolve() if p_obj.is_absolute() else (resolved_root / p_obj).resolve()
            )
            if resolved_cp not in final_companion_repos:
                final_companion_repos.append(resolved_cp)

    final_heal_effort = (
        heal_effort
        if heal_effort is not None
        else environ.get("ORCHESTACK_HEAL_EFFORT")
        or (str(toml_data["heal_effort"]) if "heal_effort" in toml_data else None)
        or "medium"
    )

    if auto_merge_base_branch is not None:
        final_auto_merge_base = auto_merge_base_branch
    elif "ORCHESTACK_AUTO_MERGE_BASE_BRANCH" in environ:
        final_auto_merge_base = _parse_bool_env(
            environ["ORCHESTACK_AUTO_MERGE_BASE_BRANCH"],
            "ORCHESTACK_AUTO_MERGE_BASE_BRANCH",
        )
    elif "auto_merge_base_branch" in toml_data:
        final_auto_merge_base = bool(toml_data["auto_merge_base_branch"])
    else:
        final_auto_merge_base = False

    if cloud_container is not None:
        final_cloud_container = cloud_container
    elif "ORCHESTACK_CLOUD_CONTAINER" in environ:
        final_cloud_container = _parse_bool_env(
            environ["ORCHESTACK_CLOUD_CONTAINER"],
            "ORCHESTACK_CLOUD_CONTAINER",
        )
    elif "cloud_container" in toml_data:
        final_cloud_container = bool(toml_data["cloud_container"])
    else:
        final_cloud_container = False

    if unsandboxed is not None:
        final_unsandboxed = unsandboxed
    elif "ORCHESTACK_UNSANDBOXED" in environ:
        final_unsandboxed = _parse_bool_env(
            environ["ORCHESTACK_UNSANDBOXED"],
            "ORCHESTACK_UNSANDBOXED",
        )
    elif "unsandboxed" in toml_data:
        final_unsandboxed = bool(toml_data["unsandboxed"])
    else:
        final_unsandboxed = False

    return RepoConfig(
        repo_root=resolved_root,
        base_branch=final_base_branch,
        branch_prefix=final_branch_prefix,
        check_cmd=final_check_cmd,
        forge_type=final_forge_type,
        forge_provider=final_forge_type,
        forge_host=final_forge_host,
        forge_project=final_forge_project,
        agent_type=final_agent_type,
        agent_backend=final_agent_type,
        agent_model=final_agent_model,
        require_learnings=final_require_learnings,
        require_pr_description=final_require_pr_description,
        auto_whitelist_collaborators=final_auto_whitelist,
        trusted_authors=final_trusted_authors,
        kv_cache_ttl_seconds=final_cache_ttl,
        prompt_cache_ttl_seconds=final_cache_ttl,
        max_conversation_steps=final_max_steps,
        max_resume_context_tokens=final_max_ctx_tokens,
        max_conversation_context_tokens=final_max_ctx_tokens,
        cold_reprefill_context_tokens=final_cold_reprefill_tokens,
        companion_repos=final_companion_repos,
        heal_effort=final_heal_effort,
        auto_merge_base_branch=final_auto_merge_base,
        cloud_container=final_cloud_container,
        unsandboxed=final_unsandboxed,
        paths=final_paths,
        session_timeout_minutes=final_session_timeout,
        setting_sources=sources,
        config_issues=config_issues,
        base_branch_ambiguity=ambiguity,
    )


def configure_runtime(config: RepoConfig) -> RepoConfig:
    """Bind a `RepoConfig` to `scripts.daemon_runner` if imported, and return `config`."""
    for mod_name in ("scripts.daemon_runner", "daemon_runner"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "configure_runtime"):
            mod.configure_runtime(config)
    return config
