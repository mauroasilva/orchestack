# Orchestack — Technical Architecture & Implementation Plan

**Orchestack** is a standalone, repository-agnostic autonomous development daemon and CLI that processes queued prompts (`prompts/queued/NNNN-slug.md`) and pull/merge request review feedback (`PR` / `MR`) across **GitHub** and **GitLab** repositories using pluggable coding agent backends (**Google Antigravity `agy`**, **Anthropic Claude Code `claude`**, and **OpenAI Codex `codex`**).

---

## 1. Overview & Vision

Orchestack evolved from the battle-tested `scripts/daemon_runner.py` (4,290 lines) and `scripts/tests/test_daemon_runner.py` (82 unit tests) of an earlier internal project. Rather than rewriting from scratch and risking regressions in edge cases discovered over dozens of production daemon runs, Orchestack seeds its repository directly with the proven baseline implementation and refactors it incrementally behind clean protocols while keeping all 82 baseline tests passing at every commit.

### Core Capabilities
1. **Point at Any Git Repository**: Run `orchestack run --repo /path/to/repo` (or inside any repo with `.orchestack.toml` or CLI flags) without copying daemon scripts into the target repository.
2. **Dual Forge Support (`ForgeProvider`)**: Native support for **GitHub** (`gh` CLI) and **GitLab** (`glab` CLI + GitLab REST API v4 for inline `DiffNote` threads, pipeline job trace logs, and MR approvals), with automatic detection from `git remote get-url origin`.
3. **Tri-Agent Support (`AgentBackend`)**: Run prompts and review fix loops on **Antigravity** (`agy`), **Claude Code** (`claude`), or **OpenAI Codex** (`codex`), with unified session resume, heartbeat monitoring, permission-denial auto-healing, and token/cost telemetry.
4. **Zero-Regression Guarantee**: Every battle-tested invariant (`B1`–`B8` in `docs/PROTOCOL.md` §3.1) is preserved and enforced by automated unit tests.

---

## 2. Key decisions

| ID | Decision | Status | Summary |
| :--- | :--- | :--- | :--- |
| **D1** | Seed & Strangler-Fig Refactor | Accepted | Seed repo with `scripts/daemon_runner.py` + 82 tests; refactor into `src/orchestack/` without breaking baseline tests. |
| **D2** | Target Repository Decoupling (`RepoConfig`) | Accepted | Replace hardcoded `REPO_ROOT` globals with an explicit `RepoConfig` loaded from `.orchestack.toml` + CLI flags (`--repo`). |
| **D3** | State & Lock Isolation | Accepted | Store daemon state, review loop state, and logs in `<target-repo>/.daemon/` (or `~/.orchestack/state/<repo-hash>/`). |
| **D4** | `ForgeProvider` Protocol | Accepted | Abstract all PR/MR, CI check, inline review comment, and merge operations behind `ForgeProvider` (`github`, `gitlab`). |
| **D5** | GitLab REST API via `glab api` | Accepted | Use `glab mr` for standard ops and `glab api projects/:id/merge_requests/:iid/...` for inline `DiffNote` threads, approvals, and job logs. |
| **D6** | `AgentBackend` Protocol | Accepted | Abstract session kickoff, resume, heartbeat, transcript status, summary extraction, and denial detection behind `AgentBackend`. |
| **D7** | Cross-Agent Session Resume Strategy | Accepted | Support native session continuation for Antigravity (`-r <uuid>`), Claude Code (`--resume <id>`), and Codex (`codex exec resume <id>`). |
| **D8** | Pluggable Permission-Denial Auto-Heal | Accepted | Normalize permission denials into `PermissionDenial` records and apply backend-specific whitelisting when `--auto-whitelist` is enabled. |
| **D9** | Multi-Forge CI Quota Fallback | Accepted | Detect both GitHub Actions and GitLab CI billing/quota failures and fall back to running `RepoConfig.check_cmd` locally on the PR/MR branch. |
| **D10** | Configurable Definition of Done (`DoD`) | Accepted | Generalize `check_definition_of_done()` via `RepoConfig` (`check_cmd`, `require_learnings`, `require_pr_description`). |
| **D11** | Backward-Compatible `scripts/daemon_runner.py` Facade | Accepted | Keep `scripts/daemon_runner.py` importing and re-exporting symbols from `orchestack.*` so all 82 baseline tests continue passing unchanged. |
| **D12** | Unified Multi-Agent Telemetry | Accepted | Normalize token usage, tool call counts, durations, and costs across Antigravity SQLite, Claude JSONL, and Codex JSONL logs. |
| **D13** | Three-State Repository Bootstrap & Phase 0000 PR-Comment Interview | Accepted | Support queue-ready, `docs/BRIEF.md`-only, and empty repositories via a Phase 0000 PR-comment interview loop that builds `docs/BRIEF.md`, `docs/PLAN.md`, and `prompts/queued/NNNN-*.md`. |
| **D14** | Versioned Daemon State (`v2`) & KV-Cache-Aware Session Routing | Accepted | Stamp `schema_version = 2` and `orchestack_version` in `.daemon/session_state.json` with automatic `v1 -> v2` migration, per-`conversation_id` `ended_reason`/window/TTL tracking (`300s` KV TTL, `350k` max resume context, `120k` cold re-prefill threshold), and compact Repair Context Packs for cold high-token or corrupt sessions. |
| **D15** | Harness VCS Ownership, Authoritative Telemetry & Strict Git/Permission Hygiene | Accepted | Prepend an unconditional Execution Contract forbidding agent-side pushes/MRs/CI polling, commit `docs/IMPLEMENTATION_STATS.md` before pushes and populate `logs/daemon_metrics.jsonl` 1:1 from `billed_usage`, isolate `.daemon/`/`logs/`/`.terraform*` via `.git/info/exclude` + path-filtered checks, normalize `PR_DESCRIPTION.md`/`MR_DESCRIPTION.md`, extract tail CI errors + GitLab `/vulnerability_findings`, and pre-seed/validate `mcp(...)` & companion `read_file(...)` rules. |
| **D16** | Cross-Platform Runtime & Agent-Default Models | Accepted | Run on Linux, macOS, and Windows through `orchestack.platform_compat` (PATHEXT-aware CLI lookup, npm `.cmd` shims via Node, stdin prompts on Windows, UTF-8 subprocess/console I/O, LF writes, per-OS notifications and Enter polling), and pass `--model` only when the user or `.orchestack.toml` names one so each agent CLI uses its own default. |
| **D17** | Cloud-Container Runtime Mode & Handled-Comment Markers | Accepted | `--cloud-container` (`ORCHESTACK_CLOUD_CONTAINER`, `cloud_container`) routes GraphQL-backed `gh pr`/`gh repo view` through `gh api` REST, keeps per-PR state in a PR state comment, checks connectivity via the HTTPS proxy, makes `--once` a single non-blocking pass and resumes only daemon-started agent sessions; in both modes replies carry `<!-- orchestack:handled ... -->` markers that are honoured when fetching feedback. |
| **D18** | Opt-In Unsandboxed Agents & Help-Probed Agent Flags | Accepted | `--unsandboxed` (`ORCHESTACK_UNSANDBOXED`, `unsandboxed`; default off) runs `claude --dangerously-skip-permissions`, `codex --dangerously-bypass-approvals-and-sandbox`, and `agy` without `--sandbox`; agent CLI flags are chosen from the installed CLI's `--help`, keeping the historical flags when it cannot be read. |
| **D19** | Validated Config Schema, Configurable Paths, Safe Base Branch & Scoped PR Handling | Accepted | `.orchestack.toml` is validated (every unread table and key is reported with its correct location; `doctor` fails on them), the `[repo]` path keys are honoured and kept inside the repository, an auto-detected base branch is refused when `origin/HEAD` is not `main`/`master` while `origin/main` or `origin/master` exists, and only open PRs on `<branch_prefix>/*` branches are managed; one on another base stops the run. |
| **D20** | Per-Backend Session Recording & Claude Usage Deduplication | Accepted | Every `claude`/`codex` turn is recorded in `sessions_by_prompt` (backend, model, steps, billed usage, cost); Claude usage is counted once per `message.id`, a `result` event is the authority for cost, usage and turns, and a session found in both the stream-json log and the projects transcript counts once. |
| **D21** | CI Conclusion Classification for Cancelled Jobs | Accepted | CI is green only when every check is `pass`/`skipping` and one is `pass`; cancelled jobs are classified as runner-starved (re-run once, then reported blocked), time-limit (healed with the job log), superseded (ignored) or other (reported once). |
| **D22** | Configurable Agent Session Timeout & Timed-Out Session Resume | Accepted | `--session-timeout` > `ORCHESTACK_SESSION_TIMEOUT` > `[agent] session_timeout_minutes` > 120 minutes (`0` = no limit) bounds every agent turn on all three backends; a session that hits the limit keeps its work and telemetry, exits non-zero, and is resumed on the next pass (also cloud `--once`). |

- **D1 — Seed & Strangler-Fig Refactor**: Rather than writing a greenfield daemon and re-discovering subtle race conditions, Orchestack starts with the exact `scripts/daemon_runner.py` and `scripts/tests/test_daemon_runner.py` of that earlier project. Every phase (`0001`–`0008`) extracts modules and capabilities into `src/orchestack/` while keeping the 82 baseline tests green.
- **D2 — Target Repository Decoupling (`RepoConfig`)**: All path constants (`REPO_ROOT`, `QUEUED_DIR`, `IMPLEMENTED_DIR`, `LEARNINGS_DIR`, `PR_DESC_PATH`, `DAEMON_DIR`) become properties on `RepoConfig`. Target repositories can optionally commit a `.orchestack.toml` file or rely on auto-detected defaults and CLI flags (`--repo`, `--forge`, `--agent`, `--base-branch`, `--check-cmd`).
- **D3 — State & Lock Isolation**: Each target repository gets its own isolated daemon lock (`daemon.lock`), review loop state (`review_state.json`), and session logs under `<repo_root>/.daemon/` by default, preventing cross-repo state collisions when running multiple Orchestack daemons concurrently.
- **D4 — `ForgeProvider` Protocol**: All source-code hosting operations are defined by a structural `typing.Protocol` (`ForgeProvider`) returning normalized dataclasses (`PullRequestInfo`, `CICheckResult`, `ReviewItem`, `MergeStatus`).
- **D5 — GitLab REST API via `glab api`**: GitLab Merge Requests distinguish between top-level notes, inline `DiffNote` discussions (`projects/:id/merge_requests/:iid/discussions`), and formal MR approvals (`projects/:id/merge_requests/:iid/approvals`). `GitLabForge` uses `glab api` with URL-encoded project paths (`owner%2Frepo`) to achieve full parity with `GitHubForge`.
- **D6 — `AgentBackend` Protocol**: Coding agents differ in CLI flags, session storage, and output formats. `AgentBackend` provides a uniform interface (`start_session`, `resume_session`, `get_heartbeat`, `get_session_status`, `extract_last_response`, `detect_permission_denials`, `whitelist_denial`).
- **D7 — Cross-Agent Session Resume Strategy**: Antigravity uses `agy chat -m agent -r <chat_id> <prompt>`, Claude Code uses `claude -p <prompt> --resume <session_id> --output-format stream-json --verbose`, and Codex uses `codex exec resume <session_id> <prompt> --json`. All three preserve multi-turn context across DoD auto-heal and PR/MR review fix cycles.
- **D8 — Pluggable Permission-Denial Auto-Heal**: Each backend detects sandbox/tool blocks using turn-scoped offsets (`cli_log_offset`, `turn_start_time`) and maps them to backend-specific allowlists (`~/.gemini/antigravity/User/settings.json` for `agy`, `.claude/settings.local.json` or `--allowedTools` for `claude`, and `--add-dir` / sandbox config for `codex`).
- **D9 — Multi-Forge CI Quota Fallback**: When remote CI fails purely due to runner quota or billing exhaustion (GitHub Actions billing message or GitLab shared runner `ci_quota_exceeded` / `runner_system_failure`), Orchestack checks out the PR/MR branch in a temporary worktree or working tree and executes `RepoConfig.check_cmd` locally before merging.
- **D10 — Configurable Definition of Done (`DoD`)**: Different repositories use different test commands (`make check`, `pytest`, `npm test`, `cargo test`) and documentation conventions. `RepoConfig` makes `check_cmd`, `require_learnings`, `require_pr_description`, and `branch_prefix` configurable per repo.
- **D11 — Backward-Compatible `scripts/daemon_runner.py` Facade**: To ensure the 82 unit tests in `scripts/tests/test_daemon_runner.py` (which monkeypatch attributes on `daemon_runner`) continue working without weakening any assertions, `scripts/daemon_runner.py` remains as a thin facade delegating to `orchestack` modules.
- **D12 — Unified Multi-Agent Telemetry**: `orchestack telemetry` extends `scripts/session_telemetry_report.py` to parse Antigravity `~/.gemini/antigravity/conversations/*.pb` / `state.vscdb`, Claude Code `~/.claude/projects/**/*.jsonl`, and Codex `~/.codex/sessions/**/*.jsonl` into a unified `SessionTelemetry` report.
- **D13 — Three-State Repository Bootstrap & Phase 0000 PR-Comment Interview**: Target repositories fall into one of three states (`src/orchestack/bootstrap.py`): (1) `QUEUE_READY` (has an existing queue of prompts or completed phases), (2) `BRIEF_ONLY` (contains `docs/BRIEF.md` and no `0001+` prompts), or (3) `EMPTY_REPO` (no brief and no prompt queue). In states 2 and 3, Orchestack automatically generates `prompts/queued/0000-bootstrap-plan-and-prompts.md` (initializing `<base_branch>` with an initial commit if `HEAD` does not exist yet), opens an initial PR whose description (`docs/PR_DESCRIPTION.md`) summarizes what the session understood it is trying to build, and interviews the user through numbered lists of questions in PR comments (`.daemon/phase0000_questions.md`, assuming nothing and exempt from the review-feedback circuit breaker) until it has enough clarity to finalize `docs/BRIEF.md` (in state 3), `docs/PLAN.md`, `docs/PROTOCOL.md`, `docs/LICENSE-HEADER.md`, `README.md`, and the full queue of `prompts/queued/0001-*.md`..`000N-*.md` prompts.
- **D14 — Versioned Daemon State (`v2`) & KV-Cache-Aware Session Routing**: `.daemon/session_state.json` carries top-level `schema_version = 2` and `orchestack_version` metadata (`src/orchestack/daemon_state.py`). Attaching to a legacy `v1` repository writes `.daemon/session_state.v1.bak.json`, backfills historical `billed_usage` from `docs/IMPLEMENTATION_STATS.md` and `logs/daemon_metrics.jsonl`, schedules `pending_git_index_cleanup` when `.daemon/*` or `logs/*` was previously tracked, and sanitizes `.daemon/agy-settings.json`. Each `PromptSessionRecord` tracks `latest_conversation_id`, `stats_synced_to_default_branch`, and `conversations: list[ConversationRecord]` (`ended_reason`, `steps`, final-turn `current_context_tokens`, `last_active_at`, `billed_usage`). Warm sessions (`< 300s` KV-cache TTL) with `current_context_tokens < 350_000` always resume `latest_conversation_id` via `agy -r <conversation_id>` with a concise continuation prompt; fresh `Repair Context Pack` sessions (`src/orchestack/recovery.py`) are spawned only when `current_context_tokens >= 350_000`, when the KV cache is cold (`>= 300s`) and `current_context_tokens >= 120_000`, or when resuming `<conversation_id>` fails with a corrupt/missing session error. CI auto-heal prompts strip Kubernetes/Docker runner startup headers, extract error blocks plus the last 120 lines of the job trace, query GitLab `/pipelines/:id/vulnerability_findings` (retrying for `Security::StoreScansWorker` lag), and append structured invocation headers to `logs/session-<prompt>.log`.
- **D15 — Harness VCS Ownership, Authoritative Telemetry & Strict Git/Permission Hygiene**: Every agent invocation (`initial`, warm `-r` resume, `dod_retry`, `ci_heal`, `review_feedback`) begins with the Orchestack Execution Contract (`src/orchestack/git_hygiene.py`) forbidding `git push`, `glab mr create`, `gh pr create`, or remote CI polling/timers. Before pushing or opening/updating an MR/PR, Orchestack resets stale prior-phase `PR_DESCRIPTION.md`/`MR_DESCRIPTION.md` at branch creation, normalizes `docs/PR_DESCRIPTION.md` and `docs/MR_DESCRIPTION.md` in Definition of Done checks without `dod_retry`, commits `docs/IMPLEMENTATION_STATS.md` (`docs(telemetry): record <phase> implementation stats`) on the feature branch immediately before push so zero branches are left `[ahead 1]`, and populates `logs/daemon_metrics.jsonl` 1:1 from aggregated `billed_usage` across all phase conversations (`input_tokens`, `cache_write_tokens`, `cache_read_tokens`, `output_tokens`, `total_tokens`, `cache_hit_ratio`, `conversation_count`, `discarded_cost_usd`, `heal_cost_usd`, `cost_usd`). `.git/info/exclude` automatically installs `.daemon/`, `logs/`, `.terraform/`, and `.terraform.*`, untracks legacy tracked runtime files, filters `:!.daemon` and `:!logs` in all dirty-tree checks so post-MR telemetry writes never trigger `-impl` branches, pre-seeds `.daemon/agy-settings.json` (`read_file`/`write_file`/`edit_file` on repo root, companion repo `read_file`, `make check`, `.terraform.bin/terraform`), emits `mcp(...)` rules for `jetski` MCP denials, and halts cleanly on duplicate consecutive denials.
- **D16 — Cross-Platform Runtime & Agent-Default Models**: Operating-system differences live in `src/orchestack/platform_compat.py`, which reads the platform through one patchable function (`current_platform()`). CLI lookup adds per-OS install directories and Windows `PATHEXT` matching; the daemon resolves the selected backend's CLI (`agy`, `claude`, or `codex`) instead of always requiring `agy`. On Windows, Claude and Codex prompts go through stdin (avoiding `cmd.exe` re-parsing and the 32,767-character command-line limit), npm `.cmd` shims run through Node directly, other batch launchers reject `cmd.exe` metacharacters, and GitHub bodies over 8,000 characters use `--body-file -`. Subprocess output is decoded as UTF-8, console streams are made UTF-8-safe, and text files are written with LF endings. Notifications use `osascript` (macOS), `notify-send` (Linux), or a PowerShell balloon tip (Windows). No model is forced: without `--model` or `[agent] model`, every agent CLI uses its own default (`DEFAULT_MODEL` is kept only as a documented constant). Open gap: Antigravity/Codex permission rules, repo-scoped `agy` session lookup and telemetry attribution still match POSIX path strings; their tests are strict `xfail` on Windows until that is generalized.
- **D17 — Cloud-Container Runtime Mode & Handled-Comment Markers**: Short-lived cloud containers (for example Claude Code cloud sessions) can block GitHub's GraphQL API, allow outbound traffic only through an HTTPS proxy, and lose local files when recycled. `RepoConfig.cloud_container` (CLI `--cloud-container`, env `ORCHESTACK_CLOUD_CONTAINER`, toml `cloud_container`; default off) switches Orchestack to a mode built for that: (1) `GitHubForge(rest_only=True)` answers the `gh pr list/view/create/edit/comment/checks/merge`, `gh repo view` and `gh auth status` commands it uses through `forge/gh_rest.py`, which calls `gh api` and prints the same `--json` fields, states, check buckets and GraphQL node IDs as `gh`, so parsing stays shared with local mode (local mode still runs real `gh pr ...`); the REST slug is pinned to the target repository's `origin` because `gh` otherwise infers it from the working directory; (2) per-PR tracking data (`processed_ids`, `ci_heal_attempts`, `review_feedback_attempts`) is stored in a single collapsed state comment on the PR, trusted only when written by the authenticated account (GitLab keeps `logs/pr_reviews.json`); (3) `check_network_connectivity()` succeeds by reaching the configured `HTTPS_PROXY`; (4) `doctor` checks authentication with `gh api user`; (5) `run --once` calls `wait_for_pr_merge(single_pass=True)`, which handles feedback and CI once without sleeping and exits while a PR is still open; (6) agent sessions are only resumed when this daemon process started them, because the container's agent history can hold the hosting agent's own sessions. In **both** modes, every reply posted after addressing review comments or a CI failure carries a hidden `<!-- orchestack:handled <ids> -->` marker on its first line (which survives `truncate_pr_comment()`), and `fetch_unprocessed_reviews()` treats IDs listed in Orchestack's own comments as processed without extra forge calls.
- **D18 — Opt-In Unsandboxed Agents & Help-Probed Agent Flags**: Headless sessions already approve every tool Orchestack can whitelist, so on hosts that are isolated anyway the deny-whitelist-resume round trip (`B2`) only costs turns. `RepoConfig.unsandboxed` (CLI `--unsandboxed`, env `ORCHESTACK_UNSANDBOXED`, toml `unsandboxed`; default off) runs `claude` with `--dangerously-skip-permissions`, `codex exec` and `codex exec resume` with `--dangerously-bypass-approvals-and-sandbox` (and no sandbox or `--add-dir` flags), and `agy` without `--sandbox`, adding `--dangerously-skip-permissions` or `--yolo` only when `agy --help` lists it. The daemon logs `Agent sandbox : OFF` and warns when running as root would make Claude Code refuse the flag. Denial detection and whitelisting stay in place. Separately, agent CLIs rename flags between releases (Codex removed `--full-auto`, and `codex exec resume` never accepted `--sandbox` or `--add-dir`), so `agents/cli_flags.py` reads a CLI's `--help` once per process; `CodexAgent` uses `--approve-for-me` when `--full-auto` is gone and `-c sandbox_mode=...` / `-c sandbox_workspace_write.writable_roots=[...]` on resume. When the help cannot be read, the historical flags are passed unchanged.
- **D19 — Validated Config Schema, Configurable Paths, Safe Base Branch & Scoped PR Handling**: A target's Phase 0000 agent once wrote `[project] base_branch`, `[paths]` and `[verify] check_cmd`, none of which Orchestack reads, and the daemon fell back to `origin/HEAD`, which was a feature branch. `load_repo_config()` now validates the file against `READABLE_TOML_KEYS` and records a `ConfigIssue` per unread table or key, naming its correct location (`[project] base_branch is not read; move it to [repo] base_branch`); `run` and `status` log a WARNING per issue and `doctor` fails. There are no aliases. The `[repo]` path keys (`queued_dir`, `implemented_dir`, `learnings_dir`, `pr_description_path`, `daemon_dir`) are read into `RepoConfig.paths` and used by the daemon, bootstrap and DoD; absolute paths and paths that leave the repository (through `..` or a symlink) are rejected naming the file and key. `RepoConfig.setting_sources` records where `base_branch`, `branch_prefix`, `check_cmd` and `session_timeout_minutes` came from, and the `run` banner and `status` print each with its source. When the base branch is auto-detected and `origin/HEAD` names a branch other than `main`/`master` while `origin/main` or `origin/master` exists, `run` stops before syncing (a `--dry-run` only warns), `status` and `doctor` report it, and `init` refuses to write it without `--base-branch`. Open-PR handling is scoped to `<branch_prefix>/*` head branches (`list_open_prs_raw` returns `baseRefName`); other PRs are logged once at INFO and never get review or CI handling. An Orchestack PR whose base differs from the resolved base stops the run, naming the PR, its base and the resolved base, before anything is synced or branched, in every mode. The REST translator raises `MissingBaseBranchError` for `pr create` without `--base`, and a missing base is `""`, never `"main"`. The Phase 0000 prompt carries the exact `.orchestack.toml` schema (`render_orchestack_toml()`), and an agent-written file with unread tables or keys fails the Phase 0000 Definition of Done.
- **D20 — Per-Backend Session Recording & Claude Usage Deduplication**: `claude` and `codex` sessions were never written to `sessions_by_prompt`, so phase records fell back to `extract_session_transcript_metrics()`, which only read Antigravity transcripts, and `build_phase_metrics_record()` defaulted to `agy`/`gemini` with zero usage. Every `claude`/`codex` turn (initial, resume, CI heal, review) is now recorded under the backend's session id via `record_backend_conversation()`, with backend, model, steps, billed usage, duration and cost; `extract_session_transcript_metrics()` dispatches on the active backend (Claude: `logs/session-<stem>.log` first, then `~/.claude/projects/<slug>/<session_id>.jsonl`), and phase records use the active backend's name and `"unknown"` for a model they cannot determine. Claude Code transcripts write one line per content block, each repeating the message's `usage`, so `parse_claude_events_telemetry()` counts usage once per `message.id` (the last line wins), counts steps as unique assistant messages or `result.num_turns`, and treats each `result` event as the authority for its run's cost and usage. A session present in both the stream-json log and the projects transcript is counted once, preferring the source with a `result` event (`dedupe_session_telemetry()`). The `v1 -> v2` migration labels a conversation whose models are all `claude-*` as `claude` and drops `<synthetic>` and the placeholder `gemini`; recorded numbers are not rewritten.
- **D21 — CI Conclusion Classification for Cancelled Jobs**: `gh pr checks` reports five buckets, and a `cancel` check used to count as not failed, so a PR whose test job never started was marked green. `forge/ci_checks.py` defines green as every check `pass` or `skipping` with at least one `pass`, and the daemon logs the per-bucket counts. Cancelled jobs are classified from their annotations, steps and later runs (GitHub: `actions/runs`, `jobs`, `check-runs/<id>/annotations`; GitLab: `started_at`, `failure_reason` and the job trace): `runner_not_acquired` jobs are re-run once per run (`rerun-failed-jobs`; GitLab retries the job), recorded in the PR state (`ci-rerun-<run>`), and a repeat posts one "CI blocked on runner capacity" comment with no heal and no tick; `time_limit` jobs (which end `cancelled`, not `timed_out`) start a CI-heal session with the job's log tail and a prompt that says the job hung; `superseded` jobs are ignored and the newer run is judged; anything else is reported once, with no heal and no tick.
- **D22 — Configurable Agent Session Timeout & Timed-Out Session Resume**: A fixed 30-minute limit killed a session that had nearly finished. `RepoConfig.session_timeout_minutes` (CLI `--session-timeout` on `run`, `status` and `doctor`, env `ORCHESTACK_SESSION_TIMEOUT`, toml `[agent] session_timeout_minutes`, default 120; `0` means no limit; invalid values are rejected naming their source) is passed to every `run_turn(timeout=...)` and enforced by `run_session_process()` for `agy` (terminate, then kill; exit code 124). The banner and `status` show the limit and its source. A session that hits the limit logs an error with the limit, the run time and how to raise it, keeps the branch and working tree, records the session id as timed out in `session_state.json` (`timed_out_session_id`), records its partial telemetry, and exits non-zero. The next pass, including cloud-container `--once`, resumes the recorded session (Orchestack recorded the id itself, so the `D17` rule does not apply); it starts a fresh session only if that resume fails, and logs that.

---

## 3. Baseline Regression Invariants (`B1`–`B8`)

Detailed in `docs/PROTOCOL.md` §3.1, the following 8 invariants are non-negotiable across all phases:
- **B1 — Turn-Scoped Timestamp Filtering**: `since_timestamp` and `_normalize_db_timestamp()` prevent stale session IDs or old denials from leaking into new turns.
- **B2 — Turn-Scoped Permission Denial & Multiline Command Extraction**: `cli_log_offset` and `turn_start_time` scope denial checks to the active turn; multiline shell blocks are collapsed and tokenized cleanly; URL denials whitelist `read_url`.
- **B3 — False `MERGED` State & `-impl` Branch Collision Prevention**: `is_prompt_merged_into_origin_main()` verifies `prompts/implemented/` on `origin/<base_branch>`, checks `git merge-base --is-ancestor`, and creates a `-impl` branch when an older PR was merged without moving the prompt file. `find_prompt_path_for_branch()` resolves prompt files across `-impl` suffixes and both `queued/` and `implemented/` directories.
- **B4 — Infinite PR/MR Review Loop Prevention**: `processed_ids` are always persisted (even when prompt path is missing); `[bot]` and `DAEMON_TAG` comments are ignored; `APPROVED` reviews are recorded as seen without triggering fix turns; summaries >60,000 chars are truncated; `max_auto_heal_attempts` circuit breakers halt runaway loops.
- **B5 — CI Billing/Quota Failure Local Test Fallback**: `is_ci_billing_or_quota_failure()` falls back to inspecting run/job logs when `conclusion == "FAILURE"` has no URL and verifies local tests via `verify_local_tests_for_pr()`.
- **B6 — Pure Headless CLI Isolation & Single-Run DoD**: Never mutate GUI IDE state during headless runs; execute `check_definition_of_done()` inside `execute_prompt_session()` rather than duplicating it in `main()`.
- **B7 — Git Staging Safety & Stale `PR_DESCRIPTION.md` Cleanup**: `verify_git_staging_safety()` blocks secrets/dotenvs/large binaries while allowing `docs/PR_DESCRIPTION.md`, and fresh prompt branches delete stale `docs/PR_DESCRIPTION.md` before launching the agent.
- **B8 — Cloud-Sync Lock Cleanup, Network Resilience, & Interactive Recheck**: Clean stale `.git/**/*.lock` files, wait for network connectivity with exponential backoff, and support pressing `Enter` during idle sleep via `_interruptible_sleep()`.

---

## 4. Target Repository & Configuration Architecture (`.orchestack.toml`)

Target repositories are configured via `.orchestack.toml` at the target repository root, overridden by environment variables (`ORCHESTACK_*`) and CLI flags (CLI > env > toml > auto-detected/default). All fields have sensible defaults so zero-config repositories work out of the box. Only the tables and keys below are read; every other table or key is reported with its correct location (`run` and `status` warn, `doctor` fails), and there are no aliases (`D19`).

```toml
[repo]
base_branch = "main"                     # Auto-detected from origin/HEAD if omitted, unless ambiguous (D19)
branch_prefix = "orchestack"             # Branch naming: <branch_prefix>/<NNNN>-<slug>; only these PRs are managed
queued_dir = "prompts/queued"            # Repository-relative; absolute or escaping paths are rejected
implemented_dir = "prompts/implemented"
learnings_dir = "docs/learnings"
pr_description_path = "docs/PR_DESCRIPTION.md"
daemon_dir = ".daemon"
companion_repos = []
auto_merge_base_branch = false

[dod]
check_cmd = "make check"                 # Auto-detected if omitted (Makefile `check` target -> pytest -> npm test -> cargo test -> go test)
require_learnings = true
require_pr_description = true

[forge]
provider = "auto"                        # "auto" | "github" | "gitlab"
host = ""                                # Optional custom host for self-hosted GitHub Enterprise / GitLab
project = ""                             # Optional owner/repo or group/subgroup/repo override
auto_whitelist_collaborators = true
trusted_authors = []

[agent]
backend = "agy"                          # "agy" | "claude" | "codex"
model = ""                               # Optional; omitted means each CLI's own default model (D16)
session_timeout_minutes = 120            # Per agent turn; 0 = no limit (D22)
heal_effort = "medium"

[orchestack]
cloud_container = false                  # D17
unsandboxed = false                      # D18
```

The base branch resolves as `--base-branch` > `ORCHESTACK_BASE_BRANCH` > `[repo] base_branch` > auto-detection. Auto-detection reads `origin/HEAD`; when that names a branch other than `main`/`master` while `origin/main` or `origin/master` exists, Orchestack refuses to guess (`run` stops before syncing, `status` and `doctor` report it, `init` will not write it) until the base is named (`D19`).
---

## 5. `ForgeProvider` Abstraction (GitHub & GitLab)

Located in `src/orchestack/forge/`:
- `base.py`: Defines `ForgeProvider(Protocol)` and normalized models:
  - `PullRequestInfo(number: int, title: str, url: str, head_ref: str, base_ref: str, state: str, is_draft: bool, mergeable: str)`
  - `CICheckResult(status: Literal["PENDING", "PASSED", "FAILED", "QUOTA_EXCEEDED"], details: str, failed_urls: list[str])`
  - `ReviewItem(id: str, author: str, body: str, created_at: str, path: str | None, line: int | None, item_type: Literal["review", "inline_comment", "discussion_comment"])`
- `github.py` (`GitHubForge`):
  - Wraps `gh pr list`, `gh pr view`, `gh pr create`, `gh pr checks`, `gh pr comment`, `gh pr merge`, `gh run view`, and `gh api repos/{owner}/{repo}/pulls/{num}/...`.
- `gitlab.py` (`GitLabForge`):
  - Wraps `glab mr list`, `glab mr view`, `glab mr create`, `glab mr note`, `glab mr merge`, and `glab api projects/{urlencoded_path}/merge_requests/{iid}/...`.
  - Queries `/discussions` to extract both general notes and inline `DiffNote` threads (extracting `position.new_path` and `position.new_line`), `/approvals` for approval state, and `/pipelines` + `/jobs/{job_id}/trace` to detect GitLab CI failures and quota exhaustion (`ci_quota_exceeded`, `shared_runners_minutes_limit_exceeded`).
- `detect.py`:
  - Parses `git remote get-url origin` (supporting HTTPS and SSH `git@host:group/subgroup/repo.git` URLs) and selects `GitHubForge` or `GitLabForge`.

---

## 6. `AgentBackend` Abstraction (Antigravity, Claude Code, OpenAI Codex)

Located in `src/orchestack/agents/`:
- `base.py`: Defines `AgentBackend(Protocol)` and normalized models:
  - `AgentSessionResult(session_id: str | None, exit_code: int, completed_normally: bool, error_message: str | None, last_response: str, cli_log_offset: int, turn_start_time: float)`
  - `PermissionDenial(tool_name: str, resource: str, command_prefix: str | None, raw_reason: str)`
  - `HeartbeatSnapshot(active: bool, latest_activity: str, updated_at: float)`
- `antigravity.py` (`AntigravityAgent`):
  - Kickoff: `agy chat -m agent <prompt>` (cwd = `repo_config.repo_root`).
  - Resume: `agy chat -m agent -r <session_id> <prompt>`.
  - State & Heartbeat: Reads SQLite `state.vscdb` and `~/.gemini/antigravity/conversations/<id>.pb` / brain task logs, preserving `since_timestamp` and `_normalize_db_timestamp()`.
- `claude_code.py` (`ClaudeCodeAgent`):
  - Kickoff: `claude -p <prompt> --output-format stream-json --verbose`.
  - Resume: `claude -p <prompt> --resume <session_id> --output-format stream-json --verbose`.
  - State & Heartbeat: Parses the JSONL event stream (`system.init` for `session_id`, `assistant` tool-use blocks for live heartbeat, `result` event for final summary, cost, and token usage) and `~/.claude/projects/<project-slug>/<session_id>.jsonl`.
- `codex.py` (`CodexAgent`):
  - Kickoff: `codex exec <prompt> --json -C <repo_root>`.
  - Resume: `codex exec resume <session_id> <prompt> --json`.
  - State & Heartbeat: Parses the JSONL event stream (`thread.started` / `session_id`, `item.completed` with `agent_message` or `command_execution`, `turn.completed` with token usage) and `~/.codex/sessions/**/rollout-*.jsonl`.

---

## 7. Permission Denial & Auto-Heal Engine Across Backends

When an agent is blocked from running a shell command or reading a URL/file:
1. `agent.detect_permission_denials(session_id, cli_log_path, cli_log_offset, turn_start_time)` scans only output generated during the current turn (`B1`, `B2`).
2. Multiline command strings are normalized via `extract_command_prefix()`.
3. If `--auto-whitelist` is enabled:
   - `AntigravityAgent`: Updates `antigravity.terminalCommandAutoExecution` allowlist or `read_url` policy in `~/.gemini/antigravity/User/settings.json`.
   - `ClaudeCodeAgent`: Adds `"Bash(<prefix>:*)"` or `"WebFetch"` to `<repo_root>/.claude/settings.local.json` (`permissions.allow`) or passes `--allowedTools`.
   - `CodexAgent`: Adjusts `<repo_root>/.codex/config.toml` approval policy or passes `--add-dir` / sandbox flags on resume.
4. Resumes the exact same session instructing the agent to retry the blocked step.

---

## 8. Daemon Loop & State Machine

Located in `src/orchestack/bootstrap.py` and `scripts/daemon_runner.py`:
- Each cycle classifies the target repository into `QUEUE_READY`, `BRIEF_ONLY`, or `EMPTY_REPO` (`D13`) via `detect_repo_bootstrap_state()` and executes priority tiers:
  1. **Tier 1 — Open PR/MR Review & CI Loop (plus Phase 0000 Interview Loop)**:
     - Lists open PRs/MRs whose head branch is `<branch_prefix>/*` (other PRs are logged once at INFO and left alone); an Orchestack PR whose base differs from the resolved base branch stops the run before anything is synced or branched (`D19`).
     - If an open PR/MR is on the Phase 0000 bootstrap branch (`<prefix>/0000-bootstrap-plan-and-prompts`):
       - Polls `fetch_unhandled_pr_feedback()` for user replies to the numbered interview questions, exempting active Phase 0000 interviews from `max_auto_heal_attempts` circuit breakers.
       - When new user answers arrive, builds a Phase 0000 interview prompt (`build_phase_0000_interview_prompt()`) and resumes the Phase 0000 session to update the PR description (`docs/PR_DESCRIPTION.md`) and either post the next numbered question comment (`format_phase_0000_questions_comment()`) or, once all ambiguities are resolved, finalize `docs/BRIEF.md` (when starting from `EMPTY_REPO`), `docs/PLAN.md`, `docs/PROTOCOL.md`, `docs/LICENSE-HEADER.md`, `README.md`, and `prompts/queued/0001-*.md`..`000N-*.md`, move `0000-bootstrap-plan-and-prompts.md` to `prompts/implemented/`, and post a completion comment (`format_phase_0000_completion_comment()`).
       - Never marks a Phase 0000 PR ready-for-merge while awaiting user answers; marks ready only after `is_phase_0000_complete()` is satisfied (`prompts/implemented/0000-bootstrap-plan-and-prompts.md`, `docs/PLAN.md`, and at least one `0001+` queued prompt exist).
     - For standard implementation PRs/MRs:
       - Checks CI status via `ForgeProvider.get_ci_status()`. If CI failed due to quota (`QUOTA_EXCEEDED`), runs `verify_local_tests_for_pr()`.
       - Never reports CI green while a check is cancelled: CI is green only when every check is `pass`/`skipping` and one is `pass`. Runner-starved jobs are re-run once and then reported blocked, jobs cancelled at the CI time limit are healed with their log, superseded runs are ignored, and other cancellations are reported once (`D21`).
       - Fetches unprocessed human reviews and inline comments via `ForgeProvider.get_unprocessed_reviews()`.
       - If actionable feedback or non-quota CI failure exists (and `attempts < max_auto_heal_attempts`), resumes or starts an `AgentBackend` session on the PR/MR branch, verifies DoD, commits, pushes, and posts a truncated (`<= 60,000` chars) summary comment tagged with `DAEMON_TAG`.
       - If CI passed (or local fallback passed) and no unresolved reviews remain, merges the PR/MR via `ForgeProvider.merge_pr()`.
  2. **Tier 2 — Next Queued Prompt Execution (or Initial Phase 0000 Kickoff)**:
     - If the repository is in `BRIEF_ONLY` or `EMPTY_REPO` state and no open Phase 0000 PR exists:
       - Ensures `<base_branch>` has an initial commit (`ensure_base_branch_initialized()`), scaffolds `prompts/queued/0000-bootstrap-plan-and-prompts.md` and `.daemon/bootstrap_state.json` (`scaffold_phase_0000_prompt()`), creates branch `<prefix>/0000-bootstrap-plan-and-prompts`, launches the initial Phase 0000 session to author `docs/PR_DESCRIPTION.md` (summary of understanding) and `.daemon/phase0000_questions.md`, opens the Phase 0000 PR with that summary description, and posts the first PR comment with a numbered list of clarifying questions.
     - If the repository is in `QUEUE_READY` state:
       - Scans `repo_config.queued_dir` for the lowest-numbered `NNNN-*.md` prompt.
       - Checks `is_prompt_merged_into_origin_main()` (`B3`). Creates branch `<prefix>/<NNNN>-<slug>` (or `-impl` if an earlier branch was merged without moving the prompt file).
       - Removes any stale `docs/PR_DESCRIPTION.md` (`B7`).
       - Runs `execute_prompt_session()` via `AgentBackend`, enforcing `check_definition_of_done()` (`B6`) and permission auto-healing (`B2`) up to `max_auto_heal_attempts`. Every turn runs under the session time limit (`D22`); a session stopped at the limit keeps its work, is recorded as timed out, and is resumed on the next pass.
       - Verifies git staging safety (`B7`), moves prompt from `queued/` to `implemented/`, commits, pushes, and opens the PR/MR via `ForgeProvider.create_pr()`.

---

## 9. Multi-Agent Telemetry & Reporting

Located in `src/orchestack/telemetry/`:
- Generalizes `scripts/session_telemetry_report.py` to support Antigravity, Claude Code, and Codex sessions.
- Produces Markdown and JSON telemetry reports detailing per-session and aggregate metrics: prompt ID, backend, model, turn count, wall-clock duration, input/cached/output tokens, estimated cost, tool invocations, permission denials healed, and DoD auto-heal count.
- Records every agent turn per backend (`D20`): `agy` conversations from their transcripts, `claude` and `codex` sessions under their own session ids with backend, model, steps, billed usage and cost. Phase records in `logs/daemon_metrics.jsonl` take the active backend's name and `"unknown"` for an undetermined model, never `agy`/`gemini` by default.
- Counts Claude Code usage once per `message.id` (transcripts repeat a message's `usage` on every content-block line), takes cost, usage and turns from `result` events when present, and counts a session found in both the stream-json log (`logs/session-<stem>.log`) and the projects transcript once, preferring the source with a `result` event. `docs/IMPLEMENTATION_STATS.md` rows for Claude phases recorded before `0009` are about 2× too high and are not rewritten.
- Records the partial telemetry of a session stopped at the session time limit (`D22`).
- Generates and maintains `docs/IMPLEMENTATION_STATS.md` (`render_implementation_stats_markdown()` and `update_implementation_stats()`), recording per-phase implementation time and total token cost across implementation and PR/MR review turns while preserving historical non-zero phase statistics when older local transcripts are absent.

---

## 10. CLI Surface & Entry Points

Located in `src/orchestack/cli.py`:
- `orchestack run [--repo PATH] [--forge auto|github|gitlab] [--agent agy|claude|codex] [--base-branch NAME] [--session-timeout MINUTES] [--once] [--interval SEC] [--auto-whitelist]` — The startup banner prints the base branch, branch prefix, check command and session timeout with their sources.
- `orchestack init [--repo PATH] [--forge ...] [--agent ...] [--base-branch NAME]` — Refuses to write an ambiguous auto-detected base branch (`D19`). Scaffolds `.orchestack.toml`, `prompts/queued/`, `prompts/implemented/`, `docs/learnings/`, and `.gitignore` entries in any target git repository.
- `orchestack status [--repo PATH] [--json] [--base-branch NAME] [--session-timeout MINUTES]` — Prints each setting with its source, warns on unread `.orchestack.toml` keys and an ambiguous base branch, and displays detected repository bootstrap state (`queue_ready`, `brief_only`, `empty_repo`), queued/implemented prompt counts, open PR/MR status, lock status, and recent session state.
- `orchestack doctor [--repo PATH] [--agent agy|claude|codex] [--base-branch NAME] [--session-timeout MINUTES]` — Fails on unread `.orchestack.toml` tables or keys and on an ambiguous base branch; checks the agent named by `--agent` or `[agent] backend`. Verifies git remote, forge CLI auth (`gh auth status` / `glab auth status`), agent CLI binary availability (`agy`, `claude`, `codex`), and `.orchestack.toml` validity.
- `orchestack telemetry [--repo PATH] [--format markdown|json] [--update-stats] [--stats-file PATH]` — Generates multi-agent session telemetry reports and updates `docs/IMPLEMENTATION_STATS.md`.
- Legacy flags passed directly (`orchestack --once` or `python3 scripts/daemon_runner.py --once`) remain 100% supported (`D11`).

---

## 11. Security, Secrets, & Git Staging Safety

- `verify_git_staging_safety()` runs before every `git add` / `git commit` in the target repository.
- Blocks `.env*`, private keys (`*.pem`, `*.key`, `id_rsa`), credentials files, and binaries >5 MB while explicitly permitting `repo_config.pr_description_path`.
- Never logs raw API tokens or mutates global IDE GUI state (`B6`).

---

## 12. Testing & Quality Bar

- `make check` runs `ruff check`, `ruff format --check`, `mypy`, `pytest` (including all 82 baseline tests in `scripts/tests/test_daemon_runner.py` plus new unit tests in `tests/`), and `tests/docs/test_indexes.py`.
- All external CLI calls (`git`, `gh`, `glab`, `agy`, `claude`, `codex`) must be mocked in unit tests; no unit test may make real network requests or spawn live LLM sessions.

---

## 13. Phased delivery

| Phase | Slug | Scope & Deliverables | Status |
| :--- | :--- | :--- | :--- |
| 0001 | `core-package-and-repo-config` | Extract `RepoConfig`, `.orchestack.toml` loader, `--repo` CLI support, and configurable DoD while keeping `scripts/daemon_runner.py` and all 82 baseline tests green. | Implemented |
| 0002 | `forge-provider-protocol-and-github` | Define `ForgeProvider` protocol & data models in `src/orchestack/forge/` and extract `GitHubForge` from `daemon_runner.py`. | Implemented |
| 0003 | `gitlab-forge-provider` | Implement `GitLabForge` (`glab mr` + `glab api` for inline `DiffNote` discussions, approvals, and CI job trace quota checks) and forge auto-detection from git remotes. | Implemented |
| 0004 | `agent-backend-protocol-and-antigravity` | Define `AgentBackend` protocol & `PermissionDenial` models in `src/orchestack/agents/` and extract `AntigravityAgent` with all `B1`/`B2`/`B6` invariants preserved. | Implemented |
| 0005 | `claude-code-and-codex-agent-backends` | Implement `ClaudeCodeAgent` (`claude`) and `CodexAgent` (`codex`) with session resume, JSONL heartbeat/summary parsing, and backend-specific permission auto-whitelisting. | Implemented |
| 0006 | `cli-subcommands-and-multi-agent-telemetry` | Implement `orchestack` subcommands (`run`, `init`, `status`, `doctor`, `telemetry`), update `scripts/run_daemon.sh`, and add cross-agent telemetry reporting. | Implemented |
| 0007 | `phase-implementation-stats-tracking` | Record per-phase implementation time and total token cost in `docs/IMPLEMENTATION_STATS.md` via telemetry reporting and daemon phase completion hooks. | Implemented |
| 0008 | `phase-0000-bootstrap-and-pr-interview` | Support 3 target repository states (`QUEUE_READY`, `BRIEF_ONLY`, `EMPTY_REPO`) with a Phase 0000 bootstrap PR and iterative numbered-question PR-comment user interviews to build `docs/BRIEF.md`, `docs/PLAN.md`, and `prompts/queued/NNNN-*.md`. | Implemented |
| 0009 | `branch-config-and-claude-telemetry` | Validate `.orchestack.toml` (report unread tables and keys, honour the `[repo]` path keys), resolve the base branch safely instead of trusting `origin/HEAD`, scope PR handling to `<branch_prefix>/*` PRs with a matching base, never report a cancelled CI check as green (re-run runner-starved jobs once, heal jobs killed at the time limit), make the agent session timeout configurable (`--session-timeout`, `[agent] session_timeout_minutes`) and resume a timed-out session, record Claude/Codex sessions per backend, and count Claude usage once per message. | Implemented |
