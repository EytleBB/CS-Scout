"""
CSAI 2.0 Web Server — runs on VPS

Endpoints:
  POST /api/analyze          — start analysis: {usernames[], map, max_demos, mode, key}
  GET  /api/status           — poll progress
  GET  /api/maps             — available maps
  GET  /api/player/<domain>  — per-player replay JSON
  GET  /api/results          — saved summary
  GET  /output/<file>        — serve output JSON
  GET  /maps/<path>          — serve radar images
  GET  /icons/<path>         — serve bundled grenade SVG icons
  GET  /healthz              — liveness check
  GET  /readyz               — dependency/configuration readiness check
  GET  /                     — web UI
"""

import inspect
import os
import json
import ntpath
import shutil
import threading
import logging
import re
import hmac
import ipaddress
import tempfile
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from functools import partial
from threading import Event as ThreadEvent

import requests
from flask import Flask, Request, abort, render_template, request, jsonify, send_from_directory
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.serving import make_server

import pipeline
import api_client
import config
import local_demo_pipeline
import maps

_DEFAULT_MAX_CONTENT_LENGTH = 16 * 1024
_LOCAL_DEMO_MULTIPART_OVERHEAD_BYTES = 16 * 1024 * 1024
_LOCAL_DEMO_STREAM_CHUNK_BYTES = 1024 * 1024


class _Request(Request):
    """Preserve the strict 16 KiB body cap everywhere except multipart demo inspect."""

    @property
    def max_content_length(self):
        if self._max_content_length is not None:
            return self._max_content_length
        if (
            self.method == "POST"
            and self.path == "/api/local-demos/inspect"
            and (self.environ.get("CONTENT_TYPE") or "").strip().casefold().startswith(
                "multipart/form-data"
            )
        ):
            max_total = int(config.LOCAL_DEMO_MAX_TOTAL_BYTES)
            if max_total <= 0:
                return None
            return max_total + _LOCAL_DEMO_MULTIPART_OVERHEAD_BYTES
        return super().max_content_length

    @max_content_length.setter
    def max_content_length(self, value):
        self._max_content_length = value


app = Flask(
    __name__,
    template_folder=os.path.join(config.BASE_DIR, "templates"),
    static_folder=os.path.join(config.BASE_DIR, "static"),
)
app.request_class = _Request
app.config["MAX_CONTENT_LENGTH"] = _DEFAULT_MAX_CONTENT_LENGTH

ICONS_DIR = os.path.abspath(str(config.BUNDLE_ROOT / "radar" / "icons"))
GRENADE_ICON_FILES = frozenset({
    "smoke.svg", "flash.svg", "he.svg", "molotov.svg",
    "smokegrenade.svg", "flashbang.svg", "hegrenade.svg",
    "incgrenade.svg", "molotov_bottle.svg", "inferno.svg", "map_smoke.svg",
})
SAFE_DOMAIN_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
MAX_USERNAME_LENGTH = 64
CACHE_CONTROL_PATHS = frozenset({
    "/api/analyze", "/api/cancel", "/api/status", "/api/results",
    "/api/version", "/api/update-check",
    "/api/local/cache", "/api/local/cache/clear", "/api/local/shutdown",
    "/api/local-demos/inspect", "/api/local-demos/pick", "/api/local-demos/analyze",
    "/api/prep/current",
    "/api/pwa/status", "/api/pwa/config", "/api/pwa/analyze",
    "/api/pwa/pregame-map",
    "/api/pwa/manual/analyze",
    "/api/pwa/dll/select",
    "/api/pwa/auth/status", "/api/pwa/auth/qr/start",
    "/api/pwa/auth/cancel", "/api/pwa/auth/clear",
    "/api/5e/status", "/api/5e/config", "/api/5e/exe/select",
    "/api/5e/client/launch",
    "/api/5e/team", "/api/5e/analyze",
})
CACHE_CONTROL_PREFIXES = (
    "/api/player/",
    "/api/pwa/player/",
    "/api/local-demos/session/",
    "/output/",
)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

# An ownerless Perfect World analysis permanently blocks every later request
# with 409, so the ownership monitor must give the slot back even when the
# service never reports a terminal phase.
_PWA_MONITOR_TIMEOUT_S = 600.0

log = logging.getLogger("web")
logging.basicConfig(level=logging.INFO, format="[%(name)s] %(message)s")

# Global state
state = {
    "status": "idle",       # idle / running / cancelling / cancelled / done / error
    "platform": "fivee",
    "message": "",
    "progress": [],
    "results": [],
    "failed": [],
    "total_players": 0,
    "max_demos": 10,
    "map": "",
    "mode": "normal",
    "window_start_s": float(config.WINDOW_START_DEFAULT_S),
    "window_end_s": float(config.WINDOW_END_DEFAULT_S),
    "analysis_id": None,
}
state_lock = threading.RLock()
_analysis_counter = 0
_pwa_analysis_token = None
_analysis_cancel_event = None
_analysis_cancel_id = None
_active_local_session_id = None
_active_local_session_analysis_id = None

_pwa_service = None
_pwa_output_dir = None
_pwa_service_lock = threading.Lock()

_fivee_service = None
_fivee_service_lock = threading.Lock()
_active_server = None
_active_server_lock = threading.Lock()
_update_check_lock = threading.Lock()
_update_check_cache = {"checked_at": 0.0, "payload": None}
_UPDATE_CACHE_TTL_S = 600.0
_CACHE_FILE_EXTENSIONS = (".dem", ".zip", ".part", ".tmp")


def _parse_time_window(data):
    """Validate and normalize optional window_start_s / window_end_s from a JSON dict."""
    if not isinstance(data, dict):
        return config.normalize_time_window(None, None)
    return config.normalize_time_window(
        data.get("window_start_s"),
        data.get("window_end_s"),
    )


def _accepts_kwarg(fn, name):
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return name in sig.parameters


def _accepts_window_kwargs(fn):
    return _accepts_kwarg(fn, "window_start_s") and _accepts_kwarg(fn, "window_end_s")


def _begin_active_local_session_locked(session_id, analysis_id):
    global _active_local_session_id, _active_local_session_analysis_id
    _active_local_session_id = session_id
    _active_local_session_analysis_id = analysis_id


def _release_active_local_session(analysis_id):
    global _active_local_session_id, _active_local_session_analysis_id
    if analysis_id is None:
        return
    with state_lock:
        if _active_local_session_analysis_id == analysis_id:
            _active_local_session_id = None
            _active_local_session_analysis_id = None


def _active_local_session_ids():
    with state_lock:
        if _active_local_session_id:
            return (_active_local_session_id,)
        return ()


def _service_window_or_default(service):
    default_window = (
        float(config.WINDOW_START_DEFAULT_S),
        float(config.WINDOW_END_DEFAULT_S),
    )
    if service is None or not hasattr(service, "snapshot"):
        return default_window
    try:
        snap = service.snapshot()
        if isinstance(snap, dict) and (
            "window_start_s" in snap or "window_end_s" in snap
        ):
            return _parse_time_window(snap)
    except Exception:
        pass
    return default_window


def _claim_pwa_analysis_for_auto(service):
    """Reserve the shared analysis slot for a service-initiated Perfect World run."""
    token = _claim_pwa_analysis()
    if token is None:
        return False
    win_start, win_end = _service_window_or_default(service)
    with state_lock:
        state.update({
            "status": "idle",
            "platform": "perfectworld",
            "message": "",
            "progress": [],
            "results": [],
            "failed": [],
            "total_players": 0,
            "map": "",
            "mode": "normal",
            "window_start_s": win_start,
            "window_end_s": win_end,
            "analysis_id": None,
        })
    try:
        threading.Thread(
            target=_watch_pwa_analysis,
            args=(service, token),
            daemon=True,
        ).start()
    except Exception:
        log.exception("Could not start Perfect World auto-analysis ownership monitor")
        _release_pwa_analysis(token)
        return False
    return True


def _get_pwa_service(*, start=True):
    """Create the local Perfect World watcher only when that platform is used."""
    global _pwa_service, _pwa_output_dir
    with _pwa_service_lock:
        if _pwa_service is None:
            repository_root = str(Path(config.BASE_DIR).resolve().parent)
            if repository_root not in sys.path:
                sys.path.insert(0, repository_root)
            from perfectworld_experiment.pipeline import DEFAULT_OUTPUT_DIR
            from perfectworld_experiment.web_server import AutoScoutService

            default_depth = os.getenv("CS_SCOUT_PWA_MAX_DEMOS", "6")
            try:
                max_demos = max(1, min(10, int(default_depth)))
            except ValueError:
                max_demos = 6
            auto_analyze = config._boolean_env("CS_SCOUT_PWA_AUTO_ANALYZE", False)
            verify_only = config._boolean_env(
                "CS_SCOUT_PWA_VERIFY_DOWNLOAD_ONLY", False
            )
            service_ref = []
            service_instance = AutoScoutService(
                max_demos=max_demos,
                auto_analyze=auto_analyze,
                verify_only=verify_only,
                claim_analysis_slot=lambda: _claim_pwa_analysis_for_auto(service_ref[0]),
            )
            service_ref.append(service_instance)
            _pwa_service = service_instance
            _pwa_output_dir = str(DEFAULT_OUTPUT_DIR)
        service = _pwa_service
    if start:
        service.start()
    return service


def _trigger_fivee_auto_analysis(service):
    """Start the shared 5E pipeline when automatic analysis triggers on match-found."""
    body, status_code = _start_fivee_analysis_job(service)
    if status_code != 200:
        log.info(
            "5E auto-analyze skipped (%s): %s",
            status_code,
            body.get("error") if isinstance(body, dict) else body,
        )
        return False
    return True


def _get_fivee_service(*, start=True):
    """Create the local 5E CDP watcher only for the desktop workflow."""
    global _fivee_service
    with _fivee_service_lock:
        if _fivee_service is None:
            from fivee_monitor import FiveEAutoScoutService

            default_depth = os.getenv("CS_SCOUT_5E_MAX_DEMOS", "6")
            try:
                max_demos = max(1, min(10, int(default_depth)))
            except ValueError:
                max_demos = 6
            auto_analyze = config._boolean_env("CS_SCOUT_5E_AUTO_ANALYZE", False)
            _fivee_service = FiveEAutoScoutService(
                max_demos=max_demos,
                auto_analyze=auto_analyze,
                on_auto_analyze=_trigger_fivee_auto_analysis,
            )
        service = _fivee_service
    if start:
        service.start()
    return service


def _next_analysis_id_locked():
    global _analysis_counter
    _analysis_counter += 1
    return _analysis_counter


def _claim_pwa_analysis():
    global _pwa_analysis_token
    with state_lock:
        if state.get("status") in {"running", "cancelling"} or _pwa_analysis_token is not None:
            return None
        token = _next_analysis_id_locked()
        _pwa_analysis_token = token
        return token


def _release_pwa_analysis(token):
    global _pwa_analysis_token
    with state_lock:
        if _pwa_analysis_token == token:
            _pwa_analysis_token = None


def _analysis_activity_locked():
    if _pwa_analysis_token is not None:
        return True, "perfectworld"
    if state.get("status") in {"running", "cancelling"}:
        return True, str(state.get("platform") or "fivee")
    return False, None


def _watch_pwa_analysis(service, token, *, timeout_s=None):
    """Hold the analysis slot until the service leaves its busy phases."""
    if timeout_s is None:
        timeout_s = _PWA_MONITOR_TIMEOUT_S
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    try:
        while True:
            snapshot = service.snapshot()
            if snapshot.get("phase") not in {"queued", "analyzing", "cancelling"}:
                return
            if time.monotonic() >= deadline:
                log.warning(
                    "Perfect World analysis ownership monitor timed out after %.0fs",
                    timeout_s,
                )
                return
            threading.Event().wait(0.5)
    except Exception:
        log.exception("Could not monitor Perfect World analysis ownership")
    finally:
        _release_pwa_analysis(token)


def _begin_analysis_cancel_locked(analysis_id):
    global _analysis_cancel_event, _analysis_cancel_id
    _analysis_cancel_event = ThreadEvent()
    _analysis_cancel_id = analysis_id
    return _analysis_cancel_event


def _release_analysis_cancel(analysis_id):
    global _analysis_cancel_event, _analysis_cancel_id
    if analysis_id is None:
        return
    with state_lock:
        if _analysis_cancel_id == analysis_id:
            _analysis_cancel_event = None
            _analysis_cancel_id = None


def _must_not_cache(path):
    return path in CACHE_CONTROL_PATHS or path.startswith(CACHE_CONTROL_PREFIXES)


def _bearer_key():
    """Return the Bearer credential, or None when the header is absent/malformed."""
    authorization = request.headers.get("Authorization", "")
    if not authorization:
        return None
    scheme, separator, credential = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer":
        return None
    credential = credential.strip()
    return credential or None


def _require_access_key(data=None, allow_body_key=False):
    """Authenticate a sensitive request without leaking the configured key."""
    if _local_analysis_allowed():
        return None
    if not config.SECRET_KEY:
        return jsonify({
            "error": "Service access is disabled until CS_SCOUT_SECRET_KEY is configured"
        }), 503

    authorization_present = bool(request.headers.get("Authorization", ""))
    supplied_key = _bearer_key()
    body_key_present = False
    if supplied_key is None and not authorization_present and allow_body_key:
        body_key_present = isinstance(data, dict) and "key" in data
        candidate = data.get("key", "") if isinstance(data, dict) else ""
        supplied_key = candidate if isinstance(candidate, str) else ""

    # compare_digest is deliberately called even for a missing credential.
    valid = hmac.compare_digest(supplied_key or "", config.SECRET_KEY)
    if valid:
        return None

    credential_present = authorization_present or body_key_present
    response = jsonify({
        "error": "Invalid key" if credential_present else "Access key required"
    })
    status = 403 if credential_present else 401
    if status == 401:
        response.headers["WWW-Authenticate"] = 'Bearer realm="CS-Scout"'
    return response, status


def _loopback_local_mode_enabled():
    return config.LOCAL_MODE and config.HOST in LOOPBACK_HOSTS


def _local_analysis_allowed():
    """Allow keyless analysis only for the explicit loopback-only local mode."""
    if not _loopback_local_mode_enabled():
        return False
    try:
        return ipaddress.ip_address(request.remote_addr or "").is_loopback
    except ValueError:
        return False


def _directory_is_writable(path):
    """Create a directory if needed and perform a self-cleaning write probe."""
    try:
        os.makedirs(path, exist_ok=True)
        with tempfile.TemporaryFile(dir=path) as probe:
            probe.write(b"ready")
            probe.flush()
        return True
    except (OSError, ValueError):
        return False


@app.after_request
def prevent_sensitive_response_caching(response):
    if _must_not_cache(request.path):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    return response


@app.errorhandler(413)
def handle_request_entity_too_large(_exc):
    response = jsonify({"error": "上传文件体积超过限制"})
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response, 413


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template(
        "index.html",
        local_mode=_loopback_local_mode_enabled(),
        app_version=config.APP_VERSION,
    )


_SEMVER_RE = re.compile(
    r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)


def _parse_semver(raw):
    text = str(raw or "").strip()
    match = _SEMVER_RE.fullmatch(text)
    if not match:
        return None
    core = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    pre_raw = match.group(4)
    if not pre_raw:
        return core, ()
    parts = []
    for part in pre_raw.split("."):
        if part.isdigit():
            parts.append((0, int(part), ""))
        else:
            parts.append((1, 0, part.casefold()))
    return core, tuple(parts)


def _is_newer_version(latest, current):
    parsed_latest = _parse_semver(latest)
    parsed_current = _parse_semver(current)
    if parsed_latest is None or parsed_current is None:
        return False
    latest_core, latest_pre = parsed_latest
    current_core, current_pre = parsed_current
    if latest_core != current_core:
        return latest_core > current_core
    # A stable release (empty prerelease) is newer than any prerelease of the same core.
    if not latest_pre and current_pre:
        return True
    if latest_pre and not current_pre:
        return False
    return latest_pre > current_pre


def _pwa_demo_dir_path():
    raw = os.getenv("CS_SCOUT_PWA_DEMO_DIR", "").strip()
    if raw:
        return os.path.abspath(os.path.expanduser(raw))
    return str(Path(config.BASE_DIR).resolve().parent / "perfectworld_experiment" / "demos")


def _unique_cache_dirs():
    seen = set()
    dirs = []
    for candidate in (config.DEMO_DIR, _pwa_demo_dir_path(), config.LOCAL_DEMO_DIR):
        if not candidate:
            continue
        real = os.path.realpath(candidate)
        if real not in seen:
            seen.add(real)
            dirs.append(candidate)
    return dirs


def _collect_cache_files(root_dir, *, include_index=False):
    if not root_dir or not os.path.isdir(root_dir) or os.path.islink(root_dir):
        return []
    root_real = os.path.realpath(root_dir)
    matches = []
    for dirpath, dirnames, filenames in os.walk(root_real, followlinks=False):
        dirnames[:] = [
            name for name in dirnames
            if not os.path.islink(os.path.join(dirpath, name))
        ]
        for filename in filenames:
            full_path = os.path.join(dirpath, filename)
            if os.path.islink(full_path):
                continue
            entry_real = os.path.realpath(full_path)
            try:
                if os.path.commonpath((root_real, entry_real)) != root_real:
                    continue
            except ValueError:
                continue
            lower = filename.casefold()
            is_cache_file = lower.endswith(_CACHE_FILE_EXTENSIONS) or (
                include_index and filename == ".demo_index.json"
            )
            if not is_cache_file:
                continue
            try:
                size = os.path.getsize(entry_real)
            except OSError:
                continue
            matches.append((entry_real, max(0, int(size))))
    return matches


def _free_bytes_for_path(path):
    probe = path
    while probe and not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    try:
        return int(shutil.disk_usage(probe or config.BASE_DIR).free)
    except OSError:
        return 0


def _demo_cache_summary():
    total_bytes = 0
    file_count = 0
    for directory in _unique_cache_dirs():
        for _path, size in _collect_cache_files(directory, include_index=False):
            total_bytes += size
            file_count += 1
    return {
        "demo_bytes": total_bytes,
        "file_count": file_count,
        "free_bytes": _free_bytes_for_path(config.DEMO_DIR),
    }


def _normalize_priority_players(raw):
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("priority_players must be a list")
    cleaned = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("priority_players entries must be strings")
        value = item.strip()
        if not value:
            continue
        if len(value) > 128:
            raise ValueError("priority_players entry is too long")
        key = value.casefold()
        if key not in seen:
            seen.add(key)
            cleaned.append(value)
        if len(cleaned) >= 5:
            break
    return cleaned


def _compute_5e_priorities(usernames, player_hints, priority_players):
    if not priority_players:
        return None
    wanted = {str(item).strip().casefold() for item in priority_players if str(item).strip()}
    if not wanted:
        return None
    hints = list(player_hints) if isinstance(player_hints, (list, tuple)) else []
    scores = []
    for index, username in enumerate(usernames):
        hint = hints[index] if index < len(hints) and isinstance(hints[index], dict) else {}
        candidates = {
            str(username or "").strip().casefold(),
            str(hint.get("username") or "").strip().casefold(),
            str(hint.get("steamid") or "").strip().casefold(),
            str(hint.get("domain") or "").strip().casefold(),
        }
        candidates.discard("")
        scores.append(100.0 if candidates & wanted else 0.0)
    return scores if any(score > 0 for score in scores) else None


@app.route("/api/version")
def api_version():
    return jsonify({
        "version": config.APP_VERSION,
        "repo": config.GITHUB_REPO,
        "releases_url": f"https://github.com/{config.GITHUB_REPO}/releases",
    })


@app.route("/api/update-check")
def api_update_check():
    if not _pwa_request_is_local():
        abort(404)
    force = request.args.get("force") in {"1", "true", "yes"}
    releases_url = f"https://github.com/{config.GITHUB_REPO}/releases"
    now = time.monotonic()
    with _update_check_lock:
        cached_payload = _update_check_cache.get("payload")
        checked_at = float(_update_check_cache.get("checked_at") or 0.0)
        if (
            not force
            and isinstance(cached_payload, dict)
            and (now - checked_at) < _UPDATE_CACHE_TTL_S
        ):
            return jsonify(cached_payload)

    api_url = f"https://api.github.com/repos/{config.GITHUB_REPO}/releases/latest"
    try:
        response = requests.get(
            api_url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"CS-Scout/{config.APP_VERSION}",
            },
            timeout=4.0,
        )
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}")
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("Invalid GitHub release payload")
        tag = str(body.get("tag_name") or "").strip()
        latest = tag[1:] if tag.startswith(("v", "V")) else tag
        html_url = str(body.get("html_url") or releases_url).strip() or releases_url
        if not html_url.startswith("https://github.com/"):
            html_url = releases_url
        payload = {
            "checked": True,
            "current": config.APP_VERSION,
            "latest": latest or config.APP_VERSION,
            "has_update": _is_newer_version(latest, config.APP_VERSION),
            "releases_url": html_url,
        }
        with _update_check_lock:
            _update_check_cache["checked_at"] = now
            _update_check_cache["payload"] = payload
        return jsonify(payload)
    except Exception:
        return jsonify({
            "checked": False,
            "current": config.APP_VERSION,
            "has_update": False,
            "releases_url": releases_url,
            "error": "暂时无法连接更新服务器，请稍后再试",
        })


@app.route("/api/local/cache")
def api_local_cache():
    if not _pwa_request_is_local():
        abort(404)
    with state_lock:
        busy, _owner = _analysis_activity_locked()
    summary = _demo_cache_summary()
    summary["busy"] = busy
    return jsonify(summary)


@app.route("/api/local/cache/clear", methods=["POST"])
def api_local_cache_clear():
    if not _pwa_request_is_local():
        abort(404)
    if request.headers.get("X-CS-Scout-Request") != "1":
        return jsonify({"error": "Missing local request marker"}), 403
    with state_lock:
        busy, _owner = _analysis_activity_locked()
        if busy:
            return jsonify({"error": "正在分析中，请等分析结束或取消后再清理缓存"}), 409

    cleared_files = 0
    freed_bytes = 0
    local_demo_real = (
        os.path.realpath(config.LOCAL_DEMO_DIR)
        if config.LOCAL_DEMO_DIR and os.path.isdir(config.LOCAL_DEMO_DIR) and not os.path.islink(config.LOCAL_DEMO_DIR)
        else None
    )
    for directory in _unique_cache_dirs():
        root_real = os.path.realpath(directory) if os.path.isdir(directory) else None
        for file_path, size in _collect_cache_files(directory, include_index=True):
            try:
                os.unlink(file_path)
                cleared_files += 1
                if not file_path.endswith(".demo_index.json"):
                    freed_bytes += size
            except OSError:
                log.warning("Could not delete cached demo file %s", file_path, exc_info=True)
        if local_demo_real and root_real == local_demo_real:
            for entry in os.listdir(root_real):
                if not local_demo_pipeline.SESSION_ID_RE.fullmatch(entry):
                    continue
                session_dir = os.path.join(root_real, entry)
                if os.path.islink(session_dir) or not os.path.isdir(session_dir):
                    continue
                manifest_path = os.path.join(session_dir, "manifest.json")
                if os.path.isfile(manifest_path) and not os.path.islink(manifest_path):
                    try:
                        os.unlink(manifest_path)
                    except OSError:
                        log.warning(
                            "Could not delete local demo manifest %s",
                            manifest_path,
                            exc_info=True,
                        )
        if root_real and os.path.isdir(root_real):
            for dirpath, _dirnames, _filenames in os.walk(root_real, topdown=False, followlinks=False):
                if os.path.realpath(dirpath) == root_real:
                    continue
                try:
                    if not os.listdir(dirpath):
                        os.rmdir(dirpath)
                except OSError:
                    pass

    with pipeline._dem_index_lock:
        pipeline._dem_index.clear()
        pipeline._dem_index_ready = False

    summary = _demo_cache_summary()
    return jsonify({
        "cleared_files": cleared_files,
        "freed_bytes": freed_bytes,
        "remaining_bytes": summary["demo_bytes"],
        "free_bytes": summary["free_bytes"],
    })


@app.route("/api/local/shutdown", methods=["POST"])
def api_local_shutdown():
    if not _pwa_request_is_local():
        abort(404)
    if request.headers.get("X-CS-Scout-Request") != "1":
        return jsonify({"error": "Missing local request marker"}), 403
    with state_lock:
        busy, _owner = _analysis_activity_locked()
        if busy:
            return jsonify({"error": "当前有分析任务正在运行，请先取消后再退出"}), 409

    for service in (_pwa_service, _fivee_service):
        if service is not None and hasattr(service, "stop"):
            try:
                service.stop()
            except Exception:
                log.warning("Could not stop background service cleanly", exc_info=True)

    with _active_server_lock:
        server = _active_server
    if server is not None:
        def _stop_http_server():
            time.sleep(0.15)
            try:
                server.shutdown()
            except Exception:
                log.warning("Could not shut down local HTTP server cleanly", exc_info=True)

        threading.Thread(target=_stop_http_server, daemon=True).start()
    return jsonify({"status": "shutting_down"}), 200


@app.route("/healthz")
def healthz():
    return jsonify({"status": "alive"})


@app.route("/readyz")
def readyz():
    try:
        maps_ready = bool(maps.available_maps())
    except Exception:
        log.exception("Readiness map check failed")
        maps_ready = False
    checks = {
        "secret_configured": bool(config.SECRET_KEY) or _loopback_local_mode_enabled(),
        "maps_available": maps_ready,
        "output_writable": _directory_is_writable(config.OUTPUT_DIR),
        "demo_cache_writable": _directory_is_writable(config.DEMO_DIR),
    }
    response = jsonify({
        "status": "ready" if all(checks.values()) else "not_ready",
        "checks": checks,
    })
    response.headers["Cache-Control"] = "no-store"
    return response, 200 if all(checks.values()) else 503


@app.route("/api/analyze", methods=["POST"])
def api_analyze():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    auth_error = _require_access_key(data, allow_body_key=True)
    if auth_error:
        return auth_error

    raw_usernames = data.get("usernames", [])
    if not isinstance(raw_usernames, list):
        return jsonify({"error": "Usernames must be a list"}), 400
    if len(raw_usernames) > 5:
        return jsonify({"error": "Maximum 5 players"}), 400
    usernames = []
    for value in raw_usernames:
        if not isinstance(value, str) or not value.strip():
            return jsonify({"error": "Each username must be a non-empty string"}), 400
        username = value.strip()
        if len(username) > MAX_USERNAME_LENGTH:
            return jsonify({
                "error": f"Each username must be at most {MAX_USERNAME_LENGTH} characters"
            }), 400
        if username not in usernames:
            usernames.append(username)
    if not usernames:
        return jsonify({"error": "No usernames provided"}), 400

    map_value = data.get("map", "")
    map_name = map_value.strip() if isinstance(map_value, str) else ""
    if not map_name:
        return jsonify({"error": "No map selected"}), 400
    if map_name not in maps.available_maps():
        return jsonify({"error": f"Unknown map: {map_name}"}), 400

    raw_max_demos = data.get("max_demos", 10)
    if isinstance(raw_max_demos, bool):
        return jsonify({"error": "max_demos must be an integer"}), 400
    try:
        max_demos = int(raw_max_demos)
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "max_demos must be an integer"}), 400
    max_demos = max(1, min(10, max_demos))

    mode = data.get("mode", "normal")
    if not isinstance(mode, str) or mode not in {"normal", "fast"}:
        return jsonify({"error": "mode must be 'normal' or 'fast'"}), 400

    try:
        window_start_s, window_end_s = _parse_time_window(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    with state_lock:
        if state["status"] in {"running", "cancelling"} or _pwa_analysis_token is not None:
            return jsonify({"error": "Analysis already running"}), 409
        mode_label = "快速" if mode == "fast" else "普通"
        analysis_id = _next_analysis_id_locked()
        cancel_event = _begin_analysis_cancel_locked(analysis_id)
        state.update({"status":"running","platform":"fivee","message":f"开始{mode_label}分析...","progress":[],
                      "results":[],"failed":[],"total_players":len(usernames),
                      "max_demos":max_demos,"map":map_name,"mode":mode,
                      "window_start_s":window_start_s,"window_end_s":window_end_s,
                      "analysis_id":analysis_id})
        try:
            worker = threading.Thread(
                target=partial(
                    _run_analysis,
                    cancel_event=cancel_event,
                    analysis_id=analysis_id,
                    window_start_s=window_start_s,
                    window_end_s=window_end_s,
                ),
                args=(usernames, map_name, max_demos, mode),
                daemon=True,
            )
            # Starting while holding state_lock closes the small race in which
            # a second request could be accepted after a failed Thread.start().
            worker.start()
        except Exception:
            log.exception("Could not start analysis worker")
            state.update({
                "status": "error",
                "message": "无法启动分析任务，请重试",
                "progress": [],
                "results": [],
                "failed": [],
            })
            _release_analysis_cancel(analysis_id)
            return jsonify({"error": "Unable to start analysis worker"}), 503
    return jsonify({"status":"started","count":len(usernames),"mode":mode})


@app.route("/api/cancel", methods=["POST"])
def api_cancel():
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    auth_error = _require_access_key(data, allow_body_key=True)
    if auth_error:
        return auth_error

    with state_lock:
        pwa_active = _pwa_analysis_token is not None
        cancel_event = _analysis_cancel_event
        core_active = state.get("status") in {"running", "cancelling"}

    if pwa_active:
        cancelled = _get_pwa_service(start=False).cancel_analysis()
        if cancelled.get("accepted"):
            return jsonify({"status": "cancelling", "platform": "perfectworld"}), 202
        return jsonify({"error": "Analysis is no longer running"}), 409

    if not core_active or cancel_event is None:
        return jsonify({"error": "No analysis is running"}), 409

    with state_lock:
        # Re-check after authentication/service lookup so a completed task is
        # never changed back into a cancelling state.
        if (
            state.get("status") not in {"running", "cancelling"}
            or cancel_event is not _analysis_cancel_event
        ):
            return jsonify({"error": "Analysis is no longer running"}), 409
        cancel_event.set()
        state["status"] = "cancelling"
        state["message"] = "正在取消分析…"
        platform = str(state.get("platform") or "fivee")
    return jsonify({"status": "cancelling", "platform": platform}), 202


@app.route("/api/maps")
def api_maps():
    return jsonify({"maps": maps.available_maps()})


def _pwa_request_is_local():
    """Desktop platform state must never be exposed by the hosted service."""
    if not (config.LOCAL_MODE and config.HOST in LOOPBACK_HOSTS):
        return False
    try:
        return ipaddress.ip_address(request.remote_addr or "").is_loopback
    except ValueError:
        return False


@app.route("/api/5e/config", methods=["POST"])
def api_fivee_config():
    if not _pwa_request_is_local():
        abort(404)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    raw_max_demos = data.get("max_demos", 6)
    if isinstance(raw_max_demos, bool):
        return jsonify({"error": "max_demos must be an integer"}), 400
    try:
        max_demos = max(1, min(10, int(raw_max_demos)))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "max_demos must be an integer"}), 400
    mode = data.get("mode", "normal")
    if not isinstance(mode, str) or mode not in {"normal", "fast"}:
        return jsonify({"error": "mode must be 'normal' or 'fast'"}), 400
    config_kwargs = {"max_demos": max_demos, "mode": mode}
    if "auto_analyze" in data:
        if not isinstance(data["auto_analyze"], bool):
            return jsonify({"error": "auto_analyze must be a boolean"}), 400
        config_kwargs["auto_analyze"] = data["auto_analyze"]
    if "retry_launch" in data:
        if not isinstance(data["retry_launch"], bool):
            return jsonify({"error": "retry_launch must be a boolean"}), 400
        config_kwargs["retry_launch"] = data["retry_launch"]
    if "window_start_s" in data or "window_end_s" in data:
        try:
            win_start, win_end = _parse_time_window(data)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        config_kwargs["window_start_s"] = win_start
        config_kwargs["window_end_s"] = win_end
    service = _get_fivee_service(start=False)
    if "retry_launch" not in config_kwargs and _accepts_kwarg(
        service.configure, "retry_launch"
    ):
        config_kwargs["retry_launch"] = False
    configured = service.configure(**config_kwargs)
    service.start()
    return jsonify(configured), 409 if configured["busy"] else 200


@app.route("/api/5e/status")
def api_fivee_status():
    if not _pwa_request_is_local():
        abort(404)
    service = _get_fivee_service(start=False)
    snapshot = service.snapshot()
    prep = snapshot.get("prep")
    if isinstance(prep, dict):
        updated_at = snapshot.get("updated_at")
        recent_update = (
            isinstance(updated_at, (int, float))
            and (time.time() - float(updated_at)) <= 600.0
        )
        snapshot["prep"] = {
            **prep,
            "fresh": bool(
                snapshot.get("cdp_listening")
                or (prep.get("available") and recent_update)
            ),
        }
    with state_lock:
        busy, owner_platform = _analysis_activity_locked()
        snapshot["analysis_busy"] = busy
        snapshot["analysis_platform"] = owner_platform
        include_analysis = (
            state.get("platform") == "fivee"
            and state.get("status") in {
                "running", "cancelling", "done", "error", "cancelled"
            }
        )
        if include_analysis:
            snapshot["analysis"] = {
                **state,
                "progress": list(state.get("progress", [])),
                "results": list(state.get("results", [])),
                "failed": list(state.get("failed", [])),
            }
    return jsonify(snapshot)


@app.route("/api/5e/exe/select", methods=["POST"])
def api_fivee_select_executable():
    if not _pwa_request_is_local():
        abort(404)
    if request.headers.get("X-CS-Scout-Request") != "1":
        return jsonify({"error": "Missing local request marker"}), 403
    with state_lock:
        busy, _owner_platform = _analysis_activity_locked()
    if busy:
        return jsonify({"error": "Analysis already running"}), 409
    service = _get_fivee_service(start=False)
    selected = service.choose_executable()
    service.start()
    if not selected.get("cancelled") and not selected.get("selected"):
        return jsonify(selected), 409
    return jsonify(selected)


@app.route("/api/5e/client/launch", methods=["POST"])
def api_fivee_client_launch():
    if not _pwa_request_is_local():
        abort(404)
    if request.headers.get("X-CS-Scout-Request") != "1":
        return jsonify({"error": "Missing local request marker"}), 403

    raw_body = request.get_data(cache=True)
    if raw_body:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Request body must be a JSON object"}), 400
    else:
        data = {}

    action = data.get("action", "launch")
    if not isinstance(action, str) or action not in {"launch", "restart"}:
        return jsonify({"error": "action must be 'launch' or 'restart'"}), 400

    with state_lock:
        busy, _owner_platform = _analysis_activity_locked()
    if busy:
        return jsonify({
            "accepted": False,
            "code": "busy",
            "error": "分析进行中，请稍后再操作 5E",
            "message": "分析进行中，请稍后再操作 5E",
        }), 409

    service = _get_fivee_service(start=False)
    result = service.request_client_launch(restart=(action == "restart"))
    service.start()
    return jsonify(result), 200 if result.get("accepted") else 409


@app.route("/api/5e/team", methods=["POST"])
def api_fivee_team():
    if not _pwa_request_is_local():
        abort(404)
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("team") not in {"t1", "t2"}:
        return jsonify({"error": "team must be 't1' or 't2'"}), 400
    selected = _get_fivee_service(start=False).select_own_team(data["team"])
    return jsonify(selected), 200 if selected["accepted"] else 409


def _parse_optional_target_usernames(data):
    """Validate optional ``usernames`` (1..5 non-empty strings) for targeted retry."""
    if "usernames" not in data:
        return None
    raw_usernames = data.get("usernames")
    if not isinstance(raw_usernames, list):
        raise ValueError("usernames must be a list")
    if not raw_usernames:
        raise ValueError("No usernames provided")
    if len(raw_usernames) > 5:
        raise ValueError("Maximum 5 players")
    usernames = []
    for value in raw_usernames:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Each username must be a non-empty string")
        username = value.strip()
        if len(username) > MAX_USERNAME_LENGTH:
            raise ValueError(
                f"Each username must be at most {MAX_USERNAME_LENGTH} characters"
            )
        if username not in usernames:
            usernames.append(username)
    return usernames


def _start_fivee_analysis_job(
    service,
    *,
    map_override="",
    priority_players=None,
    window_override=None,
    target_usernames=None,
):
    """Start the shared 5E pipeline for a confirmed automatic roster."""
    payload_kwargs = {"map_override": map_override.strip()}
    accepts_target = _accepts_kwarg(service.analysis_payload, "target_usernames")
    if target_usernames is not None and accepts_target:
        payload_kwargs["target_usernames"] = target_usernames
    payload = service.analysis_payload(**payload_kwargs)
    if payload is None:
        return {"error": "Detected 5E roster is not ready"}, 409
    if target_usernames is not None and not accepts_target:
        wanted = {item.casefold() for item in target_usernames}
        orig_usernames = list(payload.get("usernames") or [])
        orig_hints = list(payload.get("player_hints") or [])
        kept_indices = []
        for idx, uname in enumerate(orig_usernames):
            hint = (
                orig_hints[idx]
                if idx < len(orig_hints) and isinstance(orig_hints[idx], dict)
                else {}
            )
            candidates = {
                str(uname or "").strip().casefold(),
                str(hint.get("username") or "").strip().casefold(),
                str(hint.get("domain") or "").strip().casefold(),
                str(hint.get("steamid") or "").strip().casefold(),
            }
            candidates.discard("")
            if candidates & wanted:
                kept_indices.append(idx)
        if not kept_indices:
            return {"error": "Detected 5E roster is not ready"}, 409
        payload = {
            **payload,
            "usernames": [orig_usernames[i] for i in kept_indices],
            "player_hints": [
                orig_hints[i] for i in kept_indices if i < len(orig_hints)
            ],
        }
    if payload["map"] not in maps.available_maps():
        return {"error": f"Unknown map: {payload['map']}"}, 400

    if window_override is not None:
        window_start_s, window_end_s = window_override
    else:
        try:
            window_start_s, window_end_s = _parse_time_window(payload)
        except ValueError as exc:
            return {"error": str(exc)}, 400

    usernames = list(payload["usernames"])
    player_hints = list(payload["player_hints"])
    mode = payload["mode"]
    max_demos = payload["max_demos"]
    player_priorities = _compute_5e_priorities(usernames, player_hints, priority_players)
    if mode != "fast" and player_priorities:
        ordered = sorted(
            range(len(usernames)),
            key=lambda idx: -player_priorities[idx],
        )
        usernames = [usernames[idx] for idx in ordered]
        if len(player_hints) == len(ordered):
            player_hints = [player_hints[idx] for idx in ordered]
        player_priorities = None
    with state_lock:
        if state["status"] in {"running", "cancelling"} or _pwa_analysis_token is not None:
            return {"error": "Analysis already running"}, 409
        mode_label = "快速" if mode == "fast" else "普通"
        analysis_id = _next_analysis_id_locked()
        cancel_event = _begin_analysis_cancel_locked(analysis_id)
        state.update({
            "status": "running",
            "platform": "fivee",
            "message": f"开始{mode_label}分析...",
            "progress": [],
            "results": [],
            "failed": [],
            "total_players": len(usernames),
            "max_demos": max_demos,
            "map": payload["map"],
            "mode": mode,
            "window_start_s": window_start_s,
            "window_end_s": window_end_s,
            "analysis_id": analysis_id,
        })
        try:
            if hasattr(service, "apply_selected_map"):
                service.apply_selected_map(payload["map"])
            service.mark_analysis_started(analysis_id)
            worker_kwargs = {}
            if player_priorities:
                worker_kwargs["player_priorities"] = player_priorities
            is_default_window = (
                window_start_s == float(config.WINDOW_START_DEFAULT_S)
                and window_end_s == float(config.WINDOW_END_DEFAULT_S)
            )
            if not is_default_window:
                worker_kwargs["window_start_s"] = window_start_s
                worker_kwargs["window_end_s"] = window_end_s
            worker_target = (
                partial(_run_fivee_analysis, **worker_kwargs)
                if worker_kwargs
                else _run_fivee_analysis
            )
            worker = threading.Thread(
                target=worker_target,
                args=(
                    usernames, payload["map"], max_demos, mode,
                    player_hints, service, cancel_event, analysis_id,
                ),
                daemon=True,
            )
            worker.start()
        except Exception:
            log.exception("Could not start automatic 5E analysis worker")
            state.update({
                "status": "error",
                "message": "无法启动分析任务，请重试",
                "progress": [],
                "results": [],
                "failed": [],
            })
            service.mark_analysis_start_failed()
            _release_analysis_cancel(analysis_id)
            return {"error": "Unable to start analysis worker"}, 503
    return {"status": "started", "count": len(usernames), "mode": mode}, 200


@app.route("/api/5e/analyze", methods=["POST"])
def api_fivee_analyze():
    if not _pwa_request_is_local():
        abort(404)
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    map_override = data.get("map", "")
    if not isinstance(map_override, str):
        return jsonify({"error": "map must be a string"}), 400
    try:
        priority_players = _normalize_priority_players(data.get("priority_players"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        target_usernames = _parse_optional_target_usernames(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    window_override = None
    if "window_start_s" in data or "window_end_s" in data:
        try:
            window_override = _parse_time_window(data)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    service = _get_fivee_service(start=False)
    body, status_code = _start_fivee_analysis_job(
        service,
        map_override=map_override,
        priority_players=priority_players,
        window_override=window_override,
        target_usernames=target_usernames,
    )
    return jsonify(body), status_code


@app.route("/api/pwa/config", methods=["POST"])
def api_pwa_config():
    if not _pwa_request_is_local():
        abort(404)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    raw_max_demos = data.get("max_demos", 6)
    if isinstance(raw_max_demos, bool):
        return jsonify({"error": "max_demos must be an integer"}), 400
    try:
        max_demos = int(raw_max_demos)
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "max_demos must be an integer"}), 400
    max_demos = max(1, min(10, max_demos))
    config_kwargs = {"max_demos": max_demos}
    if "auto_analyze" in data:
        if not isinstance(data["auto_analyze"], bool):
            return jsonify({"error": "auto_analyze must be a boolean"}), 400
        config_kwargs["auto_analyze"] = data["auto_analyze"]
    if "verify_only" in data:
        if not isinstance(data["verify_only"], bool):
            return jsonify({"error": "verify_only must be a boolean"}), 400
        config_kwargs["verify_only"] = data["verify_only"]
    if "window_start_s" in data or "window_end_s" in data:
        try:
            win_start, win_end = _parse_time_window(data)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        config_kwargs["window_start_s"] = win_start
        config_kwargs["window_end_s"] = win_end
    service = _get_pwa_service(start=False)
    configured = service.configure(**config_kwargs)
    service.start()
    return jsonify(configured), 409 if configured["busy"] else 200


@app.route("/api/pwa/pregame-map", methods=["POST"])
def api_pwa_pregame_map():
    if not _pwa_request_is_local():
        abort(404)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    raw_map = data.get("map", "")
    if not isinstance(raw_map, str):
        return jsonify({"error": "map must be a string"}), 400
    start = data.get("start", True)
    if not isinstance(start, bool):
        return jsonify({"error": "start must be a boolean"}), 400
    service = _get_pwa_service(start=False)
    body, status_code = service.choose_pregame_map(raw_map, start=start)
    return jsonify(body), status_code


@app.route("/api/pwa/auth/status")
def api_pwa_auth_status():
    if not _pwa_request_is_local():
        abort(404)
    return jsonify(_get_pwa_service(start=False).auth_status())


@app.route("/api/pwa/auth/qr/start", methods=["POST"])
def api_pwa_auth_qr_start():
    if not _pwa_request_is_local():
        abort(404)
    service = _get_pwa_service(start=False)
    try:
        return jsonify(service.start_qr_login())
    except Exception as exc:
        return jsonify({"error": str(exc), "auth": service.auth_status()}), 502


@app.route("/api/pwa/auth/cancel", methods=["POST"])
def api_pwa_auth_cancel():
    if not _pwa_request_is_local():
        abort(404)
    return jsonify(_get_pwa_service(start=False).cancel_qr_login())


@app.route("/api/pwa/auth/clear", methods=["POST"])
def api_pwa_auth_clear():
    if not _pwa_request_is_local():
        abort(404)
    return jsonify(_get_pwa_service(start=False).clear_auth())


@app.route("/api/pwa/status")
def api_pwa_status():
    if not _pwa_request_is_local():
        abort(404)
    snapshot = _get_pwa_service(start=False).snapshot()
    with state_lock:
        busy, owner_platform = _analysis_activity_locked()
        include_analysis = (
            _pwa_analysis_token is None
            and state.get("platform") == "perfectworld"
            and state.get("status") in {
                "running", "cancelling", "done", "error", "cancelled"
            }
        )
        if include_analysis:
            snapshot["analysis"] = {
                **state,
                "progress": list(state.get("progress", [])),
                "results": list(state.get("results", [])),
                "failed": list(state.get("failed", [])),
            }
    snapshot["analysis_busy"] = busy
    snapshot["analysis_platform"] = owner_platform
    return jsonify(snapshot)


def _initial_player_progress(usernames, msg="准备分析…"):
    now = time.time()
    total = len(usernames)
    return [
        {
            "id": username,
            "step": 1,
            "msg": msg,
            "index": idx,
            "total": total,
            "updated_at": now,
        }
        for idx, username in enumerate(usernames)
    ]


@app.route("/api/pwa/manual/analyze", methods=["POST"])
def api_pwa_manual_analyze():
    if not _pwa_request_is_local():
        abort(404)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400

    raw_usernames = data.get("usernames", [])
    if not isinstance(raw_usernames, list):
        return jsonify({"error": "usernames must be a list"}), 400
    if len(raw_usernames) > 5:
        return jsonify({"error": "Maximum 5 players"}), 400
    usernames = []
    for value in raw_usernames:
        if not isinstance(value, str) or not value.strip():
            return jsonify({"error": "Each username must be a non-empty string"}), 400
        username = value.strip()
        if len(username) > MAX_USERNAME_LENGTH:
            return jsonify({
                "error": f"Each username must be at most {MAX_USERNAME_LENGTH} characters"
            }), 400
        if username not in usernames:
            usernames.append(username)
    if not usernames:
        return jsonify({"error": "No usernames provided"}), 400

    map_value = data.get("map", "")
    map_name = map_value.strip() if isinstance(map_value, str) else ""
    if not map_name:
        return jsonify({"error": "No map selected"}), 400
    if map_name not in maps.available_maps():
        return jsonify({"error": f"Unknown map: {map_name}"}), 400

    raw_max_demos = data.get("max_demos", 6)
    if isinstance(raw_max_demos, bool):
        return jsonify({"error": "max_demos must be an integer"}), 400
    try:
        max_demos = max(1, min(10, int(raw_max_demos)))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "max_demos must be an integer"}), 400

    try:
        window_start_s, window_end_s = _parse_time_window(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    service = _get_pwa_service(start=False)
    signer = service.snapshot().get("signer", {})
    if not isinstance(signer, dict) or not signer.get("ready"):
        return jsonify({"error": "Perfect World component is not ready"}), 409

    with state_lock:
        if state["status"] in {"running", "cancelling"} or _pwa_analysis_token is not None:
            return jsonify({"error": "Analysis already running"}), 409
        analysis_id = _next_analysis_id_locked()
        cancel_event = _begin_analysis_cancel_locked(analysis_id)
        state.update({
            "status": "running",
            "platform": "perfectworld",
            "message": "正在解析手动输入的完美平台玩家…",
            "progress": _initial_player_progress(usernames, "正在验证玩家身份…"),
            "results": [],
            "failed": [],
            "total_players": len(usernames),
            "max_demos": max_demos,
            "map": map_name,
            "mode": "normal",
            "window_start_s": window_start_s,
            "window_end_s": window_end_s,
            "analysis_id": analysis_id,
        })
        try:
            threading.Thread(
                target=_run_pwa_manual_analysis,
                args=(
                    usernames, map_name, max_demos, cancel_event, analysis_id,
                    window_start_s, window_end_s,
                ),
                daemon=True,
            ).start()
        except Exception:
            log.exception("Could not start manual Perfect World analysis worker")
            state.update({
                "status": "error",
                "message": "无法启动分析任务，请重试",
                "progress": [],
                "results": [],
                "failed": [],
            })
            _release_analysis_cancel(analysis_id)
            return jsonify({"error": "Unable to start analysis worker"}), 503
    return jsonify({"status": "started", "count": len(usernames)})


@app.route("/api/pwa/dll/select", methods=["POST"])
def api_pwa_select_dll():
    if not _pwa_request_is_local():
        abort(404)
    if request.headers.get("X-CS-Scout-Request") != "1":
        return jsonify({"error": "Missing local request marker"}), 403
    with state_lock:
        busy, _owner_platform = _analysis_activity_locked()
    if busy:
        return jsonify({"error": "Analysis already running"}), 409
    service = _get_pwa_service(start=False)
    selected = service.choose_install_directory()
    service.start()
    if selected.get("error"):
        return jsonify(selected), 409
    return jsonify(selected)


@app.route("/api/pwa/analyze", methods=["POST"])
def api_pwa_analyze():
    if not _pwa_request_is_local():
        abort(404)
    raw_body = request.get_data(cache=True)
    priority_players = []
    window_override = None
    if raw_body:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Request body must be a JSON object"}), 400
        try:
            priority_players = _normalize_priority_players(data.get("priority_players"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if "window_start_s" in data or "window_end_s" in data:
            try:
                window_override = _parse_time_window(data)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
    service = _get_pwa_service(start=False)
    token = _claim_pwa_analysis()
    if token is None:
        return jsonify({"error": "Analysis already running"}), 409
    try:
        req_kwargs = {}
        if priority_players:
            req_kwargs["priority_players"] = priority_players
        if window_override is not None:
            req_kwargs["window_start_s"] = window_override[0]
            req_kwargs["window_end_s"] = window_override[1]
        if req_kwargs:
            queued = service.request_analysis(**req_kwargs)
        else:
            queued = service.request_analysis()
    except Exception:
        _release_pwa_analysis(token)
        raise
    if not queued["accepted"]:
        _release_pwa_analysis(token)
        return jsonify(queued), 409
    win_start, win_end = (
        window_override
        if window_override is not None
        else _service_window_or_default(service)
    )
    with state_lock:
        # Automatic Perfect World analysis owns its own service snapshot. Clear
        # an older manual result so it cannot mask the new automatic progress.
        state.update({
            "status": "idle",
            "platform": "perfectworld",
            "message": "",
            "progress": [],
            "results": [],
            "failed": [],
            "total_players": 0,
            "map": "",
            "mode": "normal",
            "window_start_s": win_start,
            "window_end_s": win_end,
            "analysis_id": None,
        })
    try:
        threading.Thread(
            target=_watch_pwa_analysis,
            args=(service, token),
            daemon=True,
        ).start()
    except Exception:
        log.exception("Could not start Perfect World ownership monitor")
        # Without an owner the claimed slot would answer every later request
        # with 409, so drop the analysis and give the slot back immediately.
        _release_pwa_analysis(token)
        try:
            service.cancel_analysis()
        except Exception:
            log.exception("Could not cancel the untracked Perfect World analysis")
        return jsonify({
            "error": "Perfect World analysis ownership monitor is unavailable",
        }), 503
    return jsonify(queued), 200


def _pwa_prep_panel():
    service = _get_pwa_service(start=False)
    snapshot = service.snapshot()
    if not isinstance(snapshot, dict):
        snapshot = {}
    panel = snapshot.get("prep")
    if not isinstance(panel, dict):
        from perfectworld_experiment.prep_panel import build_prep_panel

        panel = build_prep_panel(None)

    log_state = snapshot.get("log")
    mtime = log_state.get("file_mtime") if isinstance(log_state, dict) else None
    updated_at = snapshot.get("updated_at")
    ws_fresh = (
        panel.get("available")
        and panel.get("team_source") in {"spectator", "ipc_pregame"}
        and isinstance(updated_at, (int, float))
        and (time.time() - float(updated_at)) <= 120.0
    )
    fresh = bool(ws_fresh or (mtime and (time.time() - float(mtime)) <= 120.0))
    return {**panel, "fresh": fresh}


def _fivee_prep_panel():
    import fivee_prep

    service = _get_fivee_service(start=False)
    snapshot = service.snapshot()
    if not isinstance(snapshot, dict):
        snapshot = {}
    panel = snapshot.get("prep")
    if not isinstance(panel, dict):
        panel = fivee_prep.empty_prep_panel()

    updated_at = snapshot.get("updated_at")
    recent_update = (
        isinstance(updated_at, (int, float))
        and (time.time() - float(updated_at)) <= 600.0
    )
    fresh = bool(
        snapshot.get("cdp_listening")
        or (panel.get("available") and recent_update)
    )
    return {**panel, "fresh": fresh}


@app.route("/api/prep/current")
def api_prep_current():
    """Return the pre-match panel payload for the detected client match."""
    if not _pwa_request_is_local():
        abort(404)
    platform = (request.args.get("platform") or "").strip().casefold()
    if platform in {"5e", "fivee"}:
        return jsonify(_fivee_prep_panel())
    if platform in {"perfectworld", "pwa"}:
        return jsonify(_pwa_prep_panel())

    pwa_panel = _pwa_prep_panel()
    if pwa_panel.get("available"):
        return jsonify(pwa_panel)
    if _fivee_service is not None:
        fivee_panel = _fivee_prep_panel()
        if fivee_panel.get("available"):
            return jsonify(fivee_panel)
    return jsonify(pwa_panel)


@app.route("/api/pwa/player/<domain>")
def api_pwa_player(domain):
    if not _pwa_request_is_local() or not re.fullmatch(r"pwa_765\d{14}", domain):
        abort(404)
    _get_pwa_service(start=False)
    return send_from_directory(_pwa_output_dir, f"player_{domain}.json")


@app.route("/api/player/<domain>")
def api_player(domain):
    if not SAFE_DOMAIN_RE.fullmatch(domain):
        return jsonify({"error": "not found"}), 404
    output_root = os.path.realpath(config.OUTPUT_DIR)
    path = os.path.realpath(os.path.join(output_root, f"player_{domain}.json"))
    try:
        in_output_dir = os.path.commonpath((output_root, path)) == output_root
    except ValueError:
        in_output_dir = False
    if not in_output_dir or not os.path.isfile(path):
        return jsonify({"error": "not found"}), 404
    try:
        with open(path, encoding="utf-8") as f:
            return jsonify(json.load(f))
    except (OSError, json.JSONDecodeError):
        log.exception("Could not read player output for %s", domain)
        return jsonify({"error": "player output temporarily unavailable"}), 503


@app.route("/api/status")
def api_status():
    with state_lock:
        busy, owner_platform = _analysis_activity_locked()
        snapshot = {
            **state,
            "progress": list(state.get("progress", [])),
            "results": list(state.get("results", [])),
            "failed": list(state.get("failed", [])),
            "window_start_s": float(
                state.get("window_start_s", config.WINDOW_START_DEFAULT_S)
            ),
            "window_end_s": float(
                state.get("window_end_s", config.WINDOW_END_DEFAULT_S)
            ),
            "analysis_busy": busy,
            "analysis_platform": owner_platform,
        }

    # Gunicorn state is in memory, while completed results live on disk. After
    # a service restart, expose the saved summary so a visitor immediately sees
    # the latest completed analysis instead of an empty idle page.
    if snapshot.get("status") == "idle" and not snapshot.get("results"):
        try:
            saved = _load_analysis_summary()
        except (OSError, json.JSONDecodeError, ValueError):
            log.exception("Could not restore saved analysis summary")
        else:
            saved_results = saved.get("results", [])
            saved_failed = saved.get("failed", [])
            if saved_results or saved_failed:
                try:
                    saved_win_start, saved_win_end = _parse_time_window(saved)
                except ValueError:
                    saved_win_start = float(config.WINDOW_START_DEFAULT_S)
                    saved_win_end = float(config.WINDOW_END_DEFAULT_S)
                snapshot.update({
                    "status": "done",
                    "platform": saved.get("platform", snapshot.get("platform", "fivee")),
                    "message": "已加载最近一次分析结果",
                    "progress": [],
                    "results": saved_results,
                    "failed": saved_failed,
                    "total_players": len(saved_results) + len(saved_failed),
                    "max_demos": saved.get("max_demos", 10),
                    "map": saved.get("map", ""),
                    "mode": saved.get("mode", "normal"),
                    "window_start_s": saved_win_start,
                    "window_end_s": saved_win_end,
                })
    return jsonify(snapshot)


def _load_analysis_summary():
    summary_path = os.path.join(config.OUTPUT_DIR, "analysis_summary.json")
    if not os.path.exists(summary_path):
        return {
            "results": [], "failed": [], "max_demos": 10,
            "map": "", "mode": "normal",
            "window_start_s": float(config.WINDOW_START_DEFAULT_S),
            "window_end_s": float(config.WINDOW_END_DEFAULT_S),
        }
    with open(summary_path, encoding="utf-8") as f:
        summary = json.load(f)
    if not isinstance(summary, dict):
        raise ValueError("analysis summary must be an object")
    if not isinstance(summary.get("results", []), list):
        raise ValueError("analysis summary results must be a list")
    if not isinstance(summary.get("failed", []), list):
        raise ValueError("analysis summary failed must be a list")
    return summary


@app.route("/api/results")
def api_results():
    try:
        return jsonify(_load_analysis_summary())
    except (OSError, json.JSONDecodeError, ValueError):
        log.exception("Could not read analysis summary")
        return jsonify({"error": "results temporarily unavailable"}), 503


@app.route("/output/<path:filename>")
def serve_output(filename):
    return send_from_directory(config.OUTPUT_DIR, filename)


@app.route("/maps/<path:filename>")
def serve_maps(filename):
    return send_from_directory(config.MAPS_DIR, filename)


@app.route("/icons/<path:filename>")
def serve_icons(filename):
    # A fixed asset allowlist keeps this endpoint limited to replay assets.
    # Decoys intentionally have no icon.
    if filename not in GRENADE_ICON_FILES:
        abort(404)
    return send_from_directory(ICONS_DIR, filename, mimetype="image/svg+xml")


class _UploadTooLargeError(ValueError):
    """Raised while streaming uploaded demos that exceed configured byte caps."""


def _require_local_demo_request():
    if not _pwa_request_is_local():
        return jsonify({
            "error": "Local demo analysis is only available in loopback local mode"
        }), 403
    if request.headers.get("X-CS-Scout-Request") != "1":
        return jsonify({"error": "Missing local request marker"}), 403
    return None


@app.route("/api/local-demos/inspect", methods=["POST"])
def api_local_demos_inspect():
    auth_error = _require_local_demo_request()
    if auth_error:
        return auth_error

    raw_uploads = request.files.getlist("files")
    uploads = [
        item for item in raw_uploads
        if item is not None and str(item.filename or "").strip()
    ]
    if not uploads:
        return jsonify({"error": "请至少选择一个 .dem 文件"}), 400

    max_files = int(config.LOCAL_DEMO_MAX_FILES)
    if max_files > 0 and len(uploads) > max_files:
        return jsonify({"error": f"最多同时分析 {max_files} 个 Demo 文件"}), 400

    max_file_bytes = int(config.LOCAL_DEMO_MAX_FILE_BYTES)
    max_total_bytes = int(config.LOCAL_DEMO_MAX_TOTAL_BYTES)

    for storage in uploads:
        raw_name = str(storage.filename or "").strip()
        display_name = ntpath.basename(raw_name.replace("/", "\\")).strip() or raw_name
        if not display_name.casefold().endswith(".dem"):
            return jsonify({"error": f"只支持 .dem 文件：{display_name}"}), 400

    session_id = None
    try:
        session_id, session_dir = local_demo_pipeline.create_session()
        saved_paths = []
        original_names = []
        used_names = set()
        total_bytes = 0

        for idx, storage in enumerate(uploads):
            raw_name = str(storage.filename or "").strip()
            display_name = ntpath.basename(raw_name.replace("/", "\\")).strip() or raw_name
            safe_name = local_demo_pipeline.sanitize_demo_filename(
                raw_name,
                existing=used_names,
                index=idx,
            )
            used_names.add(safe_name)
            dest_path = (session_dir / safe_name).resolve()
            if dest_path.parent != session_dir:
                raise local_demo_pipeline.LocalDemoError("无效的 Demo 保存路径")

            file_bytes = 0
            stream = storage.stream
            with open(dest_path, "wb") as handle:
                while True:
                    chunk = stream.read(_LOCAL_DEMO_STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    file_bytes += len(chunk)
                    total_bytes += len(chunk)
                    if max_file_bytes > 0 and file_bytes > max_file_bytes:
                        raise _UploadTooLargeError(
                            f"单个 Demo 文件超过大小限制：{display_name}"
                        )
                    if max_total_bytes > 0 and total_bytes > max_total_bytes:
                        raise _UploadTooLargeError("上传文件体积超过限制")
                    handle.write(chunk)

            if file_bytes <= 0:
                raise local_demo_pipeline.LocalDemoError(f"Demo 文件为空：{display_name}")

            saved_paths.append(dest_path)
            original_names.append(display_name)

        inspected = local_demo_pipeline.inspect_demos(
            saved_paths,
            display_names=original_names,
        )
        raw_maps = inspected.get("maps")
        if isinstance(raw_maps, list) and raw_maps:
            map_groups = raw_maps
        else:
            map_groups = [{
                "map": inspected["map"],
                "files": inspected["files"],
                "players": inspected["players"],
            }]
        total_files = int(
            inspected.get("total_files")
            or sum(len(group.get("files") or []) for group in map_groups)
        )
        all_saved_files = [
            item["saved_name"]
            for group in map_groups
            for item in (group.get("files") or [])
            if isinstance(item, dict) and item.get("saved_name")
        ]
        manifest = {
            "session_id": session_id,
            "created_at": time.time(),
            "map": inspected["map"],
            "total_files": total_files,
            "files": inspected["files"],
            "saved_files": all_saved_files,
            "players": inspected["players"],
            "maps": map_groups,
        }
        local_demo_pipeline.write_manifest(session_dir, manifest)
        return jsonify(
            _public_local_demo_payload(session_id, inspected, map_groups=map_groups)
        ), 200
    except (_UploadTooLargeError, RequestEntityTooLarge) as exc:
        if session_id:
            try:
                local_demo_pipeline.cleanup_session(session_id)
            except Exception:
                log.warning("Could not clean failed local demo session %s", session_id, exc_info=True)
        message = str(exc) if isinstance(exc, _UploadTooLargeError) else "上传文件体积超过限制"
        return jsonify({"error": message}), 413
    except (local_demo_pipeline.LocalDemoError, ValueError) as exc:
        if session_id:
            try:
                local_demo_pipeline.cleanup_session(session_id)
            except Exception:
                log.warning("Could not clean failed local demo session %s", session_id, exc_info=True)
        return jsonify({"error": str(exc)}), 400
    except Exception:
        log.exception("Local demo inspection failed")
        if session_id:
            try:
                local_demo_pipeline.cleanup_session(session_id)
            except Exception:
                log.warning("Could not clean failed local demo session %s", session_id, exc_info=True)
        return jsonify({"error": "无法读取上传的 Demo 文件"}), 400


def _public_demo_file_item(item):
    public = {
        "name": item["name"],
        "size_bytes": item["size_bytes"],
    }
    if "rounds" in item:
        public["rounds"] = item["rounds"]
    return public


def _public_local_demo_payload(session_id, raw_payload, *, map_groups=None):
    if map_groups is None:
        raw_maps = raw_payload.get("maps")
        if isinstance(raw_maps, list) and raw_maps:
            map_groups = raw_maps
        else:
            map_groups = [{
                "map": raw_payload["map"],
                "files": raw_payload["files"],
                "players": raw_payload["players"],
            }]
    total_files = int(
        raw_payload.get("total_files")
        or sum(len(group.get("files") or []) for group in map_groups)
    )
    public_maps = [
        {
            "map": group["map"],
            "files": [
                _public_demo_file_item(item) for item in (group.get("files") or [])
            ],
            "players": list(group.get("players") or []),
        }
        for group in map_groups
    ]
    return {
        "session_id": session_id,
        "map": raw_payload["map"],
        "total_files": total_files,
        "files": [_public_demo_file_item(item) for item in raw_payload["files"]],
        "players": list(raw_payload["players"]),
        "maps": public_maps,
    }


@app.route("/api/local-demos/pick", methods=["POST"])
def api_local_demos_pick():
    auth_error = _require_local_demo_request()
    if auth_error:
        return auth_error

    with state_lock:
        busy, _owner_platform = _analysis_activity_locked()
    if busy:
        return jsonify({"error": "Analysis already running"}), 409

    try:
        selected_paths = local_demo_pipeline.choose_local_demo_files()
    except (local_demo_pipeline.LocalDemoError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        log.exception("Local demo file picker failed")
        return jsonify({"error": "无法打开本地 Demo 文件选择器"}), 400

    if not selected_paths:
        return jsonify({"cancelled": True}), 200

    try:
        session_id, _session_dir, public_payload = (
            local_demo_pipeline.create_reference_session(selected_paths)
        )
    except (local_demo_pipeline.LocalDemoError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        log.exception("Local demo reference inspection failed")
        return jsonify({"error": "无法读取选择的 Demo 文件"}), 400

    response_payload = _public_local_demo_payload(session_id, public_payload)
    response_payload["cancelled"] = False
    response_payload["storage_mode"] = "reference"
    return jsonify(response_payload), 200


@app.route("/api/local-demos/analyze", methods=["POST"])
def api_local_demos_analyze():
    auth_error = _require_local_demo_request()
    if auth_error:
        return auth_error

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400

    raw_session_id = data.get("session_id")
    try:
        session_id = local_demo_pipeline.validate_session_id(raw_session_id)
    except (local_demo_pipeline.LocalDemoError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400

    try:
        manifest = local_demo_pipeline.load_manifest(session_id)
    except FileNotFoundError:
        return jsonify({"error": "本地 Demo 会话不存在或已过期，请重新上传"}), 404
    except (local_demo_pipeline.LocalDemoError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError:
        log.exception("Could not load local demo manifest %s", session_id)
        return jsonify({"error": "无法读取本地 Demo 会话"}), 500

    raw_requested_map = data.get("map")
    if raw_requested_map is not None and not isinstance(raw_requested_map, str):
        return jsonify({"error": "map must be a string"}), 400
    requested_map = (
        raw_requested_map.strip()
        if isinstance(raw_requested_map, str) and raw_requested_map.strip()
        else str(manifest.get("map") or "").strip()
    )

    manifest_maps = manifest.get("maps")
    if isinstance(manifest_maps, list) and manifest_maps:
        target_group = None
        for group in manifest_maps:
            if (
                isinstance(group, dict)
                and str(group.get("map") or "").strip() == requested_map
            ):
                target_group = group
                break
        if target_group is None:
            return jsonify({"error": f"当前本地 Demo 会话中不包含地图：{requested_map}"}), 400
        manifest_players = target_group.get("players")
        demo_paths = list(target_group.get("paths") or [])
        map_name = str(target_group.get("map") or "").strip()
    else:
        top_map = str(manifest.get("map") or "").strip()
        if requested_map and top_map and requested_map != top_map:
            return jsonify({"error": f"当前本地 Demo 会话中不包含地图：{requested_map}"}), 400
        manifest_players = manifest.get("players")
        demo_paths = list(manifest.get("paths") or [])
        map_name = requested_map or top_map

    raw_steamids = data.get("steamids")
    if not isinstance(raw_steamids, list) or not raw_steamids:
        return jsonify({"error": "请至少选择一名玩家"}), 400

    if not isinstance(manifest_players, list) or not manifest_players:
        return jsonify({"error": "本地 Demo 会话中缺少有效玩家信息"}), 400

    players_by_sid = {}
    for entry in manifest_players:
        if isinstance(entry, dict) and entry.get("steamid"):
            players_by_sid[str(entry["steamid"]).strip()] = entry

    selected_players = []
    seen_sids = set()
    for raw_sid in raw_steamids:
        if not isinstance(raw_sid, str) or not raw_sid.strip():
            return jsonify({"error": "steamids 中的每一项都必须为非空字符串"}), 400
        sid = raw_sid.strip()
        if sid not in players_by_sid:
            return jsonify({"error": f"所选玩家不在已读取的 Demo 名单中：{sid}"}), 400
        if sid in seen_sids:
            continue
        seen_sids.add(sid)
        info = players_by_sid[sid]
        selected_players.append({
            "steamid": sid,
            "username": str(info.get("username") or sid),
        })

    if not selected_players:
        return jsonify({"error": "请至少选择一名玩家"}), 400

    try:
        window_start_s, window_end_s = _parse_time_window(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if not demo_paths:
        return jsonify({"error": "本地 Demo 会话缺少可用的 Demo 文件"}), 400
    if not map_name or map_name not in maps.available_maps():
        return jsonify({"error": f"Unknown map: {map_name}"}), 400

    with state_lock:
        if state["status"] in {"running", "cancelling"} or _pwa_analysis_token is not None:
            return jsonify({"error": "Analysis already running"}), 409
        analysis_id = _next_analysis_id_locked()
        cancel_event = _begin_analysis_cancel_locked(analysis_id)
        _begin_active_local_session_locked(session_id, analysis_id)
        now = time.time()
        state.update({
            "status": "running",
            "platform": "localdemos",
            "message": "开始分析本地 Demo…",
            "progress": [
                {
                    "id": player["username"],
                    "step": 1,
                    "msg": "准备解析本地 Demo…",
                    "index": idx,
                    "total": len(selected_players),
                    "updated_at": now,
                }
                for idx, player in enumerate(selected_players)
            ],
            "results": [],
            "failed": [],
            "total_players": len(selected_players),
            "max_demos": len(demo_paths),
            "map": map_name,
            "mode": "localdemos",
            "window_start_s": window_start_s,
            "window_end_s": window_end_s,
            "analysis_id": analysis_id,
        })
        try:
            worker = threading.Thread(
                target=_run_local_demo_analysis,
                args=(
                    session_id,
                    demo_paths,
                    selected_players,
                    map_name,
                    cancel_event,
                    analysis_id,
                    window_start_s,
                    window_end_s,
                ),
                daemon=True,
            )
            worker.start()
        except Exception:
            log.exception("Could not start local demo analysis worker")
            state.update({
                "status": "error",
                "message": "无法启动本地 Demo 分析任务，请重试",
                "progress": [],
                "results": [],
                "failed": [],
            })
            _release_analysis_cancel(analysis_id)
            _release_active_local_session(analysis_id)
            return jsonify({"error": "Unable to start analysis worker"}), 503

    return jsonify({
        "ok": True,
        "status": "started",
        "analysis_id": analysis_id,
        "map": map_name,
        "players_count": len(selected_players),
        "window_start_s": window_start_s,
        "window_end_s": window_end_s,
    }), 200


@app.route("/api/local-demos/session/<session_id>", methods=["DELETE"])
def api_local_demos_delete_session(session_id):
    auth_error = _require_local_demo_request()
    if auth_error:
        return auth_error

    try:
        validated_id = local_demo_pipeline.validate_session_id(session_id)
    except (local_demo_pipeline.LocalDemoError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400

    with state_lock:
        if _active_local_session_id == validated_id:
            return jsonify({"error": "该本地 Demo 会话正在分析中，请先取消后再删除"}), 409

    try:
        deleted = bool(local_demo_pipeline.cleanup_session(validated_id))
    except OSError:
        log.exception("Could not delete local demo session %s", validated_id)
        return jsonify({"error": "删除本地 Demo 会话失败"}), 500
    return jsonify({"ok": True, "deleted": deleted}), 200


# ── Background runner ─────────────────────────────────────────────────────────


def _run_local_demo_analysis(
    session_id,
    demo_paths,
    selected_players,
    map_name,
    cancel_event=None,
    analysis_id=None,
    window_start_s=None,
    window_end_s=None,
):
    win_start, win_end = config.normalize_time_window(window_start_s, window_end_s)
    total_players = len(selected_players)
    idx_by_sid = {
        str(player["steamid"]): idx for idx, player in enumerate(selected_players)
    }

    def progress_cb(step_index, total_steps, message):
        now = time.time()
        with state_lock:
            if state.get("status") != "running":
                return
            state["message"] = str(message)
            step = 5 if step_index >= total_steps else 4
            short_msg = (
                f"解析 demo {step_index + 1}/{total_steps}..."
                if step_index < total_steps
                else str(message)
            )
            if not state["progress"]:
                state["progress"] = [
                    {
                        "id": player["username"],
                        "step": step,
                        "msg": short_msg,
                        "index": idx,
                        "total": total_players,
                        "updated_at": now,
                    }
                    for idx, player in enumerate(selected_players)
                ]
            else:
                for item in state["progress"]:
                    if item.get("step") != 6:
                        item["step"] = step
                        item["msg"] = short_msg
                        item["updated_at"] = now

    def result_cb(entry):
        now = time.time()
        with state_lock:
            if state.get("status") != "running":
                return
            state["results"].append(entry)
            target_idx = idx_by_sid.get(str(entry.get("steamid") or ""))
            if target_idx is not None:
                for item in state["progress"]:
                    if item.get("index") == target_idx:
                        item["step"] = 6
                        item["msg"] = "完成"
                        item["updated_at"] = now
                        break

    try:
        run_kwargs = {
            "progress_cb": progress_cb,
            "result_cb": result_cb,
            "cancel_event": cancel_event,
        }
        if _accepts_window_kwargs(local_demo_pipeline.run_local_demos_multi):
            run_kwargs["window_start_s"] = win_start
            run_kwargs["window_end_s"] = win_end
        summary = local_demo_pipeline.run_local_demos_multi(
            demo_paths,
            selected_players,
            map_name,
            config.OUTPUT_DIR,
            **run_kwargs,
        )
        if cancel_event is not None and cancel_event.is_set():
            raise pipeline.AnalysisCancelled("分析已取消")
        results = list(summary.get("results", []))
        failed = list(summary.get("failed", []))
        with state_lock:
            state["status"] = "done"
            state["message"] = (
                f"本地 Demo 分析完成：{len(results)}/{total_players} 位玩家"
            )
            state["results"] = results
            state["failed"] = failed
        return True
    except (KeyboardInterrupt, SystemExit, GeneratorExit):
        raise
    except pipeline.AnalysisCancelled:
        with state_lock:
            state["status"] = "cancelled"
            state["message"] = "分析已取消，可重新开始"
        return False
    except local_demo_pipeline.LocalDemoError as exc:
        with state_lock:
            state["status"] = "error"
            state["message"] = str(exc)
        return False
    except BaseException:
        log.exception("Local demo analysis failed for session %s", session_id)
        with state_lock:
            state["status"] = "error"
            state["message"] = "本地 Demo 分析失败，请查看服务器日志"
        return False
    finally:
        _release_analysis_cancel(analysis_id)
        _release_active_local_session(analysis_id)


def _resolve_pwa_manual_players(usernames, local_state):
    """Resolve manual names without exposing the Perfect World session token."""
    from perfectworld_experiment.auto_scout import resolve_roster
    from perfectworld_experiment.pwa_client import (
        PerfectWorldClient,
        PerfectWorldLookupError,
    )

    roster_by_name = {}
    if local_state.current_match is not None:
        try:
            roster = resolve_roster(local_state)
        except Exception:
            log.warning(
                "Could not use the active Perfect World roster for manual identity resolution",
                exc_info=True,
            )
        else:
            for player in roster:
                key = player.nickname.strip().casefold()
                if not key:
                    continue
                if key in roster_by_name:
                    roster_by_name[key] = None
                else:
                    roster_by_name[key] = player

    resolved = [None] * len(usernames)
    failures = [None] * len(usernames)
    unresolved = {}
    for index, username in enumerate(usernames):
        direct = roster_by_name.get(username.casefold())
        if direct is not None:
            resolved[index] = direct
        else:
            unresolved[index] = username

    if unresolved and local_state.session is not None:
        session = local_state.session

        def resolve_perfect_identity(username):
            return PerfectWorldClient(
                session.account_steamid,
                session.access_token,
            ).resolve_player(username)

        with ThreadPoolExecutor(
            max_workers=min(5, len(unresolved)),
            thread_name_prefix="pwa-manual-identity",
        ) as pool:
            futures = {
                pool.submit(resolve_perfect_identity, username): index
                for index, username in unresolved.items()
            }
            for future in as_completed(futures):
                index = futures[future]
                try:
                    identity = future.result()
                except PerfectWorldLookupError as exc:
                    failures[index] = {
                        "username": usernames[index],
                        "reason": str(exc),
                    }
                except Exception:
                    failures[index] = {
                        "username": usernames[index],
                        "reason": "未找到完美平台玩家，请检查用户名或改用 SteamID64",
                    }
                else:
                    resolved[index] = identity
    elif unresolved:
        for index in unresolved:
            failures[index] = {
                "username": usernames[index],
                "reason": "尚未检测到完美平台登录会话",
            }
    return (
        [player for player in resolved if player is not None],
        [failure for failure in failures if failure is not None],
    )


def _execute_pwa_manual_analysis(
    usernames,
    map_name,
    max_demos,
    *,
    progress,
    cancel_event,
    progress_cb=None,
    result_cb=None,
    window_start_s=None,
    window_end_s=None,
):
    from perfectworld_experiment.current_match import (
        LocalPerfectWorldState,
        read_local_state,
    )
    from perfectworld_experiment.pipeline import run_roster

    win_start, win_end = config.normalize_time_window(window_start_s, window_end_s)
    local_state = read_local_state()
    session = local_state.session
    verify_only = config._boolean_env("CS_SCOUT_PWA_VERIFY_DOWNLOAD_ONLY", False)
    if _pwa_service is not None:
        if session is None and hasattr(_pwa_service, "effective_session"):
            session = _pwa_service.effective_session(session)
        snap = _pwa_service.snapshot()
        if isinstance(snap, dict) and isinstance(snap.get("verify_only"), bool):
            verify_only = snap["verify_only"]
    if session is None:
        raise RuntimeError("尚未检测到完美平台登录会话，请先登录完美平台或扫码登录")
    effective_state = LocalPerfectWorldState(local_state.current_match, session)
    players, identity_failures = _resolve_pwa_manual_players(usernames, effective_state)

    failed_by_name = {}
    for failure in identity_failures:
        failed_name = str(failure.get("username") or "")
        failed_by_name.setdefault(failed_name, []).append(
            str(failure.get("reason") or "玩家解析失败")
        )
    resolved_indices = []
    for orig_idx, uname in enumerate(usernames):
        reasons = failed_by_name.get(uname)
        if reasons:
            reason = reasons.pop(0)
            if progress_cb is not None:
                progress_cb(orig_idx, len(usernames), uname, 6, f"失败：{reason}")
        else:
            resolved_indices.append(orig_idx)

    if not players:
        return {"results": [], "failed": identity_failures, "verify_only": verify_only}

    def forwarded_progress_cb(player_idx, total_players, nickname, step, msg):
        if progress_cb is None:
            return
        if 0 <= player_idx < len(resolved_indices):
            orig_idx = resolved_indices[player_idx]
            total = len(usernames)
        else:
            orig_idx = player_idx
            total = total_players
        progress_cb(orig_idx, total, nickname, step, msg)

    run_kwargs = {
        "current_match_id": None,
        "target_scope": "manual_usernames",
        "source": "manual_usernames",
        "progress": progress,
        "cancel_event": cancel_event,
    }
    if progress_cb is not None and _accepts_kwarg(run_roster, "progress_cb"):
        run_kwargs["progress_cb"] = forwarded_progress_cb
    if result_cb is not None and _accepts_kwarg(run_roster, "result_cb"):
        run_kwargs["result_cb"] = result_cb
    if _accepts_window_kwargs(run_roster):
        run_kwargs["window_start_s"] = win_start
        run_kwargs["window_end_s"] = win_end
    if verify_only:
        run_kwargs["verify_only"] = True
    summary = run_roster(
        players,
        session.account_steamid,
        session.access_token,
        map_name,
        max_demos,
        **run_kwargs,
    )
    summary["failed"] = identity_failures + list(summary.get("failed", []))
    return summary


def _record_player_progress(opp_idx, total, username, step, msg):
    now = time.time()
    with state_lock:
        if state.get("status") != "running":
            return
        state["message"] = f"[{opp_idx + 1}/{total}] {msg}"
        progress_list = state.setdefault("progress", [])
        for entry in progress_list:
            if entry.get("index") == opp_idx:
                entry["id"] = username
                entry["step"] = step
                entry["msg"] = msg
                entry["index"] = opp_idx
                entry["total"] = total
                entry["updated_at"] = now
                return
        progress_list.append({
            "id": username,
            "step": step,
            "msg": msg,
            "index": opp_idx,
            "total": total,
            "updated_at": now,
        })


def _record_player_result(result):
    with state_lock:
        if state.get("status") == "running":
            state.setdefault("results", []).append(result)


def _run_pwa_manual_analysis(
    usernames,
    map_name,
    max_demos,
    cancel_event=None,
    analysis_id=None,
    window_start_s=None,
    window_end_s=None,
):
    with state_lock:
        if state.get("status") in {"running", "cancelling"} and not state.get("progress"):
            state["progress"] = _initial_player_progress(usernames, "正在验证玩家身份…")

    def progress(message):
        with state_lock:
            if state.get("status") not in {"running", "cancelling"}:
                return
            state["message"] = str(message)

    try:
        win_start, win_end = config.normalize_time_window(window_start_s, window_end_s)
        exec_kwargs = {
            "progress": progress,
            "cancel_event": cancel_event,
        }
        if _accepts_kwarg(_execute_pwa_manual_analysis, "progress_cb"):
            exec_kwargs["progress_cb"] = _record_player_progress
        if _accepts_kwarg(_execute_pwa_manual_analysis, "result_cb"):
            exec_kwargs["result_cb"] = _record_player_result
        if _accepts_window_kwargs(_execute_pwa_manual_analysis):
            exec_kwargs["window_start_s"] = win_start
            exec_kwargs["window_end_s"] = win_end
        summary = _execute_pwa_manual_analysis(
            usernames,
            map_name,
            max_demos,
            **exec_kwargs,
        )
        if cancel_event is not None and cancel_event.is_set():
            from perfectworld_experiment.pipeline import AnalysisCancelled
            raise AnalysisCancelled("分析已取消")
        results = list(summary.get("results", []))
        failed = list(summary.get("failed", []))
        is_verify_only = bool(summary.get("verify_only"))
        done_msg = (
            f"Demo 校验完成（未下载）：{len(results)}/{len(usernames)} 位玩家可用"
            if is_verify_only
            else f"完美平台分析完成：{len(results)}/{len(usernames)} 位玩家"
        )
        with state_lock:
            state.update({
                "status": "done",
                "message": done_msg,
                "results": results,
                "failed": failed,
            })
            if is_verify_only:
                state["verify_only"] = True
            else:
                state.pop("verify_only", None)
        return True
    except (KeyboardInterrupt, SystemExit, GeneratorExit):
        raise
    except BaseException as exc:
        from perfectworld_experiment.pipeline import AnalysisCancelled

        if isinstance(exc, AnalysisCancelled):
            with state_lock:
                state["status"] = "cancelled"
                state["message"] = "分析已取消，可重新开始"
            return False
        log.exception("Manual Perfect World analysis failed")
        with state_lock:
            state["status"] = "error"
            state["message"] = "完美平台分析失败，请查看终端"
            state["failed"] = [
                {"username": username, "reason": "玩家解析或 Demo 分析失败"}
                for username in usernames
            ]
        return False
    finally:
        _release_analysis_cancel(analysis_id)


def _run_fivee_analysis(
    usernames, map_name, max_demos, mode, player_hints, service,
    cancel_event=None, analysis_id=None, player_priorities=None,
    window_start_s=None, window_end_s=None,
):
    """Run the shared 5E pipeline and close the automatic service state."""
    completed, message = _run_analysis(
        usernames, map_name, max_demos=max_demos, mode=mode,
        player_hints=player_hints,
        cancel_event=cancel_event, analysis_id=analysis_id,
        player_priorities=player_priorities,
        window_start_s=window_start_s, window_end_s=window_end_s,
    )
    try:
        service.finish_analysis(success=completed, message=message)
    except Exception:
        log.exception("Could not publish automatic 5E completion state")


def _run_analysis(
    usernames, map_name, max_demos=10, mode="normal", player_hints=None,
    cancel_event=None, analysis_id=None, player_priorities=None,
    window_start_s=None, window_end_s=None,
):
    try:
        win_start, win_end = config.normalize_time_window(window_start_s, window_end_s)
        runner = pipeline.run_fast if mode == "fast" else pipeline.run
        runner_options = {
            "max_demos": max_demos,
            "progress_cb": _record_player_progress,
            "result_cb": _record_player_result,
        }
        if player_hints is not None:
            runner_options["player_hints"] = player_hints
        if cancel_event is not None:
            runner_options["cancel_event"] = cancel_event
        if mode == "fast" and player_priorities:
            runner_options["player_priorities"] = player_priorities
        if _accepts_window_kwargs(runner):
            runner_options["window_start_s"] = win_start
            runner_options["window_end_s"] = win_end
        results, failed = runner(usernames, map_name, **runner_options)
        if cancel_event is not None and cancel_event.is_set():
            raise pipeline.AnalysisCancelled("分析已取消")
        with state_lock:
            state["status"] = "done"
            mode_label = "快速" if mode == "fast" else "普通"
            state["message"] = (
                f"{mode_label}分析完成：{len(results)}/{len(usernames)} 位玩家"
            )
            state["results"] = results      # already slim
            state["failed"] = failed
            message = str(state["message"])
        return True, message
    except (KeyboardInterrupt, SystemExit, GeneratorExit):
        raise
    except pipeline.AnalysisCancelled:
        with state_lock:
            state["status"] = "cancelled"
            state["message"] = "分析已取消，可重新开始"
            message = str(state["message"])
        return False, message
    except BaseException:
        # Keep filesystem paths, upstream URLs and parser details in server
        # logs. /api/status is public so visitors can follow live progress.
        log.exception("Analysis failed")
        with state_lock:
            state["status"] = "error"
            state["message"] = "分析失败，请查看服务器日志"
            message = str(state["message"])
        return False, message
    finally:
        _release_analysis_cancel(analysis_id)


def _write_startup_info(path, token, port):
    """Atomically publish the process and actual bound port to the launcher."""
    if not path:
        return
    if not token:
        raise RuntimeError(
            "CS_SCOUT_STARTUP_TOKEN is required when CS_SCOUT_STARTUP_INFO is set"
        )

    actual_port = int(port)
    if not 1 <= actual_port <= 65535:
        raise ValueError(f"Invalid bound server port: {actual_port}")

    target = os.path.abspath(os.path.expanduser(path))
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".cs-scout-startup-", suffix=".tmp", dir=parent
    )
    stream = None
    try:
        stream = os.fdopen(descriptor, "w", encoding="ascii", newline="\n")
        descriptor = None
        with stream:
            json.dump(
                {
                    "pid": os.getpid(),
                    "parent_pid": os.getppid(),
                    "port": actual_port,
                    "token": token,
                },
                stream,
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            )
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        stream = None
        os.replace(temporary, target)
    finally:
        if stream is not None:
            stream.close()
        if descriptor is not None:
            os.close(descriptor)
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _run_development_server():
    """Run the local server and optionally report an OS-assigned port."""
    os.makedirs(config.OUTPUT_DIR, exist_ok=True)
    try:
        local_demo_pipeline.cleanup_expired_sessions(
            active_session_ids=_active_local_session_ids()
        )
    except Exception:
        log.warning("Could not clean expired local demo sessions on startup", exc_info=True)
    server = None
    try:
        server = make_server(
            config.HOST,
            config.PORT,
            app,
            threaded=True,
        )
        actual_port = int(server.server_port)
        startup_info_path = os.getenv("CS_SCOUT_STARTUP_INFO", "").strip()
        startup_token = os.getenv("CS_SCOUT_STARTUP_TOKEN", "").strip()
        _write_startup_info(startup_info_path, startup_token, actual_port)

        with _active_server_lock:
            global _active_server
            _active_server = server
        print(f"CSAI Server: http://{config.HOST}:{actual_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    finally:
        with _active_server_lock:
            _active_server = None
        if server is not None:
            server.server_close()


if __name__ == "__main__":
    _run_development_server()
