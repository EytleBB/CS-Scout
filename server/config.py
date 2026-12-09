"""
CSAI Server Configuration
"""

import math
import os
import sys
from pathlib import Path

IS_FROZEN = bool(getattr(sys, "frozen", False))
BUNDLE_ROOT = (
    Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    if IS_FROZEN
    else Path(__file__).resolve().parent.parent
)
BASE_DIR = (
    str(BUNDLE_ROOT / "server")
    if IS_FROZEN
    else os.path.dirname(os.path.abspath(__file__))
)
DATA_DIR = os.path.join(BASE_DIR, "data")
GITHUB_REPO = "EytleBB/CS-Scout"


def _load_app_version():
    """Read the canonical semantic version from the repository or bundle VERSION file."""
    version_path = BUNDLE_ROOT / "VERSION"
    try:
        text = version_path.read_text(encoding="utf-8").strip()
        if text:
            return text
    except OSError:
        pass
    return "2.5.0-alpha.6"


APP_VERSION = _load_app_version()


def _absolute_path_env(name, default):
    """Return an absolute operator-provided path, or the repository default."""
    value = os.getenv(name, "").strip()
    return os.path.abspath(os.path.expanduser(value or default))


def _port_env(name, default):
    """Return a TCP port, allowing zero to request an OS-assigned port."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return int(default)
    try:
        value = int(raw.strip())
    except (TypeError, ValueError, OverflowError):
        return int(default)
    if not 0 <= value <= 65535:
        return int(default)
    return value


DEMO_DIR = _absolute_path_env(
    "CS_SCOUT_DEMO_DIR", os.path.join(BASE_DIR, "demos_opponents")
)
OUTPUT_DIR = _absolute_path_env(
    "CS_SCOUT_OUTPUT_DIR", os.path.join(BASE_DIR, "output")
)

# Map data
MAPS_DIR = _absolute_path_env(
    "CS_SCOUT_MAPS_DIR", os.path.join(DATA_DIR, "maps")
)

# Analysis parameters
TICK_RATE = 64
WINDOW_S = 20          # per-round capture window (seconds from freeze_end)
WINDOW_START_DEFAULT_S = 0
WINDOW_END_DEFAULT_S = WINDOW_S
WINDOW_MAX_S = 115
WINDOW_MIN_SPAN_S = 1
SAMPLE_EVERY = 8       # downsample stride in ticks (~8Hz)
EQ_FULL_BUY = 3800     # legacy team-average threshold; retained for compatibility
EQ_BUY_MIN = 2000      # personal equip floor for keeping a non-pistol Buy round


def _parse_window_bound(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number, not a boolean")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be a finite number")
    return parsed


def normalize_time_window(start_s=None, end_s=None):
    """Validate and normalize a round-internal [start_s, end_s] window in seconds.

    Defaults to ``(0.0, float(WINDOW_S))`` when omitted so existing callers and
    persisted 20-second contracts remain unchanged.
    """
    start = (
        float(WINDOW_START_DEFAULT_S)
        if start_s is None
        else _parse_window_bound(start_s, "window_start_s")
    )
    end = (
        float(WINDOW_S)
        if end_s is None
        else _parse_window_bound(end_s, "window_end_s")
    )
    if start < 0:
        raise ValueError("window_start_s must be >= 0")
    if end > WINDOW_MAX_S:
        raise ValueError(f"window_end_s must be <= {WINDOW_MAX_S}")
    if end <= start:
        raise ValueError("window_end_s must be greater than window_start_s")
    if (end - start) < WINDOW_MIN_SPAN_S:
        raise ValueError(
            f"time window span must be at least {WINDOW_MIN_SPAN_S}s"
        )
    return start, end


def _bounded_int_env(name, default, *, min_value=1, max_value=None):
    """Read a bounded integer environment variable without breaking startup."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        value = int(default)
    else:
        try:
            value = int(raw.strip())
        except (TypeError, ValueError, OverflowError):
            value = int(default)
    if min_value is not None:
        value = max(int(min_value), value)
    if max_value is not None:
        value = min(int(max_value), value)
    return value


# Local demo upload/analysis session storage (kept outside DEMO_DIR so 5E cache
# eviction never deletes active uploaded sessions).
LOCAL_DEMO_DIR = _absolute_path_env(
    "CS_SCOUT_LOCAL_DEMO_DIR", os.path.join(BASE_DIR, "local_sessions")
)
LOCAL_DEMO_MAX_FILES = _bounded_int_env(
    "CS_SCOUT_LOCAL_DEMO_MAX_FILES", 0, min_value=0, max_value=None
)
LOCAL_DEMO_MAX_FILE_BYTES = _bounded_int_env(
    "CS_SCOUT_LOCAL_DEMO_MAX_FILE_BYTES", 1024 * 1024 * 1024, min_value=1024 * 1024
)
LOCAL_DEMO_MAX_TOTAL_BYTES = _bounded_int_env(
    "CS_SCOUT_LOCAL_DEMO_MAX_TOTAL_BYTES", 0, min_value=0, max_value=None
)
LOCAL_DEMO_SESSION_TTL_SECONDS = _bounded_int_env(
    "CS_SCOUT_LOCAL_DEMO_SESSION_TTL_SECONDS", 24 * 3600, min_value=60
)

# Server. Hosted deployments require a secret. The Windows launcher opts into
# LOCAL_MODE while binding to loopback, which removes unnecessary local auth.
HOST = os.getenv("CS_SCOUT_HOST", "127.0.0.1")
PORT = _port_env("CS_SCOUT_PORT", 5000)
SECRET_KEY = os.getenv("CS_SCOUT_SECRET_KEY", "").strip()


def _positive_number(name, default, minimum, maximum):
    """Read a finite, positive, bounded float without breaking startup."""
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError, OverflowError):
        value = float(default)
    if value != value or value in (float("inf"), float("-inf")):
        value = float(default)
    return max(float(minimum), min(float(maximum), value))


def _boolean_env(name, default=False):
    value = os.getenv(name)
    if value is None:
        return bool(default)
    return value.strip().casefold() in {"1", "true", "yes", "on"}


LOCAL_MODE = _boolean_env("CS_SCOUT_LOCAL_MODE", False)


# Demo storage limits. The repository default keeps the legacy 30 GB local
# cache threshold. The 60 GB VPS template overrides it to 16 GB, leaving more
# room for the operating system and extraction workspace.
DEMO_MAX_DOWNLOAD_MB = _positive_number(
    "CS_SCOUT_DEMO_MAX_DOWNLOAD_MB", 1024, 16, 4096
)
DEMO_CACHE_LIMIT_GB = _positive_number(
    "CS_SCOUT_DEMO_CACHE_LIMIT_GB", 30, 1, 1024
)
DEMO_CACHE_TARGET_GB = min(
    DEMO_CACHE_LIMIT_GB,
    _positive_number("CS_SCOUT_DEMO_CACHE_TARGET_GB", 10, 0.5, 1024),
)
DEMO_MIN_FREE_GB = _positive_number(
    "CS_SCOUT_DEMO_MIN_FREE_GB", 8, 1, 1024
)
DEMO_TASK_DOWNLOAD_LIMIT_GB = _positive_number(
    "CS_SCOUT_DEMO_TASK_DOWNLOAD_LIMIT_GB", 12, 1, 1024
)
# Some Chinese networks resolve official CDN names to RFC1918 addresses through
# transparent acceleration. The strict 5E CDN hostname allowlist remains on;
# operators with ordinary public DNS can opt into the additional address check.
DEMO_REQUIRE_PUBLIC_DNS = _boolean_env(
    "CS_SCOUT_DEMO_REQUIRE_PUBLIC_DNS", False
)


def _worker_count(name, default, maximum):
    """Read a positive bounded worker count without breaking startup."""
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError, OverflowError):
        value = default
    return max(1, min(maximum, value))


def _default_parse_workers(cpu_count):
    """Two cores per parser; never exceed four without an explicit override."""
    return max(1, min(4, max(1, int(cpu_count)) // 2))


# Fast mode keeps download, extraction, and parse pressure independently
# bounded. Keeping default downloads at 4..6 and disk extraction concurrency at
# 2 avoids saturating disk I/O and antivirus scanning during live matches while
# still saturating typical broadband links. Parse fan-out scales with CPU count
# (two cores per parser, clamped to 1..4) and runs at below-normal OS priority
# so background parsing yields cleanly to the game.
_CPU_COUNT = max(1, os.cpu_count() or 1)
FAST_DOWNLOAD_WORKERS = _worker_count(
    "CS_SCOUT_FAST_DOWNLOAD_WORKERS", max(4, min(6, _CPU_COUNT)), 32
)
EXTRACT_CONCURRENCY = _worker_count(
    "CS_SCOUT_EXTRACT_CONCURRENCY", 2, 8
)
_DEFAULT_FAST_PARSE_WORKERS = _default_parse_workers(_CPU_COUNT)
FAST_PARSE_WORKERS = _worker_count(
    "CS_SCOUT_FAST_PARSE_WORKERS", _DEFAULT_FAST_PARSE_WORKERS, 16
)
FAST_PARSE_MEMORY_PER_WORKER_MB = _worker_count(
    "CS_SCOUT_FAST_PARSE_MEMORY_PER_WORKER_MB", 2048, 65536
)
FAST_PARSE_MEMORY_RESERVE_MB = _worker_count(
    "CS_SCOUT_FAST_PARSE_MEMORY_RESERVE_MB", 1024, 65536
)
