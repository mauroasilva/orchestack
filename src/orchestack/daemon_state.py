# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Versioned `.daemon/session_state.json` (`v2`), auto-migration, and cache-aware routing."""

from __future__ import annotations

import datetime
import json
import logging
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from orchestack import DAEMON_STATE_SCHEMA_VERSION, ORCHESTACK_VERSION
from orchestack.agents.antigravity import (
    extract_conversation_turn_metrics,
    parse_iso_timestamp,
    sanitize_agy_settings_file,
)
from orchestack.git_hygiene import (
    ensure_git_info_exclude,
    find_tracked_runtime_paths,
)
from orchestack.telemetry.reporter import (
    PhaseImplementationStats,
    SessionTelemetry,
    build_canonical_slug_map,
    calculate_token_cost,
    parse_existing_implementation_stats,
    render_implementation_stats_markdown,
)

logger = logging.getLogger("orchestack.daemon_state")

KV_CACHE_TTL_SECONDS = 300
PROMPT_CACHE_TTL_SECONDS = KV_CACHE_TTL_SECONDS
MAX_CONVERSATION_STEPS = 160
MAX_RESUME_CONTEXT_TOKENS = 350_000
MAX_CONVERSATION_CONTEXT_TOKENS = MAX_RESUME_CONTEXT_TOKENS
COLD_REPREFILL_CONTEXT_TOKENS = 120_000
HEAL_EFFORT = "medium"
HEAL_ESCALATED_EFFORT = "high"

ConversationKind = Literal["initial", "dod_retry", "ci_heal", "review", "review_feedback"]
EndedReason = Literal[
    "completed",
    "permission_denied",
    "dod_failed",
    "ci_failed",
    "context_limit",
    "aborted",
    "timed_out",
]
RouteReason = Literal[
    "no_prior_conversation",
    "warm_lean",
    "cold_lean",
    "cold_cache",
    "max_steps",
    "max_context_tokens",
]

_VALID_KINDS: frozenset[str] = frozenset(
    {"initial", "dod_retry", "ci_heal", "review", "review_feedback"}
)
_VALID_ENDED_REASONS: frozenset[str] = frozenset(
    {
        "completed",
        "permission_denied",
        "dod_failed",
        "ci_failed",
        "context_limit",
        "aborted",
        "timed_out",
    }
)
_HEAL_CONVERSATION_KINDS: frozenset[str] = frozenset(
    {"dod_retry", "ci_heal", "review", "review_feedback"}
)


def _utc_iso(dt: datetime.datetime | float | None = None) -> str:
    if dt is None:
        target = datetime.datetime.now(datetime.UTC)
    elif isinstance(dt, (int, float)):
        target = datetime.datetime.fromtimestamp(float(dt), tz=datetime.UTC)
    else:
        target = dt.astimezone(datetime.UTC) if dt.tzinfo else dt.replace(tzinfo=datetime.UTC)
    return target.strftime("%Y-%m-%dT%H:%M:%SZ")


def _coerce_kind(raw: Any, default: ConversationKind = "initial") -> ConversationKind:
    s = str(raw or "").strip().lower()
    if s in _VALID_KINDS:
        return cast(ConversationKind, s)
    return default


def _clean_optional_str(raw: Any) -> str | None:
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


_PLACEHOLDER_MODELS: frozenset[str] = frozenset({"<synthetic>"})


def clean_model_labels(raw: str | None) -> list[str]:
    """Split a comma-joined model label and drop placeholders (`D20`).

    `<synthetic>` (Claude's label for locally generated messages) is always dropped; the bare
    `gemini` placeholder is dropped when a real model name is also present.
    """
    parts = [p.strip() for p in str(raw or "").split(",") if p.strip()]
    parts = [p for p in parts if p not in _PLACEHOLDER_MODELS]
    if any(p != "gemini" for p in parts):
        parts = [p for p in parts if p != "gemini"]
    return list(dict.fromkeys(parts))


def infer_backend_from_models(models: list[str], default: str = "agy") -> str:
    """`claude` when every model is a `claude-*` model, else `default` (`D20`)."""
    if models and all(m.startswith("claude-") for m in models):
        return "claude"
    return default


def _coerce_ended_reason(raw: Any, default: EndedReason = "completed") -> EndedReason:
    s = str(raw or "").strip().lower()
    if s in _VALID_ENDED_REASONS:
        return cast(EndedReason, s)
    return default


@dataclass
class BilledUsage:
    """Cumulative billed token usage, active duration, and USD cost for a conversation."""

    input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    duration_seconds: float = 0.0
    cost_usd: float = 0.0

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_write_tokens
            + self.cache_read_tokens
            + self.output_tokens
        )

    def add(self, other: BilledUsage) -> BilledUsage:
        return BilledUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            duration_seconds=round(self.duration_seconds + other.duration_seconds, 1),
            cost_usd=round(self.cost_usd + other.cost_usd, 4),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": int(self.input_tokens),
            "cache_write_tokens": int(self.cache_write_tokens),
            "cache_read_tokens": int(self.cache_read_tokens),
            "output_tokens": int(self.output_tokens),
            "duration_seconds": round(float(self.duration_seconds), 1),
            "cost_usd": round(float(self.cost_usd), 4),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> BilledUsage:
        if not isinstance(raw, Mapping):
            return cls()
        return cls(
            input_tokens=int(raw.get("input_tokens") or 0),
            cache_write_tokens=int(raw.get("cache_write_tokens") or 0),
            cache_read_tokens=int(raw.get("cache_read_tokens") or 0),
            output_tokens=int(raw.get("output_tokens") or 0),
            duration_seconds=float(raw.get("duration_seconds") or 0.0),
            cost_usd=float(raw.get("cost_usd") or 0.0),
        )


@dataclass
class ConversationRecord:
    """Per-`conversation_id` live routing state and cumulative billed usage."""

    conversation_id: str
    kind: ConversationKind = "initial"
    ended_reason: EndedReason = "completed"
    started_at: str = ""
    last_active_at: str = ""
    steps: int = 0
    current_context_tokens: int = 0
    billed_usage: BilledUsage = field(default_factory=BilledUsage)
    model: str = "gemini"
    backend: str = "agy"

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "kind": self.kind,
            "ended_reason": self.ended_reason,
            "started_at": self.started_at,
            "last_active_at": self.last_active_at,
            "steps": int(self.steps),
            "current_context_tokens": int(self.current_context_tokens),
            "billed_usage": self.billed_usage.to_dict(),
            "model": self.model,
            "backend": self.backend,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ConversationRecord:
        cid = str(raw.get("conversation_id") or "").strip()
        started = str(raw.get("started_at") or "")
        last_active = str(raw.get("last_active_at") or started)
        return cls(
            conversation_id=cid,
            kind=_coerce_kind(raw.get("kind"), "initial"),
            ended_reason=_coerce_ended_reason(raw.get("ended_reason"), "completed"),
            started_at=started,
            last_active_at=last_active,
            steps=int(raw.get("steps") or 0),
            current_context_tokens=int(raw.get("current_context_tokens") or 0),
            billed_usage=BilledUsage.from_dict(
                raw.get("billed_usage") if isinstance(raw.get("billed_usage"), Mapping) else None
            ),
            model=str(raw.get("model") or "gemini"),
            backend=str(raw.get("backend") or "agy"),
        )


@dataclass
class PromptSessionRecord:
    """Phase-level aggregated telemetry and per-conversation records for a single prompt slug."""

    prompt_slug: str
    prompt_name: str
    repo_root: str
    latest_conversation_id: str | None = None
    stats_synced_to_default_branch: bool = False
    conversations: list[ConversationRecord] = field(default_factory=list)
    fix_attempts: list[dict[str, Any]] = field(default_factory=list)
    updated_at: str = ""
    # Session stopped at the session time limit; the next pass resumes it (D22).
    timed_out_session_id: str | None = None
    timed_out_backend: str | None = None

    def get_latest_record(self) -> ConversationRecord | None:
        """Return ONLY the record matching `latest_conversation_id` (never stale older sessions)."""
        if not self.latest_conversation_id:
            return None
        for rec in reversed(self.conversations):
            if rec.conversation_id == self.latest_conversation_id:
                return rec
        return None

    def total_billed_usage(self) -> BilledUsage:
        total = BilledUsage()
        for rec in self.conversations:
            total = total.add(rec.billed_usage)
        return total

    def total_steps(self) -> int:
        return sum(rec.steps for rec in self.conversations)

    def models_used(self) -> list[str]:
        models = [rec.model for rec in self.conversations if rec.model and rec.model.strip()]
        return list(dict.fromkeys(models)) or ["unknown"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_name": self.prompt_name,
            "repo_root": self.repo_root,
            "latest_conversation_id": self.latest_conversation_id,
            "conversation_id": self.latest_conversation_id,
            "stats_synced_to_default_branch": bool(self.stats_synced_to_default_branch),
            "updated_at": self.updated_at,
            "conversations": [c.to_dict() for c in self.conversations],
            "fix_attempts": list(self.fix_attempts),
            "timed_out_session_id": self.timed_out_session_id,
            "timed_out_backend": self.timed_out_backend,
        }

    @classmethod
    def from_dict(cls, prompt_slug: str, raw: Mapping[str, Any]) -> PromptSessionRecord:
        latest_raw = raw.get("latest_conversation_id") or raw.get("conversation_id")
        latest_id = (
            str(latest_raw).strip() if isinstance(latest_raw, str) and latest_raw.strip() else None
        )
        convs: list[ConversationRecord] = []
        raw_convs = raw.get("conversations")
        if isinstance(raw_convs, list):
            for item in raw_convs:
                if isinstance(item, Mapping) and item.get("conversation_id"):
                    convs.append(ConversationRecord.from_dict(item))
        elif latest_id:
            ts = str(raw.get("updated_at") or _utc_iso())
            convs.append(
                ConversationRecord(
                    conversation_id=latest_id,
                    kind="initial",
                    started_at=ts,
                    last_active_at=ts,
                )
            )
        if latest_id is None and convs:
            latest_id = convs[-1].conversation_id

        raw_fixes = raw.get("fix_attempts")
        fixes = (
            [dict(f) for f in raw_fixes if isinstance(f, Mapping)]
            if isinstance(raw_fixes, list)
            else []
        )

        return cls(
            prompt_slug=prompt_slug,
            prompt_name=str(raw.get("prompt_name") or f"{prompt_slug}.md"),
            repo_root=str(raw.get("repo_root") or ""),
            latest_conversation_id=latest_id,
            stats_synced_to_default_branch=bool(raw.get("stats_synced_to_default_branch", False)),
            conversations=convs,
            fix_attempts=fixes,
            updated_at=str(raw.get("updated_at") or ""),
            timed_out_session_id=_clean_optional_str(raw.get("timed_out_session_id")),
            timed_out_backend=_clean_optional_str(raw.get("timed_out_backend")),
        )


@dataclass
class DaemonSessionState:
    """Top-level `.daemon/session_state.json` (`v2`) model."""

    schema_version: int = DAEMON_STATE_SCHEMA_VERSION
    orchestack_version: str = ORCHESTACK_VERSION
    migrated_from_schema_version: int | None = None
    migrated_at: str | None = None
    repo_root: str = ""
    active_session_id: str | None = None
    pending_git_index_cleanup: bool = False
    pending_git_index_cleanup_paths: list[str] = field(default_factory=list)
    sessions_by_prompt: dict[str, PromptSessionRecord] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "orchestack_version": self.orchestack_version,
            "migrated_from_schema_version": self.migrated_from_schema_version,
            "migrated_at": self.migrated_at,
            "repo_root": self.repo_root,
            "active_session_id": self.active_session_id,
            "pending_git_index_cleanup": bool(self.pending_git_index_cleanup),
            "pending_git_index_cleanup_paths": list(self.pending_git_index_cleanup_paths),
            "sessions_by_prompt": {
                slug: rec.to_dict() for slug, rec in sorted(self.sessions_by_prompt.items())
            },
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DaemonSessionState:
        raw_schema = raw.get("schema_version")
        schema_ver = int(raw_schema) if isinstance(raw_schema, int) else 1
        mig_from_raw = raw.get("migrated_from_schema_version")
        mig_from = int(mig_from_raw) if isinstance(mig_from_raw, int) else None
        mig_at_raw = raw.get("migrated_at")
        mig_at = str(mig_at_raw) if isinstance(mig_at_raw, str) and mig_at_raw else None
        active_raw = raw.get("active_session_id")
        active_id = (
            str(active_raw).strip() if isinstance(active_raw, str) and active_raw.strip() else None
        )

        sessions: dict[str, PromptSessionRecord] = {}
        raw_sessions = raw.get("sessions_by_prompt")
        if isinstance(raw_sessions, Mapping):
            for slug, val in raw_sessions.items():
                if isinstance(val, Mapping):
                    sessions[str(slug)] = PromptSessionRecord.from_dict(str(slug), val)

        raw_cleanup_paths = raw.get("pending_git_index_cleanup_paths")
        cleanup_paths = (
            [str(p) for p in raw_cleanup_paths if str(p).strip()]
            if isinstance(raw_cleanup_paths, list)
            else []
        )

        return cls(
            schema_version=schema_ver,
            orchestack_version=str(raw.get("orchestack_version") or ORCHESTACK_VERSION),
            migrated_from_schema_version=mig_from,
            migrated_at=mig_at,
            repo_root=str(raw.get("repo_root") or ""),
            active_session_id=active_id,
            pending_git_index_cleanup=bool(raw.get("pending_git_index_cleanup", False)),
            pending_git_index_cleanup_paths=cleanup_paths,
            sessions_by_prompt=sessions,
        )


@dataclass(frozen=True)
class ConversationRouteDecision:
    """Routing decision for whether to resume `-r <latest>` or launch a fresh fix session."""

    resume: bool
    conversation_id: str | None
    reason: RouteReason
    elapsed_seconds: float | None = None
    steps: int = 0
    current_context_tokens: int = 0


@dataclass
class MigrationSummary:
    """Summary of an atomic `v1 -> v2` repository state auto-migration."""

    migrated: bool
    old_schema_version: int
    new_schema_version: int
    backup_path: Path | None = None
    migrated_prompts: list[str] = field(default_factory=list)
    backfilled_prompts: list[str] = field(default_factory=list)
    git_exclude_updated: bool = False
    pending_git_index_cleanup: bool = False
    tracked_runtime_paths: list[str] = field(default_factory=list)
    pruned_settings_rules: int = 0


def load_daemon_session_state(session_state_file: Path) -> DaemonSessionState:
    """Load `DaemonSessionState` from `.daemon/session_state.json` (defaulting if absent)."""
    if not session_state_file.is_file():
        return DaemonSessionState()
    try:
        raw = json.loads(session_state_file.read_text(encoding="utf-8"))
        if isinstance(raw, Mapping):
            return DaemonSessionState.from_dict(raw)
    except Exception as exc:
        logger.warning("Failed reading %s: %s", session_state_file, exc)
    return DaemonSessionState()


def save_daemon_session_state(session_state_file: Path, state: DaemonSessionState) -> None:
    """Persist `DaemonSessionState` atomically via temporary sibling file and `Path.replace()`."""
    state.schema_version = DAEMON_STATE_SCHEMA_VERSION
    state.orchestack_version = ORCHESTACK_VERSION
    session_state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = session_state_file.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(state.to_dict(), indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    tmp_path.replace(session_state_file)


def _load_metrics_by_slug(
    metrics_file: Path,
    slug_map: Mapping[str, str],
) -> dict[str, list[dict[str, Any]]]:
    """Group historical `logs/daemon_metrics.jsonl` records by canonical prompt slug."""
    if not metrics_file.is_file():
        return {}
    by_slug_and_sid: dict[str, dict[str, dict[str, Any]]] = {}
    try:
        lines = metrics_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            rec = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict) or not rec.get("prompt_slug"):
            continue

        raw_slug = str(rec["prompt_slug"]).strip().removesuffix("-impl")
        m_num = re.match(r"^(\d{4})", raw_slug)
        pnum = m_num.group(1) if m_num else None
        canonical_slug = slug_map.get(pnum, raw_slug) if pnum else raw_slug
        sid = str(
            rec.get("session_id") or rec.get("conv_id") or f"metrics-{canonical_slug}-{idx}"
        ).strip()

        in_tok = int(rec.get("input_tokens") or rec.get("input_tokens_estimate") or 0)
        cw_tok = int(rec.get("cache_write_tokens") or rec.get("cache_creation_input_tokens") or 0)
        cr_tok = int(
            rec.get("cache_read_tokens")
            or rec.get("cached_input_tokens")
            or rec.get("cache_read_input_tokens")
            or 0
        )
        out_tok = int(rec.get("output_tokens") or rec.get("output_tokens_estimate") or 0)
        steps = int(rec.get("total_steps") or rec.get("steps") or 0)
        dur = float(rec.get("session_duration_seconds") or rec.get("duration_seconds") or 0.0)
        # A record without a backend keeps it empty, so the migration can infer it from the
        # models (`D20`); `agy` is only the pricing default.
        recorded_backend = str(rec.get("backend") or rec.get("agent") or "").strip()
        backend = recorded_backend or infer_backend_from_models(
            clean_model_labels(str(rec.get("model") or "")), default="agy"
        )
        model = str(rec.get("model") or ("gemini" if backend == "agy" else backend))
        raw_cost = float(rec.get("estimated_cost_usd") or rec.get("cost_usd") or 0.0)
        cost = (
            raw_cost
            if raw_cost > 0.0
            else calculate_token_cost(
                model,
                backend=backend,
                input_tokens=in_tok,
                cache_write_tokens=cw_tok,
                cache_read_tokens=cr_tok,
                output_tokens=out_tok,
            )
        )
        ts = str(rec.get("timestamp") or "")

        bucket = by_slug_and_sid.setdefault(canonical_slug, {})
        prev = bucket.get(sid)
        tot_now = in_tok + cw_tok + cr_tok + out_tok
        tot_prev = int(prev.get("_tot", 0)) if prev else -1
        if prev is None or tot_now >= tot_prev:
            bucket[sid] = {
                "session_id": sid,
                "steps": max(steps, int(prev.get("steps", 0)) if prev else 0),
                "input_tokens": in_tok,
                "cache_write_tokens": cw_tok,
                "cache_read_tokens": cr_tok,
                "output_tokens": out_tok,
                "duration_seconds": max(
                    dur, float(prev.get("duration_seconds", 0.0)) if prev else 0.0
                ),
                "cost_usd": round(cost, 4),
                "model": model,
                "backend": recorded_backend,
                "timestamp": ts or (str(prev.get("timestamp") or "") if prev else ""),
                "_tot": tot_now,
            }

    return {slug: list(smap.values()) for slug, smap in by_slug_and_sid.items()}


def _backfill_usage_with_stats_row(
    convs: list[ConversationRecord],
    stats_row: PhaseImplementationStats | None,
) -> bool:
    """Reconcile `convs` against `stats_row` so zero historical telemetry is lost.

    Returns `stats_synced` (`True` when `stats_row` exists and already covers `convs`).
    """
    if stats_row is None:
        total = BilledUsage()
        for c in convs:
            total = total.add(c.billed_usage)
        return total.total_tokens == 0 and total.duration_seconds == 0.0 and total.cost_usd == 0.0

    current_sum = BilledUsage()
    for c in convs:
        current_sum = current_sum.add(c.billed_usage)

    stat_in = stats_row.input_tokens
    stat_cw = stats_row.cache_write_tokens
    stat_cr = stats_row.cache_read_tokens
    stat_out = stats_row.output_tokens
    if (
        stat_in == 0
        and stat_cw == 0
        and stat_cr == 0
        and stat_out == 0
        and stats_row.total_tokens > 0
    ):
        stat_in = stats_row.total_tokens

    delta_in = max(0, stat_in - current_sum.input_tokens)
    delta_cw = max(0, stat_cw - current_sum.cache_write_tokens)
    delta_cr = max(0, stat_cr - current_sum.cache_read_tokens)
    delta_out = max(0, stat_out - current_sum.output_tokens)
    delta_dur = max(0.0, round(stats_row.duration_seconds - current_sum.duration_seconds, 1))
    delta_cost = max(0.0, round(stats_row.estimated_cost_usd - current_sum.cost_usd, 4))

    if convs and (
        delta_in > 0
        or delta_cw > 0
        or delta_cr > 0
        or delta_out > 0
        or delta_dur > 0.0
        or delta_cost > 0.0
    ):
        primary = convs[0]
        primary.billed_usage = primary.billed_usage.add(
            BilledUsage(
                input_tokens=delta_in,
                cache_write_tokens=delta_cw,
                cache_read_tokens=delta_cr,
                output_tokens=delta_out,
                duration_seconds=delta_dur,
                cost_usd=delta_cost,
            )
        )
        if stats_row.model and (not primary.model or primary.model == "gemini"):
            primary.model = stats_row.model

    after_sum = BilledUsage()
    for c in convs:
        after_sum = after_sum.add(c.billed_usage)

    exceeds_stats = after_sum.total_tokens > stats_row.total_tokens or round(
        after_sum.cost_usd, 2
    ) > round(stats_row.estimated_cost_usd, 2)
    return not exceeds_stats


def _relabel_migrated_conversations(convs: list[ConversationRecord]) -> None:
    """Fix the model and backend labels of v1 conversations; usage is left as recorded (`D20`).

    v1 rows carry a comma-joined model label such as `claude-opus-5-5, <synthetic>, gemini`
    and no backend: a conversation whose models are all `claude-*` is a Claude conversation.
    """
    for conv in convs:
        models = clean_model_labels(conv.model)
        conv.model = ", ".join(models) if models else "unknown"
        if not conv.backend:
            conv.backend = infer_backend_from_models(models, default="agy")


def ensure_repo_migrated(
    repo_root: Path,
    *,
    session_state_file: Path | None = None,
    agy_settings_file: Path | None = None,
    stats_file: Path | None = None,
    metrics_file: Path | None = None,
    now: datetime.datetime | float | None = None,
) -> MigrationSummary:
    """Inspect `.daemon/session_state.json` and run atomic, idempotent `v1 -> v2` migration."""
    resolved_root = repo_root.resolve()
    state_path = (
        resolved_root / ".daemon" / "session_state.json"
        if session_state_file is None
        else session_state_file
    )
    settings_path = (
        resolved_root / ".daemon" / "agy-settings.json"
        if agy_settings_file is None
        else agy_settings_file
    )
    stats_path = (
        resolved_root / "docs" / "IMPLEMENTATION_STATS.md" if stats_file is None else stats_file
    )
    metrics_path = (
        resolved_root / "logs" / "daemon_metrics.jsonl" if metrics_file is None else metrics_file
    )

    now_iso = _utc_iso(now)
    git_exclude_updated = ensure_git_info_exclude(resolved_root)
    tracked_runtime = find_tracked_runtime_paths(resolved_root)

    raw_bytes: bytes | None = None
    raw_dict: dict[str, Any] = {}
    state_exists = state_path.is_file()
    if state_exists:
        try:
            raw_bytes = state_path.read_bytes()
            loaded = json.loads(raw_bytes.decode("utf-8", errors="replace"))
            if isinstance(loaded, dict):
                raw_dict = loaded
        except Exception as exc:
            logger.warning("Could not parse %s during migration check: %s", state_path, exc)

    if state_exists:
        raw_schema = raw_dict.get("schema_version")
        old_version = int(raw_schema) if isinstance(raw_schema, int) else 1
    else:
        has_legacy_artifacts = (
            settings_path.is_file()
            or metrics_path.is_file()
            or bool(tracked_runtime)
            or bool(parse_existing_implementation_stats(stats_path))
        )
        old_version = 1 if has_legacy_artifacts else DAEMON_STATE_SCHEMA_VERSION

    if old_version >= DAEMON_STATE_SCHEMA_VERSION:
        pruned_count = sanitize_agy_settings_file(
            settings_path,
            repo_root=resolved_root,
            isolate_repo=True,
        )
        if state_exists and raw_dict.get("orchestack_version") != ORCHESTACK_VERSION:
            existing_state = DaemonSessionState.from_dict(raw_dict)
            if tracked_runtime and not existing_state.pending_git_index_cleanup:
                existing_state.pending_git_index_cleanup = True
                existing_state.pending_git_index_cleanup_paths = tracked_runtime
            save_daemon_session_state(state_path, existing_state)
        return MigrationSummary(
            migrated=False,
            old_schema_version=old_version,
            new_schema_version=old_version,
            backup_path=None,
            git_exclude_updated=git_exclude_updated,
            pending_git_index_cleanup=bool(raw_dict.get("pending_git_index_cleanup"))
            or bool(tracked_runtime),
            tracked_runtime_paths=tracked_runtime,
            pruned_settings_rules=pruned_count,
        )

    # 0. Write backup before mutating existing session_state.json
    backup_path: Path | None = None
    if state_exists and raw_bytes is not None:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        primary_bak = state_path.parent / f"session_state.v{old_version}.bak.json"
        if primary_bak.exists():
            compact_ts = now_iso.replace("-", "").replace(":", "")
            backup_path = state_path.parent / f"session_state.v{old_version}.{compact_ts}.bak.json"
        else:
            backup_path = primary_bak
        backup_path.write_bytes(raw_bytes)

    # 1. Convert v1 sessions_by_prompt and backfill from IMPLEMENTATION_STATS + daemon_metrics
    slug_map = build_canonical_slug_map(resolved_root)
    existing_stats = parse_existing_implementation_stats(stats_path)
    stats_by_slug: dict[str, PhaseImplementationStats] = {}
    for pnum, stat in existing_stats.items():
        c_slug = slug_map.get(pnum, stat.phase_slug)
        stats_by_slug[c_slug] = stat

    metrics_by_slug = _load_metrics_by_slug(metrics_path, slug_map)
    raw_v1_sessions = raw_dict.get("sessions_by_prompt")
    v1_sessions: Mapping[str, Any] = raw_v1_sessions if isinstance(raw_v1_sessions, Mapping) else {}

    all_slugs: list[str] = sorted(
        set(str(k) for k in v1_sessions) | set(stats_by_slug.keys()) | set(metrics_by_slug.keys())
    )

    migrated_prompts: list[str] = []
    backfilled_prompts: list[str] = []
    new_sessions: dict[str, PromptSessionRecord] = {}

    for slug in all_slugs:
        v1_entry = v1_sessions.get(slug)
        v1_map: Mapping[str, Any] = v1_entry if isinstance(v1_entry, Mapping) else {}
        v1_cid_raw = v1_map.get("latest_conversation_id") or v1_map.get("conversation_id")
        v1_cid = (
            str(v1_cid_raw).strip() if isinstance(v1_cid_raw, str) and v1_cid_raw.strip() else None
        )
        v1_updated = str(v1_map.get("updated_at") or now_iso)
        prompt_name = str(v1_map.get("prompt_name") or f"{slug}.md")

        m_num = re.match(r"^(\d{4})", slug)
        phase_num = m_num.group(1) if m_num else None
        stats_row = stats_by_slug.get(slug) or (
            existing_stats.get(phase_num) if phase_num else None
        )
        metric_rows = metrics_by_slug.get(slug, [])

        convs: list[ConversationRecord] = []
        seen_cids: set[str] = set()

        for idx, mrec in enumerate(metric_rows):
            mcid = str(mrec["session_id"])
            if mcid in seen_cids:
                continue
            seen_cids.add(mcid)
            mts = str(mrec.get("timestamp") or v1_updated or now_iso)
            convs.append(
                ConversationRecord(
                    conversation_id=mcid,
                    kind="initial" if idx == 0 else "review",
                    started_at=mts,
                    last_active_at=mts,
                    steps=int(mrec.get("steps") or 0),
                    current_context_tokens=0,
                    billed_usage=BilledUsage(
                        input_tokens=int(mrec.get("input_tokens") or 0),
                        cache_write_tokens=int(mrec.get("cache_write_tokens") or 0),
                        cache_read_tokens=int(mrec.get("cache_read_tokens") or 0),
                        output_tokens=int(mrec.get("output_tokens") or 0),
                        duration_seconds=float(mrec.get("duration_seconds") or 0.0),
                        cost_usd=float(mrec.get("cost_usd") or 0.0),
                    ),
                    model=str(mrec.get("model") or (stats_row.model if stats_row else "gemini")),
                    backend=str(mrec.get("backend") or ""),
                )
            )

        if v1_cid and v1_cid not in seen_cids:
            seen_cids.add(v1_cid)
            convs.append(
                ConversationRecord(
                    conversation_id=v1_cid,
                    kind="initial" if not convs else "review",
                    started_at=v1_updated,
                    last_active_at=v1_updated,
                    steps=0,
                    current_context_tokens=0,
                    billed_usage=BilledUsage(),
                    model=stats_row.model if stats_row else "gemini",
                    backend="",
                )
            )

        if not convs and stats_row is not None:
            synth_id = f"legacy-{slug}"
            convs.append(
                ConversationRecord(
                    conversation_id=synth_id,
                    kind="initial",
                    started_at=now_iso,
                    last_active_at=now_iso,
                    steps=0,
                    current_context_tokens=0,
                    billed_usage=BilledUsage(),
                    model=stats_row.model or "gemini",
                    backend="",
                )
            )

        _relabel_migrated_conversations(convs)
        stats_synced = _backfill_usage_with_stats_row(convs, stats_row)
        latest_cid = v1_cid or (convs[-1].conversation_id if convs else None)

        if v1_entry is not None:
            migrated_prompts.append(slug)
        if stats_row is not None or metric_rows:
            backfilled_prompts.append(slug)

        new_sessions[slug] = PromptSessionRecord(
            prompt_slug=slug,
            prompt_name=prompt_name,
            repo_root=str(resolved_root),
            latest_conversation_id=latest_cid,
            stats_synced_to_default_branch=stats_synced,
            conversations=convs,
            updated_at=v1_updated,
        )

    # 3. Sanitize .daemon/agy-settings.json in place
    pruned_rules = sanitize_agy_settings_file(
        settings_path,
        repo_root=resolved_root,
        isolate_repo=True,
    )

    active_raw = raw_dict.get("active_session_id")
    active_id = (
        str(active_raw).strip() if isinstance(active_raw, str) and active_raw.strip() else None
    )

    # 4. Stamp schema_version = 2 and orchestack_version atomically
    migrated_state = DaemonSessionState(
        schema_version=DAEMON_STATE_SCHEMA_VERSION,
        orchestack_version=ORCHESTACK_VERSION,
        migrated_from_schema_version=old_version,
        migrated_at=now_iso,
        repo_root=str(resolved_root),
        active_session_id=active_id,
        pending_git_index_cleanup=bool(tracked_runtime),
        pending_git_index_cleanup_paths=tracked_runtime,
        sessions_by_prompt=new_sessions,
    )
    save_daemon_session_state(state_path, migrated_state)

    logger.info(
        "Migrated .daemon/session_state.json v%d -> v%d (orchestack %s): "
        "prompts=%d, backfilled=%d, pruned_settings=%d, pending_index_cleanup=%s",
        old_version,
        DAEMON_STATE_SCHEMA_VERSION,
        ORCHESTACK_VERSION,
        len(migrated_prompts),
        len(backfilled_prompts),
        pruned_rules,
        bool(tracked_runtime),
    )

    return MigrationSummary(
        migrated=True,
        old_schema_version=old_version,
        new_schema_version=DAEMON_STATE_SCHEMA_VERSION,
        backup_path=backup_path,
        migrated_prompts=migrated_prompts,
        backfilled_prompts=backfilled_prompts,
        git_exclude_updated=git_exclude_updated,
        pending_git_index_cleanup=bool(tracked_runtime),
        tracked_runtime_paths=tracked_runtime,
        pruned_settings_rules=pruned_rules,
    )


def decide_conversation_routing(
    state: DaemonSessionState,
    prompt_slug: str,
    *,
    now: datetime.datetime | float | None = None,
    kv_cache_ttl_seconds: int | None = None,
    prompt_cache_ttl_seconds: int | None = None,
    max_resume_context_tokens: int | None = None,
    max_conversation_context_tokens: int | None = None,
    cold_reprefill_context_tokens: int = COLD_REPREFILL_CONTEXT_TOKENS,
    max_conversation_steps: int | None = None,
) -> ConversationRouteDecision:
    """Decide whether to resume `-r <latest_conversation_id>` or start a fresh session.

    Routing rules:
    1. If `current_context_tokens >= max_resume_context_tokens` (default `350_000`), roll over to
       a fresh session with a `Repair Context Pack` (`reason="max_context_tokens"`).
    2. If `now - last_active_at < kv_cache_ttl_seconds` (default `300s`), ALWAYS resume
       `latest_conversation_id` (`reason="warm_lean"`).
    3. If `now - last_active_at >= kv_cache_ttl_seconds` (KV cache is cold):
       - Roll over (`reason="cold_cache"`) when
         `current_context_tokens >= cold_reprefill_context_tokens` (default `120_000` tokens,
         where cold 4x re-prefill costs more than starting fresh).
       - Resume (`reason="cold_lean"`) when
         `current_context_tokens < cold_reprefill_context_tokens`.
    """
    _ = max_conversation_steps
    eff_ttl = (
        kv_cache_ttl_seconds
        if kv_cache_ttl_seconds is not None
        else (
            prompt_cache_ttl_seconds
            if prompt_cache_ttl_seconds is not None
            else KV_CACHE_TTL_SECONDS
        )
    )
    eff_max_ctx = (
        max_resume_context_tokens
        if max_resume_context_tokens is not None
        else (
            max_conversation_context_tokens
            if max_conversation_context_tokens is not None
            else MAX_RESUME_CONTEXT_TOKENS
        )
    )

    prompt_rec = state.sessions_by_prompt.get(prompt_slug)
    if prompt_rec is None:
        return ConversationRouteDecision(
            resume=False,
            conversation_id=None,
            reason="no_prior_conversation",
        )

    latest = prompt_rec.get_latest_record()
    if latest is None or not latest.conversation_id:
        return ConversationRouteDecision(
            resume=False,
            conversation_id=None,
            reason="no_prior_conversation",
        )

    if now is None:
        now_ts = datetime.datetime.now(datetime.UTC).timestamp()
    elif isinstance(now, (int, float)):
        now_ts = float(now)
    else:
        dt = now.astimezone(datetime.UTC) if now.tzinfo else now.replace(tzinfo=datetime.UTC)
        now_ts = dt.timestamp()

    last_ts = parse_iso_timestamp(latest.last_active_at)
    elapsed: float | None = max(0.0, now_ts - last_ts) if last_ts is not None else None

    if latest.current_context_tokens >= eff_max_ctx:
        return ConversationRouteDecision(
            resume=False,
            conversation_id=None,
            reason="max_context_tokens",
            elapsed_seconds=elapsed,
            steps=latest.steps,
            current_context_tokens=latest.current_context_tokens,
        )

    if elapsed is None or elapsed >= float(eff_ttl):
        if latest.current_context_tokens >= cold_reprefill_context_tokens or (
            elapsed is None and latest.current_context_tokens == 0
        ):
            return ConversationRouteDecision(
                resume=False,
                conversation_id=None,
                reason="cold_cache",
                elapsed_seconds=elapsed,
                steps=latest.steps,
                current_context_tokens=latest.current_context_tokens,
            )
        return ConversationRouteDecision(
            resume=True,
            conversation_id=latest.conversation_id,
            reason="cold_lean",
            elapsed_seconds=elapsed,
            steps=latest.steps,
            current_context_tokens=latest.current_context_tokens,
        )

    return ConversationRouteDecision(
        resume=True,
        conversation_id=latest.conversation_id,
        reason="warm_lean",
        elapsed_seconds=elapsed,
        steps=latest.steps,
        current_context_tokens=latest.current_context_tokens,
    )


def record_conversation_turn(
    state: DaemonSessionState,
    *,
    prompt_slug: str,
    conversation_id: str,
    kind: ConversationKind = "initial",
    ended_reason: EndedReason | None = None,
    repo_root: Path | str = "",
    prompt_name: str | None = None,
    completed_at: datetime.datetime | float | str | None = None,
    started_at: datetime.datetime | float | str | None = None,
    steps_delta: int = 0,
    total_steps_snapshot: int | None = None,
    current_context_tokens: int = 0,
    usage_delta: BilledUsage | None = None,
    usage_snapshot: BilledUsage | None = None,
    model: str = "gemini",
    backend: str = "agy",
    fix_summary: str | None = None,
) -> ConversationRecord:
    """Update/append a `ConversationRecord` at completion and promote `latest_conversation_id`."""
    clean_cid = conversation_id.strip()
    if isinstance(completed_at, str) and completed_at.strip():
        done_iso = completed_at.strip()
    else:
        done_iso = _utc_iso(
            completed_at if isinstance(completed_at, (datetime.datetime, int, float)) else None
        )

    if isinstance(started_at, str) and started_at.strip():
        start_iso = started_at.strip()
    elif isinstance(started_at, (datetime.datetime, int, float)):
        start_iso = _utc_iso(started_at)
    else:
        start_iso = done_iso

    root_str = str(Path(repo_root).resolve()) if repo_root else state.repo_root
    if root_str:
        state.repo_root = root_str
    state.active_session_id = clean_cid

    p_rec = state.sessions_by_prompt.get(prompt_slug)
    if p_rec is None:
        p_rec = PromptSessionRecord(
            prompt_slug=prompt_slug,
            prompt_name=prompt_name or f"{prompt_slug}.md",
            repo_root=root_str,
        )
        state.sessions_by_prompt[prompt_slug] = p_rec

    existing: ConversationRecord | None = None
    for rec in p_rec.conversations:
        if rec.conversation_id == clean_cid:
            existing = rec
            break

    if existing is None:
        initial_usage = (
            usage_snapshot
            if usage_snapshot is not None
            else (usage_delta if usage_delta is not None else BilledUsage())
        )
        initial_steps = (
            total_steps_snapshot if total_steps_snapshot is not None else max(0, steps_delta)
        )
        existing = ConversationRecord(
            conversation_id=clean_cid,
            kind=kind,
            ended_reason=ended_reason if ended_reason is not None else "completed",
            started_at=start_iso,
            last_active_at=done_iso,
            steps=initial_steps,
            current_context_tokens=max(0, current_context_tokens),
            billed_usage=initial_usage,
            model=model or "unknown",
            backend=backend or "unknown",
        )
        p_rec.conversations.append(existing)
    else:
        existing.last_active_at = done_iso
        if ended_reason is not None:
            existing.ended_reason = ended_reason
        if total_steps_snapshot is not None:
            existing.steps = max(existing.steps, total_steps_snapshot)
        elif steps_delta > 0:
            existing.steps += steps_delta
        if current_context_tokens > 0:
            existing.current_context_tokens = current_context_tokens
        if usage_snapshot is not None:
            existing.billed_usage = BilledUsage(
                input_tokens=max(existing.billed_usage.input_tokens, usage_snapshot.input_tokens),
                cache_write_tokens=max(
                    existing.billed_usage.cache_write_tokens, usage_snapshot.cache_write_tokens
                ),
                cache_read_tokens=max(
                    existing.billed_usage.cache_read_tokens, usage_snapshot.cache_read_tokens
                ),
                output_tokens=max(
                    existing.billed_usage.output_tokens, usage_snapshot.output_tokens
                ),
                duration_seconds=max(
                    existing.billed_usage.duration_seconds, usage_snapshot.duration_seconds
                ),
                cost_usd=max(existing.billed_usage.cost_usd, usage_snapshot.cost_usd),
            )
        elif usage_delta is not None:
            existing.billed_usage = existing.billed_usage.add(usage_delta)
        if model and model not in {"gemini", "unknown"}:
            existing.model = model
        if backend:
            existing.backend = backend

    p_rec.latest_conversation_id = clean_cid
    p_rec.updated_at = done_iso
    p_rec.stats_synced_to_default_branch = False

    if fix_summary and kind != "initial":
        p_rec.fix_attempts.append(
            {
                "conversation_id": clean_cid,
                "kind": kind,
                "timestamp": done_iso,
                "summary": fix_summary[:240],
            }
        )

    return existing


def mark_conversation_ended_reason(
    session_state_file: Path,
    *,
    prompt_slug: str,
    conversation_id: str | None,
    ended_reason: EndedReason,
) -> bool:
    """Update `ended_reason` on `conversation_id` inside `.daemon/session_state.json`."""
    if not conversation_id or not session_state_file.is_file():
        return False
    state = load_daemon_session_state(session_state_file)
    p_rec = state.sessions_by_prompt.get(prompt_slug)
    if p_rec is None:
        return False
    clean_cid = conversation_id.strip()
    for rec in reversed(p_rec.conversations):
        if rec.conversation_id == clean_cid:
            if rec.ended_reason != ended_reason:
                rec.ended_reason = ended_reason
                save_daemon_session_state(session_state_file, state)
            return True
    return False


def mark_session_timed_out(
    session_state_file: Path,
    *,
    prompt_slug: str,
    conversation_id: str,
    backend: str,
    repo_root: Path | str = "",
) -> None:
    """Record that `conversation_id` hit the session time limit, so the next pass resumes it."""
    clean_cid = conversation_id.strip()
    if not clean_cid:
        return
    state = load_daemon_session_state(session_state_file)
    p_rec = state.sessions_by_prompt.get(prompt_slug)
    if p_rec is None:
        root_str = str(Path(repo_root).resolve()) if repo_root else state.repo_root
        p_rec = PromptSessionRecord(
            prompt_slug=prompt_slug, prompt_name=f"{prompt_slug}.md", repo_root=root_str
        )
        state.sessions_by_prompt[prompt_slug] = p_rec
    p_rec.timed_out_session_id = clean_cid
    p_rec.timed_out_backend = backend or None
    p_rec.updated_at = _utc_iso()
    for rec in reversed(p_rec.conversations):
        if rec.conversation_id == clean_cid:
            rec.ended_reason = "timed_out"
            break
    save_daemon_session_state(session_state_file, state)


def get_timed_out_session(
    session_state_file: Path, prompt_slug: str
) -> tuple[str, str | None] | None:
    """Return `(session_id, backend)` of the timed-out session recorded for `prompt_slug`."""
    if not session_state_file.is_file():
        return None
    p_rec = load_daemon_session_state(session_state_file).sessions_by_prompt.get(prompt_slug)
    if p_rec is None or not p_rec.timed_out_session_id:
        return None
    return p_rec.timed_out_session_id, p_rec.timed_out_backend


def clear_timed_out_session(session_state_file: Path, prompt_slug: str) -> None:
    """Forget the timed-out session of `prompt_slug` (resumed, or replaced by a fresh one)."""
    if not session_state_file.is_file():
        return
    state = load_daemon_session_state(session_state_file)
    p_rec = state.sessions_by_prompt.get(prompt_slug)
    if p_rec is None or p_rec.timed_out_session_id is None:
        return
    p_rec.timed_out_session_id = None
    p_rec.timed_out_backend = None
    save_daemon_session_state(session_state_file, state)


def record_backend_conversation(
    session_state_file: Path,
    *,
    repo_root: Path,
    prompt_slug: str,
    conversation_id: str,
    backend: str,
    kind: ConversationKind = "initial",
    ended_reason: EndedReason | None = None,
    telemetry: Mapping[str, Any] | None = None,
    wall_duration_seconds: float = 0.0,
    completed_at: datetime.datetime | float | None = None,
    model_override: str | None = None,
) -> ConversationRecord:
    """Record one claude/codex turn of `conversation_id` in `sessions_by_prompt` (`D20`).

    `telemetry` is the session's cumulative transcript telemetry (`SessionTelemetry.to_dict`):
    steps, billed usage, duration and cost. The model is the transcript's model, else the
    `--model` override, else `"unknown"`.
    """
    tel = telemetry or {}
    in_tok = int(tel.get("input_tokens") or 0)
    cw_tok = int(tel.get("cache_write_tokens") or 0)
    cr_tok = int(tel.get("cache_read_tokens") or tel.get("cached_input_tokens") or 0)
    out_tok = int(tel.get("output_tokens") or 0)
    tel_model = str(tel.get("model") or "").strip()
    if tel_model in {"", backend, "<synthetic>"}:
        tel_model = ""
    eff_model = tel_model or (model_override or "").strip() or "unknown"
    cost = float(tel.get("estimated_cost_usd") or tel.get("cost_usd") or 0.0)
    if cost <= 0.0 and (in_tok or cw_tok or cr_tok or out_tok):
        cost = calculate_token_cost(
            eff_model,
            backend=backend,
            input_tokens=in_tok,
            cache_write_tokens=cw_tok,
            cache_read_tokens=cr_tok,
            output_tokens=out_tok,
        )
    transcript_dur = float(tel.get("duration_seconds") or 0.0)
    duration = transcript_dur if transcript_dur > 0.0 else round(wall_duration_seconds, 1)
    started = tel.get("start_time")

    state = load_daemon_session_state(session_state_file)
    rec = record_conversation_turn(
        state,
        prompt_slug=prompt_slug,
        conversation_id=conversation_id,
        kind=kind,
        ended_reason=ended_reason,
        repo_root=repo_root,
        prompt_name=f"{prompt_slug}.md",
        completed_at=completed_at,
        started_at=str(started) if isinstance(started, str) and started else None,
        total_steps_snapshot=int(tel.get("total_steps") or tel.get("num_turns") or 0),
        usage_snapshot=BilledUsage(
            input_tokens=in_tok,
            cache_write_tokens=cw_tok,
            cache_read_tokens=cr_tok,
            output_tokens=out_tok,
            duration_seconds=duration,
            cost_usd=round(cost, 4),
        ),
        model=eff_model,
        backend=backend,
    )
    if rec.model in {"gemini", "unknown"} and eff_model not in {"gemini", "unknown"}:
        rec.model = eff_model
    save_daemon_session_state(session_state_file, state)
    return rec


def sync_conversation_from_transcript(
    session_state_file: Path,
    *,
    repo_root: Path,
    prompt_slug: str,
    conversation_id: str,
    kind: ConversationKind = "initial",
    ended_reason: EndedReason | None = None,
    brain_dir: Path | None = None,
    summaries_db: Path | None = None,
    wall_duration_seconds: float = 0.0,
    completed_at: datetime.datetime | float | None = None,
    model_override: str | None = None,
    backend: str = "agy",
    fix_summary: str | None = None,
) -> ConversationRecord:
    """Extract live transcript snapshot for `conversation_id` and persist to `session_state`."""
    state = load_daemon_session_state(session_state_file)
    metrics = extract_conversation_turn_metrics(
        conversation_id,
        brain_dir=brain_dir,
        repo_root=repo_root,
        summaries_db=summaries_db,
    )
    eff_model = (
        model_override.strip()
        if model_override and model_override.strip()
        else str(metrics.get("model") or "gemini")
    )
    in_tok = int(metrics.get("input_tokens") or 0)
    cw_tok = int(metrics.get("cache_write_tokens") or 0)
    cr_tok = int(metrics.get("cache_read_tokens") or 0)
    out_tok = int(metrics.get("output_tokens") or 0)
    cost = round(
        calculate_token_cost(
            eff_model,
            backend=backend,
            input_tokens=in_tok,
            cache_write_tokens=cw_tok,
            cache_read_tokens=cr_tok,
            output_tokens=out_tok,
        ),
        4,
    )
    transcript_dur = float(metrics.get("duration_seconds") or 0.0)
    final_dur = transcript_dur if transcript_dur > 0.0 else round(wall_duration_seconds, 1)

    rec = record_conversation_turn(
        state,
        prompt_slug=prompt_slug,
        conversation_id=conversation_id,
        kind=kind,
        ended_reason=ended_reason,
        repo_root=repo_root,
        prompt_name=f"{prompt_slug}.md",
        completed_at=completed_at,
        started_at=str(metrics["started_at"]) if metrics.get("started_at") else None,
        total_steps_snapshot=int(metrics.get("steps") or 0),
        current_context_tokens=int(metrics.get("current_context_tokens") or 0),
        usage_snapshot=BilledUsage(
            input_tokens=in_tok,
            cache_write_tokens=cw_tok,
            cache_read_tokens=cr_tok,
            output_tokens=out_tok,
            duration_seconds=final_dur,
            cost_usd=cost,
        ),
        model=eff_model,
        backend=backend,
        fix_summary=fix_summary,
    )
    save_daemon_session_state(session_state_file, state)
    return rec


def build_phase_metrics_record(
    state: DaemonSessionState,
    prompt_slug: str,
    *,
    prompt_name: str | None = None,
    branch: str = "",
    pr_number: int | str | None = None,
    status: str = "pr_opened",
    wall_duration_seconds: float = 0.0,
    ci_wait_seconds: float = 0.0,
    ci_heal_attempts: int = 0,
    review_feedback_attempts: int = 0,
    fallback_conv_id: str | None = None,
    fallback_metrics: Mapping[str, Any] | None = None,
    timestamp: str | None = None,
    active_backend: str | None = None,
) -> dict[str, Any]:
    """Build an authoritative `daemon_metrics.jsonl` phase record from aggregated `billed_usage`.

    The backend and model never default to agy/gemini: they come from the recorded
    conversations, else from `active_backend`, else `"unknown"` (`D20`).
    """
    clean_slug = prompt_slug.removesuffix("-impl")
    p_rec = state.sessions_by_prompt.get(prompt_slug) or state.sessions_by_prompt.get(clean_slug)
    convs = list(p_rec.conversations) if p_rec is not None else []

    if convs:
        total_usage = p_rec.total_billed_usage() if p_rec is not None else BilledUsage()
        in_tok = total_usage.input_tokens
        cw_tok = total_usage.cache_write_tokens
        cr_tok = total_usage.cache_read_tokens
        out_tok = total_usage.output_tokens
        tot_tok = total_usage.total_tokens
        cost_usd = round(sum(c.billed_usage.cost_usd for c in convs), 4)
        dur_sec = (
            round(total_usage.duration_seconds, 1)
            if total_usage.duration_seconds > 0.0
            else round(wall_duration_seconds, 1)
        )
        total_steps = sum(c.steps for c in convs)
        conv_count = len(convs)
        latest_cid: str | None = (p_rec.latest_conversation_id if p_rec else None) or convs[
            -1
        ].conversation_id
        models = p_rec.models_used() if p_rec is not None else ["unknown"]
        primary_model = ", ".join(models)
        backend_name = convs[-1].backend or active_backend or "unknown"

        last_initial_idx = -1
        for idx, c in enumerate(convs):
            if c.kind == "initial":
                last_initial_idx = idx

        discarded_cost = 0.0
        heal_cost = 0.0
        for idx, c in enumerate(convs):
            if c.kind in _HEAL_CONVERSATION_KINDS:
                heal_cost += c.billed_usage.cost_usd
            elif c.kind == "initial":
                is_superseded_initial = idx < last_initial_idx
                is_failed_terminal = status == "session_failed" or c.ended_reason in {
                    "permission_denied",
                    "context_limit",
                    "aborted",
                }
                if is_superseded_initial or (is_failed_terminal and c.ended_reason != "completed"):
                    discarded_cost += c.billed_usage.cost_usd

        discarded_cost_usd = round(discarded_cost, 4)
        heal_cost_usd = round(heal_cost, 4)
    else:
        fb = fallback_metrics or {}
        in_tok = int(fb.get("input_tokens") or fb.get("input_tokens_estimate") or 0)
        cw_tok = int(fb.get("cache_write_tokens") or 0)
        cr_tok = int(fb.get("cache_read_tokens") or 0)
        out_tok = int(fb.get("output_tokens") or fb.get("output_tokens_estimate") or 0)
        tot_tok = in_tok + cw_tok + cr_tok + out_tok
        cost_usd = round(
            float(fb.get("cost_usd") or fb.get("estimated_cost_usd") or 0.0),
            4,
        )
        dur_sec = round(float(fb.get("duration_seconds") or wall_duration_seconds or 0.0), 1)
        total_steps = int(fb.get("steps") or fb.get("total_steps") or 0)
        conv_count = 1 if (fallback_conv_id or tot_tok > 0 or total_steps > 0) else 0
        latest_cid = fallback_conv_id
        primary_model = str(fb.get("model") or "unknown")
        backend_name = str(fb.get("backend") or active_backend or "unknown")
        discarded_cost_usd = cost_usd if status == "session_failed" else 0.0
        heal_cost_usd = 0.0

    prompt_pool = in_tok + cw_tok + cr_tok
    cache_hit_ratio = round(cr_tok / prompt_pool, 4) if prompt_pool > 0 else 0.0
    ts = timestamp or _utc_iso()

    return {
        "record_scope": "phase",
        "timestamp": ts,
        "session_id": latest_cid,
        "prompt_name": prompt_name or f"{clean_slug}.md",
        "prompt_slug": clean_slug,
        "branch": branch,
        "pr_number": pr_number,
        "status": status,
        "backend": backend_name,
        "model": primary_model,
        "conversation_count": conv_count,
        "total_steps": total_steps,
        "session_duration_seconds": dur_sec,
        "ci_wait_seconds": round(ci_wait_seconds, 1),
        "ci_heal_attempts": int(ci_heal_attempts),
        "review_feedback_attempts": int(review_feedback_attempts),
        "input_tokens": in_tok,
        "cache_write_tokens": cw_tok,
        "cache_read_tokens": cr_tok,
        "output_tokens": out_tok,
        "total_tokens": tot_tok,
        "cache_hit_ratio": cache_hit_ratio,
        "discarded_cost_usd": discarded_cost_usd,
        "heal_cost_usd": heal_cost_usd,
        "cost_usd": cost_usd,
        "input_tokens_estimate": prompt_pool,
        "output_tokens_estimate": out_tok,
        "total_tokens_estimate": tot_tok,
        "estimated_cost_usd": cost_usd,
    }


def upsert_phase_daemon_metrics(metrics_file: Path, record: Mapping[str, Any]) -> None:
    """Write or update the authoritative phase telemetry row in `logs/daemon_metrics.jsonl`."""
    metrics_file.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(record)
    if "timestamp" not in payload:
        payload["timestamp"] = _utc_iso()

    target_slug = str(payload.get("prompt_slug") or "").strip().removesuffix("-impl")
    if not target_slug or not metrics_file.is_file():
        with metrics_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload) + "\n")
        return

    existing_lines = metrics_file.read_text(encoding="utf-8", errors="replace").splitlines()
    new_lines: list[str] = []
    replaced = False
    for raw_ln in existing_lines:
        stripped = raw_ln.strip()
        if not stripped:
            continue
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    row_slug = str(parsed.get("prompt_slug") or "").strip().removesuffix("-impl")
                    if row_slug == target_slug:
                        if not replaced:
                            new_lines.append(json.dumps(payload))
                            replaced = True
                        continue
            except json.JSONDecodeError:
                pass
        new_lines.append(raw_ln)

    if not replaced:
        new_lines.append(json.dumps(payload))

    tmp_path = metrics_file.with_suffix(".jsonl.tmp")
    tmp_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8", newline="\n")
    tmp_path.replace(metrics_file)


def resolve_heal_effort(
    attempt: int,
    base_heal_effort: str | None = HEAL_EFFORT,
    escalated_effort: str = HEAL_ESCALATED_EFFORT,
) -> str | None:
    """Return `--effort` for heal/review turns (`medium` on attempt 1, `high` on attempt 2+)."""
    if base_heal_effort is None or base_heal_effort.strip().lower() == "none":
        return None
    if attempt <= 1:
        return base_heal_effort.strip().lower() or HEAL_EFFORT
    return escalated_effort.strip().lower() or HEAL_ESCALATED_EFFORT


def session_state_to_telemetry_sessions(
    state: DaemonSessionState,
    slug_map: Mapping[str, str] | None = None,
) -> list[SessionTelemetry]:
    """Convert all `ConversationRecord` entries across `0000..current` into `SessionTelemetry`."""
    results: list[SessionTelemetry] = []
    for raw_slug, p_rec in sorted(state.sessions_by_prompt.items()):
        m_num = re.match(r"^(\d{4})", raw_slug)
        pnum = m_num.group(1) if m_num else None
        canonical_slug = slug_map.get(pnum, raw_slug) if (pnum and slug_map) else raw_slug
        for conv in p_rec.conversations:
            u = conv.billed_usage
            if u.total_tokens == 0 and u.duration_seconds == 0.0 and u.cost_usd == 0.0:
                continue
            results.append(
                SessionTelemetry(
                    session_id=conv.conversation_id,
                    backend=conv.backend or "agy",
                    model=conv.model or "gemini",
                    prompt_num=pnum,
                    prompt_slug=canonical_slug,
                    total_steps=conv.steps,
                    num_turns=conv.steps,
                    input_tokens=u.input_tokens,
                    cache_write_tokens=u.cache_write_tokens,
                    cache_read_tokens=u.cache_read_tokens,
                    cached_input_tokens=u.cache_read_tokens,
                    output_tokens=u.output_tokens,
                    total_tokens=u.total_tokens,
                    estimated_cost_usd=u.cost_usd,
                    duration_seconds=u.duration_seconds,
                    start_time=conv.started_at or None,
                    end_time=conv.last_active_at or None,
                )
            )
    return results


def render_full_ledger_stats(
    repo_root: Path,
    state: DaemonSessionState,
    *,
    existing_stats: Mapping[str, PhaseImplementationStats] | Path | str | None = None,
) -> str:
    """Render full-ledger `docs/IMPLEMENTATION_STATS.md` across all phases `0000..current`."""
    slug_map = build_canonical_slug_map(repo_root)
    ledger_sessions = session_state_to_telemetry_sessions(state, slug_map=slug_map)
    return render_implementation_stats_markdown(
        ledger_sessions,
        repo_root=repo_root,
        existing_stats=existing_stats,
        slug_map=slug_map,
    )


def mark_all_stats_synced(
    session_state_file: Path,
    *,
    up_to_prompt_slug: str | None = None,
) -> None:
    """Mark `stats_synced_to_default_branch = True` in `session_state.json` once merged/synced."""
    if not session_state_file.is_file():
        return
    state = load_daemon_session_state(session_state_file)
    changed = False
    for slug, p_rec in state.sessions_by_prompt.items():
        if (
            up_to_prompt_slug is None or slug <= up_to_prompt_slug
        ) and not p_rec.stats_synced_to_default_branch:
            p_rec.stats_synced_to_default_branch = True
            changed = True
    if changed:
        save_daemon_session_state(session_state_file, state)


def has_unsynced_stats_against_branch(
    repo_root: Path,
    state: DaemonSessionState,
    *,
    base_branch: str = "main",
    stats_rel_path: str = "docs/IMPLEMENTATION_STATS.md",
) -> tuple[bool, str]:
    """Check if `origin/<base_branch>:<stats_rel_path>` differs from full-ledger `state`."""
    if not state.sessions_by_prompt:
        return False, ""

    has_any_usage = any(
        p.total_billed_usage().total_tokens > 0 or p.total_billed_usage().cost_usd > 0.0
        for p in state.sessions_by_prompt.values()
    )
    if not has_any_usage:
        return False, ""

    remote_md = ""
    for ref in (f"origin/{base_branch}:{stats_rel_path}", f"{base_branch}:{stats_rel_path}"):
        try:
            res = subprocess.run(
                ["git", "show", ref],
                cwd=repo_root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=10,
            )
            if res.returncode == 0 and res.stdout:
                remote_md = res.stdout
                break
        except (OSError, subprocess.SubprocessError):
            continue

    rendered = render_full_ledger_stats(
        repo_root,
        state,
        existing_stats=remote_md if remote_md else (repo_root / stats_rel_path),
    )
    if not remote_md:
        return True, rendered

    if rendered.strip() != remote_md.strip():
        return True, rendered

    return False, rendered
