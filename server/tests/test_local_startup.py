from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import urllib.request

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_DIR = REPO_ROOT / "server"
WINDOWS_DIR = REPO_ROOT / "windows"

for p in (str(SERVER_DIR), str(WINDOWS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import config
import launcher
import tray
import web_server


class FakeServer:
    def __init__(self, port=54321):
        self.server_port = port
        self.served = False
        self.closed = False

    def serve_forever(self):
        self.served = True

    def server_close(self):
        self.closed = True


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 5000),
        ("", 5000),
        ("0", 0),
        (" 5001 ", 5001),
        ("65535", 65535),
        ("-1", 5000),
        ("65536", 5000),
        ("not-a-port", 5000),
    ],
)
def test_port_env_accepts_auto_and_valid_ports(monkeypatch, raw, expected):
    name = "CS_SCOUT_TEST_PORT"
    if raw is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, raw)

    assert config._port_env(name, 5000) == expected


def test_make_server_assigns_a_real_port_when_zero_is_requested():
    server = web_server.make_server(
        "127.0.0.1", 0, web_server.app, threaded=True
    )
    try:
        assert 1 <= int(server.server_port) <= 65535
    finally:
        server.server_close()


def test_write_startup_info_atomically_replaces_old_content(tmp_path):
    target = tmp_path / "runtime" / "startup.json"
    target.parent.mkdir()
    target.write_text("old", encoding="ascii")

    web_server._write_startup_info(str(target), "launch-token", 54321)

    assert json.loads(target.read_text(encoding="ascii")) == {
        "pid": os.getpid(),
        "parent_pid": os.getppid(),
        "port": 54321,
        "token": "launch-token",
    }
    assert not list(target.parent.glob(".cs-scout-startup-*.tmp"))


@pytest.mark.parametrize("port", [0, -1, 65536])
def test_write_startup_info_rejects_invalid_actual_port(tmp_path, port):
    target = tmp_path / "startup.json"

    with pytest.raises(ValueError, match="Invalid bound server port"):
        web_server._write_startup_info(str(target), "launch-token", port)

    assert not target.exists()


def test_write_startup_info_cleans_temp_file_after_replace_failure(
    monkeypatch, tmp_path
):
    target = tmp_path / "startup.json"

    def fail_replace(source, destination):
        raise OSError("replace failed")

    monkeypatch.setattr(web_server.os, "replace", fail_replace)

    with pytest.raises(OSError, match="replace failed"):
        web_server._write_startup_info(str(target), "launch-token", 54321)

    assert not target.exists()
    assert not list(tmp_path.glob(".cs-scout-startup-*.tmp"))


def test_run_development_server_without_startup_info(
    monkeypatch, tmp_path
):
    fake_server = FakeServer()
    make_server_args = []

    def fake_make_server(host, port, application, threaded):
        make_server_args.append((host, port, application, threaded))
        return fake_server

    monkeypatch.setattr(web_server, "make_server", fake_make_server)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    monkeypatch.setattr(web_server.config, "PORT", 5000)
    monkeypatch.setattr(web_server.config, "OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.delenv("CS_SCOUT_STARTUP_INFO", raising=False)
    monkeypatch.delenv("CS_SCOUT_STARTUP_TOKEN", raising=False)

    web_server._run_development_server()

    assert make_server_args == [
        ("127.0.0.1", 5000, web_server.app, True),
    ]
    assert fake_server.served is True
    assert fake_server.closed is True


def test_run_development_server_reports_actual_port(
    monkeypatch, tmp_path
):
    fake_server = FakeServer(port=61234)
    startup_path = tmp_path / "runtime" / "startup.json"

    monkeypatch.setattr(
        web_server, "make_server", lambda *args, **kwargs: fake_server
    )
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    monkeypatch.setattr(web_server.config, "PORT", 0)
    monkeypatch.setattr(web_server.config, "OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setenv("CS_SCOUT_STARTUP_INFO", str(startup_path))
    monkeypatch.setenv("CS_SCOUT_STARTUP_TOKEN", "unique-launch-token")

    web_server._run_development_server()

    assert json.loads(startup_path.read_text(encoding="ascii")) == {
        "pid": os.getpid(),
        "parent_pid": os.getppid(),
        "port": 61234,
        "token": "unique-launch-token",
    }
    assert fake_server.served is True
    assert fake_server.closed is True


def test_run_development_server_closes_bound_socket_when_publish_fails(
    monkeypatch, tmp_path
):
    fake_server = FakeServer(port=61234)
    startup_path = tmp_path / "runtime" / "startup.json"

    monkeypatch.setattr(
        web_server, "make_server", lambda *args, **kwargs: fake_server
    )
    monkeypatch.setattr(web_server.config, "OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setenv("CS_SCOUT_STARTUP_INFO", str(startup_path))
    monkeypatch.delenv("CS_SCOUT_STARTUP_TOKEN", raising=False)

    with pytest.raises(RuntimeError, match="CS_SCOUT_STARTUP_TOKEN"):
        web_server._run_development_server()

    assert fake_server.served is False
    assert fake_server.closed is True


@pytest.mark.parametrize(
    ("is_admin", "sid", "elevation_type", "expected"),
    [
        (False, "S-1-5-21-1-1001", "Limited", False),
        (True, "S-1-5-21-1-1001", "Full", True),
        (True, "S-1-5-21-1-1001", "Unknown", True),
        (True, "S-1-5-21-1-500", "Full", False),
        (True, "S-1-5-21-1-1001", "Default", False),
    ],
)
def test_launcher_privilege_requires_block(is_admin, sid, elevation_type, expected):
    assert (
        launcher.privilege_requires_block(
            is_administrator=is_admin,
            sid=sid,
            elevation_type=elevation_type,
        )
        is expected
    )


def test_launcher_blocks_elevated_non_builtin_admin(monkeypatch, tmp_path):
    alerts = []
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("CS_SCOUT_HEADLESS_SMOKE", raising=False)
    monkeypatch.setattr(launcher.sys, "platform", "win32")
    monkeypatch.setattr(
        launcher,
        "get_privilege_state",
        lambda: launcher.PrivilegeState(
            is_administrator=True,
            is_built_in_administrator=False,
            sid="S-1-5-21-1-1001",
            elevation_type="Full",
            token_elevated=True,
        ),
    )
    monkeypatch.setattr(
        launcher,
        "show_message_box",
        lambda title, message, kind="error": alerts.append((title, message, kind)),
    )

    assert launcher.main() == 1
    assert len(alerts) == 1
    assert "管理员" in alerts[0][1]


def test_launcher_single_instance_opens_existing_browser_and_exits_zero(
    monkeypatch, tmp_path
):
    class _HealthzHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/healthz":
                body = json.dumps({"status": "alive"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            return

    httpd = HTTPServer(("127.0.0.1", 0), _HealthzHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        state_dir = tmp_path / "CS-Scout"
        state_dir.mkdir(parents=True, exist_ok=True)
        launcher.write_runtime_instance(state_dir / "runtime-instance.json", port)

        class _BusyMutex:
            def __init__(self, sid, **kwargs):
                self.released = False

            def acquire(self):
                return False

            def release(self):
                self.released = True

        opened_urls = []
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        monkeypatch.delenv("CS_SCOUT_HEADLESS_SMOKE", raising=False)
        monkeypatch.setattr(launcher, "SingleInstanceMutex", _BusyMutex)
        monkeypatch.setattr(launcher, "open_browser_url", lambda url: opened_urls.append(url) or True)
        if sys.platform == "win32":
            monkeypatch.setattr(
                launcher,
                "get_privilege_state",
                lambda: launcher.PrivilegeState(
                    is_administrator=False,
                    is_built_in_administrator=False,
                    sid="S-1-5-21-1-1001",
                    elevation_type="Limited",
                ),
            )

        assert launcher.main() == 0
        assert opened_urls == [f"http://127.0.0.1:{port}/"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_launcher_single_instance_stale_returns_one(monkeypatch, tmp_path):
    class _BusyMutex:
        def __init__(self, sid, **kwargs):
            pass

        def acquire(self):
            return False

        def release(self):
            pass

    alerts = []
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("CS_SCOUT_HEADLESS_SMOKE", raising=False)
    monkeypatch.setattr(launcher, "SingleInstanceMutex", _BusyMutex)
    monkeypatch.setattr(
        launcher,
        "show_message_box",
        lambda title, message, kind="error": alerts.append((title, message, kind)),
    )
    if sys.platform == "win32":
        monkeypatch.setattr(
            launcher,
            "get_privilege_state",
            lambda: launcher.PrivilegeState(
                is_administrator=False,
                is_built_in_administrator=False,
                sid="S-1-5-21-1-1001",
                elevation_type="Limited",
            ),
        )

    assert launcher.main() == 1
    assert len(alerts) == 1


def test_launcher_blocks_low_disk_space(monkeypatch, tmp_path):
    class _FreeMutex:
        def __init__(self, sid, **kwargs):
            self.released = False

        def acquire(self):
            return True

        def release(self):
            self.released = True

    alerts = []
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("CS_SCOUT_HEADLESS_SMOKE", raising=False)
    monkeypatch.setattr(launcher, "SingleInstanceMutex", _FreeMutex)
    monkeypatch.setattr(launcher, "check_disk_space", lambda _dir: (False, 4.2))
    monkeypatch.setattr(
        launcher,
        "show_message_box",
        lambda title, message, kind="error": alerts.append((title, message, kind)),
    )
    if sys.platform == "win32":
        monkeypatch.setattr(
            launcher,
            "get_privilege_state",
            lambda: launcher.PrivilegeState(
                is_administrator=False,
                is_built_in_administrator=False,
                sid="S-1-5-21-1-1001",
                elevation_type="Limited",
            ),
        )

    assert launcher.main() == 1
    assert len(alerts) == 1
    assert "9 GB" in alerts[0][1]


def test_launcher_headless_smoke_subprocess_lifecycle(tmp_path):
    maps_dir = REPO_ROOT / "server" / "data" / "maps"
    if not maps_dir.is_dir():
        pytest.skip("Map radar assets are not generated in this workspace")

    local_app_data = tmp_path / "localappdata"
    local_app_data.mkdir()
    startup_info_path = tmp_path / "startup.json"
    token = "smoke-test-token"

    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(local_app_data)
    env["CS_SCOUT_HEADLESS_SMOKE"] = "1"
    env["CS_SCOUT_INSTANCE_ID"] = f"test-{os.getpid()}"
    env["CS_SCOUT_STARTUP_INFO"] = str(startup_info_path)
    env["CS_SCOUT_STARTUP_TOKEN"] = token

    proc = subprocess.Popen(
        [sys.executable, str(WINDOWS_DIR / "launcher.py")],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20.0
        startup = None
        while time.monotonic() < deadline:
            assert proc.poll() is None, (
                f"launcher exited early ({proc.returncode}): "
                f"stderr={proc.stderr.read() if proc.stderr else ''}"
            )
            if startup_info_path.is_file() and startup_info_path.stat().st_size > 0:
                startup = json.loads(startup_info_path.read_text(encoding="utf-8"))
                break
            time.sleep(0.1)

        assert startup is not None, "launcher did not write startup info"
        assert startup["token"] == token
        port = int(startup["port"])
        base = f"http://127.0.0.1:{port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        with opener.open(f"{base}/readyz", timeout=3.0) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8"))["status"] == "ready"

        with opener.open(f"{base}/api/5e/status", timeout=3.0) as resp:
            assert resp.status == 200
            fivee_status = json.loads(resp.read().decode("utf-8"))
            assert fivee_status["phase"] == "standby"

        req = urllib.request.Request(
            f"{base}/api/local/shutdown",
            method="POST",
            headers={"X-CS-Scout-Request": "1"},
        )
        with opener.open(req, timeout=3.0) as resp:
            assert resp.status == 200

        exit_code = proc.wait(timeout=15.0)
        assert exit_code == 0
        assert not (local_app_data / "CS-Scout" / "runtime-instance.json").exists()
        assert (local_app_data / "CS-Scout" / "logs" / "cs-scout.log").is_file()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_tray_tooltip_formatting():
    assert tray.format_tooltip("2.5.0-alpha.4") == "CS-Scout v2.5.0-alpha.4"
    assert len(tray.format_tooltip("x" * 200)) <= 127


def test_launcher_verify_parser_runtime():
    launcher.verify_parser_runtime()
