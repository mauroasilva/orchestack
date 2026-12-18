# 0009 — Branch config, PR scope, CI conclusions, session timeout and Claude telemetry — Learnings

## Summary
- **What shipped**: `.orchestack.toml` validation, with the `[repo]` path keys honoured. Safe base-branch resolution (refuse to guess). PR handling scoped to `<branch_prefix>/*`, with a base check. Cancelled CI checks never green, classified as runner-starved, time-limit, superseded or other. A configurable session timeout with timed-out resume. Claude/Codex sessions recorded per backend, and Claude usage counted once per `message.id`.
- **Key packages/files**:
  - `src/orchestack/config.py`, `cli.py`, `bootstrap.py`, `daemon_state.py`, `telemetry/reporter.py`;
  - `src/orchestack/forge/{ci_checks.py (new), github.py, gitlab.py, gh_rest.py, detect.py}`;
  - `src/orchestack/agents/*.py`, `scripts/daemon_runner.py`;
  - 5 new test files in `tests/`.
- **Key interfaces/types added or changed**:
  - Config: `RepoPaths`, `ConfigIssue`, `BaseBranchDetection`/`BaseBranchAmbiguity`, `RepoConfig.{paths, session_timeout_minutes, setting_sources, config_issues, base_branch_ambiguity}`, `render_orchestack_toml()`.
  - CI: `CancelledJob`, `CancelledChecksAnalysis`, `PrCiEvaluation`. Agent results: `AgentSessionResult.{timed_out, elapsed_seconds}`. `run_turn(timeout: int | None)`.
  - Session state: `PromptSessionRecord.timed_out_session_id`, `record_backend_conversation()`. Errors: `MissingBaseBranchError`.
- **Decisions made/affected**: `D19`, `D20`, `D21`, `D22` (new). `D17` is touched: a timed-out session id is resumed in cloud mode because Orchestack recorded it itself.
- **Gotchas / non-obvious constraints**: **`docs/IMPLEMENTATION_STATS.md` rows recorded for Claude Code phases before this fix are about 2× too high.** Claude transcripts repeat a message's `usage` on every content-block line, and the old parser summed every line. Those rows are not rewritten. Baseline PR mocks lack `baseRefName`, so the base check skips PRs without the key.
- **What the NEXT session must know**: All repo-relative paths come from `RepoConfig.paths` (daemon helpers `_queued_rel()`, `_implemented_rel()`, `_learnings_rel()`); never hard-code `prompts/queued`. `run_session_process()` reads the time limit itself, because baseline fakes have fixed signatures; do not pass it new kwargs from callers.

## Details

### Config schema (`D19`)
- `READABLE_TOML_KEYS` maps every key `load_repo_config()` reads to its documented location. `validate_toml_config()` reports:
  - unknown top-level tables, with each key in them;
  - unknown keys and sub-tables inside known tables;
  - unknown top-level scalars.

  `_UNREAD_KEY_HINTS` turns common wrong names (`prompts_queued`, `learnings`, `check_command`, `timeout_seconds`, ...) into a "move it to ..." suggestion.
- `load_repo_paths(repo_root)` reads only the path keys, for callers that know only the root (bootstrap, telemetry). It falls back to the defaults on any error, because `load_repo_config()` is the one that reports errors.
- `normalize_repo_relative_path()` rejects absolute paths, drive-qualified paths, `..` above the root, the root itself, and symlinks resolving outside the repository. The error names the file and the `[table] key`.
- `RepoConfig.__post_init__` re-validates `paths` and `session_timeout_minutes`, so a hand-built `RepoConfig` cannot smuggle in a bad value.

### Base branch (`D19`)
- `detect_base_branch_details()` returns the branch and its source (`origin/HEAD`, `fallback (origin/main exists)`, ...). When `origin/HEAD` is not `main`/`master`, it also lists which of `origin/main` and `origin/master` exist. `detect_base_branch()` is unchanged.
- Where an ambiguity applies:
  - `RepoConfig.base_branch_ambiguity` is set only when the base was auto-detected; an explicit CLI, env or toml base clears it;
  - `main()` exits 1 before the loop, and `--dry-run` only warns;
  - `doctor` adds a failing `base_branch` check;
  - `init` raises `ValueError`.
- The banner lines come from `startup_setting_lines()`; tests assert on the `"%-18s: %s"` layout.

### PR scope (`D19`)
- `GitHubForge`/`GitLabForge` take `branch_prefix` and record the excluded PR numbers in `excluded_open_prs`. `get_open_prs()` logs them once per process (`_LOGGED_FOREIGN_PRS`).
- The base check (`stop_on_pr_base_mismatch()`) runs at two points:
  - at the top of every loop pass, via `enforce_orchestack_pr_bases()`; skipped in legacy-unconfigured pytest;
  - in `wait_for_pr_merge()`.

  It is not inside `reconcile_startup_branch()`: baseline tests drive that function with sequenced `run_cmd` mocks, and an extra forge call would consume them.
- `GhRestTranslator._pr_create` raises `MissingBaseBranchError` instead of returning an exit code, so no caller can ignore it.

### Phase 0000 (`D19`)
- `scaffold_phase_0000_prompt(..., base_branch, branch_prefix, paths)` embeds the output of `render_orchestack_toml()` (the same renderer `init` uses) as the schema.
- `phase_0000_config_problems()` runs at two points:
  - in `check_definition_of_done()`, after the "prompt moved" step;
  - in both session loops before the interview pause, so the agent gets a turn to fix the file before the PR opens.

### Session recording and Claude usage (`D20`)
- `record_backend_session_turn()` runs after every `claude`/`codex` turn. It reads telemetry from the stream-json log (`logs/session-<stem>.log`) first, then from the projects transcript, and upserts the conversation via `record_backend_conversation()`.
- `parse_claude_events_telemetry()` keys usage per segment by `id:<message.id>` (the last line wins), or by `line:<index>` for lines without an id.
  - Each `result` event closes a segment, and its own `usage`, `total_cost_usd` and `num_turns` win.
  - Assistant lines after the last `result` (a run stopped at the time limit) are counted from their own usage and priced.
  - `<synthetic>` is never taken as the model.
- `parse_daemon_log_file()` returns one record per session in the log (`split_claude_events_by_session()`). `collect_multi_agent_telemetry()` lets a log record with a `result` replace a transcript record for the same session; `dedupe_session_telemetry()` is the final guard.
- Migration:
  - `_relabel_migrated_conversations()` runs before the stats backfill;
  - `_load_metrics_by_slug()` now keeps a missing `backend` empty, so a claude-only metrics row is inferred as `claude`; it used to be forced to `agy`;
  - an explicit `backend = "agy"` is kept, because Antigravity can run Claude models.
- `_effective_session_state_file()` follows `REPO_ROOT` when only the root was rebound. Without this, older tests that patch `REPO_ROOT` alone made the new per-turn recording write to Orchestack's own `.daemon/`.

### CI conclusions (`D21`)
- `evaluate_pr_ci()` classifies cancelled checks only once nothing is pending, because a re-run or newer run may be on its way.
  - Superseded cancels are dropped from the checks.
  - Time-limit cancels count as failed.
  - Runner-starved and other cancels block the PR, with no tick and no heal.
- `handle_blocked_ci_cancellations()` keys its actions in the PR state (`ci-rerun-<run>`, `ci-runner-blocked-<run>`, `ci-cancelled-reported-<run>`). Cloud `--once` passes, which keep that state in the PR state comment, therefore never repeat a re-run or a comment.
- `fetch_latest_failed_ci_run()` turns a `cancelled` run with a time-limit job into a heal payload. That payload carries `cancel_kind="time_limit"`, `hung_jobs`, and a `failed_logs` built from each hung job's log tail.

### Session timeout (`D22`)
- Precedence: `--session-timeout` > `ORCHESTACK_SESSION_TIMEOUT` > `[agent] session_timeout_minutes` > 120. `0` means no limit (`session_timeout_seconds is None`). `parse_session_timeout_minutes()` accepts only whole numbers of 0 or more and names the source.
- How each backend enforces the limit:
  - Claude and Codex pass `timeout=` to `subprocess.run` and report `timed_out=True` with exit code 124;
  - `run_session_process()` (agy) terminates, waits 5 s, then kills, and sets `_LAST_TURN_TIMEOUT`.
- On a timeout:
  - `handle_session_timeout()` logs the limit, the run time and the raise hint, then calls `mark_session_timed_out()`;
  - `address_ci_failure()`/`address_pr_feedback()` call `exit_if_session_timed_out()`;
  - `main()` records `status="session_timed_out"` and exits 1.
- On the next pass, `reconcile_startup_branch()` returns a "continue after the time limit" feedback for the candidate. `_execute_backend_prompt_session()` and the agy path resume the recorded id. If that resume fails for a non-transient reason, they log a warning, clear the record and start fresh. An explicit fresh start (`resume=False`) also clears the record.

### Tests
- `tests/test_config_schema.py`:
  - one issue per unread key in the A1 file, each naming its location;
  - `doctor` failing and `status` warning on that file;
  - non-default paths honoured end to end;
  - escaping paths and symlinks rejected;
  - the Phase 0000 schema in the prompt, and the Phase 0000 DoD failing on an invalid file.
- `tests/test_base_branch_resolution.py` uses real temporary repositories with a bare `origin` and covers:
  - ambiguity detection, for `run`, `status`, `doctor` and `init`;
  - an explicit base from the CLI or toml;
  - `origin/HEAD` -> `main` behaving as before;
  - the banner sources;
  - the dry-run warning.
- `tests/test_pr_scope_and_ci_conclusions.py`:
  - prefix scoping and the base mismatch, in local and cloud `--once` mode;
  - REST `pr create` without `--base`;
  - GitHub classification of all four kinds through a fake `gh api`, plus the GitLab retry;
  - every daemon CI case in both local and cloud-container mode.
- `tests/test_claude_session_telemetry.py`:
  - per-`message.id` deduplication;
  - the `result` event as the authority;
  - log + transcript counted once;
  - daemon recording through `_execute_backend_prompt_session()` (from the stream log and transcript-only), with no `agy`/`gemini` anywhere;
  - the claude-only migration.
- `tests/test_session_timeout.py`:
  - precedence and validation;
  - the banner and `status`;
  - the limit reaching `run_turn()` for `claude` and `codex` on initial, resume, CI-heal and review turns;
  - `run_session_process()` enforcing it, with a fake clock and with a real process;
  - agy turns of every kind stopping at the limit;
  - the full timeout, keep, record, then resume flow in cloud mode;
  - a failed resume starting fresh.
- All fixtures are small and synthetic. The evidence session's real transcript is not committed; the synthetic fixtures reproduce its shape (one `message.id` across several lines, a `result` with `total_cost_usd` and `num_turns`).

### Follow-ups
- `collect_multi_agent_telemetry()` still labels a `session_state.json` conversation with no backend as `agy`/`gemini` when it reads the state file directly; migrated states always carry a backend now.
- The baseline tests write a gitignored `logs/pr_reviews.json` into Orchestack's own checkout (they did before this phase too).
