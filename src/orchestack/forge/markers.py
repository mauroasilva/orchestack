# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Hidden HTML-comment markers Orchestack writes into its own PR/MR comments (`D17`).

* **Handled markers** (both runtime modes): every reply Orchestack posts after addressing
  review comments or a CI failure carries `<!-- orchestack:handled <id> <id> ... -->`. When
  feedback is fetched again, IDs found in Orchestack's own comments count as processed, so
  a fresh checkout or container never answers the same comment twice.
* **State comment** (cloud-container mode): one collapsed comment per PR holds the per-PR
  tracking data that local mode keeps in `logs/pr_reviews.json` (processed IDs and the CI-heal
  and review-feedback circuit-breaker counters), so it survives container restarts.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

STATE_MARKER = "<!-- orchestack:state v1 -->"

_HANDLED_RE = re.compile(r"<!--\s*orchestack:handled\s+(.*?)\s*-->", re.DOTALL)
_ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,200}$")
_STATE_JSON_RE = re.compile(r"```json\s*\n(.*?)\n```", re.DOTALL)


def _clean_ids(ids: Iterable[str | int]) -> list[str]:
    cleaned: list[str] = []
    for raw in ids:
        token = str(raw).strip()
        if token and _ID_RE.match(token) and token not in cleaned:
            cleaned.append(token)
    return cleaned


def format_handled_marker(ids: Iterable[str | int]) -> str:
    """Return the hidden marker for `ids`, or "" when there are none."""
    cleaned = _clean_ids(ids)
    return f"<!-- orchestack:handled {' '.join(cleaned)} -->" if cleaned else ""


def with_handled_marker(body: str, ids: Iterable[str | int]) -> str:
    """Append the handled marker to the first line of `body`.

    The first line survives `truncate_pr_comment()`, which cuts long bodies from the end.
    HTML comments are invisible in rendered Markdown.
    """
    marker = format_handled_marker(ids)
    if not marker:
        return body
    first, sep, rest = body.partition("\n")
    return f"{first} {marker}{sep}{rest}"


def extract_handled_ids(body: str) -> set[str]:
    """Return every ID listed in handled markers inside `body`."""
    found: set[str] = set()
    for match in _HANDLED_RE.finditer(body or ""):
        found.update(_clean_ids(match.group(1).split()))
    return found


def render_state_comment(daemon_tag: str, state: dict[str, Any]) -> str:
    """Render the per-PR state comment (collapsed JSON plus the state marker)."""
    payload = json.dumps(state, indent=2, sort_keys=True)
    return (
        f"{daemon_tag} State for this pull request (cloud-container mode). Orchestack "
        "updates this comment automatically; please do not edit it.\n\n"
        "<details><summary>Orchestack state</summary>\n\n"
        f"```json\n{payload}\n```\n\n"
        "</details>\n\n"
        f"{STATE_MARKER}"
    )


def is_state_comment(body: str) -> bool:
    return STATE_MARKER in (body or "")


def parse_state_comment(body: str) -> dict[str, Any]:
    """Return the JSON state stored in a state comment ({} when missing or malformed)."""
    if not is_state_comment(body):
        return {}
    match = _STATE_JSON_RE.search(body)
    if not match:
        return {}
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}
