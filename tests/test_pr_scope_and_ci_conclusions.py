# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Open-PR scoping, base mismatches (`D19`) and CI conclusions for cancelled checks (`D21`)."""

from __future__ import annotations

import importlib
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from orchestack.config import load_repo_config
from orchestack.forge.ci_checks import (
    CancelledChecksAnalysis,
    CancelledJob,
    check_bucket,
    is_ci_green,
)
from orchestack.forge.gh_rest import GhRestTranslator, MissingBaseBranchError
from orchestack.forge.github import GitHubForge
from orchestack.forge.gitlab import GitLabForge, gitlab_check_bucket

SLUG = "acme/widgets"
BRANCH = "orchestack/0003-widgets"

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
    "_OPEN_PRS_REMAIN",
    "_LAST_SESSION_TIMED_OUT",
)


def _proc(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, out, err)


@pytest.fixture(autouse=True)
def _no_orchestack_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("ORCHESTACK_"):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def daemon_runner(monkeypatch: pytest.MonkeyPatch) -> Any:
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    module: Any = importlib.import_module("daemon_runner")
    for attr in _SNAPSHOT_ATTRS:
        monkeypatch.setattr(module, attr, getattr(module, attr))
    monkeypatch.setattr(module, "_CLOUD_PR_STATE", {})
    monkeypatch.setattr(module, "_CLOUD_PR_STATE_COMMENT_IDS", {})
    monkeypatch.setattr(module, "_LOGGED_FOREIGN_PRS", set())
    return module


def _configure(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, repo: Path, cloud: bool
) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    cfg = load_repo_config(
        repo_root=repo, env={}, cloud_container=cloud, base_branch="main", agent_type="claude"
    )
    daemon_runner.configure_runtime(cfg)
    monkeypatch.setattr(daemon_runner, "_is_gitlab_runtime", lambda *_a: False)
    monkeypatch.setattr(daemon_runner, "send_notification", lambda *_a, **_kw: None)
    monkeypatch.setattr(daemon_runner, "_interruptible_sleep", lambda *_a: False)


# --- open PRs ----------------------------------------------------------------------------------


def _pr_list_runner(prs: list[dict[str, Any]]) -> Any:
    def run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[1:3] == ["pr", "list"], cmd
        assert "baseRefName" in cmd[-1]
        return _proc(0, json.dumps(prs))

    return run


def test_forge_lists_only_branch_prefix_prs_with_their_base() -> None:
    prs = [
        {"number": 3, "title": "ours", "headRefName": BRANCH, "baseRefName": "main", "url": ""},
        {"number": 9, "title": "bump", "headRefName": "dependabot/pip/x", "baseRefName": "main"},
        {"number": 11, "title": "other", "headRefName": "orchestack-old/x"},
    ]
    forge = GitHubForge(gh_bin="gh", run_cmd_fn=_pr_list_runner(prs), branch_prefix="orchestack")

    listed = forge.list_open_prs_raw()

    assert [p["number"] for p in listed] == [3]
    assert listed[0]["baseRefName"] == "main"
    assert forge.excluded_open_prs == [9, 11]


def test_unrelated_open_pr_does_not_block_the_queue(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _configure(daemon_runner, monkeypatch, tmp_path / "repo", cloud=False)
    prs = [{"number": 9, "title": "bump", "headRefName": "dependabot/x", "baseRefName": "dev"}]
    monkeypatch.setattr(daemon_runner, "run_cmd", _pr_list_runner(prs))

    def no_handling(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("an unrelated PR must get no review or CI handling")

    monkeypatch.setattr(daemon_runner, "fetch_unhandled_pr_feedback", no_handling)
    monkeypatch.setattr(daemon_runner, "get_pr_checks", no_handling)
    monkeypatch.setattr(daemon_runner, "address_ci_failure", no_handling)

    with caplog.at_level(logging.INFO):
        daemon_runner.wait_for_pr_merge("gh", 30, agy_bin="/fake/claude")
        daemon_runner.wait_for_pr_merge("gh", 30, agy_bin="/fake/claude")
        daemon_runner.enforce_orchestack_pr_bases("gh")

    assert daemon_runner._OPEN_PRS_REMAIN is False
    ignored = [r for r in caplog.records if "not on 'orchestack/' branches" in r.getMessage()]
    assert len(ignored) == 1
    assert ignored[0].levelno == logging.INFO
    assert "#9" in ignored[0].getMessage()


@pytest.mark.parametrize("cloud", [False, True])
def test_orchestack_pr_on_another_base_stops_the_run(
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    cloud: bool,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    calls: list[str] = []
    mismatched = [{"number": 5, "title": "t", "headRefName": BRANCH, "baseRefName": "feature/x"}]

    def record(name: str) -> Any:
        def _fn(*_a: Any, **_kw: Any) -> Any:
            calls.append(name)
            raise AssertionError(f"{name} must not run after a base mismatch")

        return _fn

    monkeypatch.setattr(daemon_runner, "get_gh_bin", lambda: "gh")
    monkeypatch.setattr(daemon_runner, "get_agent_bin", lambda _n: "/fake/bin/claude")
    monkeypatch.setattr(daemon_runner, "initialize_baseline_permissions", lambda: None)
    monkeypatch.setattr(daemon_runner, "get_open_prs", lambda *_a, **_kw: mismatched)
    for name in ("reconcile_startup_branch", "update_main", "setup_prompt_branch"):
        monkeypatch.setattr(daemon_runner, name, record(name))
    argv = ["daemon_runner.py", "--repo", str(repo), "--agent", "claude", "--base-branch", "main"]
    argv += ["--once", "--cloud-container"] if cloud else []
    monkeypatch.setattr(sys, "argv", argv)

    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as excinfo:
        daemon_runner.main()

    assert excinfo.value.code == 1
    assert calls == []
    message = next(r.getMessage() for r in caplog.records if "targets base" in r.getMessage())
    assert "#5" in message
    assert "'feature/x'" in message
    assert "resolved base branch is 'main'" in message


def test_base_mismatch_also_stops_the_pr_wait(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure(daemon_runner, monkeypatch, tmp_path / "repo", cloud=True)
    pr = {"number": 5, "title": "t", "headRefName": BRANCH, "baseRefName": "release"}
    monkeypatch.setattr(daemon_runner, "get_open_prs", lambda *_a, **_kw: [pr])
    monkeypatch.setattr(
        daemon_runner, "get_pr_checks", lambda *_a: pytest.fail("no CI handling on mismatch")
    )

    with pytest.raises(SystemExit):
        daemon_runner.wait_for_pr_merge("gh", 30, agy_bin=None, single_pass=True)


def test_rest_pr_create_without_base_raises() -> None:
    calls: list[list[str]] = []

    def fake(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _proc(0, "{}")

    translator = GhRestTranslator(fake, repo_root=Path("/work/widgets"))

    with pytest.raises(MissingBaseBranchError, match="--base"):
        translator.run(["gh", "pr", "create", "--head", BRANCH, "--title", "t", "--body", "b"])
    assert not any("POST" in c for c in calls)


def test_missing_base_is_reported_as_empty_not_main() -> None:
    prs = [{"number": 3, "title": "ours", "headRefName": BRANCH}]
    forge = GitHubForge(gh_bin="gh", run_cmd_fn=_pr_list_runner(prs), branch_prefix="orchestack")

    listed = forge.list_open_prs_raw()

    assert listed[0]["baseRefName"] == ""


# --- CI green rule -----------------------------------------------------------------------------


def _check(name: str, bucket: str, run: str = "100", job: str = "1") -> dict[str, Any]:
    return {
        "name": name,
        "bucket": bucket,
        "state": bucket.upper(),
        "link": f"https://github.com/{SLUG}/actions/runs/{run}/job/{job}",
    }


def test_green_needs_every_check_pass_or_skipping_and_one_pass() -> None:
    assert is_ci_green([_check("a", "pass"), _check("b", "skipping")])
    assert not is_ci_green([_check("a", "pass"), _check("b", "pass"), _check("c", "cancel")])
    assert not is_ci_green([_check("a", "skipping")])
    assert not is_ci_green([])
    assert check_bucket({"conclusion": "CANCELLED"}) == "cancel"
    assert gitlab_check_bucket("canceled") == "cancel"
    assert gitlab_check_bucket("skipped") == "skipping"


# --- GitHub cancelled-job classification ---------------------------------------------------------


class _ActionsApi:
    """Fake `gh` runner answering `gh api` paths and `gh run list`."""

    def __init__(self, api: dict[str, Any], run_list: list[dict[str, Any]] | None = None) -> None:
        self.api = api
        self.run_list = run_list or []
        self.posts: list[str] = []

    def __call__(self, cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["run", "list"]:
            return _proc(0, json.dumps(self.run_list))
        if cmd[1] != "api":
            return _proc(1, "", f"unexpected {cmd}")
        if "-X" in cmd and cmd[cmd.index("-X") + 1] == "POST":
            self.posts.append(cmd[-1])
            return _proc(0, "{}")
        payload = self.api.get(cmd[2])
        if payload is None:
            return _proc(1, "", "gh: Not Found (HTTP 404)")
        return _proc(0, payload if isinstance(payload, str) else json.dumps(payload))


def _actions_api(
    *,
    run_id: int,
    job_id: int,
    annotation: str | None,
    steps: list[dict[str, Any]],
    newer_run: bool = False,
    log: str = "",
) -> dict[str, Any]:
    repo = f"repos/{SLUG}"
    run = {"id": run_id, "head_sha": "abc123", "run_number": 7, "workflow_id": 1, "run_attempt": 1}
    runs = [run] + (
        [{"id": run_id + 1, "head_sha": "abc123", "run_number": 8, "workflow_id": 1}]
        if newer_run
        else []
    )
    job = {
        "id": job_id,
        "name": "test",
        "conclusion": "cancelled",
        "steps": steps,
        "html_url": f"https://github.com/{SLUG}/actions/runs/{run_id}/job/{job_id}",
    }
    return {
        f"{repo}/actions/runs/{run_id}": run,
        f"{repo}/actions/runs?head_sha=abc123&per_page=100": {"workflow_runs": runs},
        f"{repo}/actions/runs/{run_id}/jobs?per_page=100": {"jobs": [job]},
        f"{repo}/check-runs/{job_id}/annotations": (
            [{"message": annotation}] if annotation else []
        ),
        f"{repo}/actions/jobs/{job_id}/logs": log,
    }


_RAN_STEPS = [
    {"name": "Set up job", "status": "completed", "conclusion": "success"},
    {"name": "Run tests", "status": "completed", "conclusion": "cancelled"},
]


@pytest.mark.parametrize(
    ("annotation", "steps", "newer", "kind"),
    [
        (
            "The job was not acquired by Runner of type hosted even after multiple attempts",
            [],
            False,
            "runner_not_acquired",
        ),
        (
            "The job running on runner GitHub Actions 2 has exceeded the maximum execution "
            "time of 360 minutes.",
            _RAN_STEPS,
            False,
            "time_limit",
        ),
        (None, _RAN_STEPS, True, "superseded"),
        (None, _RAN_STEPS, False, "other"),
    ],
)
def test_github_classifies_cancelled_jobs(
    annotation: str | None, steps: list[dict[str, Any]], newer: bool, kind: str
) -> None:
    api = _ActionsApi(
        _actions_api(run_id=100, job_id=1001, annotation=annotation, steps=steps, newer_run=newer)
    )
    forge = GitHubForge(gh_bin="gh", run_cmd_fn=api, branch_prefix="orchestack")
    forge._api_slug_cache = SLUG

    analysis = forge.analyze_cancelled_checks(
        3, [_check("build", "pass"), _check("test", "cancel", "100", "1001")]
    )

    assert [(j.name, j.kind, j.run_id) for j in analysis.jobs] == [("test", kind, "100")]
    if kind == "time_limit":
        assert analysis.jobs[0].hung_step == "Run tests"


def test_github_reruns_cancelled_jobs_once_per_run() -> None:
    api = _ActionsApi({})
    forge = GitHubForge(gh_bin="gh", run_cmd_fn=api, branch_prefix="orchestack")
    forge._api_slug_cache = SLUG
    jobs = [
        CancelledJob(name="a", kind="runner_not_acquired", run_id="100", job_id="1"),
        CancelledJob(name="b", kind="runner_not_acquired", run_id="100", job_id="2"),
    ]

    assert forge.rerun_cancelled_ci(jobs) is True
    assert api.posts == [f"repos/{SLUG}/actions/runs/100/rerun-failed-jobs"]


def test_github_time_limit_run_yields_a_heal_payload_with_the_job_log() -> None:
    log = "\n".join(f"line {i}" for i in range(200)) + "\ntest_waits_forever still waiting"
    api = _ActionsApi(
        _actions_api(
            run_id=200,
            job_id=2001,
            annotation="The job has exceeded the maximum execution time of 360 minutes.",
            steps=_RAN_STEPS,
            log=log,
        ),
        run_list=[
            {
                "databaseId": 200,
                "status": "completed",
                "conclusion": "cancelled",
                "headSha": "abc123",
                "workflowName": "CI",
                "url": f"https://github.com/{SLUG}/actions/runs/200",
            }
        ],
    )
    forge = GitHubForge(gh_bin="gh", run_cmd_fn=api, branch_prefix="orchestack")
    forge._api_slug_cache = SLUG

    payload = forge.fetch_latest_failed_ci_run(BRANCH)

    assert payload is not None
    assert payload["cancel_kind"] == "time_limit"
    assert payload["hung_jobs"][0]["name"] == "test"
    assert "test_waits_forever still waiting" in payload["failed_logs"]
    assert "Run tests" in payload["failed_logs"]
    assert payload["billing_or_quota_failure"] is False


def test_github_manual_cancel_is_not_healed() -> None:
    api = _ActionsApi(
        _actions_api(run_id=300, job_id=3001, annotation=None, steps=_RAN_STEPS),
        run_list=[{"databaseId": 300, "status": "completed", "conclusion": "cancelled"}],
    )
    forge = GitHubForge(gh_bin="gh", run_cmd_fn=api, branch_prefix="orchestack")
    forge._api_slug_cache = SLUG

    assert forge.fetch_latest_failed_ci_run(BRANCH) is None


def test_gitlab_retries_a_job_that_never_got_a_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    posts: list[list[str]] = []

    def run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        posts.append(cmd)
        return _proc(0, "{}")

    forge = GitLabForge(repo_root=tmp_path, project_path="acme/widgets", run_cmd_fn=run)
    monkeypatch.setattr(forge, "get_job_trace", lambda _job_id: "")
    monkeypatch.setattr(forge, "get_mr_pipelines", lambda _pr: [])
    check = {"name": "test", "bucket": "cancel", "id": 55, "pipeline_id": 9, "sha": "abc"}

    analysis = forge.analyze_cancelled_checks(3, [check])

    assert [j.kind for j in analysis.jobs] == ["runner_not_acquired"]
    assert forge.rerun_cancelled_ci(analysis.jobs) is True
    assert posts[-1][-1] == "projects/acme%2Fwidgets/jobs/55/retry"


# --- daemon CI conclusions, in local and cloud-container mode -----------------------------------


class _CiForge:
    """Fake forge for one Orchestack PR; keeps the cloud PR-state comment in memory."""

    def __init__(self, checks: list[dict[str, Any]], jobs: dict[str, CancelledJob]) -> None:
        self.checks = checks
        self.jobs = jobs
        self.hung_run: dict[str, Any] | None = None
        self.reruns: list[list[CancelledJob]] = []
        self.comments: list[str] = []
        self.state: dict[str, Any] = {}
        self.state_comment_id: int | None = None
        self.open_passes = 0
        self.excluded_open_prs: list[int] = []

    def list_open_prs_raw(self, non_blocking: bool = False) -> list[dict[str, Any]]:
        if self.open_passes <= 0:
            return []
        self.open_passes -= 1
        return [{"number": 3, "title": "Widgets", "headRefName": BRANCH, "baseRefName": "main"}]

    def get_pr_checks(self, _pr: Any) -> list[dict[str, Any]]:
        return [dict(c) for c in self.checks]

    def analyze_cancelled_checks(
        self, _pr: Any, checks: list[dict[str, Any]]
    ) -> CancelledChecksAnalysis:
        return CancelledChecksAnalysis(
            jobs=[
                self.jobs.get(c["name"], CancelledJob(name=c["name"], kind="other"))
                for c in checks
                if check_bucket(c) == "cancel"
            ]
        )

    def rerun_cancelled_ci(self, jobs: list[CancelledJob]) -> bool:
        self.reruns.append(list(jobs))
        return True

    def post_pr_comment(self, _pr: int, body: str) -> None:
        self.comments.append(body)

    def fetch_unprocessed_reviews(
        self, _pr: int, _processed: list[str]
    ) -> tuple[list[Any], list[Any]]:
        return [], []

    def fetch_latest_failed_ci_run(self, _branch: str) -> dict[str, Any] | None:
        return dict(self.hung_run) if self.hung_run else None

    def load_pr_state(self, _pr: Any) -> tuple[dict[str, Any], int | None]:
        return dict(self.state), self.state_comment_id

    def save_pr_state(self, _pr: Any, state: dict[str, Any], _cid: int | None = None) -> int:
        self.state = dict(state)
        self.state_comment_id = 77
        return 77


class _CiHarness:
    def __init__(self, daemon_runner: Any, forge: _CiForge, cloud: bool) -> None:
        self.dr = daemon_runner
        self.forge = forge
        self.cloud = cloud
        self.green_marks: list[int] = []
        self.heals: list[dict[str, Any]] = []

    def one_pass(self) -> None:
        """One daemon pass over the PR: a fresh `--once` process in cloud mode."""
        self.forge.open_passes = 1
        if self.cloud:
            self.dr._CLOUD_PR_STATE.clear()
            self.dr._CLOUD_PR_STATE_COMMENT_IDS.clear()
            self.dr.wait_for_pr_merge("gh", 30, agy_bin="/fake/claude", single_pass=True)
        else:
            self.dr.wait_for_pr_merge("gh", 30, agy_bin="/fake/claude")


@pytest.fixture(params=[False, True], ids=["local", "cloud"])
def ci(
    request: pytest.FixtureRequest,
    daemon_runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> _CiHarness:
    cloud = bool(request.param)
    repo = tmp_path / "repo"
    _configure(daemon_runner, monkeypatch, repo, cloud=cloud)
    prompt = repo / "prompts" / "implemented" / "0003-widgets.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("# 0003 — Widgets\n", encoding="utf-8")
    forge = _CiForge([], {})
    harness = _CiHarness(daemon_runner, forge, cloud)
    monkeypatch.setattr(daemon_runner, "_make_active_forge", lambda *_a: forge)
    monkeypatch.setattr(daemon_runner, "_make_github_forge", lambda *_a: forge)
    monkeypatch.setattr(
        daemon_runner, "mark_pr_ci_green", lambda _gh, n: harness.green_marks.append(n)
    )
    monkeypatch.setattr(daemon_runner, "find_prompt_path_for_branch", lambda _b: prompt)
    monkeypatch.setattr(daemon_runner, "get_current_branch", lambda: BRANCH)

    def fake_session(**kwargs: Any) -> bool:
        harness.heals.append(kwargs)
        return False

    monkeypatch.setattr(daemon_runner, "execute_prompt_session", fake_session)
    return harness


def test_two_pass_one_cancel_is_not_green(ci: _CiHarness, caplog: pytest.LogCaptureFixture) -> None:
    ci.forge.checks = [_check("build", "pass"), _check("lint", "pass"), _check("test", "cancel")]

    with caplog.at_level(logging.INFO):
        ci.one_pass()
        ci.one_pass()

    assert ci.green_marks == []
    assert ci.heals == []
    assert ci.forge.reruns == []
    assert len(ci.forge.comments) == 1
    assert "CI cancelled" in ci.forge.comments[0]
    assert "2 pass, 0 skipping, 0 fail, 1 cancel, 0 pending" in caplog.text
    assert "CI is GREEN" not in caplog.text


def test_runner_starved_job_is_rerun_once_then_reported_blocked(ci: _CiHarness) -> None:
    ci.forge.checks = [_check("build", "pass"), _check("test", "cancel", "100", "1001")]
    ci.forge.jobs = {
        "test": CancelledJob(name="test", kind="runner_not_acquired", run_id="100", job_id="1001")
    }

    ci.one_pass()
    assert len(ci.forge.reruns) == 1
    assert ci.forge.comments == []

    # The re-run is cancelled the same way.
    ci.one_pass()
    ci.one_pass()

    assert len(ci.forge.reruns) == 1
    assert len(ci.forge.comments) == 1
    assert "CI blocked on runner capacity" in ci.forge.comments[0]
    assert ci.heals == []
    assert ci.green_marks == []
    if ci.cloud:
        processed = ci.forge.state["processed_ids"]
        assert {"ci-rerun-100", "ci-runner-blocked-100"} <= set(processed)


def test_job_cancelled_at_the_time_limit_starts_a_heal_with_its_log(ci: _CiHarness) -> None:
    ci.forge.checks = [_check("build", "pass"), _check("test", "cancel", "200", "2001")]
    ci.forge.jobs = {
        "test": CancelledJob(
            name="test", kind="time_limit", run_id="200", job_id="2001", hung_step="Run tests"
        )
    }
    ci.forge.hung_run = {
        "databaseId": 200,
        "workflowName": "CI",
        "headSha": "abc123",
        "url": f"https://github.com/{SLUG}/actions/runs/200",
        "failed_logs": "CI job 'test' hung in step 'Run tests'\ntest_waits_forever still waiting",
        "billing_or_quota_failure": False,
        "cancel_kind": "time_limit",
        "hung_jobs": [{"name": "test", "kind": "time_limit"}],
    }

    ci.one_pass()

    assert len(ci.heals) == 1
    heal = ci.heals[0]
    assert heal["session_kind"] == "ci_heal"
    assert "### The job hung" in heal["custom_prompt"]
    assert "test_waits_forever still waiting" in heal["custom_prompt"]
    assert ci.green_marks == []
    assert ci.forge.reruns == []


def test_cancel_superseded_by_a_newer_run_is_ignored(ci: _CiHarness) -> None:
    ci.forge.checks = [
        _check("build", "pass", "101"),
        _check("test", "cancel", "100", "1001"),
        _check("test", "pass", "101", "1101"),
    ]
    ci.forge.jobs = {"test": CancelledJob(name="test", kind="superseded", run_id="100")}

    ci.one_pass()

    assert ci.green_marks == [3]
    assert ci.forge.reruns == []
    assert ci.forge.comments == []
    assert ci.heals == []


def test_all_pass_is_still_green(ci: _CiHarness) -> None:
    ci.forge.checks = [_check("build", "pass"), _check("docs", "skipping"), _check("test", "pass")]

    ci.one_pass()

    assert ci.green_marks == [3]
    assert ci.forge.comments == []
