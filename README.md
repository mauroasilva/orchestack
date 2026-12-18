# Orchestack

**Orchestack** is an autonomous multi-repository prompt queue runner, CI self-healer, and PR/MR review feedback daemon.

Point `orchestack` at any Git repository hosted on **GitHub** (`gh`) or **GitLab** (`glab`), choose your coding agent (**Google Antigravity `agy`**, **Claude Code `claude`**, or **OpenAI Codex `codex`**), and Orchestack will autonomously:

1. **Reconcile Repository & Branch State**: Detect in-progress branches, unmerged work, or open PRs/MRs on startup without losing uncommitted work or falling into false-merge loops.
2. **Execute Queued Prompts in Sandboxed Isolation**: Pick the lowest-numbered prompt in `prompts/queued/`, create a clean branch, run the coding agent in least-privilege sandbox mode with an interactive security gate, and verify the repository's Definition of Done (`check_cmd`, learnings handoff, PR description).
3. **Open Rich Pull / Merge Requests**: Push the branch, verify git staging safety (preventing accidental `.gitignore` omissions in protected directories), and open a comprehensive PR (GitHub) or MR (GitLab).
4. **Auto-Heal CI Failures (with Quota/Billing Fallback)**: Monitor GitHub Actions or GitLab CI pipelines, automatically feed failed job logs back into the agent session (`-c` / `resume --last`) to fix broken builds, or fall back to local test verification if cloud CI minutes/quotas are exhausted.
5. **Address Reviewer Feedback & Inline Diff Threads**: Poll PR/MR review comments, review summaries, and inline diff discussions, resume the agent session to implement fixes or answer technical questions, push commits, and post a structured response back to the PR/MR thread—guarded by configurable circuit breakers.
6. **Cross-Agent Telemetry & Cost Reporting**: Track steps, tool calls, token usage, and estimated USD cost across Antigravity (`agy`), Claude Code (`claude`), and Codex (`codex`), plus per-phase implementation time and cost in [`docs/IMPLEMENTATION_STATS.md`](docs/IMPLEMENTATION_STATS.md).
7. **Three-State Repository Bootstrap & PR Interview (`Phase 0000`)**: Support queue-ready, `docs/BRIEF.md`-only, and empty repositories via a `Phase 0000` bootstrap PR and iterative numbered-question PR-comment user interviews.

---

## Prerequisites

1. **Python 3.12+** and [**`uv`**](https://docs.astral.sh/uv/) for dependency and environment management.
2. **Git & Forge CLI** — Your target repository's `origin` remote must point to **GitHub** or **GitLab**, with the matching CLI installed and authenticated:
   - **GitHub**: `gh auth login` (verify with `gh auth status`)
   - **GitLab**: `glab auth login` (verify with `glab auth status`)
3. **Coding Agent CLI** — At least one supported agent binary available on your `PATH`:
   - Google Antigravity (`agy`), Claude Code (`claude`), or OpenAI Codex (`codex`).
   - Only the CLI for the agent you select (`--agent`) needs to be installed.

### Platform Support

Orchestack runs on **Linux**, **macOS**, and **Windows** (Python 3.12+ on each).

| | Linux | macOS | Windows |
| :--- | :--- | :--- | :--- |
| Run the daemon | `uv run orchestack run ...` or `./scripts/run_daemon.sh` | same as Linux | `uv run orchestack run ...` or `scripts\run_daemon.ps1` |
| Agent / forge CLI lookup | `PATH`, `~/.local/bin`, `/usr/local/bin`, `~/bin` | adds `/opt/homebrew/bin` | `PATH` (incl. `.exe`/`.cmd`), `%USERPROFILE%\.local\bin`, `%APPDATA%\npm`, Scoop shims, WinGet links |
| Desktop notifications | `notify-send` (libnotify), if installed | `osascript` | PowerShell balloon tip |
| Press Enter to re-check PRs | yes | yes | yes |

Windows notes:

- Install Claude Code with its native installer (`irm https://claude.ai/install.ps1 | iex`) or npm, and Codex with npm. Orchestack runs npm `.cmd` shims through Node directly and sends prompts on stdin, so long multi-line prompts are not mangled by `cmd.exe` or the 32,767-character command-line limit.
- A Makefile `check` target is only auto-detected as the Definition of Done when `make` is installed. Without `make`, Orchestack falls back to `pytest`, `npm test`, `cargo test`, or `go test ./...`; set `check_cmd` in `.orchestack.toml` to choose explicitly.
- Known Windows gaps (tracked as expected failures in CI): code that matches file paths as POSIX strings does not yet handle `C:\...` paths. On Windows this affects Antigravity's automatic permission whitelisting and repo-scoped `agy` session lookup, Codex auto-whitelisting of directories outside the repository, and per-repository telemetry attribution. Approve such permissions manually if a session stops on a denial.

### Cloud-Container Mode (`--cloud-container`)

Use `--cloud-container` (or `ORCHESTACK_CLOUD_CONTAINER=1`, or `cloud_container = true` in `.orchestack.toml`) when Orchestack runs inside a short-lived cloud container, such as a Claude Code cloud session. Without the flag, Orchestack runs in normal (local) mode and behaves as before.

| | Local mode (default) | Cloud-container mode |
| :--- | :--- | :--- |
| GitHub access | `gh pr ...`, `gh repo view` | `gh api` REST only (`gh pr`/`gh repo view` need GraphQL, which such containers can block); `gh run` and `gh api` work in both |
| Per-PR state (handled comments, CI-heal and review circuit-breaker counters) | `logs/pr_reviews.json` | One collapsed "Orchestack state" comment on each PR, so it survives container restarts. GitLab repositories keep the local file |
| `orchestack run --once` | Runs one prompt cycle; waits while a PR is open | Makes one non-blocking pass: handles new review comments and CI failures on the open PR, then exits. Run it again on each PR event or on a schedule |
| Network check | Direct connections to public hosts | Reaches the configured `HTTPS_PROXY` |
| `orchestack doctor` auth check | `gh auth status` | `gh api user` |
| Agent session resume | Latest session in the agent CLI's history | Only sessions started by this Orchestack run (the container may hold the hosting agent's own sessions) |

In both modes, every reply Orchestack posts after handling review comments or a CI failure carries a hidden `<!-- orchestack:handled ... -->` marker listing what it handled, so a fresh checkout or container never answers the same comment twice.

```bash
uv run orchestack run --repo /path/to/target-repo --agent claude --cloud-container --once
```

### Unsandboxed Agents (`--unsandboxed`)

By default, agent sessions run sandboxed: when the agent CLI denies a tool, Orchestack adds an allow rule and resumes the session, which costs a turn per denied tool. On a host that is already isolated, such as a throwaway cloud container or VM, `--unsandboxed` (or `ORCHESTACK_UNSANDBOXED=1`, or `unsandboxed = true` in `.orchestack.toml`) skips that step:

| Agent | Sandboxed (default) | `--unsandboxed` |
| :--- | :--- | :--- |
| `claude` | Allow rules via `--allowedTools` and `.claude/settings.local.json` | `--dangerously-skip-permissions` |
| `codex` | `--full-auto`, or `--approve-for-me` on Codex CLIs without it | `--dangerously-bypass-approvals-and-sandbox` |
| `agy` | `--sandbox` | No `--sandbox`; adds `--dangerously-skip-permissions` or `--yolo` if `agy --help` lists one |

The agent can then run any command and change any file the Orchestack user can, so use it only where that is acceptable. Claude Code refuses `--dangerously-skip-permissions` for root unless the environment identifies itself as a sandbox; Orchestack warns at startup if every session would be refused.

```bash
uv run orchestack run --repo /path/to/target-repo --agent claude --cloud-container --unsandboxed --once
```

---

## Installation

Clone Orchestack and install its dependencies:

```bash
git clone <orchestack-repo-url>
cd orchestack
uv venv --python 3.12   # optional: uv sync creates .venv automatically if omitted
uv sync
```

*(Optional)* Activate `.venv` (`source .venv/bin/activate`) or install the `orchestack` CLI onto your `PATH` so you can invoke `orchestack` directly from any directory instead of prefixing commands with `uv run`:

```bash
uv tool install -e .
```

> **Tip:** All examples below use `uv run orchestack ...` from the Orchestack checkout. If you activated `.venv` or ran `uv tool install -e .`, you can shorten `uv run orchestack` to `orchestack`.

---

## Getting Started (First-Time Guide)

### Step 1: Create (or Clone) Your Target Repository

Orchestack requires your target repository to have an `origin` remote on **GitHub** or **GitLab** so it can open PRs/MRs, monitor CI pipelines, and respond to review comments.

If you are starting a brand-new project, create the remote repository and local checkout with `gh` or `glab`:

**GitHub (`gh`):**

```bash
# Create a new GitHub repository and clone it locally into ./my-project (sets `origin`)
gh repo create my-project --private --clone

# Or, to connect an existing local folder to a new GitHub repository:
mkdir -p /path/to/target-repo && cd /path/to/target-repo
git init -b main
gh repo create my-project --private --source=. --remote=origin
```

**GitLab (`glab`):**

```bash
# Create a new GitLab project (with an initial README) and clone it locally into ./my-project
glab repo create my-project --private --readme

# Or, to connect an existing local folder to a new GitLab project (sets `origin`):
mkdir -p /path/to/target-repo && cd /path/to/target-repo
git init -b main
glab repo create --private
```

### Step 2: Initialize or Prepare the Target Repository

You can point Orchestack at your target repository in **any of three starting states**:

- **Queue-ready**: Already contains numbered prompts in `prompts/queued/NNNN-slug.md` (e.g., `0001-initial-api.md`).
- **Brief-only**: Contains a `docs/BRIEF.md` describing what you want built. Orchestack automatically runs `Phase 0000` to draft `docs/PLAN.md` and generate queued prompts, interviewing you via PR/MR comments if anything needs clarification.
- **Empty repository**: Even a brand-new repository works—Orchestack initializes `main` if needed, opens a `Phase 0000` bootstrap PR/MR, and conducts a numbered-question interview in PR/MR comments to define your architecture and prompt queue.

To scaffold `.orchestack.toml`, `prompts/{queued,implemented}/`, `docs/learnings/`, and `.gitignore` entries in the target repository (and commit them onto `main` so feature branches inherit your config):

```bash
uv run orchestack init --repo /path/to/target-repo --agent agy --forge auto

git -C /path/to/target-repo add .orchestack.toml .gitignore prompts docs
git -C /path/to/target-repo commit -m "chore: initialize orchestack config"
git -C /path/to/target-repo push -u origin main
```

### Step 3: Run Pre-Flight Diagnostics (`doctor` & `status`)

Before launching the daemon, verify that your `.orchestack.toml`, `origin` remote, forge authentication (`gh`/`glab`), and agent CLI are ready:

```bash
# Validate configuration, git remote, forge auth, and agent CLI
uv run orchestack doctor --repo /path/to/target-repo

# Inspect detected bootstrap state, daemon lock, queued prompts, and open PRs/MRs
uv run orchestack status --repo /path/to/target-repo
```

### Step 4: Run the Autonomous Daemon

Start with a safe `--dry-run` or single-cycle `--once` pass, then run continuously:

```bash
# Preview what the daemon would do without invoking the coding agent
uv run orchestack run --repo /path/to/target-repo --dry-run

# Execute a single prompt / CI-heal / review cycle and exit
uv run orchestack run --repo /path/to/target-repo --once

# Run continuously (picks prompts, opens PRs/MRs, heals CI, and replies to reviews)
uv run orchestack run --repo /path/to/target-repo

# Override agent or forge on the fly
uv run orchestack run --repo /path/to/target-repo --agent claude --forge github
```

You can also launch the daemon via the convenience wrapper (which configures `PATH` and invokes `scripts/daemon_runner.py`):

```bash
./scripts/run_daemon.sh --repo /path/to/target-repo --agent agy
```

On Windows, use the PowerShell wrapper:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run_daemon.ps1 --repo C:\path\to\target-repo --agent claude
```

---

## Configuration & CLI Reference

Settings resolve in strict precedence order:
**CLI flags > `ORCHESTACK_*` environment variables > `.orchestack.toml` > auto-detected defaults**.

Running `orchestack init` generates a `.orchestack.toml` in your target repository root:

```toml
# Orchestack repository configuration
[repo]
base_branch = "main"
branch_prefix = "orchestack"
queued_dir = "prompts/queued"
implemented_dir = "prompts/implemented"
learnings_dir = "docs/learnings"
pr_description_path = "docs/PR_DESCRIPTION.md"
daemon_dir = ".daemon"

[dod]
check_cmd = "make check"
require_learnings = true
require_pr_description = true

[forge]
provider = "auto"

[agent]
backend = "agy"
session_timeout_minutes = 120
# model = "..."  # optional; omit to use the agent CLI's own default model
```

#### Readable tables and keys

Orchestack reads only these tables and keys (top-level scalars with the same names are read too):

| Table | Keys |
| :--- | :--- |
| `[repo]` | `base_branch`, `branch_prefix`, `queued_dir`, `implemented_dir`, `learnings_dir`, `pr_description_path`, `daemon_dir`, `companion_repos`, `auto_merge_base_branch` |
| `[dod]` | `check_cmd`, `require_learnings`, `require_pr_description` |
| `[forge]` | `provider`, `host`, `project`, `auto_whitelist_collaborators`, `trusted_authors` |
| `[agent]` | `backend`, `model`, `session_timeout_minutes`, `heal_effort`, `kv_cache_ttl_seconds`, `prompt_cache_ttl_seconds`, `max_conversation_steps`, `max_resume_context_tokens`, `max_conversation_context_tokens`, `cold_reprefill_context_tokens` |
| `[orchestack]` | `cloud_container`, `unsandboxed` |

Any other table or key is reported with the location it belongs in, for example `[project] base_branch is not read; move it to [repo] base_branch`. `run` and `status` log a warning for each one, and `doctor` fails. There are no aliases: `[project]`, `[paths]` and `[verify]` are not read.

The `[repo]` path keys are honoured everywhere (prompt queue, Definition of Done, Phase 0000, daemon state). They must be relative to the repository root: absolute paths and paths that leave the repository are rejected.

#### Base branch

The base branch resolves as `--base-branch` > `ORCHESTACK_BASE_BRANCH` > `[repo] base_branch` > auto-detection. Auto-detection reads `origin/HEAD` (the forge's default branch). When `origin/HEAD` names a branch other than `main` or `master` while `origin/main` or `origin/master` also exists, Orchestack refuses to guess. `run` stops before syncing anything (`--dry-run` only warns), `status` and `doctor` report it, and `init` will not write it. Name the base with `--base-branch` or `[repo] base_branch`. The `run` banner and `status` print the base branch, branch prefix, check command and session timeout, each with where it came from.

#### Which pull requests Orchestack manages

Orchestack manages only open PRs/MRs whose head branch is `<branch_prefix>/*`. Other open PRs are logged once and otherwise ignored: they do not block the queue and get no CI-heal or review handling. If one of Orchestack's PRs targets a base other than the resolved base branch, the run stops before syncing or branching and names the PR, its base and the resolved base.

#### Agent session timeout

Every agent turn (initial, resume, CI heal, review) on every backend is limited to `session_timeout_minutes`, default 120. Set it with `--session-timeout MINUTES` (on `run`, `status` and `doctor`), `ORCHESTACK_SESSION_TIMEOUT`, or `[agent] session_timeout_minutes`, in that order of precedence; `0` means no limit. A session that hits the limit keeps its branch and working tree. Its session id and partial telemetry are recorded, and the run exits non-zero. The next run, including a cloud-container `--once` pass, resumes that session; it starts a fresh one only if the resume fails.

#### CI conclusions

CI counts as green only when every check passed or was skipped and at least one passed. A cancelled check is never green. A job that never got a runner is re-run once, and if that is cancelled too, Orchestack posts one "CI blocked on runner capacity" comment. A job cancelled at the CI time limit starts a CI-heal session with the job's log. A run superseded by a newer run on the same commit is ignored. Any other cancellation is reported once. Orchestack never ticks the Definition of Done CI box or starts a heal for a cancellation.

### Subcommands

| Command | Description |
| :--- | :--- |
| `orchestack init` | Scaffold `.orchestack.toml`, prompt/learnings directories, and `.gitignore` entries. Refuses an ambiguous auto-detected base branch without `--base-branch`. |
| `orchestack doctor` | Check `.orchestack.toml` (fails on unread tables or keys), the base branch, `origin` remote, `gh`/`glab` auth, and agent CLI availability (`--agent`, default `[agent] backend`; also `--base-branch`, `--session-timeout`). |
| `orchestack status` | Show bootstrap state, each setting with its source, the session timeout, lock status, queued/implemented prompts, and open PRs/MRs (`--json` supported; also `--base-branch`, `--session-timeout`). |
| `orchestack run` | Launch the autonomous prompt queue, CI auto-healer, and PR/MR review daemon. |
| `orchestack telemetry` | Report steps, tool calls, tokens, and estimated USD cost across `agy`, `claude`, and `codex`. |
| `orchestack version` | Print the installed Orchestack version. |

### Common `orchestack run` Flags

- `--repo <path>` — Target repository root directory (defaults to current working directory).
- `--agent <agy|claude|codex>` — Coding agent backend (`ORCHESTACK_AGENT`).
- `--forge <auto|github|gitlab>` — Forge provider; `auto` detects from `origin` URL (`ORCHESTACK_FORGE`).
- `--check-cmd "<cmd>"` — Definition-of-Done check command; auto-detects `make check`, `pytest`, `npm test`, `cargo test`, or `go test ./...` (`ORCHESTACK_CHECK_CMD`).
- `--base-branch <name>` / `--branch-prefix <prefix>` — Base branch and feature branch prefix (`ORCHESTACK_BASE_BRANCH`, `ORCHESTACK_BRANCH_PREFIX`). Required when the auto-detected base is ambiguous; see [Base branch](#base-branch).
- `--session-timeout <minutes>` — Limit for each agent turn (`ORCHESTACK_SESSION_TIMEOUT`, `[agent] session_timeout_minutes`; default 120, `0` = no limit); see [Agent session timeout](#agent-session-timeout). Also accepted by `status` and `doctor`.
- `--model <name>` / `--effort <low|medium|high|none>` — Override the agent model or reasoning effort. Without `--model` (or `[agent] model` in `.orchestack.toml`), each agent CLI (`agy`, `claude`, `codex`) uses its own default model.
- `--interval <seconds>` — Polling interval between PR/MR CI and review checks.
- `--once` — Run a single cycle and exit.
- `--dry-run` — Simulate the daemon loop without invoking the coding agent.
- `--resume` / `--fresh` — Resume an existing session on the active branch or force a clean start.
- `--auto-whitelist` / `--no-auto-whitelist` — Enable or disable automatic collaborator whitelisting for PR/MR review feedback.
- `--cloud-container` / `--no-cloud-container` — Cloud-container mode (`ORCHESTACK_CLOUD_CONTAINER`); see [Cloud-Container Mode](#cloud-container-mode---cloud-container). Also accepted by `status` and `doctor`.
- `--unsandboxed` / `--no-unsandboxed` — Run the agent CLI without its sandbox and approval prompts (`ORCHESTACK_UNSANDBOXED`); see [Unsandboxed Agents](#unsandboxed-agents---unsandboxed). `status` shows the configured setting.

---

## Telemetry & Local Development

```bash
# View unified session telemetry (Markdown or --json)
uv run orchestack telemetry --repo /path/to/target-repo

# Refresh docs/IMPLEMENTATION_STATS.md with per-phase timing and token cost
uv run orchestack telemetry --repo /path/to/target-repo --update-stats

# Format and run Orchestack's full verification suite (ruff, strict mypy, pytest, doc checks)
make fmt && make check
```

---

## Documentation & Architecture

- [`docs/PROTOCOL.md`](docs/PROTOCOL.md) — Session protocol and **Non-Negotiable Regression Invariants**.
- [`docs/PLAN.md`](docs/PLAN.md) — Architecture source of truth, decision register (`D1`–`D13`), and phased delivery roadmap (`0001`–`0008`).
- [`docs/IMPLEMENTATION_STATS.md`](docs/IMPLEMENTATION_STATS.md) — Per-phase implementation time and total token cost across coding agent sessions and review turns.
- [`docs/KICKOFF.md`](docs/KICKOFF.md) — Kickoff prompts for interactive sessions or autonomous daemon execution.
- [`docs/learnings/`](docs/learnings/) — Durable session hand-offs and historical bugfix context.
