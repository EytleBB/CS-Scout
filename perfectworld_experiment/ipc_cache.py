"""Read-only Perfect World desktop IPC SQLite cache reader.

When Perfect World Arena client 1.0.2611+ encrypts ``pvpClient.*.log`` with
``W1~/L1~``, the client still writes ``COMMON_GET_QUERY_MATCH_PLAYER_REQ``
(all 10 matched players with SteamID64, nickname, avatar, score, ladder grade,
and Perfect Power) into ``%APPDATA%\\Wmpvp\\db\\<steamid>.IPC.db`` at the exact
moment matching succeeds — before CS2 launches or WatchStage receives any
in-game players.

This module reads that SQLite cache strictly read-only (``?mode=ro``) and
reuses the shared AES-256-ECB payload decoder in ``pwa_protocol``.  It never
modifies client files and never inspects credential rows.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Mapping

from .current_match import RawMatchPlayer
from .player_stats import PlayerStats, _normalize_media_url
from .pwa_client import STEAM_ID_RE
from .pwa_protocol import decrypt_response


DEFAULT_DB_DIR = Path(os.getenv("APPDATA", "")) / "Wmpvp" / "db"
MATCH_PLAYER_ORG = "COMMON_GET_QUERY_MATCH_PLAYER_REQ"
MATCH_PRI_ORG = "CSGO_EMIT_GET_MATCH_PRI_REQ"
DEFAULT_MAX_FILE_AGE_S = 4 * 3600.0  # 4 hours


@dataclass(frozen=True)
class IpcMatchRoster:
    """10-player pre-game roster captured from the client's local IPC cache."""

    row_id: int
    update_time_ms: int
    players: tuple[RawMatchPlayer, ...]
    extras: Mapping[str, PlayerStats]

    @property
    def player_ids(self) -> tuple[str, ...]:
        return tuple(p.steam_id or p.player_id for p in self.players)

    @property
    def roster_key(self) -> str:
        return f"ipc:{self.row_id}:{self.update_time_ms}"


def _int_or_none(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _text_or_none(value: object) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _decode_ipc_blob(raw_data: object) -> dict[str, object] | None:
    if not isinstance(raw_data, str) or "$$" not in raw_data:
        return None
    token, ciphertext = raw_data.split("$$", 1)
    if len(token) != 6 or not ciphertext:
        return None
    try:
        plaintext = decrypt_response(ciphertext, token)
        parsed = json.loads(plaintext)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_match_players_payload(
    row_id: int,
    update_time_ms: int,
    payload: Mapping[str, object],
    own_steamid: str,
) -> IpcMatchRoster | None:
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return None
    players_info = data.get("players_info")
    if not isinstance(players_info, Mapping) or len(players_info) != 10:
        return None

    players: list[RawMatchPlayer] = []
    extras: dict[str, PlayerStats] = {}
    seen: set[str] = set()
    for slot_index, (key, entry) in enumerate(players_info.items()):
        if not isinstance(entry, Mapping):
            return None
        sid = _text_or_none(
            entry.get("steamId") or entry.get("userId") or entry.get("uid") or key
        )
        if not sid or not STEAM_ID_RE.fullmatch(sid) or sid in seen:
            return None
        seen.add(sid)
        nickname = _text_or_none(
            entry.get("nickname") or entry.get("name") or entry.get("defaultNickname")
        )
        score = _int_or_none(entry.get("score"))
        avatar = _normalize_media_url(
            entry.get("avatar") or entry.get("defaultAvatar")
        )
        rank_desc = _text_or_none(entry.get("ladderGrade"))
        pp_raw = entry.get("perfectPower")
        perfect_power = (
            _int_or_none(pp_raw.get("perfectPower"))
            if isinstance(pp_raw, Mapping)
            else _int_or_none(pp_raw)
        )
        players.append(
            RawMatchPlayer(
                player_id=sid,
                steam_id=sid,
                nickname=nickname,
                slot_id=slot_index,
                team_id=1 if slot_index < 5 else 2,
                score=score,
            )
        )
        extras[sid] = PlayerStats(
            steam_id=sid,
            nickname=nickname,
            avatar=avatar,
            score=score,
            perfect_power=perfect_power,
            rank_desc=rank_desc,
        )

    if len(players) != 10 or own_steamid not in seen:
        return None
    return IpcMatchRoster(
        row_id=row_id,
        update_time_ms=update_time_ms,
        players=tuple(players),
        extras=extras,
    )


def _extract_finished_pri_info(
    payload: Mapping[str, object] | None,
) -> tuple[str | None, frozenset[str]]:
    if not isinstance(payload, Mapping):
        return None, frozenset()
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return None, frozenset()
    match_id: str | None = None
    pids: set[str] = set()
    for key, entry in data.items():
        if STEAM_ID_RE.fullmatch(str(key)):
            pids.add(str(key))
        if isinstance(entry, Mapping):
            uid = _text_or_none(entry.get("user_id"))
            if uid and STEAM_ID_RE.fullmatch(uid):
                pids.add(uid)
            if match_id is None:
                mid = _text_or_none(entry.get("match"))
                if mid and mid.isdigit():
                    match_id = mid
    return match_id, frozenset(pids)


def read_latest_ipc_match(
    own_steamid: str,
    *,
    db_dir: str | os.PathLike[str] | None = None,
    max_file_age_s: float = DEFAULT_MAX_FILE_AGE_S,
) -> tuple[IpcMatchRoster | None, int]:
    """Return ``(roster, latest_finished_pri_update_ms)`` if an active pre-game roster exists.

    Returns ``(None, finished_ms)`` when the DB is absent, stale, or the latest
    10-player entry already corresponds to a finished match.
    """
    if not own_steamid or not STEAM_ID_RE.fullmatch(own_steamid):
        return None, 0
    root = Path(db_dir) if db_dir is not None else DEFAULT_DB_DIR
    db_path = root / f"{own_steamid}.IPC.db"
    if not db_path.is_file():
        return None, 0

    wal_path = root / f"{own_steamid}.IPC.db-wal"
    latest_mtime = 0.0
    for candidate in (db_path, wal_path):
        try:
            if candidate.is_file():
                latest_mtime = max(latest_mtime, candidate.stat().st_mtime)
        except OSError:
            continue
    if max_file_age_s > 0 and latest_mtime > 0 and (time.time() - latest_mtime) > max_file_age_s:
        return None, 0

    uri = f"file:{db_path.as_posix()}?mode=ro"
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(uri, uri=True, timeout=0.5)
        cur = con.cursor()
        player_row = cur.execute(
            "SELECT _id, update_time, data FROM IPC_MEMORY_CACHE__prod "
            "WHERE org = ? ORDER BY update_time DESC, _id DESC LIMIT 1",
            (MATCH_PLAYER_ORG,),
        ).fetchone()
        pri_row = cur.execute(
            "SELECT update_time, data FROM IPC_MEMORY_CACHE__prod "
            "WHERE org = ? ORDER BY update_time DESC, _id DESC LIMIT 1",
            (MATCH_PRI_ORG,),
        ).fetchone()
    except sqlite3.Error:
        return None, 0
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass

    finished_ms = 0
    finished_pids: frozenset[str] = frozenset()
    if pri_row is not None:
        finished_ms = _int_or_none(pri_row[0]) or 0
        pri_payload = _decode_ipc_blob(pri_row[1])
        _, finished_pids = _extract_finished_pri_info(pri_payload)

    if player_row is None:
        return None, finished_ms
    row_id = _int_or_none(player_row[0]) or 0
    update_ms = _int_or_none(player_row[1]) or 0
    # If the latest post-match PRI report is newer than the player query, the
    # match has already finished.
    if finished_ms > 0 and update_ms <= finished_ms:
        return None, finished_ms

    decoded = _decode_ipc_blob(player_row[2])
    if decoded is None:
        return None, finished_ms
    roster = _parse_match_players_payload(row_id, update_ms, decoded, own_steamid)
    if roster is None:
        return None, finished_ms
    if finished_pids and frozenset(roster.player_ids) == finished_pids:
        return None, finished_ms
    return roster, finished_ms


class IpcCacheWatcher:
    """Lightweight mtime-gated watcher over ``%APPDATA%\\Wmpvp\\db\\<id>.IPC.db``."""

    def __init__(
        self,
        *,
        db_dir: str | os.PathLike[str] | None = None,
        max_file_age_s: float = DEFAULT_MAX_FILE_AGE_S,
    ) -> None:
        self._db_dir = Path(db_dir) if db_dir is not None else DEFAULT_DB_DIR
        self._max_file_age_s = float(max_file_age_s)
        self._last_sig: tuple[str, float, int, float, int] | None = None
        self._cached_roster: IpcMatchRoster | None = None
        self._cached_finished_ms: int = 0
        self._dismissed_keys: set[str] = set()

    def _file_signature(self, steam_id: str) -> tuple[str, float, int, float, int] | None:
        db_path = self._db_dir / f"{steam_id}.IPC.db"
        try:
            db_stat = db_path.stat()
        except OSError:
            return None
        wal_path = self._db_dir / f"{steam_id}.IPC.db-wal"
        try:
            wal_stat = wal_path.stat()
            wal_mtime, wal_size = wal_stat.st_mtime, wal_stat.st_size
        except OSError:
            wal_mtime, wal_size = 0.0, 0
        return (steam_id, db_stat.st_mtime, db_stat.st_size, wal_mtime, wal_size)

    def dismiss(self, roster_key: str) -> None:
        if roster_key:
            self._dismissed_keys.add(roster_key)

    def poll(
        self,
        own_steamid: str | None,
        *,
        max_file_age_s: float | None = None,
    ) -> IpcMatchRoster | None:
        if not own_steamid or not STEAM_ID_RE.fullmatch(own_steamid):
            return None
        sig = self._file_signature(own_steamid)
        if sig is None:
            self._last_sig = None
            self._cached_roster = None
            return None
        if sig != self._last_sig or max_file_age_s is not None:
            self._last_sig = sig
            effective_max_age = (
                self._max_file_age_s
                if max_file_age_s is None
                else float(max_file_age_s)
            )
            self._cached_roster, self._cached_finished_ms = read_latest_ipc_match(
                own_steamid,
                db_dir=self._db_dir,
                max_file_age_s=effective_max_age,
            )
        roster = self._cached_roster
        if roster is None or roster.roster_key in self._dismissed_keys:
            return None
        return roster

    def latest_finished_ms(self) -> int:
        return self._cached_finished_ms
