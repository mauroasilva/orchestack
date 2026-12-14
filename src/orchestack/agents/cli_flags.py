# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Find out which long options an agent CLI accepts by reading its `--help` output.

Agent CLIs rename and drop flags between releases (Codex replaced `--full-auto` with
`--approve-for-me`, and `codex exec resume` never took `--sandbox` or `--add-dir`). Backends
probe the installed CLI once and pick flags it accepts. A probe that fails returns `None`,
which callers treat as "unknown": they keep the flags Orchestack has always passed.
"""

from __future__ import annotations

import functools
import re
import subprocess
from collections.abc import Sequence

from orchestack.platform_compat import spawn_argv

_LONG_FLAG_RE = re.compile(r"(?<![\w-])(--[A-Za-z0-9][A-Za-z0-9-]*)")


def parse_long_flags(help_text: str) -> frozenset[str]:
    """Return every `--long-flag` token mentioned in `help_text`."""
    return frozenset(_LONG_FLAG_RE.findall(help_text))


@functools.lru_cache(maxsize=32)
def _probe(argv: tuple[str, ...], timeout: float) -> frozenset[str] | None:
    try:
        res = subprocess.run(
            spawn_argv(list(argv)),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if res.returncode != 0:
        return None
    flags = parse_long_flags(f"{res.stdout or ''}\n{res.stderr or ''}")
    return flags or None


def probe_long_flags(help_argv: Sequence[str], timeout: float = 15.0) -> frozenset[str] | None:
    """Run `help_argv` (a `... --help` command) once per process and return its long flags.

    Returns `None` when the command cannot run, fails, or lists no flags.
    """
    return _probe(tuple(help_argv), timeout)


def clear_probe_cache() -> None:
    """Forget cached probe results (tests, or after the CLI was upgraded in place)."""
    _probe.cache_clear()
