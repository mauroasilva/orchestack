# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Answer the `gh pr ...` / `gh repo view` / `gh auth status` commands Orchestack runs with REST.

In cloud-container mode (`D17`) GitHub's GraphQL API can be unreachable, and every `gh pr`
subcommand and `gh repo view` depend on it. `GhRestTranslator` emulates exactly the commands
and `--json` fields that `GitHubForge` and the daemon use, through `gh api` REST calls, and
prints the same JSON `gh` would (field names, `OPEN`/`CLOSED`/`MERGED` states, check buckets,
GraphQL node IDs for comments and reviews). The forge's parsing code therefore stays shared
between local mode (real `gh pr ...`) and cloud-container mode.

`gh run ...` and `gh api ...` already use REST and are passed through unchanged.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from orchestack.platform_compat import executable_stem

RunCmdCallable = Callable[..., subprocess.CompletedProcess[str]]

PER_PAGE = 100
MAX_PAGES = 50
DEFAULT_PR_LIST_LIMIT = 30  # `gh pr list` default

_PR_SUBCOMMANDS = frozenset({"list", "view", "create", "edit", "comment", "checks", "merge"})
_PR_URL_NUMBER_RE = re.compile(r"/pull/(\d+)")
_GITHUB_REMOTE_SLUG_RE = re.compile(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$")

# `gh pr checks` buckets (pkg/cmd/pr/checks): pass, fail, pending, skipping, cancel.
_CHECK_BUCKETS = {
    "SUCCESS": "pass",
    "SKIPPED": "skipping",
    "NEUTRAL": "skipping",
    "CANCELLED": "cancel",
    "ERROR": "fail",
    "FAILURE": "fail",
    "TIMED_OUT": "fail",
    "ACTION_REQUIRED": "fail",
    "STARTUP_FAILURE": "fail",
}


class GhRestError(RuntimeError):
    """A REST call failed; the message mimics what `gh` would print on stderr."""


class MissingBaseBranchError(ValueError):
    """`gh pr create` was called without `--base` (`D19`).

    Raised out of `GhRestTranslator.run()` instead of being turned into an exit code: falling
    back to the repository's default branch could open the PR against a feature branch.
    """


def is_translated_gh_command(cmd: Sequence[str]) -> bool:
    """True for the `gh` commands that need GraphQL and are emulated over REST."""
    if len(cmd) < 3 or executable_stem(str(cmd[0])) != "gh":
        return False
    group, sub = str(cmd[1]), str(cmd[2])
    if group == "pr":
        return sub in _PR_SUBCOMMANDS
    return (group, sub) in {("repo", "view"), ("auth", "status")}


def _split_flags(args: Sequence[str]) -> tuple[list[str], dict[str, list[str]], set[str]]:
    """Split argv into positionals, `--flag value` options and bare boolean flags."""
    value_flags = {
        "--json",
        "--state",
        "--head",
        "--base",
        "--limit",
        "-L",
        "--title",
        "-t",
        "--body",
        "-b",
        "--body-file",
        "-F",
        "--jq",
        "-q",
        "--repo",
        "-R",
    }
    positionals: list[str] = []
    options: dict[str, list[str]] = {}
    switches: set[str] = set()
    i = 0
    while i < len(args):
        token = str(args[i])
        if token.startswith("-") and "=" in token and token.split("=", 1)[0] in value_flags:
            name, value = token.split("=", 1)
            options.setdefault(name, []).append(value)
        elif token in value_flags and i + 1 < len(args):
            options.setdefault(token, []).append(str(args[i + 1]))
            i += 1
        elif token.startswith("-"):
            switches.add(token)
        else:
            positionals.append(token)
        i += 1
    return positionals, options, switches


def _opt(options: dict[str, list[str]], *names: str) -> str | None:
    for name in names:
        if options.get(name):
            return options[name][-1]
    return None


def _pr_state(pr: dict[str, Any]) -> str:
    if pr.get("merged_at") or pr.get("merged"):
        return "MERGED"
    return str(pr.get("state") or "open").upper()


def _login(user: Any) -> dict[str, str]:
    return {"login": str((user or {}).get("login") or "")}


class GhRestTranslator:
    """Run translated `gh` commands through `gh api` using the injected command runner."""

    def __init__(
        self,
        run_cmd_fn: RunCmdCallable,
        gh_bin: str = "gh",
        repo_root: Path | None = None,
    ) -> None:
        self._run_cmd_fn = run_cmd_fn
        self.gh_bin = gh_bin
        self.repo_root = repo_root
        self._repo_cache: dict[str, Any] | None = None
        self._slug: str | None = None

    def repo_slug(self) -> str:
        """`owner/repo` of `repo_root`'s `origin`, or gh's `{owner}/{repo}` placeholders.

        `gh api` resolves the placeholders from the *current directory*, which is not the
        target repository when Orchestack runs with `--repo`, so the slug is pinned here.
        """
        if self._slug is None:
            slug = ""
            if self.repo_root is not None:
                res = self._run_cmd_fn(
                    ["git", "-C", str(self.repo_root), "remote", "get-url", "origin"], check=False
                )
                match = _GITHUB_REMOTE_SLUG_RE.search((res.stdout or "").strip())
                if res.returncode == 0 and match:
                    slug = match.group(1)
            self._slug = slug or "{owner}/{repo}"
        return self._slug

    # ------------------------------------------------------------------ REST plumbing

    def api(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        """Call `gh api` and return the decoded JSON (None for an empty response)."""
        url = path.replace("{owner}/{repo}", self.repo_slug(), 1)
        if params:
            url = f"{url}{'&' if '?' in url else '?'}{urlencode(params)}"
        cmd = [self.gh_bin, "api", "-X", method, url, "-H", "Accept: application/vnd.github+json"]
        if body is not None:
            cmd += ["--input", "-"]
            res = self._run_cmd_fn(cmd, input=json.dumps(body), check=False)
        else:
            res = self._run_cmd_fn(cmd, check=False)
        stdout = (res.stdout or "").strip()
        if res.returncode != 0:
            raise GhRestError(self._error_message(res.stderr or "", stdout, method, path))
        if not stdout:
            return None
        try:
            return json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise GhRestError(f"unexpected response from {method} {path}: {stdout[:200]}") from exc

    @staticmethod
    def _error_message(stderr: str, stdout: str, method: str, path: str) -> str:
        parts = [stderr.strip()] if stderr.strip() else []
        try:
            payload = json.loads(stdout) if stdout else {}
        except json.JSONDecodeError:
            payload = {}
        if isinstance(payload, dict):
            if payload.get("message"):
                parts.append(str(payload["message"]))
            for err in payload.get("errors") or []:
                if isinstance(err, dict) and err.get("message"):
                    parts.append(str(err["message"]))
                elif isinstance(err, str):
                    parts.append(err)
        detail = "; ".join(dict.fromkeys(p for p in parts if p)) or "request failed"
        return f"{method} {path}: {detail}"

    def paginate(self, path: str, params: dict[str, Any] | None = None) -> list[Any]:
        """GET every page of a list endpoint (`per_page=100&page=N` until a short page)."""
        items: list[Any] = []
        for page in range(1, MAX_PAGES + 1):
            data = self.api(
                "GET", path, params={**(params or {}), "per_page": PER_PAGE, "page": page}
            )
            batch = data if isinstance(data, list) else []
            items.extend(batch)
            if len(batch) < PER_PAGE:
                break
        return items

    def repo(self) -> dict[str, Any]:
        if self._repo_cache is None:
            data = self.api("GET", "repos/{owner}/{repo}")
            self._repo_cache = data if isinstance(data, dict) else {}
        return self._repo_cache

    def repo_owner(self) -> str:
        return str((self.repo().get("owner") or {}).get("login") or "")

    # ------------------------------------------------------------------ entry point

    def run(
        self, cmd: Sequence[str], *, input: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Execute translated `cmd`; failures come back as exit code 1 with a stderr message."""
        argv = [str(a) for a in cmd]
        try:
            stdout = self._dispatch(argv, stdin=input)
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")
        except GhRestError as exc:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr=str(exc))

    def _dispatch(self, argv: list[str], *, stdin: str | None) -> str:
        group, sub, rest = argv[1], argv[2], argv[3:]
        positionals, options, switches = _split_flags(rest)
        if group == "auth":
            return self._auth_status()
        if group == "repo":
            return self._repo_view(options)
        handler = getattr(self, f"_pr_{sub}")
        result: str = handler(positionals, options, switches, stdin)
        return result

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _fields(options: dict[str, list[str]]) -> list[str] | None:
        raw = _opt(options, "--json")
        if raw is None:
            return None
        return [f.strip() for f in raw.split(",") if f.strip()]

    @staticmethod
    def _pr_number(positionals: list[str]) -> int:
        if not positionals:
            raise GhRestError("a pull request number is required in cloud-container mode")
        token = positionals[0].lstrip("#")
        if token.isdigit():
            return int(token)
        match = _PR_URL_NUMBER_RE.search(token)
        if match:
            return int(match.group(1))
        raise GhRestError(f"unsupported pull request reference {positionals[0]!r}")

    @staticmethod
    def _body(options: dict[str, list[str]], stdin: str | None) -> str | None:
        body = _opt(options, "--body", "-b")
        if body is not None:
            return body
        body_file = _opt(options, "--body-file", "-F")
        if body_file is None:
            return None
        if body_file == "-":
            return stdin or ""
        try:
            return Path(body_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise GhRestError(f"could not read --body-file {body_file}: {exc}") from exc

    @staticmethod
    def _dump(data: Any) -> str:
        return json.dumps(data) + "\n"

    def _pr_json(self, pr: dict[str, Any], fields: Iterable[str]) -> dict[str, Any]:
        mergeable = pr.get("mergeable")
        available: dict[str, Callable[[], Any]] = {
            "number": lambda: pr.get("number"),
            "title": lambda: pr.get("title") or "",
            "url": lambda: pr.get("html_url") or "",
            "state": lambda: _pr_state(pr),
            "body": lambda: pr.get("body") or "",
            "headRefName": lambda: (pr.get("head") or {}).get("ref") or "",
            "headRefOid": lambda: (pr.get("head") or {}).get("sha") or "",
            "baseRefName": lambda: (pr.get("base") or {}).get("ref") or "",
            "isDraft": lambda: bool(pr.get("draft")),
            "author": lambda: _login(pr.get("user")),
            "createdAt": lambda: pr.get("created_at"),
            "updatedAt": lambda: pr.get("updated_at"),
            "closedAt": lambda: pr.get("closed_at"),
            "mergedAt": lambda: pr.get("merged_at"),
            "id": lambda: pr.get("node_id"),
            "mergeable": lambda: (
                "MERGEABLE"
                if mergeable is True
                else "CONFLICTING"
                if mergeable is False
                else "UNKNOWN"
            ),
            "comments": lambda: self._issue_comments(int(pr["number"])),
            "reviews": lambda: self._reviews(int(pr["number"])),
            "latestReviews": lambda: self._latest_reviews(self._reviews(int(pr["number"]))),
        }
        out: dict[str, Any] = {}
        for name in fields:
            getter = available.get(name)
            out[name] = getter() if getter is not None else None
        return out

    def _issue_comments(self, number: int) -> list[dict[str, Any]]:
        return [
            {
                "id": c.get("node_id") or str(c.get("id")),
                "author": _login(c.get("user")),
                "authorAssociation": c.get("author_association") or "",
                "body": c.get("body") or "",
                "createdAt": c.get("created_at") or "",
                "url": c.get("html_url") or "",
            }
            for c in self.paginate(f"repos/{{owner}}/{{repo}}/issues/{number}/comments")
            if isinstance(c, dict)
        ]

    def _reviews(self, number: int) -> list[dict[str, Any]]:
        return [
            {
                "id": r.get("node_id") or str(r.get("id")),
                "author": _login(r.get("user")),
                "authorAssociation": r.get("author_association") or "",
                "body": r.get("body") or "",
                "state": str(r.get("state") or "").upper(),
                "submittedAt": r.get("submitted_at") or "",
                "commit": {"oid": r.get("commit_id") or ""},
            }
            for r in self.paginate(f"repos/{{owner}}/{{repo}}/pulls/{number}/reviews")
            if isinstance(r, dict)
        ]

    @staticmethod
    def _latest_reviews(reviews: list[dict[str, Any]]) -> list[dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for review in reviews:
            if review.get("state") == "PENDING":
                continue
            latest[review["author"]["login"]] = review
        return list(latest.values())

    # ------------------------------------------------------------------ commands

    def _auth_status(self) -> str:
        user = self.api("GET", "user")
        login = str((user or {}).get("login") or "unknown")
        return f"github.com\n  ✓ Logged in to github.com account {login} (REST API via gh api)\n"

    def _repo_view(self, options: dict[str, list[str]]) -> str:
        repo = self.repo()
        available: dict[str, Any] = {
            "nameWithOwner": repo.get("full_name") or "",
            "name": repo.get("name") or "",
            "owner": _login(repo.get("owner")),
            "url": repo.get("html_url") or "",
            "defaultBranchRef": {"name": repo.get("default_branch") or ""},
        }
        fields = self._fields(options)
        if fields is None:
            return f"{available['nameWithOwner']}\n"
        return self._dump({f: available.get(f) for f in fields})

    def _pr_list(
        self,
        positionals: list[str],
        options: dict[str, list[str]],
        switches: set[str],
        stdin: str | None,
    ) -> str:
        state = (_opt(options, "--state") or "open").lower()
        limit_raw = _opt(options, "--limit", "-L")
        limit = int(limit_raw) if limit_raw and limit_raw.isdigit() else DEFAULT_PR_LIST_LIMIT
        params: dict[str, Any] = {
            "state": "closed" if state == "merged" else state,
            "sort": "created",
            "direction": "desc",
        }
        head = _opt(options, "--head")
        if head:
            params["head"] = head if ":" in head else f"{self.repo_owner()}:{head}"
        base = _opt(options, "--base")
        if base:
            params["base"] = base
        pulls = [
            p for p in self.paginate("repos/{owner}/{repo}/pulls", params) if isinstance(p, dict)
        ]
        if state == "merged":
            pulls = [p for p in pulls if p.get("merged_at")]
        pulls = pulls[:limit]
        fields = self._fields(options)
        if fields is None:
            rows = [
                f"{p.get('number')}\t{p.get('title') or ''}\t"
                f"{(p.get('head') or {}).get('ref') or ''}\t{_pr_state(p)}"
                for p in pulls
            ]
            return "\n".join(rows) + ("\n" if rows else "")
        return self._dump([self._pr_json(p, fields) for p in pulls])

    def _pr_view(
        self,
        positionals: list[str],
        options: dict[str, list[str]],
        switches: set[str],
        stdin: str | None,
    ) -> str:
        number = self._pr_number(positionals)
        pr = self.api("GET", f"repos/{{owner}}/{{repo}}/pulls/{number}") or {}
        fields = self._fields(options)
        if fields is None:
            return (
                f"{pr.get('title') or ''}\n{pr.get('html_url') or ''}\n\n{pr.get('body') or ''}\n"
            )
        return self._dump(self._pr_json(pr, fields))

    def _pr_create(
        self,
        positionals: list[str],
        options: dict[str, list[str]],
        switches: set[str],
        stdin: str | None,
    ) -> str:
        head = _opt(options, "--head")
        base = _opt(options, "--base")
        title = _opt(options, "--title", "-t")
        if not base:
            # Never fall back to the repository's default branch: it can be a feature branch,
            # and Orchestack must open PRs against the base branch it resolved (D19).
            raise MissingBaseBranchError(
                "pr create needs an explicit --base: Orchestack never falls back to the "
                "repository's default branch"
            )
        if not head or not title:
            raise GhRestError("pr create needs --head and --title in cloud-container mode")
        payload: dict[str, Any] = {
            "title": title,
            "head": head,
            "base": base,
            "body": self._body(options, stdin) or "",
        }
        if "--draft" in switches or "-d" in switches:
            payload["draft"] = True
        try:
            pr = self.api("POST", "repos/{owner}/{repo}/pulls", body=payload) or {}
        except GhRestError as exc:
            raise GhRestError(f"pull request create failed: {exc}") from exc
        return f"{pr.get('html_url') or ''}\n"

    def _pr_edit(
        self,
        positionals: list[str],
        options: dict[str, list[str]],
        switches: set[str],
        stdin: str | None,
    ) -> str:
        number = self._pr_number(positionals)
        payload: dict[str, Any] = {}
        body = self._body(options, stdin)
        if body is not None:
            payload["body"] = body
        title = _opt(options, "--title", "-t")
        if title is not None:
            payload["title"] = title
        base = _opt(options, "--base")
        if base is not None:
            payload["base"] = base
        if not payload:
            raise GhRestError("pr edit: nothing to change")
        pr = self.api("PATCH", f"repos/{{owner}}/{{repo}}/pulls/{number}", body=payload) or {}
        return f"{pr.get('html_url') or ''}\n"

    def _pr_comment(
        self,
        positionals: list[str],
        options: dict[str, list[str]],
        switches: set[str],
        stdin: str | None,
    ) -> str:
        number = self._pr_number(positionals)
        body = self._body(options, stdin)
        if body is None:
            raise GhRestError("pr comment needs --body or --body-file in cloud-container mode")
        comment = (
            self.api(
                "POST", f"repos/{{owner}}/{{repo}}/issues/{number}/comments", body={"body": body}
            )
            or {}
        )
        return f"{comment.get('html_url') or ''}\n"

    def _pr_merge(
        self,
        positionals: list[str],
        options: dict[str, list[str]],
        switches: set[str],
        stdin: str | None,
    ) -> str:
        number = self._pr_number(positionals)
        method = next(
            (m for m in ("squash", "rebase", "merge") if f"--{m}" in switches),
            "merge",
        )
        pr = self.api("GET", f"repos/{{owner}}/{{repo}}/pulls/{number}") or {}
        self.api(
            "PUT",
            f"repos/{{owner}}/{{repo}}/pulls/{number}/merge",
            body={"merge_method": method, "sha": (pr.get("head") or {}).get("sha")},
        )
        head = pr.get("head") or {}
        same_repo = (head.get("repo") or {}).get("full_name") == (
            (pr.get("base") or {}).get("repo") or {}
        ).get("full_name")
        if ("--delete-branch" in switches or "-d" in switches) and same_repo and head.get("ref"):
            ref = quote(str(head["ref"]), safe="/")
            self.api("DELETE", f"repos/{{owner}}/{{repo}}/git/refs/heads/{ref}")
        return f"✓ Merged pull request #{number} ({method})\n"

    def _pr_checks(
        self,
        positionals: list[str],
        options: dict[str, list[str]],
        switches: set[str],
        stdin: str | None,
    ) -> str:
        number = self._pr_number(positionals)
        pr = self.api("GET", f"repos/{{owner}}/{{repo}}/pulls/{number}") or {}
        sha = str((pr.get("head") or {}).get("sha") or "")
        if not sha:
            raise GhRestError(f"could not resolve the head commit of pull request #{number}")
        checks = self._check_runs(sha) + self._commit_statuses(sha)
        fields = self._fields(options)
        if fields is None:
            rows = [f"{c['name']}\t{c['bucket']}\t{c['link']}" for c in checks]
            return "\n".join(rows) + ("\n" if rows else "")
        return self._dump([{f: c.get(f) for f in fields} for c in checks])

    def _check_runs(self, sha: str) -> list[dict[str, Any]]:
        runs: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            data = self.api(
                "GET",
                f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs",
                params={"per_page": PER_PAGE, "page": page},
            )
            batch = (data or {}).get("check_runs") or []
            runs.extend(r for r in batch if isinstance(r, dict))
            if len(batch) < PER_PAGE:
                break
        workflow_by_suite: dict[Any, str] = {}
        if runs:
            wf = self.api(
                "GET",
                "repos/{owner}/{repo}/actions/runs",
                params={"head_sha": sha, "per_page": PER_PAGE},
            )
            for run in (wf or {}).get("workflow_runs") or []:
                if isinstance(run, dict):
                    workflow_by_suite[run.get("check_suite_id")] = str(run.get("name") or "")
        checks = []
        for run in runs:
            status = str(run.get("status") or "").lower()
            state = (
                str(run.get("conclusion") or "").upper()
                if status == "completed"
                else status.upper() or "PENDING"
            )
            checks.append(
                {
                    "name": run.get("name") or "",
                    "state": state,
                    "bucket": _CHECK_BUCKETS.get(state, "pending"),
                    "workflow": workflow_by_suite.get((run.get("check_suite") or {}).get("id"), ""),
                    "link": run.get("details_url") or run.get("html_url") or "",
                    "description": ((run.get("output") or {}).get("title")) or "",
                    "event": "",
                    "startedAt": run.get("started_at"),
                    "completedAt": run.get("completed_at"),
                }
            )
        return checks

    def _commit_statuses(self, sha: str) -> list[dict[str, Any]]:
        combined = self.api("GET", f"repos/{{owner}}/{{repo}}/commits/{sha}/status") or {}
        checks = []
        for status in combined.get("statuses") or []:
            if not isinstance(status, dict):
                continue
            state = str(status.get("state") or "pending").upper()
            checks.append(
                {
                    "name": status.get("context") or "",
                    "state": state,
                    "bucket": _CHECK_BUCKETS.get(state, "pending"),
                    "workflow": "",
                    "link": status.get("target_url") or "",
                    "description": status.get("description") or "",
                    "event": "",
                    "startedAt": status.get("created_at"),
                    "completedAt": status.get("updated_at"),
                }
            )
        return checks
