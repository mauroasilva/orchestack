# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Linux / macOS / Windows behaviour of `orchestack.platform_compat` and its callers.

Windows and macOS paths are exercised on any host by patching `current_platform()`.
"""

from __future__ import annotations

import base64
import importlib
import io
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from orchestack import platform_compat as pc
from orchestack.agents.claude_code import ClaudeCodeAgent
from orchestack.agents.codex import CodexAgent

# Verbatim output of npm's `cmd-shim` for `node_modules/@anthropic-ai/claude-code/cli.js`.
NPM_CMD_SHIM = (
    "@ECHO off\r\n"
    "GOTO start\r\n"
    ":find_dp0\r\n"
    "SET dp0=%~dp0\r\n"
    "EXIT /b\r\n"
    ":start\r\n"
    "SETLOCAL\r\n"
    "CALL :find_dp0\r\n"
    "\r\n"
    'IF EXIST "%dp0%\\node.exe" (\r\n'
    '  SET "_prog=%dp0%\\node.exe"\r\n'
    ") ELSE (\r\n"
    '  SET "_prog=node"\r\n'
    ")\r\n"
    "\r\n"
    "endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & set PATHEXT=%PATHEXT:;.JS;=;% & "
    '"%_prog%"  "%dp0%\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*\r\n'
)


def _as(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    monkeypatch.setattr(pc, "current_platform", lambda: platform)


def _make_exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    path.chmod(0o755)
    return path


# --- platform detection -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform", "windows", "macos"),
    [("win32", True, False), ("darwin", False, True), ("linux", False, False)],
)
def test_platform_predicates(
    monkeypatch: pytest.MonkeyPatch, platform: str, windows: bool, macos: bool
) -> None:
    _as(monkeypatch, platform)
    assert pc.is_windows() is windows
    assert pc.is_macos() is macos
    assert pc.prompt_via_stdin() is windows


def test_user_bin_dirs_per_platform(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "Program Files"))

    _as(monkeypatch, "win32")
    win = pc.user_bin_dirs()
    assert tmp_path / "Roaming" / "npm" in win
    assert tmp_path / "Local" / "Microsoft" / "WinGet" / "Links" in win
    assert tmp_path / "Program Files" / "GitHub CLI" in win
    assert Path.home() / ".local" / "bin" in win

    _as(monkeypatch, "darwin")
    assert Path("/opt/homebrew/bin") in pc.user_bin_dirs()

    _as(monkeypatch, "linux")
    linux = pc.user_bin_dirs()
    assert Path("/opt/homebrew/bin") not in linux
    assert Path("/usr/local/bin") in linux


# --- executable lookup --------------------------------------------------------------------


def test_find_executable_matches_pathext_on_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _as(monkeypatch, "win32")
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    monkeypatch.setattr("shutil.which", lambda _name: None)
    shim = _make_exe(tmp_path / "npm" / "claude.cmd")
    assert pc.find_executable("claude", [tmp_path / "missing", tmp_path / "npm"]) == str(shim)


def test_find_executable_posix_ignores_pathext(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _as(monkeypatch, "linux")
    monkeypatch.setattr("shutil.which", lambda _name: None)
    _make_exe(tmp_path / "bin" / "claude.cmd")
    assert pc.find_executable("claude", [tmp_path / "bin"]) is None
    exe = _make_exe(tmp_path / "bin" / "claude")
    assert pc.find_executable("claude", [tmp_path / "bin"]) == str(exe)


def test_find_executable_prefers_path_and_accepts_file_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: f"/on/path/{name}")
    assert pc.find_executable("gh", [tmp_path]) == "/on/path/gh"
    monkeypatch.setattr("shutil.which", lambda _name: None)
    direct = _make_exe(tmp_path / "tools" / "agy")
    assert pc.find_executable("agy", [direct]) == str(direct)


@pytest.mark.parametrize(
    ("path", "stem"),
    [
        ("/usr/local/bin/claude", "claude"),
        ("C:\\Users\\me\\AppData\\Roaming\\npm\\claude.CMD", "claude"),
        ("C:/tools/codex.exe", "codex"),
        ("gh.exe", "gh"),
        ("glab", "glab"),
    ],
)
def test_executable_stem(path: str, stem: str) -> None:
    assert pc.executable_stem(path) == stem


def test_resolve_for_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda name: f"C:\\npm\\{name}.cmd")
    _as(monkeypatch, "linux")
    assert pc.resolve_for_spawn("claude") == "claude"
    _as(monkeypatch, "win32")
    assert pc.resolve_for_spawn("claude") == "C:\\npm\\claude.cmd"
    assert pc.resolve_for_spawn("C:\\tools\\claude.exe") == "C:\\tools\\claude.exe"


# --- Windows launchers --------------------------------------------------------------------


def test_npm_shim_target_runs_node_directly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shim = tmp_path / "claude.cmd"
    shim.write_text(NPM_CMD_SHIM, encoding="utf-8")
    script = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
    script.parent.mkdir(parents=True)
    script.write_text("// cli\n", encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/node" if name == "node" else None)

    assert pc.npm_shim_target(shim) == ["/usr/bin/node", str(script)]

    bundled = tmp_path / "node.exe"
    bundled.write_text("", encoding="utf-8")
    assert pc.npm_shim_target(shim) == [str(bundled), str(script)]


def test_npm_shim_target_rejects_other_batch_files(tmp_path: Path) -> None:
    other = tmp_path / "tool.cmd"
    other.write_text("@echo off\r\nC:\\tools\\tool.exe %*\r\n", encoding="utf-8")
    assert pc.npm_shim_target(other) is None
    missing_script = tmp_path / "claude.cmd"
    missing_script.write_text(NPM_CMD_SHIM, encoding="utf-8")
    assert pc.npm_shim_target(missing_script) is None


def test_spawn_argv_is_identity_on_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "linux")
    cmd = ["claude", "-p", "line one\nline two & more"]
    assert pc.spawn_argv(cmd) is cmd


def test_spawn_argv_windows_npm_shim_goes_through_node(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _as(monkeypatch, "win32")
    shim = tmp_path / "claude.cmd"
    shim.write_text(NPM_CMD_SHIM, encoding="utf-8")
    script = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
    script.parent.mkdir(parents=True)
    script.write_text("// cli\n", encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: "node.exe" if name == "node" else None)

    argv = pc.spawn_argv([str(shim), "-p", "--allowedTools", "Bash(make && rm)"])
    assert argv == ["node.exe", str(script), "-p", "--allowedTools", "Bash(make && rm)"]


def test_spawn_argv_windows_other_batch_rejects_cmd_metacharacters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _as(monkeypatch, "win32")
    launcher = tmp_path / "claude.bat"
    launcher.write_text("@echo off\r\nC:\\tools\\claude.exe %*\r\n", encoding="utf-8")

    assert pc.spawn_argv([str(launcher), "-p", "--model", "opus"]) == [
        str(launcher),
        "-p",
        "--model",
        "opus",
    ]
    for unsafe in ("a & b", "50%", "x|y", "line\nbreak", 'say "hi"'):
        with pytest.raises(pc.UnsafeBatchArgumentError):
            pc.spawn_argv([str(launcher), "-p", unsafe])


def test_spawn_argv_windows_native_exe_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "win32")
    monkeypatch.setattr("shutil.which", lambda name: f"C:\\bin\\{name}.exe")
    cmd = ["codex", "exec", "a & b"]
    assert pc.spawn_argv(cmd) == cmd


def test_spawn_argv_windows_resolves_bare_batch_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "win32")
    monkeypatch.setattr("shutil.which", lambda name: f"C:\\nodejs\\{name}.cmd")
    # Not an npm cmd-shim (the file does not exist here), so the full path is used.
    assert pc.spawn_argv(["npm", "test"]) == ["C:\\nodejs\\npm.cmd", "test"]


def test_split_check_command(monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "linux")
    assert pc.split_check_command("uv run pytest -k 'not slow'") == [
        "uv",
        "run",
        "pytest",
        "-k",
        "not slow",
    ]

    _as(monkeypatch, "win32")
    monkeypatch.setattr("shutil.which", lambda name: f"C:\\bin\\{name}.exe")
    assert pc.split_check_command('python scripts\\check.py --name "two words"') == [
        "python",
        "scripts\\check.py",
        "--name",
        "two words",
    ]
    monkeypatch.setattr("shutil.which", lambda name: f"C:\\nodejs\\{name}.cmd")
    assert pc.split_check_command("npm test") == ["C:\\nodejs\\npm.cmd", "test"]


# --- console input and output -------------------------------------------------------------


class _FakeConsole:
    def __init__(self, keys: str) -> None:
        self._keys = list(keys)

    def kbhit(self) -> bool:
        return bool(self._keys)

    def getwch(self) -> str:
        return self._keys.pop(0)


def test_poll_console_for_enter() -> None:
    assert pc.poll_console_for_enter(1.0, _FakeConsole("ab\r")) is True
    assert pc.poll_console_for_enter(0.05, _FakeConsole("abc")) is False
    assert pc.poll_console_for_enter(0.05, _FakeConsole("")) is False


def test_read_enter_key_only_polls_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "linux")
    assert pc.read_enter_key(0.01) is None
    _as(monkeypatch, "win32")
    monkeypatch.setattr(pc, "_windows_console", lambda: _FakeConsole("\r"))
    assert pc.read_enter_key(0.5) is True


class _Stream:
    def __init__(self, encoding: str) -> None:
        self.encoding = encoding
        self.calls: list[dict[str, str]] = []

    def reconfigure(self, **kwargs: str) -> None:
        self.calls.append(kwargs)


def test_ensure_utf8_stdio(monkeypatch: pytest.MonkeyPatch) -> None:
    cp1252, utf8 = _Stream("cp1252"), _Stream("UTF-8")
    monkeypatch.setattr(sys, "stdout", cp1252)
    monkeypatch.setattr(sys, "stderr", utf8)
    pc.ensure_utf8_stdio()
    assert cp1252.calls == [{"encoding": "utf-8", "errors": "replace"}]
    assert utf8.calls == []

    monkeypatch.setattr(sys, "stdout", io.BytesIO())  # no `reconfigure`, no error
    pc.ensure_utf8_stdio()


# --- notifications ------------------------------------------------------------------------


def test_notification_command_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "darwin")
    built = pc.notification_command('CI "Green"', "Ready", subtitle="PR #42", sound="Hero")
    assert built is not None
    cmd, env = built
    assert env == {}
    assert cmd[:2] == ["osascript", "-e"]
    assert 'with title "CI \\"Green\\""' in cmd[2]
    assert 'subtitle "PR #42"' in cmd[2]
    assert 'sound name "Hero"' in cmd[2]


def test_notification_command_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "linux")
    monkeypatch.setattr("shutil.which", lambda _name: None)
    assert pc.notification_command("t", "m") is None
    monkeypatch.setattr(
        "shutil.which", lambda name: "/usr/bin/notify-send" if name == "notify-send" else None
    )
    assert pc.notification_command("CI Green", "Ready", subtitle="PR #42") == (
        ["/usr/bin/notify-send", "--app-name=Orchestack", "CI Green", "PR #42\nReady"],
        {},
    )


def test_notification_command_windows_keeps_text_out_of_powershell_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _as(monkeypatch, "win32")
    monkeypatch.setattr(
        "shutil.which", lambda name: "C:\\ps\\powershell.exe" if name == "powershell" else None
    )
    title, message = "CI $(Remove-Item x)", "Ready'; exit"
    built = pc.notification_command(title, message, subtitle="PR #42")
    assert built is not None
    cmd, env = built
    assert cmd[0] == "C:\\ps\\powershell.exe"
    assert cmd[-2] == "-EncodedCommand"
    script = base64.b64decode(cmd[-1]).decode("utf-16-le")
    assert script == pc._WINDOWS_TOAST_SCRIPT
    assert "$env:ORCHESTACK_NOTIFY_TITLE" in script
    assert all(title not in arg and message not in arg for arg in cmd)
    assert env == {"ORCHESTACK_NOTIFY_TITLE": title, "ORCHESTACK_NOTIFY_BODY": f"PR #42: {message}"}


def test_send_desktop_notification(monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "linux")
    monkeypatch.setattr("shutil.which", lambda _name: None)
    assert pc.send_desktop_notification("t", "m") is False

    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    done: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(args=[], returncode=0)
    with patch("subprocess.run", return_value=done) as mock_run:
        assert pc.send_desktop_notification("t", "m") is True
    assert mock_run.call_args.args[0][0] == "/usr/bin/notify-send"
    assert mock_run.call_args.kwargs["env"] is None

    _as(monkeypatch, "win32")
    with patch("subprocess.run", return_value=done) as mock_run:
        assert pc.send_desktop_notification("Title", "Body") is True
    env = mock_run.call_args.kwargs["env"]
    assert env["ORCHESTACK_NOTIFY_TITLE"] == "Title"
    assert env["ORCHESTACK_NOTIFY_BODY"] == "Body"
    assert os.environ.get("ORCHESTACK_NOTIFY_TITLE") is None

    with patch("subprocess.run", side_effect=OSError("boom")):
        assert pc.send_desktop_notification("t", "m") is False


# --- agent backends on Windows ------------------------------------------------------------


def _capture_run(calls: list[dict[str, Any]], stdout: str = "") -> Any:
    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"cmd": cmd, **kwargs})
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr="")

    return fake_run


PROMPT = "Implement 0001.\nLine two & 50% done | ok"


def test_claude_turn_sends_prompt_on_stdin_on_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _as(monkeypatch, "win32")
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr("subprocess.run", _capture_run(calls))
    agent = ClaudeCodeAgent(claude_bin="C:\\tools\\claude.exe", projects_dir=tmp_path)
    agent.run_turn(PROMPT, repo_root=tmp_path, session_id="s-1")

    cmd = calls[0]["cmd"]
    assert cmd[:2] == ["C:\\tools\\claude.exe", "-p"]
    assert PROMPT not in cmd
    assert cmd[cmd.index("--resume") + 1] == "s-1"
    assert calls[0]["input"] == PROMPT


def test_claude_turn_keeps_prompt_in_argv_on_posix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _as(monkeypatch, "linux")
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr("subprocess.run", _capture_run(calls))
    agent = ClaudeCodeAgent(claude_bin="/usr/local/bin/claude", projects_dir=tmp_path)
    agent.run_turn(PROMPT, repo_root=tmp_path)

    assert calls[0]["cmd"][:3] == ["/usr/local/bin/claude", "-p", PROMPT]
    assert "input" not in calls[0]


@pytest.mark.parametrize("session_id", [None, "th-1"])
def test_codex_turn_reads_prompt_from_stdin_on_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session_id: str | None
) -> None:
    _as(monkeypatch, "win32")
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr("subprocess.run", _capture_run(calls))
    agent = CodexAgent(codex_bin="C:\\tools\\codex.exe", repo_root=tmp_path)
    agent.run_turn(PROMPT, repo_root=tmp_path, session_id=session_id)

    # The first call may be the `codex exec [resume] --help` flag probe (D18).
    turn_calls = [c for c in calls if "--help" not in c["cmd"]]
    assert len(turn_calls) == 1
    cmd = turn_calls[0]["cmd"]
    expected_head = (
        ["C:\\tools\\codex.exe", "exec", "resume", "th-1", "-"]
        if session_id
        else ["C:\\tools\\codex.exe", "exec", "-"]
    )
    assert cmd[: len(expected_head)] == expected_head
    assert PROMPT not in cmd
    assert turn_calls[0]["input"] == PROMPT


# --- daemon integration -------------------------------------------------------------------


@pytest.fixture
def daemon_runner() -> Any:
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    return importlib.import_module("daemon_runner")


def test_interruptible_sleep_falls_back_to_console_polling_on_windows(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_select(*_a: Any) -> Any:
        raise OSError("select() only accepts sockets on Windows")

    _as(monkeypatch, "win32")
    monkeypatch.setattr(daemon_runner, "_is_stdin_interactive", lambda: True)
    monkeypatch.setattr(daemon_runner.select, "select", no_select)
    monkeypatch.setattr(daemon_runner, "read_enter_key", lambda timeout: True)
    assert daemon_runner._interruptible_sleep(5) is True

    def no_console(_timeout: float) -> bool:
        raise OSError("no console")

    monkeypatch.setattr(daemon_runner, "read_enter_key", no_console)
    assert daemon_runner._interruptible_sleep(0.2) is False


def test_daemon_send_notification_never_raises(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "linux")
    monkeypatch.setattr("shutil.which", lambda _name: None)
    assert daemon_runner.send_notification("t", "m") is False

    def boom(*_a: Any, **_kw: Any) -> bool:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(daemon_runner, "send_desktop_notification", boom)
    assert daemon_runner.send_notification("t", "m") is False


def test_install_hints_follow_the_platform(
    daemon_runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "darwin")
    assert daemon_runner._install_hint("gh") == "brew install gh"
    _as(monkeypatch, "win32")
    assert "winget" in daemon_runner._install_hint("gh")
    _as(monkeypatch, "linux")
    assert "cli.github.com" in daemon_runner._install_hint("gh")
    assert daemon_runner._install_hint("claude") == "npm install -g @anthropic-ai/claude-code"


def test_text_files_are_written_with_lf(tmp_path: Path) -> None:
    from orchestack.bootstrap import scaffold_phase_0000_prompt

    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "BRIEF.md").write_text("# Brief\n", encoding="utf-8")
    prompt = scaffold_phase_0000_prompt(tmp_path)
    assert b"\r\n" not in prompt.read_bytes()
