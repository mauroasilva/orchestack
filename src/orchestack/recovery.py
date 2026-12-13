# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Zero-token Python pre-flight sync, CI/security report extraction, and Repair Context Pack."""

from __future__ import annotations

import contextlib
import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orchestack.daemon_state import ConversationKind

MAX_REPAIR_CONTEXT_PACK_BYTES = 5600

_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]"
)
_GITLAB_SECTION_RE = re.compile(r"section_(?:start|end):\d+:[^\s\r\n]+\r?")
_GH_GROUP_RE = re.compile(r"^##\[(?:group|endgroup|command)\].*$", re.IGNORECASE)
_GH_TIMESTAMP_PREFIX_RE = re.compile(
    r"^(?:[^\t]+\t[^\t]+\t)?\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s*"
)
_NOISY_PROGRESS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^(?:Pulling fs layer|Waiting|Verifying Checksum|Download complete|Pull complete"
        r"|Already exists|Downloading\s*\[|Extracting\s*\[|Digest:\s*sha256:|Status:\s*Downloaded"
        r"|Pulling image\b|Successfully pulled image\b|Pulling docker image\b"
        r"|Created container\b|Started container\b"
        r"|(?:Downloading|Extracting|Uploading|Fetched)\b.*\b\d{1,3}%)",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*\d+%\s*\|[█▏▎▍▌▋▊▉\s#-]+\|"),
    re.compile(
        r"^(?:Running with gitlab-runner|Using Docker executor|Using docker image"
        r"|Using Kubernetes executor|Using Kubernetes namespace|Using attach strategy"
        r"|Using FF_[A-Z0-9_]+|Preparing the \"(?:kubernetes|docker[^\"]*|shell|custom)\""
        r"|Waiting for pod\b|ContainersNotReady|ContainersNotInitialized|PodScheduled"
        r"|Preparing environment|Running on runner-|Getting source from Git repository"
        r"|Fetching changes|Initialized empty Git repository|Created fresh repository"
        r"|Checking out [0-9a-f]{7,40} as detached HEAD|Skipping Git submodules setup"
        r"|Executing \"step_script\" stage|Restoring cache|Saving cache"
        r"|Uploading artifacts|Cleaning up project directory)",
        re.IGNORECASE,
    ),
    re.compile(r"^\.+$\s*"),
)
_ERROR_LINE_RE = re.compile(
    r"(?:ERROR:|\[FAIL\]|\bFAIL\b|Traceback|AssertionError"
    r"|\b(?:error|failed|failure|exception|fatal|violation|denied|vulnerability"
    r"|syntaxerror|typeerror|valueerror)\b)",
    re.IGNORECASE,
)
_STRONG_ERROR_ANCHOR_RE = re.compile(
    r"(?:ERROR:|\[FAIL\]|\bFAIL(?:ED|URE)?\b|Traceback \(most recent call last\)|Traceback\b"
    r"|AssertionError|\b[A-Z][A-Za-z0-9_]*(?:Error|Exception):)"
)
_EXCLUSION_FINDING_RE = re.compile(
    r"(?P<severity>CRITICAL|HIGH|MEDIUM|LOW|ERROR|FAIL)\s*[:|\-\]]+\s*"
    r"(?:\[(?P<id>[A-Za-z0-9_.:-]+)\]\s*)?"
    r"(?P<file>[A-Za-z0-9_./-]+\.[A-Za-z0-9]+)(?::(?P<line>\d+))?\s*[:\-—]+\s*(?P<msg>.+)",
    re.IGNORECASE,
)

RunCmdFn = Callable[..., subprocess.CompletedProcess[str]]


def _default_run_cmd(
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


@dataclass
class PreFlightSyncResult:
    """Outcome of zero-token Python pre-flight `origin/<default_branch>` check."""

    fetched: bool = False
    diverged: bool = False
    commits_behind: int = 0
    merge_base: str = ""
    divergence_log_stat: str = ""
    merge_attempted: bool = False
    merged_cleanly: bool = False
    conflict_files: list[str] = field(default_factory=list)


def run_preflight_origin_sync(
    repo_root: Path,
    base_branch: str = "main",
    *,
    auto_merge: bool = False,
    run_cmd_fn: RunCmdFn | None = None,
) -> PreFlightSyncResult:
    """Fetch `origin/<base_branch>`, inspect divergence from merge-base, and optionally merge."""
    runner = run_cmd_fn or _default_run_cmd
    result = PreFlightSyncResult()

    try:
        fetch_res = runner(
            ["git", "fetch", "origin", base_branch],
            cwd=repo_root,
            check=False,
        )
        result.fetched = fetch_res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return result

    if not result.fetched:
        return result

    mb_res = runner(
        ["git", "merge-base", "HEAD", f"origin/{base_branch}"],
        cwd=repo_root,
        check=False,
    )
    if mb_res.returncode != 0 or not mb_res.stdout.strip():
        return result

    merge_base = mb_res.stdout.strip()
    result.merge_base = merge_base

    cnt_res = runner(
        ["git", "rev-list", "--count", f"{merge_base}..origin/{base_branch}"],
        cwd=repo_root,
        check=False,
    )
    behind = (
        int(cnt_res.stdout.strip())
        if cnt_res.returncode == 0 and cnt_res.stdout.strip().isdigit()
        else 0
    )
    result.commits_behind = behind
    if behind <= 0:
        return result

    result.diverged = True
    log_res = runner(
        ["git", "log", "--oneline", "--stat", f"{merge_base}..origin/{base_branch}"],
        cwd=repo_root,
        check=False,
    )
    if log_res.returncode == 0 and log_res.stdout:
        result.divergence_log_stat = _truncate_utf8(log_res.stdout.strip(), 1500)

    if auto_merge:
        result.merge_attempted = True
        merge_res = runner(
            ["git", "merge", "--no-edit", f"origin/{base_branch}"],
            cwd=repo_root,
            check=False,
        )
        if merge_res.returncode == 0:
            result.merged_cleanly = True
        else:
            conflicts_res = runner(
                ["git", "diff", "--name-only", "--diff-filter=U"],
                cwd=repo_root,
                check=False,
            )
            if conflicts_res.returncode == 0 and conflicts_res.stdout:
                result.conflict_files = [
                    ln.strip() for ln in conflicts_res.stdout.splitlines() if ln.strip()
                ]
            runner(["git", "merge", "--abort"], cwd=repo_root, check=False)

    return result


def format_preflight_sync_section(
    sync: PreFlightSyncResult,
    base_branch: str = "main",
) -> str:
    """Format a concise markdown section summarizing `origin/<base_branch>` divergence."""
    if not sync.diverged:
        return ""
    lines = [
        f"### Pre-Flight `origin/{base_branch}` Sync "
        f"({sync.commits_behind} new commit(s) upstream):"
    ]
    if sync.merge_attempted:
        if sync.merged_cleanly:
            lines.append(
                f"- `origin/{base_branch}` was cleanly merged into the current branch "
                "before this turn."
            )
        elif sync.conflict_files:
            conflict_str = ", ".join(f"`{p}`" for p in sync.conflict_files[:15])
            lines.append(
                f"- Automatic merge of `origin/{base_branch}` had conflicts (aborted cleanly). "
                f"Conflicting files: {conflict_str}"
            )
        else:
            lines.append(
                f"- Automatic merge of `origin/{base_branch}` did not complete cleanly "
                "and was aborted."
            )
    if sync.divergence_log_stat:
        lines.append(f"```text\n{sync.divergence_log_stat}\n```")
    return "\n".join(lines)


def _extract_salient_error_lines(lines: Sequence[str], budget: int) -> list[str]:
    """Extract salient error/traceback blocks from `lines` up to `budget` lines."""
    if budget <= 0 or not lines:
        return []
    selected_indices: set[int] = set()
    in_traceback = False
    for idx, ln in enumerate(lines):
        if "Traceback" in ln:
            in_traceback = True
        if in_traceback:
            selected_indices.add(idx)
            if idx > 0 and re.match(
                r"^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Exit)\b", ln.strip()
            ):
                in_traceback = False
            continue
        if _STRONG_ERROR_ANCHOR_RE.search(ln) or _ERROR_LINE_RE.search(ln):
            selected_indices.add(idx)
            if idx + 1 < len(lines) and lines[idx + 1].strip():
                selected_indices.add(idx + 1)

    ordered = [lines[i] for i in sorted(selected_indices)]
    if len(ordered) > budget:
        return ordered[-budget:]
    return ordered


def clean_ci_job_trace(
    raw_trace: str,
    *,
    max_chars: int = 8000,
    max_lines: int = 150,
    tail_lines: int = 120,
) -> str:
    """Strip ANSI codes, Kubernetes/Docker runner startup noise, and extract error blocks + tail."""
    if not raw_trace or not raw_trace.strip():
        return ""

    without_ansi = _ANSI_ESCAPE_RE.sub("", raw_trace)
    without_sections = _GITLAB_SECTION_RE.sub("", without_ansi)

    cleaned_lines: list[str] = []
    prev_line: str | None = None
    for raw_ln in without_sections.split("\n"):
        # Handle carriage-return progress overwrites by keeping the final segment
        if "\r" in raw_ln:
            segments = [seg for seg in raw_ln.split("\r") if seg.strip()]
            ln = segments[-1] if segments else ""
        else:
            ln = raw_ln

        ln = _GH_TIMESTAMP_PREFIX_RE.sub("", ln).rstrip()
        stripped = ln.strip()
        if not stripped:
            if cleaned_lines and cleaned_lines[-1] != "":
                cleaned_lines.append("")
            continue
        if _GH_GROUP_RE.match(stripped):
            continue
        if any(pat.search(stripped) for pat in _NOISY_PROGRESS_PATTERNS):
            continue
        if stripped == prev_line:
            continue
        prev_line = stripped
        cleaned_lines.append(ln)

    while cleaned_lines and cleaned_lines[0] == "":
        cleaned_lines.pop(0)
    while cleaned_lines and cleaned_lines[-1] == "":
        cleaned_lines.pop()

    effective_max_lines = max(max_lines, 20)
    effective_tail = min(tail_lines, effective_max_lines)
    if len(cleaned_lines) > effective_max_lines:
        tail_count = max(
            min(120, effective_max_lines - 1),
            effective_tail
            if effective_tail < effective_max_lines
            else (effective_max_lines * 4) // 5,
        )
        head_candidates = cleaned_lines[:-tail_count]
        head_budget = max(0, effective_max_lines - tail_count - 1)
        salient_head = _extract_salient_error_lines(head_candidates, head_budget)
        tail_part = cleaned_lines[-tail_count:]
        if salient_head:
            cleaned_lines = [*salient_head, "... [boilerplate omitted] ...", *tail_part]
        else:
            cleaned_lines = ["... [earlier output omitted] ...", *tail_part]

    joined = "\n".join(cleaned_lines)
    if len(joined) > max_chars:
        joined = "... [truncated output] ...\n" + joined[-(max_chars - 28) :]
    return joined


@dataclass(frozen=True)
class SecurityFinding:
    """Normalized structured finding from SAST, IaC, secret detection, or exclusion gates."""

    scanner: str
    identifiers: list[str]
    severity: str
    file: str
    start_line: int | None
    message: str
    name: str = ""

    @property
    def display_name(self) -> str:
        return self.name or self.message

    @property
    def location(self) -> str:
        if self.file and self.start_line is not None:
            return f"{self.file}:{self.start_line}"
        return self.file or "(repository)"

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanner": self.scanner,
            "identifiers": list(self.identifiers),
            "severity": self.severity,
            "name": self.display_name,
            "location": self.location,
            "file": self.file,
            "start_line": self.start_line,
            "message": self.message,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SecurityFinding:
        raw_ids = raw.get("identifiers")
        ids = [str(i) for i in raw_ids if str(i).strip()] if isinstance(raw_ids, list) else []
        line_val = raw.get("start_line")
        start_line = (
            int(line_val)
            if isinstance(line_val, int) or (isinstance(line_val, str) and line_val.isdigit())
            else None
        )
        file_val = str(raw.get("file") or "")
        if not file_val and isinstance(raw.get("location"), str):
            loc_str = str(raw["location"]).strip()
            if ":" in loc_str and loc_str.rsplit(":", 1)[1].isdigit():
                f_part, ln_part = loc_str.rsplit(":", 1)
                file_val = f_part
                if start_line is None:
                    start_line = int(ln_part)
            elif loc_str != "(repository)":
                file_val = loc_str
        msg_str = str(raw.get("message") or raw.get("name") or "")
        name_str = str(raw.get("name") or msg_str)
        return cls(
            scanner=str(raw.get("scanner") or "security-scan"),
            identifiers=ids,
            severity=str(raw.get("severity") or "UNKNOWN"),
            file=file_val,
            start_line=start_line,
            message=msg_str,
            name=name_str,
        )


def parse_gitlab_vulnerability_findings(
    payload: str | bytes | Sequence[Any] | Mapping[str, Any],
    *,
    default_scanner: str = "gitlab-security",
) -> list[SecurityFinding]:
    """Parse `/api/v4/projects/:id/pipelines/:pipeline_id/vulnerability_findings` JSON."""
    parsed: Any
    if isinstance(payload, (Sequence, Mapping)) and not isinstance(payload, (str, bytes)):
        parsed = payload
    else:
        raw_str = (
            payload.decode("utf-8", errors="replace")
            if isinstance(payload, bytes)
            else str(payload)
        ).strip()
        if not raw_str:
            return []
        try:
            parsed = json.loads(raw_str)
        except json.JSONDecodeError:
            return []

    items: list[Any] = []
    if isinstance(parsed, list):
        items = parsed
    elif isinstance(parsed, Mapping):
        for key in ("vulnerability_findings", "vulnerabilities", "findings"):
            if isinstance(parsed.get(key), list):
                items = list(parsed[key])
                break

    findings: list[SecurityFinding] = []
    seen: set[tuple[str, str, int | None, str]] = set()
    for item in items:
        if not isinstance(item, Mapping):
            continue
        sc_raw = item.get("scanner")
        if isinstance(sc_raw, Mapping):
            scanner = str(
                sc_raw.get("name")
                or sc_raw.get("external_id")
                or sc_raw.get("id")
                or item.get("report_type")
                or default_scanner
            )
        elif isinstance(sc_raw, str) and sc_raw.strip():
            scanner = sc_raw.strip()
        else:
            scanner = str(item.get("report_type") or default_scanner)

        ids: list[str] = []
        raw_idents = item.get("identifiers")
        if isinstance(raw_idents, list):
            for ident in raw_idents:
                if isinstance(ident, Mapping):
                    itype = str(ident.get("external_type") or ident.get("type") or "").strip()
                    ival = str(
                        ident.get("external_id") or ident.get("value") or ident.get("name") or ""
                    ).strip()
                    if itype and ival:
                        ids.append(f"{itype}:{ival}")
                    elif ival:
                        ids.append(ival)
                elif isinstance(ident, str) and ident.strip():
                    ids.append(ident.strip())

        loc_raw = item.get("location")
        file_p = ""
        start_ln: int | None = None
        if isinstance(loc_raw, Mapping):
            dep = loc_raw.get("dependency")
            pkg_name = (
                str(dep.get("package", {}).get("name") or "")
                if isinstance(dep, Mapping) and isinstance(dep.get("package"), Mapping)
                else ""
            )
            file_p = str(
                loc_raw.get("file") or loc_raw.get("path") or loc_raw.get("image") or pkg_name or ""
            )
            ln_raw = loc_raw.get("start_line") or loc_raw.get("line")
            if isinstance(ln_raw, int):
                start_ln = ln_raw
            elif isinstance(ln_raw, str) and ln_raw.isdigit():
                start_ln = int(ln_raw)
        elif isinstance(loc_raw, str) and loc_raw.strip():
            loc_s = loc_raw.strip()
            if ":" in loc_s and loc_s.rsplit(":", 1)[1].isdigit():
                file_p, ln_s = loc_s.rsplit(":", 1)
                start_ln = int(ln_s)
            else:
                file_p = loc_s

        name_txt = " ".join(
            str(item.get("name") or item.get("title") or item.get("message") or "").split()
        )[:180]
        msg_txt = " ".join(str(item.get("message") or item.get("description") or name_txt).split())[
            :260
        ]
        sev = str(item.get("severity") or "UNKNOWN").upper()
        dedup_key = (scanner, file_p, start_ln, name_txt or msg_txt)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        findings.append(
            SecurityFinding(
                scanner=scanner,
                identifiers=ids[:4],
                severity=sev,
                file=file_p,
                start_line=start_ln,
                message=msg_txt or name_txt,
                name=name_txt or msg_txt,
            )
        )
    return findings


def parse_security_report_json(
    payload: str | bytes | Mapping[str, Any],
    *,
    default_scanner: str = "security-scan",
) -> list[SecurityFinding]:
    """Parse GitLab `gl-*-report.json`, SARIF, KICS, or Orca JSON into `SecurityFinding` items."""
    data: Any
    if isinstance(payload, Mapping):
        data = payload
    else:
        raw_str = (
            payload.decode("utf-8", errors="replace")
            if isinstance(payload, bytes)
            else str(payload)
        ).strip()
        if not raw_str:
            return []
        try:
            data = json.loads(raw_str)
        except json.JSONDecodeError:
            return []

    if not isinstance(data, Mapping):
        return []

    findings: list[SecurityFinding] = []
    seen_keys: set[tuple[str, str, int | None, str]] = set()

    def _add(
        scanner: str,
        ids: list[str],
        severity: str,
        file_path: str,
        line_no: int | None,
        msg: str,
    ) -> None:
        clean_msg = " ".join(msg.split())[:260]
        key = (scanner, file_path, line_no, clean_msg)
        if key in seen_keys:
            return
        seen_keys.add(key)
        findings.append(
            SecurityFinding(
                scanner=scanner or default_scanner,
                identifiers=ids[:4],
                severity=(severity or "UNKNOWN").upper(),
                file=file_path,
                start_line=line_no,
                message=clean_msg,
            )
        )

    # 1. GitLab Security Report schema (`vulnerabilities[]`)
    scan_meta = data.get("scan")
    scan_scanner = default_scanner
    if isinstance(scan_meta, Mapping):
        sc_obj = scan_meta.get("scanner")
        if isinstance(sc_obj, Mapping):
            scan_scanner = str(sc_obj.get("name") or sc_obj.get("id") or default_scanner)

    vulns = data.get("vulnerabilities")
    if isinstance(vulns, list):
        for vuln in vulns:
            if not isinstance(vuln, Mapping):
                continue
            v_scanner_obj = vuln.get("scanner")
            v_scanner = (
                str(v_scanner_obj.get("name") or v_scanner_obj.get("id") or scan_scanner)
                if isinstance(v_scanner_obj, Mapping)
                else scan_scanner
            )
            ids: list[str] = []
            raw_idents = vuln.get("identifiers")
            if isinstance(raw_idents, list):
                for ident in raw_idents:
                    if isinstance(ident, Mapping):
                        itype = str(ident.get("type") or "").strip()
                        ival = str(ident.get("value") or ident.get("name") or "").strip()
                        if itype and ival:
                            ids.append(f"{itype}:{ival}")
                        elif ival:
                            ids.append(ival)
            if not ids and vuln.get("id"):
                ids.append(str(vuln["id"]))

            loc = vuln.get("location")
            file_p = ""
            start_ln: int | None = None
            if isinstance(loc, Mapping):
                file_p = str(loc.get("file") or loc.get("path") or "")
                raw_ln = loc.get("start_line") or loc.get("line")
                if isinstance(raw_ln, int):
                    start_ln = raw_ln
                elif isinstance(raw_ln, str) and raw_ln.isdigit():
                    start_ln = int(raw_ln)

            msg = str(vuln.get("message") or vuln.get("name") or vuln.get("description") or "")
            sev = str(vuln.get("severity") or "UNKNOWN")
            _add(v_scanner, ids, sev, file_p, start_ln, msg)

    # 2. SARIF schema (`runs[].results[]`)
    runs = data.get("runs")
    if isinstance(runs, list):
        for run in runs:
            if not isinstance(run, Mapping):
                continue
            driver = (
                run.get("tool", {}).get("driver", {})
                if isinstance(run.get("tool"), Mapping)
                else {}
            )
            tool_name = (
                str(driver.get("name") or default_scanner)
                if isinstance(driver, Mapping)
                else default_scanner
            )
            for res_item in run.get("results") or []:
                if not isinstance(res_item, Mapping):
                    continue
                rule_id = str(res_item.get("ruleId") or "").strip()
                level = str(res_item.get("level") or "warning")
                msg_obj = res_item.get("message")
                msg_txt = (
                    str(msg_obj.get("text") or "")
                    if isinstance(msg_obj, Mapping)
                    else str(msg_obj or "")
                )
                file_p = ""
                start_ln = None
                locs = res_item.get("locations")
                if isinstance(locs, list) and locs and isinstance(locs[0], Mapping):
                    phys = locs[0].get("physicalLocation")
                    if isinstance(phys, Mapping):
                        art = phys.get("artifactLocation")
                        if isinstance(art, Mapping):
                            file_p = str(art.get("uri") or "")
                        reg = phys.get("region")
                        if isinstance(reg, Mapping) and isinstance(reg.get("startLine"), int):
                            start_ln = int(reg["startLine"])
                _add(
                    tool_name,
                    [rule_id] if rule_id else [],
                    level,
                    file_p,
                    start_ln,
                    msg_txt,
                )

    # 3. KICS native schema (`queries[].files[]`)
    queries = data.get("queries")
    if isinstance(queries, list):
        for q in queries:
            if not isinstance(q, Mapping):
                continue
            qname = str(q.get("query_name") or "")
            qid = str(q.get("query_id") or "")
            sev = str(q.get("severity") or "MEDIUM")
            for fitem in q.get("files") or []:
                if not isinstance(fitem, Mapping):
                    continue
                file_p = str(fitem.get("file_name") or "")
                ln_raw = fitem.get("line")
                start_ln = int(ln_raw) if isinstance(ln_raw, int) else None
                detail = str(fitem.get("actual_value") or fitem.get("expected_value") or qname)
                msg = f"{qname}: {detail}" if qname and detail != qname else qname
                _add("KICS", [qid] if qid else [], sev, file_p, start_ln, msg)

    # 4. Generic / Orca / verify-security-exclusions JSON (`findings[]` or `violations[]`)
    for list_key in ("findings", "violations"):
        items = data.get(list_key)
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                sc = str(item.get("scanner") or default_scanner)
                rid = str(item.get("rule_id") or item.get("id") or "").strip()
                sev = str(item.get("severity") or "HIGH")
                fp = str(item.get("file") or item.get("path") or "")
                ln_raw = item.get("start_line") or item.get("line")
                sln = int(ln_raw) if isinstance(ln_raw, int) else None
                msg = str(item.get("message") or item.get("title") or item.get("description") or "")
                _add(sc, [rid] if rid else [], sev, fp, sln, msg)

    return findings


_INLINE_FILE_LINE_RE = re.compile(r"(?P<file>[A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8}):(?P<line>\d+)\b")


def extract_security_findings_from_trace(
    trace: str,
    *,
    scanner_name: str = "verify-security-exclusions",
) -> list[SecurityFinding]:
    """Extract structured security or exclusion gate findings from cleaned job output."""
    if not trace:
        return []
    clean = _ANSI_ESCAPE_RE.sub("", trace)
    findings: list[SecurityFinding] = []
    seen: set[tuple[str, int | None, str]] = set()
    for raw_ln in clean.splitlines():
        stripped_ln = raw_ln.strip()
        m = _EXCLUSION_FINDING_RE.search(stripped_ln)
        if m:
            sev = m.group("severity").upper()
            ident = m.group("id")
            file_p = m.group("file")
            line_str = m.group("line")
            line_no = int(line_str) if line_str and line_str.isdigit() else None
            msg = m.group("msg").strip()
        else:
            m_head = re.match(
                r"^(?P<severity>CRITICAL|HIGH|MEDIUM|LOW|ERROR|FAIL)\s*[:|\-\]]+\s*"
                r"(?:\[(?P<id>[A-Za-z0-9_.:-]+)\]\s*)?(?P<rest>.+)$",
                stripped_ln,
                re.IGNORECASE,
            )
            if not m_head:
                continue
            rest = m_head.group("rest").strip()
            m_loc = _INLINE_FILE_LINE_RE.search(rest)
            if not m_loc:
                continue
            sev = m_head.group("severity").upper()
            ident = m_head.group("id")
            file_p = m_loc.group("file")
            line_no = int(m_loc.group("line"))
            msg = rest
        key = (file_p, line_no, msg)
        if key in seen:
            continue
        seen.add(key)
        findings.append(
            SecurityFinding(
                scanner=scanner_name,
                identifiers=[ident] if ident else [],
                severity=sev,
                file=file_p,
                start_line=line_no,
                message=msg[:240],
            )
        )
    return findings


def format_security_findings_section(
    findings: Sequence[SecurityFinding | Mapping[str, Any]],
    repo_root: Path | None = None,
) -> str:
    """Format normalized security findings into a compact table + policy guidance for `ci_heal`."""
    normalized = [
        f if isinstance(f, SecurityFinding) else SecurityFinding.from_dict(f) for f in findings
    ]
    if not normalized:
        return ""

    lines = [
        "### Structured Security & Vulnerability Findings:",
        "| Scanner | Severity | Name | Location | Identifiers |",
        "| :--- | :---: | :--- | :--- | :--- |",
    ]
    for f in normalized[:25]:
        ids_str = ", ".join(f"`{i}`" for i in f.identifiers) if f.identifiers else "—"
        safe_name = (f.display_name or f.message).replace("|", "\\|")
        lines.append(
            f"| `{f.scanner}` | **{f.severity}** | {safe_name} | `{f.location}` | {ids_str} |"
        )
    if len(normalized) > 25:
        lines.append(f"\n... and {len(normalized) - 25} additional finding(s).")

    doc_refs = ["`docs/PROTOCOL.md`"]
    if repo_root is not None:
        for candidate_doc in (
            "docs/SECURITY_EXCLUSIONS.md",
            "docs/SECURITY_PIPELINE_SUPPRESSIONS.md",
        ):
            if (repo_root / candidate_doc).is_file():
                doc_refs.append(f"`{candidate_doc}`")
    if len(doc_refs) == 1:
        doc_refs.extend(
            [
                "`docs/SECURITY_EXCLUSIONS.md` (if present)",
                "`docs/SECURITY_PIPELINE_SUPPRESSIONS.md` (if present)",
            ]
        )

    lines.append(
        "\n> **Security Policy Reminder:** Consult "
        + ", ".join(doc_refs)
        + " before adding or modifying any scanner exclusions or suppressions; prefer fixing the "
        "underlying IaC/code issue whenever feasible. Do NOT scrape job logs or "
        "`/vulnerability_findings` via `glab api` — findings above were already extracted."
    )
    return "\n".join(lines)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix = "\n... [truncated]"
    budget = max(0, max_bytes - len(suffix.encode("utf-8")))
    clipped = encoded[:budget].decode("utf-8", errors="ignore").rstrip()
    return clipped + suffix


def _truncate_preserving_tail_utf8(text: str, max_bytes: int) -> str:
    """Truncate `text` to `max_bytes` while preserving both opening context and the failure tail."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    marker = "\n... [middle output omitted] ...\n"
    marker_bytes = marker.encode("utf-8")
    if max_bytes <= len(marker_bytes) + 128:
        return _truncate_utf8(text, max_bytes)
    usable = max_bytes - len(marker_bytes)
    head_budget = max(96, usable // 3)
    tail_budget = max(128, usable - head_budget)
    head_str = encoded[:head_budget].decode("utf-8", errors="ignore").rstrip()
    tail_str = encoded[-tail_budget:].decode("utf-8", errors="ignore").lstrip()
    return head_str + marker + tail_str


def _is_stale_description_text(
    desc_text: str,
    *,
    repo_root: Path,
    desc_rel: str,
    base_branch: str,
    prompt_num: str | None,
    prompt_slug: str,
    has_git: bool,
    runner: RunCmdFn,
) -> bool:
    """Return `True` if `desc_text` matches `origin/<base_branch>` HEAD or names a prior phase."""
    stripped = desc_text.strip()
    if not stripped:
        return True

    if has_git:
        for ref in (f"origin/{base_branch}:{desc_rel}", f"{base_branch}:{desc_rel}"):
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                res = runner(["git", "show", ref], cwd=repo_root, check=False)
                if res.returncode == 0 and res.stdout and res.stdout.strip() == stripped:
                    return True

    if prompt_num:
        referenced_nums = set(
            re.findall(
                r"(?:prompts/(?:queued|implemented)/|\bPhase\s+|\bPrompt\s+|`)(\d{4})\b",
                stripped,
                re.IGNORECASE,
            )
        )
        referenced_nums.update(re.findall(r"\b(\d{4})-[a-z0-9][a-z0-9-]{2,}\b", stripped))
        if referenced_nums and prompt_num not in referenced_nums and prompt_slug not in stripped:
            return True

    return False


def extract_markdown_summary_block(markdown_text: str, *, max_chars: int = 800) -> str:
    """Extract `## Summary` (or opening non-heading summary lines) from a markdown document."""
    if not markdown_text.strip():
        return ""
    m = re.search(
        r"(?m)^#{1,3}\s+Summary[^\n]*\n(.*?)(?=\n#{1,3}\s+|\Z)",
        markdown_text,
        re.DOTALL | re.IGNORECASE,
    )
    extracted = m.group(1).strip() if m else markdown_text.strip()
    if len(extracted) > max_chars:
        extracted = extracted[: max_chars - 16].rstrip() + " ... [truncated]"
    return extracted


def build_repair_context_pack(
    repo_root: Path,
    *,
    prompt_path: Path,
    branch_name: str,
    base_branch: str = "main",
    kind: ConversationKind = "ci_heal",
    failure_or_review_payload: str = "",
    preflight_sync: PreFlightSyncResult | None = None,
    prior_attempts: Sequence[Mapping[str, Any]] | None = None,
    max_bytes: int = MAX_REPAIR_CONTEXT_PACK_BYTES,
    run_cmd_fn: RunCmdFn | None = None,
) -> str:
    """Build a deterministic, compact (`<= 4-6 KB`) Repair Context Pack for fresh fix sessions."""
    runner = run_cmd_fn or _default_run_cmd
    slug = prompt_path.stem
    m_pnum = re.match(r"^(\d{4})", prompt_path.name)
    prompt_num = m_pnum.group(1) if m_pnum else None
    has_git = (repo_root / ".git").exists() or run_cmd_fn is not None
    try:
        rel_prompt = prompt_path.resolve().relative_to(repo_root.resolve()).as_posix()
    except Exception:
        rel_prompt = f"prompts/implemented/{prompt_path.name}"

    # 1. PR / MR description summary (excluding stale descriptions from prior phases)
    desc_summary = ""
    for desc_rel in ("docs/MR_DESCRIPTION.md", "docs/PR_DESCRIPTION.md"):
        cand = repo_root / desc_rel
        if cand.is_file():
            try:
                raw_desc = cand.read_text(encoding="utf-8", errors="replace")
                if _is_stale_description_text(
                    raw_desc,
                    repo_root=repo_root,
                    desc_rel=desc_rel,
                    base_branch=base_branch,
                    prompt_num=prompt_num,
                    prompt_slug=slug,
                    has_git=has_git,
                    runner=runner,
                ):
                    continue
                desc_summary = extract_markdown_summary_block(
                    raw_desc,
                    max_chars=550,
                )
                if desc_summary:
                    break
            except OSError:
                continue

    # 2. Learnings ## Summary block
    learnings_summary = ""
    learnings_file = repo_root / "docs" / "learnings" / f"{slug}-learnings.md"
    if learnings_file.is_file():
        with contextlib.suppress(OSError):
            learnings_summary = extract_markdown_summary_block(
                learnings_file.read_text(encoding="utf-8", errors="replace"),
                max_chars=550,
            )

    # 3. Git state (`status --short -- . ':!.daemon' ':!logs'`, `log --oneline`, `diff --stat`)
    git_status = ""
    git_log = ""
    git_diff_stat = ""
    if has_git:
        try:
            st_res = runner(
                ["git", "status", "--short", "--", ".", ":!.daemon", ":!logs"],
                cwd=repo_root,
                check=False,
            )
            if st_res.returncode == 0 and st_res.stdout.strip():
                git_status = _truncate_utf8(st_res.stdout.strip(), 350)

            log_res = runner(
                ["git", "log", "--oneline", f"origin/{base_branch}..HEAD"],
                cwd=repo_root,
                check=False,
            )
            if log_res.returncode == 0 and log_res.stdout.strip():
                git_log = _truncate_utf8(log_res.stdout.strip(), 500)

            stat_res = runner(
                ["git", "diff", "--stat", f"origin/{base_branch}...HEAD"],
                cwd=repo_root,
                check=False,
            )
            if stat_res.returncode == 0 and stat_res.stdout.strip():
                git_diff_stat = _truncate_utf8(stat_res.stdout.strip(), 650)
        except (OSError, subprocess.SubprocessError):
            pass

    # 4. Prior fix attempts/commits list (so the fresh session never reverts an earlier fix)
    attempt_bullets: list[str] = []
    if prior_attempts:
        for att in list(prior_attempts)[-5:]:
            akind = str(att.get("kind") or "fix")
            asum = str(att.get("summary") or "").strip().replace("\n", " ")
            if asum:
                attempt_bullets.append(f"- [{akind}] {asum[:140]}")
    if not attempt_bullets and git_log:
        for ln in git_log.splitlines()[:5]:
            if any(tok in ln.lower() for tok in ("fix", "heal", "review", "address")):
                attempt_bullets.append(f"- {ln.strip()}")

    header_parts: list[str] = [
        f"## Repair Context Pack (`{kind}` — Fresh Lean Session)",
        f"- **Target Prompt**: `{rel_prompt}`",
        f"- **Active Branch**: `{branch_name}` (base: `origin/{base_branch}`)",
    ]

    if desc_summary:
        header_parts.append(f"\n### PR/MR Summary:\n{desc_summary}")
    if learnings_summary:
        header_parts.append(
            f"\n### Learnings Summary (`{slug}-learnings.md`):\n{learnings_summary}"
        )
    if attempt_bullets:
        header_parts.append(
            "\n### Prior Fix Commits / Attempts (DO NOT revert earlier fixes):\n"
            + "\n".join(attempt_bullets)
        )

    git_block_lines: list[str] = ["\n### Branch Git Snapshot:"]
    git_block_lines.append(f"- `git status --short`: `{git_status or '(clean)'}`")
    if git_log:
        git_block_lines.append(
            f"- `git log --oneline origin/{base_branch}..HEAD`:\n```text\n{git_log}\n```"
        )
    if git_diff_stat:
        git_block_lines.append(
            f"- `git diff --stat origin/{base_branch}...HEAD`:\n```text\n{git_diff_stat}\n```"
        )
    header_parts.append("\n".join(git_block_lines))

    if preflight_sync is not None and preflight_sync.diverged:
        sync_sec = _truncate_utf8(
            format_preflight_sync_section(preflight_sync, base_branch=base_branch),
            700,
        )
        if sync_sec:
            header_parts.append("\n" + sync_sec)

    prefix_text = "\n".join(header_parts) + "\n\n---\n"
    prefix_bytes = len(prefix_text.encode("utf-8"))

    if prefix_bytes >= max_bytes - 512:
        prefix_text = _truncate_utf8(prefix_text, max(512, max_bytes // 2)) + "\n\n---\n"
        prefix_bytes = len(prefix_text.encode("utf-8"))

    payload_budget = max(256, max_bytes - prefix_bytes)
    if kind in ("ci_heal", "dod_retry"):
        trimmed_payload = _truncate_preserving_tail_utf8(
            failure_or_review_payload.strip(),
            payload_budget,
        )
        combined = prefix_text + trimmed_payload
        return _truncate_preserving_tail_utf8(combined, max_bytes)
    trimmed_payload = _truncate_utf8(failure_or_review_payload.strip(), payload_budget)
    combined = prefix_text + trimmed_payload
    return _truncate_utf8(combined, max_bytes)
