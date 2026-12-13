# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Cloud-container mode (`D17`): REST-only GitHub access, markers, GitHub-hosted PR state."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import pytest

from orchestack import platform_compat as pc
from orchestack.config import load_repo_config
from orchestack.forge.gh_rest import GhRestTranslator, is_translated_gh_command
from orchestack.forge.github import GitHubForge, truncate_pr_comment
from orchestack.forge.markers import (
    extract_handled_ids,
    format_handled_marker,
    parse_state_comment,
    render_state_comment,
    with_handled_marker,
)

TAG = "🤖 **[Orchestack Daemon]**"
SLUG = "acme/widgets"
REPO = f"repos/{SLUG}"

Handler = Callable[[dict[str, str], Any], Any]


class FakeGh:
    """Fake command runner: answers `gh api` from routes and records every call."""

    def __init__(self, routes: dict[tuple[str, str], Any]) -> None:
        self.routes = routes
        self.api_calls: list[tuple[str, str, dict[str, str], Any]] = []
        self.other_calls: list[list[str]] = []

    def __call__(
        self, cmd: list[str], input: str | None = None, check: bool = False, **_kw: Any
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "-C"] and cmd[3:] == ["remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(cmd, 0, f"https://github.com/{SLUG}.git\n", "")
        if len(cmd) < 2 or cmd[1] != "api":
            self.other_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 99, "", "porcelain must not run")
        method, url = cmd[cmd.index("-X") + 1], cmd[cmd.index("-X") + 2]
        path, _, query = url.partition("?")
        params = dict(parse_qsl(query))
        body = json.loads(input) if input else None
        self.api_calls.append((method, path, params, body))
        handler = self.routes.get((method, path))
        if handler is None:
            return subprocess.CompletedProcess(cmd, 1, "", f"gh: Not Found (HTTP 404) {path}")
        result = handler(params, body) if callable(handler) else handler
        if isinstance(result, tuple):
            code, payload = result
            return subprocess.CompletedProcess(cmd, code, json.dumps(payload), "gh: HTTP 422")
        return subprocess.CompletedProcess(cmd, 0, json.dumps(result), "")


def _translator(routes: dict[tuple[str, str], Any]) -> tuple[GhRestTranslator, FakeGh]:
    fake = FakeGh(routes)
    return GhRestTranslator(fake, repo_root=Path("/work/widgets")), fake


def _pull(
    number: int, *, state: str = "open", merged: bool = False, **extra: Any
) -> dict[str, Any]:
    pr: dict[str, Any] = {
        "number": number,
        "node_id": f"PR_{number}",
        "title": f"PR {number}",
        "html_url": f"https://github.com/{SLUG}/pull/{number}",
        "state": state,
        "merged_at": "2026-12-01T00:00:00Z" if merged else None,
        "body": f"body {number}",
        "draft": False,
        "user": {"login": "alice"},
        "head": {
            "ref": f"orchestack/{number:04d}-x",
            "sha": f"sha{number}",
            "repo": {"full_name": SLUG},
        },
        "base": {"ref": "main", "repo": {"full_name": SLUG}},
    }
    pr.update(extra)
    return pr


def _run(t: GhRestTranslator, *args: str, stdin: str | None = None) -> Any:
    res = t.run(["gh", *args], input=stdin)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout) if res.stdout.strip().startswith(("{", "[")) else res.stdout


# --- configuration --------------------------------------------------------------------------


def test_cloud_container_flag_precedence(tmp_path: Path) -> None:
    assert load_repo_config(repo_root=tmp_path, env={}).cloud_container is False
    (tmp_path / ".orchestack.toml").write_text(
        "[orchestack]\ncloud_container = true\n", encoding="utf-8"
    )
    assert load_repo_config(repo_root=tmp_path, env={}).cloud_container is True
    env_off = {"ORCHESTACK_CLOUD_CONTAINER": "0"}
    assert load_repo_config(repo_root=tmp_path, env=env_off).cloud_container is False
    cfg = load_repo_config(repo_root=tmp_path, env=env_off, cloud_container=True)
    assert cfg.cloud_container is True


# --- command translation --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cmd", "translated"),
    [
        (["gh", "pr", "list"], True),
        (["/usr/bin/gh", "pr", "checks", "3"], True),
        (["C:\\gh\\gh.exe", "repo", "view"], True),
        (["gh", "auth", "status"], True),
        (["gh", "run", "list"], False),
        (["gh", "api", "user"], False),
        (["git", "push"], False),
    ],
)
def test_is_translated_gh_command(cmd: list[str], translated: bool) -> None:
    assert is_translated_gh_command(cmd) is translated


def test_repo_view_and_slug_pinned_to_target_remote() -> None:
    t, fake = _translator({("GET", REPO): {"full_name": SLUG, "owner": {"login": "acme"}}})
    assert _run(t, "repo", "view", "--json", "nameWithOwner") == {"nameWithOwner": SLUG}
    assert all("{owner}" not in call[1] for call in fake.api_calls)


def test_pr_list_open_maps_fields_and_paginates() -> None:
    page1 = [_pull(n) for n in range(1, 101)]
    page2 = [_pull(101, merged=True, state="closed")]

    def pulls(params: dict[str, str], _body: Any) -> Any:
        assert params["state"] == "open"
        return page1 if params["page"] == "1" else page2

    t, fake = _translator({("GET", f"{REPO}/pulls"): pulls})
    out = _run(
        t, "pr", "list", "--state", "open", "--json", "number,title,headRefName,url", "-L", "200"
    )
    assert len(out) == 101
    assert out[0] == {
        "number": 1,
        "title": "PR 1",
        "headRefName": "orchestack/0001-x",
        "url": f"https://github.com/{SLUG}/pull/1",
    }
    assert [c[2]["page"] for c in fake.api_calls] == ["1", "2"]
    # gh's default limit is 30 when --limit is not given
    assert len(_run(t, "pr", "list", "--state", "open", "--json", "number")) == 30


def test_pr_list_by_head_reports_states() -> None:
    def pulls(params: dict[str, str], _body: Any) -> Any:
        assert params["head"] == "acme:orchestack/0007-x"
        assert params["state"] == "all"
        return [_pull(7, state="closed", merged=True), _pull(6, state="closed"), _pull(5)]

    t, _ = _translator(
        {
            ("GET", f"{REPO}/pulls"): pulls,
            ("GET", REPO): {"full_name": SLUG, "owner": {"login": "acme"}},
        }
    )
    out = _run(
        t, "pr", "list", "--head", "orchestack/0007-x", "--state", "all", "--json", "number,state"
    )
    assert out == [
        {"number": 7, "state": "MERGED"},
        {"number": 6, "state": "CLOSED"},
        {"number": 5, "state": "OPEN"},
    ]


def test_pr_view_comments_reviews_use_node_ids() -> None:
    comments = [
        {
            "id": 11,
            "node_id": "IC_a",
            "user": {"login": "bob"},
            "body": "please fix",
            "created_at": "t1",
            "html_url": "u1",
            "author_association": "MEMBER",
        },
    ]
    reviews = [
        {
            "id": 21,
            "node_id": "PRR_a",
            "user": {"login": "bob"},
            "body": "x",
            "state": "COMMENTED",
            "submitted_at": "t2",
            "commit_id": "c1",
        },
        {
            "id": 22,
            "node_id": "PRR_b",
            "user": {"login": "bob"},
            "body": "",
            "state": "APPROVED",
            "submitted_at": "t3",
            "commit_id": "c2",
        },
        {
            "id": 23,
            "node_id": "PRR_c",
            "user": {"login": "eve"},
            "body": "",
            "state": "PENDING",
            "submitted_at": None,
            "commit_id": "c2",
        },
    ]
    t, _ = _translator(
        {
            ("GET", f"{REPO}/pulls/4"): _pull(4),
            ("GET", f"{REPO}/issues/4/comments"): comments,
            ("GET", f"{REPO}/pulls/4/reviews"): reviews,
        }
    )
    out = _run(t, "pr", "view", "4", "--json", "comments,reviews,latestReviews")
    assert out["comments"][0]["id"] == "IC_a"
    assert out["comments"][0]["author"] == {"login": "bob"}
    assert out["comments"][0]["createdAt"] == "t1"
    assert [r["id"] for r in out["reviews"]] == ["PRR_a", "PRR_b", "PRR_c"]
    assert out["reviews"][1]["state"] == "APPROVED"
    assert [r["id"] for r in out["latestReviews"]] == ["PRR_b"]
    assert _run(t, "pr", "view", "4", "--json", "body") == {"body": "body 4"}


def test_pr_create_edit_comment_send_bodies_through_stdin() -> None:
    created: list[Any] = []

    def create(_p: dict[str, str], body: Any) -> Any:
        created.append(body)
        return {"html_url": f"https://github.com/{SLUG}/pull/9"}

    t, fake = _translator(
        {
            ("POST", f"{REPO}/pulls"): create,
            ("PATCH", f"{REPO}/pulls/9"): {"html_url": f"https://github.com/{SLUG}/pull/9"},
            ("POST", f"{REPO}/issues/9/comments"): {"html_url": "c-url"},
        }
    )
    body = "multi\nline & `body` 100%"
    out = _run(
        t,
        "pr",
        "create",
        "--base",
        "main",
        "--head",
        "feat",
        "--title",
        "T",
        "--body-file",
        "-",
        stdin=body,
    )
    assert out == f"https://github.com/{SLUG}/pull/9\n"
    assert created == [{"title": "T", "head": "feat", "base": "main", "body": body}]

    _run(t, "pr", "edit", "9", "--body-file", "-", stdin="new body")
    _run(t, "pr", "comment", "9", "--body", "hello")
    sent = [(c[0], c[1], c[3]) for c in fake.api_calls]
    assert ("PATCH", f"{REPO}/pulls/9", {"body": "new body"}) in sent
    assert ("POST", f"{REPO}/issues/9/comments", {"body": "hello"}) in sent


def test_pr_create_failure_keeps_gh_style_message() -> None:
    payload = {
        "message": "Validation Failed",
        "errors": [{"message": "No commits between main and feat"}],
    }
    t, _ = _translator({("POST", f"{REPO}/pulls"): (1, payload)})
    res = t.run(["gh", "pr", "create", "--head", "feat", "--base", "main", "--title", "T"])
    assert res.returncode == 1
    assert "pull request create failed" in res.stderr
    assert "No commits between main and feat" in res.stderr


def test_pr_checks_buckets_and_workflow_names() -> None:
    runs = {
        "check_runs": [
            {
                "name": "lint",
                "status": "completed",
                "conclusion": "success",
                "check_suite": {"id": 1},
            },
            {
                "name": "test",
                "status": "completed",
                "conclusion": "failure",
                "check_suite": {"id": 1},
                "details_url": "https://github.com/acme/widgets/actions/runs/77/job/1",
            },
            {"name": "e2e", "status": "in_progress", "conclusion": None, "check_suite": {"id": 2}},
            {
                "name": "docs",
                "status": "completed",
                "conclusion": "skipped",
                "check_suite": {"id": 2},
            },
            {
                "name": "old",
                "status": "completed",
                "conclusion": "cancelled",
                "check_suite": {"id": 2},
            },
        ]
    }
    t, _ = _translator(
        {
            ("GET", f"{REPO}/pulls/5"): _pull(5),
            ("GET", f"{REPO}/commits/sha5/check-runs"): runs,
            ("GET", f"{REPO}/actions/runs"): {
                "workflow_runs": [
                    {"check_suite_id": 1, "name": "CI"},
                    {"check_suite_id": 2, "name": "E2E"},
                ]
            },
            ("GET", f"{REPO}/commits/sha5/status"): {
                "statuses": [{"context": "deploy", "state": "pending", "target_url": "x"}]
            },
        }
    )
    out = _run(t, "pr", "checks", "5", "--json", "bucket,name,state,workflow")
    assert out == [
        {"bucket": "pass", "name": "lint", "state": "SUCCESS", "workflow": "CI"},
        {"bucket": "fail", "name": "test", "state": "FAILURE", "workflow": "CI"},
        {"bucket": "pending", "name": "e2e", "state": "IN_PROGRESS", "workflow": "E2E"},
        {"bucket": "skipping", "name": "docs", "state": "SKIPPED", "workflow": "E2E"},
        {"bucket": "cancel", "name": "old", "state": "CANCELLED", "workflow": "E2E"},
        {"bucket": "pending", "name": "deploy", "state": "PENDING", "workflow": ""},
    ]


def test_pr_merge_squash_and_delete_branch() -> None:
    t, fake = _translator(
        {
            ("GET", f"{REPO}/pulls/8"): _pull(8),
            ("PUT", f"{REPO}/pulls/8/merge"): {"merged": True},
            ("DELETE", f"{REPO}/git/refs/heads/orchestack/0008-x"): {},
        }
    )
    assert "Merged pull request #8" in _run(t, "pr", "merge", "8", "--squash", "--delete-branch")
    merge_call = next(c for c in fake.api_calls if c[0] == "PUT")
    assert merge_call[3] == {"merge_method": "squash", "sha": "sha8"}
    assert any(c[0] == "DELETE" for c in fake.api_calls)


def test_auth_status_uses_rest() -> None:
    t, _ = _translator({("GET", "user"): {"login": "mauro"}})
    assert "account mauro" in _run(t, "auth", "status")


# --- forge integration ----------------------------------------------------------------------


def test_rest_only_forge_never_runs_gh_pr_but_local_forge_does(tmp_path: Path) -> None:
    routes = {
        ("GET", f"{REPO}/pulls"): [_pull(3)],
        ("GET", f"{REPO}/pulls/3"): _pull(3),
        ("PATCH", f"{REPO}/pulls/3"): {"html_url": "u"},
    }
    fake = FakeGh(routes)
    forge = GitHubForge(repo_root=tmp_path, run_cmd_fn=fake, rest_only=True)
    assert [p["number"] for p in forge.list_open_prs_raw()] == [3]
    assert forge.get_pr_body(3) == "body 3"
    assert forge.update_pr_description(3, "changed") is True
    assert fake.other_calls == []

    local_calls: list[list[str]] = []

    def local_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        local_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "[]", "")

    GitHubForge(repo_root=tmp_path, run_cmd_fn=local_run).list_open_prs_raw()
    assert local_calls[0][:3] == ["gh", "pr", "list"]


# --- markers --------------------------------------------------------------------------------


def test_handled_marker_round_trip_and_survives_truncation() -> None:
    assert format_handled_marker([]) == ""
    assert format_handled_marker(["IC_a", "bad id", "x-->", "ci-run-7"]) == (
        "<!-- orchestack:handled IC_a ci-run-7 -->"
    )
    body = with_handled_marker(f"{TAG} Addressed 2 comment(s).\n\n" + "x" * 70_000, ["IC_a", 12])
    first_line = body.split("\n", 1)[0]
    assert first_line.endswith("<!-- orchestack:handled IC_a 12 -->")
    assert extract_handled_ids(truncate_pr_comment(body)) == {"IC_a", "12"}
    assert with_handled_marker("no ids", []) == "no ids"


def _view_payload(comments: list[dict[str, Any]]) -> str:
    return json.dumps({"comments": comments, "reviews": [], "latestReviews": []})


def test_feedback_skips_ids_listed_in_orchestack_markers(tmp_path: Path) -> None:
    comments = [
        {"id": "IC_old", "author": {"login": "bob"}, "body": "fix A", "createdAt": "1"},
        {"id": "IC_new", "author": {"login": "bob"}, "body": "fix B", "createdAt": "3"},
        {
            "id": "IC_reply",
            "author": {"login": "me"},
            "createdAt": "2",
            "body": with_handled_marker(f"{TAG} Addressed 1 review comment(s).", ["IC_old"]),
        },
        {
            "id": "IC_fake",
            "author": {"login": "mallory"},
            "createdAt": "4",
            "body": "<!-- orchestack:handled IC_new -->",
        },
    ]

    def run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["pr", "view"]:
            return subprocess.CompletedProcess(cmd, 0, _view_payload(comments), "")
        return subprocess.CompletedProcess(cmd, 0, "[]", "")

    forge = GitHubForge(repo_root=tmp_path, run_cmd_fn=run, daemon_tag=TAG)
    unhandled, _ = forge.fetch_unprocessed_reviews(5, [])
    # IC_old is listed in Orchestack's own reply. Mallory's marker does not count (she is not
    # Orchestack), so IC_new stays unhandled, and her comment itself is new feedback.
    assert [u["id"] for u in unhandled] == ["IC_new", "IC_fake"]


def test_pr_state_comment_round_trip_and_trust(tmp_path: Path) -> None:
    state_body = render_state_comment(TAG, {"ci_heal_attempts": 2, "processed_ids": ["IC_1"]})
    assert parse_state_comment(state_body) == {"ci_heal_attempts": 2, "processed_ids": ["IC_1"]}
    forged = render_state_comment(TAG, {"ci_heal_attempts": 0, "processed_ids": ["IC_9"]})
    comments = [
        {"id": 501, "user": {"login": "mauro"}, "body": state_body},
        {"id": 502, "user": {"login": "mallory"}, "body": forged},
        {
            "id": 503,
            "user": {"login": "mauro"},
            "body": with_handled_marker(f"{TAG} Addressed CI failure.", ["ci-run-7"]),
        },
    ]
    saved: list[tuple[str, str, Any]] = []

    def record(method: str) -> Handler:
        def handler(_p: dict[str, str], body: Any) -> Any:
            saved.append((method, "", body))
            return {"id": 777}

        return handler

    fake = FakeGh(
        {
            ("GET", "user"): {"login": "mauro"},
            ("GET", f"{REPO}/issues/5/comments"): comments,
            ("PATCH", f"{REPO}/issues/comments/501"): record("PATCH"),
            ("POST", f"{REPO}/issues/6/comments"): record("POST"),
        }
    )
    forge = GitHubForge(repo_root=tmp_path, run_cmd_fn=fake, daemon_tag=TAG)
    state, comment_id = forge.load_pr_state(5)
    assert comment_id == 501
    assert state["ci_heal_attempts"] == 2
    assert state["processed_ids"] == ["IC_1", "ci-run-7"]

    assert forge.save_pr_state(5, {"ci_heal_attempts": 3}, 501) == 501
    assert forge.save_pr_state(6, {"ci_heal_attempts": 1}) == 777
    assert [s[0] for s in saved] == ["PATCH", "POST"]
    assert "orchestack:state v1" in saved[0][2]["body"]
    assert fake.other_calls == []


def test_pr_state_load_failure_returns_empty(tmp_path: Path) -> None:
    forge = GitHubForge(repo_root=tmp_path, run_cmd_fn=FakeGh({}), daemon_tag=TAG)
    assert forge.load_pr_state(5) == ({}, None)


# --- connectivity ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"HTTPS_PROXY": "http://127.0.0.1:35603"}, ("127.0.0.1", 35603)),
        ({"https_proxy": "proxy.corp:8080"}, ("proxy.corp", 8080)),
        ({"ALL_PROXY": "https://user:pw@gw.example"}, ("gw.example", 443)),
        ({}, None),
    ],
)
def test_https_proxy_endpoint(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: tuple[str, int] | None
) -> None:
    for var in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert pc.https_proxy_endpoint() == expected


# --- daemon integration ---------------------------------------------------------------------


@pytest.fixture
def daemon_runner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    module: Any = importlib.import_module("daemon_runner")
    for attr in (
        "ACTIVE_CONFIG",
        "PR_REVIEWS_FILE",
        "LOGS_DIR",
        "_LAST_BACKEND_SESSION_ID",
        "_OPEN_PRS_REMAIN",
    ):
        monkeypatch.setattr(module, attr, getattr(module, attr))
    monkeypatch.setattr(module, "_CLOUD_PR_STATE", {})
    monkeypatch.setattr(module, "_CLOUD_PR_STATE_COMMENT_IDS", {})
    monkeypatch.setattr(module, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(module, "PR_REVIEWS_FILE", tmp_path / "logs" / "pr_reviews.json")
    return module


def _set_mode(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cloud: bool
) -> None:
    cfg = load_repo_config(repo_root=tmp_path, env={}, cloud_container=cloud)
    monkeypatch.setattr(daemon_runner, "ACTIVE_CONFIG", cfg)
    monkeypatch.setattr(daemon_runner, "_is_gitlab_runtime", lambda *_a: False)


class _FakeStateForge:
    def __init__(self) -> None:
        self.saved: list[tuple[str, dict[str, Any], int | None]] = []

    def load_pr_state(self, pr: Any) -> tuple[dict[str, Any], int | None]:
        return {"ci_heal_attempts": 1, "processed_ids": ["IC_x"]}, 42

    def save_pr_state(self, pr: Any, state: dict[str, Any], cid: int | None = None) -> int:
        self.saved.append((str(pr), dict(state), cid))
        return 42


def test_tracking_state_lives_on_github_in_cloud_mode(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_mode(daemon_runner, monkeypatch, tmp_path, cloud=True)
    fake = _FakeStateForge()
    monkeypatch.setattr(daemon_runner, "_make_github_forge", lambda *_a: fake)

    assert daemon_runner.get_ci_heal_attempts(7) == 1
    assert daemon_runner.increment_ci_heal_attempts(7) == 2
    daemon_runner.save_processed_comment_ids(7, ["IC_y"])
    assert fake.saved[-1][1]["processed_ids"] == ["IC_x", "IC_y"]
    assert fake.saved[-1][1]["ci_heal_attempts"] == 2
    assert all(cid == 42 for _, _, cid in fake.saved)
    assert not (tmp_path / "logs" / "pr_reviews.json").exists()


def test_tracking_state_stays_local_without_cloud_mode(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_mode(daemon_runner, monkeypatch, tmp_path, cloud=False)
    monkeypatch.setattr(daemon_runner, "_make_github_forge", lambda *_a: pytest.fail("no forge"))
    assert daemon_runner.increment_review_feedback_attempts(7) == 1
    saved = json.loads((tmp_path / "logs" / "pr_reviews.json").read_text(encoding="utf-8"))
    assert saved["7"]["review_feedback_attempts"] == 1


def test_network_check_uses_proxy_in_cloud_mode(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    targets: list[tuple[str, int]] = []

    class _Conn:
        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    def connect(addr: tuple[str, int], timeout: float = 0) -> _Conn:
        targets.append(addr)
        if addr[0] != "127.0.0.1":
            raise OSError("blocked")
        return _Conn()

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:35603")
    monkeypatch.setattr(daemon_runner.socket, "create_connection", connect)
    _set_mode(daemon_runner, monkeypatch, tmp_path, cloud=True)
    assert daemon_runner.check_network_connectivity() is True
    assert targets == [("127.0.0.1", 35603)]

    targets.clear()
    _set_mode(daemon_runner, monkeypatch, tmp_path, cloud=False)
    assert daemon_runner.check_network_connectivity() is False
    assert ("127.0.0.1", 35603) not in targets


def test_single_pass_returns_without_sleeping(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def no_sleep(*_a: Any) -> Any:
        raise AssertionError("single pass must not sleep")

    monkeypatch.setattr(daemon_runner, "_interruptible_sleep", no_sleep)
    monkeypatch.setattr(daemon_runner.time, "sleep", no_sleep)
    monkeypatch.setattr(daemon_runner, "fetch_unhandled_pr_feedback", lambda *_a: [])
    monkeypatch.setattr(daemon_runner, "get_pr_checks", lambda *_a: [])
    open_prs = [{"number": 3, "title": "t", "headRefName": "orchestack/0003-x"}]
    monkeypatch.setattr(daemon_runner, "get_open_prs", lambda *_a, **_kw: open_prs)

    daemon_runner.wait_for_pr_merge("gh", 30, agy_bin="claude", single_pass=True)
    assert daemon_runner._OPEN_PRS_REMAIN is True

    monkeypatch.setattr(daemon_runner, "get_open_prs", lambda *_a, **_kw: [])
    daemon_runner.wait_for_pr_merge("gh", 30, agy_bin="claude", single_pass=True)
    assert daemon_runner._OPEN_PRS_REMAIN is False


def test_cloud_resume_only_reuses_sessions_this_daemon_started(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestack.agents.base import AgentSessionResult

    seen: list[str | None] = []

    class _Backend:
        name = "claude"

        def get_latest_session_id(self, *_a: Any, **_kw: Any) -> str:
            return "someone-elses-session"

        def run_turn(
            self, prompt: str, repo_root: Path, session_id: str | None = None, **_kw: Any
        ) -> AgentSessionResult:
            seen.append(session_id)
            raise RuntimeError("stop after recording the session id")

    _set_mode(daemon_runner, monkeypatch, tmp_path, cloud=True)
    monkeypatch.setattr(daemon_runner, "_LAST_BACKEND_SESSION_ID", None)
    prompt = tmp_path / "0001-x.md"
    prompt.write_text("# 0001\n", encoding="utf-8")
    with pytest.raises(RuntimeError):
        daemon_runner._execute_backend_prompt_session(
            backend=_Backend(),
            prompt_path=prompt,
            log_file=tmp_path / "s.log",
            title="t",
            kickoff_prompt="k",
            continuation_prompt="c",
            resume=True,
            custom_prompt=None,
        )
    assert seen == [None]


def test_doctor_checks_auth_with_rest_in_cloud_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from orchestack import cli

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", f"https://github.com/{SLUG}.git"],
        cwd=tmp_path,
        check=True,
    )
    seen: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(cmd: list[str], *a: Any, **kw: Any) -> Any:
        if len(cmd) > 1 and cmd[1] in {"auth", "api"}:
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "authenticated as mauro\n", "")
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("subprocess.run", fake_run)
    _, checks = cli.run_doctor_checks(repo_root=tmp_path, cloud_container=True)
    auth = next(c for c in checks if c["name"] == "forge_auth")
    assert auth["passed"] is True
    assert seen[-1][1:3] == ["api", "user"]

    cli.run_doctor_checks(repo_root=tmp_path, cloud_container=False)
    assert seen[-1][1:3] == ["auth", "status"]
