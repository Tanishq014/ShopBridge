from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import desktop_launcher
from app.main import app
from app.services.instance_lock import InterProcessLock


def test_health_endpoint_ok():
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert isinstance(data["pid"], int)


def test_interprocess_lock_blocks_second_holder(tmp_path: Path):
    lock_file = tmp_path / "shopbridge.server.lock"
    lock1 = InterProcessLock(lock_file)
    lock2 = InterProcessLock(lock_file)

    assert lock1.acquire(timeout_seconds=0.0) is True
    assert lock2.acquire(timeout_seconds=0.1) is False

    lock1.release()
    assert lock2.acquire(timeout_seconds=0.1) is True
    lock2.release()


def test_launch_shopbridge_reuses_healthy_server_without_killing(tmp_path: Path):
    spawn_calls = []
    kill_calls = []
    browser_calls = []

    with (
        patch.object(desktop_launcher, "DATA_DIR", tmp_path),
        patch.object(desktop_launcher, "is_server_healthy", return_value=True),
        patch.object(desktop_launcher, "is_tcp_port_open", return_value=True),
        patch.object(desktop_launcher, "_stop_listening_pids", side_effect=lambda p: kill_calls.append(p)),
        patch.object(desktop_launcher, "spawn_background_server", side_effect=lambda *a, **kw: spawn_calls.append(a)),
        patch.object(desktop_launcher, "launch_browser", side_effect=lambda url, **kw: browser_calls.append((url, kw)) or True),
        patch.object(desktop_launcher, "launch_companion_apps", return_value={"chrome_tabs": False, "staff_excel": False, "tally": False}),
    ):
        rc = desktop_launcher.launch_shopbridge(port=8001, minimized=True, startup=True, repo_dir=tmp_path)

    assert rc == 0
    assert kill_calls == []
    assert spawn_calls == []
    assert len(browser_calls) == 1
    assert browser_calls[0][0] == "http://127.0.0.1:8001/pos"
    assert browser_calls[0][1]["minimized"] is True
    assert browser_calls[0][1]["maximized"] is False
    assert browser_calls[0][1]["startup"] is True


def test_launch_shopbridge_defaults_to_maximized(tmp_path: Path):
    browser_calls = []
    with (
        patch.object(desktop_launcher, "DATA_DIR", tmp_path),
        patch.object(desktop_launcher, "is_server_healthy", return_value=True),
        patch.object(desktop_launcher, "launch_browser", side_effect=lambda url, **kw: browser_calls.append((url, kw)) or True),
        patch.object(desktop_launcher, "launch_companion_apps", return_value={"chrome_tabs": False, "staff_excel": False, "tally": False}),
    ):
        rc = desktop_launcher.main(["--startup", "--maximized"])

    assert rc == 0
    assert len(browser_calls) == 1
    assert browser_calls[0][1]["minimized"] is False
    assert browser_calls[0][1]["maximized"] is True
    assert browser_calls[0][1]["startup"] is True


def test_launch_shopbridge_cold_start_and_stale_git_lock_cleanup(tmp_path: Path):
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    index_lock = git_dir / "index.lock"
    index_lock.write_text("", encoding="utf-8")
    # Backdate index.lock by 120 seconds
    import os
    old_ts = index_lock.stat().st_mtime - 120
    os.utime(index_lock, (old_ts, old_ts))

    with patch("app.desktop_launcher.subprocess.run") as mock_run:
        mock_run.return_value.stdout = "INFO: No tasks are running"
        removed = desktop_launcher._clear_stale_git_index_lock(tmp_path, max_age_seconds=60.0)
    assert removed is True
    assert not index_lock.exists()

    events = []
    with (
        patch.object(desktop_launcher, "DATA_DIR", tmp_path),
        patch.object(desktop_launcher, "is_server_healthy", return_value=False),
        patch.object(desktop_launcher, "is_tcp_port_open", return_value=False),
        patch.object(desktop_launcher, "try_fast_git_pull", side_effect=lambda **kw: events.append("pull")),
        patch.object(desktop_launcher, "spawn_background_server", side_effect=lambda p, **kw: events.append(("spawn", p))),
        patch.object(desktop_launcher, "wait_for_server_ready", return_value=True),
        patch.object(desktop_launcher, "launch_browser", side_effect=lambda url, **kw: events.append(("browser", url)) or True),
        patch.object(desktop_launcher, "launch_companion_apps", return_value={"chrome_tabs": False, "staff_excel": False, "tally": False}),
    ):
        rc = desktop_launcher.launch_shopbridge(port=8001, repo_dir=tmp_path)

    assert rc == 0
    assert events == ["pull", ("spawn", 8001), ("browser", "http://127.0.0.1:8001/pos")]


def test_find_listening_pids_matches_exact_port_only():
    fake_netstat = "\n".join(
        [
            "  Proto  Local Address          Foreign Address        State           PID",
            "  TCP    0.0.0.0:18001          0.0.0.0:0              LISTENING       11111",
            "  TCP    127.0.0.1:80010        0.0.0.0:0              LISTENING       22222",
            "  TCP    0.0.0.0:8001           0.0.0.0:0              LISTENING       33333",
            "  TCP    [::]:8001              [::]:0                 LISTENING       44444",
            "  TCP    127.0.0.1:8001         127.0.0.1:51234        ESTABLISHED     55555",
        ]
    )
    with patch("app.desktop_launcher.sys.platform", "win32"), patch("app.desktop_launcher.subprocess.run") as mock_run:
        mock_run.return_value.stdout = fake_netstat
        pids = desktop_launcher._find_listening_pids_windows(8001)
    assert pids == [33333, 44444]


def test_launch_companion_apps_opens_chrome_tabs_excel_and_tally(tmp_path: Path):
    chrome_exe = tmp_path / "chrome.exe"
    chrome_exe.write_text("", encoding="utf-8")
    staff = tmp_path / "staff.xlsx"
    staff.write_text("", encoding="utf-8")
    tally = tmp_path / "Tally.ERP 9.lnk"
    tally.write_text("", encoding="utf-8")

    popen_calls = []
    shell_calls = []

    def fake_find(*names: str):
        for n in names:
            p = tmp_path / n
            if p.exists():
                return p
        return None

    with (
        patch.object(desktop_launcher, "resolve_chrome_executable", return_value=chrome_exe),
        patch.object(desktop_launcher, "resolve_chrome_profile_directory", return_value="Profile 1"),
        patch.object(desktop_launcher, "_has_regular_chrome_window", return_value=False),
        patch.object(desktop_launcher, "_is_window_title_open_windows", return_value=False),
        patch.object(desktop_launcher, "_is_process_running_windows", return_value=False),
        patch.object(desktop_launcher, "_find_desktop_item", side_effect=fake_find),
        patch.object(desktop_launcher, "_open_shell_item_windows", side_effect=lambda p: shell_calls.append(p)),
        patch("app.desktop_launcher.subprocess.Popen", side_effect=lambda args, **kw: popen_calls.append(args)),
    ):
        result = desktop_launcher.launch_companion_apps(port=8001, startup=True)

    assert result == {"chrome_tabs": True, "staff_excel": True, "tally": True}
    assert popen_calls == [[
        str(chrome_exe),
        "--profile-directory=Profile 1",
        "--new-window",
        "https://app.shipagent.in/shipments",
        "http://127.0.0.1:8001/pos",
        "https://web.whatsapp.com/",
    ]]
    assert shell_calls == [staff, tally]


def test_launch_companion_apps_skips_already_running_and_restart(tmp_path: Path):
    chrome_exe = tmp_path / "chrome.exe"
    chrome_exe.write_text("", encoding="utf-8")

    with (
        patch.object(desktop_launcher, "resolve_chrome_executable", return_value=chrome_exe),
        patch.object(desktop_launcher, "_has_regular_chrome_window", return_value=True),
        patch.object(desktop_launcher, "_is_window_title_open_windows", return_value=True),
        patch.object(desktop_launcher, "_is_process_running_windows", return_value=True),
        patch.object(desktop_launcher, "_find_desktop_item", return_value=tmp_path / "anything"),
        patch("app.desktop_launcher.subprocess.Popen") as mock_popen,
        patch.object(desktop_launcher, "_open_shell_item_windows") as mock_open,
    ):
        result = desktop_launcher.launch_companion_apps(port=8001, startup=False)

    assert result == {"chrome_tabs": False, "staff_excel": False, "tally": False}
    mock_popen.assert_not_called()
    mock_open.assert_not_called()
