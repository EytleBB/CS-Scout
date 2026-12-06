"""Direct Perfect World Arena client for the isolated CS-Scout experiment."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import threading
import unicodedata
from typing import Any, Callable, Iterable, Mapping, Sequence

import requests
from requests.adapters import HTTPAdapter

from .native_signer import PerfectWorldSigningError
from .pwa_protocol import (
    PerfectWorldProtocolError,
    WEB_API_BASE,
    build_api_headers,
    build_demo_url,
    build_download_headers,
    build_plain_download_headers,
    build_signature_params,
    build_signed_params,
    decode_api_payload,
)


PWA_ACCOUNT_API_BASE = "https://pwa-account.wmpvp.com"


STEAM_ID_RE = re.compile(r"765\d{14}\Z")
MATCH_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
MAP_ALIASES = {
    "ancient": "de_ancient", "de_ancient": "de_ancient", "远古遗迹": "de_ancient",
    "anubis": "de_anubis", "de_anubis": "de_anubis", "阿努比斯": "de_anubis",
    "dust2": "de_dust2", "dust_2": "de_dust2", "de_dust2": "de_dust2",
    "炙热沙城ii": "de_dust2", "炙热沙城2": "de_dust2",
    "inferno": "de_inferno", "de_inferno": "de_inferno", "炼狱小镇": "de_inferno",
    "mirage": "de_mirage", "de_mirage": "de_mirage", "荒漠迷城": "de_mirage",
    "nuke": "de_nuke", "de_nuke": "de_nuke", "核子危机": "de_nuke",
    "overpass": "de_overpass", "de_overpass": "de_overpass", "死亡游乐园": "de_overpass",
    "train": "de_train", "de_train": "de_train", "列车停放站": "de_train",
}


class PerfectWorldError(RuntimeError):
    pass


class PerfectWorldDependencyError(PerfectWorldError):
    pass


class PerfectWorldSigningBlockedError(PerfectWorldDependencyError):
    """Target map matches were found unsigned, but demo URL signing failed."""

    def __init__(
        self,
        message: str,
        *,
        map_name: str,
        discovered_match_ids: Sequence[str] = (),
    ):
        super().__init__(message)
        self.map_name = map_name
        self.discovered_match_ids = tuple(discovered_match_ids)


class PerfectWorldLookupError(PerfectWorldError):
    pass


@dataclass(frozen=True)
class PerfectWorldDemo:
    match_id: str
    demo_url: str
    map_name: str | None


@dataclass(frozen=True)
class PerfectWorldPlayer:
    player_id: str
    steamid: str
    nickname: str


@dataclass(frozen=True)
class _Metadata:
    match_id: str
    demo_url: str
    map_name: str | None
    map_label: str | None = None


def validate_steamid(steamid: str) -> str:
    value = str(steamid).strip()
    if not STEAM_ID_RE.fullmatch(value):
        raise ValueError("SteamID64 必须是以 765 开头的 17 位数字")
    return value


def validate_access_token(access_token: str) -> str:
    if not isinstance(access_token, str):
        raise ValueError("access_token 缺失")
    value = access_token.strip()
    if not value or len(value) > 4096:
        raise ValueError("access_token 缺失或长度异常")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("access_token 含有非法控制字符")
    return value


def validate_match_id(match_id: str) -> str:
    value = str(match_id).strip()
    if not MATCH_ID_RE.fullmatch(value):
        raise ValueError("完美平台返回了非法对局 ID")
    return value


def normalize_map_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return MAP_ALIASES.get(value.strip().casefold().replace(" ", ""))


def _field(item: object, name: str) -> Any:
    return item.get(name) if isinstance(item, Mapping) else getattr(item, name, None)


def _records(payload: object) -> list[Mapping[str, object]]:
    candidate = payload
    if isinstance(candidate, Mapping):
        for key in ("list", "records", "matches", "items", "data"):
            if isinstance(candidate.get(key), list):
                candidate = candidate[key]
                break
    if not isinstance(candidate, list):
        return []
    return [row for row in candidate if isinstance(row, Mapping)]


def _identity_key(value: object) -> str:
    return unicodedata.normalize("NFKC", str(value).strip()).casefold()


class PerfectWorldClient:
    """Fetch demo descriptors without the former third-party downloader."""

    def __init__(
        self,
        steamid: str,
        access_token: str,
        *,
        metadata_fetcher: Callable[..., Iterable[Any]] | None = None,
        header_builder: Callable[[str], dict[str, str]] | None = None,
        session: requests.Session | None = None,
        detail_cache: dict[
            str, tuple[str | None, int | str | None, bool, str | None] | None
        ]
        | None = None,
        detail_cache_lock: threading.Lock | None = None,
        match_list_cache: dict[
            tuple[str, int, int], Sequence[Mapping[str, object]]
        ]
        | None = None,
        match_list_cache_lock: threading.Lock | None = None,
    ):
        self.steamid = validate_steamid(steamid)
        self._access_token = validate_access_token(access_token)
        if session is not None:
            self._session = session
        else:
            owned_session = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            owned_session.mount("https://", adapter)
            owned_session.mount("http://", adapter)
            self._session = owned_session
        self._metadata_fetcher = metadata_fetcher or self._fetch_metadata
        self._header_builder = header_builder or self._build_headers
        self._detail_cache = detail_cache if detail_cache is not None else {}
        self._detail_cache_lock = detail_cache_lock or threading.Lock()
        self._match_list_cache = (
            match_list_cache if match_list_cache is not None else {}
        )
        self._match_list_cache_lock = match_list_cache_lock or threading.Lock()

    def resolve_player(self, identity: str) -> PerfectWorldPlayer:
        """Resolve an exact Perfect World nickname or SteamID64.

        The desktop client uses the signed ``/api-user/search`` request for its
        own friend/player search.  Keeping this lookup on the Perfect World
        session avoids accidentally resolving a same-named 5E account.
        """
        value = str(identity).strip()
        if not value or len(value) > 128 or any(
            ord(char) < 32 or ord(char) == 127 for char in value
        ):
            raise ValueError("完美平台用户名或 SteamID 无效")

        body = json.dumps(
            {"keyword": value, "page": 1},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        headers = build_api_headers(self.steamid, self._access_token)
        headers["Content-Type"] = "application/json;charset=UTF-8"
        try:
            response = self._session.post(
                WEB_API_BASE + "/api-user/search",
                params=build_signature_params(body),
                headers=headers,
                data=body.encode("utf-8"),
                timeout=(10, 20),
            )
            response.raise_for_status()
            envelope = response.json()
            if not isinstance(envelope, Mapping) or int(envelope.get("code", -1)) != 0:
                raise PerfectWorldLookupError("完美平台拒绝了玩家查询")
            payload = decode_api_payload(envelope)
        except PerfectWorldLookupError:
            raise
        except (requests.RequestException, ValueError) as exc:
            raise PerfectWorldLookupError("完美平台玩家查询失败") from exc

        users = payload.get("users") if isinstance(payload, Mapping) else None
        if not isinstance(users, list):
            raise PerfectWorldLookupError("完美平台玩家查询响应格式异常")

        wanted_steamid = value if STEAM_ID_RE.fullmatch(value) else None
        wanted_name = _identity_key(value)
        matches: dict[str, PerfectWorldPlayer] = {}
        for row in users:
            if not isinstance(row, Mapping):
                continue
            try:
                steamid = validate_steamid(str(row.get("steam_id") or ""))
            except ValueError:
                continue
            nickname = str(row.get("nickname") or "").strip() or steamid
            if wanted_steamid:
                exact = steamid == wanted_steamid
            else:
                exact = _identity_key(nickname) == wanted_name
            if not exact:
                continue
            player_id = str(row.get("zq_id") or steamid).strip() or steamid
            matches[steamid] = PerfectWorldPlayer(player_id, steamid, nickname)

        if not matches:
            raise PerfectWorldLookupError("未找到该完美平台玩家")
        if len(matches) != 1:
            raise PerfectWorldLookupError("完美平台用户名不唯一，请改用 SteamID64")
        return next(iter(matches.values()))

    def _fetch_metadata(
        self,
        target_steamid: str,
        access_token: str,
        *,
        size: int,
        skip_match_ids: set[str] | None = None,
    ) -> list[_Metadata]:
        params = build_signed_params(
            {"access_token": access_token, "size": size, "uid": target_steamid}
        )
        try:
            response = self._session.get(
                WEB_API_BASE + "/user-info/recent-ladder-score-list",
                params=params,
                headers=build_api_headers(self.steamid, access_token),
                timeout=(10, 20),
            )
            response.raise_for_status()
            envelope = response.json()
            if isinstance(envelope, Mapping) and int(envelope.get("code", 0)) != 0:
                raise PerfectWorldLookupError("完美平台拒绝了对局查询")
            payload = decode_api_payload(envelope)
        except PerfectWorldLookupError:
            raise
        except (requests.RequestException, ValueError) as exc:
            # Requests exceptions can contain the signed URL, so never expose them.
            raise PerfectWorldLookupError("完美平台对局查询失败") from exc

        skipped = skip_match_ids or set()
        output: list[_Metadata] = []
        for row in _records(payload):
            match_id = next((str(row[key]) for key in ("match", "match_id", "matchId") if row.get(key)), "")
            if not MATCH_ID_RE.fullmatch(match_id) or match_id in skipped:
                continue
            skipped.add(match_id)
            map_value = row.get("map") or row.get("map_name")
            cup_id = row.get("cup_id")
            downloadable = True
            direct_url: str | None = None
            if map_value is None:
                detail = self._fetch_match_detail(match_id, access_token)
                if detail is None:
                    continue
                map_value, cup_id, downloadable, direct_url = detail
            demo_url = ""
            if downloadable:
                demo_url = direct_url or build_demo_url(match_id, cup_id or 0, access_token)
            output.append(
                _Metadata(
                    match_id=match_id,
                    demo_url=demo_url,
                    map_name=str(map_value) if map_value is not None else None,
                )
            )
        return output

    def _fetch_match_detail(
        self,
        match_id: str,
        access_token: str,
    ) -> tuple[str | None, int | str | None, bool, str | None] | None:
        with self._detail_cache_lock:
            if match_id in self._detail_cache:
                return self._detail_cache[match_id]
        body = json.dumps({"match_id": match_id}, ensure_ascii=False, separators=(",", ":"))
        sig_params = build_signature_params(body)
        headers = build_api_headers(self.steamid, access_token)
        headers["Content-Type"] = "application/json;charset=UTF-8"
        try:
            response = self._session.post(
                WEB_API_BASE + "/match-api/detail",
                params=sig_params,
                headers=headers,
                data=body.encode("utf-8"),
                timeout=(10, 20),
            )
            response.raise_for_status()
            envelope = response.json()
            if not isinstance(envelope, Mapping) or int(envelope.get("code", -1)) != 0:
                with self._detail_cache_lock:
                    self._detail_cache[match_id] = None
                return None
            data = decode_api_payload(envelope)
            if not isinstance(data, Mapping):
                with self._detail_cache_lock:
                    self._detail_cache[match_id] = None
                return None
        except (requests.RequestException, ValueError, PerfectWorldProtocolError):
            with self._detail_cache_lock:
                self._detail_cache[match_id] = None
            return None

        # Current client (2026) detail shape.
        base_info = data.get("baseInfo") or data.get("base_info")
        demo_info = data.get("demo_info") or data.get("demoInfo")
        if isinstance(base_info, Mapping):
            map_info = base_info.get("map_info") or base_info.get("mapInfo")
            if isinstance(map_info, Mapping):
                map_name = map_info.get("name_en") or map_info.get("nameEn")
            else:
                map_name = base_info.get("map") or base_info.get("map_name")
            cup_id = base_info.get("cup_id") or base_info.get("cupId")
            downloadable = True
            direct_url: str | None = None
            if isinstance(demo_info, Mapping):
                available = demo_info.get("demo_is_available")
                if available is None:
                    available = demo_info.get("demoIsAvailable")
                disabled = demo_info.get("is_disabled")
                if disabled is None:
                    disabled = demo_info.get("isDisabled")
                downloadable = (
                    available is not False
                    and demo_info.get("expired") is not True
                    and disabled is not True
                )
                raw_url = demo_info.get("demo_url") or demo_info.get("demoUrl")
                if isinstance(raw_url, str) and raw_url.strip().casefold().startswith("https://"):
                    direct_url = raw_url.strip()
            result = (
                str(map_name) if map_name is not None else None,
                cup_id,
                downloadable,
                direct_url,
            )
            with self._detail_cache_lock:
                self._detail_cache[match_id] = result
            return result

        # Older report shape retained for compatibility with archived records.
        report = data.get("report")
        cup = data.get("cup")
        if isinstance(report, Mapping):
            map_name = report.get("map") or report.get("map_name")
            cup_id = cup.get("id") if isinstance(cup, Mapping) else data.get("cup_id")
            raw_url = report.get("demo_url") or report.get("demoUrl")
            direct_url = (
                raw_url.strip()
                if isinstance(raw_url, str) and raw_url.strip().casefold().startswith("https://")
                else None
            )
            result = (
                str(map_name) if map_name is not None else None,
                cup_id,
                not bool(report.get("no_demo")),
                direct_url,
            )
            with self._detail_cache_lock:
                self._detail_cache[match_id] = result
            return result
        with self._detail_cache_lock:
            self._detail_cache[match_id] = None
        return None

    def _fetch_match_list_page(
        self,
        target_steamid: str,
        access_token: str,
        *,
        page: int,
        page_size: int = 15,
    ) -> list[Mapping[str, object]]:
        """Query the unsigned paginated ladder match-list endpoint."""
        headers = {
            "User-Agent": "CSMatchHelper/3 PerfectWebLogin",
            "Referer": "https://client.wmpvp.com",
            "PwaSteamId": self.steamid,
        }
        cache_key = (target_steamid, int(page), int(page_size))
        with self._match_list_cache_lock:
            cached = self._match_list_cache.get(cache_key)
        if cached is not None:
            return [dict(item) for item in cached]
        try:
            response = self._session.get(
                WEB_API_BASE + "/user-info/match-list",
                params={
                    "access_token": access_token,
                    "uid": target_steamid,
                    "page": str(page),
                    "page_size": str(page_size),
                    "game_types": "12",
                },
                headers=headers,
                timeout=(10, 20),
            )
            response.raise_for_status()
            envelope = response.json()
            if not isinstance(envelope, Mapping) or int(envelope.get("code", -1)) != 0:
                return []
            payload = decode_api_payload(envelope)
        except Exception:
            return []
        if not isinstance(payload, Mapping) or not isinstance(payload.get("list"), list):
            return []
        rows = [row for row in payload["list"] if isinstance(row, Mapping)]
        with self._match_list_cache_lock:
            self._match_list_cache[cache_key] = tuple(rows)
        return rows

    def _build_headers(self, steamid: str) -> dict[str, str]:
        try:
            return build_download_headers(steamid, session=self._session)
        except PerfectWorldProtocolError:
            return build_plain_download_headers(steamid)

    def _normalize_metadata(
        self,
        metadata: Iterable[Any] | None,
    ) -> list[PerfectWorldDemo]:
        output: list[PerfectWorldDemo] = []
        seen: set[str] = set()
        for item in metadata or []:
            try:
                match_id = validate_match_id(_field(item, "match_id"))
            except ValueError:
                continue
            demo_url = _field(item, "demo_url")
            if match_id in seen or not isinstance(demo_url, str) or not demo_url:
                continue
            seen.add(match_id)
            output.append(PerfectWorldDemo(
                match_id,
                demo_url,
                normalize_map_name(_field(item, "map_name") or _field(item, "map_label")),
            ))
        return output

    def recent(
        self,
        *,
        limit: int = 20,
        target_steamid: str | None = None,
    ) -> list[PerfectWorldDemo]:
        """Return newest records across maps; signed URLs remain in memory only."""
        if not 1 <= int(limit) <= 20:
            raise ValueError("limit 必须在 1 到 20 之间")
        target = validate_steamid(target_steamid or self.steamid)
        try:
            metadata = self._metadata_fetcher(
                target, self._access_token, size=int(limit)
            )
        except (PerfectWorldLookupError, PerfectWorldDependencyError, PerfectWorldSigningError):
            raise
        except Exception as exc:
            raise PerfectWorldLookupError("完美平台对局查询失败") from exc
        return self._normalize_metadata(metadata)

    def discover(
        self,
        *,
        map_name: str,
        limit: int,
        target_steamid: str | None = None,
    ) -> list[PerfectWorldDemo]:
        wanted_map = normalize_map_name(map_name)
        if wanted_map is None:
            raise ValueError(f"不支持的地图：{map_name}")
        if not 1 <= int(limit) <= 20:
            raise ValueError("limit 必须在 1 到 20 之间")

        if self._metadata_fetcher != self._fetch_metadata:
            fetch_size = min(20, max(int(limit) * 4, int(limit)))
            metadata = self.recent(
                limit=fetch_size,
                target_steamid=target_steamid,
            )
            demos: list[PerfectWorldDemo] = []
            seen: set[str] = set()
            for item in metadata:
                if item.map_name != wanted_map or item.match_id in seen:
                    continue
                seen.add(item.match_id)
                demos.append(item)
                if len(demos) >= limit:
                    break
            return demos

        target = validate_steamid(target_steamid or self.steamid)
        demos: list[PerfectWorldDemo] = []
        seen: set[str] = set()
        inspected: set[str] = set()
        signing_unavailable = False
        unsigned_discovered: list[str] = []

        # 1. Filter by map first via /user-info/match-list so we never waste
        # /match-api/detail calls on other maps.
        for page in range(1, 6):
            if len(demos) + len(unsigned_discovered) >= limit:
                break
            rows = self._fetch_match_list_page(
                target, self._access_token, page=page, page_size=15
            )
            if not rows:
                break
            for row in rows:
                if len(demos) + len(unsigned_discovered) >= limit:
                    break
                raw_id = next(
                    (str(row[key]) for key in ("match", "match_id", "matchId") if row.get(key)),
                    "",
                )
                try:
                    safe_match_id = validate_match_id(raw_id)
                except ValueError:
                    continue
                if safe_match_id in inspected:
                    continue
                inspected.add(safe_match_id)
                raw_map = row.get("map")
                if isinstance(raw_map, Mapping):
                    row_map = normalize_map_name(
                        raw_map.get("name_en") or raw_map.get("name_cn")
                    )
                else:
                    row_map = normalize_map_name(
                        raw_map or row.get("map_name") or row.get("mapName")
                    )
                match_result = row.get("match_result")
                if row_map is None and isinstance(match_result, Mapping):
                    row_map = normalize_map_name(match_result.get("map"))
                if row_map is not None and row_map != wanted_map:
                    continue
                if signing_unavailable:
                    if row_map == wanted_map:
                        unsigned_discovered.append(safe_match_id)
                    continue
                try:
                    detail = self._fetch_match_detail(safe_match_id, self._access_token)
                    if detail is None:
                        continue
                    detail_map, cup_id, downloadable, direct_url = detail
                    if normalize_map_name(detail_map) != wanted_map or not downloadable:
                        continue
                    demo_url = direct_url or build_demo_url(
                        safe_match_id, cup_id or 0, self._access_token
                    )
                except PerfectWorldSigningError:
                    signing_unavailable = True
                    if row_map == wanted_map:
                        unsigned_discovered.append(safe_match_id)
                    continue
                seen.add(safe_match_id)
                demos.append(PerfectWorldDemo(safe_match_id, demo_url, wanted_map))
            if len(rows) < 15:
                break

        # 2. Supplement via /user-info/recent-ladder-score-list when match-list
        # yielded fewer than `limit` demos (e.g., empty match-list response).
        if len(demos) < limit and not signing_unavailable:
            fetch_size = min(20, max(int(limit) * 4, int(limit)))
            try:
                raw_recent = self._fetch_metadata(
                    target,
                    self._access_token,
                    size=fetch_size,
                    skip_match_ids=set(inspected),
                )
                for item in self._normalize_metadata(raw_recent):
                    if item.map_name != wanted_map or item.match_id in seen:
                        continue
                    seen.add(item.match_id)
                    demos.append(item)
                    if len(demos) >= limit:
                        break
            except (PerfectWorldSigningError, PerfectWorldDependencyError):
                signing_unavailable = True

        if signing_unavailable and not demos and unsigned_discovered:
            raise PerfectWorldSigningBlockedError(
                f"已发现 {len(unsigned_discovered)} 场 {wanted_map} 历史对局，但当前完美客户端签名组件（PvpAlive.dll）版本不兼容，无法生成 Demo 下载签名",
                map_name=wanted_map,
                discovered_match_ids=tuple(unsigned_discovered),
            )
        return demos

    def build_download_headers(self) -> dict[str, str]:
        try:
            headers = self._header_builder(self.steamid)
        except Exception as exc:
            raise PerfectWorldDependencyError("完美平台 Demo 下载签名生成失败") from exc
        if not isinstance(headers, dict):
            raise PerfectWorldDependencyError("完美平台签名组件返回了非法请求头")
        return {str(key): str(value) for key, value in headers.items()}

    def resolve_players(
        self,
        player_ids: Iterable[str | int],
        *,
        jt: str,
    ) -> list[PerfectWorldPlayer]:
        """Resolve game-start player ids to SteamID64 and display names."""
        ordered_ids: list[str] = []
        seen: set[str] = set()
        for value in player_ids:
            player_id = str(value).strip()
            if not player_id or player_id in seen or not player_id.isdigit():
                continue
            seen.add(player_id)
            ordered_ids.append(player_id)
        if not ordered_ids or len(ordered_ids) > 20:
            raise ValueError("当前对局玩家 ID 数量必须在 1 到 20 之间")
        jt_value = str(jt).strip()
        if not jt_value or len(jt_value) > 4096 or any(
            ord(char) < 32 or ord(char) == 127 for char in jt_value
        ):
            raise ValueError("完美平台本地会话凭据无效")

        query = {
            "token": self._access_token,
            "uid_list": ",".join(ordered_ids),
            "with_perfect_power": 1,
            "with_roles": 1,
            "with_badge_info": 1,
        }
        params = build_signed_params(query)
        headers = build_api_headers(self.steamid, self._access_token)
        headers["Pwa-Jt"] = jt_value
        try:
            response = self._session.get(
                PWA_ACCOUNT_API_BASE + "/user/playersInfo",
                params=params,
                headers=headers,
                timeout=(10, 20),
            )
            response.raise_for_status()
            envelope = response.json()
            if not isinstance(envelope, Mapping):
                raise PerfectWorldLookupError("完美平台玩家信息响应格式异常")
            if int(envelope.get("code", 0)) != 0:
                raise PerfectWorldLookupError("完美平台拒绝了当前阵容查询")
            data = envelope.get("data")
            if not isinstance(data, Mapping):
                raise PerfectWorldLookupError("完美平台玩家信息响应缺少 data")
            players_info = data.get("players_info") or data.get("playersInfo")
            if not isinstance(players_info, Mapping):
                raise PerfectWorldLookupError("完美平台玩家信息响应缺少 players_info")
        except PerfectWorldLookupError:
            raise
        except (requests.RequestException, ValueError) as exc:
            raise PerfectWorldLookupError("完美平台当前阵容查询失败") from exc

        resolved: list[PerfectWorldPlayer] = []
        for player_id in ordered_ids:
            row = players_info.get(player_id)
            if row is None:
                row = players_info.get(int(player_id))
            if not isinstance(row, Mapping):
                continue
            steamid_value = row.get("uid") or row.get("steam_id") or row.get("steamId")
            try:
                steamid = validate_steamid(str(steamid_value))
            except ValueError:
                continue
            name_value = (
                row.get("nickname")
                or row.get("nick_name")
                or row.get("name")
                or steamid
            )
            nickname = str(name_value).strip() or steamid
            resolved.append(PerfectWorldPlayer(player_id, steamid, nickname))
        return resolved
