# 0009 — Branch & Repository Configuration, Config Validation, Cancelled-CI Handling, Configurable Session Timeout, and Claude Telemetry Accuracy

## Read first
- `docs/PROTOCOL.md` (§1, §3, §3.1 `B1`–`B8`, §4, §5)
- `docs/PLAN.md` (§2 `D1`–`D2`, `D10`–`D12`, `D16`–`D18`, §9, §13)
- `docs/learnings/` (the `## Summary` section of every file)
- `src/orchestack/config.py`, `src/orchestack/cli.py`, `src/orchestack/bootstrap.py`,
  `src/orchestack/forge/github.py`, `src/orchestack/forge/gh_rest.py`,
  `src/orchestack/forge/gitlab.py`, `src/orchestack/daemon_state.py`,
  `src/orchestack/telemetry/reporter.py`, `src/orchestack/agents/base.py`,
  `src/orchestack/agents/claude_code.py`, `src/orchestack/agents/codex.py`,
  `src/orchestack/agents/antigravity.py`, `scripts/daemon_runner.py`

## Objective
Fix the defects found while running
`orchestack run --agent claude --cloud-container --unsandboxed --once` against a real target
repository (EvilChromium), whose GitHub default branch is a feature branch
(`claude/evilchromium-fork-strategy-tgdc1t`) rather than `main`. Line numbers below are from `main`
on 2026-12-14 and are hints only; find the code by function name.

- **A. Branch and repository configuration.** Orchestack picked the wrong base branch, silently
  ignored configuration, treats any open PR as its own, and has code paths that fall back to the
  forge's default branch.
- **B. Claude session recording.** Claude Code sessions are never recorded, so phase records say
  `agy` / `gemini` with zero tokens and zero cost.
- **C. Claude usage accuracy.** `docs/IMPLEMENTATION_STATS.md` overcounts Claude Code tokens and
  cost by about 2×.
- **D. Cancelled CI checks.** A cancelled check counts as green: Orchestack ticks the PR's "CI
  passed" box although a job never ran or hung until GitHub killed it, and it never tries to fix
  or re-run it.
- **E. Fixed 30-minute session limit.** Claude Code and Codex sessions are killed after 30
  minutes, whatever they are doing. No setting changes the limit, the daemon halts, and the next
  pass cannot resume the killed session.

## Evidence

### A1. Unread `.orchestack.toml` tables
The target's `.orchestack.toml` (written by its Phase 0000 agent) was:

```toml
[project]
name = "evilchromium"
base_branch = "main"

[paths]
prompts_queued = "prompts/queued"
prompts_implemented = "prompts/implemented"
learnings = "docs/learnings"
protocol = "docs/PROTOCOL.md"
plan = "docs/PLAN.md"
brief = "docs/BRIEF.md"
pr_description = "docs/PR_DESCRIPTION.md"

[verify]
check_cmd = "make check"
```

`_flatten_toml_config()` (`src/orchestack/config.py`) reads only top-level scalars and the
`[orchestack]`, `[repo]`, `[dod]`, `[agent]` and `[forge]` tables. All three tables were dropped
without a message. The Phase 0000 bootstrap prompt (`src/orchestack/bootstrap.py`, near the
"`.orchestack.toml`, and `.gitignore`" lines) asks the agent to write `.orchestack.toml` but does
not give it the schema, which is how this file was produced.

### A2. Base-branch auto-detection trusts the forge's default branch
With `base_branch` unread, `load_config()` fell through to `detect_base_branch()`, which returns
whatever `refs/remotes/origin/HEAD` points at: the GitHub default branch, here a feature branch.
`origin/main` existed. `orchestack status` printed
`Base branch : claude/evilchromium-fork-strategy-tgdc1t`, and the first `run` would have synced
that branch, cut the prompt branch from it and opened the PR against it. The operator had to pass
`--base-branch main`. The `run` startup banner never prints the base branch or where it came
from, so nothing in the run log showed the problem. `orchestack init` uses the same detection
(`effective_base = ... detect_base_branch(target_root)` in `src/orchestack/cli.py`), so in such a
repository it would write the feature branch into `[repo] base_branch`.

### A3. `[repo]` path keys written by `init` are never read
`orchestack init` (`src/orchestack/cli.py`) writes, and the README documents, these keys under
`[repo]`: `queued_dir`, `implemented_dir`, `learnings_dir`, `pr_description_path`, `daemon_dir`.
`RepoConfig` (`src/orchestack/config.py`) ignores all of them. They are hard-coded `@property`
methods returning `prompts/queued`, `prompts/implemented`, `docs/learnings`,
`docs/PR_DESCRIPTION.md` and `.daemon`, and none of these names is among the keys `load_config()`
reads. Changing them in `.orchestack.toml` silently does nothing.

### A4. Open-PR detection is not scoped to Orchestack's PRs
`GitHubForge.list_open_prs_raw()` (`src/orchestack/forge/github.py`) runs
`gh pr list --state open` with no head or base filter. `wait_for_pr_merge()`
(`scripts/daemon_runner.py`) takes `open_prs[0]` and treats it as the PR to watch: it checks its
CI, handles its feedback, marks its Definition-of-Done checkbox, and blocks the queue until it
merges. A human's PR, another tool's PR, or a PR against a different base therefore stalls the
queue, or gets Orchestack's CI-heal and review handling. With several open PRs, `open_prs[0]` (the
newest) may not be Orchestack's at all.

### A5. A pass can silently switch base branches between PRs
In cloud-container mode every `--once` pass resolves the base branch afresh. A pass run without
`--base-branch` (or after the config changes) uses a different base from the PR it finds open. It
then checks merge state against, syncs, and cuts the next prompt branch from the wrong branch,
with no warning that the open Orchestack PR targets another base.

### A6. Fallbacks to the forge default branch and hard-coded `main`
- `GhRestTranslator` `pr create` (`src/orchestack/forge/gh_rest.py`, around line 445) uses
  `repo().default_branch` when `--base` is missing. Today's callers pass `--base`, but any path
  that does not will silently target the default branch.
- The forges default a missing PR base to `"main"` (`forge/github.py` around lines 262 and 308;
  `forge/gitlab.py` around line 274).
- `ensure_pr_opened()` logs "has no commits ahead of main or is already merged into main"
  (`scripts/daemon_runner.py` around line 4033) whatever the base branch is.

### B. Claude sessions missing from session state
After a successful Claude session for prompt `0001-harness-scaffold-and-ci`,
`.daemon/session_state.json` → `sessions_by_prompt` held only the legacy `0000` entry, with
nothing for `0001`. `_record_phase_telemetry_metrics()` (`scripts/daemon_runner.py`) therefore
took its fallback path: `extract_session_transcript_metrics()` always calls
`_agy_extract_session_transcript_metrics()`, whatever the active backend, and finds nothing.
`build_phase_metrics_record()` (`src/orchestack/daemon_state.py`) then defaults to
`model = "gemini"` and `backend = "agy"`. `RepoConfig.agent_type` also defaults to `"gemini"`. The
daemon logged:

```
📊 Recorded session telemetry metrics to daemon_metrics.jsonl (steps: 0, tokens: 0, cost: $0.0000)
```

and `logs/daemon_metrics.jsonl` held `"backend": "agy", "model": "gemini"`, with every token and
cost field at 0. The session's own stream-json log, `logs/session-0001-harness-scaffold-and-ci.log`,
contained the authoritative `result` event: `total_cost_usd: 1.2645268`, `num_turns: 22`,
`duration_ms: 252930`, `permission_denials: []`. The v1 → v2 state migration also back-filled the
legacy `0000` conversation as `"backend": "agy"`, `"model": "claude-opus-5-5, <synthetic>, gemini"`,
although that phase ran on Claude Code.

### C. Double-counted Claude usage
`parse_claude_events_telemetry()` (`src/orchestack/telemetry/reporter.py`) adds `message.usage`
for every `assistant` event. Claude Code project transcripts
(`~/.claude/projects/<slug>/<session_id>.jsonl`) write one line per content block (thinking,
text, each `tool_use`). Every line repeats the same `message.id` and the same full `usage`, and
the transcript has no `result` event, so the parser falls back to these per-line sums. In the
observed session:

| | summed per line (current) | once per `message.id` (correct) |
| :--- | ---: | ---: |
| assistant lines / messages | 45 | 21 |
| `input_tokens` | 90 | 42 |
| `cache_creation_input_tokens` | 121,448 | 60,103 |
| `cache_read_input_tokens` | 2,334,689 | 1,081,874 |
| `output_tokens` | 62,702 | 28,358 |

The phase row committed to the target's `docs/IMPLEMENTATION_STATS.md` said `$2.10`; the CLI's
own `result.total_cost_usd` was `$1.26`. `total_steps` also counts every JSONL line, including
non-message events.

### D. Cancelled CI checks counted as green
Two PRs on the target repository hit this:

- **PR #4, runner never acquired.** The `macos-latest` job was cancelled twice after 15 minutes in
  the queue, with no steps run. Its annotations: "The job was not acquired by Runner of type hosted
  even after multiple attempts" and "Due to capacity constraints, jobs targeting macOS arm64
  runners may experience longer queue times."
- **PR #6, a hang until the job limit.** The `windows-latest` job hung in the end-to-end step for
  6 hours. GitHub then cancelled it with "The job has exceeded the maximum execution time of
  6h0m0s" and "The operation was canceled." A job that exceeds `timeout-minutes`, including the
  360-minute default, ends with conclusion `cancelled`, not `timed_out`. The run's conclusion is
  `cancelled` too.

In both cases the other two platforms were green. A pass would therefore have reported
"CI is GREEN" and ticked the Definition-of-Done box. The operator had to hold off passes by hand.
The code paths:

- `_CHECK_BUCKETS` (`src/orchestack/forge/gh_rest.py`) maps `CANCELLED` to the `cancel` bucket,
  as `gh pr checks` does.
- `wait_for_pr_merge()` (`scripts/daemon_runner.py`, around line 5138) only counts the
  `pending`, `fail` and `pass` buckets. It sets
  `current_ci_state = "failed" if failed else ("pending" if pending else "passed")`, so one or more
  `cancel` checks plus green ones count as `passed`. It then calls `mark_pr_ci_green()` and logs
  "CI is GREEN (N checks passed)", with N smaller than the number of checks.
- `GitHubForge.fetch_latest_failed_ci_run()` (`src/orchestack/forge/github.py`) only accepts run
  conclusions `failure`, `timed_out` and `action_required`. A cancelled run is never fed to a
  CI-heal session, even when it was a hang that the code under review caused.
- GitHub does not send `check_suite.completed` for cancelled suites. Callers driven by events
  are therefore not woken either, so Orchestack's own classification must be right on its next
  pass.

### E. Fixed 30-minute session limit
The Claude Code session implementing the target's prompt `0007-recorder-capture` was killed
after exactly 30 minutes, and the daemon halted:

```
10:05:42 [INFO] Creating clean branch 'orchestack/0007-recorder-capture' off origin/main...
10:35:42 [ERROR] Session (claude) exited with failure code 124 (Timeout). See .../logs/session-0007-recorder-capture.log.
10:35:42 [ERROR] Session failed for prompt 0007-recorder-capture.md. Halting daemon for inspection.
10:35:42 [INFO] 📊 Recorded session telemetry metrics to daemon_metrics.jsonl (steps: 0, tokens: 0, cost: $0.0000)
```

The session was not stuck. It had made 74 tool calls and was in the middle of re-running its
end-to-end tests, which had passed 6 times in a row, when it was killed. The prompt simply needed
more than 30 minutes; earlier prompts took 4–20 minutes. The code paths:

- `_execute_backend_prompt_session()` calls `backend.run_turn(prompt=..., repo_root=...,
  session_id=..., cli_log_path=...)` (`scripts/daemon_runner.py`, around line 2633) without a
  timeout. Each backend's `run_turn()` therefore uses its default `timeout: int = 1800`:
  `src/orchestack/agents/claude_code.py` (around line 643), `codex.py` (around line 619),
  `antigravity.py` (around line 3347) and the protocol in `base.py` (around line 70).
- `ClaudeCodeAgent.run_turn()` runs the CLI with `subprocess.run(..., timeout=timeout)`. It maps
  `TimeoutExpired` to exit code 124, which the daemon treats as a failed session.
- No CLI flag, `ORCHESTACK_*` environment variable or `.orchestack.toml` key sets the limit.
- The `agy` path (`run_session_process()`) has no overall limit at all, only a 10-minute
  per-step watchdog warning, so the backends behave differently.
- After the timeout, the work stays uncommitted on the prompt branch. In cloud-container mode,
  however, the next pass only resumes `_LAST_BACKEND_SESSION_ID`, a module global that is empty
  in a new process. It therefore starts a fresh session on top of the half-finished work instead
  of resuming the session that did it.
- The telemetry record says 0 tokens and $0, and the killed session's stream holds no `result`
  event. Its real usage, counted once per message in the projects transcript, was 11.9M
  cache-read, 279k cache-write and 147k output tokens.

## Deliverables

1. **One validated config schema (`src/orchestack/config.py`, `src/orchestack/cli.py`)** (A1, A3)
   - Read the `[repo]` path keys that `init` writes and the README documents (`queued_dir`,
     `implemented_dir`, `learnings_dir`, `pr_description_path`, `daemon_dir`) into `RepoConfig`,
     and use them everywhere the hard-coded paths are used today: `configure_runtime()`,
     bootstrap, the CLI and telemetry. Resolve each against the repository root. Reject absolute
     paths and paths that escape the repository. Defaults stay as they are.
   - Detect every top-level table, and every key inside a known table, that Orchestack does not
     read. Report each by file, table and key. Where the intended place is obvious, name it, for
     example:
     - "`[project] base_branch` is not read; move it to `[repo] base_branch`"
     - "`[verify] check_cmd` is not read; move it to `[dod] check_cmd`"
     - "`[paths] prompts_queued` is not read; move it to `[repo] queued_dir`"
   - `run` and `status` log these as `WARNING`s at startup. `doctor` reports them as a failed
     check and exits non-zero.
   - Do not add `[project]`, `[paths]` or `[verify]` as aliases: there is one documented schema.

2. **Safe base-branch resolution (`src/orchestack/config.py`, `src/orchestack/cli.py`, `scripts/daemon_runner.py`)** (A2)
   - Record where `base_branch` came from: CLI flag, env var, `.orchestack.toml`, `origin/HEAD`,
     or fallback. The `run` startup banner and `status` print the base branch with its source,
     and do the same for `check_cmd` and `branch_prefix`.
   - When the base branch comes only from auto-detection, and `origin/HEAD` names a branch other
     than `main` or `master` while `origin/main` or `origin/master` exists, do not guess:
     - `run` (not `--dry-run`) stops before syncing or branching, with an error that names both
       candidates and says to set `[repo] base_branch` or pass `--base-branch`;
     - `status` and `doctor` report the ambiguity;
     - `init` refuses to write `base_branch` without an explicit `--base-branch`.
   - When `origin/HEAD` is `main` or `master`, or no such branch exists, keep today's behaviour.

3. **Scope open-PR handling to Orchestack's PRs (`src/orchestack/forge/*.py`, `scripts/daemon_runner.py`)** (A4, A5)
   - `list_open_prs_raw()` (GitHub, the REST translator and GitLab) returns only PRs/MRs whose
     head branch starts with `<branch_prefix>/`. Include `baseRefName` in the returned fields.
   - `wait_for_pr_merge()` and startup reconciliation act only on those PRs. Other open PRs are
     ignored, and logged once at `INFO` with their numbers.
   - If an open Orchestack PR targets a base other than the resolved base branch, stop with an
     error naming the PR, its base and the resolved base. Do not sync, branch or open a PR
     against either. This applies in every mode, including cloud-container `--once`.

4. **No silent default-branch or `main` fallbacks (`src/orchestack/forge/*.py`, `scripts/daemon_runner.py`)** (A6)
   - `GhRestTranslator` `pr create` raises when `--base` is missing instead of using the
     repository's default branch. Every caller passes the resolved base branch.
   - Where a forge response lacks a base, report the base as unknown (empty) instead of `"main"`,
     and let callers treat an unknown base as a mismatch (deliverable 3).
   - Log messages name the resolved base branch, not a literal `main`.

5. **Phase 0000 schema (`src/orchestack/bootstrap.py`)** (A1)
   - Put the exact `.orchestack.toml` schema (the template `orchestack init` writes, including
     `[repo] base_branch`) into the Phase 0000 prompt text.
   - Before the Phase 0000 PR is opened, validate the agent-written `.orchestack.toml` with
     deliverable 1's checks, and fail the Definition of Done on any unknown table or key.

6. **Record Claude and Codex sessions (`scripts/daemon_runner.py`, `src/orchestack/daemon_state.py`, agent backends)** (B)
   - After each `claude` or `codex` session (initial, resume, CI heal, review turn), record the
     conversation in `sessions_by_prompt` the way the `agy` path does, keyed by the backend's
     session id (`_LAST_BACKEND_SESSION_ID`). Store backend, model, steps, billed usage, duration
     and cost.
   - Make `extract_session_transcript_metrics()` dispatch on the active backend. For `claude`,
     parse the session's own stream-json log under `logs/session-<stem>.log` first, because it
     holds the `result` event. Fall back to `~/.claude/projects/<slug>/<session_id>.jsonl`.
   - `build_phase_metrics_record()` must never default to `agy` / `gemini`. Use the active
     backend's name, and `"unknown"` for a model it cannot determine.
   - Fix the v1 → v2 migration so a back-filled conversation whose models are all `claude-*`
     gets `backend = "claude"`, and drop `<synthetic>` and placeholder `gemini` from its model
     list. Do not rewrite numbers already committed to a target's `IMPLEMENTATION_STATS.md`.

7. **Accurate Claude usage (`src/orchestack/telemetry/reporter.py`)** (C)
   - In `parse_claude_events_telemetry()`, count assistant `usage` once per `message.id`,
     keeping the last line seen for each id. Count lines without an id individually.
   - Count steps as unique assistant messages, or as `result.num_turns` when a `result` event
     exists, not as JSONL lines.
   - When a `result` event exists, keep using its `total_cost_usd` and `usage` as the authority,
     as today.
   - When the same `session_id` appears in both a stream-json session log and a projects
     transcript, count it once, preferring the source that has a `result` event. Check that
     `collect_multi_agent_telemetry()` and `update_implementation_stats()` do not add the two
     together.

8. **Never green on a cancelled check (`scripts/daemon_runner.py`, `src/orchestack/forge/*.py`)** (D)
   - CI is green only when every check is in the `pass` or `skipping` bucket and at least one is
     `pass`. A `cancel` check, or any other non-pass bucket, keeps the PR not green.
     `mark_pr_ci_green()` is never called in that state. The log line gives the count for each
     bucket.
   - Classify each cancelled job by its steps and check-run annotations, then act:
     - **Runner never acquired:** no steps ran, or the annotation says the job "was not acquired
       by Runner". This is an infrastructure problem. Re-run the failed and cancelled jobs once
       (`POST /repos/{owner}/{repo}/actions/runs/{run_id}/rerun-failed-jobs`; GitLab: retry the
       job), and record that in the PR's state so it happens only once per run. If the re-run is
       cancelled the same way, post one PR comment saying CI is blocked on runner capacity, keep
       the box unticked and start no heal session.
     - **Execution-time limit:** the annotation says "exceeded the maximum execution time".
       Treat it as a failure. `fetch_latest_failed_ci_run()` accepts the run, fetches the
       cancelled job's log (the jobs log endpoint serves cancelled jobs) and starts a CI-heal
       session. The heal prompt states that the job hung until the time limit and includes the
       last output of the step that hung.
     - **Superseded:** a newer run exists for the same head SHA, or the run was cancelled by a
       concurrency group. Ignore the cancelled run and judge the newer one.
     - **Anything else** (for example a manual cancel): report it once on the PR and in the log.
       Do not heal and do not tick the box.
   - Treat GitLab `canceled` jobs the same way, mapped onto the categories above.

9. **Configurable agent session timeout (`src/orchestack/config.py`, `src/orchestack/cli.py`, `scripts/daemon_runner.py`, `src/orchestack/agents/*.py`)** (E)
   - Add the setting `session_timeout_minutes` to `RepoConfig`. Read it from:
     - `.orchestack.toml` `[agent] session_timeout_minutes = 120`;
     - the CLI flag `--session-timeout MINUTES` on `orchestack run`, also accepted by `status`
       and `doctor`;
     - the environment variable `ORCHESTACK_SESSION_TIMEOUT`.
   - Precedence is the usual CLI > env > `.orchestack.toml` > default. The default is
     120 minutes. `0` means no limit. Anything that is not a whole number of 0 or more is
     rejected at startup, with a message naming the source of the bad value.
   - Pass the limit to every agent turn: the initial implementation, resumes, CI-heal sessions
     and review-feedback sessions. That means passing it to `run_turn()` for `claude` and
     `codex`, and enforcing it in `run_session_process()` for `agy`, so all three backends
     behave the same. Remove the hard-coded `1800` defaults, or make them unreachable from the
     daemon.
   - The `run` startup banner and `status` print the effective limit and its source, alongside
     the other settings in deliverable 2.
   - When a session hits the limit:
     - log one clear error naming the limit, how long the session ran and how to raise it (the
       flag, the toml key and the env var);
     - keep the prompt branch and its working tree exactly as they are;
     - record the session id in `.daemon/session_state.json` (deliverable 6), marked as timed
       out;
     - record its telemetry from the partial transcript, counted once per message (deliverable
       7), not as zeros;
     - exit non-zero.
   - The next pass resumes that recorded session with its work in place, including in
     cloud-container `--once` mode. A session id that Orchestack itself recorded in session
     state is its own, so the D17 rule against resuming the hosting agent's sessions does not
     apply. Only if the recorded session cannot be resumed does it start a fresh session, and it
     must say so in the log.

10. **`doctor --agent` (`src/orchestack/cli.py`)**
   - `orchestack doctor` currently rejects `--agent` ("No such option: --agent"), although it
     checks the agent CLI. Accept `--agent` (and honour `[agent] backend`) so `doctor` checks the
     CLI that `run --agent X` will use. Also accept `--base-branch`, so `doctor` can check the
     resolution in deliverable 2.

11. **Tests (new files with the SPDX header from `docs/LICENSE-HEADER.md`)**
   - Config:
     - the A1 toml produces one warning per unread key, naming its correct location, and
       `doctor` fails on it;
     - a valid `[repo]`/`[dod]` file produces no warnings;
     - non-default `[repo] queued_dir`, `implemented_dir`, `learnings_dir`,
       `pr_description_path` and `daemon_dir` are honoured, and absolute or escaping paths are
       rejected.
   - Base branch, using a temporary git repository with a bare `origin`:
     - `origin/HEAD` → `feature/x` while `origin/main` exists: `run` stops before syncing,
       `status` and `doctor` report the ambiguity, and `init` refuses to write `base_branch`;
     - with `--base-branch main` or `[repo] base_branch = "main"`, everything proceeds against
       `main`;
     - `origin/HEAD` → `main`: unchanged behaviour;
     - the banner shows the base branch and its source.
   - Open PRs (mocked forge):
     - an open non-Orchestack PR does not block the queue and gets no CI-heal or review
       handling;
     - an Orchestack PR whose base differs from the resolved base stops the run with the
       described error;
     - `pr create` without `--base` raises in the REST translator.
   - Telemetry:
     - a small synthetic projects transcript where one `message.id` spans three lines with
       identical `usage` is counted once;
     - a stream-json log with a `result` event yields that event's `total_cost_usd` and
       `num_turns`;
     - the same session present in both sources is counted once.
   - Daemon: a mocked `claude` session results in a `sessions_by_prompt` entry and a
     `daemon_metrics.jsonl` record with `backend == "claude"`, non-zero tokens and the
     transcript's model. Nothing in a Claude run produces `agy` or `gemini`.
   - Migration: a v1 state whose only models are `claude-*` migrates to `backend == "claude"`.
   - CI conclusions (mocked forge, each case in both local and cloud-container mode):
     - two `pass` checks plus one `cancel` check is not green, and `mark_pr_ci_green()` is not
       called;
     - "not acquired by Runner": exactly one re-run is requested, then a second identical
       cancellation produces one blocked comment and no heal session;
     - "exceeded the maximum execution time": a CI-heal session starts with the cancelled job's
       log;
     - a cancelled run superseded by a newer run on the same head SHA is ignored;
     - all-`pass` checks are still green.
   - Session timeout:
     - precedence: `--session-timeout 45` beats `ORCHESTACK_SESSION_TIMEOUT=60`, which beats
       `[agent] session_timeout_minutes = 90`, which beats the 120-minute default;
     - `0` disables the limit, and negative or non-integer values are rejected naming their
       source;
     - the effective limit, in seconds, reaches `run_turn()` for `claude` and `codex`, and
       `run_session_process()` for `agy`, on initial, resume, CI-heal and review turns (mocked
       subprocess);
     - a mocked `TimeoutExpired` keeps the branch and working tree, records the timed-out
       session id and non-zero telemetry, and the next pass in cloud-container `--once` mode
       resumes that session id;
     - the banner and `status` show the limit and its source.
   - Use small synthetic fixtures. Do not commit real transcripts.

12. **Docs**
    - Add `D19` (config schema validation, configurable paths, safe base-branch resolution,
      scoped PR handling), `D20` (per-backend session recording and Claude usage
      deduplication), `D21` (CI conclusion classification: cancelled, runner-starved and
      timed-out jobs) and `D22` (configurable agent session timeout and resuming a timed-out
      session) to `docs/PLAN.md`. Update §9 (telemetry) and §13 (mark `0009` Implemented).
    - Add `--session-timeout` and `[agent] session_timeout_minutes` to the README's CLI flag
      list and configuration section.
    - Update the README's configuration section with:
      - the readable tables and keys;
      - that unknown tables and keys are reported;
      - how the base branch is resolved and when Orchestack refuses to guess;
      - that only PRs on `<branch_prefix>/*` branches are managed.

## Acceptance Criteria
- [ ] In a repository whose `origin/HEAD` is a feature branch while `origin/main` exists, and
      whose `.orchestack.toml` has no readable `base_branch`, `run` stops before syncing with an
      error naming both branches, and `init` will not write the feature branch. With
      `--base-branch main` or `[repo] base_branch = "main"`, it runs against `main`.
- [ ] `run` and `status` print the base branch, `check_cmd` and `branch_prefix` with their
      sources.
- [ ] A `.orchestack.toml` with `[project] base_branch`, `[paths]` or `[verify]` produces a
      warning per key naming its correct location. `doctor` exits non-zero.
- [ ] Non-default `[repo]` path keys are honoured end to end.
- [ ] An unrelated open PR neither blocks the queue nor receives Orchestack handling. An
      Orchestack PR with a mismatched base stops the run with a clear error.
- [ ] No code path opens a PR without an explicit base, and none reports a missing base as
      `main`.
- [ ] The Phase 0000 prompt contains the `.orchestack.toml` schema, and an invalid
      agent-written file fails the Phase 0000 Definition of Done.
- [ ] A Claude Code phase records `backend: claude`, the real model, and the token and cost
      totals from the session's `result` event in `daemon_metrics.jsonl`,
      `.daemon/session_state.json` and `docs/IMPLEMENTATION_STATS.md`.
- [ ] For the evidence session above, the reporter's tokens equal the once-per-`message.id`
      column, and its cost is within 1% of `$1.2645`.
- [ ] A PR with any cancelled check is never reported green and never has its "CI passed" box
      ticked.
- [ ] A runner-starved job is re-run once and then reported as blocked.
- [ ] A job cancelled at the execution-time limit starts a CI-heal session with its log.
- [ ] `orchestack run --session-timeout 90` and `[agent] session_timeout_minutes = 90` each
      give every agent turn a 90-minute limit on all three backends. Without either, the limit
      is 120 minutes, and `0` removes it.
- [ ] A session that hits the limit leaves its work in place, its telemetry is recorded rather
      than zeroed, and the next pass, including in cloud-container `--once` mode, resumes it.
- [ ] All existing tests in `scripts/tests/test_daemon_runner.py` pass unmodified (`B8`).
- [ ] `make fmt && make check` passes with zero errors.
- [ ] `docs/learnings/0009-branch-config-and-claude-telemetry-learnings.md` is written, and
      notes that `IMPLEMENTATION_STATS.md` rows recorded before this fix for Claude phases are
      about 2× too high. `docs/PR_DESCRIPTION.md` is written.
