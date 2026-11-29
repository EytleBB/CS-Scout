"""Standalone web UI for automatic Perfect World Arena scouting."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import logging
import os
import re
import threading
import time

from flask import Flask, abort, jsonify, render_template, send_from_directory

from . import native_signer
from .auto_scout import prepare_auto_state, run_auto_state
from .current_match import (
    CurrentMatch,
    DEFAULT_LOG_DIR,
    LocalPerfectWorldState,
    LogFollower,
    RawMatchPlayer,
    SessionCredentials,
    wait_for_current_match,
)
from .ipc_cache import DEFAULT_DB_DIR, IpcCacheWatcher, IpcMatchRoster
from .pipeline import AnalysisCancelled, DEFAULT_OUTPUT_DIR
from .player_stats import PlayerStats
from .prep_panel import build_prep_panel
from .pwa_auth import PerfectWorldAuthManager
from .pwa_web_api import (
    PerfectWorldWebApiClient,
    infer_party_groups,
    search_board_user,
)
from .watch_stage import (
    WATCH_STAGE_DEADLINE_S,
    WATCH_STAGE_RETRY_INTERVAL_S,
    WatchStageTeams,
    discover_live_match,
    resolve_match_teams,
)


ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "server"
MAPS_DIR = SERVER_DIR / "data" / "maps"
ICONS_DIR = ROOT / "radar" / "icons"
CORE_REPLAY_JS = SERVER_DIR / "static" / "replay.js"
DOMAIN_RE = re.compile(r"pwa_765\d{14}\Z")
log = logging.getLogger("pwa-web")


def _needs_team_resolution(match: object) -> bool:
    """True when a detected match still lacks complete 5v5 side assignments."""
    if getattr(match, "session_phase", "assigned") == "assigned":
        return False
    if getattr(match, "team_source", None) in {"spectator", "ipc_pregame"}:
        return True
    players = getattr(match, "players", None) or ()
    if len(players) != 10:
        return False
    return all(
        isinstance(player, RawMatchPlayer)
        and player.team_id is None
        and player.slot_id is None
        for player in players
    )


def _match_key(match: object) -> str:
    match_id = str(getattr(match, "match_id", "") or "").strip()
    if match_id:
        return match_id
    map_name = str(getattr(match, "map_name", "") or "")
    players = getattr(match, "players", None) or ()
    ids = sorted(
        str(getattr(p, "steam_id", None) or getattr(p, "player_id", "") or "")
        for p in players
    )
    return f"pending:{map_name}:{','.join(ids)}"


def _apply_watch_stage_teams(
    match: CurrentMatch,
    teams: WatchStageTeams,
) -> CurrentMatch:
    by_id = {
        (player.steam_id or player.player_id): player
        for player in match.players
    }
    updated: list[RawMatchPlayer] = []
    for slot_index, steam_id in enumerate(teams.team_ct):
        base = by_id.get(steam_id) or RawMatchPlayer(player_id=steam_id, steam_id=steam_id)
        updated.append(
            replace(
                base,
                steam_id=base.steam_id or steam_id,
                team_id=1,
                slot_id=slot_index,
            )
        )
    for slot_index, steam_id in enumerate(teams.team_t):
        base = by_id.get(steam_id) or RawMatchPlayer(player_id=steam_id, steam_id=steam_id)
        updated.append(
            replace(
                base,
                steam_id=base.steam_id or steam_id,
                team_id=2,
                slot_id=5 + slot_index,
            )
        )
    return replace(
        match,
        map_name=match.map_name or teams.map_name,
        players=tuple(updated),
        session_phase="assigned",
        team_source="spectator",
        ready_left_time_ms=0,
    )


def _match_from_ipc_roster(roster: IpcMatchRoster) -> CurrentMatch:
    players = tuple(
        replace(
            p,
            slot_id=p.slot_id if p.slot_id is not None else index,
            team_id=p.team_id if p.team_id is not None else (1 if index < 5 else 2),
        )
        for index, p in enumerate(roster.players)
    )
    return CurrentMatch(
        match_id="",
        map_name="",
        players=players,
        session_phase="accepting",
        team_source="ipc_pregame",
        ready_left_time_ms=0,
    )


def _match_from_watch_stage(
    teams: WatchStageTeams,
    *,
    own_steamid: str | None = None,
    roster_ids: tuple[str, ...] = (),
    ordered_halves: bool = False,
) -> CurrentMatch:
    if roster_ids and hasattr(teams, "complete_with_roster"):
        teams = teams.complete_with_roster(
            roster_ids, ordered_halves=ordered_halves
        )
    players: list[RawMatchPlayer] = []
    placed: set[str] = set()
    for slot_index, steam_id in enumerate(teams.team_ct):
        placed.add(steam_id)
        players.append(
            RawMatchPlayer(
                player_id=steam_id,
                steam_id=steam_id,
                team_id=1,
                slot_id=slot_index,
            )
        )
    for slot_index, steam_id in enumerate(teams.team_t):
        placed.add(steam_id)
        players.append(
            RawMatchPlayer(
                player_id=steam_id,
                steam_id=steam_id,
                team_id=2,
                slot_id=5 + slot_index,
            )
        )
    for steam_id in getattr(teams, "unassigned", ()):
        if steam_id in placed:
            continue
        placed.add(steam_id)
        players.append(
            RawMatchPlayer(
                player_id=steam_id,
                steam_id=steam_id,
                team_id=None,
                slot_id=None,
            )
        )
    if roster_ids and set(placed).issubset(set(roster_ids)):
        for steam_id in roster_ids:
            if steam_id not in placed:
                placed.add(steam_id)
                players.append(
                    RawMatchPlayer(
                        player_id=steam_id,
                        steam_id=steam_id,
                        team_id=None,
                        slot_id=None,
                    )
                )
    complete = bool(
        getattr(teams, "is_complete_5v5", len(teams.team_ct) == 5 and len(teams.team_t) == 5)
    )
    opponents_ready = bool(
        own_steamid
        and hasattr(teams, "has_full_opponents")
        and teams.has_full_opponents(own_steamid)
    )
    return CurrentMatch(
        match_id=teams.match_id,
        map_name=teams.map_name,
        players=tuple(players),
        session_phase="assigned" if (complete or opponents_ready) else "started",
        team_source="spectator",
        ready_left_time_ms=0,
    )


class AutoScoutService:
    def __init__(
        self,
        *,
        max_demos: int = 3,
        all_players: bool = False,
        log_dir: str | os.PathLike[str] | None = None,
        ipc_db_dir: str | os.PathLike[str] | None = None,
        ipc_watcher: IpcCacheWatcher | None = None,
        auto_analyze: bool = False,
        verify_only: bool = False,
        claim_analysis_slot=None,
        auth_manager: PerfectWorldAuthManager | None = None,
        web_api_factory=None,
        team_resolver=None,
        live_match_discoverer=None,
        team_retry_interval: float = WATCH_STAGE_RETRY_INTERVAL_S,
        team_deadline_s: float = WATCH_STAGE_DEADLINE_S,
        watch_stage_poll_interval: float = 2.0,
    ):
        self.max_demos = max_demos
        self.all_players = all_players
        self.auto_analyze = bool(auto_analyze)
        self.verify_only = bool(verify_only)
        self._claim_analysis_slot = claim_analysis_slot
        self._log_dir = log_dir
        if ipc_watcher is not None:
            self._ipc_watcher = ipc_watcher
        elif ipc_db_dir is not None:
            self._ipc_watcher = IpcCacheWatcher(db_dir=ipc_db_dir)
        elif log_dir is not None:
            self._ipc_watcher = IpcCacheWatcher(db_dir=Path(log_dir).parent / "db")
        else:
            self._ipc_watcher = IpcCacheWatcher(db_dir=DEFAULT_DB_DIR)
        self._auth_manager = auth_manager or PerfectWorldAuthManager()
        self._web_api_factory = web_api_factory or (
            lambda sid, tok: PerfectWorldWebApiClient(sid, tok)
        )
        self._team_resolver = team_resolver or resolve_match_teams
        self._live_match_discoverer = live_match_discoverer or discover_live_match
        self._team_retry_interval = max(0.05, float(team_retry_interval))
        self._team_deadline_s = max(0.5, float(team_deadline_s))
        self._watch_stage_poll_interval = max(0.1, float(watch_stage_poll_interval))
        self._follower: LogFollower | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._analysis_requested = threading.Event()
        self._analysis_cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_match_id: str | None = None
        self._retry_match_id: str | None = None
        self._retry_after = 0.0
        self._active_match_key: str | None = None
        self._active_match: object | None = None
        self._active_own_steamid: str | None = None
        self._active_web_client: object | None = None
        self._ipc_base_extras: dict[str, PlayerStats] = {}
        self._enriched_extras: dict[str, PlayerStats] = {}
        self._enriched_requested_ids: set[str] = set()
        self._enrichment_done: threading.Event | None = None
        self._inferred_parties: list[tuple[str, ...]] = []
        self._party_inference_started_for: str | None = None
        self._state = {
            "platform": "perfectworld",
            "phase": "waiting",
            "message": "等待进入完美平台对局…",
            "max_demos": max_demos,
            "auto_analyze": self.auto_analyze,
            "verify_only": self.verify_only,
            "map": None,
            "current_match_id": None,
            "roster_count": 0,
            "targets": [],
            "timings_s": {},
            "workers": {},
            "results": [],
            "failed": [],
            "signer": {
                "ready": False,
                "code": "checking",
                "message": "正在检测完美平台组件…",
                "path": None,
                "source": None,
            },
            "auth": self._auth_manager.status(),
            "log": {
                "log_dir": None,
                "watching": None,
                "file": None,
                "file_exists": False,
                "file_size": 0,
                "file_mtime": None,
                "bytes_read": 0,
                "lines_received": 0,
                "partial_pending": False,
                "last_error": None,
                "log_source_lost": False,
                "legacy_decoded_lines": 0,
                "encrypted_v2_lines": 0,
                "unsupported_log_encryption": False,
            },
            "prep": build_prep_panel(None),
            "updated_at": time.time(),
        }

    def snapshot(self) -> dict[str, object]:
        auth_status = self._auth_manager.status()
        with self._lock:
            snap = deepcopy(self._state)
            snap["auth"] = auth_status
            return snap

    def _update(self, **changes) -> None:
        with self._lock:
            self._state.update(changes)
            self._state["updated_at"] = time.time()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._watch_loop,
            name="pwa-auto-scout",
            daemon=True,
        )
        self._thread.start()

    def effective_session(
        self, local_session: SessionCredentials | None = None
    ) -> SessionCredentials | None:
        """Prefer local client log session; fall back to standalone QR login."""
        if local_session is not None:
            return local_session
        return self._auth_manager.get_session()

    def auth_status(self) -> dict[str, object]:
        status = self._auth_manager.status()
        self._update(auth=status)
        return status

    def start_qr_login(self) -> dict[str, object]:
        status = self._auth_manager.start_qr_login()
        self._update(auth=status)
        return status

    def cancel_qr_login(self) -> dict[str, object]:
        status = self._auth_manager.cancel_login()
        self._update(auth=status)
        return status

    def clear_auth(self) -> dict[str, object]:
        status = self._auth_manager.clear_auth()
        self._update(auth=status)
        return status

    def refresh_signer_status(self, *, force: bool = False) -> dict[str, object]:
        """Refresh the installed official component without exposing secrets."""
        signer = native_signer.get_dll_status(force=force)
        with self._lock:
            phase = str(self._state.get("phase") or "waiting")
            self._state["signer"] = signer
            # A missing component only blocks demo download, not log-based
            # detection, so it must never overwrite the detection phase.
            if signer["ready"] and phase == "setup_required":
                self._state["phase"] = "waiting"
                self._state["message"] = "等待进入完美平台对局…"
            self._state["updated_at"] = time.time()
        return signer

    def choose_install_directory(self) -> dict[str, object]:
        """Open the Windows directory picker and remember a valid install root."""
        with self._lock:
            if self._state.get("phase") in {
                "detected", "queued", "analyzing", "cancelling"
            }:
                return {
                    "selected": False,
                    "cancelled": False,
                    "error": "分析进行中，暂时不能更改目录",
                    "signer": deepcopy(self._state.get("signer", {})),
                }
        result = native_signer.choose_install_directory()
        self.refresh_signer_status()
        return result

    def configure(
        self,
        *,
        max_demos: int,
        auto_analyze: bool | None = None,
        verify_only: bool | None = None,
    ) -> dict[str, object]:
        """Update settings used by the next detected match.

        A running analysis keeps the value it started with, so changing the
        sidebar cannot produce a mixed-depth result midway through a player.
        """
        max_demos = max(1, min(10, int(max_demos)))
        with self._lock:
            busy = self._state.get("phase") in {
                "detected", "queued", "analyzing", "cancelling"
            }
            if not busy:
                self.max_demos = max_demos
                self._state["max_demos"] = max_demos
                if auto_analyze is not None:
                    self.auto_analyze = bool(auto_analyze)
                    self._state["auto_analyze"] = self.auto_analyze
                if verify_only is not None:
                    self.verify_only = bool(verify_only)
                    self._state["verify_only"] = self.verify_only
                self._state["updated_at"] = time.time()
            response: dict[str, object] = {
                "max_demos": self.max_demos,
                "busy": busy,
            }
            if auto_analyze is not None:
                response["auto_analyze"] = self.auto_analyze
            if verify_only is not None:
                response["verify_only"] = self.verify_only
            return response

    def request_analysis(self) -> dict[str, object]:
        """Queue analysis only after the detected target list is confirmed."""
        signer = self.refresh_signer_status(force=True)
        if not signer["ready"]:
            return {
                "accepted": False,
                "phase": "setup_required",
                "error": str(signer["message"]),
                "signer": signer,
            }
        with self._lock:
            accepted = self._state.get("phase") == "awaiting_confirmation"
            if accepted:
                self._analysis_cancel.clear()
                self._state["phase"] = "queued"
                self._state["message"] = (
                    "已确认对手，准备校验 Demo 可下载性（不实际下载）…"
                    if self.verify_only
                    else "已确认对手，准备开始分析…"
                )
                self._state["updated_at"] = time.time()
            phase = str(self._state.get("phase", "waiting"))
        if accepted:
            self._analysis_requested.set()
        return {"accepted": accepted, "phase": phase}

    def cancel_analysis(self) -> dict[str, object]:
        """Request a cooperative stop while keeping the detected roster."""
        with self._lock:
            accepted = self._state.get("phase") in {
                "queued", "analyzing", "cancelling"
            }
            if accepted:
                self._analysis_cancel.set()
                self._state["phase"] = "cancelling"
                self._state["message"] = "正在取消分析…"
                self._state["updated_at"] = time.time()
            phase = str(self._state.get("phase", "waiting"))
        return {"accepted": accepted, "phase": phase}

    def stop(self) -> None:
        self._stop.set()
        self._auth_manager.cancel_login()

    def _merge_match_extras(self, match: object) -> object:
        if not isinstance(match, CurrentMatch):
            return match
        with self._lock:
            enriched = dict(self._enriched_extras)
            ipc_base = dict(self._ipc_base_extras)
        if not enriched and not ipc_base:
            return match
        merged = dict(match.extras)
        for sid in set(ipc_base) | set(enriched):
            if sid in merged:
                continue
            stat = enriched.get(sid)
            base = ipc_base.get(sid)
            if stat is not None and base is not None:
                merged[sid] = replace(
                    stat,
                    nickname=stat.nickname or base.nickname,
                    avatar=stat.avatar or base.avatar,
                    score=stat.score if stat.score is not None else base.score,
                    perfect_power=(
                        stat.perfect_power
                        if stat.perfect_power is not None
                        else base.perfect_power
                    ),
                    rank_desc=stat.rank_desc or base.rank_desc,
                )
            elif stat is not None:
                merged[sid] = stat
            elif base is not None:
                merged[sid] = base
        return replace(match, extras=merged)

    def _apply_map_to_cached_extras(self, map_name: str | None) -> None:
        if not map_name:
            return
        with self._lock:
            web_client = self._active_web_client
            enriched = dict(self._enriched_extras)
        if not enriched or web_client is None or not hasattr(web_client, "apply_map_stats"):
            return
        try:
            updated = web_client.apply_map_stats(enriched, map_name)
        except Exception:
            return
        with self._lock:
            self._enriched_extras.update(updated)

    def _publish_prep(self, local, *, account_steamid: str | None = None) -> None:
        """Expose the pre-match panel payload for the current client match."""
        try:
            match = local.current_match if local is not None else None
            session = getattr(local, "session", None) if local is not None else None
            effective = self.effective_session(session)
            own_steamid = (
                getattr(effective, "account_steamid", None) if effective else None
            ) or account_steamid
            if match is not None:
                match = self._merge_match_extras(match)
            with self._lock:
                parties = list(self._inferred_parties) if match is not None else []
            panel = build_prep_panel(
                match,
                own_steamid=own_steamid,
                inferred_parties=parties,
            )
        except Exception:
            # A malformed payload must never kill the match watcher.
            log.exception("Could not build the pre-match panel payload")
            return
        self._update(prep=panel)

    def _reset_enrichment(self) -> None:
        with self._lock:
            self._active_match_key = None
            self._active_match = None
            self._active_own_steamid = None
            self._active_web_client = None
            self._ipc_base_extras = {}
            self._enriched_extras = {}
            self._enriched_requested_ids = set()
            self._enrichment_done = None
            self._inferred_parties = []
            self._party_inference_started_for = None

    def _sync_targets_from_enrichment(
        self,
        match_key: str,
        match: object,
        session: SessionCredentials | None,
        own_steamid: str | None,
    ) -> None:
        if not isinstance(match, CurrentMatch):
            return
        if _needs_team_resolution(match) and match.team_source != "ipc_pregame":
            return
        with self._lock:
            if self._active_match_key != match_key:
                return
            current_targets = list(self._state.get("targets") or [])
        if not current_targets:
            return
        try:
            enriched = self._merge_match_extras(match)
            refreshed = prepare_auto_state(
                LocalPerfectWorldState(enriched, session),
                all_players=self.all_players,
                account_steamid=own_steamid,
            )
            self._update(
                targets=[{"username": p.nickname} for p in refreshed.players]
            )
        except Exception:
            pass

    def _start_stats_enrichment(
        self,
        match_key: str,
        match: CurrentMatch,
        session: SessionCredentials | None,
        own_steamid: str | None,
    ) -> threading.Event | None:
        all_player_ids = [
            sid
            for player in match.players
            if (sid := (player.steam_id or player.player_id))
            and sid.isdigit()
            and len(sid) == 17
        ]
        if not all_player_ids:
            return None
        with self._lock:
            if self._active_match_key != match_key:
                return None
            pending_ids = [
                sid for sid in all_player_ids if sid not in self._enriched_requested_ids
            ]
            if not pending_ids:
                return self._enrichment_done
            self._enriched_requested_ids.update(pending_ids)
            done_event = threading.Event()
            self._enrichment_done = done_event

        def worker() -> None:
            fetched: dict[str, PlayerStats] = {}
            web_client = None
            try:
                if session is not None:
                    try:
                        with self._lock:
                            web_client = self._active_web_client
                        if web_client is None:
                            web_client = self._web_api_factory(
                                session.account_steamid, session.access_token
                            )
                            with self._lock:
                                if self._active_match_key == match_key:
                                    self._active_web_client = web_client
                        fetched = web_client.fetch_roster_stats(
                            pending_ids, map_name=match.map_name or None
                        )
                    except Exception:
                        log.warning("Perfect World WebAPI stats lookup failed", exc_info=True)
                else:
                    for sid in pending_ids:
                        if self._stop.is_set():
                            return
                        board = search_board_user(sid)
                        if board and board.get("nickname"):
                            fetched[sid] = PlayerStats(
                                steam_id=sid,
                                nickname=board["nickname"],
                                avatar=board.get("avatar"),
                            )
                if fetched:
                    with self._lock:
                        if self._active_match_key != match_key:
                            return
                        active_match = self._active_match
                        active_own = self._active_own_steamid or own_steamid
                        active_map = (
                            getattr(active_match, "map_name", None)
                            if active_match is not None
                            else None
                        )
                    if (
                        active_map
                        and active_map != match.map_name
                        and web_client is not None
                        and hasattr(web_client, "apply_map_stats")
                    ):
                        try:
                            fetched = web_client.apply_map_stats(fetched, active_map)
                        except Exception:
                            pass
                    with self._lock:
                        if self._active_match_key != match_key:
                            return
                        self._enriched_extras.update(fetched)
                        active_match = self._active_match
                        active_own = self._active_own_steamid or own_steamid
                    if active_match is not None:
                        self._publish_prep(
                            LocalPerfectWorldState(active_match, session),
                            account_steamid=active_own,
                        )
                        self._sync_targets_from_enrichment(
                            match_key, active_match, session, active_own
                        )
            finally:
                done_event.set()

            # After stats settle for a full 10-player roster, infer premade stacks.
            with self._lock:
                if self._active_match_key != match_key:
                    return
                active_match = self._active_match
                active_own = self._active_own_steamid or own_steamid
                full_ids = [
                    sid
                    for p in (getattr(active_match, "players", ()) or ())
                    if (sid := (p.steam_id or p.player_id))
                    and sid.isdigit()
                    and len(sid) == 17
                ]
                run_party = (
                    session is not None
                    and len(full_ids) == 10
                    and self._party_inference_started_for != match_key
                )
                if run_party:
                    self._party_inference_started_for = match_key
            if run_party and session is not None:
                try:
                    party_client = web_client or self._web_api_factory(
                        session.account_steamid, session.access_token
                    )
                    cutoff_ms = int(time.time() * 1000)
                    evidence = party_client.fetch_recent_match_evidence(
                        full_ids, cutoff_ms=cutoff_ms, max_pages=2
                    )
                    with self._lock:
                        if self._active_match_key != match_key:
                            return
                        active_match = self._active_match
                        active_own = self._active_own_steamid or own_steamid
                    team_map = {
                        (p.steam_id or p.player_id): p.team_id
                        for p in (getattr(active_match, "players", ()) or ())
                    }
                    groups = infer_party_groups(
                        full_ids,
                        evidence,
                        cutoff_ms=cutoff_ms,
                        current_match_id=getattr(active_match, "match_id", None),
                        lobby_members=getattr(active_match, "lobby_members", ()),
                        team_by_steamid=team_map,
                    )
                    with self._lock:
                        if self._active_match_key != match_key:
                            return
                        self._inferred_parties = groups
                        active_match = self._active_match
                    if groups and active_match is not None:
                        self._publish_prep(
                            LocalPerfectWorldState(active_match, session),
                            account_steamid=active_own,
                        )
                except Exception:
                    log.debug("Optional Perfect World party inference skipped", exc_info=True)

        threading.Thread(
            target=worker,
            name="pwa-stats-enrich",
            daemon=True,
        ).start()
        return done_event

    def _warmup_status_message(
        self,
        match: CurrentMatch,
        own_steamid: str | None,
    ) -> str:
        if match.team_source == "ipc_pregame" or not match.map_name:
            return "匹配成功，已识别我方 5 人 / 对方 5 人，正在加载战绩（等待进入对局获取地图）…"
        connected = [p for p in match.players if p.team_id is not None]
        own_team = next(
            (
                p.team_id
                for p in connected
                if own_steamid and own_steamid in {p.steam_id, p.player_id}
            ),
            None,
        )
        if own_team is not None:
            ours_n = sum(1 for p in connected if p.team_id == own_team)
            theirs_n = sum(1 for p in connected if p.team_id != own_team)
            return (
                f"已进入 {match.map_name}（热身中：我方 {ours_n} 人 / 对方 {theirs_n} 人），"
                "等待其余玩家进入…"
            )
        return f"已进入 {match.map_name}（热身中，已连接 {len(connected)}/10 人），等待全员连接与分队…"

    def _preview_known_opponents(
        self,
        match: CurrentMatch,
        own_steamid: str | None,
    ) -> list[dict[str, str]]:
        if not own_steamid:
            return []
        enriched = self._merge_match_extras(match)
        extras = getattr(enriched, "extras", None) or {}
        own_team = next(
            (
                p.team_id
                for p in match.players
                if own_steamid in {p.steam_id, p.player_id} and p.team_id is not None
            ),
            None,
        )
        if own_team is None:
            return []
        out: list[dict[str, str]] = []
        for p in match.players:
            if p.team_id is not None and p.team_id != own_team:
                sid = p.steam_id or p.player_id
                stat = extras.get(sid)
                name = (
                    (stat.nickname if stat is not None else None)
                    or p.nickname
                    or sid
                )
                out.append({"username": name})
        return out[:5]

    def _await_teams(
        self,
        follower: LogFollower,
        match: CurrentMatch,
        match_key: str,
        initial_session: SessionCredentials | None,
        account_steamid: str | None,
        *,
        from_watch_stage: bool = False,
        ipc_roster: IpcMatchRoster | None = None,
    ) -> tuple[CurrentMatch | None, SessionCredentials | None]:
        """Wait for 5v5 teams from game-start JSON or WatchStage WebSocket."""
        ipc_roster_ids = ipc_roster.player_ids if ipc_roster is not None else ()
        init_msg = (
            self._warmup_status_message(match, account_steamid)
            if from_watch_stage
            else f"已进入 {match.map_name}（已识别 {len(match.players)} 人），等待全员准备与分队…"
        )
        self._update(
            phase="awaiting_teams",
            message=init_msg,
            current_match_id=match.match_id or None,
            map=match.map_name or None,
            roster_count=len(match.players),
            targets=(
                self._preview_known_opponents(match, account_steamid)
                if from_watch_stage
                else []
            ),
            results=[],
            failed=[],
            timings_s={},
            workers={},
        )

        team_lookup_started_at: float | None = None
        next_query_at = 0.0
        query_lock = threading.Lock()
        query_state: dict[str, object] = {
            "in_flight": False,
            "teams": None,
            "partial": None,
            "ended": False,
            "saw_watch_stage": bool(from_watch_stage and match.match_id),
            "none_streak": 0,
            "done_at": 0.0,
        }
        enriched_with_session = initial_session is not None

        def launch_watch_stage(expected_mid: str, pids: tuple[str, ...]) -> None:
            try:
                resolved = self._team_resolver(expected_mid, pids)
            except Exception as exc:
                log.warning("WatchStage team query failed: %s", exc)
                resolved = None
            with query_lock:
                query_state["in_flight"] = False
                query_state["done_at"] = time.monotonic()
                if resolved is not None:
                    query_state["teams"] = resolved

        def launch_live_watch_stage(expected_mid: str, own_sid: str) -> None:
            try:
                live = self._live_match_discoverer(own_sid)
            except Exception as exc:
                log.warning("WatchStage warmup poll failed: %s", exc)
                with query_lock:
                    query_state["in_flight"] = False
                    query_state["done_at"] = time.monotonic()
                return
            with query_lock:
                query_state["in_flight"] = False
                query_state["done_at"] = time.monotonic()
                saw_ws = bool(query_state["saw_watch_stage"])
                if live is None:
                    if saw_ws:
                        streak = int(query_state["none_streak"]) + 1
                        query_state["none_streak"] = streak
                        if streak >= 2:
                            query_state["ended"] = True
                elif isinstance(live, WatchStageTeams):
                    if (
                        not saw_ws
                        and ipc_roster_ids
                        and not (set(live.all_players) & set(ipc_roster_ids))
                    ):
                        # Ignore a closing previous match that shares no players
                        # with the newly matched IPC 10-player roster.
                        return
                    if ipc_roster_ids and hasattr(live, "complete_with_roster"):
                        live = live.complete_with_roster(
                            ipc_roster_ids,
                            ordered_halves=bool(ipc_roster is not None),
                        )
                    query_state["saw_watch_stage"] = True
                    query_state["none_streak"] = 0
                    if expected_mid and live.match_id != expected_mid:
                        query_state["ended"] = True
                    elif live.is_complete_5v5 or live.has_full_opponents(own_sid):
                        query_state["teams"] = live
                    else:
                        query_state["partial"] = live

        current_match = match
        ws_warmup_interval = min(1.5, self._watch_stage_poll_interval)
        while not self._stop.is_set():
            follower.poll()
            self._update(log=follower.diagnostics())
            snap = follower.snapshot()
            latest = snap.current_match
            session = self.effective_session(getattr(snap, "session", None))
            follower_state = getattr(follower, "state", None)
            own_steamid = (
                getattr(session, "account_steamid", None) if session else None
            ) or getattr(follower_state, "account_steamid", None) or account_steamid

            if from_watch_stage:
                if (
                    latest is not None
                    and current_match.match_id
                    and latest.match_id
                    and latest.match_id != current_match.match_id
                ):
                    return None, session
                with query_lock:
                    ended_flag = bool(query_state["ended"])
                    saw_ws_now = bool(query_state["saw_watch_stage"])
                    partial_ws = query_state["partial"]
                    query_state["partial"] = None
                if ended_flag:
                    return None, session
                if ipc_roster is not None and not saw_ws_now and own_steamid:
                    latest_ipc = self._ipc_watcher.poll(own_steamid)
                    if (
                        latest_ipc is not None
                        and latest_ipc.roster_key != ipc_roster.roster_key
                    ):
                        return None, session
                    if self._ipc_watcher.latest_finished_ms() >= ipc_roster.update_time_ms:
                        self._ipc_watcher.dismiss(ipc_roster.roster_key)
                        return None, session
                if isinstance(partial_ws, WatchStageTeams):
                    self._apply_map_to_cached_extras(partial_ws.map_name)
                    current_match = _match_from_watch_stage(
                        partial_ws,
                        own_steamid=own_steamid,
                        roster_ids=ipc_roster_ids,
                        ordered_halves=bool(ipc_roster is not None),
                    )
                    with self._lock:
                        self._active_match = current_match
                        self._active_own_steamid = own_steamid
                    self._start_stats_enrichment(
                        match_key, current_match, session, own_steamid
                    )
                    self._update(
                        message=self._warmup_status_message(current_match, own_steamid),
                        current_match_id=current_match.match_id or None,
                        map=current_match.map_name or None,
                        roster_count=len(current_match.players),
                        targets=self._preview_known_opponents(current_match, own_steamid),
                    )
            else:
                if latest is None:
                    return None, session
                if (
                    current_match.match_id
                    and latest.match_id
                    and latest.match_id != current_match.match_id
                ) or latest.map_name != current_match.map_name:
                    return None, session
                current_match = latest

            with self._lock:
                self._active_match = current_match
                self._active_own_steamid = own_steamid

            if session is not None and not enriched_with_session:
                enriched_with_session = True
                self._start_stats_enrichment(match_key, current_match, session, own_steamid)

            self._publish_prep(
                LocalPerfectWorldState(current_match, session),
                account_steamid=own_steamid,
            )

            # Case A: legacy game start notify brought full teams.
            if not _needs_team_resolution(current_match):
                return current_match, session

            # Case B: check if WatchStage query finished with valid 5v5 / 5 opponents.
            with query_lock:
                resolved_teams = query_state["teams"]
                in_flight = bool(query_state["in_flight"])
                done_at = float(query_state["done_at"])
            if isinstance(resolved_teams, WatchStageTeams):
                if from_watch_stage:
                    self._apply_map_to_cached_extras(resolved_teams.map_name)
                    assigned = _match_from_watch_stage(
                        resolved_teams,
                        own_steamid=own_steamid,
                        roster_ids=ipc_roster_ids,
                        ordered_halves=bool(ipc_roster is not None),
                    )
                else:
                    assigned = _apply_watch_stage_teams(current_match, resolved_teams)
                with self._lock:
                    self._active_match = assigned
                self._start_stats_enrichment(match_key, assigned, session, own_steamid)
                self._publish_prep(
                    LocalPerfectWorldState(assigned, session),
                    account_steamid=own_steamid,
                )
                return assigned, session

            # Trigger WatchStage polling once all-ready or started with numeric match_id.
            phase_name = getattr(current_match, "session_phase", "accepting")
            ready_count = len(getattr(current_match, "ready_players", ()) or ())
            if from_watch_stage:
                now = time.monotonic()
                if team_lookup_started_at is None:
                    team_lookup_started_at = now
                    next_query_at = (
                        now
                        if current_match.team_source == "ipc_pregame"
                        else now + ws_warmup_interval
                    )
                if now >= team_lookup_started_at + self._team_deadline_s:
                    if not current_match.map_name:
                        if ipc_roster is not None:
                            self._ipc_watcher.dismiss(ipc_roster.roster_key)
                        return None, session
                    return current_match, session
                if (
                    not in_flight
                    and own_steamid
                    and now >= max(next_query_at, done_at + ws_warmup_interval if done_at else 0.0)
                ):
                    with query_lock:
                        query_state["in_flight"] = True
                    next_query_at = now + ws_warmup_interval
                    threading.Thread(
                        target=launch_live_watch_stage,
                        args=(current_match.match_id, own_steamid),
                        name="pwa-watch-stage-warmup",
                        daemon=True,
                    ).start()
            elif phase_name == "accepting":
                self._update(
                    message=f"已进入 {current_match.map_name}（已准备 {ready_count}/10），等待分队…",
                    current_match_id=current_match.match_id or None,
                )
            elif phase_name in {"all-ready", "started"}:
                now = time.monotonic()
                if team_lookup_started_at is None:
                    team_lookup_started_at = now
                    next_query_at = now
                    self._update(
                        message=f"全员已就绪，正在通过观战通道获取 {current_match.map_name} 5v5 分队…",
                        current_match_id=current_match.match_id or None,
                    )
                if now >= team_lookup_started_at + self._team_deadline_s:
                    # Fallback after 5m timeout: continue with unassigned roster.
                    return current_match, session
                if (
                    not in_flight
                    and current_match.match_id
                    and current_match.match_id.isdigit()
                    and now >= max(next_query_at, done_at + self._team_retry_interval if done_at else 0.0)
                ):
                    pids = tuple(
                        p.steam_id or p.player_id for p in current_match.players
                    )
                    with query_lock:
                        query_state["in_flight"] = True
                    next_query_at = now + self._team_retry_interval
                    threading.Thread(
                        target=launch_watch_stage,
                        args=(current_match.match_id, pids),
                        name="pwa-watch-stage",
                        daemon=True,
                    ).start()

            self._stop.wait(0.5)
        return None, initial_session

    def _waiting_message(self, diagnostics: dict[str, object]) -> str:
        if diagnostics.get("unsupported_log_encryption"):
            if self._auth_manager.get_session() is not None:
                return "检测到新版完美加密日志（W1/L1），已切换观战通道自动检测对局…"
            return "检测到新版完美加密日志（W1/L1），请先扫码登录完美账号以启用自动检测"
        if (
            not diagnostics.get("file_exists")
            and diagnostics.get("log_dir")
            and diagnostics.get("watching")
            and diagnostics.get("watching") != diagnostics.get("log_dir")
        ):
            return "日志目录尚未创建，等待完美平台启动…"
        return "等待进入完美平台对局…"

    def _watch_loop(self) -> None:
        follower = LogFollower(self._log_dir or DEFAULT_LOG_DIR)
        self._follower = follower
        self._update(log=follower.diagnostics())
        next_ws_discover_at = 0.0
        while not self._stop.is_set():
            # Detection reads the client log only. The official component is
            # needed for demo download, so a missing component must not stop
            # the watcher from reporting the current match.
            self.refresh_signer_status()
            diag = follower.diagnostics()
            self._update(log=diag)
            from_watch_stage = False
            active_ipc_roster: IpcMatchRoster | None = None
            try:
                log_wait_timeout = (
                    0.5 if diag.get("unsupported_log_encryption") else 3.0
                )
                local = wait_for_current_match(
                    self._log_dir or DEFAULT_LOG_DIR,
                    timeout=log_wait_timeout,
                    poll_interval=0.5,
                    follower=follower,
                    require_session=False,
                    require_match_id=False,
                )
            except TimeoutError:
                diag = follower.diagnostics()
                self._update(log=diag)
                local = None
                effective_sess = self.effective_session(
                    getattr(follower.snapshot(), "session", None)
                )
                if effective_sess is not None:
                    ipc_candidate = self._ipc_watcher.poll(
                        effective_sess.account_steamid
                    )
                    if time.monotonic() >= next_ws_discover_at:
                        next_ws_discover_at = (
                            time.monotonic() + self._watch_stage_poll_interval
                        )
                        try:
                            live_teams = self._live_match_discoverer(
                                effective_sess.account_steamid
                            )
                        except Exception as exc:
                            log.warning("WatchStage live match poll failed: %s", exc)
                            live_teams = None
                        if live_teams is not None:
                            roster_ids: tuple[str, ...] = ()
                            if ipc_candidate is not None and set(
                                live_teams.all_players
                            ).issubset(set(ipc_candidate.player_ids)):
                                active_ipc_roster = ipc_candidate
                                roster_ids = ipc_candidate.player_ids
                            ws_match = _match_from_watch_stage(
                                live_teams,
                                own_steamid=effective_sess.account_steamid,
                                roster_ids=roster_ids,
                                ordered_halves=bool(active_ipc_roster is not None),
                            )
                            local = LocalPerfectWorldState(ws_match, effective_sess)
                            from_watch_stage = True
                    if local is None and ipc_candidate is not None:
                        active_ipc_roster = ipc_candidate
                        ipc_match = _match_from_ipc_roster(ipc_candidate)
                        local = LocalPerfectWorldState(ipc_match, effective_sess)
                        from_watch_stage = True
                if local is None:
                    if self._last_match_id is None:
                        self._reset_enrichment()
                        self._publish_prep(None)
                        self._update(
                            phase="waiting",
                            message=self._waiting_message(diag),
                            current_match_id=None,
                            map=None,
                            roster_count=0,
                            targets=[],
                        )
                    continue
            except Exception:
                self._update(phase="error", message="暂时无法读取完美平台本地状态")
                self._stop.wait(3.0)
                continue

            self._update(log=follower.diagnostics())
            match = local.current_match
            if match is None:
                continue
            match_key = _match_key(match)
            if match_key == self._last_match_id:
                # Do not repeatedly analyze the same active match.
                self._stop.wait(2.0)
                continue
            if (
                match_key == self._retry_match_id
                and time.monotonic() < self._retry_after
            ):
                self._stop.wait(2.0)
                continue

            follower_state = getattr(follower, "state", None)
            local_session = getattr(local, "session", None)
            session = self.effective_session(local_session)
            account_steamid = (
                getattr(session, "account_steamid", None) if session else None
            ) or getattr(follower_state, "account_steamid", None)

            enrichment_key = match_key
            with self._lock:
                self._active_match_key = enrichment_key
                self._active_match = match
                self._active_own_steamid = account_steamid
                self._active_web_client = None
                self._ipc_base_extras = (
                    dict(active_ipc_roster.extras)
                    if active_ipc_roster is not None
                    else {}
                )
                self._enriched_extras = {}
                self._enriched_requested_ids = set()
                self._enrichment_done = None
                self._inferred_parties = []
                self._party_inference_started_for = None

            effective_local = LocalPerfectWorldState(match, session)
            self._publish_prep(effective_local, account_steamid=account_steamid)

            # Kick off unsigned WebAPI 10-player stats enrichment immediately
            # when the log did not ship playerlist_extrainfo.
            enrich_event: threading.Event | None = None
            if isinstance(match, CurrentMatch) and not match.extras:
                enrich_event = self._start_stats_enrichment(
                    enrichment_key, match, session, account_steamid
                )

            # Stage 1 (modern 2026-10+ logs, IPC pre-game, or WatchStage warmup):
            # wait for full 5v5 teams (or all 5 opponents) before Demo check.
            if _needs_team_resolution(match):
                resolved_match, session = self._await_teams(
                    follower,
                    match,
                    enrichment_key,
                    session,
                    account_steamid,
                    from_watch_stage=from_watch_stage,
                    ipc_roster=active_ipc_roster,
                )
                if resolved_match is None or self._stop.is_set():
                    self._reset_enrichment()
                    self._publish_prep(None)
                    self._update(
                        phase="waiting",
                        message="等待进入下一场完美平台对局…",
                        current_match_id=None,
                        map=None,
                        roster_count=0,
                        targets=[],
                    )
                    continue
                match = resolved_match
                match_key = _match_key(match)
                if match_key == self._last_match_id:
                    if active_ipc_roster is not None:
                        self._ipc_watcher.dismiss(active_ipc_roster.roster_key)
                    self._reset_enrichment()
                    self._stop.wait(2.0)
                    continue
                account_steamid = (
                    getattr(session, "account_steamid", None) if session else None
                ) or account_steamid
                with self._lock:
                    enrich_event = self._enrichment_done or enrich_event

            # Briefly await initial WebAPI stats/nicknames so sidebar targets
            # and verify-only reports display real nicknames instead of SteamIDs.
            if (
                isinstance(match, CurrentMatch)
                and not match.extras
                and enrich_event is not None
                and not enrich_event.is_set()
            ):
                wait_deadline = time.monotonic() + 5.0
                while not self._stop.is_set() and not enrich_event.is_set():
                    remaining = wait_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    enrich_event.wait(min(0.2, remaining))

            enriched_match = self._merge_match_extras(match)
            effective_local = LocalPerfectWorldState(enriched_match, session)
            self._publish_prep(effective_local, account_steamid=account_steamid)
            self._update(
                phase="detected",
                message=f"已进入 {match.map_name}，正在识别对手…",
                current_match_id=match.match_id or None,
                map=match.map_name,
                roster_count=len(match.players),
                results=[],
                failed=[],
                timings_s={},
                workers={},
            )

            try:
                targets = prepare_auto_state(
                    effective_local,
                    all_players=self.all_players,
                    account_steamid=account_steamid,
                )
            except Exception as exc:
                self._update(phase="error", message=f"对手识别失败：{exc}")
                self._retry_match_id = match_key
                self._retry_after = time.monotonic() + 30.0
                continue

            def progress(message: str) -> None:
                if not self._analysis_cancel.is_set():
                    self._update(phase="analyzing", message=message)

            self._analysis_requested.clear()
            with self._lock:
                should_auto = self.auto_analyze
                verify_only_flag = self.verify_only
            action_hint = (
                "请确认后开始校验 Demo 可下载性"
                if verify_only_flag
                else "请确认后开始分析"
            )
            self._update(
                phase="awaiting_confirmation",
                message=f"已识别 {len(targets.players)} 名对手，{action_hint}",
                targets=[{"username": player.nickname} for player in targets.players],
            )

            if should_auto:
                signer = self.refresh_signer_status(force=True)
                has_session = getattr(effective_local, "session", None) is not None
                if not signer["ready"]:
                    self._update(
                        message=(
                            f"已识别 {len(targets.players)} 名对手，"
                            f"{signer['message']}（暂不能自动下载 Demo）"
                        ),
                    )
                elif not has_session:
                    self._update(
                        message=(
                            f"已识别 {len(targets.players)} 名对手，"
                            "缺少完美登录会话（请扫码登录完美账号）"
                        ),
                    )
                else:
                    # Publish the busy phase before claiming the shared slot so
                    # the ownership monitor never observes awaiting_confirmation.
                    with self._lock:
                        self._analysis_cancel.clear()
                        self._state["phase"] = "queued"
                        self._state["message"] = (
                            "已自动识别对手，准备校验 Demo 可下载性（不实际下载）…"
                            if self.verify_only
                            else "已自动识别对手，准备开始下载分析…"
                        )
                        self._state["updated_at"] = time.time()
                    claimed = True
                    if self._claim_analysis_slot is not None:
                        try:
                            claimed = bool(self._claim_analysis_slot())
                        except Exception:
                            log.exception(
                                "Could not claim analysis slot for auto-analyze"
                            )
                            claimed = False
                    if claimed:
                        self._analysis_requested.set()
                    else:
                        self._update(
                            phase="awaiting_confirmation",
                            message=(
                                f"已识别 {len(targets.players)} 名对手，"
                                "已有其他分析进行中，请稍后手动开始"
                            ),
                        )

            match_ended = False
            analysis_failed = False
            summary = None
            next_ws_alive_check = time.monotonic() + max(15.0, self._watch_stage_poll_interval)
            while not self._stop.is_set():
                while not self._stop.is_set():
                    if self._analysis_requested.wait(0.5):
                        self._analysis_requested.clear()
                        break
                    follower.poll()
                    self._update(log=follower.diagnostics())
                    snap = follower.snapshot()
                    current = snap.current_match
                    if from_watch_stage:
                        if current is not None and match.match_id and current.match_id != match.match_id:
                            match_ended = True
                        elif time.monotonic() >= next_ws_alive_check:
                            next_ws_alive_check = time.monotonic() + max(15.0, self._watch_stage_poll_interval)
                            check_sess = self.effective_session(getattr(snap, "session", None))
                            if check_sess is not None:
                                try:
                                    live_check = self._live_match_discoverer(check_sess.account_steamid)
                                except Exception:
                                    live_check = "error"
                                if live_check is None or (
                                    isinstance(live_check, WatchStageTeams)
                                    and live_check.match_id != match.match_id
                                ):
                                    match_ended = True
                    elif current is None or (
                        match.match_id and current.match_id != match.match_id
                    ):
                        match_ended = True
                    if match_ended:
                        if active_ipc_roster is not None:
                            self._ipc_watcher.dismiss(active_ipc_roster.roster_key)
                        self._reset_enrichment()
                        self._publish_prep(None)
                        self._update(
                            phase="waiting",
                            message="等待进入下一场完美平台对局…",
                            current_match_id=None,
                            map=None,
                            roster_count=0,
                            targets=[],
                        )
                        break
                    # Refresh effective session in case user just signed in via QR.
                    refreshed_session = self.effective_session(
                        getattr(snap, "session", None)
                    )
                    if refreshed_session is not effective_local.session:
                        effective_local = LocalPerfectWorldState(
                            self._merge_match_extras(match), refreshed_session
                        )
                    # Keep target display names synced once WebAPI stats arrive.
                    enriched_now = self._merge_match_extras(match)
                    if isinstance(enriched_now, CurrentMatch) and enriched_now.extras:
                        try:
                            refreshed_targets = prepare_auto_state(
                                LocalPerfectWorldState(enriched_now, refreshed_session),
                                all_players=self.all_players,
                                account_steamid=account_steamid,
                            )
                            targets = refreshed_targets
                            self._update(
                                targets=[{"username": p.nickname} for p in targets.players]
                            )
                        except Exception:
                            pass
                if match_ended or self._stop.is_set():
                    break

                try:
                    with self._lock:
                        max_demos = self.max_demos
                        verify_only_flag = self.verify_only
                    run_kwargs = {
                        "all_players": self.all_players,
                        "targets": targets,
                        "progress": progress,
                        "cancel_event": self._analysis_cancel,
                    }
                    if verify_only_flag:
                        run_kwargs["verify_only"] = True
                    summary = run_auto_state(
                        effective_local,
                        max_demos,
                        **run_kwargs,
                    )
                except AnalysisCancelled:
                    self._analysis_cancel.clear()
                    self._update(
                        phase="awaiting_confirmation",
                        message="分析已取消，可重新开始",
                    )
                    continue
                except Exception as exc:
                    # Protocol errors are deliberately sanitized by lower layers.
                    self._update(phase="error", message=f"自动侦察失败：{exc}")
                    self._retry_match_id = match_key
                    self._retry_after = time.monotonic() + 30.0
                    analysis_failed = True
                break

            if match_ended or self._stop.is_set() or analysis_failed:
                continue
            if summary is None:
                continue

            self._last_match_id = match_key
            self._retry_match_id = None
            is_verify_result = bool(summary.get("verify_only"))
            if is_verify_result:
                ok_demos = summary.get("unique_demos_downloadable", 0)
                total_demos = summary.get("unique_demos_verified", 0)
                blocked_rows = [
                    item
                    for item in summary.get("failed", [])
                    if isinstance(item, dict) and item.get("discovered_match_ids")
                ]
                if not summary["results"] and blocked_rows:
                    discovered_total = sum(
                        len(item["discovered_match_ids"]) for item in blocked_rows
                    )
                    ready_msg = (
                        f"已查到 {len(blocked_rows)} 名对手共 {discovered_total} 场"
                        f" {summary['map']} 历史对局（未下载），"
                        "但当前完美客户端 PvpAlive.dll 签名组件不兼容"
                    )
                else:
                    ready_msg = (
                        f"Demo 校验完成（未下载）：{len(summary['results'])} 人可用"
                        f"（{ok_demos}/{total_demos} 个 Demo 可下载）"
                    )
            else:
                ready_msg = f"侦察完成：成功 {len(summary['results'])} 人"
            self._update(
                phase="ready",
                message=ready_msg,
                verify_only_result=is_verify_result,
                results=summary["results"],
                failed=summary["failed"],
                map=summary["map"],
                timings_s=summary.get("timings_s", {}),
                workers=summary.get("workers", {}),
            )

            # Keep completed results visible until the current match ends or a
            # different game-start notification arrives.
            ws_check_interval = (
                max(5.0, self._watch_stage_poll_interval)
                if len(match.players) < 10
                else max(15.0, self._watch_stage_poll_interval)
            )
            next_ws_end_check = time.monotonic() + ws_check_interval
            while not self._stop.wait(2.0):
                follower.poll()
                self._update(log=follower.diagnostics())
                snap = follower.snapshot()
                current = snap.current_match
                ended = False
                if from_watch_stage:
                    if current is not None and _match_key(current) != self._last_match_id:
                        ended = True
                    elif time.monotonic() >= next_ws_end_check:
                        ws_check_interval = (
                            max(5.0, self._watch_stage_poll_interval)
                            if len(match.players) < 10
                            else max(15.0, self._watch_stage_poll_interval)
                        )
                        next_ws_end_check = time.monotonic() + ws_check_interval
                        check_sess = self.effective_session(getattr(snap, "session", None))
                        if check_sess is not None:
                            try:
                                live_check = self._live_match_discoverer(check_sess.account_steamid)
                            except Exception:
                                live_check = "error"
                            if live_check is None or (
                                isinstance(live_check, WatchStageTeams)
                                and live_check.match_id != self._last_match_id
                            ):
                                ended = True
                            elif (
                                isinstance(live_check, WatchStageTeams)
                                and len(live_check.all_players) > len(match.players)
                            ):
                                # Silently add any late-connecting teammate(s) to prep panel.
                                roster_ids = (
                                    active_ipc_roster.player_ids
                                    if active_ipc_roster is not None
                                    else ()
                                )
                                updated_match = _match_from_watch_stage(
                                    live_check,
                                    own_steamid=check_sess.account_steamid,
                                    roster_ids=roster_ids,
                                    ordered_halves=bool(active_ipc_roster is not None),
                                )
                                match = updated_match
                                with self._lock:
                                    self._active_match = updated_match
                                self._start_stats_enrichment(
                                    enrichment_key,
                                    updated_match,
                                    check_sess,
                                    check_sess.account_steamid,
                                )
                                self._publish_prep(
                                    LocalPerfectWorldState(updated_match, check_sess),
                                    account_steamid=check_sess.account_steamid,
                                )
                                self._update(roster_count=len(updated_match.players))
                elif current is None or _match_key(current) != self._last_match_id:
                    ended = True
                if ended:
                    if active_ipc_roster is not None:
                        self._ipc_watcher.dismiss(active_ipc_roster.roster_key)
                    self._last_match_id = None
                    self._reset_enrichment()
                    self._publish_prep(None)
                    self._update(
                        phase="waiting",
                        message="等待进入下一场完美平台对局…",
                        current_match_id=None,
                        map=None,
                        roster_count=0,
                        targets=[],
                    )
                    break


def create_app(
    *,
    start_watcher: bool = True,
    max_demos: int = 3,
    all_players: bool = False,
) -> Flask:
    app = Flask(__name__, template_folder="templates", static_folder="static")
    service = AutoScoutService(max_demos=max_demos, all_players=all_players)
    app.config["AUTO_SCOUT_SERVICE"] = service

    @app.get("/")
    def index():
        return render_template("index.html", max_demos=max_demos)

    @app.get("/api/status")
    def api_status():
        return jsonify(service.snapshot())

    @app.post("/api/analyze")
    def api_analyze():
        queued = service.request_analysis()
        return jsonify(queued), 200 if queued["accepted"] else 409

    @app.get("/api/player/<domain>")
    def api_player(domain: str):
        if not DOMAIN_RE.fullmatch(domain):
            abort(404)
        path = Path(DEFAULT_OUTPUT_DIR) / f"player_{domain}.json"
        if not path.is_file():
            abort(404)
        return send_from_directory(path.parent, path.name)

    @app.get("/api/results")
    def api_results():
        path = Path(DEFAULT_OUTPUT_DIR) / "analysis_summary.json"
        if not path.is_file():
            abort(404)
        return send_from_directory(path.parent, path.name)

    @app.get("/maps/<path:filename>")
    def maps(filename: str):
        return send_from_directory(MAPS_DIR, filename)

    @app.get("/icons/<path:filename>")
    def icons(filename: str):
        return send_from_directory(ICONS_DIR, filename)

    @app.get("/core/replay.js")
    def replay_js():
        return send_from_directory(CORE_REPLAY_JS.parent, CORE_REPLAY_JS.name)

    if start_watcher:
        service.start()
    return app


def main() -> None:
    max_demos = int(os.getenv("CS_SCOUT_PWA_MAX_DEMOS", "3"))
    all_players = os.getenv("CS_SCOUT_PWA_ALL_PLAYERS", "0") == "1"
    app = create_app(max_demos=max_demos, all_players=all_players)
    app.run(
        host=os.getenv("CS_SCOUT_PWA_HOST", "127.0.0.1"),
        port=int(os.getenv("CS_SCOUT_PWA_PORT", "5010")),
        debug=False,
        use_reloader=False,
    )


if __name__ == "__main__":
    main()
