# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Shared pytest fixtures for `tests/` and `scripts/tests/`."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from orchestack.agents.cli_flags import clear_probe_cache


@pytest.fixture(autouse=True)
def _fresh_cli_flag_probes() -> Iterator[None]:
    """Keep `--help` probe results (`D18`) from leaking between tests."""
    clear_probe_cache()
    yield
    clear_probe_cache()
