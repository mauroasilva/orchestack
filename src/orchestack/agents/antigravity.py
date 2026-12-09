# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Google Antigravity CLI (`agy`) AgentBackend implementation and transcript/permission helpers."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
import urllib.parse
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchestack.agents.base import (
    AgentBackend,
    AgentSessionResult,
    HeartbeatInfo,
    PermissionDenial,
)

logger = logging.getLogger("bth-daemon")

DEFAULT_MODEL = "gemini-3.8-flash-high"
DEFAULT_EFFORT = "high"

CLI_DIR = Path.home() / ".gemini" / "antigravity-cli"
SETTINGS_FILE = CLI_DIR / "settings.json"
CLI_BRAIN_DIR = CLI_DIR / "brain"
CLI_CONV_DIR = CLI_DIR / "conversations"
CLI_SUMMARIES_DB = CLI_DIR / "conversation_summaries.db"
CLI_LOG_FILE = CLI_DIR / "cli.log"

ALT_REPO_ROOT = Path.home() / "OneDrive - Virgin Media O2" / "Code" / "BlueTeamHarness"

NETWORK_AND_TRANSIENT_PATTERNS: list[tuple[str, str]] = [
    ("can't assign requested address", "Network interface down / unassigned address"),
    ("network is down", "Network down"),
    ("network is unreachable", "Network unreachable"),
    ("network unreachable", "Network unreachable"),
    ("no route to host", "No route to host"),
    ("connection reset", "Connection reset"),
    ("connection refused", "Connection refused"),
    ("broken pipe", "Broken pipe"),
    ("socket is not connected", "Socket not connected"),
    ("i/o timeout", "I/O timeout"),
    ("tls handshake timeout", "TLS handshake timeout"),
    ("context deadline exceeded", "Context deadline exceeded"),
    ("client.timeout", "Client timeout"),
    ("deadline_exceeded", "Deadline exceeded"),
    ("timed out", "Timeout"),
    ("temporary failure in name resolution", "DNS resolution failure"),
    ("nodename nor servname provided", "DNS lookup failure"),
    ("no such host", "DNS host lookup failure"),
    ("dial tcp", "TCP dial failure"),
    ("read tcp", "TCP read failure"),
    ("write tcp", "TCP write failure"),
    ("stream error", "Stream error"),
    ("streamgeneratecontent", "Stream generation error"),
    ("request failed", "API request failed"),
    ("eoferror", "EOF error"),
    ("unexpected eof", "Unexpected EOF"),
    ("internal (code 500)", "Internal error (code 500)"),
    ("unavailable (code 503)", "Service unavailable (code 503)"),
    ("resource_exhausted", "Resource exhausted (rate limit)"),
    ("improperly formatted function call", "Improperly formatted tool function call"),
    ("improperly formatted", "Improperly formatted tool call"),
    ("malformed function call", "Malformed tool function call"),
]


def build_safe_baseline_allow(
    repo_root: Path,
    alt_repo_root: Path | None = ALT_REPO_ROOT,
) -> list[str]:
    """Build granular, least-privilege baseline allowlist rules scoped to `repo_root`."""
    rules = [
        f"write_file({repo_root})",
        f"write_file({repo_root}/)",
        f"write_file({repo_root.resolve()})",
        f"write_file({repo_root.resolve()}/)",
    ]
    if alt_repo_root is not None:
        rules.extend(
            [
                f"write_file({alt_repo_root})",
                f"write_file({alt_repo_root}/)",
            ]
        )
    rules.extend(
        [
            f"write_file({repo_root}/.git)",
            f"write_file({repo_root}/.git/)",
            f"write_file({repo_root.resolve()}/.git)",
            f"write_file({repo_root.resolve()}/.git/)",
        ]
    )
    if alt_repo_root is not None:
        rules.extend(
            [
                f"write_file({alt_repo_root}/.git)",
                f"write_file({alt_repo_root}/.git/)",
            ]
        )
    rules.extend(
        [
            "command(git)",
            "command(git *)",
            "command(uv)",
            "command(uv *)",
            "command(make)",
            "command(make *)",
            "command(bth)",
            "command(bth *)",
            "command(grep)",
            "command(grep *)",
            "unsandboxed(uv)",
            "unsandboxed(uv *)",
        ]
    )
    return rules


def build_default_deny() -> list[str]:
    """Build default deny rules protecting sensitive host paths and dangerous commands."""
    return [
        f"write_file({Path.home()}/.ssh)",
        f"write_file({Path.home()}/.ssh/)",
        "write_file(/etc)",
        "write_file(/etc/)",
        "command(sudo)",
        "command(sudo *)",
        "command(rm -rf)",
        "command(rm -rf *)",
        "command(curl)",
        "command(curl *)",
        "command(wget)",
        "command(wget *)",
    ]


def find_binary(name: str, extra_paths: list[Path] | None = None) -> str | None:
    """Find executable in PATH or extra specified locations."""
    found = shutil.which(name)
    if found:
        return found
    if extra_paths:
        for p in extra_paths:
            candidate = p / name if p.is_dir() else p
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def parse_iso_timestamp(ts_str: Any) -> float | None:
    """Parse an ISO 8601 timestamp string from a transcript step into a POSIX timestamp."""
    if not isinstance(ts_str, str) or not ts_str.strip():
        return None
    try:
        clean_str = ts_str.strip()
        if clean_str.endswith("Z"):
            clean_str = clean_str[:-1] + "+00:00"
        dt = datetime.fromisoformat(clean_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except Exception:
        return None


def _normalize_db_timestamp(raw_ts: Any) -> float | None:
    """Normalize a database last_modified_time value (s/ms/us/ns or ISO string) to POSIX seconds."""
    if raw_ts is None:
        return None
    if isinstance(raw_ts, str):
        try:
            raw_ts = float(raw_ts)
        except ValueError:
            return parse_iso_timestamp(raw_ts)
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if val <= 0:
            return None
        if val > 1e16:
            return val / 1e9
        if val > 1e13:
            return val / 1e6
        if val > 1e11:
            return val / 1e3
        return val
    return None


_REPO_MARKER_RE = re.compile(r"\[Repository:\s*([^\]]+)\]")
_PROMPT_PATH_RE = re.compile(r"prompts/(?:queued|implemented)/([0-9]{4}-[A-Za-z0-9_-]+(?:\.md)?)")
_EPHEMERAL_PATH_PREFIXES = ("/tmp/", "/private/tmp/", "/var/", "/private/var/")


def _get_conversation_mtime(conv_dir: Path) -> float:
    """Return the most recent modification time for a conversation directory and its transcripts."""
    mtime = conv_dir.stat().st_mtime
    logs_dir = conv_dir / ".system_generated" / "logs"
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        t_file = logs_dir / name
        if t_file.exists():
            with contextlib.suppress(OSError):
                mtime = max(mtime, t_file.stat().st_mtime)
    return mtime


def normalize_repo_paths(repo_root: Path) -> set[str]:
    """Return canonical string representations of `repo_root` and its resolved path."""
    paths: set[str] = set()
    raw = str(repo_root).rstrip("/")
    if raw:
        paths.add(raw)
    with contextlib.suppress(OSError):
        resolved = str(repo_root.resolve()).rstrip("/")
        if resolved:
            paths.add(resolved)
    return paths


def workspace_uris_match_repo(workspace_uris_raw: Any, repo_paths: set[str]) -> bool | None:
    """Check whether `workspace_uris` from `conversation_summaries.db` matches `repo_paths`.

    Returns `True` on match, `False` when `workspace_uris` explicitly names a different
    workspace, or `None` when `workspace_uris_raw` is empty/unparseable.
    """
    if not workspace_uris_raw or not repo_paths:
        return None

    uris: list[str] = []
    if isinstance(workspace_uris_raw, str):
        stripped = workspace_uris_raw.strip()
        if not stripped:
            return None
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    uris = [str(u).strip() for u in parsed if str(u).strip()]
            except Exception:
                uris = [stripped]
        else:
            uris = [stripped]
    elif isinstance(workspace_uris_raw, (list, tuple, set)):
        uris = [str(u).strip() for u in workspace_uris_raw if str(u).strip()]

    if not uris:
        return None

    normalized_uris: list[str] = []
    for uri in uris:
        if uri.startswith("file://"):
            parsed_url = urllib.parse.urlparse(uri)
            fs_path = urllib.parse.unquote(parsed_url.path).rstrip("/")
        else:
            fs_path = uri.rstrip("/")
        if fs_path:
            normalized_uris.append(fs_path)
            with contextlib.suppress(OSError):
                resolved_fs = str(Path(fs_path).resolve()).rstrip("/")
                if resolved_fs and resolved_fs not in normalized_uris:
                    normalized_uris.append(resolved_fs)

    if not normalized_uris:
        return None

    return any(candidate in repo_paths for candidate in normalized_uris)


def _load_db_conversation_records(
    summaries_db: Path,
) -> tuple[dict[str, dict[str, Any]], set[str], bool]:
    """Load top-level conversation metadata from `summaries_db`.

    Returns `(records_by_conv_id, excluded_conv_ids, has_workspace_metadata)`.
    Subagent (`nesting_depth > 0` or `parent_conversation_id != ''`) and killed
    conversations are placed in `excluded_conv_ids` so `brain/` fallbacks skip them too.
    """
    records: dict[str, dict[str, Any]] = {}
    excluded: set[str] = set()
    has_workspace_metadata = False

    if not summaries_db.is_file():
        return records, excluded, False

    try:
        with (
            contextlib.closing(sqlite3.connect(summaries_db)) as con,
            contextlib.closing(con.cursor()) as cur,
        ):
            col_rows = cur.execute("PRAGMA table_info(conversation_summaries)").fetchall()
            if not col_rows:
                return records, excluded, False
            available_cols = {str(r[1]) for r in col_rows}
            if "conversation_id" not in available_cols:
                return records, excluded, False

            wanted_cols = [
                c
                for c in (
                    "conversation_id",
                    "last_modified_time",
                    "workspace_uris",
                    "parent_conversation_id",
                    "nesting_depth",
                    "killed",
                    "preview",
                    "title",
                )
                if c in available_cols
            ]
            order_clause = (
                " ORDER BY last_modified_time DESC"
                if "last_modified_time" in available_cols
                else ""
            )
            query = f"SELECT {', '.join(wanted_cols)} FROM conversation_summaries{order_clause}"
            rows = cur.execute(query).fetchall()

        for row in rows:
            row_map = dict(zip(wanted_cols, row, strict=False))
            cid = str(row_map.get("conversation_id") or "").strip()
            if not cid:
                continue

            parent_id = str(row_map.get("parent_conversation_id") or "").strip()
            nesting = row_map.get("nesting_depth")
            killed = row_map.get("killed")
            is_subagent = bool(parent_id) or (
                isinstance(nesting, (int, float)) and int(nesting) > 0
            )
            is_killed = isinstance(killed, (int, float)) and int(killed) != 0
            if is_subagent or is_killed:
                excluded.add(cid)
                continue

            ws_raw = row_map.get("workspace_uris")
            if isinstance(ws_raw, str) and ws_raw.strip() and ws_raw.strip() != "[]":
                has_workspace_metadata = True

            records[cid] = {
                "mtime": _normalize_db_timestamp(row_map.get("last_modified_time")),
                "workspace_uris": ws_raw,
                "preview": str(row_map.get("preview") or ""),
                "title": str(row_map.get("title") or ""),
            }
    except Exception:
        pass

    return records, excluded, has_workspace_metadata


def _read_sampled_transcript_lines(
    conv_dir: Path, head_limit: int = 40, tail_limit: int = 20
) -> list[str]:
    """Read initial and tail JSONL lines from a transcript without loading huge files."""
    logs_dir = conv_dir / ".system_generated" / "logs"
    target_file: Path | None = None
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        cand = logs_dir / name
        if cand.is_file():
            target_file = cand
            break
    if target_file is None:
        return []

    sampled: list[str] = []
    try:
        with target_file.open("rb") as f:
            for _ in range(head_limit):
                raw = f.readline()
                if not raw:
                    break
                decoded = raw.decode("utf-8", errors="ignore").strip()
                if decoded:
                    sampled.append(decoded)

            f.seek(0, 2)
            size = f.tell()
            if size > 0:
                seek_pos = max(0, size - 16384)
                f.seek(seek_pos)
                tail_chunk = f.read().decode("utf-8", errors="ignore")
                tail_lines = [ln.strip() for ln in tail_chunk.splitlines() if ln.strip()]
                for ln in tail_lines[-tail_limit:]:
                    if ln not in sampled:
                        sampled.append(ln)
    except OSError:
        return []
    return sampled


def _inspect_transcript_affinity(
    conv_dir: Path,
    repo_paths: set[str],
    *,
    prompt_name: str | None = None,
) -> tuple[bool | None, bool | None, set[str]]:
    """Inspect transcript steps for repository and prompt affinity.

    Returns `(repo_match, prompt_match, discovered_prompt_names)`.
    """
    lines = _read_sampled_transcript_lines(conv_dir)
    if not lines:
        return None, None, set()

    repo_match: bool | None = None
    saw_foreign_workspace_path = False
    discovered_prompts: set[str] = set()
    user_chunks: list[str] = []

    for line in lines:
        try:
            data = json.loads(line)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        step_type = str(data.get("type") or "")
        source = str(data.get("source") or "")
        content = str(data.get("content") or "")
        if step_type == "USER_INPUT" or source.startswith("USER"):
            user_chunks.append(content)
            m_repo = _REPO_MARKER_RE.search(content)
            if m_repo:
                marker_raw = m_repo.group(1).strip().rstrip("/")
                marker_candidates = {marker_raw}
                with contextlib.suppress(OSError):
                    marker_candidates.add(str(Path(marker_raw).resolve()).rstrip("/"))
                if marker_candidates & repo_paths:
                    repo_match = True
                elif repo_match is not True:
                    repo_match = False

            for m_prompt in _PROMPT_PATH_RE.finditer(content):
                pname = m_prompt.group(1).strip()
                if pname:
                    discovered_prompts.add(pname if pname.endswith(".md") else f"{pname}.md")

        for tc in data.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            raw_fn = tc.get("function")
            fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
            raw_args: Any = fn.get("arguments") or tc.get("args") or {}
            if isinstance(raw_args, str):
                with contextlib.suppress(Exception):
                    raw_args = json.loads(raw_args)
            if not isinstance(raw_args, dict):
                continue
            for key in ("Path", "TargetFile", "AbsolutePath", "DirectoryPath", "path", "cwd"):
                val = raw_args.get(key)
                if not isinstance(val, str) or not val.strip():
                    continue
                cleaned = val.strip().strip('"').rstrip("/")
                if not cleaned.startswith("/"):
                    continue
                if any(cleaned == rp or cleaned.startswith(f"{rp}/") for rp in repo_paths):
                    repo_match = True
                elif (
                    not cleaned.startswith(_EPHEMERAL_PATH_PREFIXES) and "/.gemini/" not in cleaned
                ):
                    saw_foreign_workspace_path = True

    if repo_match is None and saw_foreign_workspace_path:
        repo_match = False

    prompt_match: bool | None = None
    if prompt_name:
        norm_prompt = Path(prompt_name).name
        prompt_stem = Path(prompt_name).stem
        combined_user = "\n".join(user_chunks)
        if (
            norm_prompt in discovered_prompts
            or norm_prompt in combined_user
            or prompt_stem in combined_user
        ):
            prompt_match = True
        elif discovered_prompts:
            prompt_match = False

    return repo_match, prompt_match, discovered_prompts


def conversation_belongs_to_repo(
    conv_id: str,
    repo_root: Path,
    *,
    brain_dir: Path | None = None,
    summaries_db: Path | None = None,
    db_records: Mapping[str, dict[str, Any]] | None = None,
    excluded_ids: set[str] | None = None,
    has_workspace_metadata: bool | None = None,
    prompt_name: str | None = None,
) -> bool:
    """Return `True` if `conv_id` belongs to `repo_root` (or neutral synthetic test fixture)."""
    if excluded_ids and conv_id in excluded_ids:
        return False

    resolved_brain_dir = CLI_BRAIN_DIR if brain_dir is None else brain_dir
    resolved_summaries_db = CLI_SUMMARIES_DB if summaries_db is None else summaries_db
    repo_paths = normalize_repo_paths(repo_root)

    if db_records is None or has_workspace_metadata is None:
        loaded_records, loaded_excluded, loaded_has_ws = _load_db_conversation_records(
            resolved_summaries_db
        )
        if excluded_ids is None and conv_id in loaded_excluded:
            return False
        effective_records: Mapping[str, dict[str, Any]] = (
            loaded_records if db_records is None else db_records
        )
        effective_has_ws = (
            loaded_has_ws if has_workspace_metadata is None else has_workspace_metadata
        )
    else:
        effective_records = db_records
        effective_has_ws = has_workspace_metadata

    rec = effective_records.get(conv_id)
    ws_match = workspace_uris_match_repo(rec.get("workspace_uris") if rec else None, repo_paths)
    if ws_match is False:
        return False

    conv_dir = resolved_brain_dir / conv_id
    t_repo_match: bool | None = None
    t_prompt_match: bool | None = None
    if conv_dir.is_dir():
        t_repo_match, t_prompt_match, _ = _inspect_transcript_affinity(
            conv_dir, repo_paths, prompt_name=prompt_name
        )
        if t_repo_match is False:
            return False

    if prompt_name and t_prompt_match is False:
        return False

    if ws_match is True or t_repo_match is True:
        return True

    # Neither DB workspace_uris nor transcript paths explicitly identified a repo yet.
    # In real multi-repo environments (where summaries_db carries workspace_uris or other
    # brain dirs carry explicit repo markers), reject unverified conversations unless
    # USER_INPUT explicitly matched this repo's prompt_name.
    if effective_has_ws:
        return bool(prompt_name and t_prompt_match is True)

    if resolved_brain_dir.is_dir():
        with contextlib.suppress(OSError):
            for other_dir in resolved_brain_dir.iterdir():
                if (
                    not other_dir.is_dir()
                    or other_dir.name.startswith(".")
                    or other_dir.name == conv_id
                ):
                    continue
                other_match, _, _ = _inspect_transcript_affinity(other_dir, repo_paths)
                if other_match is not None:
                    return bool(prompt_name and t_prompt_match is True)

    return True


def load_repo_session_state(session_state_file: Path) -> dict[str, Any]:
    """Load persisted per-repo Antigravity session mapping from `.daemon/session_state.json`."""
    if not session_state_file.is_file():
        return {"active_session_id": None, "sessions_by_prompt": {}}
    try:
        raw = json.loads(session_state_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            preserved = dict(raw)
            sessions = raw.get("sessions_by_prompt")
            preserved["active_session_id"] = raw.get("active_session_id")
            preserved["sessions_by_prompt"] = dict(sessions) if isinstance(sessions, dict) else {}
            return preserved
    except Exception:
        pass
    return {"active_session_id": None, "sessions_by_prompt": {}}


def save_repo_session_id(
    session_state_file: Path,
    *,
    repo_root: Path,
    conv_id: str,
    prompt_name: str | None = None,
) -> None:
    """Persist `conv_id` for `repo_root` (and optional `prompt_name`) in `session_state_file`."""
    if not conv_id or not conv_id.strip():
        return
    from orchestack import DAEMON_STATE_SCHEMA_VERSION, ORCHESTACK_VERSION

    clean_id = conv_id.strip()
    state = load_repo_session_state(session_state_file)
    state.setdefault("schema_version", DAEMON_STATE_SCHEMA_VERSION)
    state["orchestack_version"] = ORCHESTACK_VERSION
    state["repo_root"] = str(repo_root.resolve())
    state["active_session_id"] = clean_id
    sessions_by_prompt: dict[str, Any] = state.setdefault("sessions_by_prompt", {})
    now_iso = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if prompt_name:
        stem = Path(prompt_name).stem
        existing_entry = sessions_by_prompt.get(stem)
        entry: dict[str, Any] = dict(existing_entry) if isinstance(existing_entry, dict) else {}
        entry["latest_conversation_id"] = clean_id
        entry["conversation_id"] = clean_id
        entry["prompt_name"] = Path(prompt_name).name
        entry["repo_root"] = str(repo_root.resolve())
        entry["updated_at"] = now_iso
        entry.setdefault("stats_synced_to_default_branch", False)
        convs_raw = entry.get("conversations")
        convs: list[dict[str, Any]] = list(convs_raw) if isinstance(convs_raw, list) else []
        if not any(isinstance(c, dict) and c.get("conversation_id") == clean_id for c in convs):
            convs.append(
                {
                    "conversation_id": clean_id,
                    "kind": "initial" if not convs else "dod_retry",
                    "started_at": now_iso,
                    "last_active_at": now_iso,
                    "steps": 0,
                    "current_context_tokens": 0,
                    "billed_usage": {
                        "input_tokens": 0,
                        "cache_write_tokens": 0,
                        "cache_read_tokens": 0,
                        "output_tokens": 0,
                        "duration_seconds": 0.0,
                        "cost_usd": 0.0,
                    },
                }
            )
        entry["conversations"] = convs
        sessions_by_prompt[stem] = entry
    try:
        session_state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = session_state_file.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(session_state_file)
    except OSError as exc:
        logger.debug("Could not persist session state to %s: %s", session_state_file, exc)


def recover_all_repo_sessions(
    repo_root: Path,
    *,
    session_state_file: Path | None = None,
    brain_dir: Path | None = None,
    summaries_db: Path | None = None,
) -> dict[str, str]:
    """Recover all prompt-to-conversation mappings for `repo_root` from CLI storage."""
    resolved_brain_dir = CLI_BRAIN_DIR if brain_dir is None else brain_dir
    resolved_summaries_db = CLI_SUMMARIES_DB if summaries_db is None else summaries_db
    repo_paths = normalize_repo_paths(repo_root)
    db_records, excluded_ids, has_ws = _load_db_conversation_records(resolved_summaries_db)

    # Build canonical prompt stem lookup for repo_root
    known_stems_by_num: dict[str, str] = {}
    for sub in ("implemented", "queued"):
        pdir = repo_root / "prompts" / sub
        if pdir.is_dir():
            with contextlib.suppress(OSError):
                for f in sorted(pdir.glob("*.md")):
                    m = re.match(r"^(\d{4})-", f.stem)
                    if m:
                        known_stems_by_num[m.group(1)] = f.stem

    candidate_ids: list[tuple[str, float]] = []
    seen_ids: set[str] = set()
    for cid, rec in db_records.items():
        seen_ids.add(cid)
        if not conversation_belongs_to_repo(
            cid,
            repo_root,
            brain_dir=resolved_brain_dir,
            summaries_db=resolved_summaries_db,
            db_records=db_records,
            excluded_ids=excluded_ids,
            has_workspace_metadata=has_ws,
        ):
            continue
        mtime = float(rec.get("mtime") or 0.0)
        cdir = resolved_brain_dir / cid
        if cdir.is_dir():
            with contextlib.suppress(OSError):
                mtime = max(mtime, _get_conversation_mtime(cdir))
        candidate_ids.append((cid, mtime))

    if resolved_brain_dir.is_dir():
        with contextlib.suppress(OSError):
            for cdir in resolved_brain_dir.iterdir():
                if not cdir.is_dir() or cdir.name.startswith(".") or cdir.name in seen_ids:
                    continue
                if not conversation_belongs_to_repo(
                    cdir.name,
                    repo_root,
                    brain_dir=resolved_brain_dir,
                    summaries_db=resolved_summaries_db,
                    db_records=db_records,
                    excluded_ids=excluded_ids,
                    has_workspace_metadata=has_ws,
                ):
                    continue
                candidate_ids.append((cdir.name, _get_conversation_mtime(cdir)))

    candidate_ids.sort(key=lambda item: item[1], reverse=True)
    recovered: dict[str, str] = {}
    latest_conv_id = candidate_ids[0][0] if candidate_ids else None

    for cid, _mtime in candidate_ids:
        rec = db_records.get(cid, {})
        preview = f"{rec.get('preview', '')} {rec.get('title', '')}"
        stems_found: list[str] = []
        for m_path in _PROMPT_PATH_RE.finditer(preview):
            stems_found.append(Path(m_path.group(1)).stem)
        if not stems_found:
            m_Bare = re.search(r"\b(\d{4}-[A-Za-z0-9_-]+)\.md\b", preview)
            if m_Bare:
                stems_found.append(Path(m_Bare.group(0)).stem)
        cdir = resolved_brain_dir / cid
        if not stems_found and cdir.is_dir():
            _, _, disc_prompts = _inspect_transcript_affinity(cdir, repo_paths)
            for dp in sorted(disc_prompts):
                stems_found.append(Path(dp).stem)
        if not stems_found:
            m_num = re.search(r"Prompt\s+(\d{4})\b", preview, re.IGNORECASE)
            if m_num and m_num.group(1) in known_stems_by_num:
                stems_found.append(known_stems_by_num[m_num.group(1)])

        for stem in stems_found:
            # Newest conversation for a given prompt stem wins
            recovered.setdefault(stem, cid)

    if session_state_file is not None and (recovered or latest_conv_id):
        state = load_repo_session_state(session_state_file)
        state["repo_root"] = str(repo_root.resolve())
        if latest_conv_id and not state.get("active_session_id"):
            state["active_session_id"] = latest_conv_id
        elif latest_conv_id:
            # Verify existing active_session_id still belongs to this repo
            existing_active = str(state.get("active_session_id") or "")
            if not existing_active or not conversation_belongs_to_repo(
                existing_active,
                repo_root,
                brain_dir=resolved_brain_dir,
                summaries_db=resolved_summaries_db,
                db_records=db_records,
                excluded_ids=excluded_ids,
                has_workspace_metadata=has_ws,
            ):
                state["active_session_id"] = latest_conv_id
        sessions_map: dict[str, Any] = state.setdefault("sessions_by_prompt", {})
        from orchestack import DAEMON_STATE_SCHEMA_VERSION, ORCHESTACK_VERSION

        state.setdefault("schema_version", DAEMON_STATE_SCHEMA_VERSION)
        state["orchestack_version"] = ORCHESTACK_VERSION
        now_iso = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        for stem, cid in recovered.items():
            sessions_map.setdefault(
                stem,
                {
                    "latest_conversation_id": cid,
                    "conversation_id": cid,
                    "prompt_name": f"{stem}.md",
                    "repo_root": str(repo_root.resolve()),
                    "updated_at": now_iso,
                    "stats_synced_to_default_branch": False,
                    "conversations": [
                        {
                            "conversation_id": cid,
                            "kind": "initial",
                            "started_at": now_iso,
                            "last_active_at": now_iso,
                            "steps": 0,
                            "current_context_tokens": 0,
                            "billed_usage": {
                                "input_tokens": 0,
                                "cache_write_tokens": 0,
                                "cache_read_tokens": 0,
                                "output_tokens": 0,
                                "duration_seconds": 0.0,
                                "cost_usd": 0.0,
                            },
                        }
                    ],
                },
            )
        with contextlib.suppress(OSError):
            session_state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = session_state_file.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            tmp_path.replace(session_state_file)

    return recovered


def recover_repo_conversation_id(
    repo_root: Path,
    *,
    prompt_name: str | None = None,
    session_state_file: Path | None = None,
    brain_dir: Path | None = None,
    summaries_db: Path | None = None,
) -> str | None:
    """Resolve the exact conversation ID for `repo_root` (and optional `prompt_name`)."""
    resolved_brain_dir = CLI_BRAIN_DIR if brain_dir is None else brain_dir
    resolved_summaries_db = CLI_SUMMARIES_DB if summaries_db is None else summaries_db
    db_records, excluded_ids, has_ws = _load_db_conversation_records(resolved_summaries_db)

    if session_state_file is not None and session_state_file.is_file():
        state = load_repo_session_state(session_state_file)
        sessions_by_prompt = state.get("sessions_by_prompt", {})
        stored_id: str | None = None
        if prompt_name:
            entry = sessions_by_prompt.get(Path(prompt_name).stem)
            if isinstance(entry, dict):
                raw_cid = entry.get("latest_conversation_id") or entry.get("conversation_id")
                if isinstance(raw_cid, str) and raw_cid.strip():
                    stored_id = raw_cid.strip()
        else:
            raw_active = state.get("active_session_id")
            if isinstance(raw_active, str) and raw_active.strip():
                stored_id = raw_active.strip()

        if stored_id and conversation_belongs_to_repo(
            stored_id,
            repo_root,
            brain_dir=resolved_brain_dir,
            summaries_db=resolved_summaries_db,
            db_records=db_records,
            excluded_ids=excluded_ids,
            has_workspace_metadata=has_ws,
        ):
            return stored_id

    recovered_map = recover_all_repo_sessions(
        repo_root,
        session_state_file=session_state_file,
        brain_dir=resolved_brain_dir,
        summaries_db=resolved_summaries_db,
    )
    if prompt_name:
        stem = Path(prompt_name).stem
        matched = recovered_map.get(stem)
        if matched and session_state_file is not None:
            save_repo_session_id(
                session_state_file,
                repo_root=repo_root,
                conv_id=matched,
                prompt_name=prompt_name,
            )
        return matched

    return get_latest_conversation_id(
        brain_dir=resolved_brain_dir,
        summaries_db=resolved_summaries_db,
        repo_root=repo_root,
    )


def get_latest_conversation_id(
    since_timestamp: float = 0.0,
    *,
    brain_dir: Path | None = None,
    summaries_db: Path | None = None,
    repo_root: Path | None = None,
    prompt_name: str | None = None,
) -> str | None:
    """Find the latest CLI conversation ID from `summaries_db` or `brain_dir`."""
    resolved_brain_dir = CLI_BRAIN_DIR if brain_dir is None else brain_dir
    resolved_summaries_db = CLI_SUMMARIES_DB if summaries_db is None else summaries_db

    db_records, excluded_ids, has_ws = _load_db_conversation_records(resolved_summaries_db)

    def _matches_scope(cid: str) -> bool:
        if cid in excluded_ids:
            return False
        if repo_root is None:
            return True
        return conversation_belongs_to_repo(
            cid,
            repo_root,
            brain_dir=resolved_brain_dir,
            summaries_db=resolved_summaries_db,
            db_records=db_records,
            excluded_ids=excluded_ids,
            has_workspace_metadata=has_ws,
            prompt_name=prompt_name,
        )

    db_conv_id: str | None = None
    db_mtime: float | None = None
    for cid, rec in db_records.items():
        if not _matches_scope(cid):
            continue
        cand_mtime = rec.get("mtime")
        if db_conv_id is None or (
            cand_mtime is not None and (db_mtime is None or cand_mtime > db_mtime)
        ):
            db_conv_id = cid
            db_mtime = cand_mtime
            if repo_root is None:
                # Preserve exact ORDER BY last_modified_time DESC LIMIT 1 semantics
                break

    brain_conv_id: str | None = None
    brain_mtime: float = 0.0
    db_conv_brain_mtime: float | None = None
    try:
        if resolved_brain_dir.is_dir():
            conv_dirs = [
                d for d in resolved_brain_dir.iterdir() if d.is_dir() and not d.name.startswith(".")
            ]
            if conv_dirs:
                all_dir_mtimes = {d.name: _get_conversation_mtime(d) for d in conv_dirs}
                if db_conv_id and db_conv_id in all_dir_mtimes:
                    db_conv_brain_mtime = all_dir_mtimes[db_conv_id]
                scoped_mtimes = {k: v for k, v in all_dir_mtimes.items() if _matches_scope(k)}
                if since_timestamp > 0:
                    scoped_mtimes = {
                        k: v for k, v in scoped_mtimes.items() if v >= (since_timestamp - 2.0)
                    }
                if scoped_mtimes:
                    brain_conv_id, brain_mtime = max(scoped_mtimes.items(), key=lambda kv: kv[1])
    except Exception:
        pass

    if since_timestamp > 0 and db_conv_id:
        if db_conv_brain_mtime is not None:
            db_is_fresh = db_conv_brain_mtime >= (since_timestamp - 2.0)
        elif db_mtime is not None:
            db_is_fresh = db_mtime >= (since_timestamp - 2.0)
        else:
            db_is_fresh = False
        if not db_is_fresh:
            db_conv_id = None

    if (
        db_conv_id
        and brain_conv_id
        and db_conv_brain_mtime is not None
        and brain_mtime > db_conv_brain_mtime
    ):
        return brain_conv_id

    return db_conv_id or brain_conv_id


def _iter_scoped_transcript_files(
    resolved_brain_dir: Path,
    *,
    pattern: str,
    repo_root: Path | None = None,
    summaries_db: Path | None = None,
) -> list[Path]:
    """Return transcript files in `resolved_brain_dir` newest-first and scoped to `repo_root`."""
    if not resolved_brain_dir.is_dir():
        return []
    try:
        candidates = sorted(
            resolved_brain_dir.glob(pattern),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return []
    if repo_root is None:
        return candidates

    resolved_summaries_db = CLI_SUMMARIES_DB if summaries_db is None else summaries_db
    db_records, excluded_ids, has_ws = _load_db_conversation_records(resolved_summaries_db)
    filtered: list[Path] = []
    for p in candidates:
        cid = p.parent.parent.parent.name
        if conversation_belongs_to_repo(
            cid,
            repo_root,
            brain_dir=resolved_brain_dir,
            summaries_db=resolved_summaries_db,
            db_records=db_records,
            excluded_ids=excluded_ids,
            has_workspace_metadata=has_ws,
        ):
            filtered.append(p)
    return filtered


def get_session_transcript_status(
    conv_id: str | None,
    since_timestamp: float = 0.0,
    *,
    brain_dir: Path | None = None,
    repo_root: Path | None = None,
    summaries_db: Path | None = None,
) -> tuple[int | str, str] | None:
    """Read the latest step from transcript.jsonl for real-time progress reporting."""
    resolved_brain_dir = CLI_BRAIN_DIR if brain_dir is None else brain_dir
    candidate_paths: list[Path] = []
    if conv_id:
        candidate_paths.append(
            resolved_brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        )
    else:
        # Fallback to most recently updated transcript only when conv_id is not pinned
        recent = _iter_scoped_transcript_files(
            resolved_brain_dir,
            pattern="*/.system_generated/logs/transcript.jsonl",
            repo_root=repo_root,
            summaries_db=summaries_db,
        )
        if recent:
            candidate_paths.append(recent[0])

    target_file = next((p for p in candidate_paths if p.exists()), None)
    if not target_file:
        return None
    if since_timestamp > 0:
        with contextlib.suppress(OSError):
            if target_file.stat().st_mtime < (since_timestamp - 2.0):
                return None

    try:
        with target_file.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            seek_pos = max(0, size - 8192)
            f.seek(seek_pos)
            chunk = f.read().decode("utf-8", errors="ignore")

        lines = [line.strip() for line in chunk.strip().split("\n") if line.strip()]
        if not lines:
            return None

        for raw_line in reversed(lines):
            try:
                data = json.loads(raw_line)
            except Exception:
                continue

            if since_timestamp > 0:
                step_ts = parse_iso_timestamp(data.get("created_at"))
                if step_ts is not None and step_ts < (since_timestamp - 2.0):
                    break

            step_idx = data.get("step_index", "?")
            step_type = data.get("type", "UNKNOWN")

            if data.get("tool_calls"):
                tc = data["tool_calls"][0]
                fn = tc.get("function", {})
                name = fn.get("name") or tc.get("name") or "tool"
                args: Any = fn.get("arguments") or tc.get("args") or {}
                if isinstance(args, str):
                    with contextlib.suppress(Exception):
                        args = json.loads(args)
                if not isinstance(args, dict):
                    args = {}
                action = args.get("toolAction") or args.get("toolSummary") or ""
                cmd = args.get("CommandLine") or args.get("command") or ""
                target_file_arg = (
                    args.get("TargetFile") or args.get("AbsolutePath") or args.get("path") or ""
                )

                if action:
                    return step_idx, f"Tool {name}: {action}"
                if cmd:
                    clean_cmd = str(cmd).strip().replace("\n", " ")
                    if len(clean_cmd) > 50:
                        clean_cmd = clean_cmd[:47] + "..."
                    return step_idx, f"Tool {name}: `{clean_cmd}`"
                if target_file_arg:
                    file_name = Path(target_file_arg).name
                    return step_idx, f"Tool {name}: {file_name}"
                return step_idx, f"Tool: {name}"

            if step_type == "PLANNER_RESPONSE":
                content = (data.get("content") or "").strip()
                if content:
                    first_line = content.split("\n")[0].strip()
                    if len(first_line) > 60:
                        first_line = first_line[:57] + "..."
                    return step_idx, f"Gemini: {first_line}"
                return step_idx, "Gemini thinking / reasoning..."

            if step_type == "GENERIC":
                return step_idx, "Tool finished, processing output..."

            if step_type == "SYSTEM_MESSAGE":
                return step_idx, "Task update received, reasoning..."

            if step_type == "USER_INPUT":
                return step_idx, "Prompt received, starting turn..."

        return None
    except Exception:
        return None


def extract_latest_agent_summary(
    conv_id: str | None = None,
    *,
    brain_dir: Path | None = None,
    repo_root: Path | None = None,
    summaries_db: Path | None = None,
) -> str | None:
    """Extract the concluding planner response from the latest session transcript."""
    resolved_brain_dir = CLI_BRAIN_DIR if brain_dir is None else brain_dir
    candidate_paths: list[Path] = []
    if conv_id:
        candidate_paths.extend(
            [
                resolved_brain_dir
                / conv_id
                / ".system_generated"
                / "logs"
                / "transcript_full.jsonl",
                resolved_brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl",
            ]
        )
    else:
        candidate_paths.extend(
            _iter_scoped_transcript_files(
                resolved_brain_dir,
                pattern="*/.system_generated/logs/transcript*.jsonl",
                repo_root=repo_root,
                summaries_db=summaries_db,
            )
        )

    target_file = next((p for p in candidate_paths if p.is_file()), None)
    if not target_file:
        return None

    try:
        last_response: str | None = None
        with target_file.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line_str = line.strip()
                if not line_str:
                    continue
                try:
                    data = json.loads(line_str)
                    if data.get("source") == "MODEL" and data.get("type") == "PLANNER_RESPONSE":
                        content = data.get("content")
                        if content and isinstance(content, str) and content.strip():
                            last_response = content.strip()
                except Exception:
                    continue
        return last_response
    except Exception as e:
        logger.debug("Failed extracting latest agent summary from transcript: %s", e)
        return None


def extract_last_agent_response(
    conv_id: str | None = None,
    *,
    brain_dir: Path | None = None,
    cli_log_path: Path | None = None,
    repo_root: Path | None = None,
    summaries_db: Path | None = None,
) -> str:
    """Extract the final agent response from session transcripts or fallback CLI log."""
    summary = extract_latest_agent_summary(
        conv_id=conv_id,
        brain_dir=brain_dir,
        repo_root=repo_root,
        summaries_db=summaries_db,
    )
    if summary:
        return summary
    if cli_log_path and cli_log_path.is_file():
        with contextlib.suppress(OSError):
            lines = [
                line.strip()
                for line in cli_log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                if line.strip()
            ]
            if lines:
                return lines[-1]
    return ""


def extract_session_transcript_metrics(
    conv_id: str | None = None,
    *,
    brain_dir: Path | None = None,
    repo_root: Path | None = None,
    summaries_db: Path | None = None,
) -> dict[str, Any]:
    """Parse session transcript to extract steps, tool counts, and estimated token/cost metrics."""
    resolved_brain_dir = CLI_BRAIN_DIR if brain_dir is None else brain_dir
    candidate_paths: list[Path] = []
    if conv_id:
        candidate_paths.extend(
            [
                resolved_brain_dir
                / conv_id
                / ".system_generated"
                / "logs"
                / "transcript_full.jsonl",
                resolved_brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl",
            ]
        )
    else:
        candidate_paths.extend(
            _iter_scoped_transcript_files(
                resolved_brain_dir,
                pattern="*/.system_generated/logs/transcript*.jsonl",
                repo_root=repo_root,
                summaries_db=summaries_db,
            )
        )

    target_file = next((p for p in candidate_paths if p.is_file()), None)

    metrics: dict[str, Any] = {
        "total_steps": 0,
        "input_tokens_estimate": 0,
        "output_tokens_estimate": 0,
        "total_tokens_estimate": 0,
        "estimated_cost_usd": 0.0,
        "tool_calls_breakdown": {},
    }

    if not target_file:
        return metrics

    try:
        total_steps = 0
        input_tokens = 0
        output_tokens = 0
        tool_counts: dict[str, int] = {}

        with target_file.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line_str = line.strip()
                if not line_str:
                    continue
                try:
                    data = json.loads(line_str)
                except Exception:
                    continue

                total_steps += 1

                usage = data.get("usage") or data.get("token_usage") or {}
                if isinstance(usage, dict) and (
                    usage.get("prompt_tokens") or usage.get("input_tokens")
                ):
                    in_t = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
                    out_t = (
                        usage.get("completion_tokens")
                        or usage.get("output_tokens")
                        or usage.get("candidates_token_count")
                        or 0
                    )
                    input_tokens += int(in_t)
                    output_tokens += int(out_t)
                else:
                    step_type = data.get("type", "")
                    content = str(data.get("content") or "")
                    thinking = str(data.get("thinking") or "")
                    if step_type in ("USER_INPUT", "SYSTEM_MESSAGE"):
                        input_tokens += max(1, len(content) // 4)
                    elif step_type == "PLANNER_RESPONSE":
                        output_tokens += max(1, (len(content) + len(thinking)) // 4)

                tool_calls = data.get("tool_calls") or []
                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    tool_name = fn.get("name") or tc.get("name") or "unknown_tool"
                    tool_counts[tool_name] = tool_counts.get(tool_name, 0) + 1
                    args = fn.get("arguments") or tc.get("args") or ""
                    input_tokens += len(str(args)) // 4

        est_cost = (input_tokens * 1.25 + output_tokens * 5.0) / 1_000_000.0

        metrics["total_steps"] = total_steps
        metrics["input_tokens_estimate"] = input_tokens
        metrics["output_tokens_estimate"] = output_tokens
        metrics["total_tokens_estimate"] = input_tokens + output_tokens
        metrics["estimated_cost_usd"] = round(est_cost, 4)
        metrics["tool_calls_breakdown"] = tool_counts
    except Exception as e:
        logger.debug("Failed parsing transcript for telemetry metrics: %s", e)

    return metrics


def extract_conversation_turn_metrics(
    conv_id: str | None = None,
    *,
    brain_dir: Path | None = None,
    repo_root: Path | None = None,
    summaries_db: Path | None = None,
) -> dict[str, Any]:
    """Extract per-conversation step count, final-turn context window size, and billed usage.

    `current_context_tokens` reflects ONLY the final turn's prompt window size on `conv_id`
    (`last_input_tokens + last_cache_write_tokens + last_cache_read_tokens`), NEVER cumulative
    multi-turn billed tokens across steps.
    """
    resolved_brain_dir = CLI_BRAIN_DIR if brain_dir is None else brain_dir
    candidate_paths: list[Path] = []
    if conv_id:
        candidate_paths.extend(
            [
                resolved_brain_dir
                / conv_id
                / ".system_generated"
                / "logs"
                / "transcript_full.jsonl",
                resolved_brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl",
            ]
        )
    else:
        candidate_paths.extend(
            _iter_scoped_transcript_files(
                resolved_brain_dir,
                pattern="*/.system_generated/logs/transcript*.jsonl",
                repo_root=repo_root,
                summaries_db=summaries_db,
            )
        )

    target_file = next((p for p in candidate_paths if p.is_file()), None)
    result: dict[str, Any] = {
        "steps": 0,
        "current_context_tokens": 0,
        "input_tokens": 0,
        "cache_write_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "duration_seconds": 0.0,
        "cost_usd": 0.0,
        "started_at": None,
        "last_active_at": None,
        "model": "gemini",
        "tool_calls_breakdown": {},
    }
    if not target_file:
        return result

    usage_keys = (
        "prompt_tokens",
        "input_tokens",
        "cache_write_tokens",
        "cache_creation_input_tokens",
        "cache_read_tokens",
        "cache_read_input_tokens",
        "cached_input_tokens",
        "cached_content_token_count",
        "completion_tokens",
        "output_tokens",
        "candidates_token_count",
    )

    try:
        steps = 0
        has_explicit_usage = False
        billed_in = 0
        billed_cw = 0
        billed_cr = 0
        billed_out = 0
        heur_in = 0
        heur_out = 0
        last_window_tokens = 0
        model_name = "gemini"
        timestamps: list[float] = []
        iso_timestamps: list[str] = []
        tool_counts: dict[str, int] = {}

        with target_file.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line_str = line.strip()
                if not line_str:
                    continue
                try:
                    data = json.loads(line_str)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue

                steps += 1
                if isinstance(data.get("model"), str) and data["model"].strip():
                    model_name = data["model"].strip()

                raw_ts = data.get("created_at")
                if isinstance(raw_ts, str) and raw_ts.strip():
                    iso_timestamps.append(raw_ts.strip())
                    parsed_ts = parse_iso_timestamp(raw_ts)
                    if parsed_ts is not None:
                        timestamps.append(parsed_ts)

                raw_usage = data.get("usage") or data.get("token_usage")
                usage_src: Mapping[str, Any] | None = None
                if isinstance(raw_usage, Mapping) and any(
                    raw_usage.get(k) is not None for k in usage_keys
                ):
                    usage_src = raw_usage
                elif any(data.get(k) is not None for k in usage_keys):
                    usage_src = data

                if usage_src is not None:
                    has_explicit_usage = True
                    in_t = int(usage_src.get("prompt_tokens") or usage_src.get("input_tokens") or 0)
                    cw_t = int(
                        usage_src.get("cache_write_tokens")
                        or usage_src.get("cache_creation_input_tokens")
                        or 0
                    )
                    cr_t = int(
                        usage_src.get("cache_read_tokens")
                        or usage_src.get("cached_input_tokens")
                        or usage_src.get("cache_read_input_tokens")
                        or usage_src.get("cached_content_token_count")
                        or 0
                    )
                    out_t = int(
                        usage_src.get("completion_tokens")
                        or usage_src.get("output_tokens")
                        or usage_src.get("candidates_token_count")
                        or 0
                    )
                    billed_in += in_t
                    billed_cw += cw_t
                    billed_cr += cr_t
                    billed_out += out_t
                    step_window = in_t + cw_t + cr_t
                    if step_window > 0:
                        last_window_tokens = step_window
                else:
                    step_type = str(data.get("type") or "")
                    content = str(data.get("content") or "")
                    thinking = str(data.get("thinking") or "")
                    if step_type in ("USER_INPUT", "SYSTEM_MESSAGE"):
                        heur_in += max(1, len(content) // 4)
                    elif step_type == "PLANNER_RESPONSE":
                        heur_out += max(1, (len(content) + len(thinking)) // 4)

                for tc in data.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") or {}
                    tool_name = (
                        (fn.get("name") if isinstance(fn, dict) else None)
                        or tc.get("name")
                        or "unknown_tool"
                    )
                    tool_counts[str(tool_name)] = tool_counts.get(str(tool_name), 0) + 1
                    args = (
                        (fn.get("arguments") if isinstance(fn, dict) else None)
                        or tc.get("args")
                        or ""
                    )
                    heur_in += len(str(args)) // 4

        final_in = billed_in if has_explicit_usage else heur_in
        final_cw = billed_cw if has_explicit_usage else 0
        final_cr = billed_cr if has_explicit_usage else 0
        final_out = billed_out if has_explicit_usage else heur_out
        context_window = (
            last_window_tokens if has_explicit_usage else min(heur_in + heur_out, 200_000)
        )

        active_secs = 0.0
        if len(timestamps) >= 2:
            for idx in range(1, len(timestamps)):
                delta = timestamps[idx] - timestamps[idx - 1]
                if 0.0 <= delta <= 1800.0:
                    active_secs += delta
            if active_secs == 0.0:
                active_secs = max(0.0, timestamps[-1] - timestamps[0])

        cost_usd = (
            final_in * 1.25 + final_cw * 1.25 + final_cr * 0.3125 + final_out * 5.0
        ) / 1_000_000.0

        result.update(
            {
                "steps": steps,
                "current_context_tokens": context_window,
                "input_tokens": final_in,
                "cache_write_tokens": final_cw,
                "cache_read_tokens": final_cr,
                "output_tokens": final_out,
                "duration_seconds": round(active_secs, 1),
                "cost_usd": round(cost_usd, 4),
                "started_at": iso_timestamps[0] if iso_timestamps else None,
                "last_active_at": iso_timestamps[-1] if iso_timestamps else None,
                "model": model_name,
                "tool_calls_breakdown": tool_counts,
            }
        )
    except Exception as e:
        logger.debug("Failed extracting conversation turn metrics: %s", e)

    return result


def extract_command_prefix(command: str) -> str:
    """Extract the leading executable prefix from a single-line or multiline command string."""
    if not command or not command.strip():
        return ""

    # Find the first non-empty, non-comment line
    first_line = ""
    for raw_line in command.splitlines():
        stripped = raw_line.strip()
        if stripped and not stripped.startswith("#"):
            first_line = stripped
            break
    if not first_line:
        return ""

    try:
        tokens = shlex.split(first_line, posix=True)
    except ValueError:
        tokens = first_line.split()

    if not tokens:
        return ""

    idx = 0
    # Skip leading environment variable assignments (KEY=VALUE) and `env` wrapper
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "env":
            idx += 1
            continue
        if "=" in tok and not tok.startswith("-") and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            idx += 1
            continue
        break

    if idx >= len(tokens):
        return tokens[0]

    return tokens[idx]


def parse_denial_from_step(data: dict[str, Any]) -> tuple[str, str | None] | None:
    """Extract perm_kind and target from a transcript step if it recorded a denial."""
    err = str(data.get("error") or "")
    if not ("user denied permission" in err or "permission check failed" in err):
        return None

    # 1. Check for quoted target in permission check failed
    m_fail = re.search(
        r'permission check failed for (\w+)\s+("(?:[^"\\]|\\.)*")',
        err,
        re.DOTALL,
    )
    if m_fail:
        perm_kind = m_fail.group(1).strip()
        raw_target = m_fail.group(2).strip()
        try:
            target = json.loads(raw_target)
        except Exception:
            target = raw_target.strip('"')
        return perm_kind, target

    # 2. Check for multiline denied command block
    m_cmd = re.search(
        r"user denied permission to run command:\s*\n(.*?)"
        r"(?:\nDo not attempt to circumvent|\Z)",
        err,
        re.DOTALL,
    )
    if m_cmd:
        target = m_cmd.group(1).strip()
        perm_kind = "command"
        m_k = re.search(r"permission check failed for ([a-zA-Z0-9_]+)", err)
        if m_k:
            perm_kind = m_k.group(1).strip()
        return perm_kind, target

    # 3. Check for action(target)
    m_perm = re.search(
        r"user denied permission for ([a-zA-Z0-9_]+)\((.*?)\)",
        err,
        re.DOTALL,
    )
    if m_perm:
        perm_kind = m_perm.group(1).strip()
        target = m_perm.group(2).strip() or None
        return perm_kind, target

    m_fallback = re.search(r"permission check failed for (\w+)", err)
    if m_fallback:
        return m_fallback.group(1).strip(), None
    return "command", None


def check_recent_soft_denial_in_cli_log(
    since_offset: int = 0,
    *,
    cli_log_file: Path | None = None,
) -> str | None:
    """Inspect recent CLI log lines for soft-denied tool confirmations in print mode."""
    resolved_log_file = CLI_LOG_FILE if cli_log_file is None else cli_log_file
    if not resolved_log_file.exists():
        return None
    try:
        file_size = resolved_log_file.stat().st_size
        with resolved_log_file.open("r", encoding="utf-8", errors="ignore") as f:
            # If log was not truncated, seek to previous offset; if truncated, read from start
            if 0 < since_offset <= file_size:
                f.seek(since_offset)
            lines = f.readlines()
        for line in reversed(lines):
            m = re.search(r'soft-denying tool confirmation "([^"]+)"', line)
            if m:
                return m.group(1).strip()
    except Exception:
        pass
    return None


def check_recent_transcript_denial(
    since_timestamp: float = 0.0,
    conv_id: str | None = None,
    *,
    brain_dir: Path | None = None,
    repo_root: Path | None = None,
    summaries_db: Path | None = None,
) -> tuple[str, str | None] | None:
    """Check if the latest step in active conversation transcript recorded a denial."""
    resolved_brain_dir = CLI_BRAIN_DIR if brain_dir is None else brain_dir
    try:
        conv_dirs: list[Path] = []
        if conv_id:
            if (resolved_brain_dir / conv_id).is_dir():
                conv_dirs = [resolved_brain_dir / conv_id]
        elif resolved_brain_dir.is_dir():
            resolved_summaries_db = CLI_SUMMARIES_DB if summaries_db is None else summaries_db
            db_records, excluded_ids, has_ws = (
                _load_db_conversation_records(resolved_summaries_db)
                if repo_root is not None
                else ({}, set(), False)
            )
            conv_dirs = [
                d
                for d in resolved_brain_dir.iterdir()
                if d.is_dir()
                and not d.name.startswith(".")
                and (
                    repo_root is None
                    or conversation_belongs_to_repo(
                        d.name,
                        repo_root,
                        brain_dir=resolved_brain_dir,
                        summaries_db=resolved_summaries_db,
                        db_records=db_records,
                        excluded_ids=excluded_ids,
                        has_workspace_metadata=has_ws,
                    )
                )
            ]
        if not conv_dirs:
            return None
        latest_conv = max(conv_dirs, key=_get_conversation_mtime)
        for transcript_name in ("transcript_full.jsonl", "transcript.jsonl"):
            t_file = latest_conv / ".system_generated" / "logs" / transcript_name
            if not t_file.exists():
                continue
            if since_timestamp > 0 and t_file.stat().st_mtime < (since_timestamp - 2.0):
                continue
            try:
                lines = t_file.read_text(encoding="utf-8").splitlines()
                for line in reversed(lines[-30:]):
                    if not line.strip():
                        continue
                    try:
                        data = json.loads(line)
                    except Exception:
                        continue
                    step_ts = parse_iso_timestamp(data.get("created_at"))
                    if (
                        since_timestamp > 0
                        and step_ts is not None
                        and step_ts < (since_timestamp - 2.0)
                    ):
                        break
                    denial = parse_denial_from_step(data)
                    if denial is not None:
                        return denial
            except Exception:
                pass
    except Exception:
        pass
    return None


def extract_denied_permission(
    full_output: str,
    perm_hint: str | None = None,
    conv_id: str | None = None,
    since_timestamp: float = 0.0,
    *,
    brain_dir: Path | None = None,
    cli_log_file: Path | None = None,
    repo_root: Path | None = None,
    summaries_db: Path | None = None,
) -> tuple[str, str | None]:
    """Inspect CLI output, recent transcripts, or CLI logs to find denied permission and target."""
    resolved_brain_dir = CLI_BRAIN_DIR if brain_dir is None else brain_dir
    resolved_log_file = CLI_LOG_FILE if cli_log_file is None else cli_log_file

    perm_kind = "command"
    if perm_hint:
        if perm_hint in ("ReadUrlContent", "read_url_content", "read_url"):
            perm_kind = "read_url"
        else:
            perm_kind = perm_hint
    target: str | None = None

    # 1. Parse jetski output or explicit permission denial directly from session output
    m_jetski = re.search(
        r'a tool required the "([^"]+)" permission that headless mode cannot prompt for',
        full_output,
    )
    if m_jetski:
        perm_kind = m_jetski.group(1).strip()

    m_fail = re.search(
        r'permission check failed for (\w+)\s+("(?:[^"\\]|\\.)*")',
        full_output,
        re.DOTALL,
    )
    if m_fail:
        perm_kind = m_fail.group(1).strip()
        raw_target = m_fail.group(2).strip()
        try:
            target = json.loads(raw_target)
        except Exception:
            target = raw_target.strip('"')
        return perm_kind, target

    m_cmd = re.search(
        r"user denied permission to run command:\s*\n(.*?)(?:\nDo not attempt to circumvent|\Z)",
        full_output,
        re.DOTALL,
    )
    if m_cmd:
        target = m_cmd.group(1).strip()
        m_k = re.search(r"permission check failed for ([a-zA-Z0-9_]+)", full_output)
        if m_k:
            perm_kind = m_k.group(1).strip()
        return perm_kind, target

    # 2. Inspect conversation transcript for exact error and target
    try:
        conv_dirs: list[Path] = []
        if conv_id:
            if (resolved_brain_dir / conv_id).is_dir():
                conv_dirs = [resolved_brain_dir / conv_id]
        elif resolved_brain_dir.is_dir():
            resolved_summaries_db = CLI_SUMMARIES_DB if summaries_db is None else summaries_db
            db_records, excluded_ids, has_ws = (
                _load_db_conversation_records(resolved_summaries_db)
                if repo_root is not None
                else ({}, set(), False)
            )
            conv_dirs = [
                d
                for d in resolved_brain_dir.iterdir()
                if d.is_dir()
                and not d.name.startswith(".")
                and (
                    repo_root is None
                    or conversation_belongs_to_repo(
                        d.name,
                        repo_root,
                        brain_dir=resolved_brain_dir,
                        summaries_db=resolved_summaries_db,
                        db_records=db_records,
                        excluded_ids=excluded_ids,
                        has_workspace_metadata=has_ws,
                    )
                )
            ]

        if conv_dirs:
            latest_conv = max(conv_dirs, key=_get_conversation_mtime)
            for transcript_name in ("transcript_full.jsonl", "transcript.jsonl"):
                t_file = latest_conv / ".system_generated" / "logs" / transcript_name
                if not t_file.exists():
                    continue
                if since_timestamp > 0 and t_file.stat().st_mtime < (since_timestamp - 2.0):
                    continue
                try:
                    lines = t_file.read_text(encoding="utf-8").splitlines()
                    # First search backwards for explicit error message
                    for line in reversed(lines):
                        if not line.strip():
                            continue
                        try:
                            data = json.loads(line)
                        except Exception:
                            continue

                        step_ts = parse_iso_timestamp(data.get("created_at"))
                        if (
                            since_timestamp > 0
                            and step_ts is not None
                            and step_ts < (since_timestamp - 2.0)
                        ):
                            break

                        denial = parse_denial_from_step(data)
                        if denial is not None:
                            return denial

                    # If no explicit error string found, search for the most recent tool call
                    for line in reversed(lines):
                        if not line.strip():
                            continue
                        try:
                            data = json.loads(line)
                        except Exception:
                            continue

                        step_ts = parse_iso_timestamp(data.get("created_at"))
                        if (
                            since_timestamp > 0
                            and step_ts is not None
                            and step_ts < (since_timestamp - 2.0)
                        ):
                            break

                        tool_calls = list(data.get("tool_calls") or [])
                        step_update = data.get("step_update", {})
                        if step_update.get("tool_name"):
                            tool_calls.append(
                                {
                                    "name": step_update.get("tool_name"),
                                    "args": step_update.get("tool_info", {}).get("parameters", {}),
                                }
                            )

                        for tc in reversed(tool_calls):
                            name = tc.get("name", "")
                            args = tc.get("args", {})
                            if perm_kind == "write_file" and name in (
                                "write_to_file",
                                "replace_file_content",
                                "write_file",
                                "edit_file",
                            ):
                                raw_target = args.get("TargetFile") or args.get("Path")
                                if raw_target:
                                    raw_str = str(raw_target).strip()
                                    if raw_str.startswith('"') and raw_str.endswith('"'):
                                        try:
                                            target = json.loads(raw_str)
                                        except Exception:
                                            target = raw_str.strip('"')
                                    else:
                                        target = raw_str
                                    return perm_kind, target
                            elif perm_kind == "read_file" and name in (
                                "read_file",
                                "view_file",
                                "view_file_outline",
                            ):
                                raw_target = (
                                    args.get("Path")
                                    or args.get("AbsolutePath")
                                    or args.get("TargetFile")
                                )
                                if raw_target:
                                    raw_str = str(raw_target).strip()
                                    if raw_str.startswith('"') and raw_str.endswith('"'):
                                        try:
                                            target = json.loads(raw_str)
                                        except Exception:
                                            target = raw_str.strip('"')
                                    else:
                                        target = raw_str
                                    return "read_file", target
                            elif perm_kind in ("command", "unsandboxed") and name == "run_command":
                                raw_target = args.get("CommandLine")
                                if raw_target:
                                    raw_str = str(raw_target).strip()
                                    if raw_str.startswith('"') and raw_str.endswith('"'):
                                        try:
                                            target = json.loads(raw_str)
                                        except Exception:
                                            target = raw_str.strip('"')
                                    else:
                                        target = raw_str
                                    return perm_kind, target
                            elif perm_kind == "read_url" or name in (
                                "read_url_content",
                                "ReadUrlContent",
                                "read_url",
                            ):
                                raw_url = args.get("Url") or args.get("url")
                                if raw_url:
                                    raw_str = str(raw_url).strip()
                                    if raw_str.startswith('"') and raw_str.endswith('"'):
                                        try:
                                            target = json.loads(raw_str)
                                        except Exception:
                                            target = raw_str.strip('"')
                                    else:
                                        target = raw_str
                                    return "read_url", target
                except Exception as e:
                    logger.debug("Error inspecting transcript %s: %s", t_file, e)
    except Exception as e:
        logger.debug("Error accessing CLI brain dir: %s", e)

    # 3. Fallback to CLI log inspection
    if resolved_log_file.exists():
        try:
            lines = resolved_log_file.read_text(encoding="utf-8").splitlines()[-60:]
            for line in reversed(lines):
                m_soft = re.search(r'soft-denying tool confirmation "([^"]+)"', line)
                if m_soft:
                    tool_name = m_soft.group(1).strip()
                    if tool_name in ("ReadUrlContent", "read_url_content", "read_url"):
                        return "read_url", target
                    return tool_name, target
                m = re.search(r"([a-zA-Z0-9_]+)\(([^)]+)\)", line)
                if m:
                    return m.group(1).strip(), m.group(2).strip()
        except Exception:
            pass

    return perm_kind, target


_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_SCRATCH_MARKERS: tuple[str, ...] = (
    "/.gemini/antigravity/brain/",
    "/.gemini/antigravity-cli/brain/",
    "/scratch/",
)
_SHELL_METACHAR_RE = re.compile(r"(?:\|\||&&|[|;><`\n\r]|\$\(|<<|\b[12]>&[12]\b)")
_INLINE_SCRIPT_RE = re.compile(
    r"(?:^|\s)(?:python3?|bash|sh|zsh)\s+-[A-Za-z]*c\b|(?:^|\s)(?:node|perl|ruby)\s+-[A-Za-z]*e\b"
)
_FORGE_NUMERIC_ID_RE = re.compile(
    r"(?:\b(?:gh|glab)\b.*?(?:\s[#!]\d+|\s\d{2,}\b|/(?:merge_requests|pulls|pipelines|jobs|runs|discussions|notes|issues)/\d+))"
    r"|(?:\b\d{5,}\b)"
)
_DENIED_BINARIES: frozenset[str] = frozenset({"sudo", "curl", "wget", "eval"})
_SUBCOMMAND_CLIS: frozenset[str] = frozenset(
    {"gh", "glab", "git", "uv", "cargo", "npm", "pnpm", "docker", "kubectl", "terraform"}
)
_SAFE_SYSTEM_PATH_PREFIXES: tuple[str, ...] = (
    "/opt/",
    "/usr/",
    "/bin/",
    "/sbin/",
    "/Library/",
    "/System/",
    "/tmp",
    "/private/tmp",
    "/dev/",
)
_SAFE_HOME_CACHE_DIRS: tuple[str, ...] = (
    ".gradle",
    ".cache",
    ".local",
    ".cargo",
    ".rustup",
    ".npm",
    ".nvm",
    ".pyenv",
    ".uv",
    ".terraform.d",
    ".m2",
    ".ivy2",
    ".android",
    ".pub-cache",
)


def _path_belongs_to_foreign_repo(path_str: str, repo_root: Path | None) -> bool:
    """Return `True` if `path_str` is an absolute path pointing into a different repository."""
    if repo_root is None:
        return False
    cleaned = path_str.strip().strip("\"'").rstrip("/")
    if not cleaned.startswith("/"):
        return False

    repo_paths = normalize_repo_paths(repo_root)
    candidates = {cleaned}
    with contextlib.suppress(OSError):
        candidates.add(str(Path(cleaned).resolve()).rstrip("/"))
    if any(c == rp or c.startswith(f"{rp}/") for c in candidates for rp in repo_paths):
        return False

    # Any sibling directory under the same workspace parent (e.g. `.../Code/<other>`) is foreign
    parent_paths = [
        p
        for p in normalize_repo_paths(repo_root.parent)
        if p not in {"", "/", "/tmp", "/private/tmp", "/Users", "/home"}
    ]
    if any(c.startswith(f"{pp}/") for c in candidates for pp in parent_paths):
        return True

    if any(cleaned == p.rstrip("/") or cleaned.startswith(p) for p in _SAFE_SYSTEM_PATH_PREFIXES):
        return False

    home_str = str(Path.home()).rstrip("/")
    for cand in candidates:
        if home_str and cand.startswith(f"{home_str}/"):
            rel_home = cand[len(home_str) + 1 :]
            top_seg = rel_home.split("/", 1)[0]
            if top_seg in _SAFE_HOME_CACHE_DIRS:
                return False
        m_user_home = re.match(r"^/(?:Users|home)/[^/]+/([^/]+)(?:/(.*))?$", cand)
        if m_user_home:
            top_seg = m_user_home.group(1)
            rest_seg = m_user_home.group(2) or ""
            if top_seg in _SAFE_HOME_CACHE_DIRS:
                return False
            if top_seg == "Library" and rest_seg.startswith(("Android/", "Developer/", "Caches/")):
                return False

    return True


def _command_references_foreign_repo(command_str: str, repo_root: Path | None) -> bool:
    """Return `True` if any path argument inside `command_str` points into another repository."""
    if repo_root is None:
        return False
    try:
        tokens = shlex.split(command_str, posix=True)
    except ValueError:
        tokens = command_str.split()

    for tok in tokens:
        cand = tok
        if "=" in tok and not tok.startswith("/"):
            _, cand = tok.split("=", 1)
        cand = cand.strip("\"'")
        if cand.startswith("/") and _path_belongs_to_foreign_repo(cand, repo_root):
            return True
    return False


def _is_one_off_command_target(inner: str) -> bool:
    """Return `True` if `inner` contains UUIDs, scratch paths, pipes/redirects, `-c`, or IDs."""
    if _UUID_RE.search(inner):
        return True
    if any(marker in inner for marker in _SCRATCH_MARKERS):
        return True
    if _SHELL_METACHAR_RE.search(inner):
        return True
    if _INLINE_SCRIPT_RE.search(inner):
        return True
    if _FORGE_NUMERIC_ID_RE.search(inner):
        return True
    return len(inner) > 96


def extract_clean_command_prefix(command: str) -> str:
    """Extract a clean, prefix-matchable command or subcommand (`gh pr view`, `python3`)."""
    first_segment = re.split(r"(?:\|\||&&|[|;><\n\r])", command, maxsplit=1)[0].strip()
    if not first_segment:
        return ""

    binary = extract_command_prefix(first_segment)
    if not binary:
        return ""
    base_name = Path(binary).name
    if base_name in _DENIED_BINARIES:
        return ""
    if base_name == "rm":
        return ""

    try:
        tokens = shlex.split(first_segment, posix=True)
    except ValueError:
        tokens = first_segment.split()

    # Locate binary position after leading KEY=VAL / env tokens
    bin_idx = 0
    while bin_idx < len(tokens):
        tok = tokens[bin_idx]
        if tok == "env" or (
            "=" in tok and not tok.startswith("-") and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok)
        ):
            bin_idx += 1
            continue
        break

    if bin_idx >= len(tokens):
        return binary

    if base_name not in _SUBCOMMAND_CLIS:
        return binary

    prefix_parts = [binary]
    max_sub_tokens = 2 if base_name in {"gh", "glab"} else 1
    for sub_added, tok in enumerate(tokens[bin_idx + 1 :]):
        if sub_added >= max_sub_tokens:
            break
        if (
            not tok
            or tok == "*"
            or tok.startswith("-")
            or "/" in tok
            or "." in tok
            or ":" in tok
            or not re.match(r"^[a-z][a-z0-9_-]*$", tok)
        ):
            break
        prefix_parts.append(tok)

    return " ".join(prefix_parts)


def sanitize_agy_allow_rule(
    rule: str,
    repo_root: Path | None = None,
    *,
    isolate_repo: bool = True,
    rewrite_tainted_commands: bool = True,
) -> list[str]:
    """Validate and normalize an Antigravity `permissions.allow` rule into prefix-matchable form.

    Returns `[]` when the rule should be pruned (cross-repo path, UUID/scratch file rule,
    wildcard, or denied command), or one or more clean rules.
    """
    cleaned = rule.strip()
    if not cleaned or cleaned in {
        "command(*)",
        "write_file(*)",
        "unsandboxed(*)",
        "command(read_file(*))",
    }:
        return []

    m = re.match(r"^([a-zA-Z0-9_]+)\((.*)\)$", cleaned, re.DOTALL)
    if not m:
        return []
    kind = m.group(1).strip()
    inner = m.group(2).strip()
    if not inner:
        return []

    if kind == "write_file":
        if not inner.startswith("/") or "/*" in inner or inner == "*":
            return []
        if _UUID_RE.search(inner) or any(marker in inner for marker in _SCRATCH_MARKERS):
            return []
        if isolate_repo and repo_root is not None:
            repo_paths = normalize_repo_paths(repo_root)
            norm_inner = inner.rstrip("/")
            if not any(norm_inner == rp or norm_inner.startswith(f"{rp}/") for rp in repo_paths):
                return []
        return [f"write_file({inner})"]

    if kind == "read_file":
        if _UUID_RE.search(inner) or any(marker in inner for marker in _SCRATCH_MARKERS):
            return []
        if inner == "*":
            return [] if isolate_repo else ["read_file(*)"]
        if (
            isolate_repo
            and repo_root is not None
            and _path_belongs_to_foreign_repo(inner, repo_root)
        ):
            return []
        return [f"read_file({inner})"]

    if kind == "read_url":
        if _UUID_RE.search(inner) or "\n" in inner or "\r" in inner:
            return []
        return [f"read_url({inner})"]

    if kind in ("command", "unsandboxed"):
        base_inner = inner[:-2].strip() if inner.endswith(" *") else inner
        if not base_inner or base_inner == "*":
            return []
        if (
            isolate_repo
            and repo_root is not None
            and _command_references_foreign_repo(base_inner, repo_root)
        ):
            return []
        lead_bin = extract_command_prefix(base_inner)
        if Path(lead_bin).name in _DENIED_BINARIES or base_inner.startswith("rm -rf"):
            return []
        if _is_one_off_command_target(base_inner):
            if not rewrite_tainted_commands:
                return []
            clean_prefix = extract_clean_command_prefix(base_inner)
            if not clean_prefix:
                return []
            if (
                isolate_repo
                and repo_root is not None
                and _command_references_foreign_repo(clean_prefix, repo_root)
            ):
                return []
            return [f"{kind}({clean_prefix})", f"{kind}({clean_prefix} *)"]
        return [cleaned]

    if _UUID_RE.search(inner) or any(marker in inner for marker in _SCRATCH_MARKERS):
        return []
    return [cleaned]


def sanitize_agy_settings_file(
    settings_file: Path,
    repo_root: Path | None = None,
    *,
    isolate_repo: bool = True,
) -> int:
    """Sanitize `.daemon/agy-settings.json` in place, returning count of pruned/rewritten rules."""
    if not settings_file.is_file():
        return 0

    inferred_root = repo_root
    if inferred_root is None and settings_file.parent.name == ".daemon":
        inferred_root = settings_file.parent.parent

    try:
        raw = json.loads(settings_file.read_text(encoding="utf-8"))
    except Exception:
        return 0
    if not isinstance(raw, dict):
        return 0

    pruned_or_rewritten = 0
    if isolate_repo and inferred_root is not None:
        expected_ws = list(dict.fromkeys([str(inferred_root), str(inferred_root.resolve())]))
        if settings_file.name == "agy-settings.json":
            expected_ws = [str(inferred_root.resolve())]
        old_ws = raw.get("trustedWorkspaces")
        if isinstance(old_ws, list):
            foreign_ws = [w for w in old_ws if str(w) not in set(expected_ws)]
            pruned_or_rewritten += len(foreign_ws)
        raw["trustedWorkspaces"] = expected_ws

    perms = raw.get("permissions")
    if isinstance(perms, dict):
        old_allow = perms.get("allow")
        if isinstance(old_allow, list):
            new_allow: list[str] = []
            for entry in old_allow:
                if not isinstance(entry, str):
                    pruned_or_rewritten += 1
                    continue
                sanitized = sanitize_agy_allow_rule(
                    entry,
                    inferred_root,
                    isolate_repo=isolate_repo,
                    rewrite_tainted_commands=True,
                )
                if sanitized != [entry.strip()]:
                    pruned_or_rewritten += 1
                for s_rule in sanitized:
                    if s_rule not in new_allow:
                        new_allow.append(s_rule)
            perms["allow"] = new_allow

        old_ask = perms.get("ask")
        if isinstance(old_ask, list):
            perms["ask"] = [
                a
                for a in old_ask
                if a not in ("command(*)", "write_file(*)", "read_file(*)", "unsandboxed(*)")
            ]

    try:
        tmp_path = settings_file.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(settings_file)
    except OSError as exc:
        logger.debug("Could not write sanitized settings to %s: %s", settings_file, exc)

    return pruned_or_rewritten


def _is_rule_safe_to_import_for_repo(rule: str, repo_root: Path) -> bool:
    """Return `True` if a global `settings.json` allow rule is safe to inherit for `repo_root`."""
    cleaned = rule.strip()
    if not cleaned or cleaned.startswith("write_file("):
        return False
    sanitized = sanitize_agy_allow_rule(
        cleaned,
        repo_root,
        isolate_repo=True,
        rewrite_tainted_commands=False,
    )
    return sanitized == [cleaned]


def initialize_baseline_permissions(
    *,
    settings_file: Path | None = None,
    repo_root: Path | None = None,
    safe_baseline_allow: list[str] | None = None,
    default_deny: list[str] | None = None,
    isolate_repo: bool = False,
    global_settings_file: Path | None = None,
) -> None:
    """Configure least-privilege permissions in settings.json."""
    resolved_settings = SETTINGS_FILE if settings_file is None else settings_file
    resolved_repo_root = Path.cwd() if repo_root is None else repo_root
    resolved_allow = (
        build_safe_baseline_allow(
            resolved_repo_root,
            alt_repo_root=None if isolate_repo else ALT_REPO_ROOT,
        )
        if safe_baseline_allow is None
        else safe_baseline_allow
    )
    resolved_deny = build_default_deny() if default_deny is None else default_deny

    try:
        data: dict[str, Any] = {}
        if resolved_settings.exists():
            try:
                data = json.loads(resolved_settings.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        elif isolate_repo:
            seed_source = SETTINGS_FILE if global_settings_file is None else global_settings_file
            if seed_source.is_file() and seed_source != resolved_settings:
                with contextlib.suppress(Exception):
                    seed_data = json.loads(seed_source.read_text(encoding="utf-8"))
                    if isinstance(seed_data, dict):
                        for k, v in seed_data.items():
                            if k not in ("permissions", "trustedWorkspaces"):
                                data[k] = v
                        seed_perms = seed_data.get("permissions")
                        if isinstance(seed_perms, dict):
                            inherited_allow = [
                                str(r)
                                for r in seed_perms.get("allow", [])
                                if isinstance(r, str)
                                and _is_rule_safe_to_import_for_repo(r, resolved_repo_root)
                            ]
                            data["permissions"] = {
                                "allow": inherited_allow,
                                "ask": [],
                                "deny": [
                                    str(r) for r in seed_perms.get("deny", []) if isinstance(r, str)
                                ],
                            }

        # 1. Set toolPermission to proceed-in-sandbox
        data["toolPermission"] = "proceed-in-sandbox"

        # 2. Add repo paths to trustedWorkspaces (strictly scoped when isolate_repo=True)
        repo_ws_entries = (
            [str(resolved_repo_root.resolve())]
            if isolate_repo and resolved_settings.name == "agy-settings.json"
            else list(dict.fromkeys([str(resolved_repo_root), str(resolved_repo_root.resolve())]))
        )
        if isolate_repo:
            data["trustedWorkspaces"] = repo_ws_entries
        else:
            trusted: list[str] = data.setdefault("trustedWorkspaces", [])
            for p in repo_ws_entries:
                if p not in trusted:
                    trusted.append(p)

        perms: dict[str, Any] = data.setdefault("permissions", {})
        allow_list: list[str] = perms.setdefault("allow", [])
        ask_list: list[str] = perms.setdefault("ask", [])
        deny_list: list[str] = perms.setdefault("deny", [])

        # 3. Remove dangerous blanket wildcards, cross-repo paths, and one-off tainted rules
        if "command(*)" in allow_list:
            allow_list.remove("command(*)")
            logger.info("Removed blanket 'command(*)' from allowlist.")

        cleaned_allow: list[str] = []
        for r in allow_list:
            if not isinstance(r, str):
                continue
            for norm_r in sanitize_agy_allow_rule(
                r,
                resolved_repo_root if isolate_repo else None,
                isolate_repo=isolate_repo,
                rewrite_tainted_commands=True,
            ):
                if norm_r not in cleaned_allow:
                    cleaned_allow.append(norm_r)
        perms["allow"] = cleaned_allow
        allow_list = perms["allow"]

        perms["deny"] = [
            r
            for r in deny_list
            if not (
                r.startswith("write_file(")
                and (
                    not r.startswith("write_file(/")
                    or "/*" in r
                    or "/.git" in r
                    or r.endswith("/.git)")
                    or r.endswith("/.git/)")
                )
            )
        ]
        deny_list = perms["deny"]

        # 4. Remove blanket ask rules so granular allow rules take effect
        for item in ("command(*)", "write_file(*)", "read_file(*)", "unsandboxed(*)"):
            if item in ask_list:
                ask_list.remove(item)
                logger.info("Removed '%s' from ask list to enable granular allow rules.", item)

        # 5. Add safe baseline commands
        for rule in resolved_allow:
            if rule not in allow_list:
                allow_list.append(rule)

        # 6. Add dangerous commands to deny
        for rule in resolved_deny:
            if rule not in deny_list:
                deny_list.append(rule)

        resolved_settings.parent.mkdir(parents=True, exist_ok=True)
        resolved_settings.write_text(json.dumps(data, indent=2), encoding="utf-8")
        logger.info("Initialized least-privilege permissions in %s", resolved_settings)
    except Exception as e:
        logger.warning("Could not initialize permissions in settings.json: %s", e)


def add_allowed_rules(
    rules: list[str] | str,
    *,
    settings_file: Path | None = None,
    repo_root: Path | None = None,
) -> None:
    """Add verified, sanitized rule(s) to permissions.allow in settings.json."""
    resolved_settings = SETTINGS_FILE if settings_file is None else settings_file
    rule_list = [rules] if isinstance(rules, str) else rules
    is_repo_settings = resolved_settings.name == "agy-settings.json" or repo_root is not None
    effective_repo = repo_root
    if effective_repo is None and resolved_settings.parent.name == ".daemon":
        effective_repo = resolved_settings.parent.parent

    try:
        data: dict[str, Any] = {}
        if resolved_settings.exists():
            try:
                data = json.loads(resolved_settings.read_text(encoding="utf-8"))
            except Exception:
                data = {}

        perms = data.setdefault("permissions", {})
        allow_list: list[str] = perms.setdefault("allow", [])
        for raw_rule in rule_list:
            sanitized_rules = sanitize_agy_allow_rule(
                raw_rule,
                effective_repo if is_repo_settings else None,
                isolate_repo=is_repo_settings,
                rewrite_tainted_commands=True,
            )
            for rule in sanitized_rules:
                if rule not in allow_list:
                    allow_list.append(rule)
                    logger.info("[+] Whitelisted rule: %s", rule)

        resolved_settings.parent.mkdir(parents=True, exist_ok=True)
        resolved_settings.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception as e:
        logger.error("Failed to write rule to settings.json: %s", e)


def _expand_tmp_path_aliases(path_str: str) -> list[str]:
    """Return `path_str` plus macOS `/tmp` <-> `/private/tmp` and resolved aliases."""
    aliases: list[str] = [path_str]
    if path_str == "/private/tmp":
        aliases.append("/tmp")
    elif path_str.startswith("/private/tmp/"):
        aliases.append("/tmp/" + path_str.removeprefix("/private/tmp/"))
    elif path_str == "/tmp":
        aliases.append("/private/tmp")
    elif path_str.startswith("/tmp/"):
        aliases.append("/private/tmp/" + path_str.removeprefix("/tmp/"))

    with contextlib.suppress(OSError):
        resolved = str(Path(path_str).resolve())
        if resolved not in aliases:
            aliases.append(resolved)

    deduped: list[str] = []
    for item in aliases:
        if item and item not in deduped:
            deduped.append(item)
    return deduped


def build_read_file_allow_rules(
    target: str,
    *,
    directory_scope: bool = False,
) -> list[str]:
    """Build `read_file(...)` allowlist rules for a file or its enclosing directory."""
    cleaned = target.strip()
    if not cleaned:
        return []

    rules: list[str] = []
    if directory_scope:
        if cleaned.startswith(("/private/tmp/", "/tmp/")):
            rel = cleaned.removeprefix("/private/tmp/").removeprefix("/tmp/").strip("/")
            parts = [seg for seg in rel.split("/") if seg]
            if len(parts) >= 2 or (len(parts) == 1 and cleaned.endswith("/")):
                base_dir = f"/private/tmp/{parts[0]}"
            elif len(parts) == 1:
                with contextlib.suppress(OSError):
                    if Path(cleaned).is_dir():
                        base_dir = f"/private/tmp/{parts[0]}"
                    else:
                        base_dir = "/private/tmp"
                if "base_dir" not in locals():
                    base_dir = "/private/tmp"
            else:
                base_dir = "/private/tmp"
        else:
            p = Path(cleaned.rstrip("/"))
            is_dir = cleaned.endswith("/")
            if not is_dir:
                with contextlib.suppress(OSError):
                    is_dir = p.is_dir()
            base_dir = str(p if is_dir else p.parent)

        for alias in _expand_tmp_path_aliases(base_dir.rstrip("/")):
            for candidate in (f"read_file({alias})", f"read_file({alias}/)"):
                if candidate not in rules:
                    rules.append(candidate)
        return rules

    for alias in _expand_tmp_path_aliases(cleaned.rstrip("/")):
        rule = f"read_file({alias})"
        if rule not in rules:
            rules.append(rule)
        if cleaned.endswith("/"):
            slash_rule = f"read_file({alias}/)"
            if slash_rule not in rules:
                rules.append(slash_rule)
    return rules


def whitelist_command_in_settings(
    command_or_prefix: str,
    *,
    perm_kind: str = "command",
    prefix_only: bool = False,
    settings_file: Path | None = None,
    repo_root: Path | None = None,
) -> list[str]:
    """Whitelist a clean executable/subcommand prefix in Antigravity `settings.json`."""
    kind = perm_kind if perm_kind in ("command", "unsandboxed") else "command"
    target = command_or_prefix.strip()
    if not target:
        return []
    resolved_settings = SETTINGS_FILE if settings_file is None else settings_file
    effective_repo = repo_root
    if effective_repo is None and resolved_settings.parent.name == ".daemon":
        effective_repo = resolved_settings.parent.parent
    is_repo_isolated = resolved_settings.name == "agy-settings.json" or repo_root is not None

    if is_repo_isolated and _command_references_foreign_repo(target, effective_repo):
        return []

    if prefix_only:
        prefix = extract_command_prefix(target) or target.split()[0]
        if Path(prefix).name in _DENIED_BINARIES:
            return []
        rules = [f"{kind}({prefix})", f"{kind}({prefix} *)"]
    elif _is_one_off_command_target(target):
        clean_prefix = extract_clean_command_prefix(target)
        if not clean_prefix:
            return []
        rules = [f"{kind}({clean_prefix})", f"{kind}({clean_prefix} *)"]
    else:
        lead_bin = extract_command_prefix(target)
        if Path(lead_bin).name in _DENIED_BINARIES or target.startswith("rm -rf"):
            return []
        rules = [f"{kind}({target})"]
        if f"{kind}({target} *)" not in rules:
            rules.append(f"{kind}({target} *)")
    add_allowed_rules(rules, settings_file=settings_file, repo_root=repo_root)
    return rules


def whitelist_url_in_settings(
    url_or_pattern: str,
    *,
    domain_wide: bool = False,
    settings_file: Path | None = None,
) -> str:
    """Whitelist a `read_url(...)` specific URL or domain pattern in `settings.json`."""
    raw = url_or_pattern.strip()
    if raw.startswith("read_url(") and raw.endswith(")"):
        rule = raw
    elif domain_wide:
        domain = ""
        with contextlib.suppress(Exception):
            domain = urllib.parse.urlparse(raw).netloc
        rule = f"read_url({domain}/*)" if domain else f"read_url({raw or '*'})"
    else:
        rule = f"read_url({raw})" if raw else "read_url(*)"
    add_allowed_rules(rule, settings_file=settings_file)
    return rule


def is_transient_session_error(full_output: str, returncode: int) -> tuple[bool, str]:
    """Check if session failed due to a transient API, HTTP, or network error."""
    full_lower = full_output.lower()

    # 1. Check AGY_ERROR JSON payload
    match = re.search(r"AGY_ERROR:\s*(\{.*?\})", full_output)
    if match:
        try:
            err_data = json.loads(match.group(1))
            code = err_data.get("error_code")
            status = str(err_data.get("status") or "").upper()
            kind = err_data.get("code_kind")
            short_err = str(err_data.get("short_error") or "")
            short_lower = short_err.lower()

            if (
                code in (429, 500, 502, 503, 504)
                or status in ("INTERNAL", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "DEADLINE_EXCEEDED")
                or kind == "http"
            ):
                return True, short_err or f"API error {code} ({status})"

            for pattern, desc in NETWORK_AND_TRANSIENT_PATTERNS:
                if pattern in short_lower:
                    return True, desc
        except Exception:
            pass

    # 2. Check full output for known network/transient error patterns
    for pattern, desc in NETWORK_AND_TRANSIENT_PATTERNS:
        if pattern in full_lower:
            return True, desc

    return False, ""


class AntigravityAgent(AgentBackend):
    """Google Antigravity CLI (`agy`) backend implementation."""

    name: str = "antigravity"

    def __init__(
        self,
        *,
        agy_bin: str = "agy",
        model: str | None = DEFAULT_MODEL,
        effort: str | None = DEFAULT_EFFORT,
        cli_dir: Path | None = None,
        brain_dir: Path | None = None,
        summaries_db: Path | None = None,
        cli_log_file: Path | None = None,
        settings_file: Path | None = None,
        session_state_file: Path | None = None,
        repo_root: Path | None = None,
        extra_bin_paths: list[Path] | None = None,
    ) -> None:
        self.agy_bin = agy_bin
        self.model = model
        self.effort = effort
        base_dir = CLI_DIR if cli_dir is None else cli_dir
        self.cli_dir = base_dir
        self.brain_dir = (base_dir / "brain") if brain_dir is None else brain_dir
        self.summaries_db = (
            (base_dir / "conversation_summaries.db") if summaries_db is None else summaries_db
        )
        self.cli_log_file = (base_dir / "cli.log") if cli_log_file is None else cli_log_file
        self.settings_file = (
            (base_dir / "settings.json") if settings_file is None else settings_file
        )
        self.session_state_file = session_state_file
        self.repo_root = repo_root
        self._custom_cli_log_file = cli_log_file is not None
        self._custom_settings_file = settings_file is not None
        self.extra_bin_paths = (
            [
                Path.home() / ".local" / "bin",
                Path("/opt/homebrew/bin"),
                Path("/usr/local/bin"),
            ]
            if extra_bin_paths is None
            else extra_bin_paths
        )
        self._last_turn_output: str = ""

    def check_available(self) -> tuple[bool, str]:
        """Return `(True, binary_path)` if `agy` is available, else `(False, reason)`."""
        found = find_binary(self.agy_bin, self.extra_bin_paths)
        if found:
            return True, found
        return False, f"Antigravity CLI ('{self.agy_bin}') not found in PATH or ~/.local/bin/agy"

    def build_command(
        self,
        prompt: str,
        session_id: str | None = None,
    ) -> list[str]:
        """Build headless `agy chat -m agent [-r <id>] <prompt>` without `--project`."""
        ok, resolved = self.check_available()
        binary = resolved if ok else self.agy_bin
        cmd = [binary, "chat", "-m", "agent"]
        if session_id:
            cmd.extend(["-r", session_id])
        if self.model:
            cmd.extend(["--model", self.model])
        if self.effort:
            cmd.extend(["--effort", self.effort])
        cmd.append(prompt)
        return cmd

    def run_turn(
        self,
        prompt: str,
        repo_root: Path,
        session_id: str | None = None,
        timeout: int = 1800,
        cli_log_path: Path | None = None,
    ) -> AgentSessionResult:
        """Execute a single headless Antigravity turn and return normalized `AgentSessionResult`."""
        log_path = self.cli_log_file if cli_log_path is None else cli_log_path
        cli_log_offset = log_path.stat().st_size if log_path.exists() else 0
        turn_start_time = time.time()
        cmd = self.build_command(prompt, session_id=session_id)
        if self._custom_settings_file and self.settings_file.is_file():
            cmd[1:1] = ["--settings", str(self.settings_file)]
        if self._custom_cli_log_file:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            cmd[1:1] = ["--log-file", str(log_path)]

        try:
            proc = subprocess.run(
                cmd,
                cwd=repo_root,
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            exit_code = proc.returncode
            stdout_str = proc.stdout or ""
            stderr_str = proc.stderr or ""
            full_output = stdout_str + ("\n" + stderr_str if stderr_str else "")
        except subprocess.TimeoutExpired as exc:
            exit_code = 124
            out = (
                exc.stdout.decode("utf-8", errors="replace")
                if isinstance(exc.stdout, bytes)
                else str(exc.stdout or "")
            )
            err = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else str(exc.stderr or "")
            )
            full_output = out + ("\n" + err if err else "")
            stderr_str = f"Antigravity turn timed out after {timeout}s"

        self._last_turn_output = full_output
        resolved_session_id = session_id or self.get_latest_session_id(
            repo_root, since_timestamp=turn_start_time
        )
        if resolved_session_id and self.session_state_file is not None:
            save_repo_session_id(
                self.session_state_file,
                repo_root=repo_root,
                conv_id=resolved_session_id,
            )
        last_response = ""
        if resolved_session_id:
            last_response = self.extract_last_response(resolved_session_id, cli_log_path=log_path)
        if not last_response:
            last_response = full_output.strip()

        is_transient, transient_reason = is_transient_session_error(full_output, exit_code)
        completed_normally = exit_code == 0 and not is_transient
        error_message: str | None = None
        if not completed_normally:
            if is_transient and transient_reason:
                error_message = transient_reason
            else:
                error_message = (
                    stderr_str.strip()
                    or full_output.strip()
                    or f"Antigravity exited with code {exit_code}"
                )

        return AgentSessionResult(
            session_id=resolved_session_id,
            exit_code=exit_code,
            completed_normally=completed_normally,
            error_message=error_message,
            last_response=last_response,
            cli_log_offset=cli_log_offset,
            turn_start_time=turn_start_time,
        )

    def get_latest_session_id(
        self,
        repo_root: Path,
        since_timestamp: float | None = None,
    ) -> str | None:
        """Resolve the latest conversation ID for `repo_root` from `summaries_db` or `brain/`."""
        if since_timestamp is None and self.session_state_file is not None:
            recovered = recover_repo_conversation_id(
                repo_root,
                session_state_file=self.session_state_file,
                brain_dir=self.brain_dir,
                summaries_db=self.summaries_db,
            )
            if recovered:
                return recovered
        return get_latest_conversation_id(
            since_timestamp=0.0 if since_timestamp is None else since_timestamp,
            brain_dir=self.brain_dir,
            summaries_db=self.summaries_db,
            repo_root=repo_root,
        )

    def get_session_status(
        self,
        session_id: str,
        since_timestamp: float | None = None,
    ) -> tuple[bool, str | None]:
        """Return `(True, summary)` if active/recent transcript status exists for `session_id`."""
        status = get_session_transcript_status(
            session_id,
            since_timestamp=0.0 if since_timestamp is None else since_timestamp,
            brain_dir=self.brain_dir,
            repo_root=self.repo_root,
            summaries_db=self.summaries_db,
        )
        if status is None:
            return False, None
        step_idx, desc = status
        return True, f"Step {step_idx}: {desc}"

    def get_heartbeat(
        self,
        session_id: str | None,
        since_timestamp: float | None = None,
    ) -> HeartbeatInfo:
        """Return a `HeartbeatInfo` snapshot for `session_id`."""
        status = get_session_transcript_status(
            session_id,
            since_timestamp=0.0 if since_timestamp is None else since_timestamp,
            brain_dir=self.brain_dir,
            repo_root=self.repo_root,
            summaries_db=self.summaries_db,
        )
        if status is None:
            return HeartbeatInfo(active=False, summary="", updated_at=0.0)
        step_idx, desc = status
        updated_at = time.time()
        if session_id and (self.brain_dir / session_id).is_dir():
            with contextlib.suppress(OSError):
                updated_at = _get_conversation_mtime(self.brain_dir / session_id)
        summary = f"Step {step_idx}: {desc}"
        return HeartbeatInfo(active=True, summary=summary, updated_at=updated_at)

    def extract_last_response(
        self,
        session_id: str,
        cli_log_path: Path | None = None,
    ) -> str:
        """Return the concluding planner response for `session_id`."""
        return extract_last_agent_response(
            conv_id=session_id,
            brain_dir=self.brain_dir,
            cli_log_path=self.cli_log_file if cli_log_path is None else cli_log_path,
            repo_root=self.repo_root,
            summaries_db=self.summaries_db,
        )

    def detect_permission_denials(
        self,
        session_id: str | None,
        cli_log_path: Path | None,
        cli_log_offset: int = 0,
        turn_start_time: float | None = None,
    ) -> list[PermissionDenial]:
        """Detect turn-scoped permission denials from `cli.log` and conversation transcripts."""
        log_path = self.cli_log_file if cli_log_path is None else cli_log_path
        since_ts = 0.0 if turn_start_time is None else turn_start_time

        soft_denied_tool = check_recent_soft_denial_in_cli_log(
            since_offset=cli_log_offset,
            cli_log_file=log_path,
        )
        transcript_denial = check_recent_transcript_denial(
            since_timestamp=since_ts,
            conv_id=session_id,
            brain_dir=self.brain_dir,
            repo_root=self.repo_root,
            summaries_db=self.summaries_db,
        )

        has_output_denial = bool(
            self._last_turn_output
            and (
                "jetski: no output produced" in self._last_turn_output
                or "auto-denied" in self._last_turn_output
                or "permission check failed" in self._last_turn_output
                or "user denied permission" in self._last_turn_output
            )
        )

        perm_info: tuple[str, str | None] | None = None
        if transcript_denial and (transcript_denial[0] or transcript_denial[1]):
            perm_info = transcript_denial
        elif soft_denied_tool or has_output_denial:
            perm_info = extract_denied_permission(
                self._last_turn_output,
                perm_hint=soft_denied_tool,
                conv_id=session_id,
                since_timestamp=since_ts,
                brain_dir=self.brain_dir,
                cli_log_file=log_path,
                repo_root=self.repo_root,
                summaries_db=self.summaries_db,
            )

        if perm_info is None:
            return []

        perm_kind, target = perm_info
        resource = target or ""
        cmd_prefix: str | None = None
        if perm_kind in ("command", "unsandboxed") and resource:
            cmd_prefix = extract_command_prefix(resource) or None

        raw_reason = f"{perm_kind}({resource})" if resource else perm_kind
        return [
            PermissionDenial(
                tool_name=perm_kind,
                resource=resource,
                command_prefix=cmd_prefix,
                raw_reason=raw_reason,
            )
        ]

    def whitelist_denial(
        self,
        denial: PermissionDenial,
        repo_root: Path,
    ) -> bool:
        """Persist an allow rule for `denial` in `settings.json`."""
        try:
            if denial.tool_name == "read_url":
                whitelist_url_in_settings(
                    denial.resource,
                    settings_file=self.settings_file,
                )
            elif denial.tool_name == "write_file":
                if denial.resource:
                    add_allowed_rules(
                        f"write_file({denial.resource})",
                        settings_file=self.settings_file,
                    )
                else:
                    add_allowed_rules(
                        [
                            f"write_file({repo_root})",
                            f"write_file({repo_root}/)",
                            f"write_file({repo_root.resolve()})",
                            f"write_file({repo_root.resolve()}/)",
                        ],
                        settings_file=self.settings_file,
                    )
            elif denial.tool_name == "read_file":
                if denial.resource:
                    rules = build_read_file_allow_rules(denial.resource, directory_scope=True)
                    add_allowed_rules(rules, settings_file=self.settings_file)
                else:
                    return False
            elif denial.tool_name in ("command", "unsandboxed"):
                target = denial.resource or denial.command_prefix or ""
                if not target:
                    return False
                whitelist_command_in_settings(
                    target,
                    perm_kind=denial.tool_name,
                    settings_file=self.settings_file,
                )
            else:
                rule = (
                    f"{denial.tool_name}({denial.resource})"
                    if denial.resource
                    else f"{denial.tool_name}(*)"
                )
                add_allowed_rules(rule, settings_file=self.settings_file)
            return True
        except Exception:
            return False
