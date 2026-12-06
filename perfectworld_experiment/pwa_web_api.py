"""Unsigned Perfect World Arena WebAPI stats, board search, and party clustering.

All endpoints in this module (``overview``, ``season-ladder-score-list``,
``season-stats``, ``match-list``, and ``acty/api/v1/search``) work without
``PvpAlive.dll`` native signatures and decrypt ``data.{e,t}`` using the shared
AES-256-ECB helper in ``pwa_protocol``.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import random
import string
import threading
import time
from typing import Iterable, Mapping, Sequence

import requests
from requests.adapters import HTTPAdapter

from .player_stats import PlayerStats, RadarDimension, _normalize_media_url
from .pwa_client import STEAM_ID_RE, normalize_map_name, validate_access_token, validate_steamid
from .pwa_protocol import CLIENT_REFERER, WEB_API_BASE, decode_api_payload


WEB_LOGIN_USER_AGENT = "CSMatchHelper/3 PerfectWebLogin"
BOARD_SEARCH_URL = "https://gwapi.pwesports.cn/acty/api/v1/search"
BOARD_USER_AGENT = "okhttp/4.11.0"
BOARD_APP_VERSION = "4.0.9.215"
DEFAULT_ROSTER_WORKERS = 10
_MAP_SAMPLE_FLOOR = 3
_PARTY_WINDOW_MS = 30 * 86400 * 1000
_PARTY_RECENT_MS = 7 * 86400 * 1000
_BEIJING_TZ = timezone(timedelta(hours=8))
_SEASON_CACHE_TTL_S = 3600.0
_SEASON_CACHE_LOCK = threading.Lock()
_GLOBAL_SEASON_CACHE: tuple[float, str] | None = None
_THREAD_LOCAL = threading.local()


class PerfectWorldWebApiError(RuntimeError):
    pass


class PerfectWorldAuthInvalidError(PerfectWorldWebApiError):
    pass


def _num(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if number == number else None
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text:
            return None
        try:
            number = float(text)
            return number if number == number else None
        except ValueError:
            return None
    return None


def _int(value: object) -> int | None:
    number = _num(value)
    return int(round(number)) if number is not None else None


def _text(value: object) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _ratio(numerator: object, denominator: object) -> float | None:
    top = _num(numerator)
    bottom = _num(denominator)
    if top is None or bottom is None or bottom <= 0:
        return None
    return top / bottom


def _unit_rate(value: object) -> float | None:
    number = _num(value)
    if number is None:
        return None
    if number > 1.0 and number <= 100.0:
        return number / 100.0
    if 0.0 <= number <= 1.0:
        return number
    return None


def _num_list(value: object, *, limit: int = 10) -> list[float]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[float] = []
    for item in value:
        number = _num(item)
        if number is not None:
            out.append(number)
        if len(out) >= limit:
            break
    return out


def _avg(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def _decode_envelope(envelope: object) -> object:
    if not isinstance(envelope, Mapping):
        raise PerfectWorldWebApiError("完美 WebAPI 响应格式异常")
    code = envelope.get("code")
    if code is None:
        code = envelope.get("statusCode")
    if code is not None and _int(code) not in (None, 0):
        message = _text(envelope.get("message") or envelope.get("errorMessage")) or ""
        numeric_code = _int(code)
        if numeric_code in {401, 403, 1001, 1002, 1003, 1008} or "token" in message.casefold():
            raise PerfectWorldAuthInvalidError(
                f"完美登录态已失效（code={numeric_code}）"
            )
        raise PerfectWorldWebApiError(f"完美 WebAPI 返回错误（code={numeric_code}）")

    decoded = decode_api_payload(envelope)
    if isinstance(decoded, Mapping):
        inner_status = decoded.get("statusCode")
        if inner_status is not None and _int(inner_status) not in (None, 0):
            raise PerfectWorldWebApiError(
                f"完美 WebAPI 数据状态错误（statusCode={_int(inner_status)}）"
            )
        if "data" in decoded and isinstance(decoded["data"], (Mapping, list)):
            # Some endpoints double-wrap {statusCode, data} inside decrypted JSON.
            inner_keys = set(decoded.keys())
            if inner_keys <= {"statusCode", "errorMessage", "code", "message", "data"}:
                return decoded["data"]
    return decoded


def extract_current_season(payload: object) -> str | None:
    """Locate the current season identifier from overview or season-list data."""
    season_keys = ("current_season", "currentSeason", "seasonId", "season_id", "season")
    if isinstance(payload, Mapping):
        containers: list[Mapping[str, object]] = [payload]
        for nested_key in ("ladder", "matchmaking", "data"):
            nested = payload.get(nested_key)
            if isinstance(nested, Mapping):
                containers.append(nested)
                nested_ladder = nested.get("ladder")
                if isinstance(nested_ladder, Mapping):
                    containers.append(nested_ladder)
        for container in containers:
            for key in season_keys:
                value = _text(container.get(key))
                if value and value != "0":
                    return value
        for list_key in ("list", "seasons", "seasonList", "data"):
            rows = payload.get(list_key)
            if isinstance(rows, list):
                found = extract_current_season(rows)
                if found:
                    return found
    elif isinstance(payload, list):
        for item in payload:
            if isinstance(item, Mapping):
                for key in season_keys:
                    value = _text(item.get(key))
                    if value and value != "0":
                        return value
            elif isinstance(item, str) and item.strip():
                return item.strip()
    return None


def _parse_radar_new(raw: object) -> tuple[dict[str, RadarDimension], str | None]:
    if not isinstance(raw, Mapping):
        return {}, None
    description = _text(raw.get("description"))
    dimensions: dict[str, RadarDimension] = {}
    for key, value in raw.items():
        if key == "description" or not isinstance(value, Mapping):
            continue
        score = _int(value.get("score"))
        level = _text(value.get("level"))
        detail = value.get("detail")
        raw_metrics: dict[str, float] = {}
        if isinstance(detail, Mapping):
            for m_key, m_val in detail.items():
                num = _num(m_val)
                if num is not None:
                    raw_metrics[str(m_key)] = num
        if score is not None or raw_metrics:
            dimensions[str(key)] = RadarDimension(
                key=str(key),
                score=score,
                level=level,
                raw=raw_metrics,
            )
    return dimensions, description


def _find_map_record(
    map_rows: object,
    wanted_map: str | None,
) -> tuple[float | None, int | None, bool]:
    normalized_target = normalize_map_name(wanted_map) if wanted_map else None
    if not normalized_target or not isinstance(map_rows, list):
        return None, None, False
    for row in map_rows:
        if not isinstance(row, Mapping):
            continue
        map_info = row.get("map_info") if isinstance(row.get("map_info"), Mapping) else {}
        candidates = (
            row.get("map"),
            row.get("mapName"),
            map_info.get("name_en"),
            map_info.get("name_cn"),
        )
        matched = any(normalize_map_name(c) == normalized_target for c in candidates if c)
        if not matched:
            continue
        total = _int(row.get("totalMatch") if row.get("totalMatch") is not None else row.get("total_num"))
        wins = _int(row.get("winCount") if row.get("winCount") is not None else row.get("win_num"))
        if total is None or total <= 0:
            return None, total, bool(total is not None and total < _MAP_SAMPLE_FLOOR)
        win_rate = (wins / total) if wins is not None else None
        return win_rate, total, total < _MAP_SAMPLE_FLOOR
    return None, None, False


def _extract_recent_outcomes(overview: Mapping[str, object]) -> tuple[tuple[str, ...], float | None]:
    raw_results = None
    recent_10 = overview.get("recent_10_stats")
    if isinstance(recent_10, Mapping) and isinstance(recent_10.get("win_stats"), list):
        raw_results = recent_10["win_stats"]
    elif isinstance(overview.get("win_stats"), list):
        raw_results = overview["win_stats"]
    elif isinstance(overview.get("recentMatches"), list):
        raw_results = overview["recentMatches"]
    elif isinstance(overview.get("recent_ladder_matches"), list):
        raw_results = overview["recent_ladder_matches"]

    outcomes: list[str] = []
    if isinstance(raw_results, list):
        for item in raw_results[:10]:
            if isinstance(item, str):
                lower = item.strip().casefold()
                if lower in {"win", "w", "1"}:
                    outcomes.append("win")
                elif lower in {"lose", "loss", "l", "0"}:
                    outcomes.append("lose")
                elif lower in {"draw", "tie", "2"}:
                    outcomes.append("draw")
            elif isinstance(item, Mapping):
                outcome = _classify_match_outcome(item)
                if outcome == "win":
                    outcomes.append("win")
                elif outcome == "loss":
                    outcomes.append("lose")
                elif outcome == "draw":
                    outcomes.append("draw")

    decided = [item for item in outcomes if item in {"win", "lose"}]
    win_rate = (sum(1 for item in decided if item == "win") / len(decided)) if decided else None
    if win_rate is None:
        win_rate = _ratio(overview.get("latest_10_win_num"), overview.get("latest_10_total_num"))
    return tuple(outcomes), win_rate


def normalize_web_player_stats(
    steam_id: str,
    overview: Mapping[str, object] | None,
    season_stats: Mapping[str, object] | None = None,
    *,
    map_name: str | None = None,
) -> PlayerStats:
    """Merge ``overview`` and ``season-stats`` payloads into ``PlayerStats``."""
    ov = overview if isinstance(overview, Mapping) else {}
    ss = season_stats if isinstance(season_stats, Mapping) else {}
    user = ov.get("user") if isinstance(ov.get("user"), Mapping) else {}
    mm = ov.get("matchmaking") if isinstance(ov.get("matchmaking"), Mapping) else {}
    ladder = (
        ss.get("ladder")
        if isinstance(ss.get("ladder"), Mapping)
        else (ov.get("ladder") if isinstance(ov.get("ladder"), Mapping) else {})
    )
    radar_src = (
        ss.get("radar_new")
        if isinstance(ss.get("radar_new"), Mapping)
        else (
            ov.get("radar_new")
            if isinstance(ov.get("radar_new"), Mapping)
            else ov.get("radar_chart")
        )
    )
    radar, description = _parse_radar_new(radar_src)

    nickname = (
        _text(ov.get("name"))
        or _text(ov.get("nickname"))
        or _text(user.get("name"))
        or _text(user.get("nickname"))
        or _text(user.get("nickName"))
        or _text(user.get("defaultNickname"))
    )
    avatar = _normalize_media_url(
        ov.get("avatar")
        or user.get("avatar")
        or user.get("avatarUrl")
        or user.get("avatar_url")
        or user.get("defaultAvatar")
    )
    score = _int(
        ov.get("pvpScore")
        if ov.get("pvpScore") is not None
        else (mm.get("score") if mm.get("score") is not None else ladder.get("score"))
    )

    recent_pw = _num_list(ov.get("historyPwRatings"), limit=10)
    if not recent_pw:
        recent_pw = _num_list(ov.get("historyRatings"), limit=10)
    recent_rating = _avg(recent_pw)
    if recent_rating is None:
        recent_10 = ov.get("recent_10_stats")
        if isinstance(recent_10, Mapping):
            recent_rating = _num(recent_10.get("pw_rating_avg"))

    season_rating = _num(
        ov.get("pwRating")
        if ov.get("pwRating") is not None
        else (
            ladder.get("pw_rating_avg")
            if ladder.get("pw_rating_avg") is not None
            else (
                ov.get("rating")
                if ov.get("rating") is not None
                else ladder.get("rating_avg")
            )
        )
    )
    kills = _num(ov.get("kills") if ov.get("kills") is not None else ladder.get("kill_num"))
    deaths = _num(ov.get("deaths") if ov.get("deaths") is not None else ladder.get("death_num"))
    kd = _num(ov.get("kd") if ov.get("kd") is not None else ladder.get("kd"))
    if kd is None and kills is not None and deaths is not None and deaths > 0:
        kd = kills / deaths

    adpr = _num(ov.get("adr") if ov.get("adr") is not None else ladder.get("adpr"))
    season_total = _int(ov.get("cnt") if ov.get("cnt") is not None else ladder.get("match_count"))
    season_win_rate = _unit_rate(
        ov.get("winRate") if ov.get("winRate") is not None else ladder.get("win_rate")
    )
    if season_win_rate is None:
        season_win_rate = _ratio(ladder.get("win_num"), season_total)

    map_rows = ss.get("map") if isinstance(ss.get("map"), list) else ov.get("hotMaps")
    map_win_rate, map_total, map_sample_low = _find_map_record(map_rows, map_name)

    recent_results, recent_win_rate = _extract_recent_outcomes(ov)

    hs_rate = _unit_rate(
        ov.get("headShotRatio")
        if ov.get("headShotRatio") is not None
        else ladder.get("hs_kill_rate")
    )
    if hs_rate is None and "marksmanship" in radar:
        hs_rate = _unit_rate(radar["marksmanship"].raw.get("headshot_rate_raw"))

    rounds = _num(ladder.get("round_count"))
    kpr = _ratio(kills, rounds)
    if kpr is None and "fire_power" in radar:
        kpr = radar["fire_power"].raw.get("kills_per_round_raw")

    first_kill_rate = _unit_rate(ov.get("firstKillSuccessRate"))
    if first_kill_rate is None:
        first_kill_rate = _ratio(
            ladder.get("first_kill_win_round"),
            ladder.get("first_kill_num"),
        )
    if first_kill_rate is None and "first" in radar:
        first_kill_rate = _unit_rate(radar["first"].raw.get("first_success_rate_raw"))

    recent_we = _avg(_num_list(ov.get("weList"), limit=10))
    we_avg = recent_we
    if we_avg is None and "fire_power" in radar:
        we_avg = radar["fire_power"].raw.get("we_raw")
    if we_avg is None:
        we_avg = _num(ov.get("avgWe") if ov.get("avgWe") is not None else ladder.get("rws_avg"))

    return PlayerStats(
        steam_id=steam_id,
        nickname=nickname,
        avatar=avatar,
        score=score,
        adpr=adpr,
        recent_rating=recent_rating,
        season_rating=season_rating,
        season_win_rate=season_win_rate,
        season_total=season_total,
        map_win_rate=map_win_rate,
        map_total=map_total,
        map_sample_low=map_sample_low,
        recent_win_rate=recent_win_rate,
        recent_results=recent_results,
        recent_ratings=tuple(recent_pw),
        description=description,
        radar=radar,
        headshot_rate=hs_rate,
        kills_per_round=kpr,
        first_kill_rate=first_kill_rate,
        we_avg=we_avg,
        kd=kd,
    )


def _classify_match_outcome(row: Mapping[str, object]) -> str | None:
    match_result = row.get("match_result")
    if isinstance(match_result, str):
        low = match_result.strip().casefold()
        if low in {"win", "loss", "draw"}:
            return low
        if low == "lose":
            return "loss"
    win_camp_raw = row.get("win_camp")
    if win_camp_raw is None and isinstance(match_result, Mapping):
        win_camp_raw = match_result.get("win_camp")
    win_camp = _int(win_camp_raw)
    if win_camp == 0:
        return "draw"
    is_win = row.get("is_win")
    if isinstance(is_win, bool):
        return "win" if is_win else "loss"
    is_win_int = _int(is_win)
    if is_win_int == 1:
        return "win"
    if is_win_int == 0:
        return "loss"
    if is_win_int == 2:
        return "draw"
    return None


def _extract_row_played_at_ms(row: Mapping[str, object]) -> int | None:
    candidates: list[object] = [row.get("create_time")]
    match_result = row.get("match_result")
    if isinstance(match_result, Mapping):
        candidates.append(match_result.get("date"))
        candidates.append(match_result.get("create_time"))
    candidates.extend((row.get("date"), row.get("playedAt")))
    for candidate in candidates:
        parsed = _parse_played_at_ms(candidate)
        if parsed is not None:
            return parsed
    return None


def _parse_played_at_ms(value: object) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)
        if num > 1e12:
            return int(num)
        if num > 1e9:
            return int(num * 1000)
        return None
    if isinstance(value, str) and value.strip():
        text = value.strip()
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
            try:
                dt = datetime.strptime(text, fmt).replace(tzinfo=_BEIJING_TZ)
                return int(dt.timestamp() * 1000)
            except ValueError:
                continue
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_BEIJING_TZ)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    return None


def _random_device_id(length: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits
    return "vGPSv" + "".join(random.choice(alphabet) for _ in range(length))


def search_board_user(
    target_steamid: str,
    *,
    session: requests.Session | None = None,
    timeout: tuple[float, float] = (5.0, 10.0),
) -> dict[str, str | None] | None:
    """Resolve nickname/avatar/wanmeiId via public Android search gateway."""
    safe_id = validate_steamid(target_steamid)
    client = session or requests.Session()
    headers = {
        "User-Agent": BOARD_USER_AGENT,
        "Content-Type": "application/json;charset=UTF-8",
        "Connection": "Keep-Alive",
        "appversion": BOARD_APP_VERSION,
        "gametype": "2",
        "gametypestr": "2",
        "platform": "android",
        "apptheme": "0",
        "device": _random_device_id(),
    }
    body = {
        "text": safe_id,
        "searchType": "ALL",
        "circleId": "0",
        "page": 1,
        "pageSize": 20,
        "gameTypeStr": "2",
        "platform": "android",
        "sortType": 1,
    }
    try:
        response = client.post(
            BOARD_SEARCH_URL,
            headers=headers,
            json=body,
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        return None

    if not isinstance(payload, Mapping) or _int(payload.get("code")) != 0:
        return None
    results = payload.get("result")
    if not isinstance(results, list):
        return None
    matches: list[dict[str, str | None]] = []
    for section in results:
        if not isinstance(section, Mapping) or section.get("itemType") != "USER":
            continue
        rows = section.get("data")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, Mapping) or row.get("steamId64Str") != safe_id:
                continue
            raw_wm = row.get("wanmeiId")
            wanmei_id = None
            if isinstance(raw_wm, int) and not isinstance(raw_wm, bool) and raw_wm > 0:
                wanmei_id = str(raw_wm)
            elif isinstance(raw_wm, str) and raw_wm.isdigit() and raw_wm != "0":
                wanmei_id = raw_wm
            if wanmei_id:
                matches.append(
                    {
                        "steam_id": safe_id,
                        "wanmei_id": wanmei_id,
                        "nickname": _text(row.get("name")),
                        "avatar": _normalize_media_url(row.get("avatar")),
                    }
                )
    if not matches:
        return None
    if len({item["wanmei_id"] for item in matches}) != 1:
        return None
    return matches[0]


class PerfectWorldWebApiClient:
    """Unsigned ``pwaweblogin.wmpvp.com`` client for pre-match stats and history."""

    def __init__(
        self,
        own_steamid: str,
        access_token: str,
        *,
        session: requests.Session | None = None,
    ) -> None:
        self.own_steamid = validate_steamid(own_steamid)
        self._access_token = validate_access_token(access_token)
        self._session = session
        self._season_cache: str | None = None
        self._cache_lock = threading.Lock()
        self._map_rows_by_sid: dict[str, list[object]] = {}
        self._page1_rows_by_sid: dict[str, list[dict[str, object]]] = {}
        # Raw ``/user-info/match-list`` pages keyed by
        # ``(target_steamid, page, page_size)``.  The signed demo client can
        # share this exact mapping so pre-game prefetching removes the page
        # fetch from the post-map discovery path.
        self._match_list_cache: dict[
            tuple[str, int, int], tuple[dict[str, object], ...]
        ] = {}
        self._match_list_cache_lock = threading.Lock()

    def _client(self) -> requests.Session:
        if self._session is not None:
            return self._session
        sess = getattr(_THREAD_LOCAL, "pwa_web_session", None)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            _THREAD_LOCAL.pwa_web_session = sess
        return sess

    def _get_cached_season(self) -> str | None:
        if self._season_cache:
            return self._season_cache
        if self._session is not None:
            return None
        with _SEASON_CACHE_LOCK:
            if _GLOBAL_SEASON_CACHE is not None and _GLOBAL_SEASON_CACHE[0] > time.monotonic():
                return _GLOBAL_SEASON_CACHE[1]
        return None

    def _remember_season(self, season: str | None) -> None:
        global _GLOBAL_SEASON_CACHE
        if not season:
            return
        self._season_cache = season
        if self._session is None:
            with _SEASON_CACHE_LOCK:
                _GLOBAL_SEASON_CACHE = (time.monotonic() + _SEASON_CACHE_TTL_S, season)

    def apply_map_stats(
        self,
        stats_by_sid: Mapping[str, PlayerStats],
        map_name: str | None,
    ) -> dict[str, PlayerStats]:
        """Fill per-map win rates instantaneously from cached season-stats."""
        if not map_name:
            return dict(stats_by_sid)
        with self._cache_lock:
            cached_maps = dict(self._map_rows_by_sid)
        updated: dict[str, PlayerStats] = {}
        for sid, stat in stats_by_sid.items():
            rows = cached_maps.get(sid)
            if rows is None:
                updated[sid] = stat
                continue
            win_rate, total, sample_low = _find_map_record(rows, map_name)
            updated[sid] = replace(
                stat,
                map_win_rate=win_rate,
                map_total=total,
                map_sample_low=sample_low,
            )
        return updated

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": WEB_LOGIN_USER_AGENT,
            "Referer": CLIENT_REFERER,
            "PwaSteamId": self.own_steamid,
        }

    def fetch_overview(
        self,
        target_steamid: str,
        *,
        timeout: tuple[float, float] = (8.0, 15.0),
    ) -> dict[str, object]:
        target = validate_steamid(target_steamid)
        try:
            response = self._client().get(
                WEB_API_BASE + "/user-info/overview",
                params={
                    "access_token": self._access_token,
                    "recent_ladder_match": "1",
                    "uid": target,
                },
                headers=self._headers(),
                timeout=timeout,
            )
            response.raise_for_status()
            envelope = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise PerfectWorldWebApiError("获取完美玩家概览失败") from exc
        decoded = _decode_envelope(envelope)
        if not isinstance(decoded, Mapping):
            raise PerfectWorldWebApiError("完美玩家概览响应缺少对象数据")
        return dict(decoded)

    def fetch_season_list(
        self,
        target_steamid: str,
        *,
        timeout: tuple[float, float] = (8.0, 15.0),
    ) -> object:
        target = validate_steamid(target_steamid)
        try:
            response = self._client().get(
                WEB_API_BASE + "/user-info/season-ladder-score-list",
                params={
                    "access_token": self._access_token,
                    "ignore_season": "",
                    "uid": target,
                },
                headers=self._headers(),
                timeout=timeout,
            )
            response.raise_for_status()
            envelope = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise PerfectWorldWebApiError("获取完美赛季列表失败") from exc
        return _decode_envelope(envelope)

    def fetch_season_stats(
        self,
        target_steamid: str,
        season: str,
        *,
        timeout: tuple[float, float] = (8.0, 15.0),
    ) -> dict[str, object]:
        target = validate_steamid(target_steamid)
        season_value = str(season).strip()
        if not season_value:
            raise ValueError("赛季标识不能为空")
        headers = self._headers()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            response = self._client().post(
                WEB_API_BASE + "/user-info/season-stats",
                headers=headers,
                data={
                    "access_token": self._access_token,
                    "current_season": season_value,
                    "need_max_score": "1",
                    "season": season_value,
                    "stats_list": "ladder,map,weapon,individual_peak",
                    "uid": target,
                },
                timeout=timeout,
            )
            response.raise_for_status()
            envelope = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise PerfectWorldWebApiError("获取完美赛季战绩失败") from exc
        decoded = _decode_envelope(envelope)
        if not isinstance(decoded, Mapping):
            raise PerfectWorldWebApiError("完美赛季战绩响应缺少对象数据")
        return dict(decoded)

    def fetch_match_list(
        self,
        target_steamid: str,
        *,
        page: int = 1,
        page_size: int = 15,
        game_types: str = "12",
        start_time: str | None = None,
        end_time: str | None = None,
        timeout: tuple[float, float] = (8.0, 15.0),
    ) -> list[dict[str, object]]:
        target = validate_steamid(target_steamid)
        page_value = max(1, int(page))
        size_value = max(1, min(50, int(page_size)))
        # Only the default unfiltered ladder list is cached: filtered queries
        # (party evidence / time windows) must not poison demo discovery.
        cacheable = not start_time and not end_time and str(game_types) == "12"
        cache_key = (target, page_value, size_value)
        if cacheable:
            with self._match_list_cache_lock:
                cached = self._match_list_cache.get(cache_key)
            if cached is not None:
                return [dict(item) for item in cached]
        params: dict[str, str] = {
            "access_token": self._access_token,
            "uid": target,
            "page": str(page_value),
            "page_size": str(size_value),
            "game_types": str(game_types),
        }
        if start_time:
            params["start_time"] = start_time
        if end_time:
            params["end_time"] = end_time
        try:
            response = self._client().get(
                WEB_API_BASE + "/user-info/match-list",
                params=params,
                headers=self._headers(),
                timeout=timeout,
            )
            response.raise_for_status()
            envelope = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise PerfectWorldWebApiError("获取完美历史对局列表失败") from exc
        decoded = _decode_envelope(envelope)
        rows: list[dict[str, object]] = []
        if isinstance(decoded, Mapping) and isinstance(decoded.get("list"), list):
            rows = [dict(item) for item in decoded["list"] if isinstance(item, Mapping)]
            if cacheable:
                with self._match_list_cache_lock:
                    self._match_list_cache[cache_key] = tuple(rows)
        return rows

    def match_list_cache_bundle(
        self,
    ) -> tuple[
        dict[tuple[str, int, int], tuple[dict[str, object], ...]],
        threading.Lock,
    ]:
        """Expose the raw match-list page cache to the signed demo client."""
        return self._match_list_cache, self._match_list_cache_lock

    def prefetch_match_list(
        self,
        steam_ids: Sequence[str],
        *,
        pages: int = 3,
        page_size: int = 15,
        max_workers: int = 5,
        skip_first_page: bool = True,
    ) -> int:
        """Warm the match-list page cache before the map is known.

        Page 1 is already fetched by :meth:`fetch_player_stats`, which runs
        concurrently with this prefetch, so only pages 2..``pages`` are
        requested by default.  Errors are swallowed: prefetching is purely an
        acceleration hint and must never fail match detection.
        """
        ordered: list[str] = []
        seen: set[str] = set()
        for value in steam_ids:
            try:
                sid = validate_steamid(str(value))
            except ValueError:
                continue
            if sid not in seen:
                seen.add(sid)
                ordered.append(sid)
        first_page = 2 if skip_first_page else 1
        last_page = min(5, max(1, int(pages)))
        if not ordered or last_page < first_page:
            return 0

        def prefetch_one(sid: str) -> int:
            fetched = 0
            for page in range(first_page, last_page + 1):
                try:
                    rows = self.fetch_match_list(
                        sid, page=page, page_size=page_size
                    )
                except Exception:
                    break
                fetched += 1
                if len(rows) < page_size:
                    break
            return fetched

        with ThreadPoolExecutor(
            max_workers=max(1, min(int(max_workers), len(ordered))),
            thread_name_prefix="pwa-match-list-prefetch",
        ) as pool:
            return sum(pool.map(prefetch_one, ordered))

    def fetch_player_stats(
        self,
        target_steamid: str,
        *,
        map_name: str | None = None,
        fallback_board: bool = True,
        season: str | None = None,
    ) -> PlayerStats:
        target = validate_steamid(target_steamid)
        resolved_season = season or self._get_cached_season()
        overview: dict[str, object]
        season_stats: dict[str, object] | None = None
        recent_rows: list[dict[str, object]] | None = None

        if resolved_season and self._session is None:
            # Fire overview, season-stats, and recent match-list concurrently
            # to cut per-player latency by ~3x on live connections.
            with ThreadPoolExecutor(max_workers=3, thread_name_prefix="pwa-player") as pool:
                ov_fut = pool.submit(self.fetch_overview, target)
                ss_fut = pool.submit(self.fetch_season_stats, target, resolved_season)
                ml_fut = pool.submit(self.fetch_match_list, target, page=1, page_size=15)
                overview = ov_fut.result()
                try:
                    season_stats = ss_fut.result()
                except PerfectWorldWebApiError:
                    season_stats = None
                try:
                    recent_rows = ml_fut.result()
                except Exception:
                    recent_rows = []
            ov_season = extract_current_season(overview)
            if ov_season and ov_season != resolved_season:
                self._remember_season(ov_season)
        else:
            overview = self.fetch_overview(target)
            resolved_season = extract_current_season(overview) or resolved_season
            if not resolved_season:
                try:
                    season_list = self.fetch_season_list(target)
                    resolved_season = extract_current_season(season_list)
                except PerfectWorldWebApiError:
                    resolved_season = None
            self._remember_season(resolved_season)
            if resolved_season:
                try:
                    season_stats = self.fetch_season_stats(target, resolved_season)
                except PerfectWorldWebApiError:
                    season_stats = None

        if isinstance(season_stats, Mapping) and isinstance(season_stats.get("map"), list):
            with self._cache_lock:
                self._map_rows_by_sid[target] = list(season_stats["map"])

        stats = normalize_web_player_stats(
            target, overview, season_stats, map_name=map_name
        )
        # Current 2026-11 overview payloads omit historyPwRatings/win_stats;
        # derive genuine recent 10-match Rating & win rate from unsigned match-list.
        if (
            stats.recent_rating is None
            or stats.recent_win_rate is None
            or not stats.recent_results
        ):
            if recent_rows is None:
                try:
                    recent_rows = self.fetch_match_list(target, page=1, page_size=15)
                except Exception:
                    recent_rows = []
            if recent_rows:
                with self._cache_lock:
                    self._page1_rows_by_sid[target] = list(recent_rows)
                top10 = recent_rows[:10]
                ratings = [
                    val
                    for row in top10
                    if (val := _num(row.get("pw_rating"))) is not None
                ]
                outcomes_newest_first: list[str] = []
                for row in top10:
                    outcome = _classify_match_outcome(row)
                    if outcome == "win":
                        outcomes_newest_first.append("win")
                    elif outcome == "loss":
                        outcomes_newest_first.append("lose")
                    elif outcome == "draw":
                        outcomes_newest_first.append("draw")
                outcomes_chrono = tuple(reversed(outcomes_newest_first))
                decided = [item for item in outcomes_chrono if item in {"win", "lose"}]
                recent_wr = (
                    sum(1 for item in decided if item == "win") / len(decided)
                    if decided
                    else None
                )
                stats = replace(
                    stats,
                    recent_rating=(
                        stats.recent_rating
                        if stats.recent_rating is not None
                        else _avg(ratings)
                    ),
                    recent_ratings=(
                        stats.recent_ratings
                        if stats.recent_ratings
                        else tuple(ratings)
                    ),
                    recent_win_rate=(
                        stats.recent_win_rate
                        if stats.recent_win_rate is not None
                        else recent_wr
                    ),
                    recent_results=(
                        stats.recent_results
                        if stats.recent_results
                        else outcomes_chrono
                    ),
                )
        elif recent_rows:
            with self._cache_lock:
                self._page1_rows_by_sid[target] = list(recent_rows)

        if fallback_board and not stats.nickname:
            board = search_board_user(target, session=self._session)
            if board and (board.get("nickname") or board.get("avatar")):
                stats = replace(
                    stats,
                    nickname=stats.nickname or board.get("nickname"),
                    avatar=stats.avatar or board.get("avatar"),
                )
        return stats

    def fetch_roster_stats(
        self,
        steam_ids: Sequence[str],
        *,
        map_name: str | None = None,
        max_workers: int = DEFAULT_ROSTER_WORKERS,
    ) -> dict[str, PlayerStats]:
        ordered: list[str] = []
        seen: set[str] = set()
        for value in steam_ids:
            try:
                sid = validate_steamid(str(value))
            except ValueError:
                continue
            if sid not in seen:
                seen.add(sid)
                ordered.append(sid)
        if not ordered:
            return {}

        # Resolve the current season once up front on live calls so all 10
        # players can fetch overview + season-stats + match-list in parallel.
        shared_season = self._get_cached_season()
        if not shared_season and self._session is None:
            try:
                season_list = self.fetch_season_list(ordered[0])
                shared_season = extract_current_season(season_list)
                self._remember_season(shared_season)
            except PerfectWorldWebApiError:
                shared_season = None

        workers = max(1, min(int(max_workers), len(ordered)))
        results: dict[str, PlayerStats] = {}
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="pwa-web-stats"
        ) as pool:
            futures = {
                pool.submit(
                    self.fetch_player_stats,
                    sid,
                    map_name=map_name,
                    season=shared_season,
                ): sid
                for sid in ordered
            }
            for future in as_completed(futures):
                sid = futures[future]
                try:
                    results[sid] = future.result()
                except Exception:
                    # Board search is public and still supplies nickname/avatar.
                    board = search_board_user(sid, session=self._session)
                    if board and board.get("nickname"):
                        results[sid] = PlayerStats(
                            steam_id=sid,
                            nickname=board["nickname"],
                            avatar=board.get("avatar"),
                        )
        return results

    def fetch_recent_match_evidence(
        self,
        steam_ids: Sequence[str],
        *,
        cutoff_ms: int | None = None,
        max_pages: int = 3,
        max_workers: int = DEFAULT_ROSTER_WORKERS,
    ) -> dict[str, list[dict[str, object]]]:
        """Fetch recent 30-day ladder match outcomes per player for party inference."""
        cutoff = int(cutoff_ms if cutoff_ms is not None else time.time() * 1000)
        end_dt = datetime.fromtimestamp(cutoff / 1000.0, tz=_BEIJING_TZ)
        start_dt = end_dt - timedelta(days=30)
        start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
        end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")

        def fetch_one(sid: str) -> list[dict[str, object]]:
            records: list[dict[str, object]] = []
            for page in range(1, max(1, max_pages) + 1):
                rows: list[dict[str, object]] | None = None
                if page == 1:
                    with self._cache_lock:
                        cached_p1 = self._page1_rows_by_sid.get(sid)
                    if cached_p1 is not None:
                        rows = cached_p1
                if rows is None:
                    rows = self.fetch_match_list(
                        sid,
                        page=page,
                        page_size=15,
                        game_types="12",
                        start_time=start_str,
                        end_time=end_str,
                    )
                if not rows:
                    break
                for row in rows:
                    match_id = _text(row.get("match") or row.get("match_id"))
                    played_at = _extract_row_played_at_ms(row)
                    outcome = _classify_match_outcome(row)
                    if match_id and match_id.isdigit() and played_at is not None and outcome:
                        records.append(
                            {
                                "match_id": match_id,
                                "played_at": played_at,
                                "outcome": outcome,
                            }
                        )
                if len(rows) < 15:
                    break
            return records

        valid_ids = [sid for sid in steam_ids if STEAM_ID_RE.fullmatch(str(sid))]
        if not valid_ids:
            return {}
        out: dict[str, list[dict[str, object]]] = {}
        with ThreadPoolExecutor(
            max_workers=max(1, min(max_workers, len(valid_ids))),
            thread_name_prefix="pwa-party-list",
        ) as pool:
            futures = {pool.submit(fetch_one, sid): sid for sid in valid_ids}
            for future in as_completed(futures):
                sid = futures[future]
                try:
                    out[sid] = future.result()
                except Exception:
                    out[sid] = []
        return out


def _clean_player_history(
    rows: Sequence[Mapping[str, object]],
    cutoff_ms: int,
    current_match_id: str | None,
) -> list[dict[str, object]]:
    by_id: dict[str, dict[str, object] | None] = {}
    window_start = cutoff_ms - _PARTY_WINDOW_MS
    for row in rows:
        match_id = str(row.get("match_id") or "").strip()
        played_at = row.get("played_at")
        outcome = str(row.get("outcome") or "").strip().casefold()
        if (
            not match_id.isdigit()
            or match_id == (current_match_id or "")
            or not isinstance(played_at, (int, float))
            or played_at >= cutoff_ms
            or played_at < window_start
            or outcome not in {"win", "loss", "draw"}
        ):
            continue
        existing = by_id.get(match_id)
        if existing is None and match_id in by_id:
            continue
        if existing is not None:
            if existing["outcome"] != outcome or existing["played_at"] != int(played_at):
                by_id[match_id] = None
        else:
            by_id[match_id] = {
                "match_id": match_id,
                "played_at": int(played_at),
                "outcome": outcome,
            }
    cleaned = [item for item in by_id.values() if item is not None]
    cleaned.sort(key=lambda item: (-int(item["played_at"]), str(item["match_id"])))
    return cleaned


def infer_party_groups(
    steam_ids: Sequence[str],
    history_by_steamid: Mapping[str, Sequence[Mapping[str, object]]],
    *,
    cutoff_ms: int,
    current_match_id: str | None = None,
    lobby_members: Iterable[str] = (),
    team_by_steamid: Mapping[str, int | None] | None = None,
) -> list[tuple[str, ...]]:
    """Infer disjoint 2-5 player premade cliques using lobby + 30d co-play."""
    ordered = list(dict.fromkeys(str(sid) for sid in steam_ids if STEAM_ID_RE.fullmatch(str(sid))))
    if len(ordered) < 2:
        return []
    lobby_set = {str(sid) for sid in lobby_members if str(sid) in set(ordered)}
    teams = team_by_steamid or {}
    cleaned = {
        sid: _clean_player_history(history_by_steamid.get(sid, ()), cutoff_ms, current_match_id)
        for sid in ordered
    }

    # Build pair relations: (a, b) -> {"status": "confirmed"|"suspected", "match_ids": set[str]}
    relations: dict[tuple[str, str], dict[str, object]] = {}
    for i in range(len(ordered)):
        for j in range(i + 1, len(ordered)):
            a, b = ordered[i], ordered[j]
            side_a, side_b = teams.get(a), teams.get(b)
            if side_a is not None and side_b is not None and side_a != side_b:
                continue
            key = (a, b) if a < b else (b, a)
            if a in lobby_set and b in lobby_set:
                relations[key] = {"status": "confirmed", "match_ids": set()}
                continue
            hist_a = cleaned[a]
            hist_b = cleaned[b]
            if len(hist_a) < 5 or len(hist_b) < 5:
                continue
            by_b = {row["match_id"]: row["outcome"] for row in hist_b}
            shared = [
                row
                for row in hist_a
                if row["outcome"] != "draw" and by_b.get(row["match_id"]) == row["outcome"]
            ]
            if len(shared) < 3:
                continue
            if cutoff_ms - int(shared[0]["played_at"]) > _PARTY_RECENT_MS:
                continue
            relations[key] = {
                "status": "suspected",
                "match_ids": {str(row["match_id"]) for row in shared},
            }

    # Enumerate 2..5 player cliques (2^10 = 1024 masks max, instant).
    sorted_ids = sorted(ordered)
    if len(sorted_ids) > 10:
        sorted_ids = sorted_ids[:10]
    confirmed_cliques: list[tuple[str, ...]] = []
    suspected_cliques: list[tuple[str, ...]] = []
    n = len(sorted_ids)
    for mask in range(1, 1 << n):
        members = tuple(sorted_ids[idx] for idx in range(n) if mask & (1 << idx))
        if not 2 <= len(members) <= 5:
            continue
        edges = []
        complete = True
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                rel = relations.get((members[i], members[j]))
                if rel is None:
                    complete = False
                    break
                edges.append(rel)
            if not complete:
                break
        if not complete:
            continue
        if all(edge["status"] == "confirmed" for edge in edges):
            confirmed_cliques.append(members)
        else:
            common = set.intersection(*(edge["match_ids"] for edge in edges)) if edges else set()
            if len(common) >= 3:
                suspected_cliques.append(members)

    def maximal_disjoint(candidates: list[tuple[str, ...]]) -> list[tuple[str, ...]]:
        maximal = [
            group
            for group in candidates
            if not any(
                len(other) > len(group) and set(group).issubset(other)
                for other in candidates
            )
        ]
        return [
            group
            for group in maximal
            if not any(
                other != group and bool(set(group) & set(other))
                for other in maximal
            )
        ]

    picked_confirmed = maximal_disjoint(confirmed_cliques)
    used = {sid for group in picked_confirmed for sid in group}
    remaining_suspected = [
        group for group in suspected_cliques if not (set(group) & used)
    ]
    picked_suspected = maximal_disjoint(remaining_suspected)
    return picked_confirmed + picked_suspected
