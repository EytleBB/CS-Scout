"""Local CS2 Demo session storage, inspection, and multi-player replay pipeline."""

from __future__ import annotations

import inspect
import json
import logging
import math
import ntpath
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pandas as pd
from demoparser2 import DemoParser

import combat
import config
import maps
import parse
import pipeline
import player_json


log = logging.getLogger("local_demo")

SESSION_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_UNSAFE_FILENAME_RE = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]+')
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})

_DEFAULT_MAX_FILES = 0
_DEFAULT_MAX_FILE_BYTES = 1024 * 1024 * 1024
_DEFAULT_MAX_TOTAL_BYTES = 0
_DEFAULT_SESSION_TTL_SECONDS = 24 * 3600
_DEFAULT_WINDOW_MAX_S = 115.0
_DEFAULT_WINDOW_MIN_SPAN_S = 1.0


class LocalDemoError(ValueError):
    """User-correctable validation or inspection error for local demos."""


def _default_local_demo_dir() -> Path:
    raw = getattr(config, "LOCAL_DEMO_DIR", None)
    if raw:
        return Path(str(raw))
    return Path(config.BASE_DIR) / "local_sessions"


def _max_files() -> int:
    return int(getattr(config, "LOCAL_DEMO_MAX_FILES", _DEFAULT_MAX_FILES))


def _max_file_bytes() -> int:
    return int(getattr(config, "LOCAL_DEMO_MAX_FILE_BYTES", _DEFAULT_MAX_FILE_BYTES))


def _max_total_bytes() -> int:
    return int(getattr(config, "LOCAL_DEMO_MAX_TOTAL_BYTES", _DEFAULT_MAX_TOTAL_BYTES))


def _session_ttl_seconds() -> int:
    return int(
        getattr(
            config,
            "LOCAL_DEMO_SESSION_TTL_SECONDS",
            _DEFAULT_SESSION_TTL_SECONDS,
        )
    )


def _normalize_time_window(window_start_s=0.0, window_end_s=None) -> tuple[float, float]:
    """Validate and resolve a round-internal time window [start_s, end_s]."""
    normalizer = getattr(config, "normalize_time_window", None)
    if callable(normalizer):
        return normalizer(window_start_s, window_end_s)

    raw_start = 0.0 if window_start_s is None else window_start_s
    raw_end = float(config.WINDOW_S) if window_end_s is None else window_end_s
    if isinstance(raw_start, bool) or isinstance(raw_end, bool):
        raise ValueError("Time window bounds must be numbers")
    try:
        start = float(raw_start)
        end = float(raw_end)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Time window bounds must be numeric") from exc

    max_s = float(getattr(config, "WINDOW_MAX_S", _DEFAULT_WINDOW_MAX_S))
    min_span_s = float(getattr(config, "WINDOW_MIN_SPAN_S", _DEFAULT_WINDOW_MIN_SPAN_S))
    if not (math.isfinite(start) and math.isfinite(end)):
        raise ValueError("Time window bounds must be finite")
    if start < 0.0 or end > max_s or start >= end:
        raise ValueError(f"Time window must satisfy 0 <= start < end <= {int(max_s)}")
    if (end - start) < min_span_s:
        raise ValueError(f"Time window span must be at least {min_span_s:g}s")
    return start, end


def _accepts_window_kwargs(func) -> bool:
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return "window_start_s" in params and "window_end_s" in params


# ── Session helpers ───────────────────────────────────────────────────────────


def validate_session_id(session_id: str) -> str:
    """Validate a 32-char lowercase hex session ID, raising ValueError if invalid."""
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
        raise LocalDemoError("无效的本地 Demo 会话 ID")
    return session_id


def _session_root(base_dir: Path | str | None = None, *, create: bool = True) -> Path:
    root = Path(base_dir).resolve() if base_dir is not None else _default_local_demo_dir().resolve()
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def _resolve_session_dir(session_id: str, base_dir: Path | str | None = None, *, create_root: bool = False) -> Path:
    validate_session_id(session_id)
    root = _session_root(base_dir, create=create_root)
    candidate = (root / session_id).resolve()
    try:
        if os.path.commonpath([str(root), str(candidate)]) != str(root) or candidate.parent != root:
            raise LocalDemoError("无效的本地 Demo 会话路径")
    except ValueError as exc:
        raise LocalDemoError("无效的本地 Demo 会话路径") from exc
    return candidate


def create_session(base_dir: Path | str | None = None) -> tuple[str, Path]:
    """Create a fresh UUID hex directory for an uploaded local demo session."""
    root = _session_root(base_dir, create=True)
    for _ in range(8):
        session_id = uuid.uuid4().hex
        session_dir = root / session_id
        try:
            session_dir.mkdir(mode=0o700, exist_ok=False)
        except FileExistsError:
            continue
        return session_id, session_dir.resolve()
    raise LocalDemoError("无法创建本地 Demo 会话目录")


def sanitize_demo_filename(
    filename: str,
    *,
    existing: set[str] | None = None,
    index: int | None = None,
) -> str:
    """Strip path traversal/unsafe chars, enforce .dem suffix, and avoid collisions."""
    if not isinstance(filename, str) or not filename.strip():
        raise LocalDemoError("Demo 文件名不能为空")

    raw = filename.replace("\x00", "").strip()
    # Strip both POSIX and Windows directory components regardless of host OS.
    leaf = ntpath.basename(raw.replace("/", "\\")).strip()
    if not leaf or leaf in {".", ".."}:
        stem = "demo"
    else:
        if leaf.casefold().endswith(".dem"):
            stem = leaf[:-4]
        else:
            stem = leaf

    stem = _UNSAFE_FILENAME_RE.sub("_", stem)
    while ".." in stem:
        stem = stem.replace("..", "_")
    stem = stem.strip(" .")
    if len(stem) > 100:
        stem = stem[:100].rstrip(" .")
    if not stem:
        stem = "demo"
    if stem.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        stem = f"demo_{stem}"

    prefix = f"{int(index):02d}_" if index is not None else ""
    candidate = f"{prefix}{stem}.dem"
    if existing is None:
        return candidate

    taken = {str(name).casefold() for name in existing}
    if candidate.casefold() not in taken:
        return candidate
    suffix_num = 2
    while True:
        alt = f"{prefix}{stem}_{suffix_num}.dem"
        if alt.casefold() not in taken:
            return alt
        suffix_num += 1


def write_manifest(session_dir: Path | str, manifest: dict) -> Path:
    """Atomically write manifest.json into an existing session directory."""
    if not isinstance(manifest, dict):
        raise LocalDemoError("Manifest 必须为字典对象")
    directory = Path(session_dir).resolve()
    if not directory.is_dir():
        raise FileNotFoundError(f"本地 Demo 会话目录不存在: {directory}")

    payload = dict(manifest)
    payload.setdefault("created_at", time.time())
    manifest_path = directory / "manifest.json"
    pipeline._write_json_atomic(
        str(manifest_path),
        payload,
        ensure_ascii=False,
        indent=2,
    )
    return manifest_path


def _manifest_created_at(session_dir: Path, manifest: dict | None = None) -> float:
    if isinstance(manifest, dict):
        raw = manifest.get("created_at")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
            return float(raw)
    manifest_path = session_dir / "manifest.json"
    try:
        return float(manifest_path.stat().st_mtime)
    except OSError:
        return float(session_dir.stat().st_mtime)


def _safe_session_file(session_dir: Path, filename: str) -> Path:
    if not isinstance(filename, str) or not filename.strip():
        raise LocalDemoError("会话清单包含无效文件名")
    if "/" in filename or "\\" in filename or "\x00" in filename:
        raise LocalDemoError("会话清单包含非法路径")
    if not filename.casefold().endswith(".dem"):
        raise LocalDemoError("会话清单包含非 .dem 文件")
    resolved = (session_dir / filename).resolve()
    if resolved.parent != session_dir:
        raise LocalDemoError("会话文件路径越界")
    return resolved


def _resolve_manifest_file_paths(session_dir: Path, files: list) -> list[str]:
    resolved_paths: list[str] = []
    for item in files:
        if not isinstance(item, dict):
            raise LocalDemoError("会话文件清单项无效")
        saved_name = item.get("saved_name") or item.get("stored_name")
        if not saved_name:
            raise LocalDemoError("会话文件缺少保存名称")
        file_path = _safe_session_file(session_dir, saved_name)
        if not file_path.is_file():
            raise FileNotFoundError(f"本地 Demo 文件缺失: {saved_name}")
        resolved_paths.append(str(file_path))
    return resolved_paths


def _validate_reference_demo_path(raw_path: object) -> str:
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        raise LocalDemoError("会话清单包含无效引用路径")
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        raise LocalDemoError("引用模式 Demo 路径必须为绝对路径")
    resolved = candidate.resolve()
    if resolved.suffix.casefold() != ".dem":
        raise LocalDemoError("会话清单包含非 .dem 文件")
    if not resolved.exists():
        raise FileNotFoundError(f"本地 Demo 文件缺失: {resolved}")
    if not resolved.is_file() or not stat.S_ISREG(resolved.stat().st_mode):
        raise LocalDemoError(f"引用路径不是有效的 Demo 文件: {resolved}")
    return str(resolved)


def _resolve_reference_paths(container: dict) -> list[str]:
    raw_paths = container.get("paths")
    if isinstance(raw_paths, list) and raw_paths:
        return [_validate_reference_demo_path(p) for p in raw_paths]
    raw_files = container.get("files")
    if isinstance(raw_files, list) and raw_files:
        resolved: list[str] = []
        for item in raw_files:
            if not isinstance(item, dict):
                raise LocalDemoError("会话文件清单项无效")
            resolved.append(_validate_reference_demo_path(item.get("path")))
        return resolved
    raise LocalDemoError("引用会话清单缺少 Demo 文件路径")


def load_manifest(
    session_id: str,
    base_dir: Path | str | None = None,
    *,
    ttl_seconds: float | None = None,
) -> dict:
    """Load and validate a session manifest, enforcing containment and TTL."""
    session_dir = _resolve_session_dir(session_id, base_dir=base_dir, create_root=False)
    manifest_path = session_dir / "manifest.json"
    if not session_dir.is_dir() or not manifest_path.is_file():
        raise FileNotFoundError(f"本地 Demo 会话不存在: {session_id}")

    try:
        with manifest_path.open("r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except json.JSONDecodeError as exc:
        raise LocalDemoError("本地 Demo 会话清单已损坏") from exc

    if not isinstance(manifest, dict):
        raise LocalDemoError("本地 Demo 会话清单格式无效")
    manifest_sid = manifest.get("session_id")
    if manifest_sid is not None and manifest_sid != session_id:
        raise LocalDemoError("本地 Demo 会话 ID 不匹配")

    ttl = float(_session_ttl_seconds() if ttl_seconds is None else ttl_seconds)
    created_at = _manifest_created_at(session_dir, manifest)
    if ttl > 0 and (time.time() - created_at) > ttl:
        raise FileNotFoundError(f"本地 Demo 会话已过期: {session_id}")

    updated = dict(manifest)
    is_reference = manifest.get("storage_mode") == "reference"

    raw_maps = manifest.get("maps")
    resolved_maps: list[dict] | None = None
    if isinstance(raw_maps, list):
        resolved_maps = []
        for group in raw_maps:
            if not isinstance(group, dict):
                raise LocalDemoError("会话地图分组无效")
            if is_reference:
                group_paths = _resolve_reference_paths(group)
            else:
                group_files = group.get("files")
                if not isinstance(group_files, list):
                    raise LocalDemoError("会话地图分组缺少文件列表")
                group_paths = _resolve_manifest_file_paths(session_dir, group_files)
            resolved_maps.append({**group, "paths": group_paths})
        updated["maps"] = resolved_maps

    if is_reference:
        raw_paths = manifest.get("paths")
        files = manifest.get("files")
        if isinstance(raw_paths, list) and raw_paths:
            updated["paths"] = [_validate_reference_demo_path(p) for p in raw_paths]
        elif (
            isinstance(files, list)
            and files
            and any(isinstance(i, dict) and i.get("path") for i in files)
        ):
            updated["paths"] = _resolve_reference_paths(manifest)
        elif resolved_maps:
            default_map = str(manifest.get("map") or "").strip()
            selected_group = next(
                (g for g in resolved_maps if str(g.get("map") or "").strip() == default_map),
                resolved_maps[0],
            )
            updated["paths"] = list(selected_group["paths"])
        else:
            raise LocalDemoError("引用会话清单缺少 Demo 文件路径")
    else:
        files = manifest.get("files")
        if isinstance(files, list):
            updated["paths"] = _resolve_manifest_file_paths(session_dir, files)
        elif resolved_maps:
            default_map = str(manifest.get("map") or "").strip()
            selected_group = next(
                (g for g in resolved_maps if str(g.get("map") or "").strip() == default_map),
                resolved_maps[0],
            )
            updated["paths"] = list(selected_group["paths"])

    return updated


def cleanup_session(session_id: str, base_dir: Path | str | None = None) -> bool:
    """Remove a local demo session directory if it exists."""
    session_dir = _resolve_session_dir(session_id, base_dir=base_dir, create_root=False)
    if not session_dir.exists():
        return False
    shutil.rmtree(session_dir)
    return True


def cleanup_expired_sessions(
    base_dir: Path | str | None = None,
    ttl_seconds: float | None = None,
    *,
    active_session_ids=None,
) -> int:
    """Delete expired local demo sessions, skipping any active session IDs."""
    root = _session_root(base_dir, create=False)
    if not root.is_dir():
        return 0
    ttl = float(_session_ttl_seconds() if ttl_seconds is None else ttl_seconds)
    active = {str(sid) for sid in (active_session_ids or ())}
    now = time.time()
    removed = 0

    for child in root.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        if not SESSION_ID_RE.fullmatch(child.name) or child.name in active:
            continue
        manifest = None
        manifest_path = child / "manifest.json"
        if manifest_path.is_file():
            try:
                with manifest_path.open("r", encoding="utf-8") as handle:
                    parsed = json.load(handle)
                if isinstance(parsed, dict):
                    manifest = parsed
            except (OSError, json.JSONDecodeError):
                manifest = None
        try:
            created_at = _manifest_created_at(child, manifest)
        except OSError:
            continue
        if (now - created_at) > ttl:
            try:
                shutil.rmtree(child)
                removed += 1
            except OSError:
                log.warning("Could not remove expired local demo session %s", child, exc_info=True)
    return removed


# ── Demo inspection ───────────────────────────────────────────────────────────


def _normalize_steamid(raw) -> str | None:
    """Normalize a demo steamid value to a positive decimal string, skipping bots/empty."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, float):
        if not math.isfinite(raw):
            return None
        if raw.is_integer():
            sid = str(int(raw))
        else:
            return None
    elif isinstance(raw, int):
        sid = str(raw)
    else:
        sid = str(raw).strip()
        if sid.endswith(".0") and sid[:-2].isdigit():
            sid = sid[:-2]
    if not sid or sid.casefold() in {"nan", "none", "bot"} or not sid.isdigit():
        return None
    if int(sid) <= 0:
        return None
    return sid


def _normalize_username(raw) -> str:
    if raw is None:
        return ""
    if isinstance(raw, float) and not math.isfinite(raw):
        return ""
    name = str(raw).strip()
    if name.casefold() in {"nan", "none"}:
        return ""
    return name


def _validate_demo_paths(
    demo_paths: list[Path | str],
    display_names: list[str] | None = None,
) -> list[tuple[Path, str, int]]:
    paths = list(demo_paths or [])
    if not paths:
        raise LocalDemoError("至少需要选择一个 .dem 文件")

    max_files = _max_files()
    if max_files > 0 and len(paths) > max_files:
        raise LocalDemoError(f"最多同时分析 {max_files} 个 Demo 文件")

    if display_names is not None and len(display_names) != len(paths):
        raise LocalDemoError("Demo 显示名称数量与文件数量不一致")

    max_file_bytes = _max_file_bytes()
    max_total_bytes = _max_total_bytes()

    checked: list[tuple[Path, str, int]] = []
    total_size = 0
    for idx, raw_path in enumerate(paths):
        if raw_path is None or (isinstance(raw_path, str) and not raw_path.strip()):
            raise LocalDemoError("Demo 文件路径不能为空")
        path = Path(raw_path).resolve()
        display_name = (
            str(display_names[idx]).strip()
            if display_names is not None and str(display_names[idx]).strip()
            else path.name
        )
        if path.suffix.casefold() != ".dem":
            raise LocalDemoError(f"只支持 .dem 文件：{display_name}")
        if not path.is_file() or not stat.S_ISREG(path.stat().st_mode):
            raise LocalDemoError(f"Demo 文件不存在：{display_name}")
        size_bytes = int(path.stat().st_size)
        if size_bytes <= 0:
            raise LocalDemoError(f"Demo 文件为空：{display_name}")
        if max_file_bytes > 0 and size_bytes > max_file_bytes:
            raise LocalDemoError(f"单个 Demo 文件超过大小限制：{display_name}")
        total_size += size_bytes
        checked.append((path, display_name, size_bytes))

    if max_total_bytes > 0 and total_size > max_total_bytes:
        raise LocalDemoError("所选 Demo 文件总大小超过限制")

    return checked


def _collect_demo_players(
    parser: DemoParser,
    rounds: list[dict],
    display_name: str,
) -> dict[str, tuple[str, int]]:
    """Collect all non-bot players and their distinct round counts across freeze-end ticks."""
    fe_ticks = [int(r["fe_tick"]) for r in rounds if "fe_tick" in r]
    if not fe_ticks:
        raise LocalDemoError(f"Demo 中没有可用回合：{display_name}")

    frame = parser.parse_ticks(["steamid", "name"], ticks=fe_ticks)
    if not isinstance(frame, pd.DataFrame):
        frame = pd.DataFrame(frame)
    if frame.empty or "steamid" not in frame.columns:
        raise LocalDemoError(f"Demo 中未识别到有效玩家：{display_name}")

    has_tick = "tick" in frame.columns
    if has_tick:
        frame = frame.sort_values("tick", kind="mergesort")

    has_name = "name" in frame.columns
    steamids = frame["steamid"].tolist()
    names = frame["name"].tolist() if has_name else [""] * len(steamids)
    ticks = frame["tick"].tolist() if has_tick else [None] * len(steamids)

    latest_names: dict[str, str] = {}
    ticks_by_sid: dict[str, set[int]] = {}
    row_counts_by_sid: dict[str, int] = {}

    for row_idx, (raw_sid, raw_name, raw_tick) in enumerate(zip(steamids, names, ticks)):
        sid = _normalize_steamid(raw_sid)
        if sid is None:
            continue
        username = _normalize_username(raw_name)
        if username:
            latest_names[sid] = username
        else:
            latest_names.setdefault(sid, "")

        if has_tick:
            tick_key: int | None = None
            if raw_tick is not None and not isinstance(raw_tick, bool):
                try:
                    tick_float = float(raw_tick)
                    if math.isfinite(tick_float):
                        tick_key = int(tick_float)
                except (TypeError, ValueError, OverflowError):
                    tick_key = None
            ticks_by_sid.setdefault(sid, set()).add(
                tick_key if tick_key is not None else -(row_idx + 1)
            )
        else:
            row_counts_by_sid[sid] = row_counts_by_sid.get(sid, 0) + 1

    if not latest_names:
        raise LocalDemoError(f"Demo 中未识别到有效玩家：{display_name}")

    return {
        sid: (
            name,
            len(ticks_by_sid.get(sid, ())) if has_tick else row_counts_by_sid.get(sid, 0),
        )
        for sid, name in latest_names.items()
    }


def _inspect_one_demo(
    path: Path,
    display_name: str,
    size_bytes: int,
    *,
    available_maps: set[str] | None = None,
) -> dict:
    try:
        parser = DemoParser(str(path))
        header = parser.parse_header() or {}
        map_name = str(header.get("map_name", "")).strip()
        if not map_name:
            raise LocalDemoError(f"Demo 缺少地图信息：{display_name}")
        if available_maps is not None and map_name not in available_maps:
            raise LocalDemoError(
                f"暂不支持地图 {map_name}（{display_name}，未找到对应雷达图资源）"
            )
        events = dict(parser.parse_events(
            ["round_freeze_end", "round_announce_match_start", "round_end"],
            other=["tick"],
        ))
        rounds = parse.get_round_table(events)
        if not rounds:
            raise LocalDemoError(f"Demo 中没有可用回合：{display_name}")
        players = _collect_demo_players(parser, rounds, display_name)
    except (KeyboardInterrupt, SystemExit, GeneratorExit, LocalDemoError):
        raise
    except Exception as exc:
        log.warning("Could not inspect local demo %s: %s", path, exc)
        raise LocalDemoError(f"无法读取 Demo 文件：{display_name}") from exc
    except BaseException as exc:
        log.warning("Could not inspect local demo %s: %s", path, exc)
        raise LocalDemoError(f"无法读取 Demo 文件：{display_name}") from None

    return {
        "name": display_name,
        "saved_name": path.name,
        "path": str(path),
        "size_bytes": size_bytes,
        "map": map_name,
        "rounds": len(rounds),
        "players": players,
    }


def inspect_demos(
    demo_paths: list[Path | str],
    *,
    display_names: list[str] | None = None,
) -> dict:
    """Validate and inspect one or more local .dem files.

    Validates each demo's map against ``maps.available_maps()`` and groups valid
    demos by map so mixed supported maps can be chosen in the UI. Within each
    map group, players are sorted by ``(-rounds, -appearances, username.lower(),
    steamid)``.
    """
    checked = _validate_demo_paths(demo_paths, display_names=display_names)
    available = set(maps.available_maps())
    details = [
        _inspect_one_demo(
            path,
            display_name,
            size_bytes,
            available_maps=available,
        )
        for path, display_name, size_bytes in checked
    ]

    grouped: dict[str, list[dict]] = {}
    for detail in details:
        grouped.setdefault(detail["map"], []).append(detail)

    map_groups: list[dict] = []
    for map_name, group_details in grouped.items():
        appearances: dict[str, int] = {}
        rounds_total: dict[str, int] = {}
        latest_names: dict[str, str] = {}
        for detail in group_details:
            for sid, (name, round_count) in detail["players"].items():
                appearances[sid] = appearances.get(sid, 0) + 1
                rounds_total[sid] = rounds_total.get(sid, 0) + int(round_count)
                if name:
                    latest_names[sid] = name
                else:
                    latest_names.setdefault(sid, "")

        players = [
            {
                "steamid": sid,
                "username": latest_names.get(sid) or sid,
                "rounds": rounds_total[sid],
                "appearances": appearances[sid],
            }
            for sid in appearances
        ]
        players.sort(
            key=lambda item: (
                -item["rounds"],
                -item["appearances"],
                item["username"].lower(),
                item["steamid"],
            )
        )
        files = [
            {
                "name": item["name"],
                "saved_name": item["saved_name"],
                "size_bytes": item["size_bytes"],
                "rounds": item["rounds"],
            }
            for item in group_details
        ]
        map_groups.append({
            "map": map_name,
            "files": files,
            "players": players,
            "paths": [item["path"] for item in group_details],
        })

    map_groups.sort(key=lambda group: (-len(group["files"]), group["map"]))
    default_group = map_groups[0]

    return {
        "map": default_group["map"],
        "total_files": len(details),
        "files": default_group["files"],
        "players": default_group["players"],
        "maps": map_groups,
    }


def _powershell_path() -> str:
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = (
        Path(system_root)
        / "System32"
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe"
    )
    return str(candidate) if candidate.is_file() else "powershell.exe"


def _hidden_creation_flags() -> int:
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def choose_local_demo_files() -> list[Path] | None:
    """Open a Windows multi-file picker for local .dem files (STA PowerShell)."""
    if sys.platform != "win32":
        return None
    script = (
        "$OutputEncoding=[Text.UTF8Encoding]::new($false);"
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$owner=New-Object System.Windows.Forms.Form;"
        "$owner.TopMost=$true;$owner.ShowInTaskbar=$false;$owner.Opacity=0;"
        "$dialog=New-Object System.Windows.Forms.OpenFileDialog;"
        "$dialog.Title='选择 CS2 Demo 文件';"
        "$dialog.Filter='CS2 Demo (*.dem)|*.dem';"
        "$dialog.Multiselect=$true;"
        "$dialog.CheckFileExists=$true;"
        "$result=$dialog.ShowDialog($owner);$owner.Dispose();"
        "if($result -eq [System.Windows.Forms.DialogResult]::OK){"
        "ConvertTo-Json -Compress -InputObject @($dialog.FileNames)}"
    )
    try:
        completed = subprocess.run(
            [_powershell_path(), "-NoProfile", "-STA", "-Command", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
            creationflags=_hidden_creation_flags(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    raw = (completed.stdout or "").strip()
    if completed.returncode != 0 or not raw:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if isinstance(payload, str):
        raw_items = [payload]
    elif isinstance(payload, list):
        raw_items = payload
    else:
        return None
    selected = [
        Path(item).resolve()
        for item in raw_items
        if isinstance(item, str) and item.strip()
    ]
    return selected or None


def _match_reference_group_paths(
    group_files: list[dict],
    remaining: list[tuple[Path, int]],
) -> list[str]:
    resolved_paths: list[str] = []
    for item in group_files:
        explicit_path = item.get("path") if isinstance(item, dict) else None
        if isinstance(explicit_path, str) and explicit_path.strip():
            resolved_paths.append(str(Path(explicit_path).resolve()))
            continue
        target_name = str(item.get("name") or item.get("saved_name") or "")
        target_size = item.get("size_bytes")
        match_idx = None
        for idx, (candidate, size_bytes) in enumerate(remaining):
            if candidate.name == target_name and size_bytes == target_size:
                match_idx = idx
                break
        if match_idx is None:
            for idx, (candidate, _size_bytes) in enumerate(remaining):
                if candidate.name == target_name:
                    match_idx = idx
                    break
        if match_idx is None and remaining:
            match_idx = 0
        if match_idx is None:
            raise LocalDemoError("无法匹配引用会话的 Demo 文件路径")
        matched_path, _ = remaining.pop(match_idx)
        resolved_paths.append(str(matched_path))
    return resolved_paths


def create_reference_session(
    file_paths: list[Path | str],
    base_dir: Path | str | None = None,
) -> tuple[str, Path, dict]:
    """Create a zero-copy reference session pointing directly to external .dem files."""
    checked = _validate_demo_paths(list(file_paths or []))
    paths = [path for path, _display_name, _size_bytes in checked]

    session_id, session_dir = create_session(base_dir=base_dir)
    try:
        inspected = inspect_demos(
            paths,
            display_names=[p.name for p in paths],
        )
        raw_maps = inspected.get("maps")
        if isinstance(raw_maps, list) and raw_maps:
            source_groups = raw_maps
        else:
            source_groups = [{
                "map": inspected["map"],
                "files": inspected["files"],
                "players": inspected["players"],
            }]

        remaining = [(path, size_bytes) for path, _name, size_bytes in checked]
        map_groups: list[dict] = []
        for group in source_groups:
            group_files = list(group.get("files") or [])
            raw_group_paths = group.get("paths")
            if isinstance(raw_group_paths, list) and len(raw_group_paths) == len(group_files):
                group_paths = [str(Path(p).resolve()) for p in raw_group_paths]
            else:
                group_paths = _match_reference_group_paths(group_files, remaining)

            enriched_files = []
            for file_item, resolved_path in zip(group_files, group_paths):
                item_copy = dict(file_item)
                item_copy["path"] = resolved_path
                enriched_files.append(item_copy)

            map_groups.append({
                "map": group["map"],
                "files": enriched_files,
                "players": list(group.get("players") or []),
                "paths": group_paths,
            })

        default_map = str(inspected["map"])
        default_group = next(
            (g for g in map_groups if str(g.get("map")) == default_map),
            map_groups[0],
        )
        total_files = int(
            inspected.get("total_files")
            or sum(len(group["files"]) for group in map_groups)
        )
        manifest = {
            "session_id": session_id,
            "created_at": time.time(),
            "storage_mode": "reference",
            "total_files": total_files,
            "map": default_map,
            "files": list(default_group["files"]),
            "paths": list(default_group["paths"]),
            "players": list(default_group["players"]),
            "maps": map_groups,
        }
        write_manifest(session_dir, manifest)
        return session_id, session_dir, manifest
    except Exception:
        cleanup_session(session_id, base_dir=base_dir)
        raise


# ── Multi-player single-pass analysis ─────────────────────────────────────────


def _normalize_target_players(players) -> list[dict[str, str]]:
    if not isinstance(players, (list, tuple)) or not players:
        raise LocalDemoError("请至少选择一名玩家")

    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in players:
        if not isinstance(item, dict):
            raise LocalDemoError("玩家信息格式无效")
        sid = _normalize_steamid(item.get("steamid"))
        if sid is None:
            raise LocalDemoError("玩家 SteamID 无效")
        if sid in seen:
            continue
        seen.add(sid)
        username = _normalize_username(item.get("username")) or sid
        normalized.append({"steamid": sid, "username": username})

    if not normalized:
        raise LocalDemoError("请至少选择一名有效玩家")
    return normalized


def _call_parse_demo_multi(dem_path: str, steamids: list[str], win_start: float, win_end: float):
    if _accepts_window_kwargs(parse.parse_demo_multi):
        return parse.parse_demo_multi(
            dem_path,
            steamids,
            window_start_s=win_start,
            window_end_s=win_end,
        )
    return parse.parse_demo_multi(dem_path, steamids)


def _call_player_json_build(
    username: str,
    domain: str,
    steamid: str,
    map_name: str,
    rounds: list[dict],
    combat_stats: dict,
    win_start: float,
    win_end: float,
) -> dict:
    if _accepts_window_kwargs(player_json.build):
        payload = player_json.build(
            username,
            domain,
            steamid,
            map_name,
            rounds,
            combat_stats,
            window_start_s=win_start,
            window_end_s=win_end,
        )
    else:
        payload = player_json.build(
            username,
            domain,
            steamid,
            map_name,
            rounds,
            combat_stats,
        )
    payload.setdefault("window_start_s", float(win_start))
    payload.setdefault("window_end_s", float(win_end))
    payload.setdefault("window_s", float(win_end - win_start))
    return payload


def run_local_demos_multi(
    demo_paths: list[Path | str],
    players: list[dict[str, str]],
    map_name: str,
    output_dir: Path | str,
    *,
    progress_cb=None,
    result_cb=None,
    cancel_event=None,
    window_start_s: float = 0.0,
    window_end_s: float | None = None,
) -> dict:
    """Parse local demos once per file for all selected players and emit replay JSONs.

    ``progress_cb``, when supplied, is called as ``progress_cb(step_index, total_steps, message)``.
    ``result_cb``, when supplied, is called once per completed player with the slim result dict.
    """
    pipeline._raise_if_cancelled(cancel_event)

    checked = _validate_demo_paths(demo_paths)
    targets = _normalize_target_players(players)
    win_start, win_end = _normalize_time_window(window_start_s, window_end_s)

    if not isinstance(map_name, str) or map_name.strip() not in set(maps.available_maps()):
        raise LocalDemoError(f"暂不支持地图 {map_name}")
    map_name = map_name.strip()

    steamids = [p["steamid"] for p in targets]
    rounds_by_sid: dict[str, list[dict]] = {sid: [] for sid in steamids}
    combat_by_sid: dict[str, list[dict]] = {sid: [] for sid in steamids}
    demos_with_data: dict[str, int] = {sid: 0 for sid in steamids}

    total_demos = len(checked)
    parsed_demo_count = 0

    for dem_idx, (path, display_name, _size_bytes) in enumerate(checked):
        pipeline._raise_if_cancelled(cancel_event)
        if progress_cb is not None:
            progress_cb(
                dem_idx,
                total_demos,
                f"正在解析 Demo {dem_idx + 1}/{total_demos}：{display_name}",
            )
        try:
            records_by_sid, parser, evts, classified_by = _call_parse_demo_multi(
                str(path), steamids, win_start, win_end
            )
            combat_map = combat.parse_combat_stats_multi(
                parser, evts, steamids, classified_by
            )
        except (KeyboardInterrupt, SystemExit, GeneratorExit, pipeline.AnalysisCancelled):
            raise
        except BaseException as exc:
            log.warning("Local demo parse failed for %s: %s", path, exc, exc_info=True)
            continue

        parsed_demo_count += 1
        for sid in steamids:
            recs = list(records_by_sid.get(sid) or [])
            if recs:
                pipeline.assemble_round_offset(recs, dem_idx)
                rounds_by_sid[sid].extend(recs)
                demos_with_data[sid] += 1
            stats = combat_map.get(sid) if isinstance(combat_map, dict) else None
            if isinstance(stats, dict) and stats.get("total_rounds", 0) > 0:
                combat_by_sid[sid].append(stats)

    pipeline._raise_if_cancelled(cancel_event)
    if progress_cb is not None:
        progress_cb(total_demos, total_demos, "正在生成回放数据…")

    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    results: list[dict] = []
    failed: list[dict] = []

    for player in targets:
        pipeline._raise_if_cancelled(cancel_event)
        sid = player["steamid"]
        username = player["username"]
        domain = f"local_{sid}"
        rounds = rounds_by_sid[sid]

        if not rounds:
            reason = (
                "所选 Demo 解析失败"
                if parsed_demo_count == 0
                else "所选 Demo 或时间段内没有有效回合数据"
            )
            failed.append({"username": username, "steamid": sid, "reason": reason})
            continue

        agg_combat = combat.aggregate_combat_stats(combat_by_sid[sid]) or {
            "kd": 0.0,
            "awp_rate": 0.0,
        }
        payload = _call_player_json_build(
            username, domain, sid, map_name, rounds, agg_combat, win_start, win_end
        )
        payload["demos_found"] = demos_with_data[sid]

        if payload["round_count"] <= 0:
            failed.append({
                "username": username,
                "steamid": sid,
                "reason": "所选 Demo 或时间段内没有有效回合数据",
            })
            continue

        player_path = out_dir / f"player_{domain}.json"
        pipeline._write_json_atomic(
            str(player_path),
            payload,
            ensure_ascii=False,
        )

        entry = {
            "username": username,
            "domain": domain,
            "steamid": sid,
            "player_json": f"/output/player_{domain}.json",
            "combat_stats": payload["combat_stats"],
            "demos_found": payload["demos_found"],
            "round_count": payload["round_count"],
        }
        results.append(entry)
        if result_cb is not None:
            result_cb(entry)

    pipeline._raise_if_cancelled(cancel_event)
    summary = {
        "platform": "localdemos",
        "map": map_name,
        "max_demos": total_demos,
        "mode": "localdemos",
        "window_start_s": float(win_start),
        "window_end_s": float(win_end),
        "results": results,
        "failed": failed,
    }
    pipeline._write_json_atomic(
        str(out_dir / "analysis_summary.json"),
        summary,
        ensure_ascii=False,
        indent=2,
    )
    return summary
