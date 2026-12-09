"""Windows standalone executable entrypoint for CS-Scout."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import json
import logging
from logging.handlers import RotatingFileHandler
import multiprocessing
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser

log = logging.getLogger("cs_scout.launcher")

MIN_DISK_FREE_BYTES = 9 * 1024 * 1024 * 1024
RECOMMENDED_DISK_FREE_BYTES = 16 * 1024 * 1024 * 1024
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3
READINESS_TIMEOUT_SECONDS = 30.0
SINGLE_INSTANCE_PROBE_TIMEOUT_SECONDS = 1.5

_MB_OK = 0x00000000
_MB_ICONERROR = 0x00000010
_MB_ICONWARNING = 0x00000030
_MB_ICONINFORMATION = 0x00000040

_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_TOKEN_ELEVATION_TYPE = 18
_TOKEN_ELEVATION = 20

_ERROR_ALREADY_EXISTS = 183
_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WAIT_TIMEOUT = 0x00000102

_ELEVATION_TYPE_NAMES = {
    1: "Default",
    2: "Full",
    3: "Limited",
}


@dataclass(frozen=True)
class PrivilegeState:
    is_administrator: bool
    is_built_in_administrator: bool
    sid: str
    elevation_type: str
    token_elevated: bool = False


class _LoggerStream:
    """Line-buffered stream adapter when pythonw/console=False leaves stdout/stderr None."""

    def __init__(self, logger: logging.Logger, level: int) -> None:
        self._logger = logger
        self._level = level
        self._buffer = ""

    def write(self, text: str) -> int:
        if not text:
            return 0
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            line = line.rstrip("\r")
            if line:
                self._logger.log(self._level, "%s", line)
        return len(text)

    def flush(self) -> None:
        if self._buffer:
            line = self._buffer.rstrip("\r\n")
            self._buffer = ""
            if line:
                self._logger.log(self._level, "%s", line)

    def isatty(self) -> bool:
        return False


def _is_truthy_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().casefold() in {"1", "true", "yes", "on"}


def resolve_bundle_root() -> Path:
    """Return the bundled application root directory (frozen _MEIPASS or repo root)."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _ensure_import_paths(bundle_root: Path) -> None:
    for candidate in (str(bundle_root), str(bundle_root / "server")):
        if candidate not in sys.path:
            sys.path.insert(0, candidate)


def show_message_box(title: str, message: str, *, kind: str = "error") -> None:
    """Display a Win32 message box unless running in headless smoke mode."""
    if _is_truthy_env("CS_SCOUT_HEADLESS_SMOKE", False) or sys.platform != "win32":
        return
    icon_flag = {
        "error": _MB_ICONERROR,
        "warning": _MB_ICONWARNING,
        "info": _MB_ICONINFORMATION,
    }.get(kind, _MB_ICONERROR)
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.MessageBoxW(None, str(message), str(title), _MB_OK | icon_flag)
    except Exception:
        log.exception("Failed to display Win32 MessageBoxW")


def privilege_requires_block(
    *, is_administrator: bool, sid: str, elevation_type: str
) -> bool:
    """Match legacy Windows-Privilege.ps1 rules for blocking explicit UAC elevation."""
    if not is_administrator or sid.endswith("-500"):
        return False
    return elevation_type in {"Full", "Unknown"}


def get_privilege_state() -> PrivilegeState:
    """Inspect the current Windows process token for SID, admin role, and elevation."""
    if sys.platform != "win32":
        raise RuntimeError("Windows privilege inspection requires win32.")

    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    shell32.IsUserAnAdmin.argtypes = []
    shell32.IsUserAnAdmin.restype = wintypes.BOOL

    token_handle = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token_handle)
    ):
        raise ctypes.WinError(ctypes.get_last_error())

    try:
        # Query TokenUser -> SID string.
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(
            token_handle, _TOKEN_USER, None, 0, ctypes.byref(needed)
        )
        if needed.value <= 0:
            raise ctypes.WinError(ctypes.get_last_error())
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            token_handle, _TOKEN_USER, buf, needed.value, ctypes.byref(needed)
        ):
            raise ctypes.WinError(ctypes.get_last_error())

        # First field of TOKEN_USER is SID_AND_ATTRIBUTES.Sid (PSID).
        psid = ctypes.c_void_p.from_buffer(buf).value
        if not psid:
            raise RuntimeError("The current Windows account has no security identifier.")
        sid_ptr = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(psid, ctypes.byref(sid_ptr)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            sid = str(sid_ptr.value or "")
        finally:
            if sid_ptr:
                kernel32.LocalFree(sid_ptr)

        if not sid:
            raise RuntimeError("The current Windows account has no security identifier.")

        elevation_type_val = wintypes.DWORD(0)
        ret_len = wintypes.DWORD(0)
        if advapi32.GetTokenInformation(
            token_handle,
            _TOKEN_ELEVATION_TYPE,
            ctypes.byref(elevation_type_val),
            ctypes.sizeof(elevation_type_val),
            ctypes.byref(ret_len),
        ):
            elevation_type = _ELEVATION_TYPE_NAMES.get(
                int(elevation_type_val.value), "Unknown"
            )
        else:
            elevation_type = "Unknown"

        elevated_val = wintypes.DWORD(0)
        token_elevated = False
        if advapi32.GetTokenInformation(
            token_handle,
            _TOKEN_ELEVATION,
            ctypes.byref(elevated_val),
            ctypes.sizeof(elevated_val),
            ctypes.byref(ret_len),
        ):
            token_elevated = bool(elevated_val.value)

        is_admin = bool(shell32.IsUserAnAdmin())
        return PrivilegeState(
            is_administrator=is_admin,
            is_built_in_administrator=sid.endswith("-500"),
            sid=sid,
            elevation_type=elevation_type,
            token_elevated=token_elevated,
        )
    finally:
        kernel32.CloseHandle(token_handle)


class SingleInstanceMutex:
    """Own a per-user Windows named mutex (Local\\CS-Scout-<UserSID>)."""

    def __init__(self, sid: str, *, instance_id: str = "") -> None:
        suffix = f"-{instance_id}" if instance_id else ""
        self.name = f"Local\\CS-Scout-{sid}{suffix}"
        self._handle = None
        self._acquired = False
        self._kernel32 = None

    def acquire(self) -> bool:
        if sys.platform != "win32":
            self._acquired = True
            return True

        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        kernel32.ReleaseMutex.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        self._kernel32 = kernel32

        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, False, self.name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self._handle = handle

        wait_result = kernel32.WaitForSingleObject(handle, 0)
        if wait_result in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
            self._acquired = True
            return True

        kernel32.CloseHandle(handle)
        self._handle = None
        self._acquired = False
        return False

    def release(self) -> None:
        if sys.platform != "win32" or self._kernel32 is None:
            self._acquired = False
            return
        if self._handle:
            if self._acquired:
                try:
                    self._kernel32.ReleaseMutex(self._handle)
                except Exception:
                    log.warning("Could not release single-instance mutex cleanly", exc_info=True)
            try:
                self._kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
        self._acquired = False


def resolve_local_state_dir() -> Path:
    """Return %LOCALAPPDATA%\\CS-Scout, validating LOCALAPPDATA is configured."""
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app_data:
        raise RuntimeError("当前 Windows 账号缺少 LOCALAPPDATA 环境变量。")
    return Path(local_app_data).expanduser().resolve() / "CS-Scout"


def ensure_state_directories(local_state_dir: Path) -> dict[str, Path]:
    """Create and return the writable user data directories under %LOCALAPPDATA%\\CS-Scout."""
    dirs = {
        "root": local_state_dir,
        "demos": local_state_dir / "demos",
        "output": local_state_dir / "output",
        "local_sessions": local_state_dir / "local_sessions",
        "pwa_demos": local_state_dir / "perfectworld" / "demos",
        "pwa_output": local_state_dir / "perfectworld" / "output",
        "logs": local_state_dir / "logs",
    }
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    return dirs


def configure_logging(logs_dir: Path) -> Path:
    """Set up RotatingFileHandler (5MB x 3) and capture uncaught exceptions."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / "cs-scout.log"

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    for existing in list(root_logger.handlers):
        if getattr(existing, "_cs_scout_handler", False):
            root_logger.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] [%(name)s] %(message)s"
    )
    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler._cs_scout_handler = True  # type: ignore[attr-defined]
    root_logger.addHandler(file_handler)

    if sys.stdout is None:
        sys.stdout = _LoggerStream(logging.getLogger("cs_scout.stdout"), logging.INFO)  # type: ignore[assignment]
    if sys.stderr is None:
        sys.stderr = _LoggerStream(logging.getLogger("cs_scout.stderr"), logging.WARNING)  # type: ignore[assignment]

    def _handle_exception(exc_type, exc_value, exc_traceback) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            return
        root_logger.critical(
            "Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback)
        )

    def _handle_thread_exception(args) -> None:
        if issubclass(args.exc_type, SystemExit):
            return
        root_logger.critical(
            "Uncaught exception in thread %s",
            getattr(args.thread, "name", "<unknown>"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _handle_exception
    threading.excepthook = _handle_thread_exception
    return log_path


def check_disk_space(local_state_dir: Path) -> tuple[bool, float]:
    """Return (sufficient_9gb, free_gb) for the drive holding local_state_dir."""
    usage = shutil.disk_usage(local_state_dir)
    free_bytes = int(usage.free)
    free_gb = round(free_bytes / float(1024**3), 1)
    return free_bytes >= MIN_DISK_FREE_BYTES, free_gb


def _http_get_json(url: str, *, timeout: float) -> tuple[int, dict | None]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, method="GET")
    with opener.open(request, timeout=timeout) as response:
        status_code = int(getattr(response, "status", 200))
        raw = response.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        return status_code, payload if isinstance(payload, dict) else None


def read_runtime_instance(path: Path) -> dict | None:
    """Read runtime-instance.json and return a validated dict or None."""
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    raw_port = data.get("port")
    if isinstance(raw_port, bool):
        return None
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        return None
    if not 1 <= port <= 65535:
        return None
    data["port"] = port
    return data


def write_runtime_instance(path: Path, port: int) -> None:
    """Atomically write runtime-instance.json with the bound loopback port."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": os.getpid(),
        "port": int(port),
        "url": f"http://127.0.0.1:{int(port)}/",
        "started_at": time.time(),
    }
    fd, tmp_name = tempfile.mkstemp(
        prefix=".runtime-instance-", suffix=".tmp", dir=str(path.parent)
    )
    stream = None
    try:
        stream = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        fd = -1
        with stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
        stream = None
        os.replace(tmp_name, path)
    finally:
        if stream is not None:
            stream.close()
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def remove_runtime_instance(path: Path) -> None:
    """Remove runtime-instance.json if it exists."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.warning("Could not remove %s", path, exc_info=True)


def probe_existing_instance(runtime_instance_path: Path) -> str | None:
    """Check if an existing instance is alive on /healthz; return its URL if so."""
    info = read_runtime_instance(runtime_instance_path)
    if info is None:
        return None
    port = int(info["port"])
    base_url = f"http://127.0.0.1:{port}"
    try:
        status_code, payload = _http_get_json(
            f"{base_url}/healthz",
            timeout=SINGLE_INSTANCE_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, urllib.error.URLError, ValueError):
        return None
    if status_code == 200 and isinstance(payload, dict) and payload.get("status") == "alive":
        return f"{base_url}/"
    return None


def open_browser_url(url: str) -> bool:
    """Open the given URL in the user's default browser."""
    try:
        if sys.platform == "win32" and hasattr(os, "startfile"):
            os.startfile(url)  # type: ignore[attr-defined]
            return True
    except OSError:
        log.warning("os.startfile failed for %s; falling back to webbrowser", url, exc_info=True)
    try:
        return bool(webbrowser.open(url))
    except Exception:
        log.warning("Failed to open browser URL %s", url, exc_info=True)
        return False


def open_directory(path: Path) -> None:
    """Open a directory in Windows Explorer."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32" and hasattr(os, "startfile"):
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            webbrowser.open(path.as_uri())
    except Exception:
        log.warning("Could not open directory %s", path, exc_info=True)


def configure_runtime_environment(
    dirs: dict[str, Path], bundle_root: Path
) -> None:
    """Set server environment variables BEFORE importing config/web_server."""
    os.environ["CS_SCOUT_HOST"] = "127.0.0.1"
    os.environ["CS_SCOUT_PORT"] = "0"
    os.environ["CS_SCOUT_LOCAL_MODE"] = "1"
    os.environ["CS_SCOUT_5E_AUTO_LAUNCH"] = "0"
    os.environ["CS_SCOUT_DEMO_DIR"] = str(dirs["demos"])
    os.environ["CS_SCOUT_OUTPUT_DIR"] = str(dirs["output"])
    os.environ["CS_SCOUT_LOCAL_DEMO_DIR"] = str(dirs["local_sessions"])
    os.environ["CS_SCOUT_PWA_DEMO_DIR"] = str(dirs["pwa_demos"])
    os.environ["CS_SCOUT_PWA_OUTPUT_DIR"] = str(dirs["pwa_output"])
    os.environ["CS_SCOUT_MAPS_DIR"] = str(bundle_root / "server" / "data" / "maps")
    os.environ["PYTHONUTF8"] = "1"


def verify_parser_runtime() -> None:
    """Verify demoparser2 and its hidden polars/pyarrow/pandas runtime chain."""
    import demoparser2
    import pandas
    import polars
    import pyarrow

    if not hasattr(demoparser2, "DemoParser"):
        raise RuntimeError("demoparser2.DemoParser is unavailable")
    table = pyarrow.table({"tick": [1, 2], "steamid": ["1", "2"]})
    frame = polars.from_arrow(table).to_pandas()
    if not isinstance(frame, pandas.DataFrame) or len(frame) != 2:
        raise RuntimeError("polars -> pandas conversion check failed")


def wait_for_ready(
    port: int,
    server_thread: threading.Thread,
    *,
    timeout_seconds: float = READINESS_TIMEOUT_SECONDS,
) -> bool:
    """Poll /readyz until status=='ready' or timeout/server exit."""
    deadline = time.monotonic() + timeout_seconds
    url = f"http://127.0.0.1:{int(port)}/readyz"
    while time.monotonic() < deadline:
        if not server_thread.is_alive():
            return False
        try:
            status_code, payload = _http_get_json(url, timeout=1.0)
            if (
                status_code == 200
                and isinstance(payload, dict)
                and payload.get("status") == "ready"
            ):
                return True
        except (OSError, urllib.error.URLError, ValueError):
            pass
        time.sleep(0.2)
    return False


def _stop_background_services(web_server_module) -> None:
    for attr in ("_pwa_service", "_fivee_service"):
        service = getattr(web_server_module, attr, None)
        if service is not None and hasattr(service, "stop"):
            try:
                service.stop()
            except Exception:
                log.warning("Could not stop %s cleanly", attr, exc_info=True)


def main() -> int:
    multiprocessing.freeze_support()
    headless = _is_truthy_env("CS_SCOUT_HEADLESS_SMOKE", False)
    bundle_root = resolve_bundle_root()
    _ensure_import_paths(bundle_root)

    try:
        local_state_dir = resolve_local_state_dir()
        dirs = ensure_state_directories(local_state_dir)
    except Exception as exc:
        show_message_box("CS-Scout 启动失败", str(exc), kind="error")
        return 1

    configure_logging(dirs["logs"])
    log.info("Starting CS-Scout launcher (frozen=%s, root=%s)", getattr(sys, "frozen", False), bundle_root)

    if sys.platform == "win32":
        try:
            privilege = get_privilege_state()
        except Exception as exc:
            log.exception("Failed to inspect Windows privilege state")
            show_message_box("CS-Scout 启动失败", f"无法检查当前 Windows 权限状态：{exc}", kind="error")
            return 1

        if privilege_requires_block(
            is_administrator=privilege.is_administrator,
            sid=privilege.sid,
            elevation_type=privilege.elevation_type,
        ):
            msg = (
                "请勿使用“以管理员身份运行”启动 CS-Scout。\n"
                "请关闭此窗口，直接双击 CS-Scout.exe 正常运行。"
            )
            log.error(
                "Blocked elevated start (sid=%s, elevation_type=%s)",
                privilege.sid,
                privilege.elevation_type,
            )
            show_message_box("CS-Scout 权限提示", msg, kind="warning")
            return 1

        if privilege.is_administrator:
            log.warning(
                "Running in always-administrator session (sid=%s, elevation_type=%s); data stays under %s",
                privilege.sid,
                privilege.elevation_type,
                local_state_dir,
            )
        user_sid = privilege.sid
    else:
        user_sid = str(os.getuid()) if hasattr(os, "getuid") else "user"

    runtime_instance_path = dirs["root"] / "runtime-instance.json"
    instance_id = os.environ.get("CS_SCOUT_INSTANCE_ID", "").strip()
    mutex = SingleInstanceMutex(user_sid, instance_id=instance_id)
    if not mutex.acquire():
        existing_url = probe_existing_instance(runtime_instance_path)
        if existing_url:
            log.info("Existing CS-Scout instance is alive at %s; opening browser", existing_url)
            if not headless:
                open_browser_url(existing_url)
            return 0
        log.warning("Single-instance mutex is held, but existing instance did not respond to /healthz")
        show_message_box(
            "CS-Scout 已在运行",
            "CS-Scout 已在当前账号下运行。\n如果未看到页面，请检查系统托盘图标或稍后重试。",
            kind="info",
        )
        return 1

    server = None
    tray = None
    server_stopped = threading.Event()
    shutdown_lock = threading.Lock()
    shutdown_called = False

    try:
        sufficient_disk, free_gb = check_disk_space(dirs["root"])
        if not sufficient_disk:
            msg = f"本机可用磁盘空间仅剩 {free_gb} GB，请至少清理出 9 GB 后再启动 CS-Scout。"
            log.error("Insufficient disk space: %s GB", free_gb)
            show_message_box("CS-Scout 磁盘空间不足", msg, kind="error")
            return 1
        if dirs["root"].exists() and shutil.disk_usage(dirs["root"]).free < RECOMMENDED_DISK_FREE_BYTES:
            log.warning("Available disk space is %s GB (< 16 GB recommended)", free_gb)

        configure_runtime_environment(dirs, bundle_root)

        if headless:
            try:
                verify_parser_runtime()
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException:
                log.exception("Headless smoke parser runtime check failed")
                return 1

        import config
        import local_demo_pipeline
        import web_server

        os.makedirs(config.OUTPUT_DIR, exist_ok=True)
        try:
            local_demo_pipeline.cleanup_expired_sessions(
                active_session_ids=web_server._active_local_session_ids()
            )
        except Exception:
            log.warning("Could not clean expired local demo sessions on startup", exc_info=True)

        server = web_server.make_server("127.0.0.1", 0, web_server.app, threaded=True)
        actual_port = int(server.server_port)
        app_url = f"http://127.0.0.1:{actual_port}/"

        with web_server._active_server_lock:
            web_server._active_server = server

        def _request_shutdown() -> None:
            nonlocal shutdown_called
            with shutdown_lock:
                if shutdown_called:
                    return
                shutdown_called = True
            _stop_background_services(web_server)
            try:
                server.shutdown()
            except Exception:
                log.warning("Could not shut down HTTP server cleanly", exc_info=True)
            if tray is not None:
                tray.stop()

        if not headless:
            try:
                from tray import TrayController
            except ImportError:
                from windows.tray import TrayController

            icon_path = bundle_root / "windows" / "cs-scout.ico"
            tray = TrayController(
                version=config.APP_VERSION,
                icon_path=icon_path if icon_path.is_file() else None,
                on_open=lambda: open_browser_url(app_url),
                on_open_logs=lambda: open_directory(dirs["logs"]),
                on_exit=_request_shutdown,
            )

        def _serve() -> None:
            try:
                server.serve_forever()
            except Exception:
                log.exception("HTTP server terminated unexpectedly")
            finally:
                with web_server._active_server_lock:
                    if web_server._active_server is server:
                        web_server._active_server = None
                try:
                    server.server_close()
                except Exception:
                    pass
                server_stopped.set()
                if tray is not None:
                    tray.stop()

        server_thread = threading.Thread(
            target=_serve, name="cs-scout-http", daemon=True
        )
        server_thread.start()

        write_runtime_instance(runtime_instance_path, actual_port)
        startup_info_path = os.environ.get("CS_SCOUT_STARTUP_INFO", "").strip()
        startup_token = os.environ.get("CS_SCOUT_STARTUP_TOKEN", "").strip()
        if startup_info_path:
            web_server._write_startup_info(startup_info_path, startup_token, actual_port)

        if not wait_for_ready(actual_port, server_thread):
            log.error("CS-Scout HTTP server failed readiness check on %s", app_url)
            _request_shutdown()
            server_thread.join(timeout=5.0)
            show_message_box(
                "CS-Scout 启动失败",
                "本地服务未能通过就绪检查，请查看日志目录中的 cs-scout.log。",
                kind="error",
            )
            return 1

        log.info("CS-Scout ready at %s (version=%s)", app_url, config.APP_VERSION)

        if headless:
            try:
                while not server_stopped.is_set():
                    server_stopped.wait(timeout=0.5)
            except KeyboardInterrupt:
                _request_shutdown()
            server_thread.join(timeout=5.0)
            return 0

        open_browser_url(app_url)
        if not server_stopped.is_set():
            assert tray is not None
            tray.run()

        _request_shutdown()
        server_thread.join(timeout=5.0)
        return 0
    finally:
        remove_runtime_instance(runtime_instance_path)
        mutex.release()


if __name__ == "__main__":
    raise SystemExit(main())
