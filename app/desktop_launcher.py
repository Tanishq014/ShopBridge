from __future__ import annotations

import argparse
from contextlib import suppress
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

from app.config import DATA_DIR, PROJECT_ROOT
from app.services.instance_lock import InterProcessLock

DEFAULT_PORT = 8001
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
SW_SHOWMAXIMIZED = 3
SW_RESTORE = 9
SW_MINIMIZE = 6
SW_SHOWMINNOACTIVE = 7
STARTF_USESHOWWINDOW = 0x00000001
MAX_SERVER_LOG_BYTES = 2 * 1024 * 1024


def _logs_dir() -> Path:
    path = PROJECT_ROOT / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _rotate_log_if_needed(log_path: Path, max_bytes: int = MAX_SERVER_LOG_BYTES) -> None:
    try:
        if log_path.exists() and log_path.stat().st_size >= max_bytes:
            backup = log_path.with_suffix(log_path.suffix + ".1")
            if backup.exists():
                backup.unlink()
            log_path.replace(backup)
    except OSError:
        pass


def is_tcp_port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def is_server_healthy(port: int, host: str = "127.0.0.1", timeout: float = 0.75) -> bool:
    url = f"http://{host}:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("ok"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def wait_for_server_ready(port: int, timeout_seconds: float = 20.0) -> bool:
    deadline = time.monotonic() + max(1.0, timeout_seconds)
    while time.monotonic() < deadline:
        if is_server_healthy(port, timeout=0.6):
            return True
        time.sleep(0.15)
    return False


def _find_listening_pids_windows(port: int) -> list[int]:
    if sys.platform != "win32":
        return []
    try:
        proc = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    pids: list[int] = []
    target_suffix = f":{port}"
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP":
            local_addr, state, pid_str = parts[1], parts[3].upper(), parts[4]
            if local_addr.rsplit(":", 1)[-1] == str(port) and state == "LISTENING":
                with suppress(ValueError):
                    pid = int(pid_str)
                    if pid > 0 and pid != os.getpid() and pid not in pids:
                        pids.append(pid)
    return pids


def _stop_listening_pids(port: int) -> None:
    for pid in _find_listening_pids_windows(port):
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )


def _clear_stale_git_index_lock(repo_dir: Path, max_age_seconds: float = 60.0) -> bool:
    lock_file = repo_dir / ".git" / "index.lock"
    if not lock_file.exists():
        return False
    try:
        age = time.time() - lock_file.stat().st_mtime
        if age < max_age_seconds:
            return False
        if sys.platform == "win32":
            proc = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq git.exe"],
                capture_output=True,
                text=True,
                timeout=4,
                creationflags=CREATE_NO_WINDOW,
            )
            if "git.exe" in proc.stdout.lower():
                return False
        lock_file.unlink()
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def try_fast_git_pull(repo_dir: Path = PROJECT_ROOT, timeout_seconds: float = 6.0) -> None:
    """Pull fast-forward updates without ever blocking startup when offline."""
    if not (repo_dir / ".git").exists():
        return
    _clear_stale_git_index_lock(repo_dir)
    flags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    with suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["git", "pull", "--ff-only"],
            cwd=str(repo_dir),
            env=env,
            capture_output=True,
            timeout=timeout_seconds,
            creationflags=flags,
        )


def resolve_pythonw_executable(repo_dir: Path = PROJECT_ROOT) -> Path:
    venv_scripts = repo_dir / ".venv" / "Scripts"
    for candidate in (venv_scripts / "pythonw.exe", venv_scripts / "python.exe"):
        if candidate.exists():
            return candidate
    current = Path(sys.executable)
    if sys.platform == "win32" and current.name.lower() == "python.exe":
        sibling = current.with_name("pythonw.exe")
        if sibling.exists():
            return sibling
    return current


def resolve_browser_executable() -> Path | None:
    candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def resolve_chrome_executable() -> Path | None:
    candidates = [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return resolve_browser_executable()


def resolve_chrome_profile_directory() -> str | None:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return None
    user_data = Path(local_app_data) / "Google" / "Chrome" / "User Data"
    if (user_data / "Profile 1").is_dir():
        return "Profile 1"
    if (user_data / "Default").is_dir():
        return "Default"
    return None


def _find_desktop_item(*names: str) -> Path | None:
    desktop_dirs = [Path.home() / "Desktop", Path.home() / "OneDrive" / "Desktop"]
    wanted = [name.lower() for name in names]
    for d in desktop_dirs:
        if not d.is_dir():
            continue
        with suppress(OSError):
            entries = {p.name.lower(): p for p in d.iterdir()}
            for name in wanted:
                if name in entries:
                    return entries[name]
    return None


def _is_process_running_windows(image_name: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=CREATE_NO_WINDOW,
        )
        return image_name.lower() in (proc.stdout or "").lower()
    except (OSError, subprocess.SubprocessError):
        return False


def _is_window_title_open_windows(title_substring: str) -> bool:
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    found = False
    target = title_substring.lower()
    wnd_enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd, lparam):
        nonlocal found
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        if target in buf.value.lower():
            found = True
            return False
        return True

    user32.EnumWindows(wnd_enum_proc(_callback), 0)
    return found


def _has_regular_chrome_window() -> bool:
    if sys.platform != "win32":
        return False
    for _hwnd, title in _enum_chrome_windows_windows():
        if "google chrome" in title.lower():
            return True
    return False


def _open_shell_item_windows(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(str(path))


def launch_companion_apps(
    *,
    port: int = DEFAULT_PORT,
    startup: bool = False,
) -> dict[str, bool]:
    """Open Dad's regular Chrome tabs plus desktop Staff Excel and Tally.ERP 9 if not already open."""
    launched = {"chrome_tabs": False, "staff_excel": False, "tally": False}

    # 1. Chrome tabs: ShipAgent, ShopBridge POS, WhatsApp Web (regular Chrome profile)
    chrome_exe = resolve_chrome_executable()
    if chrome_exe is not None and (startup or not _has_regular_chrome_window()):
        if not _is_window_title_open_windows("shipagent"):
            urls = [
                os.environ.get("SHOPBRIDGE_STARTUP_URL_1", "https://app.shipagent.in/shipments"),
                f"http://127.0.0.1:{port}/pos",
                os.environ.get("SHOPBRIDGE_STARTUP_URL_3", "https://web.whatsapp.com/"),
            ]
            chrome_args = [str(chrome_exe)]
            profile_dir = resolve_chrome_profile_directory()
            if profile_dir:
                chrome_args.append(f"--profile-directory={profile_dir}")
            chrome_args.append("--new-window")
            chrome_args.extend(urls)
            with suppress(OSError):
                subprocess.Popen(chrome_args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                launched["chrome_tabs"] = True

    # 2. Desktop staff.xlsx
    staff_path = _find_desktop_item("staff.xlsx", "staff.xls", "staff.xlsm")
    if staff_path is not None and not _is_window_title_open_windows("staff"):
        with suppress(OSError):
            _open_shell_item_windows(staff_path)
            launched["staff_excel"] = True

    # 3. Desktop Tally.ERP 9
    tally_path = _find_desktop_item("Tally.ERP 9.lnk", "Tally.ERP9.lnk", "tally.exe")
    if tally_path is not None and not _is_process_running_windows("tally.exe"):
        with suppress(OSError):
            _open_shell_item_windows(tally_path)
            launched["tally"] = True

    return launched


def _enum_chrome_windows_windows(title_substring: str | None = None) -> list[tuple[int, str]]:
    if sys.platform != "win32":
        return []
    user32 = ctypes.windll.user32
    results: list[tuple[int, str]] = []
    wnd_enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd, lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls_buf, 128)
        if cls_buf.value != "Chrome_WidgetWin_1":
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            title_buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, title_buf, length + 1)
            title = title_buf.value
        if title_substring is None or title_substring.lower() in title.lower():
            results.append((int(hwnd), title))
        return True

    user32.EnumWindows(wnd_enum_proc(_callback), 0)
    return results


def _find_shopbridge_window_hwnds() -> list[int]:
    if sys.platform != "win32":
        return []
    matches: list[int] = []
    for hwnd, title in _enum_chrome_windows_windows():
        lowered = title.lower()
        if (
            "shopbridge" in lowered
            or "127.0.0.1:8001" in lowered
            or lowered.startswith("pos ")
            or "smart stock receiving" in lowered
            or lowered.startswith("receiving - ")
        ):
            matches.append(hwnd)
    return matches


def _minimize_window_reliably(hwnd: int) -> None:
    if sys.platform != "win32":
        return
    user32 = ctypes.windll.user32
    if not user32.IsIconic(hwnd):
        user32.ShowWindowAsync(hwnd, SW_SHOWMINNOACTIVE)
        user32.ShowWindowAsync(hwnd, SW_MINIMIZE)


def _restore_window_reliably(hwnd: int) -> None:
    if sys.platform != "win32":
        return
    user32 = ctypes.windll.user32
    if user32.IsIconic(hwnd):
        user32.ShowWindowAsync(hwnd, SW_RESTORE)
    user32.SetForegroundWindow(hwnd)


def _maximize_window_reliably(hwnd: int, *, focus: bool = True) -> None:
    if sys.platform != "win32":
        return
    user32 = ctypes.windll.user32
    user32.ShowWindowAsync(hwnd, SW_SHOWMAXIMIZED)
    if focus:
        user32.SetForegroundWindow(hwnd)


def launch_browser(
    app_url: str,
    *,
    repo_dir: Path = PROJECT_ROOT,
    minimized: bool = False,
    maximized: bool = True,
    startup: bool = False,
) -> bool:
    should_maximize = bool(maximized and not minimized)
    existing = _find_shopbridge_window_hwnds()
    if existing:
        if minimized:
            for hwnd in existing:
                _minimize_window_reliably(hwnd)
        elif should_maximize:
            _maximize_window_reliably(existing[0], focus=not startup)
        elif not startup:
            _restore_window_reliably(existing[0])
        return True

    browser = resolve_browser_executable()
    if browser is None:
        return False

    user_data_dir = repo_dir / "chrome-data"
    args = [
        str(browser),
        f"--app={app_url}",
        "--kiosk-printing",
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
    ]
    if minimized:
        args.append("--start-minimized")
    elif should_maximize:
        args.append("--start-maximized")

    before_hwnds = {hwnd for hwnd, _ in _enum_chrome_windows_windows()}

    kwargs: dict = {}
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        if minimized:
            si.dwFlags |= STARTF_USESHOWWINDOW
            si.wShowWindow = SW_SHOWMINNOACTIVE
        elif should_maximize:
            si.dwFlags |= STARTF_USESHOWWINDOW
            si.wShowWindow = SW_SHOWMAXIMIZED
        kwargs["startupinfo"] = si

    subprocess.Popen(args, **kwargs)

    if sys.platform == "win32" and (minimized or should_maximize):
        deadline = time.monotonic() + 15.0
        target_hwnds: set[int] = set()
        while time.monotonic() < deadline:
            current = {hwnd: title for hwnd, title in _enum_chrome_windows_windows()}
            new_hwnds = set(current.keys()) - before_hwnds
            for hwnd in new_hwnds:
                title_lower = current[hwnd].lower()
                if (
                    not title_lower
                    or "untitled" in title_lower
                    or "shopbridge" in title_lower
                    or "127.0.0.1" in title_lower
                    or "pos" in title_lower
                    or "receiving" in title_lower
                ):
                    target_hwnds.add(hwnd)
                    if minimized:
                        _minimize_window_reliably(hwnd)
                    else:
                        _maximize_window_reliably(hwnd, focus=not startup)
            for hwnd in _find_shopbridge_window_hwnds():
                target_hwnds.add(hwnd)
                if minimized:
                    _minimize_window_reliably(hwnd)
                else:
                    _maximize_window_reliably(hwnd, focus=not startup)
            if target_hwnds:
                # Hold minimized/maximized briefly across Chrome's delayed Preferences placement restore.
                hold_until = time.monotonic() + (1.5 if minimized else 1.0)
                while time.monotonic() < hold_until:
                    for hwnd in list(target_hwnds) + _find_shopbridge_window_hwnds():
                        if minimized:
                            _minimize_window_reliably(hwnd)
                        elif not ctypes.windll.user32.IsZoomed(hwnd):
                            _maximize_window_reliably(hwnd, focus=not startup)
                    time.sleep(0.05)
                break
            time.sleep(0.05)

    return True


def _show_error_box(title: str, message: str) -> None:
    if sys.platform == "win32":
        with suppress(Exception):
            ctypes.windll.user32.MessageBoxW(0, message, title, 0x00000010)
            return
    print(f"{title}: {message}", file=sys.stderr)


def spawn_background_server(port: int, *, repo_dir: Path = PROJECT_ROOT) -> None:
    python_exe = resolve_pythonw_executable(repo_dir)
    flags = (DETACHED_PROCESS | CREATE_NO_WINDOW) if sys.platform == "win32" else 0
    cmd = [str(python_exe), "-m", "app.desktop_launcher", "serve", "--port", str(port)]
    subprocess.Popen(
        cmd,
        cwd=str(repo_dir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )


def run_server_process(port: int) -> int:
    if is_server_healthy(port, timeout=0.5):
        return 0

    log_path = _logs_dir() / "server.log"
    _rotate_log_if_needed(log_path)
    log_stream = open(log_path, "a", encoding="utf-8", buffering=1)
    sys.stdout = log_stream
    sys.stderr = log_stream

    import uvicorn

    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=port,
        log_level="info",
        use_colors=False,
    )
    return 0


def launch_shopbridge(
    *,
    port: int = DEFAULT_PORT,
    minimized: bool = False,
    maximized: bool = True,
    startup: bool = False,
    restart: bool = False,
    no_pull: bool = False,
    no_apps: bool = False,
    repo_dir: Path = PROJECT_ROOT,
) -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    launcher_lock = InterProcessLock(DATA_DIR / "launcher.lock")
    if not launcher_lock.acquire(timeout_seconds=15.0, poll_interval=0.15):
        return 0

    try:
        app_url = f"http://127.0.0.1:{port}/pos"
        healthy = is_server_healthy(port, timeout=0.75)

        if restart and is_tcp_port_open(port):
            _stop_listening_pids(port)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and is_tcp_port_open(port):
                time.sleep(0.15)
            healthy = False

        if not healthy:
            if is_tcp_port_open(port):
                # Socket bound but /health failed; re-check once before clearing a hung process.
                time.sleep(0.4)
                if not is_server_healthy(port, timeout=0.75):
                    _stop_listening_pids(port)
                    deadline = time.monotonic() + 4.0
                    while time.monotonic() < deadline and is_tcp_port_open(port):
                        time.sleep(0.15)
                else:
                    healthy = True

        if not healthy:
            if not no_pull:
                try_fast_git_pull(repo_dir=repo_dir, timeout_seconds=6.0)
            spawn_background_server(port, repo_dir=repo_dir)
            if not wait_for_server_ready(port, timeout_seconds=20.0):
                log_file = _logs_dir() / "server.log"
                tail = ""
                if log_file.exists():
                    with suppress(OSError):
                        tail = "\n".join(log_file.read_text(encoding="utf-8", errors="ignore").splitlines()[-8:])
                _show_error_box(
                    "ShopBridge Startup Error",
                    f"ShopBridge did not respond on {app_url}.\n\n{tail}".strip(),
                )
                return 1

        launch_browser(
            app_url,
            repo_dir=repo_dir,
            minimized=minimized,
            maximized=(maximized and not minimized),
            startup=startup,
        )
        if not restart and not no_apps:
            launch_companion_apps(port=port, startup=startup)
        return 0
    finally:
        launcher_lock.release()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ShopBridge background server & app launcher")
    parser.add_argument("action", nargs="?", default="launch", choices=("launch", "serve"))
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--minimized", action="store_true")
    parser.add_argument("--maximized", action="store_true")
    parser.add_argument("--startup", action="store_true")
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--no-pull", action="store_true")
    parser.add_argument("--no-apps", action="store_true")
    args = parser.parse_args(argv)

    if args.action == "serve":
        return run_server_process(args.port)
    return launch_shopbridge(
        port=args.port,
        minimized=args.minimized,
        maximized=(not args.minimized),
        startup=args.startup,
        restart=args.restart,
        no_pull=args.no_pull,
        no_apps=args.no_apps,
    )


if __name__ == "__main__":
    raise SystemExit(main())
