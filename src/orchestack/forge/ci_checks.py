# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""CI check buckets, the "green" rule, and cancelled-job classification (`D21`).

`gh pr checks` sorts every check into one of five buckets: `pass`, `skipping`, `fail`,
`pending` and `cancel`. CI is green only when every check is `pass` or `skipping` and at least
one is `pass`: a cancelled check never counts as green, because a job that never acquired a
runner, or that hung until GitHub killed it, proved nothing.

Cancelled jobs are classified so the daemon can act on them:

- `runner_not_acquired`: no step ran, or an annotation says the job "was not acquired by
  Runner". An infrastructure problem: re-run once, then report CI as blocked.
- `time_limit`: an annotation says the job "exceeded the maximum execution time". A job that
  exceeds `timeout-minutes` (including the 360-minute default) ends `cancelled`, not
  `timed_out`, so it is treated as a failure and healed.
- `superseded`: a newer run exists for the same head SHA, or a concurrency group cancelled
  the run. Ignored: the newer run is judged instead.
- `other`: anything else, for example a manual cancel. Reported once, never healed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

CancelKind = Literal["runner_not_acquired", "time_limit", "superseded", "other"]

GREEN_BUCKETS: frozenset[str] = frozenset({"pass", "skipping"})
BUCKET_ORDER: tuple[str, ...] = ("pass", "skipping", "fail", "cancel", "pending")

# Conclusions/states mapped to `gh pr checks` buckets (pkg/cmd/pr/checks).
_STATE_BUCKETS: dict[str, str] = {
    "SUCCESS": "pass",
    "PASSED": "pass",
    "SKIPPED": "skipping",
    "NEUTRAL": "skipping",
    "CANCELLED": "cancel",
    "CANCELED": "cancel",
    "ERROR": "fail",
    "FAILURE": "fail",
    "FAILED": "fail",
    "TIMED_OUT": "fail",
    "ACTION_REQUIRED": "fail",
    "STARTUP_FAILURE": "fail",
}

RUNNER_NOT_ACQUIRED_PATTERNS: tuple[str, ...] = (
    "was not acquired by runner",
    "not acquired by runner",
)
TIME_LIMIT_PATTERNS: tuple[str, ...] = (
    "exceeded the maximum execution time",
    "execution took longer than",
    "job_execution_timeout",
)
CONCURRENCY_CANCEL_PATTERNS: tuple[str, ...] = (
    "higher priority waiting request",
    "canceling since a higher priority",
    "cancelled by a concurrency group",
)

_RUN_JOB_URL_RE = re.compile(r"/actions/runs/(\d+)(?:/attempts/\d+)?/job(?:s)?/(\d+)")
_RUN_URL_RE = re.compile(r"/actions/runs/(\d+)")


def check_bucket(check: Mapping[str, Any]) -> str:
    """Return the `gh pr checks` bucket of a raw check, deriving it from its state if absent."""
    bucket = str(check.get("bucket") or "").strip().lower()
    if bucket:
        return bucket
    for key in ("conclusion", "state", "status"):
        raw = str(check.get(key) or "").strip().upper()
        if raw in _STATE_BUCKETS:
            return _STATE_BUCKETS[raw]
    return "pending"


def summarize_check_buckets(checks: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Count checks per bucket, always including the five standard buckets."""
    counts: dict[str, int] = dict.fromkeys(BUCKET_ORDER, 0)
    for check in checks:
        bucket = check_bucket(check)
        counts[bucket] = counts.get(bucket, 0) + 1
    return counts


def format_bucket_counts(counts: Mapping[str, int]) -> str:
    """Render bucket counts for a log line, for example `2 pass, 0 skipping, 1 cancel`."""
    ordered = [b for b in BUCKET_ORDER if b in counts] + [
        b for b in counts if b not in BUCKET_ORDER
    ]
    return ", ".join(f"{counts[b]} {b}" for b in ordered)


def is_ci_green(checks: Sequence[Mapping[str, Any]]) -> bool:
    """True only when every check is `pass`/`skipping` and at least one is `pass` (`D21`)."""
    if not checks:
        return False
    buckets = [check_bucket(c) for c in checks]
    return all(b in GREEN_BUCKETS for b in buckets) and "pass" in buckets


def parse_actions_ids(url: str) -> tuple[str | None, str | None]:
    """Return `(run_id, job_id)` from a GitHub Actions check link (either may be None)."""
    match = _RUN_JOB_URL_RE.search(url or "")
    if match:
        return match.group(1), match.group(2)
    run_match = _RUN_URL_RE.search(url or "")
    return (run_match.group(1) if run_match else None), None


def _matches(texts: Iterable[str], patterns: Iterable[str]) -> bool:
    lowered = [t.lower() for t in texts if t]
    return any(p in t for t in lowered for p in patterns)


def classify_cancelled_job(
    *,
    annotations: Sequence[str],
    steps_ran: bool,
    newer_run_exists: bool = False,
) -> CancelKind:
    """Classify one cancelled job from its annotations, its steps and the run's successors."""
    if newer_run_exists or _matches(annotations, CONCURRENCY_CANCEL_PATTERNS):
        return "superseded"
    if _matches(annotations, RUNNER_NOT_ACQUIRED_PATTERNS):
        return "runner_not_acquired"
    if _matches(annotations, TIME_LIMIT_PATTERNS):
        return "time_limit"
    if not steps_ran:
        return "runner_not_acquired"
    return "other"


def steps_ran(steps: Sequence[Mapping[str, Any]] | None) -> bool:
    """True when at least one job step started (GitHub `steps[]` or a GitLab `started_at`)."""
    for step in steps or ():
        if str(step.get("conclusion") or "").lower() == "skipped":
            continue
        status = str(step.get("status") or "").lower()
        if status in {"in_progress", "completed"} or step.get("started_at"):
            return True
    return False


def hung_step_name(steps: Sequence[Mapping[str, Any]] | None) -> str | None:
    """Name the step that was running, or last ran, when a job was cancelled."""
    if not steps:
        return None
    candidate: str | None = None
    for step in steps:
        conclusion = str(step.get("conclusion") or "").lower()
        status = str(step.get("status") or "").lower()
        if conclusion == "cancelled" or status == "in_progress":
            return str(step.get("name") or "") or None
        if conclusion not in {"", "skipped"}:
            candidate = str(step.get("name") or "") or candidate
    return candidate


@dataclass
class CancelledJob:
    """One cancelled CI job and how Orchestack classified it (`D21`)."""

    name: str
    kind: CancelKind
    run_id: str = ""
    job_id: str = ""
    head_sha: str = ""
    run_attempt: int = 1
    annotations: list[str] = field(default_factory=list)
    hung_step: str | None = None
    url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "run_id": self.run_id,
            "job_id": self.job_id,
            "head_sha": self.head_sha,
            "run_attempt": self.run_attempt,
            "annotations": list(self.annotations),
            "hung_step": self.hung_step,
            "url": self.url,
        }


@dataclass
class CancelledChecksAnalysis:
    """Classification of every cancelled check on a pull/merge request (`D21`)."""

    jobs: list[CancelledJob] = field(default_factory=list)

    def of_kind(self, kind: CancelKind) -> list[CancelledJob]:
        return [j for j in self.jobs if j.kind == kind]

    @property
    def superseded_names(self) -> set[str]:
        return {j.name for j in self.of_kind("superseded")}

    @property
    def run_ids(self) -> list[str]:
        return list(dict.fromkeys(j.run_id for j in self.jobs if j.run_id))


def format_hung_job_note(job: CancelledJob, *, log_tail: str = "") -> str:
    """Explain, for a CI-heal prompt, that `job` hung until the CI time limit killed it."""
    step = f" in step '{job.hung_step}'" if job.hung_step else ""
    lines = [
        f"CI job '{job.name}' did not fail on its own: it hung{step} until the CI provider "
        "killed it at the maximum execution time (the run was cancelled, not failed).",
        "Find what blocks or loops (a test waiting forever, a deadlock, a prompt for input, "
        "a server never shut down) and fix it so the job finishes well within the limit.",
    ]
    if job.annotations:
        lines.append("Annotations: " + " | ".join(job.annotations))
    if log_tail.strip():
        lines.append(f"Last output of the step that hung:\n{log_tail.strip()}")
    return "\n".join(lines)


def tail_lines(text: str, count: int = 120) -> str:
    """Return the last `count` lines of `text`."""
    lines = (text or "").splitlines()
    return "\n".join(lines[-count:])
