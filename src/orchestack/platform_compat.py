# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The Orchestack Authors

"""Operating-system differences (Linux, macOS, Windows) behind one small interface.

Everything here reads the platform through `current_platform()`, so tests can simulate
another operating system by monkeypatching that one function.
"""

from __future__ import annotations

import base64
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Protocol, cast

_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD"
_BATCH_SUFFIXES = {".cmd", ".bat"}
# Characters that cmd.exe interprets when it re-parses a batch file's arguments.
_BATCH_UNSAFE_CHARS = set('&|<>^%!"\r\n')
# npm's cmd-shim launches `"%_prog%"  "%dp0%\<package path>.js" %*`.
_NPM_SHIM_TARGET_RE = re.compile(r'"%~?dp0%?\\?([^"%]+?\.(?:js|cjs|mjs))"', re.IGNORECASE)


class UnsafeBatchArgumentError(ValueError):
    """An argument cannot be passed safely through a Windows `.cmd`/`.bat` launcher."""


def current_platform() -> str:
    """Return `sys.platform` (`linux`, `darwin`, `win32`, ...)."""
    return sys.platform


def is_windows() -> bool:
    return current_platform() == "win32"


def is_macos() -> bool:
    return current_platform() == "darwin"


def ensure_utf8_stdio() -> None:
    """Make `print()` and logging survive non-ASCII output (emoji, accents) on every console.

    Windows writes redirected stdout/stderr in the ANSI code page by default, where the
    daemon's emoji status lines raise `UnicodeEncodeError`. Streams that are already UTF-8,
    or that cannot be reconfigured (for example pytest's capture), are left alone.
    """
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        reconfigure = getattr(stream, "reconfigure", None)
        if encoding == "utf8" or reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            continue


def user_bin_dirs() -> list[Path]:
    """Extra directories where agent and forge CLIs are commonly installed off `PATH`."""
    home = Path.home()
    if is_windows():
        dirs = [home / ".local" / "bin", home / "scoop" / "shims"]
        env_dirs = (
            ("APPDATA", ("npm",)),
            ("LOCALAPPDATA", ("Microsoft", "WinGet", "Links")),
            ("ProgramFiles", ("GitHub CLI",)),
        )
        for var, parts in env_dirs:
            base = os.environ.get(var)
            if base:
                dirs.append(Path(base).joinpath(*parts))
        return dirs
    dirs = [home / ".local" / "bin", Path("/usr/local/bin"), home / "bin"]
    if is_macos():
        dirs.insert(1, Path("/opt/homebrew/bin"))
    return dirs


def _windows_suffixes() -> list[str]:
    raw = os.environ.get("PATHEXT") or _DEFAULT_PATHEXT
    return [ext.lower() for ext in raw.split(";") if ext]


def _candidates_in(directory: Path, name: str) -> Iterator[Path]:
    yield directory / name
    if is_windows() and not Path(name).suffix:
        for ext in _windows_suffixes():
            yield directory / f"{name}{ext}"


def find_executable(name: str, extra_paths: Iterable[Path] | None = None) -> str | None:
    """Find `name` on `PATH`, then in `extra_paths` (directories or direct file paths).

    On Windows, extensionless names also match `PATHEXT` files (`claude.cmd`, `gh.exe`).
    """
    found = shutil.which(name)
    if found:
        return found
    for entry in extra_paths or ():
        candidates = _candidates_in(entry, name) if entry.is_dir() else iter((entry,))
        for candidate in candidates:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def executable_stem(path: str) -> str:
    """Return the lowercase program name without directory or Windows extension.

    `/usr/bin/claude` and `C:\\npm\\claude.CMD` both give `claude`.
    """
    name = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".com", ".ps1"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def resolve_for_spawn(executable: str) -> str:
    """Return the path to launch for `executable`.

    On Windows, `CreateProcess` only searches `PATH` for `.exe` files, so an npm `.cmd` shim
    such as `claude.cmd` must be resolved to its full path first. Elsewhere the name is
    returned unchanged.
    """
    if not is_windows() or any(sep in executable for sep in ("\\", "/", ":")):
        return executable
    return shutil.which(executable) or executable


def is_batch_shim(executable: str) -> bool:
    """True for a Windows `.cmd`/`.bat` launcher.

    `cmd.exe` re-parses such a launcher's arguments: it truncates them at the first newline
    and expands `%VAR%`, `&` and `|`. Prompts must therefore go through stdin instead.
    """
    return is_windows() and Path(executable).suffix.lower() in _BATCH_SUFFIXES


def https_proxy_endpoint() -> tuple[str, int] | None:
    """Return `(host, port)` of the configured HTTPS proxy, or None when there is none.

    Reads `HTTPS_PROXY` / `https_proxy`, then `ALL_PROXY` / `all_proxy`. Cloud containers
    often allow outbound traffic only through such a proxy, so connectivity is checked by
    reaching the proxy rather than public hosts.
    """
    from urllib.parse import urlsplit

    for var in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        raw = (os.environ.get(var) or "").strip()
        if not raw:
            continue
        parts = urlsplit(raw if "://" in raw else f"http://{raw}")
        if not parts.hostname:
            continue
        try:
            port = parts.port
        except ValueError:
            continue
        default_port = 443 if parts.scheme == "https" else 80
        return parts.hostname, port or default_port
    return None


def prompt_via_stdin() -> bool:
    """True when agent prompts should be piped through stdin instead of argv.

    Windows caps a whole command line at 32,767 characters and batch launchers mangle
    multi-line arguments, so prompts go through stdin there. POSIX keeps argv.
    """
    return is_windows()


def npm_shim_target(shim: Path) -> list[str] | None:
    """Return `[node, script.js]` for an npm-generated `.cmd` shim, or None.

    Running Node directly skips `cmd.exe`, whose argument re-parsing is unsafe.
    """
    try:
        text = shim.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = _NPM_SHIM_TARGET_RE.search(text)
    if not match:
        return None
    script = shim.parent.joinpath(*re.split(r"[\\/]", match.group(1)))
    if not script.is_file():
        return None
    bundled_node = shim.parent / "node.exe"
    node = str(bundled_node) if bundled_node.is_file() else shutil.which("node")
    if not node:
        return None
    return [node, str(script)]


def spawn_argv(cmd: list[str]) -> list[str]:
    """Return the argv to launch `cmd` safely on this platform.

    POSIX and native Windows executables: unchanged. Windows `.cmd`/`.bat` launchers (which
    CreateProcess cannot find from a bare name): npm shims run through Node directly; any
    other launcher gets its full path, and arguments that `cmd.exe` would interpret are
    refused (raises `UnsafeBatchArgumentError`).
    """
    if not is_windows() or not cmd:
        return cmd
    launcher = resolve_for_spawn(cmd[0])
    if Path(launcher).suffix.lower() not in _BATCH_SUFFIXES:
        # CreateProcess finds `.exe`/`.com` files on PATH by itself; keep argv as given.
        return cmd
    via_node = npm_shim_target(Path(launcher))
    if via_node is not None:
        return [*via_node, *cmd[1:]]
    unsafe = [arg for arg in cmd[1:] if _BATCH_UNSAFE_CHARS.intersection(arg)]
    if unsafe:
        raise UnsafeBatchArgumentError(
            f"{launcher} is a batch launcher, and cmd.exe would misread argument "
            f"{unsafe[0][:60]!r}. Install the native executable (for example claude.exe from "
            "https://claude.ai/install.ps1) or an npm-installed CLI, then retry."
        )
    return [launcher, *cmd[1:]]


def split_check_command(command: str) -> list[str]:
    """Split a Definition-of-Done command string into argv for this platform.

    POSIX uses shell-style splitting. Windows keeps backslashes (paths like `scripts\\x.py`),
    drops the quotes around quoted arguments, and resolves launchers via `spawn_argv()` so
    commands such as `npm test` find `npm.cmd`.
    """
    if not is_windows():
        return shlex.split(command)
    parts = []
    for token in shlex.split(command, posix=False):
        if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
            token = token[1:-1]
        parts.append(token)
    return spawn_argv(parts)


class ConsoleKeys(Protocol):
    """The two `msvcrt` functions used for non-blocking console input."""

    def kbhit(self) -> bool: ...

    def getwch(self) -> str: ...


def _windows_console() -> ConsoleKeys:
    if sys.platform == "win32":
        import msvcrt

        return cast("ConsoleKeys", msvcrt)
    raise OSError("console key polling is only available on Windows")


def poll_console_for_enter(timeout: float, console: ConsoleKeys) -> bool:
    """Return True as soon as Enter is pressed on `console`, or False after `timeout`."""
    deadline = time.monotonic() + timeout
    while True:
        while console.kbhit():
            if console.getwch() in ("\r", "\n"):
                return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.05, remaining))


def read_enter_key(timeout: float) -> bool | None:
    """Wait up to `timeout` seconds for Enter on an interactive Windows console.

    Returns True if Enter was pressed, False if not, and None when this platform does not
    use console polling (callers then fall back to `select()` on stdin).
    """
    if not is_windows():
        return None
    return poll_console_for_enter(timeout, _windows_console())


_WINDOWS_TOAST_SCRIPT = "\n".join(
    [
        "$ErrorActionPreference = 'Stop'",
        "$null = [Windows.UI.Notifications.ToastNotificationManager, "
        "Windows.UI.Notifications, ContentType = WindowsRuntime]",
        "$kind = [Windows.UI.Notifications.ToastTemplateType]::ToastText02",
        "$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent($kind)",
        "$text = $xml.GetElementsByTagName('text')",
        "$null = $text.Item(0).AppendChild($xml.CreateTextNode($env:ORCHESTACK_NOTIFY_TITLE))",
        "$null = $text.Item(1).AppendChild($xml.CreateTextNode($env:ORCHESTACK_NOTIFY_BODY))",
        "$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\"
        "powershell.exe'",
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)",
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)"
        ".Show($toast)",
    ]
)


def notification_command(
    title: str,
    message: str,
    *,
    subtitle: str | None = None,
    sound: str | None = None,
) -> tuple[list[str], dict[str, str]] | None:
    """Build `(argv, extra_env)` for a desktop notification, or None if unsupported.

    macOS uses `osascript`, Linux uses `notify-send` (libnotify) and Windows shows a toast
    through Windows PowerShell. On Windows the title and body travel in environment
    variables and the fixed script is passed as `-EncodedCommand`, so no notification text
    is ever parsed as PowerShell code.
    """
    if is_macos():

        def _esc(value: str) -> str:
            return value.replace("\\", "\\\\").replace('"', '\\"')

        script = f'display notification "{_esc(message)}" with title "{_esc(title)}"'
        if subtitle:
            script += f' subtitle "{_esc(subtitle)}"'
        if sound:
            script += f' sound name "{_esc(sound)}"'
        return ["osascript", "-e", script], {}
    if is_windows():
        # Windows PowerShell 5.1 (not pwsh 7) is the one that can load WinRT toast types.
        powershell = shutil.which("powershell")
        if not powershell:
            return None
        encoded = base64.b64encode(_WINDOWS_TOAST_SCRIPT.encode("utf-16-le")).decode("ascii")
        argv = [powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
        body = f"{subtitle}: {message}" if subtitle else message
        return argv, {"ORCHESTACK_NOTIFY_TITLE": title, "ORCHESTACK_NOTIFY_BODY": body}
    notify_send = shutil.which("notify-send")
    if not notify_send:
        return None
    body = f"{subtitle}\n{message}" if subtitle else message
    return [notify_send, "--app-name=Orchestack", title, body], {}


def send_desktop_notification(
    title: str,
    message: str,
    *,
    subtitle: str | None = None,
    sound: str | None = None,
) -> bool:
    """Best-effort desktop notification; returns False when unsupported or when it fails."""
    built = notification_command(title, message, subtitle=subtitle, sound=sound)
    if built is None:
        return False
    cmd, extra_env = built
    env = {**os.environ, **extra_env} if extra_env else None
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            timeout=15,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if is_windows() else 0,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
