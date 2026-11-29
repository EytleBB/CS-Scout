"""5E pre-match data aggregation and prep-panel assembly.

Combines passive CDP network captures (``/api/user/info``,
``/player/elo/info/batch``, ``/player/map-ext/batch``, ``/api/data/match/``)
and optional public Gate recent-match rows into the same pre-match panel JSON
contract consumed by ``server/static/prep.js``.

Metrics are never fabricated: missing values stay ``None`` and players without
platform data are reported as ``has_stats: False``.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
import re
import time
from typing import Iterable, Mapping

SOURCE = "fivee"
AVATAR_CDN_BASE = "https://oss-arena.5eplay.com/"
DEFAULT_MATCH_MODE = "9"
DEFAULT_BUCKET_WINDOW_S = 60.0
DEFAULT_DEDUP_TTL_S = 120.0
DEFAULT_CACHE_TTL_S = 15 * 60.0
PARTY_MIN_SIZE = 2
PARTY_MAX_SIZE = 5

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
_STEAM_ID_RE = re.compile(r"765\d{14}\Z")


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("%"):
            text = text[:-1].strip()
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _positive_num(value: object) -> float | None:
    number = _num(value)
    return number if number is not None and number > 0 else None


def _int_or_none(value: object) -> int | None:
    number = _num(value)
    if number is None:
        return None
    return int(round(number))


def _rate_or_none(value: object) -> float | None:
    """Normalize a 0..1 or 0..100 percentage into 0..1."""
    number = _num(value)
    if number is None or number < 0:
        return None
    if number > 1.0:
        if number <= 100.0:
            number = number / 100.0
        else:
            return None
    return round(number, 4)


def _parse_json_obj(value: object) -> dict | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _normalize_avatar(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.startswith(("http://", "https://")):
        return text
    return f"{AVATAR_CDN_BASE}{text.lstrip('/')}"


def _valid_uuid(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return text if _UUID_RE.fullmatch(text) else ""


def _valid_steam_id(value: object) -> str | None:
    text = str(value or "").strip()
    return text if _STEAM_ID_RE.fullmatch(text) else None


def _unique_uuids(values: Iterable[object]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        uid = _valid_uuid(raw)
        if not uid or uid in seen:
            continue
        seen.add(uid)
        result.append(uid)
    return result


def _average(values: Iterable[float | None], *, digits: int | None = None) -> float | None:
    numbers = [float(value) for value in values if value is not None]
    if not numbers:
        return None
    avg = sum(numbers) / len(numbers)
    return round(avg, digits) if digits is not None else avg


def _extract_mode_key(request_body: object) -> str:
    if isinstance(request_body, dict):
        modes = request_body.get("match_mode")
        if isinstance(modes, list) and modes:
            first = str(modes[0]).strip()
            if first:
                return first
        single = request_body.get("match_mode")
        if isinstance(single, (int, str)) and not isinstance(single, bool):
            text = str(single).strip()
            if text:
                return text
    return DEFAULT_MATCH_MODE


def _response_data(payload: object) -> object:
    if not isinstance(payload, dict):
        return None
    if "data" in payload:
        return payload.get("data")
    return payload


def _extract_uuids_from_capture(
    kind: str,
    request_body: object,
    response_body: object,
) -> list[str]:
    candidates: list[object] = []
    if isinstance(request_body, dict):
        if kind == "elo_info_batch":
            for key in ("user", "uuids"):
                raw = request_body.get(key)
                if isinstance(raw, list):
                    candidates.extend(raw)
                    break
        elif kind in {"user_info", "map_ext_batch"}:
            for key in ("uuids", "user"):
                raw = request_body.get(key)
                if isinstance(raw, list):
                    candidates.extend(raw)
                    break
    uuids = _unique_uuids(candidates)
    if uuids:
        return uuids

    data = _response_data(response_body)
    if kind == "match_detail" and isinstance(data, dict):
        found: list[object] = []
        for group_key in ("group_1", "group_2"):
            group = data.get(group_key)
            if not isinstance(group, list):
                continue
            for entry in group:
                if not isinstance(entry, dict):
                    continue
                ud = entry.get("user_info", {}).get("user_data", {})
                if isinstance(ud, dict):
                    found.append(ud.get("uuid"))
        return _unique_uuids(found)

    if isinstance(data, dict):
        return _unique_uuids(data.keys())
    return []


def _parse_user_info_entry(uuid: str, raw: object) -> dict[str, object]:
    if not isinstance(raw, dict):
        return {}
    special = _parse_json_obj(raw.get("special_data")) or {}
    level_stats = (
        special.get("csgo_level_id_9")
        if isinstance(special.get("csgo_level_id_9"), dict)
        else None
    )
    if not level_stats or not _positive_num(level_stats.get("rating")):
        alt = special.get("csgo_level_id_8")
        if isinstance(alt, dict) and _positive_num(alt.get("rating")):
            level_stats = alt
    if not isinstance(level_stats, dict):
        level_stats = {}

    elo_9 = _positive_num(raw.get("csgo_elo_9"))
    elo_default = _positive_num(raw.get("csgo_elo"))
    match_count_9 = _int_or_none(raw.get("csgo_match_count_9"))
    return {
        "uuid": _valid_uuid(raw.get("uuid")) or uuid,
        "username": str(raw.get("username") or "").strip(),
        "domain": str(raw.get("domain") or "").strip(),
        "steam_id": _valid_steam_id(raw.get("steam_id") or raw.get("steamid")),
        "avatar": _normalize_avatar(raw.get("avatar_url")),
        "elo": elo_9 if elo_9 is not None else elo_default,
        "csgo_rating": _positive_num(raw.get("csgo_rating")),
        "season_total": match_count_9 if match_count_9 is not None and match_count_9 >= 0 else None,
        "special_rating": _positive_num(level_stats.get("rating")),
        "special_adr": _positive_num(level_stats.get("adr")),
        "special_rws": _positive_num(level_stats.get("rws")),
    }


def _parse_elo_entry(raw: object, mode_key: str = DEFAULT_MATCH_MODE) -> dict[str, object]:
    if not isinstance(raw, dict):
        return {}
    modes = raw.get("modes")
    mode_entry = None
    if isinstance(modes, dict):
        candidate = modes.get(mode_key)
        if isinstance(candidate, dict):
            mode_entry = candidate
        else:
            for fallback in modes.values():
                if isinstance(fallback, dict):
                    mode_entry = fallback
                    break
    elif "elo" in raw or "specialData" in raw:
        mode_entry = raw
    if not isinstance(mode_entry, dict):
        return {}

    elo = _positive_num(mode_entry.get("elo"))
    match_total = _int_or_none(mode_entry.get("matchTotal"))
    rank = _int_or_none(mode_entry.get("rank"))
    season = str(mode_entry.get("season") or "").strip()

    special = _parse_json_obj(mode_entry.get("specialData")) or {}
    match_data = special.get("match_data")
    recent_results: list[str] = []
    recent_ratings: list[float] = []
    latest_match_id = ""
    if isinstance(match_data, list):
        for item in match_data:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("match_id") or "").strip()
            if not mid:
                continue
            if not latest_match_id:
                latest_match_id = mid
            is_win = _int_or_none(item.get("is_win"))
            if is_win == 1:
                recent_results.append("win")
            elif is_win == -1:
                recent_results.append("lose")
            elif is_win == 0:
                recent_results.append("draw")
            delta = _num(item.get("change_elo"))
            if delta is not None:
                recent_ratings.append(round(delta, 2))

    decided = [r for r in recent_results if r in {"win", "lose"}]
    recent_win_rate = (
        round(sum(1 for r in decided if r == "win") / len(decided), 4)
        if decided
        else None
    )

    rank_parts = []
    if season:
        rank_parts.append(season)
    if rank is not None and rank > 0:
        rank_parts.append(f"#{rank}")

    return {
        "elo": elo,
        "season_total": match_total if match_total is not None and match_total >= 0 else None,
        "recent_results": recent_results[:10],
        "recent_ratings": recent_ratings[:10],
        "recent_win_rate": recent_win_rate,
        "latest_match_id": latest_match_id,
        "rank_desc": " ".join(rank_parts) if rank_parts else None,
    }


def _parse_map_ext_entry(raw: object, map_name: str) -> dict[str, object]:
    if not isinstance(raw, dict) or not map_name:
        return {}
    target_key = map_name.strip().casefold()
    entry = None
    for key, value in raw.items():
        if isinstance(key, str) and key.strip().casefold() == target_key and isinstance(value, dict):
            entry = value
            break
    if not isinstance(entry, dict):
        return {}

    total = _int_or_none(entry.get("matchTotal"))
    wins = _int_or_none(entry.get("winTotal"))
    if total is not None and total <= 0:
        return {
            "map_total": 0,
            "map_win_rate": None,
            "map_sample_low": False,
            "rating": None,
            "adr": None,
            "rws": None,
            "recent_per_win": None,
        }

    per_win = _rate_or_none(entry.get("perWin"))
    if per_win is None and total and wins is not None and total > 0:
        per_win = round(max(0.0, min(1.0, wins / total)), 4)

    recent_per_win = _rate_or_none(entry.get("recentPerWin"))
    return {
        "map_total": total,
        "map_win_rate": per_win,
        "map_sample_low": bool(total is not None and 0 < total < 3),
        "rating": _positive_num(entry.get("rating")),
        "adr": _positive_num(entry.get("adr")),
        "rws": _positive_num(entry.get("rws")),
        "recent_per_win": recent_per_win,
    }


def _parse_match_detail_entry(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict):
        return {}
    user_info = raw.get("user_info") if isinstance(raw.get("user_info"), dict) else {}
    ud = user_info.get("user_data") if isinstance(user_info.get("user_data"), dict) else {}
    profile = ud.get("profile") if isinstance(ud.get("profile"), dict) else {}
    steam = ud.get("steam") if isinstance(ud.get("steam"), dict) else {}
    fight = raw.get("fight") if isinstance(raw.get("fight"), dict) else {}
    sts = raw.get("sts") if isinstance(raw.get("sts"), dict) else {}
    level_info = raw.get("level_info") if isinstance(raw.get("level_info"), dict) else {}

    kills = _num(fight.get("kill"))
    deaths = _num(fight.get("death"))
    rounds = _num(fight.get("round_total"))
    first_kills = _num(fight.get("first_kill"))
    kd = None
    if kills is not None and deaths is not None:
        if deaths > 0:
            kd = round(kills / deaths, 2)
        elif kills > 0:
            kd = round(kills, 2)
        else:
            kd = 0.0
    kpr = round(kills / rounds, 2) if kills is not None and rounds and rounds > 0 else None
    fkr = round(first_kills / rounds, 4) if first_kills is not None and rounds and rounds > 0 else None
    rating = _positive_num(fight.get("rating2")) or _positive_num(fight.get("rating"))

    return {
        "uuid": _valid_uuid(ud.get("uuid")),
        "username": str(ud.get("username") or "").strip(),
        "domain": str(ud.get("domain") or "").strip(),
        "steam_id": _valid_steam_id(steam.get("steamId") or steam.get("steam_id")),
        "avatar": _normalize_avatar(profile.get("avatarUrl") or profile.get("avatar_url")),
        "elo": _positive_num(sts.get("origin_elo")),
        "rating": rating,
        "adr": _positive_num(fight.get("adr")),
        "rws": _positive_num(fight.get("rws")),
        "kd": kd,
        "headshot_rate": _rate_or_none(fight.get("per_headshot")),
        "kills_per_round": kpr,
        "first_kill_rate": fkr,
        "rank_desc": str(level_info.get("level_name") or "").strip() or None,
    }


def _parse_recent_matches_summary(
    matches: Iterable[object],
    map_name: str = "",
) -> dict[str, object]:
    """Summarize Gate recent-match rows into genuine K/D and fallback stats."""
    rows = [row for row in matches if isinstance(row, dict)][:10]
    if not rows:
        return {}

    total_kills = 0.0
    total_deaths = 0.0
    kd_samples: list[float] = []
    have_kill_death = False
    total_rounds = 0.0
    round_kills = 0.0
    round_first_kills = 0.0
    have_first_kills = False
    ratings: list[float] = []
    adrs: list[float] = []
    rwss: list[float] = []
    hs_rates: list[float] = []
    recent_results: list[str] = []
    map_total = 0
    map_wins = 0
    target_map = map_name.strip().casefold()

    for row in rows:
        kills = _num(row.get("kill") if "kill" in row else row.get("kills"))
        deaths = _num(row.get("death") if "death" in row else row.get("deaths"))
        rounds = _num(row.get("round_total") if "round_total" in row else row.get("rounds"))
        if kills is not None and deaths is not None:
            have_kill_death = True
            total_kills += max(0.0, kills)
            total_deaths += max(0.0, deaths)
            if rounds is not None and rounds > 0:
                total_rounds += rounds
                round_kills += max(0.0, kills)
                fk = _num(row.get("first_kill"))
                if fk is not None:
                    have_first_kills = True
                    round_first_kills += max(0.0, fk)
        else:
            direct_kd = _num(row.get("kd") if "kd" in row else row.get("k_d"))
            if direct_kd is not None and direct_kd >= 0:
                kd_samples.append(direct_kd)

        rating = _positive_num(row.get("rating2")) or _positive_num(row.get("rating"))
        if rating is not None:
            ratings.append(rating)
        adr = _positive_num(row.get("adr"))
        if adr is not None:
            adrs.append(adr)
        rws = _positive_num(row.get("rws"))
        if rws is not None:
            rwss.append(rws)
        hs = _rate_or_none(
            row.get("per_headshot") if "per_headshot" in row else row.get("headshot_rate")
        )
        if hs is not None:
            hs_rates.append(hs)

        outcome = _row_outcome(row)
        if outcome:
            recent_results.append(outcome)

        row_map = str(row.get("map") or row.get("map_name") or "").strip().casefold()
        if target_map and row_map == target_map and outcome in {"win", "lose", "draw"}:
            map_total += 1
            if outcome == "win":
                map_wins += 1

    kd = None
    if have_kill_death:
        if total_deaths > 0:
            kd = round(total_kills / total_deaths, 2)
        elif total_kills > 0:
            kd = round(total_kills, 2)
        else:
            kd = 0.0
    elif kd_samples:
        kd = round(sum(kd_samples) / len(kd_samples), 2)

    decided = [item for item in recent_results if item in {"win", "lose"}]
    recent_win_rate = (
        round(sum(1 for item in decided if item == "win") / len(decided), 4)
        if decided
        else None
    )
    return {
        "kd": kd,
        "rating": _average(ratings, digits=2),
        "adr": _average(adrs, digits=1),
        "rws": _average(rwss, digits=2),
        "headshot_rate": _average(hs_rates, digits=4),
        "kills_per_round": round(round_kills / total_rounds, 2) if total_rounds > 0 else None,
        "first_kill_rate": (
            round(round_first_kills / total_rounds, 4)
            if total_rounds > 0 and have_first_kills
            else None
        ),
        "recent_results": recent_results,
        "recent_win_rate": recent_win_rate,
        "map_total": map_total if map_total > 0 else None,
        "map_win_rate": round(map_wins / map_total, 4) if map_total > 0 else None,
    }


def _row_outcome(row: dict) -> str:
    is_tie = _int_or_none(row.get("is_tie"))
    if is_tie == 1:
        return "draw"
    raw_win = row.get("is_win")
    if raw_win is None:
        raw_win = row.get("win")
    if isinstance(raw_win, bool):
        return "win" if raw_win else "lose"
    win_int = _int_or_none(raw_win)
    if win_int == 1:
        return "win"
    if win_int in (0, -1):
        # Gate match/list uses 1=win, 0=loss (or -1=loss in elo specialData).
        if is_tie == 0 or "is_tie" in row or win_int == -1 or "kill" in row or "match_code" in row:
            return "lose"
    text = str(row.get("result") or "").strip().casefold()
    if text in {"win", "w", "victory"}:
        return "win"
    if text in {"lose", "loss", "l", "defeat"}:
        return "lose"
    if text in {"draw", "tie", "d"}:
        return "draw"
    return ""


def _party_marks_from_rooms(rooms: Iterable[Iterable[str]] | None) -> dict[str, tuple[int, int]]:
    marks: dict[str, tuple[int, int]] = {}
    if not rooms:
        return marks
    ordinal = 0
    for room in rooms:
        members = _unique_uuids(room)
        if not PARTY_MIN_SIZE <= len(members) <= PARTY_MAX_SIZE:
            continue
        ordinal += 1
        for uid in members:
            marks[uid] = (ordinal, len(members))
    return marks


def _infer_single_map(
    map_ext_by_uuid: Mapping[str, dict],
    allowed_maps: Iterable[str],
) -> str:
    """Only infer a map from map-ext when responses specify a single map key."""
    allowed = {str(item).strip().casefold() for item in allowed_maps if item}
    observed: set[str] = set()
    for entry in map_ext_by_uuid.values():
        if not isinstance(entry, dict):
            continue
        keys = [
            key.strip().casefold()
            for key in entry.keys()
            if isinstance(key, str) and (not allowed or key.strip().casefold() in allowed)
        ]
        if len(keys) != 1:
            return ""
        observed.add(keys[0])
    return next(iter(observed)) if len(observed) == 1 else ""


def empty_prep_panel(*, fresh: bool | None = None, source: str = SOURCE) -> dict[str, object]:
    return {
        "available": False,
        "source": source,
        "fresh": fresh,
        "match_id": None,
        "map": None,
        "ready_left_time_ms": None,
        "own_side": None,
        "teams": [],
        "unassigned": [],
        "stats_coverage": {"with_stats": 0, "total": 0},
    }


def _team_aggregates(players: list[dict[str, object]]) -> dict[str, object]:
    with_stats = [player for player in players if player.get("has_stats")]
    weighted_total = 0
    weighted_wins = 0.0
    for player in with_stats:
        rate = player.get("map_win_rate")
        total = player.get("map_total")
        if rate is None or not total:
            continue
        weighted_total += int(total)
        weighted_wins += float(rate) * int(total)
    return {
        "avg_score": _average(player.get("score") for player in with_stats),
        "avg_adpr": _average(player.get("adpr") for player in with_stats),
        "avg_recent_rating": _average(player.get("recent_rating") for player in with_stats),
        "avg_season_rating": _average(player.get("season_rating") for player in with_stats),
        "avg_kd": _average(player.get("kd") for player in with_stats),
        "avg_rws": _average(player.get("we_avg") for player in with_stats),
        "avg_perfect_power": None,
        "avg_recent_win_rate": _average(player.get("recent_win_rate") for player in with_stats),
        "map_win_rate": (weighted_wins / weighted_total) if weighted_total else None,
        "with_stats": len(with_stats),
        "map_sample_low": sum(1 for player in with_stats if player.get("map_sample_low")),
    }


class FiveEMatchAggregator:
    """Correlate captured 5E HTTP batches and assemble 10-player prep panels.

    Uses TTL-based dedup instead of a permanent emitted-set so consecutive
    rematches involving the same 10 players still trigger normally.
    """

    def __init__(
        self,
        *,
        bucket_window_s: float = DEFAULT_BUCKET_WINDOW_S,
        dedup_ttl_s: float = DEFAULT_DEDUP_TTL_S,
        cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
    ) -> None:
        self.bucket_window_s = max(5.0, float(bucket_window_s))
        self.dedup_ttl_s = max(10.0, float(dedup_ttl_s))
        self.cache_ttl_s = max(60.0, float(cache_ttl_s))
        self._user_info: dict[str, tuple[float, dict]] = {}
        self._elo_info: dict[str, tuple[float, dict, str]] = {}
        self._map_ext: dict[str, tuple[float, dict]] = {}
        self._match_details: dict[str, tuple[float, dict]] = {}
        self._recent_matches: dict[str, tuple[float, list[dict]]] = {}
        self._buckets: dict[str, dict[str, object]] = {}
        self._emitted_at: dict[str, float] = {}
        self._last_capture_at: float = 0.0

    @property
    def last_capture_at(self) -> float:
        return self._last_capture_at

    def _prune(self, now: float) -> None:
        cache_cutoff = now - self.cache_ttl_s
        for store in (
            self._user_info,
            self._elo_info,
            self._map_ext,
            self._match_details,
            self._recent_matches,
        ):
            stale = [key for key, value in store.items() if value[0] < cache_cutoff]
            for key in stale:
                store.pop(key, None)

        bucket_cutoff = now - self.bucket_window_s
        stale_buckets = [
            key
            for key, bucket in self._buckets.items()
            if float(bucket.get("updated_at", 0.0)) < bucket_cutoff
        ]
        for key in stale_buckets:
            self._buckets.pop(key, None)

        dedup_cutoff = now - self.dedup_ttl_s
        stale_emitted = [
            key for key, ts in self._emitted_at.items() if ts < dedup_cutoff
        ]
        for key in stale_emitted:
            self._emitted_at.pop(key, None)

    def ingest_user_info(self, data: object, *, now: float | None = None) -> list[str]:
        ts = float(now if now is not None else time.time())
        if not isinstance(data, dict):
            return []
        updated: list[str] = []
        for key, raw in data.items():
            uid = _valid_uuid(key)
            if not uid and isinstance(raw, dict):
                uid = _valid_uuid(raw.get("uuid"))
            if not uid or not isinstance(raw, dict):
                continue
            self._user_info[uid] = (ts, deepcopy(raw))
            updated.append(uid)
        if updated:
            self._last_capture_at = max(self._last_capture_at, ts)
        return updated

    def ingest_elo_info(
        self,
        data: object,
        *,
        mode_key: str = DEFAULT_MATCH_MODE,
        now: float | None = None,
    ) -> list[str]:
        ts = float(now if now is not None else time.time())
        if not isinstance(data, dict):
            return []
        updated: list[str] = []
        for key, raw in data.items():
            uid = _valid_uuid(key)
            if not uid or not isinstance(raw, dict):
                continue
            self._elo_info[uid] = (ts, deepcopy(raw), mode_key or DEFAULT_MATCH_MODE)
            updated.append(uid)
        if updated:
            self._last_capture_at = max(self._last_capture_at, ts)
        return updated

    def ingest_map_ext(self, data: object, *, now: float | None = None) -> list[str]:
        ts = float(now if now is not None else time.time())
        if not isinstance(data, dict):
            return []
        updated: list[str] = []
        for key, raw in data.items():
            uid = _valid_uuid(key)
            if not uid or not isinstance(raw, dict):
                continue
            self._map_ext[uid] = (ts, deepcopy(raw))
            updated.append(uid)
        if updated:
            self._last_capture_at = max(self._last_capture_at, ts)
        return updated

    def ingest_match_detail(
        self,
        match_code: str,
        detail: object,
        *,
        now: float | None = None,
    ) -> list[str]:
        ts = float(now if now is not None else time.time())
        if not isinstance(detail, dict):
            return []
        data = _response_data(detail)
        if not isinstance(data, dict):
            return []
        code = str(match_code or "").strip()
        if not code:
            main = data.get("main")
            if isinstance(main, dict):
                code = str(main.get("match_code") or "").strip()
        if code:
            self._match_details[code] = (ts, deepcopy(data))
        uuids = _extract_uuids_from_capture("match_detail", None, {"data": data})
        if uuids:
            self._last_capture_at = max(self._last_capture_at, ts)
        return uuids

    def ingest_recent_matches(
        self,
        uuid: str,
        matches: Iterable[object],
        *,
        now: float | None = None,
    ) -> bool:
        uid = _valid_uuid(uuid)
        if not uid:
            return False
        ts = float(now if now is not None else time.time())
        rows = [deepcopy(item) for item in matches if isinstance(item, dict)][:10]
        self._recent_matches[uid] = (ts, rows)
        return bool(rows)

    def cached_user_players(self, roster: Iterable[str], *, now: float | None = None) -> dict[str, dict]:
        """Return normalized identity records already cached from CDP user_info."""
        ts = float(now if now is not None else time.time())
        self._prune(ts)
        result: dict[str, dict] = {}
        for uid in _unique_uuids(roster):
            cached = self._user_info.get(uid)
            if cached is None:
                continue
            parsed = _parse_user_info_entry(uid, cached[1])
            if parsed.get("username"):
                result[uid] = {
                    "uuid": uid,
                    "username": str(parsed.get("username") or ""),
                    "steamid": str(parsed.get("steam_id") or ""),
                    "domain": str(parsed.get("domain") or ""),
                }
        return result

    def has_batch_stats_for(self, roster: Iterable[str], *, now: float | None = None) -> tuple[bool, bool]:
        """Return ``(has_elo, has_map_ext)`` coverage flags for a 10-player roster."""
        ts = float(now if now is not None else time.time())
        self._prune(ts)
        uuids = _unique_uuids(roster)
        if not uuids:
            return False, False
        has_elo = all(uid in self._elo_info for uid in uuids)
        has_map_ext = all(uid in self._map_ext for uid in uuids)
        return has_elo, has_map_ext

    def ingest_capture(
        self,
        payload: Mapping[str, object],
        *,
        allowed_maps: Iterable[str] = (),
        active_roster: Iterable[str] = (),
        now: float | None = None,
    ) -> dict[str, object] | None:
        """Ingest one ``ResponseCapture`` payload; optionally emit a fallback match."""
        ts = float(now if now is not None else payload.get("captured_at") or time.time())
        self._prune(ts)

        kind = str(payload.get("kind") or "").strip()
        request_body = payload.get("request_body")
        response_body = payload.get("response_body")
        data = _response_data(response_body)

        if kind == "user_info":
            self.ingest_user_info(data, now=ts)
        elif kind == "elo_info_batch":
            self.ingest_elo_info(data, mode_key=_extract_mode_key(request_body), now=ts)
        elif kind == "map_ext_batch":
            self.ingest_map_ext(data, now=ts)
        elif kind == "match_detail":
            self.ingest_match_detail(str(payload.get("match_code") or ""), response_body, now=ts)
            return None
        else:
            return None

        uuids = _extract_uuids_from_capture(kind, request_body, response_body)
        if len(uuids) != 10:
            return None

        key = ",".join(sorted(uuids))
        active_set = set(_unique_uuids(active_roster))
        if len(active_set) == 10 and set(uuids) == active_set:
            # Active match already tracks this exact 10-player roster; only
            # refresh stats without emitting a duplicate candidate.
            return None

        last_emitted = self._emitted_at.get(key)
        if last_emitted is not None and ts - last_emitted < self.dedup_ttl_s:
            # Trailing batches from a just-emitted capture still refresh the
            # per-UUID caches above, but must not seed a phantom next bucket.
            return None

        bucket = self._buckets.get(key)
        if bucket is None or ts - float(bucket.get("created_at", 0.0)) > self.bucket_window_s:
            bucket = {
                "created_at": ts,
                "updated_at": ts,
                "uuids": list(uuids),
                "kinds": set(),
            }
            self._buckets[key] = bucket
        else:
            bucket["updated_at"] = ts
            if kind == "user_info":
                bucket["uuids"] = list(uuids)

        kinds = bucket["kinds"]
        assert isinstance(kinds, set)
        kinds.add(kind)

        # Require user_info plus at least one stats batch so we have real
        # usernames/SteamIDs/domains and live ratings before triggering.
        if "user_info" not in kinds or not (kinds & {"elo_info_batch", "map_ext_batch"}):
            return None

        ordered = list(bucket["uuids"])
        self._emitted_at[key] = ts
        self._buckets.pop(key, None)

        digest = hashlib.sha256(key.encode("ascii")).hexdigest()[:12]
        map_ext_subset = {
            uid: self._map_ext[uid][1]
            for uid in ordered
            if uid in self._map_ext
        }
        inferred_map = _infer_single_map(map_ext_subset, allowed_maps)
        return {
            "match_id": f"cdp_{digest}_{int(ts)}",
            "map": inferred_map,
            "team_1": ordered[:5],
            "team_2": ordered[5:10],
            "self_uuid": "",
            "source": "cdp_capture",
        }

    def build_prep_panel(
        self,
        *,
        match_id: str | None,
        map_name: str | None,
        team_1: list[dict],
        team_2: list[dict],
        own_team: str | None = None,
        team_1_rooms: Iterable[Iterable[str]] | None = None,
        team_2_rooms: Iterable[Iterable[str]] | None = None,
        fresh: bool | None = True,
        allowed_maps: Iterable[str] = (),
        now: float | None = None,
    ) -> dict[str, object]:
        """Build a prep-panel payload for a 5v5 5E roster."""
        if not team_1 and not team_2:
            return empty_prep_panel(fresh=fresh)

        ts = float(now if now is not None else time.time())
        self._prune(ts)

        detail_data = self._match_details.get(str(match_id or ""), (0.0, None))[1]
        detail_entries: dict[str, dict[str, object]] = {}
        detail_map = ""
        if isinstance(detail_data, dict):
            main = detail_data.get("main")
            if isinstance(main, dict):
                detail_map = str(main.get("map") or "").strip().casefold()
            for group_key in ("group_1", "group_2"):
                group = detail_data.get(group_key)
                if not isinstance(group, list):
                    continue
                for raw in group:
                    parsed = _parse_match_detail_entry(raw)
                    if parsed.get("uuid"):
                        detail_entries[str(parsed["uuid"])] = parsed

        resolved_map = str(map_name or "").strip()
        if not resolved_map and detail_map:
            allowed = {str(item).casefold() for item in allowed_maps if item}
            if not allowed or detail_map in allowed:
                resolved_map = detail_map
        if not resolved_map:
            roster_uuids = [
                _valid_uuid(p.get("uuid"))
                for p in (list(team_1) + list(team_2))
                if isinstance(p, dict)
            ]
            map_ext_subset = {
                uid: self._map_ext[uid][1]
                for uid in roster_uuids
                if uid and uid in self._map_ext
            }
            resolved_map = _infer_single_map(map_ext_subset, allowed_maps)

        own_side = 1 if own_team == "t1" else (2 if own_team == "t2" else None)
        teams_payload: list[dict[str, object]] = []
        total_players = 0
        total_with_stats = 0

        for side, members, rooms in (
            (1, team_1, team_1_rooms),
            (2, team_2, team_2_rooms),
        ):
            if own_side is None:
                label = "unknown"
            else:
                label = "ours" if side == own_side else "theirs"
            party_marks = _party_marks_from_rooms(rooms)
            built_players: list[dict[str, object]] = []
            for slot_index, base in enumerate(members, start=1):
                if not isinstance(base, dict):
                    continue
                player_payload = self._build_player_payload(
                    base,
                    slot_id=slot_index,
                    team_id=side,
                    map_name=resolved_map,
                    detail_entry=detail_entries.get(_valid_uuid(base.get("uuid"))),
                    party_mark=party_marks.get(_valid_uuid(base.get("uuid"))),
                )
                built_players.append(player_payload)
                total_players += 1
                if player_payload["has_stats"]:
                    total_with_stats += 1
            teams_payload.append({
                "side": side,
                "label": label,
                "aggregates": _team_aggregates(built_players),
                "players": built_players,
            })

        return {
            "available": True,
            "source": SOURCE,
            "fresh": fresh,
            "match_id": match_id or None,
            "map": resolved_map or None,
            "ready_left_time_ms": None,
            "own_side": own_side,
            "teams": teams_payload,
            "unassigned": [],
            "stats_coverage": {
                "with_stats": total_with_stats,
                "total": total_players,
            },
        }

    def _build_player_payload(
        self,
        base: dict,
        *,
        slot_id: int,
        team_id: int,
        map_name: str,
        detail_entry: dict[str, object] | None,
        party_mark: tuple[int, int] | None,
    ) -> dict[str, object]:
        uid = _valid_uuid(base.get("uuid"))
        user_raw = self._user_info.get(uid, (0.0, None))[1] if uid else None
        user_parsed = _parse_user_info_entry(uid, user_raw) if user_raw is not None else {}

        elo_cached = self._elo_info.get(uid) if uid else None
        elo_parsed = (
            _parse_elo_entry(elo_cached[1], elo_cached[2])
            if elo_cached is not None
            else {}
        )

        map_raw = self._map_ext.get(uid, (0.0, None))[1] if uid else None
        map_parsed = _parse_map_ext_entry(map_raw, map_name) if map_raw is not None else {}

        recent_rows = self._recent_matches.get(uid, (0.0, []))[1] if uid else []
        recent_parsed = (
            _parse_recent_matches_summary(recent_rows, map_name)
            if recent_rows
            else {}
        )

        detail = detail_entry or {}

        nickname = (
            str(base.get("username") or "").strip()
            or str(detail.get("username") or "").strip()
            or str(user_parsed.get("username") or "").strip()
            or None
        )
        steam_id = (
            _valid_steam_id(base.get("steamid") or base.get("steam_id"))
            or detail.get("steam_id")
            or user_parsed.get("steam_id")
        )
        domain = (
            str(base.get("domain") or "").strip()
            or str(detail.get("domain") or "").strip()
            or str(user_parsed.get("domain") or "").strip()
            or None
        )
        avatar = user_parsed.get("avatar") or detail.get("avatar")

        raw_score = (
            elo_parsed.get("elo")
            if elo_parsed.get("elo") is not None
            else (
                user_parsed.get("elo")
                if user_parsed.get("elo") is not None
                else detail.get("elo")
            )
        )
        score = int(round(float(raw_score))) if raw_score is not None else None

        recent_rating = (
            user_parsed.get("special_rating")
            or recent_parsed.get("rating")
            or map_parsed.get("rating")
            or user_parsed.get("csgo_rating")
        )
        season_rating = (
            detail.get("rating")
            or map_parsed.get("rating")
            or user_parsed.get("special_rating")
            or user_parsed.get("csgo_rating")
        )
        adpr = (
            detail.get("adr")
            or map_parsed.get("adr")
            or user_parsed.get("special_adr")
            or recent_parsed.get("adr")
        )
        we_avg = (
            detail.get("rws")
            or map_parsed.get("rws")
            or user_parsed.get("special_rws")
            or recent_parsed.get("rws")
        )
        kd = detail.get("kd") if detail.get("kd") is not None else recent_parsed.get("kd")
        headshot_rate = (
            detail.get("headshot_rate")
            if detail.get("headshot_rate") is not None
            else recent_parsed.get("headshot_rate")
        )
        kills_per_round = (
            detail.get("kills_per_round")
            if detail.get("kills_per_round") is not None
            else recent_parsed.get("kills_per_round")
        )
        first_kill_rate = (
            detail.get("first_kill_rate")
            if detail.get("first_kill_rate") is not None
            else recent_parsed.get("first_kill_rate")
        )

        map_total = map_parsed.get("map_total")
        map_win_rate = map_parsed.get("map_win_rate")
        map_sample_low = bool(map_parsed.get("map_sample_low"))
        if map_win_rate is None and recent_parsed.get("map_win_rate") is not None:
            map_total = recent_parsed.get("map_total")
            map_win_rate = recent_parsed.get("map_win_rate")
            map_sample_low = bool(map_total is not None and 0 < int(map_total) < 3)

        recent_results = list(elo_parsed.get("recent_results") or [])
        if not recent_results and recent_parsed.get("recent_results"):
            recent_results = list(recent_parsed["recent_results"])
        recent_ratings = list(elo_parsed.get("recent_ratings") or [])

        recent_win_rate = elo_parsed.get("recent_win_rate")
        if recent_win_rate is None:
            recent_win_rate = recent_parsed.get("recent_win_rate")
        if recent_win_rate is None:
            recent_win_rate = map_parsed.get("recent_per_win")
        if recent_win_rate is None:
            recent_win_rate = map_win_rate

        season_total = (
            elo_parsed.get("season_total")
            if elo_parsed.get("season_total") is not None
            else user_parsed.get("season_total")
        )
        rank_desc = detail.get("rank_desc") or elo_parsed.get("rank_desc")

        has_stats = any(
            value is not None
            for value in (
                score,
                adpr,
                recent_rating,
                season_rating,
                kd,
                we_avg,
                map_win_rate,
                recent_win_rate,
            )
        ) or bool(recent_results)

        party = party_mark[0] if party_mark else None
        party_size = party_mark[1] if party_mark else 1

        return {
            "player_id": uid or str(base.get("uuid") or ""),
            "steam_id": steam_id,
            "domain": domain,
            "nickname": nickname,
            "slot_id": slot_id,
            "team_id": team_id,
            "party": party,
            "party_size": party_size,
            "has_stats": has_stats,
            "avatar": avatar,
            "score": score,
            "adpr": round(float(adpr), 1) if adpr is not None else None,
            "recent_rating": round(float(recent_rating), 2) if recent_rating is not None else None,
            "season_rating": round(float(season_rating), 2) if season_rating is not None else None,
            "kd": round(float(kd), 2) if kd is not None else None,
            "season_win_rate": None,
            "season_total": season_total,
            "map_win_rate": map_win_rate,
            "map_total": map_total,
            "map_sample_low": map_sample_low,
            "recent_win_rate": recent_win_rate,
            "recent_results": recent_results,
            "recent_ratings": recent_ratings,
            "perfect_power": None,
            "rank_desc": rank_desc,
            "description": None,
            "headshot_rate": headshot_rate,
            "kills_per_round": kills_per_round,
            "first_kill_rate": first_kill_rate,
            "we_avg": round(float(we_avg), 2) if we_avg is not None else None,
            "radar": {},
        }
