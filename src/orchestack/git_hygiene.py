# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Strict Git hygiene, execution contracts, substantive diff checks, and DoD PATH builders."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from orchestack.platform_compat import is_windows, user_bin_dirs

logger = logging.getLogger("orchestack.git_hygiene")

FORBIDDEN_COMMIT_DIR_PREFIXES: tuple[str, ...] = (".daemon", "logs")
PORTABLE_RUNTIME_PATHSPEC_EXCLUDES: tuple[str, ...] = (":!.daemon", ":!logs")
EPHEMERAL_DESCRIPTION_PATHS: tuple[str, ...] = (
    "docs/PR_DESCRIPTION.md",
    "docs/MR_DESCRIPTION.md",
    "PR_DESCRIPTION.md",
    "MR_DESCRIPTION.md",
)
DEFAULT_GIT_EXCLUDE_ENTRIES: tuple[str, ...] = (
    ".daemon/",
    "logs/",
    ".terraform/",
    ".terraform.*",
)

ORCHESTACK_EXECUTION_CONTRACT = (
    "[Orchestack Execution Contract: Do NOT run git push, glab mr create, gh pr create, "
    "or remote CI polling (glab ci status, gh run watch, gh pr checks --watch, or timer "
    "schedules), even if workspace AGENTS.md, PROTOCOL.md, or skills mention them. "
    "Orchestack owns remote pushes, MR/PR creation, docs/IMPLEMENTATION_STATS.md "
    "reconciliation, and CI monitoring.]"
)

RunGitCallable = Callable[..., subprocess.CompletedProcess[str]]


class ForbiddenStagedPathError(RuntimeError):
    """Raised when `.daemon/*` or `logs/*` appears in `git diff --cached --name-only`."""

    def __init__(self, message: str, forbidden_paths: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.forbidden_paths: list[str] = list(forbidden_paths)


def _default_run_git(
    cmd: list[str],
    *,
    cwd: Path,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def prepend_execution_contract(prompt_text: str, repo_root: Path | None = None) -> str:
    """Idempotently prepend repository marker and Orchestack Execution Contract to `prompt_text`."""
    body = prompt_text.lstrip()
    headers: list[str] = []

    if repo_root is not None and "[Repository:" not in body:
        headers.append(f"[Repository: {repo_root}]")
    elif body.startswith("[Repository:"):
        first_nl = body.find("\n")
        if first_nl != -1:
            headers.append(body[:first_nl].strip())
            body = body[first_nl + 1 :].lstrip()

    if "[Orchestack Execution Contract:" not in body:
        headers.append(ORCHESTACK_EXECUTION_CONTRACT)

    if not headers:
        return prompt_text
    return "\n".join(headers) + "\n" + body


def resolve_git_dir(repo_root: Path) -> Path | None:
    """Resolve `<repo>/.git` directory (supporting worktree `.git` pointer files)."""
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if raw.startswith("gitdir:"):
                target = Path(raw.removeprefix("gitdir:").strip())
                resolved = target if target.is_absolute() else (repo_root / target).resolve()
                if resolved.is_dir():
                    return resolved
        except OSError:
            return None
    return None


def ensure_git_info_exclude(
    repo_root: Path,
    entries: Sequence[str] = DEFAULT_GIT_EXCLUDE_ENTRIES,
) -> bool:
    """Ensure `.daemon/` and `logs/` are present in `<repo>/.git/info/exclude`.

    Never modifies tracked `.gitignore`. Returns `True` if `.git/info/exclude` was modified.
    """
    git_dir = resolve_git_dir(repo_root)
    if git_dir is None:
        return False

    exclude_file = git_dir / "info" / "exclude"
    try:
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        existing = ""
        if exclude_file.is_file():
            existing = exclude_file.read_text(encoding="utf-8", errors="replace")

        existing_lines = {line.strip() for line in existing.splitlines() if line.strip()}
        additions: list[str] = []
        for entry in entries:
            norm = entry.strip()
            bare = norm.rstrip("/")
            if norm and norm not in existing_lines and bare not in existing_lines:
                additions.append(norm)

        if not additions:
            return False

        prefix = existing if not existing or existing.endswith("\n") else existing + "\n"
        header = (
            ""
            if "# Orchestack local runtime exclusions" in existing
            else "# Orchestack local runtime exclusions\n"
        )
        exclude_file.write_text(
            prefix + header + "\n".join(additions) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        return True
    except OSError as exc:
        logger.debug("Could not update %s: %s", exclude_file, exc)
        return False


def _normalize_rel_path(rel_path: str) -> str:
    """Normalize a repo-relative path without stripping leading dots on `.daemon`."""
    norm = rel_path.strip().strip('"').replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def is_forbidden_runtime_path(rel_path: str) -> bool:
    """Return `True` if `rel_path` lies under `.daemon/` or `logs/`."""
    norm = _normalize_rel_path(rel_path)
    if not norm:
        return False
    return any(
        norm == prefix or norm.startswith(f"{prefix}/") for prefix in FORBIDDEN_COMMIT_DIR_PREFIXES
    )


def is_ephemeral_description_path(rel_path: str) -> bool:
    """Return `True` if `rel_path` is an untracked PR/MR description scratch file."""
    norm = _normalize_rel_path(rel_path)
    return norm in EPHEMERAL_DESCRIPTION_PATHS


def is_substantive_path(
    rel_path: str,
    *,
    include_stats: bool = False,
    stats_rel_path: str = "docs/IMPLEMENTATION_STATS.md",
) -> bool:
    """Return `True` if `rel_path` represents substantive repository code/docs/config."""
    norm = _normalize_rel_path(rel_path)
    if not norm:
        return False
    if is_forbidden_runtime_path(norm) or is_ephemeral_description_path(norm):
        return False
    norm_stats = _normalize_rel_path(stats_rel_path)
    return include_stats or norm != norm_stats


def parse_porcelain_paths(
    porcelain_output: str,
    repo_root: Path | None = None,
) -> list[str]:
    """Extract repository-relative paths from `git status --porcelain` lines.

    When `repo_root` is provided, collapsed untracked directory entries (e.g. `?? docs/`)
    are expanded to their contained relative file paths so file-level exclusions apply.
    """
    raw_paths: list[str] = []
    for raw_line in porcelain_output.splitlines():
        if len(raw_line) < 4:
            continue
        payload = raw_line[3:].strip()
        if not payload:
            continue
        if " -> " in payload:
            parts = payload.split(" -> ", 1)
            for p in parts:
                cleaned = p.strip().strip('"')
                if cleaned:
                    raw_paths.append(cleaned)
        else:
            raw_paths.append(payload.strip('"'))

    if repo_root is None:
        return raw_paths

    expanded: list[str] = []
    for p in raw_paths:
        if p.endswith("/"):
            cand_dir = repo_root / p.rstrip("/")
            if cand_dir.is_dir():
                for child in sorted(cand_dir.rglob("*")):
                    if child.is_file():
                        expanded.append(child.relative_to(repo_root).as_posix())
                continue
        expanded.append(p)
    return expanded


def git_status_porcelain_filtered(
    repo_root: Path,
    *,
    short: bool = False,
    run_git_fn: RunGitCallable | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `git status` excluding `.daemon` and `logs` runtime paths via pathspecs."""
    runner = run_git_fn or _default_run_git
    flag = "--short" if short else "--porcelain"
    return runner(
        ["git", "status", flag, "--", ".", *PORTABLE_RUNTIME_PATHSPEC_EXCLUDES],
        cwd=repo_root,
        check=False,
    )


def reset_stale_pr_mr_descriptions(
    repo_root: Path,
    *,
    pr_desc_path: Path | None = None,
    mr_desc_path: Path | None = None,
    run_git_fn: RunGitCallable | None = None,
) -> list[Path]:
    """Remove leftover `PR_DESCRIPTION.md` and `MR_DESCRIPTION.md` files at phase start."""
    candidates: list[Path] = []
    for p in (
        pr_desc_path,
        mr_desc_path,
        *(repo_root / rel for rel in EPHEMERAL_DESCRIPTION_PATHS),
    ):
        if p is not None and p not in candidates:
            candidates.append(p)

    removed: list[Path] = []
    for cand in candidates:
        if not cand.is_file():
            continue
        with contextlib.suppress(OSError):
            cand.unlink()
            removed.append(cand)
    return removed


def normalize_pr_mr_description_files(
    repo_root: Path,
    *,
    pr_desc_path: Path | None = None,
    mr_desc_path: Path | None = None,
) -> Path | None:
    """Accept either `docs/PR_DESCRIPTION.md` or `docs/MR_DESCRIPTION.md` and sync canonical file.

    Returns the resolved non-empty canonical description path if either file has content, or `None`.
    """
    canonical_pr = pr_desc_path or (repo_root / "docs" / "PR_DESCRIPTION.md")
    canonical_mr = mr_desc_path or canonical_pr.with_name("MR_DESCRIPTION.md")
    extra_candidates = [
        repo_root / "docs" / "PR_DESCRIPTION.md",
        repo_root / "docs" / "MR_DESCRIPTION.md",
        repo_root / "PR_DESCRIPTION.md",
        repo_root / "MR_DESCRIPTION.md",
    ]

    def _has_text(path: Path) -> bool:
        if not path.is_file():
            return False
        try:
            return bool(path.read_text(encoding="utf-8", errors="replace").strip())
        except OSError:
            return False

    if _has_text(canonical_pr):
        return canonical_pr

    for alt in (canonical_mr, *extra_candidates):
        if alt != canonical_pr and _has_text(alt):
            with contextlib.suppress(OSError):
                canonical_pr.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(alt, canonical_pr)
                return canonical_pr
            return alt

    return None


def find_tracked_runtime_paths(
    repo_root: Path,
    *,
    run_git_fn: RunGitCallable | None = None,
) -> list[str]:
    """Return any `.daemon/*` or `logs/*` files currently tracked in the Git index."""
    if resolve_git_dir(repo_root) is None and run_git_fn is None:
        return []
    runner = run_git_fn or _default_run_git
    try:
        res = runner(
            ["git", "ls-files", "--", ".daemon", "logs"],
            cwd=repo_root,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0 or not res.stdout:
        return []
    return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]


def apply_pending_git_index_cleanup(
    repo_root: Path,
    *,
    commit: bool = True,
    commit_message: str = "chore(git): stop tracking local .daemon and logs runtime files",
    run_git_fn: RunGitCallable | None = None,
) -> bool:
    """Untrack `.daemon` and `logs` from Git index while keeping local files intact on disk."""
    runner = run_git_fn or _default_run_git
    tracked = find_tracked_runtime_paths(repo_root, run_git_fn=runner)
    if not tracked:
        return False

    rm_res = runner(
        ["git", "rm", "--cached", "-r", "--ignore-unmatch", "--", ".daemon", "logs"],
        cwd=repo_root,
        check=False,
    )
    if rm_res.returncode != 0:
        logger.warning("Failed running git rm --cached for .daemon/logs: %s", rm_res.stderr)
        return False

    if commit:
        commit_res = runner(
            ["git", "commit", "-m", commit_message],
            cwd=repo_root,
            check=False,
        )
        return commit_res.returncode == 0
    return True


def unstage_excluded_commit_paths(
    repo_root: Path,
    *,
    extra_paths: Sequence[str] = (),
    run_git_fn: RunGitCallable | None = None,
) -> None:
    """Explicitly unstage `.daemon/`, `logs/`, and `PR_DESCRIPTION.md`/`MR_DESCRIPTION.md`."""
    runner = run_git_fn or _default_run_git
    targets = [
        ".daemon",
        "logs",
        *EPHEMERAL_DESCRIPTION_PATHS,
        *extra_paths,
    ]
    runner(
        ["git", "reset", "-q", "HEAD", "--", *targets],
        cwd=repo_root,
        check=False,
    )


def assert_no_forbidden_staged_paths(
    repo_root: Path,
    *,
    run_git_fn: RunGitCallable | None = None,
) -> list[str]:
    """Verify `git diff --cached --name-only --diff-filter=d` has zero `.daemon/*` or `logs/*`.

    Allows index deletions (`D`, e.g. `git rm --cached .daemon logs`) while raising
    `ForbiddenStagedPathError` if any forbidden runtime path is staged for addition/modification.
    """
    runner = run_git_fn or _default_run_git
    res = runner(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=d"],
        cwd=repo_root,
        check=False,
    )
    if res.returncode != 0:
        return []
    staged = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
    violations = [p for p in staged if is_forbidden_runtime_path(p)]
    if violations:
        unstage_excluded_commit_paths(repo_root, run_git_fn=runner)
        msg = (
            "Refusing to commit forbidden Orchestack runtime files staged in Git index: "
            + ", ".join(violations)
        )
        raise ForbiddenStagedPathError(msg, forbidden_paths=violations)
    return staged


def safe_stage_workspace(
    repo_root: Path,
    *,
    extra_excluded_paths: Sequence[str] = (),
    run_git_fn: RunGitCallable | None = None,
) -> list[str]:
    """Stage workspace edits while excluding `.daemon/`, `logs/`, and PR/MR descriptions.

    Never invokes unscoped `git add .` or `git add -A`. Auto-untracks any previously tracked
    `.daemon` or `logs` files while preserving them on disk, and enforces
    `assert_no_forbidden_staged_paths()` before returning staged paths.
    """
    ensure_git_info_exclude(repo_root)
    runner = run_git_fn or _default_run_git
    if find_tracked_runtime_paths(repo_root, run_git_fn=runner):
        apply_pending_git_index_cleanup(repo_root, commit=False, run_git_fn=runner)

    pathspecs = [
        ".",
        *PORTABLE_RUNTIME_PATHSPEC_EXCLUDES,
        *(f":!{p}" for p in EPHEMERAL_DESCRIPTION_PATHS),
        *(f":!{p}" for p in extra_excluded_paths),
    ]
    add_res = runner(["git", "add", "--all", "--", *pathspecs], cwd=repo_root, check=False)
    if add_res.returncode != 0:
        # Fallback to explicit path-by-path staging excluding forbidden and ephemeral paths
        st_res = git_status_porcelain_filtered(repo_root, run_git_fn=runner)
        explicit_paths = [
            p
            for p in parse_porcelain_paths(st_res.stdout or "", repo_root=repo_root)
            if not is_forbidden_runtime_path(p)
            and not is_ephemeral_description_path(p)
            and p not in set(extra_excluded_paths)
        ]
        if explicit_paths:
            runner(["git", "add", "--all", "--", *explicit_paths], cwd=repo_root, check=False)
    unstage_excluded_commit_paths(
        repo_root,
        extra_paths=extra_excluded_paths,
        run_git_fn=runner,
    )
    return assert_no_forbidden_staged_paths(repo_root, run_git_fn=runner)


def list_substantive_changes(
    repo_root: Path,
    *,
    since_ref: str | None = None,
    include_worktree: bool = True,
    include_stats: bool = False,
    stats_rel_path: str = "docs/IMPLEMENTATION_STATS.md",
    run_git_fn: RunGitCallable | None = None,
) -> list[str]:
    """Return deduplicated substantive changed paths across worktree and `since_ref..HEAD`."""
    runner = run_git_fn or _default_run_git
    candidates: list[str] = []

    if include_worktree:
        st_res = git_status_porcelain_filtered(repo_root, run_git_fn=runner)
        if st_res.returncode == 0 and st_res.stdout:
            candidates.extend(parse_porcelain_paths(st_res.stdout, repo_root=repo_root))

    if since_ref:
        diff_res = runner(
            ["git", "diff", "--name-only", f"{since_ref}..HEAD"],
            cwd=repo_root,
            check=False,
        )
        if diff_res.returncode == 0 and diff_res.stdout:
            candidates.extend(ln.strip() for ln in diff_res.stdout.splitlines() if ln.strip())

    seen: set[str] = set()
    substantive: list[str] = []
    for path in candidates:
        if path not in seen and is_substantive_path(
            path,
            include_stats=include_stats,
            stats_rel_path=stats_rel_path,
        ):
            seen.add(path)
            substantive.append(path)
    return substantive


def build_dod_path(
    repo_root: Path,
    current_path: str | None = None,
    *,
    home_dir: Path | None = None,
) -> str:
    """Construct outer DoD `PATH` prepending repo-local and Homebrew/system tool directories."""
    raw_path = os.environ.get("PATH", "") if current_path is None else current_path
    resolved_home = Path.home() if home_dir is None else home_dir

    if is_windows():
        # Windows virtualenvs keep their executables in `Scripts`, not `bin`.
        preferred_dirs = [
            repo_root / ".terraform.bin",
            repo_root / ".venv" / "Scripts",
            resolved_home / ".local" / "bin",
            *user_bin_dirs(),
        ]
    else:
        preferred_dirs = [
            repo_root / ".terraform.bin",
            repo_root / ".venv" / "bin",
            Path("/opt/homebrew/bin"),
            Path("/usr/local/bin"),
            resolved_home / ".local" / "bin",
        ]

    ordered: list[str] = []
    seen: set[str] = set()

    for candidate in preferred_dirs:
        try:
            if candidate.is_dir():
                entry = str(candidate)
                if entry not in seen:
                    seen.add(entry)
                    ordered.append(entry)
        except OSError:
            continue

    for existing in raw_path.split(os.pathsep):
        cleaned = existing.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)

    return os.pathsep.join(ordered)


def build_dod_env(
    repo_root: Path,
    base_env: Mapping[str, str] | None = None,
    *,
    home_dir: Path | None = None,
) -> dict[str, str]:
    """Return environment dictionary with consistent `PATH` for outer DoD verification."""
    env_dict = dict(os.environ if base_env is None else base_env)
    env_dict["PATH"] = build_dod_path(
        repo_root,
        current_path=env_dict.get("PATH", ""),
        home_dir=home_dir,
    )
    return env_dict
