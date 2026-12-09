"""Perfect World -> CS-Scout replay pipeline used by the local merged app."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
import inspect
import json
import logging
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Callable

from .demo_io import download_and_extract, verify_downloadable
from .pwa_client import (
    PerfectWorldClient,
    PerfectWorldDependencyError,
    PerfectWorldPlayer,
    PerfectWorldSigningBlockedError,
    normalize_map_name,
    validate_steamid,
)


ROOT = (
    Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parents[1]
)
SERVER_DIR = ROOT / "server"
DEFAULT_DEMO_DIR = Path(os.getenv(
    "CS_SCOUT_PWA_DEMO_DIR",
    Path(__file__).resolve().parent / "demos",
))
DEFAULT_OUTPUT_DIR = Path(os.getenv(
    "CS_SCOUT_PWA_OUTPUT_DIR",
    Path(__file__).resolve().parent / "output",
))
DEFAULT_COMBAT_STATS = {"kd": 0.0, "awp_rate": 0.0}
PWA_DISCOVERY_WORKERS = 5
PWA_DOWNLOAD_WORKERS = 6


def _default_parse_workers(cpu_count: int) -> int:
    """Two cores per parser; clamp to 1..4 so many-core CPUs stay responsive."""
    return max(1, min(4, max(1, int(cpu_count)) // 2))


PWA_PARSE_WORKERS = _default_parse_workers(os.cpu_count() or 1)
PWA_PARSE_MEMORY_PER_WORKER_MB = 2048
PWA_PARSE_MEMORY_RESERVE_MB = 768

log = logging.getLogger("pwa-pipeline")
_NON_CATCHABLE_BASE = (KeyboardInterrupt, SystemExit, GeneratorExit)


def _lower_worker_process_priority() -> None:
    """Lower parse worker OS priority so foreground games stay smooth."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            below_normal = 0x00004000
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.argtypes = []
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.SetPriorityClass.restype = wintypes.BOOL
            kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), below_normal)
        elif hasattr(os, "nice"):
            os.nice(5)
    except Exception:
        pass


class AnalysisCancelled(RuntimeError):
    """Raised when the current Perfect World analysis is cancelled."""


def _raise_if_cancelled(cancel_event) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise AnalysisCancelled("分析已取消")


def _load_cs_scout_modules():
    server_path = str(SERVER_DIR)
    if server_path not in sys.path:
        sys.path.insert(0, server_path)
    import combat
    import maps
    import parse
    import player_json

    return combat, maps, parse, player_json


def _normalize_time_window(
    window_start_s: float | None = 0.0,
    window_end_s: float | None = None,
) -> tuple[float, float]:
    server_path = str(SERVER_DIR)
    if server_path not in sys.path:
        sys.path.insert(0, server_path)
    import config

    return config.normalize_time_window(window_start_s, window_end_s)


def _accepts_window_kwargs(fn) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return "window_start_s" in sig.parameters and "window_end_s" in sig.parameters


def _call_with_window(fn, *args, window_start_s: float, window_end_s: float):
    if _accepts_window_kwargs(fn):
        return fn(
            *args,
            window_start_s=window_start_s,
            window_end_s=window_end_s,
        )
    return fn(*args)


def _write_json_atomic(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}-", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(payload, output, ensure_ascii=False, indent=2)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        Path(temporary_name).unlink(missing_ok=True)
        raise


def _worker_count(value, default: int, maximum: int) -> int:
    try:
        resolved = int(default if value is None else value)
    except (TypeError, ValueError, OverflowError):
        resolved = default
    return max(1, min(maximum, resolved))


def _available_memory_bytes() -> int | None:
    if os.name == "nt":
        try:
            import ctypes

            class MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MemoryStatusEx()
            status.dwLength = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullAvailPhys)
        except Exception:
            pass
    try:
        return int(os.sysconf("SC_PAGE_SIZE")) * int(os.sysconf("SC_AVPHYS_PAGES"))
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return None


def _memory_safe_parse_workers(requested: int) -> int:
    available = _available_memory_bytes()
    if not available:
        return requested
    mib = 1024 ** 2
    reserve = PWA_PARSE_MEMORY_RESERVE_MB * mib
    per_worker = PWA_PARSE_MEMORY_PER_WORKER_MB * mib
    return max(1, min(requested, max(0, available - reserve) // per_worker))


def _parse_player_output(
    player_index: int,
    player: PerfectWorldPlayer,
    demos_and_files: list[tuple[str, list[str]]],
    normalized_map: str,
    result_dir: str,
    demos_found: int,
    window_start_s: float = 0.0,
    window_end_s: float | None = None,
    *,
    progress_step_cb: Callable[[int, str], None] | None = None,
) -> tuple[int, dict[str, object] | None, dict[str, str] | None]:
    """Picklable worker: parse one player's demos and write its final JSON."""
    start_s, end_s = _normalize_time_window(window_start_s, window_end_s)
    combat, _maps, parse, player_json = _load_cs_scout_modules()
    rounds: list[dict] = []
    parsed_stats: list[dict] = []
    parsed_demo_count = 0
    total_dem_files = sum(len(files) for _match_id, files in demos_and_files)
    current_dem_file = 0

    for _match_id, dem_files in demos_and_files:
        for dem_file in dem_files:
            current_dem_file += 1
            if progress_step_cb is not None and total_dem_files > 0:
                progress_step_cb(4, f"解析 Demo {current_dem_file}/{total_dem_files}…")
            if hasattr(parse, "parse_demo_with_context") and hasattr(
                combat, "parse_combat_stats_from_context"
            ):
                try:
                    records, parser, events, classified = _call_with_window(
                        parse.parse_demo_with_context,
                        dem_file,
                        player.steamid,
                        window_start_s=start_s,
                        window_end_s=end_s,
                    )
                except Exception:
                    records, parser, events, classified = [], None, None, None
                try:
                    stats = (
                        combat.parse_combat_stats_from_context(
                            parser, events, player.steamid, classified
                        )
                        if parser is not None and events is not None
                        else None
                    )
                except Exception:
                    stats = None
            else:
                try:
                    records = _call_with_window(
                        parse.parse_demo,
                        dem_file,
                        player.steamid,
                        window_start_s=start_s,
                        window_end_s=end_s,
                    ) or []
                except Exception:
                    records = []
                try:
                    stats = combat.parse_combat_stats(dem_file, player.steamid)
                except Exception:
                    stats = None
            if stats is not None:
                parsed_stats.append(stats)
            if not records:
                continue
            for record in records:
                record["official_num"] += parsed_demo_count * 1000
            rounds.extend(records)
            parsed_demo_count += 1

    if not rounds:
        return player_index, None, {
            "username": player.nickname,
            "reason": "历史 Demo 中没有解析出可用回合",
        }

    if progress_step_cb is not None:
        progress_step_cb(5, "生成回放数据…")
    cstats = combat.aggregate_combat_stats(parsed_stats) or DEFAULT_COMBAT_STATS.copy()
    domain = f"pwa_{player.steamid}"
    payload = _call_with_window(
        player_json.build,
        player.nickname,
        domain,
        player.steamid,
        normalized_map,
        rounds,
        cstats,
        window_start_s=start_s,
        window_end_s=end_s,
    )
    payload["platform"] = "perfectworld"
    payload["demos_found"] = demos_found
    player_path = Path(result_dir) / f"player_{domain}.json"
    _write_json_atomic(player_path, payload)
    result = {
        "username": player.nickname,
        "domain": domain,
        "player_json": str(player_path),
        "combat_stats": cstats,
        "demos_found": demos_found,
        "round_count": payload["round_count"],
    }
    return player_index, result, None


def _parse_single_target_demo(
    dem_file: str,
    steamid: str,
    start_s: float,
    end_s: float,
    parse,
    combat,
) -> tuple[list[dict], dict | None]:
    if hasattr(parse, "parse_demo_with_context") and hasattr(
        combat, "parse_combat_stats_from_context"
    ):
        try:
            records, parser, events, classified = _call_with_window(
                parse.parse_demo_with_context,
                dem_file,
                steamid,
                window_start_s=start_s,
                window_end_s=end_s,
            )
        except (*_NON_CATCHABLE_BASE, AnalysisCancelled):
            raise
        except BaseException:
            log.exception("Demo parse failed unexpectedly: %s", dem_file)
            records, parser, events, classified = [], None, None, None
        try:
            stats = (
                combat.parse_combat_stats_from_context(
                    parser, events, steamid, classified
                )
                if parser is not None and events is not None
                else None
            )
        except (*_NON_CATCHABLE_BASE, AnalysisCancelled):
            raise
        except BaseException:
            log.exception("Combat parse failed unexpectedly: %s", dem_file)
            stats = None
        return list(records or []), stats

    try:
        records = _call_with_window(
            parse.parse_demo,
            dem_file,
            steamid,
            window_start_s=start_s,
            window_end_s=end_s,
        ) or []
    except (*_NON_CATCHABLE_BASE, AnalysisCancelled):
        raise
    except BaseException:
        log.exception("Demo parse failed unexpectedly: %s", dem_file)
        records = []
    try:
        stats = combat.parse_combat_stats(dem_file, steamid)
    except (*_NON_CATCHABLE_BASE, AnalysisCancelled):
        raise
    except BaseException:
        log.exception("Combat parse failed unexpectedly: %s", dem_file)
        stats = None
    return list(records), stats


def _parse_demo_group_worker(
    dem_file: str,
    targets: tuple[tuple[int, str, int, int], ...],
    window_start_s: float = 0.0,
    window_end_s: float | None = None,
) -> list[dict[str, object]]:
    """Picklable worker: decode one demo once for every player sharing it."""
    start_s, end_s = _normalize_time_window(window_start_s, window_end_s)
    combat, _maps, parse, _player_json = _load_cs_scout_modules()

    if (
        len(targets) > 1
        and hasattr(parse, "parse_demo_multi")
        and hasattr(combat, "parse_combat_stats_multi")
    ):
        steamids = [steamid for _idx, steamid, _d_order, _f_order in targets]
        records_by: dict[str, list] = {}
        stats_by: dict[str, dict | None] = {}
        parser = None
        events = None
        classified_by: dict[str, list] = {}
        try:
            records_by, parser, events, classified_by = _call_with_window(
                parse.parse_demo_multi,
                dem_file,
                steamids,
                window_start_s=start_s,
                window_end_s=end_s,
            )
        except (*_NON_CATCHABLE_BASE, AnalysisCancelled):
            raise
        except BaseException:
            log.exception("Shared demo parse failed unexpectedly: %s", dem_file)
            records_by = {}
            parser = None
            events = None
            classified_by = {}
        if parser is not None and events is not None:
            try:
                stats_by = combat.parse_combat_stats_multi(
                    parser, events, steamids, classified_by
                )
            except (*_NON_CATCHABLE_BASE, AnalysisCancelled):
                raise
            except BaseException:
                log.exception("Shared combat parse failed unexpectedly: %s", dem_file)
                stats_by = {}
        return [
            {
                "player_index": player_index,
                "demo_order": demo_order,
                "file_order": file_order,
                "dem_file": dem_file,
                "records": list(records_by.get(str(steamid)) or []),
                "combat_stats": stats_by.get(str(steamid)),
            }
            for player_index, steamid, demo_order, file_order in targets
        ]

    produced: list[dict[str, object]] = []
    for player_index, steamid, demo_order, file_order in targets:
        records, stats = _parse_single_target_demo(
            dem_file, steamid, start_s, end_s, parse, combat
        )
        produced.append({
            "player_index": player_index,
            "demo_order": demo_order,
            "file_order": file_order,
            "dem_file": dem_file,
            "records": records,
            "combat_stats": stats,
        })
    return produced


def _finalize_player_output(
    player_index: int,
    player: PerfectWorldPlayer,
    entries: list[dict[str, object]],
    normalized_map: str,
    result_dir: Path,
    demos_found: int,
    start_s: float,
    end_s: float,
    combat,
    player_json,
) -> tuple[int, dict[str, object] | None, dict[str, str] | None]:
    """Assemble one player's parsed demo entries in deterministic order."""
    rounds: list[dict] = []
    parsed_stats: list[dict] = []
    parsed_demo_count = 0
    for entry in sorted(
        entries, key=lambda item: (int(item["demo_order"]), int(item["file_order"]))
    ):
        stats = entry.get("combat_stats")
        if stats is not None:
            parsed_stats.append(stats)
        records = entry.get("records") or []
        if not records:
            continue
        for record in records:
            record["official_num"] += parsed_demo_count * 1000
        rounds.extend(records)
        parsed_demo_count += 1

    if not rounds:
        return player_index, None, {
            "username": player.nickname,
            "reason": "历史 Demo 中没有解析出可用回合",
        }

    cstats = combat.aggregate_combat_stats(parsed_stats) or DEFAULT_COMBAT_STATS.copy()
    domain = f"pwa_{player.steamid}"
    payload = _call_with_window(
        player_json.build,
        player.nickname,
        domain,
        player.steamid,
        normalized_map,
        rounds,
        cstats,
        window_start_s=start_s,
        window_end_s=end_s,
    )
    payload["platform"] = "perfectworld"
    payload["demos_found"] = demos_found
    player_path = result_dir / f"player_{domain}.json"
    _write_json_atomic(player_path, payload)
    result = {
        "username": player.nickname,
        "domain": domain,
        "player_json": str(player_path),
        "combat_stats": cstats,
        "demos_found": demos_found,
        "round_count": payload["round_count"],
    }
    return player_index, result, None


def probe(
    steamid: str,
    access_token: str,
    map_name: str,
    max_demos: int,
    *,
    client: PerfectWorldClient | None = None,
) -> list[dict[str, str | None]]:
    pwa = client or PerfectWorldClient(steamid, access_token)
    demos = pwa.discover(map_name=map_name, limit=max_demos)
    # Signed URLs contain the token and signature, so probe output exposes only
    # non-secret identifiers.
    return [
        {"match_id": demo.match_id, "map": demo.map_name}
        for demo in demos
    ]


def run(
    steamid: str,
    access_token: str,
    map_name: str,
    max_demos: int,
    *,
    player_name: str | None = None,
    demo_dir: str | os.PathLike[str] = DEFAULT_DEMO_DIR,
    output_dir: str | os.PathLike[str] = DEFAULT_OUTPUT_DIR,
    client: PerfectWorldClient | None = None,
    downloader: Callable[..., list[str]] = download_and_extract,
    require_public_dns: bool = True,
    progress: Callable[[str], None] | None = None,
    window_start_s: float = 0.0,
    window_end_s: float | None = None,
) -> dict[str, object]:
    safe_steamid = validate_steamid(steamid)
    normalized_map = normalize_map_name(map_name)
    if normalized_map is None:
        raise ValueError(f"不支持的地图：{map_name}")
    if not 1 <= int(max_demos) <= 10:
        raise ValueError("max_demos 必须在 1 到 10 之间")
    start_s, end_s = _normalize_time_window(window_start_s, window_end_s)

    combat, maps, parse, player_json = _load_cs_scout_modules()
    maps.load_map(normalized_map)
    pwa = client or PerfectWorldClient(safe_steamid, access_token)
    emit = progress or (lambda _message: None)

    emit("正在查询完美平台对局…")
    demos = pwa.discover(map_name=normalized_map, limit=int(max_demos))
    if not demos:
        raise RuntimeError(f"没有找到 {normalized_map} 的可用 Demo")

    player_demo_dir = Path(demo_dir).resolve() / safe_steamid
    rounds: list[dict] = []
    parsed_stats: list[dict] = []
    parsed_demo_count = 0
    failed_matches: list[str] = []

    for demo_index, demo in enumerate(demos):
        emit(f"正在下载 Demo {demo_index + 1}/{len(demos)}…")
        try:
            dem_files = downloader(
                demo.match_id,
                demo.demo_url,
                player_demo_dir,
                headers=pwa.build_download_headers(),
                require_public_dns=require_public_dns,
            )
        except Exception:
            failed_matches.append(demo.match_id)
            continue
        for dem_file in dem_files:
            emit(f"正在解析 Demo {demo_index + 1}/{len(demos)}…")
            try:
                records = _call_with_window(
                    parse.parse_demo,
                    dem_file,
                    safe_steamid,
                    window_start_s=start_s,
                    window_end_s=end_s,
                ) or []
            except (*_NON_CATCHABLE_BASE, AnalysisCancelled):
                raise
            except BaseException:
                log.exception("Demo parse failed unexpectedly: %s", dem_file)
                records = []
            try:
                stats = combat.parse_combat_stats(dem_file, safe_steamid)
            except (*_NON_CATCHABLE_BASE, AnalysisCancelled):
                raise
            except BaseException:
                log.exception("Combat parse failed unexpectedly: %s", dem_file)
                stats = None
            if stats is not None:
                parsed_stats.append(stats)
            if not records:
                continue
            for record in records:
                record["official_num"] += parsed_demo_count * 1000
            rounds.extend(records)
            parsed_demo_count += 1

    if not rounds:
        raise RuntimeError("Demo 已查询，但没有解析出目标玩家的可用回合")

    cstats = combat.aggregate_combat_stats(parsed_stats) or DEFAULT_COMBAT_STATS.copy()
    domain = f"pwa_{safe_steamid}"
    display_name = (player_name or safe_steamid).strip() or safe_steamid
    payload = _call_with_window(
        player_json.build,
        display_name,
        domain,
        safe_steamid,
        normalized_map,
        rounds,
        cstats,
        window_start_s=start_s,
        window_end_s=end_s,
    )
    payload["platform"] = "perfectworld"
    payload["demos_found"] = len(demos)

    result_dir = Path(output_dir).resolve()
    player_path = result_dir / f"player_{domain}.json"
    summary_path = result_dir / "analysis_summary.json"
    summary = {
        "platform": "perfectworld",
        "map": normalized_map,
        "max_demos": int(max_demos),
        "window_start_s": start_s,
        "window_end_s": end_s,
        "failed_matches": failed_matches,
        "results": [
            {
                "username": display_name,
                "domain": domain,
                "player_json": str(player_path),
                "combat_stats": cstats,
                "demos_found": len(demos),
                "round_count": payload["round_count"],
            }
        ],
    }
    _write_json_atomic(player_path, payload)
    _write_json_atomic(summary_path, summary)
    emit("完美平台实验分析完成。")
    return summary


def _accepts_progress_cb(fn) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return "progress_cb" in sig.parameters


def run_roster(
    players: list[PerfectWorldPlayer],
    account_steamid: str,
    access_token: str,
    map_name: str,
    max_demos: int,
    *,
    current_match_id: str | None = None,
    target_scope: str | None = None,
    source: str = "auto_current_match",
    demo_dir: str | os.PathLike[str] = DEFAULT_DEMO_DIR,
    output_dir: str | os.PathLike[str] = DEFAULT_OUTPUT_DIR,
    client: PerfectWorldClient | None = None,
    downloader: Callable[..., list[str]] = download_and_extract,
    verifier: Callable[..., dict[str, object]] = verify_downloadable,
    verify_only: bool = False,
    require_public_dns: bool = True,
    progress: Callable[[str], None] | None = None,
    progress_cb: Callable[[int, int, str, int, str], None] | None = None,
    discovery_workers: int | None = None,
    download_workers: int | None = None,
    parse_workers: int | None = None,
    cancel_event=None,
    window_start_s: float = 0.0,
    window_end_s: float | None = None,
) -> dict[str, object]:
    """Analyze a resolved roster with shared Demo downloads."""
    _raise_if_cancelled(cancel_event)
    total_started = time.perf_counter()
    safe_account = validate_steamid(account_steamid)
    normalized_map = normalize_map_name(map_name)
    if normalized_map is None:
        raise ValueError(f"不支持的地图：{map_name}")
    if not 1 <= int(max_demos) <= 10:
        raise ValueError("max_demos 必须在 1 到 10 之间")
    start_s, end_s = _normalize_time_window(window_start_s, window_end_s)

    ordered_players: list[PerfectWorldPlayer] = []
    seen_players: set[str] = set()
    for player in players:
        steamid = validate_steamid(player.steamid)
        if steamid in seen_players:
            continue
        seen_players.add(steamid)
        ordered_players.append(
            PerfectWorldPlayer(
                str(player.player_id),
                steamid,
                str(player.nickname).strip() or steamid,
            )
        )
    if not ordered_players or len(ordered_players) > 10:
        raise ValueError("自动识别的侦察目标数量必须在 1 到 10 之间")

    _combat, maps, _parse, _player_json = _load_cs_scout_modules()
    maps.load_map(normalized_map)
    pwa = client or PerfectWorldClient(safe_account, access_token)
    raw_emit = progress or (lambda _message: None)
    total_players = len(ordered_players)
    progress_lock = threading.Lock()

    def emit(message: str) -> None:
        _raise_if_cancelled(cancel_event)
        raw_emit(message)
        _raise_if_cancelled(cancel_event)

    def emit_player(player_index: int, step: int, msg: str) -> None:
        if progress_cb is None:
            return
        if cancel_event is not None and cancel_event.is_set():
            return
        target_player = ordered_players[player_index]
        with progress_lock:
            progress_cb(
                player_index,
                total_players,
                target_player.nickname,
                step,
                msg,
            )
    result_dir = Path(output_dir).resolve()
    shared_demo_dir = Path(demo_dir).resolve() / "shared"
    discovery_worker_count = _worker_count(
        discovery_workers,
        os.getenv("CS_SCOUT_PWA_DISCOVERY_WORKERS", PWA_DISCOVERY_WORKERS),
        5,
    )
    download_worker_count = _worker_count(
        download_workers,
        os.getenv("CS_SCOUT_PWA_DOWNLOAD_WORKERS", PWA_DOWNLOAD_WORKERS),
        12,
    )
    parse_worker_count = _worker_count(
        parse_workers,
        os.getenv("CS_SCOUT_PWA_PARSE_WORKERS", PWA_PARSE_WORKERS),
        4,
    )
    if parse_workers is None:
        parse_worker_count = _memory_safe_parse_workers(parse_worker_count)

    emit(f"已识别 {len(ordered_players)} 名目标，正在查询历史对局…")
    discovery_started = time.perf_counter()
    discoveries: dict[str, list] = {}
    failure_by_index: dict[int, dict[str, str]] = {}
    shared_detail_cache: dict[str, tuple[str | None, int | str | None, bool, str | None] | None] = {}
    shared_detail_lock = threading.Lock()

    def discover_player(player_index, player):
        _raise_if_cancelled(cancel_event)
        discovery_client = (
            pwa if client is not None
            else PerfectWorldClient(
                safe_account,
                access_token,
                detail_cache=shared_detail_cache,
                detail_cache_lock=shared_detail_lock,
            )
        )
        result = discovery_client.discover(
                map_name=normalized_map,
                limit=int(max_demos),
                target_steamid=player.steamid,
            )
        _raise_if_cancelled(cancel_event)
        return player_index, result

    completed_discoveries = 0
    for index in range(total_players):
        emit_player(index, 1, "正在查询对局列表…")
    with ThreadPoolExecutor(
        max_workers=min(discovery_worker_count, len(ordered_players)),
        thread_name_prefix="pwa-discovery",
    ) as discovery_pool:
        discovery_futures = {
            discovery_pool.submit(discover_player, index, player): (index, player)
            for index, player in enumerate(ordered_players)
        }
        try:
            for future in as_completed(discovery_futures):
                _raise_if_cancelled(cancel_event)
                index, player = discovery_futures[future]
                try:
                    _returned_index, demos = future.result()
                    discoveries[player.steamid] = demos
                except AnalysisCancelled:
                    raise
                except PerfectWorldSigningBlockedError as exc:
                    discoveries[player.steamid] = []
                    failure_by_index[index] = {
                        "username": player.nickname,
                        "reason": str(exc),
                        "discovered_match_ids": list(exc.discovered_match_ids),
                    }
                    emit_player(index, 6, "失败")
                except PerfectWorldDependencyError as exc:
                    discoveries[player.steamid] = []
                    failure_by_index[index] = {
                        "username": player.nickname,
                        "reason": str(exc),
                    }
                    emit_player(index, 6, "失败")
                except Exception:
                    discoveries[player.steamid] = []
                    failure_by_index[index] = {
                        "username": player.nickname,
                        "reason": "历史对局查询失败",
                    }
                    emit_player(index, 6, "失败")
                completed_discoveries += 1
                emit(
                    f"历史对局查询完成（{completed_discoveries}/{len(ordered_players)}）…"
                )
        finally:
            if cancel_event is not None and cancel_event.is_set():
                for future in discovery_futures:
                    future.cancel()
    discovery_seconds = time.perf_counter() - discovery_started

    # Several detected players often share old matches. Cache by match id so a
    # 100–200 MB archive is downloaded and extracted only once.
    download_cache: dict[str, list[str]] = {}
    failed_downloads: set[str] = set()
    unique_demos = {}
    for player in ordered_players:
        for demo in discoveries.get(player.steamid, []):
            unique_demos.setdefault(demo.match_id, demo)
    total_unique = len(unique_demos)
    download_started = time.perf_counter()
    download_headers = pwa.build_download_headers() if unique_demos else {}

    if verify_only:
        verify_cache: dict[str, dict[str, object]] = {}

        def verify_one_demo(demo):
            _raise_if_cancelled(cancel_event)
            probe_result = verifier(
                demo.match_id,
                demo.demo_url,
                headers=dict(download_headers),
                require_public_dns=require_public_dns,
            )
            _raise_if_cancelled(cancel_event)
            return demo.match_id, probe_result

        completed_verifies = 0
        if unique_demos:
            with ThreadPoolExecutor(
                max_workers=min(download_worker_count, total_unique),
                thread_name_prefix="pwa-verify",
            ) as verify_pool:
                verify_futures = {
                    verify_pool.submit(verify_one_demo, demo): demo
                    for demo in unique_demos.values()
                }
                try:
                    for future in as_completed(verify_futures):
                        _raise_if_cancelled(cancel_event)
                        demo = verify_futures[future]
                        try:
                            match_id, probe_result = future.result()
                            verify_cache[match_id] = probe_result
                        except AnalysisCancelled:
                            raise
                        except Exception:
                            verify_cache[demo.match_id] = {
                                "match_id": demo.match_id,
                                "downloadable": False,
                                "status_code": None,
                                "content_length": None,
                                "content_type": None,
                                "method": "HEAD",
                                "reason": "Demo 校验异常",
                            }
                        completed_verifies += 1
                        emit(
                            f"已校验 Demo 可下载性（{completed_verifies}/{total_unique}）…"
                        )
                finally:
                    if cancel_event is not None and cancel_event.is_set():
                        for future in verify_futures:
                            future.cancel()
        verify_seconds = time.perf_counter() - download_started

        verify_results: list[dict[str, object]] = []
        for player_index, player in enumerate(ordered_players):
            demos = discoveries.get(player.steamid, [])
            if not demos:
                if player_index not in failure_by_index:
                    failure_by_index[player_index] = {
                        "username": player.nickname,
                        "reason": "该地图没有可用历史 Demo",
                    }
                    emit_player(player_index, 6, "失败")
                continue
            checked = [
                verify_cache[demo.match_id]
                for demo in demos
                if demo.match_id in verify_cache
            ]
            ok_count = sum(1 for item in checked if item.get("downloadable"))
            if ok_count > 0:
                verify_results.append(
                    {
                        "username": player.nickname,
                        "steamid": player.steamid,
                        "domain": f"pwa_{player.steamid}",
                        "verify_only": True,
                        "demos_found": len(demos),
                        "demos_downloadable": ok_count,
                        "verified_demos": checked,
                    }
                )
                emit_player(player_index, 6, "完成")
            else:
                first_reason = next(
                    (str(item["reason"]) for item in checked if item.get("reason")),
                    "下载校验未通过",
                )
                failure_by_index[player_index] = {
                    "username": player.nickname,
                    "reason": f"发现 {len(demos)} 场 Demo，校验失败：{first_reason}",
                }
                emit_player(player_index, 6, "失败")

        failed = [failure_by_index[index] for index in sorted(failure_by_index)]
        downloadable_unique = sum(
            1 for item in verify_cache.values() if item.get("downloadable")
        )
        summary = {
            "platform": "perfectworld",
            "source": str(source),
            "verify_only": True,
            "current_match_id": current_match_id,
            "target_scope": target_scope,
            "map": normalized_map,
            "max_demos": int(max_demos),
            "targets_detected": len(ordered_players),
            "unique_demos_downloaded": 0,
            "unique_demos_verified": len(verify_cache),
            "unique_demos_downloadable": downloadable_unique,
            "workers": {
                "discovery": discovery_worker_count,
                "download": download_worker_count,
                "parse": 0,
            },
            "timings_s": {
                "discovery": round(discovery_seconds, 2),
                "download_extract": round(verify_seconds, 2),
                "parse_build": 0.0,
                "total": round(time.perf_counter() - total_started, 2),
            },
            "failed": failed,
            "results": verify_results,
        }
        emit(
            f"Demo 下载校验完成（未实际下载）：{len(verify_results)} 人可下载"
            f"（共 {downloadable_unique}/{total_unique} 个 Demo 可用）。"
        )
        return summary

    match_to_players: dict[str, list[int]] = {}
    player_dl_total: dict[int, int] = {}
    player_dl_done: dict[int, int] = {}
    player_last_pct: dict[int, int] = {}
    dl_state_lock = threading.Lock()
    for player_index, player in enumerate(ordered_players):
        demos = discoveries.get(player.steamid, [])
        if not demos:
            if player_index not in failure_by_index:
                failure_by_index[player_index] = {
                    "username": player.nickname,
                    "reason": "该地图没有可用历史 Demo",
                }
                emit_player(player_index, 6, "失败")
            continue
        player_dl_total[player_index] = len(demos)
        player_dl_done[player_index] = 0
        player_last_pct[player_index] = -1
        for demo in demos:
            match_to_players.setdefault(demo.match_id, []).append(player_index)
        emit_player(player_index, 3, f"下载 Demo 0/{len(demos)}…")

    supports_dl_progress = _accepts_progress_cb(downloader)

    def _on_download_bytes(match_id: str, downloaded: int, total: int) -> None:
        if progress_cb is None or not total or total <= 0:
            return
        pct = int(min(100, max(0, round(100.0 * float(downloaded) / float(total)))))
        pending: list[tuple[int, str]] = []
        with dl_state_lock:
            for p_idx in match_to_players.get(match_id, ()):
                prev = player_last_pct.get(p_idx, -1)
                if pct >= 100 or prev < 0 or (pct - prev) >= 5:
                    player_last_pct[p_idx] = pct
                    n = player_dl_total[p_idx]
                    k = min(n, player_dl_done[p_idx] + 1)
                    pending.append((p_idx, f"下载 Demo {k}/{n} · {pct}%…"))
        for p_idx, msg in pending:
            emit_player(p_idx, 3, msg)

    def download_demo(demo):
        _raise_if_cancelled(cancel_event)
        dl_kwargs = {
            "headers": dict(download_headers),
            "require_public_dns": require_public_dns,
        }
        if supports_dl_progress:
            dl_kwargs["progress_cb"] = (
                lambda downloaded, total, mid=demo.match_id: _on_download_bytes(
                    mid, downloaded, total
                )
            )
        result = downloader(
            demo.match_id,
            demo.demo_url,
            shared_demo_dir,
            **dl_kwargs,
        )
        _raise_if_cancelled(cancel_event)
        return demo.match_id, result

    completed_downloads = 0
    if unique_demos:
        with ThreadPoolExecutor(
            max_workers=min(download_worker_count, total_unique),
            thread_name_prefix="pwa-download",
        ) as download_pool:
            download_futures = {
                download_pool.submit(download_demo, demo): demo
                for demo in unique_demos.values()
            }
            try:
                for future in as_completed(download_futures):
                    _raise_if_cancelled(cancel_event)
                    demo = download_futures[future]
                    try:
                        match_id, dem_files = future.result()
                        download_cache[match_id] = dem_files
                    except AnalysisCancelled:
                        raise
                    except Exception:
                        failed_downloads.add(demo.match_id)
                    finished_players: list[tuple[int, int, int]] = []
                    with dl_state_lock:
                        for p_idx in match_to_players.get(demo.match_id, ()):
                            player_dl_done[p_idx] += 1
                            player_last_pct[p_idx] = -1
                            finished_players.append(
                                (p_idx, player_dl_done[p_idx], player_dl_total[p_idx])
                            )
                    for p_idx, k, n in finished_players:
                        emit_player(p_idx, 3, f"下载 Demo {k}/{n}…")
                    completed_downloads += 1
                    emit(f"历史 Demo 准备完成（{completed_downloads}/{total_unique}）…")
            finally:
                if cancel_event is not None and cancel_event.is_set():
                    for future in download_futures:
                        future.cancel()
    download_seconds = time.perf_counter() - download_started

    parse_started = time.perf_counter()
    parse_jobs = []
    for player_index, player in enumerate(ordered_players):
        demos = discoveries.get(player.steamid, [])
        if not demos:
            if player_index not in failure_by_index:
                failure_by_index[player_index] = {
                    "username": player.nickname,
                    "reason": "该地图没有可用历史 Demo",
                }
                emit_player(player_index, 6, "失败")
            continue
        demos_and_files = [
            (demo.match_id, download_cache.get(demo.match_id, []))
            for demo in demos
        ]
        parse_jobs.append(
            (player_index, player, demos_and_files, len(demos))
        )

    result_by_index: dict[int, dict[str, object]] = {}
    completed_players = 0
    combat_mod, _maps_mod, _parse_mod, player_json_mod = _load_cs_scout_modules()

    def accept_parse_result(parsed, *, emitted_build_step: bool = False):
        nonlocal completed_players
        index, result, player_failure = parsed
        if result is not None:
            result_by_index[index] = result
            if not emitted_build_step:
                emit_player(index, 5, "生成回放数据…")
            emit_player(index, 6, "完成")
        if player_failure is not None:
            failure_by_index[index] = player_failure
            emit_player(index, 6, "失败")
        completed_players += 1
        emit(f"玩家侦察数据生成完成（{completed_players}/{len(parse_jobs)}）…")

    # Deduplicate parse work by extracted .dem file so premade/shared matches
    # are decoded once via parse_demo_multi instead of once per player.
    player_parse_state: dict[int, dict[str, object]] = {}
    dem_file_targets: dict[str, list[tuple[int, str, int, int]]] = {}
    for index, player, demos_and_files, demos_found in parse_jobs:
        file_count = 0
        for demo_order, (_match_id, dem_files) in enumerate(demos_and_files):
            for file_order, dem_file in enumerate(dem_files):
                dem_file_targets.setdefault(dem_file, []).append(
                    (index, player.steamid, demo_order, file_order)
                )
                file_count += 1
        player_parse_state[index] = {
            "player": player,
            "demos_found": demos_found,
            "total_files": file_count,
            "done_files": 0,
            "entries": [],
            "finalized": False,
        }
        if file_count == 0:
            player_parse_state[index]["finalized"] = True
            accept_parse_result((
                index,
                None,
                {
                    "username": player.nickname,
                    "reason": "历史 Demo 中没有解析出可用回合",
                },
            ))

    dem_groups = [
        (dem_file, tuple(targets))
        for dem_file, targets in dem_file_targets.items()
    ]

    def handle_group_entries(
        targets: tuple[tuple[int, str, int, int], ...],
        produced: list[dict[str, object]] | None,
        *,
        emit_progress_step: bool = True,
    ) -> None:
        by_player: dict[int, dict[str, object]] = {}
        for item in produced or ():
            if isinstance(item, dict) and item.get("player_index") is not None:
                by_player[int(item["player_index"])] = item
        for player_index, _sid, demo_order, file_order in targets:
            pstate = player_parse_state[player_index]
            entry = by_player.get(player_index) or {
                "player_index": player_index,
                "demo_order": demo_order,
                "file_order": file_order,
                "dem_file": "",
                "records": [],
                "combat_stats": None,
            }
            pstate["entries"].append(entry)
            pstate["done_files"] = int(pstate["done_files"]) + 1
            if emit_progress_step:
                emit_player(
                    player_index,
                    4,
                    f"解析 Demo {pstate['done_files']}/{pstate['total_files']}…",
                )
            if (
                not pstate["finalized"]
                and int(pstate["done_files"]) >= int(pstate["total_files"])
            ):
                pstate["finalized"] = True
                emit_player(player_index, 5, "生成回放数据…")
                finalized = _finalize_player_output(
                    player_index,
                    pstate["player"],
                    pstate["entries"],
                    normalized_map,
                    result_dir,
                    int(pstate["demos_found"]),
                    start_s,
                    end_s,
                    combat_mod,
                    player_json_mod,
                )
                accept_parse_result(finalized, emitted_build_step=True)

    if parse_worker_count == 1:
        for dem_file, targets in dem_groups:
            _raise_if_cancelled(cancel_event)
            for player_index, _sid, _d_order, _f_order in targets:
                pstate = player_parse_state[player_index]
                next_num = min(int(pstate["total_files"]), int(pstate["done_files"]) + 1)
                emit_player(
                    player_index,
                    4,
                    f"解析 Demo {next_num}/{pstate['total_files']}…",
                )
            produced = _parse_demo_group_worker(dem_file, targets, start_s, end_s)
            handle_group_entries(targets, produced, emit_progress_step=False)
    elif dem_groups:
        for index, pstate in player_parse_state.items():
            if not pstate["finalized"]:
                emit_player(index, 4, f"解析 Demo 1/{max(1, int(pstate['total_files']))}…")
        with ProcessPoolExecutor(
            max_workers=min(parse_worker_count, len(dem_groups)),
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_lower_worker_process_priority,
        ) as parse_pool:
            parse_futures = {
                parse_pool.submit(
                    _parse_demo_group_worker,
                    dem_file,
                    targets,
                    start_s,
                    end_s,
                ): (dem_file, targets)
                for dem_file, targets in dem_groups
            }
            try:
                for future in as_completed(parse_futures):
                    _raise_if_cancelled(cancel_event)
                    _dem_file, targets = parse_futures[future]
                    try:
                        produced = future.result()
                    except (*_NON_CATCHABLE_BASE, AnalysisCancelled):
                        raise
                    except BaseException:
                        log.exception("Perfect World demo worker failed unexpectedly")
                        produced = []
                    handle_group_entries(targets, produced, emit_progress_step=True)
            finally:
                if cancel_event is not None and cancel_event.is_set():
                    for future in parse_futures:
                        future.cancel()
    _raise_if_cancelled(cancel_event)
    parse_seconds = time.perf_counter() - parse_started
    results = [result_by_index[index] for index in sorted(result_by_index)]
    failed = [failure_by_index[index] for index in sorted(failure_by_index)]

    summary = {
        "platform": "perfectworld",
        "source": str(source),
        "current_match_id": current_match_id,
        "target_scope": target_scope,
        "map": normalized_map,
        "max_demos": int(max_demos),
        "window_start_s": start_s,
        "window_end_s": end_s,
        "targets_detected": len(ordered_players),
        "unique_demos_downloaded": len(download_cache),
        "workers": {
            "discovery": discovery_worker_count,
            "download": download_worker_count,
            "parse": parse_worker_count,
        },
        "timings_s": {
            "discovery": round(discovery_seconds, 2),
            "download_extract": round(download_seconds, 2),
            "parse_build": round(parse_seconds, 2),
            "total": round(time.perf_counter() - total_started, 2),
        },
        "failed": failed,
        "results": results,
    }
    _write_json_atomic(result_dir / "analysis_summary.json", summary)
    completion_label = "手动分析" if source == "manual_usernames" else "自动侦察"
    emit(f"完美平台{completion_label}完成：成功 {len(results)} 人，失败 {len(failed)} 人。")
    return summary
