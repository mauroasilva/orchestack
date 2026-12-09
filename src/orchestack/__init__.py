# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Orchestack: Autonomous multi-forge, multi-agent prompt queue and PR/MR feedback daemon."""

from orchestack.config import RepoConfig, configure_runtime, load_repo_config

__all__ = [
    "DAEMON_STATE_SCHEMA_VERSION",
    "ORCHESTACK_VERSION",
    "RepoConfig",
    "__version__",
    "configure_runtime",
    "load_repo_config",
]
__version__ = "0.1.0"
ORCHESTACK_VERSION = __version__
DAEMON_STATE_SCHEMA_VERSION = 2
