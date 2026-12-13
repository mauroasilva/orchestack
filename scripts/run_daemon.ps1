# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors
#
# Windows (PowerShell 5.1+ / pwsh 7+) counterpart of scripts/run_daemon.sh.
# Usage: powershell -ExecutionPolicy Bypass -File scripts\run_daemon.ps1 [OPTIONS]

$ErrorActionPreference = 'Stop'

# Common per-user install locations for agent and forge CLIs (Claude's native installer,
# npm global shims, Scoop and WinGet links).
$extraPath = @(
    (Join-Path $HOME '.local\bin'),
    (Join-Path $HOME 'scoop\shims')
)
if ($env:APPDATA) { $extraPath += (Join-Path $env:APPDATA 'npm') }
if ($env:LOCALAPPDATA) { $extraPath += (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links') }
$env:PATH = (($extraPath | Where-Object { Test-Path $_ }) + @($env:PATH)) -join [IO.Path]::PathSeparator
if (-not $env:UV_NO_SYNC) { $env:UV_NO_SYNC = '1' }
# Make Python read and write UTF-8 regardless of the console code page.
if (-not $env:PYTHONUTF8) { $env:PYTHONUTF8 = '1' }

# Move to the Orchestack checkout root (the parent of this script's directory).
$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot

function Show-Help {
    @'
Usage: scripts\run_daemon.ps1 [OPTIONS]

Wrapper script for the Orchestack autonomous daemon runner.

Common Options:
  --repo PATH             Target repository root path (default: current working directory)
  --forge FORGE           Forge provider override: auto, github, gitlab (default: auto)
  --agent AGENT           Agent backend override: agy, claude, codex
  --model MODEL           Model override (default: the agent CLI's own default model)
  --once                  Run a single prompt cycle and exit
  --auto-whitelist        Automatically trust repository collaborators/members for PR review feedback
  --no-auto-whitelist     Disable automatic collaborator whitelisting
  --interval SECONDS      Initial seconds between polling for merged PRs (alias for --poll-interval)
  --poll-interval SECONDS Initial seconds between polling for merged PRs (default: 30)
  -h, --help              Show this help message and full daemon_runner.py options
'@
}

$forward = New-Object System.Collections.Generic.List[string]
for ($i = 0; $i -lt $args.Count; $i++) {
    $arg = [string]$args[$i]
    switch -Regex ($arg) {
        '^(--repo|--forge|--agent|--model)$' {
            if ($i + 1 -ge $args.Count) {
                [Console]::Error.WriteLine("Error: $arg requires an argument")
                exit 2
            }
            $forward.Add($arg); $forward.Add([string]$args[$i + 1]); $i++
            break
        }
        '^--interval$' {
            if ($i + 1 -ge $args.Count) {
                [Console]::Error.WriteLine('Error: --interval requires a seconds argument')
                exit 2
            }
            $forward.Add('--poll-interval'); $forward.Add([string]$args[$i + 1]); $i++
            break
        }
        '^--interval=' {
            $forward.Add('--poll-interval'); $forward.Add($arg.Substring('--interval='.Length))
            break
        }
        '^(-h|--help)$' {
            Show-Help
            Write-Output ''
            $forward.Add('--help')
            break
        }
        default { $forward.Add($arg) }
    }
}

Write-Output '=================================================='
Write-Output ' Starting Orchestack Autonomous Daemon            '
Write-Output ' Model: agent CLI default unless --model is given '
Write-Output '=================================================='

$daemon = Join-Path 'scripts' 'daemon_runner.py'
if (Get-Command uv -ErrorAction SilentlyContinue) {
    & uv run python $daemon @forward
} elseif (Get-Command py -ErrorAction SilentlyContinue) {
    & py -3 $daemon @forward
} else {
    & python $daemon @forward
}
exit $LASTEXITCODE
