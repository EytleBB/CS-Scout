"""Local 5E match detection through the Electron CDP endpoint.

The monitor only observes the loopback Chrome DevTools endpoint exposed by the
locally installed 5E client.  It never returns browser storage, cookies, or
WebSocket payloads through the web API; only the detected match, map, resolved
roster, and (when response capture is enabled) parsed 5E business HTTP response
payloads are published.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from copy import deepcopy
import json
import logging
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from typing import Iterable
from urllib.parse import urlparse

import requests

import api_client
import config
import fivee_capture
import fivee_prep
import maps


log = logging.getLogger("fivee-monitor")

DEFAULT_CDP_PORT = 9222
CDP_RETRY_SECONDS = 2.0
CLIENT_LAUNCH_TIMEOUT = 30.0
CLIENT_RELAUNCH_DELAY = 1.0
MAX_EXIT_RELAUNCHES = 1
MATCH_RESOLVE_ATTEMPTS = 8
MAX_FRAME_TEXT = 2 * 1024 * 1024
MAX_ENCODED_FRAME = (MAX_FRAME_TEXT * 4 // 3) + 32
MAX_SEEN_MATCHES = 100
MATCH_CANDIDATE_TTL = 10 * 60
FIVEE_CONFIG_FILENAME = "fivee-install.json"
PLATFORM_USER_INFO_URL = "https://platform-api.5eplay.com/api/user/info"
GATE_ELO_BATCH_URL = "https://gate.5eplay.com/cranenew/http/api/data/player/elo/info/batch"
GATE_MAP_EXT_BATCH_URL = "https://gate.5eplay.com/cranenew/http/api/data/player/map-ext/batch"
GATE_MATCH_LIST_URL = "https://gate.5eplay.com/crane/http/api/data/match/list"
GATE_REFERER = "https://view-arena.5eplay.com/"
CAPTURE_ENV_VAR = "CS_SCOUT_5E_CAPTURE"
AUTO_ANALYZE_ENV_VAR = "CS_SCOUT_5E_AUTO_ANALYZE"
MAX_CAPTURED_PAYLOADS = 20
WATCHDOG_IGNORED_THRESHOLD = 20

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
_STEAM_ID_RE = re.compile(r"765\d{14}\Z")
_MAP_CODE_RE = re.compile(r"(?i)(?:^|[^a-z0-9_])(de_[a-z0-9_]+)(?:$|[^a-z0-9_])")
_SELF_KEYS = frozenset({
    "myuuid", "selfuuid", "currentuseruuid", "loginuuid", "accountuuid",
    "myuid", "selfuid", "currentuserid", "loginuid", "accountuid",
})
_MAP_KEYS = frozenset({
    "map", "mapname", "mapcode", "mapid", "mapinfo", "gamemap", "selectedmap",
})
_MAP_ALIASES = {
    "ancient": "de_ancient",
    "anubis": "de_anubis",
    "cache": "de_cache",
    "dust2": "de_dust2",
    "dust_2": "de_dust2",
    "inferno": "de_inferno",
    "mirage": "de_mirage",
    "nuke": "de_nuke",
    "overpass": "de_overpass",
    "train": "de_train",
    "vertigo": "de_vertigo",
    "炙热沙城2": "de_dust2",
    "炙热沙城ii": "de_dust2",
    "荒漠迷城": "de_mirage",
    "炼狱小镇": "de_inferno",
    "核子危机": "de_nuke",
    "死亡游乐园": "de_overpass",
    "远古遗迹": "de_ancient",
    "阿努比斯": "de_anubis",
    "殒命大厦": "de_vertigo",
    "列车停放站": "de_train",
}


def _port_from_environment() -> int:
    try:
        value = int(os.getenv("CS_SCOUT_5E_CDP_PORT", str(DEFAULT_CDP_PORT)))
    except (TypeError, ValueError, OverflowError):
        value = DEFAULT_CDP_PORT
    return value if 1 <= value <= 65535 else DEFAULT_CDP_PORT


def _capture_enabled_from_environment() -> bool:
    return os.getenv(CAPTURE_ENV_VAR, "1").strip().casefold() not in {
        "0", "false", "no", "off",
    }


def _auto_analyze_from_environment() -> bool:
    return os.getenv(AUTO_ANALYZE_ENV_VAR, "0").strip().casefold() in {
        "1", "true", "yes", "on",
    }


def _unique_strings(values: Iterable[object]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _member_uuid(member: object) -> str:
    if isinstance(member, str):
        value = member.strip()
        return value if _UUID_RE.fullmatch(value) else ""
    if isinstance(member, dict):
        for key in ("uuid", "user_uuid", "uid", "id"):
            value = member.get(key)
            if isinstance(value, str) and value.strip():
                value = value.strip()
                return value if _UUID_RE.fullmatch(value) else ""
    return ""


def _team_members(team: object) -> list[str]:
    if not isinstance(team, dict):
        return []
    values: list[str] = []
    rooms = team.get("rooms", [])
    if isinstance(rooms, list):
        for room in rooms:
            if not isinstance(room, dict):
                continue
            members = room.get("members", [])
            if isinstance(members, list):
                values.extend(_member_uuid(member) for member in members)
    direct_members = team.get("members", [])
    if isinstance(direct_members, list):
        values.extend(_member_uuid(member) for member in direct_members)
    return _unique_strings(values)


def normalize_map_name(value: object, allowed_maps: Iterable[str] = ()) -> str:
    """Return a supported ``de_*`` map name from one platform value."""
    if isinstance(value, dict):
        for key in ("name_en", "map_name", "mapName", "name", "code", "value"):
            normalized = normalize_map_name(value.get(key), allowed_maps)
            if normalized:
                return normalized
        return ""
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw:
        return ""
    folded = raw.casefold().replace(" ", "").replace("-", "_")
    match = _MAP_CODE_RE.search(folded)
    candidate = match.group(1).casefold() if match else ""
    if not candidate:
        candidate = _MAP_ALIASES.get(folded, "")
    allowed = {str(item).casefold() for item in allowed_maps if item}
    if candidate and (not allowed or candidate in allowed):
        return candidate
    return ""


def _extract_map_name(value: object, allowed_maps: Iterable[str]) -> str:
    if not isinstance(value, dict):
        return ""
    priority = (
        "map_name", "mapName", "map", "map_code", "mapCode", "map_info",
        "selected_map",
    )
    for key in priority:
        normalized = normalize_map_name(value.get(key), allowed_maps)
        if normalized:
            return normalized

    pending: list[tuple[object, int]] = [(value, 0)]
    visited = 0
    while pending and visited < 256:
        current, depth = pending.pop(0)
        visited += 1
        if depth > 5:
            continue
        if isinstance(current, dict):
            for key, child in current.items():
                key_name = re.sub(r"[^a-z0-9]", "", str(key).casefold())
                if key_name in _MAP_KEYS:
                    normalized = normalize_map_name(child, allowed_maps)
                    if normalized:
                        return normalized
                if isinstance(child, (dict, list)):
                    pending.append((child, depth + 1))
        elif isinstance(current, list):
            pending.extend((child, depth + 1) for child in current[:32])
    return ""


def _strings_in(value: object, *, depth: int = 0) -> Iterable[str]:
    if depth > 3:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings_in(child, depth=depth + 1)
    elif isinstance(value, list):
        for child in value[:32]:
            yield from _strings_in(child, depth=depth + 1)


def _explicit_self_uuid(game_ctx: dict, roster: set[str]) -> str:
    """Use only fields that explicitly describe the current/local user."""
    pending: list[tuple[object, int]] = [(game_ctx, 0)]
    candidates: set[str] = set()
    visited = 0
    while pending and visited < 192:
        current, depth = pending.pop(0)
        visited += 1
        if depth > 4:
            continue
        if isinstance(current, dict):
            for key, child in current.items():
                key_name = re.sub(r"[^a-z0-9]", "", str(key).casefold())
                if key_name in _SELF_KEYS or key_name.startswith(("my", "self", "currentuser")):
                    candidates.update(
                        text for text in _strings_in(child) if text in roster
                    )
                if key_name not in {"t1", "t2", "rooms", "members"} and isinstance(child, (dict, list)):
                    pending.append((child, depth + 1))
        elif isinstance(current, list):
            pending.extend((child, depth + 1) for child in current[:24])
    return next(iter(candidates)) if len(candidates) == 1 else ""


def parse_game_context(game_ctx: object, allowed_maps: Iterable[str] = ()) -> dict | None:
    """Validate one Comet ``game_ctx`` and return its 5v5 roster."""
    if not isinstance(game_ctx, dict):
        return None
    match_id = str(game_ctx.get("id") or game_ctx.get("match_id") or "").strip()
    try:
        match_id = api_client.validate_match_id(match_id)
    except ValueError:
        return None
    gmi = game_ctx.get("gmi")
    if not isinstance(gmi, dict):
        return None
    team_1 = _team_members(gmi.get("t1"))
    team_2 = _team_members(gmi.get("t2"))
    if len(team_1) != 5 or len(team_2) != 5:
        return None
    roster = team_1 + team_2
    if len(set(roster)) != 10:
        return None
    return {
        "match_id": match_id,
        "map": _extract_map_name(game_ctx, allowed_maps),
        "team_1": team_1,
        "team_2": team_2,
        "self_uuid": _explicit_self_uuid(game_ctx, set(roster)),
    }


def _json_roots(text: str) -> Iterable[object]:
    decoder = json.JSONDecoder()
    position = 0
    yielded = 0
    while position < len(text) and yielded < 16:
        brace = min(
            (index for index in (text.find("{", position), text.find("[", position)) if index >= 0),
            default=-1,
        )
        if brace < 0:
            return
        try:
            value, end = decoder.raw_decode(text, brace)
        except json.JSONDecodeError:
            position = brace + 1
            continue
        yield value
        yielded += 1
        position = max(end, brace + 1)


def _game_contexts_in(value: object) -> Iterable[dict]:
    pending: list[tuple[object, int]] = [(value, 0)]
    visited = 0
    while pending and visited < 384:
        current, depth = pending.pop()
        visited += 1
        if depth > 8:
            continue
        if isinstance(current, dict):
            game_ctx = current.get("game_ctx")
            if isinstance(game_ctx, dict):
                yield game_ctx
            pending.extend(
                (child, depth + 1)
                for child in current.values()
                if isinstance(child, (dict, list))
            )
        elif isinstance(current, list):
            pending.extend(
                (child, depth + 1)
                for child in current[:64]
                if isinstance(child, (dict, list))
            )


def _team_rooms(team: object) -> list[list[str]]:
    if not isinstance(team, dict):
        return []
    groups: list[list[str]] = []
    rooms = team.get("rooms", [])
    if isinstance(rooms, list):
        for room in rooms:
            if not isinstance(room, dict):
                continue
            members = room.get("members", [])
            if isinstance(members, list):
                uuids = _unique_strings(_member_uuid(member) for member in members)
                if uuids:
                    groups.append(uuids)
    return groups


def _decode_websocket_frame_text(opcode: object, payload: object) -> str:
    if not isinstance(payload, str) or not payload:
        return ""
    if str(opcode) == "2":
        if len(payload) > MAX_ENCODED_FRAME:
            return ""
        try:
            raw = base64.b64decode(payload, validate=False)
        except (ValueError, TypeError):
            return ""
        text = raw.decode("utf-8", errors="ignore")
    else:
        text = payload
    return text[:MAX_FRAME_TEXT]


def parse_websocket_frame_rooms(
    opcode: object,
    payload: object,
) -> dict[str, dict[str, list[list[str]]]]:
    """Extract per-team premade room UUID groups keyed by match_id."""
    text = _decode_websocket_frame_text(opcode, payload)
    if not text:
        return {}
    result: dict[str, dict[str, list[list[str]]]] = {}
    for root in _json_roots(text):
        for game_ctx in _game_contexts_in(root):
            parsed = parse_game_context(game_ctx)
            if not parsed:
                continue
            gmi = game_ctx.get("gmi")
            if not isinstance(gmi, dict):
                continue
            result[parsed["match_id"]] = {
                "t1": _team_rooms(gmi.get("t1")),
                "t2": _team_rooms(gmi.get("t2")),
            }
    return result


def parse_websocket_frame(
    opcode: object,
    payload: object,
    allowed_maps: Iterable[str] = (),
) -> list[dict]:
    """Extract every valid 5v5 match from one CDP WebSocket frame."""
    text = _decode_websocket_frame_text(opcode, payload)
    if not text:
        return []
    found: list[dict] = []
    seen_ids: set[str] = set()
    for root in _json_roots(text):
        for game_ctx in _game_contexts_in(root):
            parsed = parse_game_context(game_ctx, allowed_maps)
            if parsed and not parsed["self_uuid"] and isinstance(root, dict):
                roster = set(parsed["team_1"] + parsed["team_2"])
                parsed["self_uuid"] = _explicit_self_uuid(root, roster)
            if parsed and parsed["match_id"] not in seen_ids:
                seen_ids.add(parsed["match_id"])
                found.append(parsed)
    return found


def _nested_value(value: object, paths: Iterable[tuple[str, ...]]) -> object:
    for path in paths:
        current = value
        for key in path:
            if not isinstance(current, dict) or key not in current:
                current = None
                break
            current = current[key]
        if current not in (None, ""):
            return current
    return ""


def _normalize_player(uuid: str, value: object) -> dict:
    record = value if isinstance(value, dict) else {}
    user_data = _nested_value(record, (("user_info", "user_data"),))
    if isinstance(user_data, dict):
        record = {**record, **user_data}
    steam_id = _nested_value(record, (
        ("steam_id",), ("steamid",), ("steamId",),
        ("steam", "steamId"), ("steam", "steam_id"),
    ))
    username = _nested_value(record, (
        ("username",), ("nickname",), ("nick_name",), ("name",),
    ))
    domain = _nested_value(record, (("domain",), ("user_domain",)))
    record_uuid = _nested_value(record, (("uuid",), ("user_uuid",), ("uid",)))
    return {
        "uuid": str(record_uuid or uuid).strip(),
        "username": str(username or "").strip(),
        "steamid": str(steam_id or "").strip(),
        "domain": str(domain or "").strip(),
    }


def players_from_match_detail(detail: object) -> tuple[dict[str, dict], str]:
    """Return UUID-keyed players and map metadata from a Gate match detail."""
    players: dict[str, dict] = {}
    if isinstance(detail, dict):
        for group_key in ("group_1", "group_2"):
            group = detail.get(group_key, [])
            if not isinstance(group, list):
                continue
            for raw in group:
                player = _normalize_player("", raw)
                if player["uuid"]:
                    players[player["uuid"]] = player
    return players, _extract_map_name(detail if isinstance(detail, dict) else {}, maps.available_maps())


def _players_from_user_info(payload: object, roster: Iterable[str]) -> dict[str, dict]:
    uuids = list(roster)
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data", payload)
    result: dict[str, dict] = {}
    if isinstance(data, dict):
        for uuid in uuids:
            raw = data.get(uuid)
            if raw is not None:
                result[uuid] = _normalize_player(uuid, raw)
        for list_key in ("list", "users", "items"):
            values = data.get(list_key)
            if isinstance(values, list):
                for raw in values:
                    player = _normalize_player("", raw)
                    if player["uuid"] in uuids:
                        result[player["uuid"]] = player
    elif isinstance(data, list):
        for raw in data:
            player = _normalize_player("", raw)
            if player["uuid"] in uuids:
                result[player["uuid"]] = player
    return result


def _runtime_evaluate_value(
    ws_url: str,
    expression: str,
    websocket_module,
    *,
    await_promise: bool = False,
    timeout: float = 8,
) -> object:
    """Evaluate one expression in a verified 5E renderer and return its value."""
    connection = None
    try:
        connection = websocket_module.create_connection(
            ws_url, timeout=timeout, suppress_origin=True
        )
        message_id = int(time.time_ns() % 1_000_000_000) or 1
        connection.send(json.dumps({
            "id": message_id,
            "method": "Runtime.evaluate",
            "params": {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        }))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            message = json.loads(connection.recv())
            if message.get("id") != message_id:
                continue
            result = message.get("result", {})
            if result.get("exceptionDetails"):
                return None
            return result.get("result", {}).get("value")
    except Exception:
        return None
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass
    return None


def _fetch_user_info_in_page(
    ws_url: str,
    roster: list[str],
    websocket_module,
    *,
    raw_out: dict | None = None,
) -> dict[str, dict]:
    """Resolve public player data inside the logged-in 5E renderer.

    Newer 5E API versions require the client's login authorization.  The token
    is deliberately consumed by Node's HTTPS client *inside* the renderer.  It
    is never returned to Python; only allow-listed public player fields leave
    the page.
    """
    if not ws_url or len(roster) != 10 or any(not _UUID_RE.fullmatch(x) for x in roster):
        return {}
    expression = r"""
(async () => {
  const roster = %s;
  let authorization = "";
  for (const key of ["authorization", "token"]) {
    try {
      const raw = String(globalThis.localStorage.getItem(key) || "");
      const match = raw.match(/(?:Bearer\s+)?(eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)/i);
      if (match) {
        authorization = "Bearer " + match[1];
        break;
      }
    } catch (_) {}
  }
  if (!authorization || typeof globalThis.require !== "function") return {};
  const body = JSON.stringify({uuids: roster});
  return await new Promise((resolve) => {
    try {
      const https = globalThis.require("https");
      const request = https.request({
        hostname: "platform-api.5eplay.com",
        port: 443,
        path: "/api/user/info",
        method: "POST",
        headers: {
          Authorization: authorization,
          "Content-Type": "application/json",
          "Content-Length": Buffer.byteLength(body),
          "User-Agent": "Mozilla/5.0",
        },
      }, (response) => {
        let text = "";
        response.setEncoding("utf8");
        response.on("data", (chunk) => {
          if (text.length <= 512 * 1024) text += chunk;
        });
        response.on("end", () => {
          try {
            const payload = JSON.parse(text);
            const data = payload && payload.code === 0 && payload.data;
            if (!data || typeof data !== "object") return resolve({});
            const safe = {};
            for (const uuid of roster) {
              const raw = data[uuid];
              if (!raw || typeof raw !== "object") continue;
              safe[uuid] = {
                uuid: String(raw.uuid || uuid).slice(0, 64),
                username: String(raw.username || "").slice(0, 128),
                domain: String(raw.domain || "").slice(0, 256),
                steam_id: String(raw.steam_id || raw.steamid || "").slice(0, 32),
                avatar_url: String(raw.avatar_url || "").slice(0, 256),
                csgo_elo_9: raw.csgo_elo_9 ?? null,
                csgo_elo: raw.csgo_elo ?? null,
                csgo_rating: raw.csgo_rating ?? null,
                csgo_match_count_9: raw.csgo_match_count_9 ?? null,
                special_data: typeof raw.special_data === "string"
                  ? raw.special_data.slice(0, 4096) : "",
              };
            }
            resolve(safe);
          } catch (_) {
            resolve({});
          }
        });
      });
      request.on("error", () => resolve({}));
      request.setTimeout(7000, () => request.destroy());
      request.end(body);
    } catch (_) {
      resolve({});
    }
  });
})()
""" % json.dumps(roster, ensure_ascii=True)
    value = _runtime_evaluate_value(
        ws_url,
        expression,
        websocket_module,
        await_promise=True,
        timeout=10,
    )
    if raw_out is not None and isinstance(value, dict):
        raw_out.update(value)
    return _players_from_user_info(
        {"data": value} if isinstance(value, dict) else {}, roster
    )


def _matching_map_in_page(
    ws_url: str,
    match_id: str,
    websocket_module,
) -> str:
    """Read only the selected map code cached for this exact 5E match."""
    if not ws_url:
        return ""
    expression = r"""
(() => {
  const matchId = %s;
  try {
    const raw = globalThis.localStorage.getItem("Recentcompetitioninformation") || "";
    if (!raw) return "";
    const recent = JSON.parse(raw);
    if (!recent || typeof recent !== "object") return "";
    const gs = recent.gameSettings && typeof recent.gameSettings === "object"
      ? recent.gameSettings : null;
    let matched = Boolean(
      (gs && String(gs.id || gs.match_id || gs.gid || "") === matchId) ||
      String(recent.id || recent.match_id || recent.gid || "") === matchId ||
      raw.includes(matchId)
    );
    if (!matched) {
      const pending = [[recent, 0]];
      let visited = 0;
      while (pending.length && visited < 256) {
        const [current, depth] = pending.shift();
        visited += 1;
        if (!current || typeof current !== "object" || depth > 8) continue;
        if (String(current.id || current.match_id || current.gid || "") === matchId) {
          matched = true;
          break;
        }
        for (const child of Object.values(current)) {
          if (child && typeof child === "object") pending.push([child, depth + 1]);
        }
      }
    }
    if (!matched) return "";
    const candidate = (
      recent.map_id ||
      recent.mapId ||
      (gs && (gs.map_id || gs.mapId || gs.map)) ||
      recent.map ||
      ""
    );
    return typeof candidate === "string" ? candidate.slice(0, 64) : "";
  } catch (_) {
    return "";
  }
})()
""" % json.dumps(match_id, ensure_ascii=True)
    value = _runtime_evaluate_value(
        ws_url, expression, websocket_module, timeout=5
    )
    return normalize_map_name(value, maps.available_maps())


def _merge_player_records(primary: dict, secondary: dict) -> dict:
    return {
        key: primary.get(key) or secondary.get(key) or ""
        for key in ("uuid", "username", "steamid", "domain")
    }


def _player_has_exact_identity(player: object) -> bool:
    if not isinstance(player, dict):
        return False
    if not str(player.get("username") or "").strip():
        return False
    if not _STEAM_ID_RE.fullmatch(str(player.get("steamid") or "").strip()):
        return False
    try:
        api_client.validate_domain(player.get("domain"))
    except ValueError:
        return False
    return True


def _steam_id_from_account_id(value: object) -> str:
    try:
        account_id = int(value)
    except (TypeError, ValueError, OverflowError):
        return ""
    if account_id <= 0:
        return ""
    if account_id >= 76561197960265728:
        candidate = str(account_id)
    else:
        candidate = str(76561197960265728 + account_id)
    return candidate if _STEAM_ID_RE.fullmatch(candidate) else ""


def active_steam_id() -> str:
    """Read the active/most-recent local Steam account without credentials."""
    if sys.platform != "win32":
        return ""
    try:
        import winreg
    except ImportError:
        return ""

    for key_path in (
        r"Software\Valve\Steam\ActiveProcess",
        r"Software\Valve\Steam",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                for value_name in ("ActiveUser", "activeuser"):
                    try:
                        steam_id = _steam_id_from_account_id(
                            winreg.QueryValueEx(key, value_name)[0]
                        )
                    except OSError:
                        continue
                    if steam_id:
                        return steam_id
        except OSError:
            pass

    steam_path = ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            steam_path = str(winreg.QueryValueEx(key, "SteamPath")[0])
    except OSError:
        pass
    candidates = [
        Path(steam_path) / "config" / "loginusers.vdf" if steam_path else None,
        Path(os.getenv("PROGRAMFILES(X86)", "")) / "Steam" / "config" / "loginusers.vdf",
    ]
    for candidate in candidates:
        if candidate is None or not candidate.is_file():
            continue
        try:
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        matches = []
        for block in re.finditer(r'"(765\d{14})"\s*\{(.*?)\n\s*\}', text, re.DOTALL):
            body = block.group(2)
            if re.search(r'"(?:MostRecent|AutoLogin)"\s+"1"', body, re.IGNORECASE):
                matches.append(block.group(1))
        unique = _unique_strings(matches)
        if len(unique) == 1:
            return unique[0]
    return ""


def _fivee_config_path() -> Path:
    explicit = os.getenv("CS_SCOUT_5E_CONFIG", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "CS-Scout" / FIVEE_CONFIG_FILENAME
    return Path.home() / "AppData" / "Local" / "CS-Scout" / FIVEE_CONFIG_FILENAME


def _load_saved_5e_executable() -> Path | None:
    try:
        payload = json.loads(_fivee_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    value = payload.get("executable") if isinstance(payload, dict) else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return Path(value).expanduser().resolve()
    except OSError:
        return None


def _save_5e_executable(path: Path) -> None:
    config_path = _fivee_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = config_path.with_name(
        f".{config_path.name}-{os.getpid()}-{threading.get_ident()}.tmp"
    )
    try:
        temporary.write_text(
            json.dumps({"executable": str(path)}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary, config_path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _running_5e_executable_paths() -> list[Path]:
    """Read accessible executable paths for an already running 5E client."""
    if sys.platform != "win32":
        return []
    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
        "$v=@(Get-Process -Name 5EClient|ForEach-Object{$_.Path}|Where-Object{$_});"
        "ConvertTo-Json -Compress -InputObject $v"
    )
    try:
        completed = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-Command", script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        values = json.loads(completed.stdout.strip() or "[]")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return []
    if isinstance(values, str):
        values = [values]
    return [Path(value) for value in values if isinstance(value, str) and value.strip()]


def _display_icon_path(value: object) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.startswith('"') and '"' in text[1:]:
        text = text[1:text.find('"', 1)]
    else:
        text = text.rsplit(",", 1)[0].strip()
    return Path(os.path.expandvars(text)) if text.casefold().endswith(".exe") else None


def _registry_5e_executable_paths() -> list[Path]:
    """Read App Paths and uninstall records without scanning whole drives."""
    if sys.platform != "win32":
        return []
    try:
        import winreg
    except ImportError:
        return []

    result: list[Path] = []
    views = [0]
    for name in ("KEY_WOW64_64KEY", "KEY_WOW64_32KEY"):
        value = int(getattr(winreg, name, 0))
        if value and value not in views:
            views.append(value)
    roots = [winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE]

    for root in roots:
        for view in views:
            try:
                with winreg.OpenKey(
                    root,
                    r"Software\Microsoft\Windows\CurrentVersion\App Paths\5EClient.exe",
                    0,
                    winreg.KEY_READ | view,
                ) as key:
                    result.append(Path(str(winreg.QueryValueEx(key, None)[0])))
            except OSError:
                pass

            uninstall = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
            try:
                parent = winreg.OpenKey(root, uninstall, 0, winreg.KEY_READ | view)
            except OSError:
                continue
            with parent:
                index = 0
                while index < 2048:
                    try:
                        child_name = winreg.EnumKey(parent, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        with winreg.OpenKey(parent, child_name) as child:
                            display_name = str(winreg.QueryValueEx(child, "DisplayName")[0])
                            if "5e" not in display_name.casefold():
                                continue
                            try:
                                location = str(winreg.QueryValueEx(child, "InstallLocation")[0]).strip()
                            except OSError:
                                location = ""
                            if location:
                                result.append(Path(location) / "5EClient.exe")
                            try:
                                icon = _display_icon_path(winreg.QueryValueEx(child, "DisplayIcon")[0])
                            except OSError:
                                icon = None
                            if icon is not None:
                                result.append(icon)
                    except OSError:
                        continue
    return result


def _fivee_executable_candidates() -> Iterable[tuple[Path, str]]:
    explicit = os.getenv("CS_SCOUT_5E_EXE", "").strip()
    if explicit:
        yield Path(os.path.expandvars(os.path.expanduser(explicit))), "environment"
    saved = _load_saved_5e_executable()
    if saved is not None:
        yield saved, "saved"
    for path in _running_5e_executable_paths():
        yield path, "running_process"
    for path in _registry_5e_executable_paths():
        yield path, "registry"
    for env_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        root = os.getenv(env_name, "").strip()
        if not root:
            continue
        for relative in (
            ("5EClient", "5EClient.exe"),
            ("5EPlay", "5EClient.exe"),
            ("5E对战平台", "5EClient.exe"),
            ("5EClient.exe",),
        ):
            yield Path(root).joinpath(*relative), "default"
    yield Path(r"C:\Program Files\5EClient\5EClient.exe"), "default"


def locate_5e_executable() -> dict[str, object]:
    seen: set[str] = set()
    for candidate, source in _fivee_executable_candidates():
        try:
            resolved = candidate.expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        key = str(resolved).casefold()
        if key in seen:
            continue
        seen.add(key)
        if resolved.is_file() and resolved.name.casefold() == "5eclient.exe":
            return {
                "found": True,
                "path": str(resolved),
                "source": source,
                "message": "已找到 5E 客户端",
            }
    return {
        "found": False,
        "path": "",
        "source": "",
        "message": "未找到 5E 客户端，请选择 5EClient.exe",
    }


def find_5e_executable() -> str:
    """Return a local 5E executable from portable discovery sources."""
    result = locate_5e_executable()
    return str(result["path"]) if result["found"] else ""


def _fivee_running_via_powershell() -> bool | None:
    script = (
        "$p=@(Get-Process -Name 5EClient -ErrorAction SilentlyContinue);"
        "if($p.Count -gt 0){exit 0}else{exit 3}"
    )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-Command", script,
            ],
            capture_output=True,
            timeout=8,
            check=False,
            creationflags=creation_flags,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode == 0:
        return True
    if completed.returncode == 3:
        return False
    return None


def is_5e_running() -> bool | None:
    if sys.platform != "win32":
        return False
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            ["tasklist.exe", "/FI", "IMAGENAME eq 5EClient.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            check=False,
            creationflags=creation_flags,
        )
    except (OSError, subprocess.SubprocessError):
        return _fivee_running_via_powershell()
    if completed.returncode != 0:
        return _fivee_running_via_powershell()
    try:
        rows = csv.reader(completed.stdout.splitlines())
        return any(row and row[0].casefold() == "5eclient.exe" for row in rows)
    except csv.Error:
        if "5eclient.exe" in completed.stdout.casefold():
            return True
        return _fivee_running_via_powershell()


def _process_name_via_powershell(pid: str) -> str:
    if not pid.isdigit():
        return ""
    script = (
        f"$p=Get-Process -Id {pid} -ErrorAction SilentlyContinue;"
        "if($null -ne $p){[Console]::Write([string]$p.ProcessName)}"
    )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-Command", script,
            ],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=8,
            check=False,
            creationflags=creation_flags,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return completed.stdout.strip() if completed.returncode == 0 else ""


def cdp_listener_is_5e(port: int) -> bool:
    """Confirm that the loopback CDP listener is owned by 5EClient.exe."""
    if sys.platform != "win32":
        return False
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            ["netstat.exe", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            check=False,
            creationflags=creation_flags,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if completed.returncode != 0:
        return False

    listener_pids: set[str] = set()
    expected_endpoints = {f"127.0.0.1:{port}", f"[::1]:{port}"}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].casefold() != "tcp":
            continue
        if parts[1] not in expected_endpoints or parts[-2].casefold() != "listening":
            continue
        if parts[-1].isdigit():
            listener_pids.add(parts[-1])
    if not listener_pids:
        return False

    for pid in listener_pids:
        try:
            process = subprocess.run(
                ["tasklist.exe", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=5,
                check=False,
                creationflags=creation_flags,
            )
            rows = list(csv.reader(process.stdout.splitlines()))
        except (OSError, subprocess.SubprocessError, csv.Error):
            rows = []
        if any(row and row[0].casefold() == "5eclient.exe" for row in rows):
            return True
        if _process_name_via_powershell(pid).casefold() == "5eclient":
            return True
    return False


def _official_5e_signature(executable: str) -> bool:
    """Require a valid signature from the current official 5E publisher."""
    if sys.platform != "win32":
        return False
    encoded_path = base64.b64encode(executable.encode("utf-8")).decode("ascii")
    script = (
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new();"
        f"$p=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded_path}'));"
        "$s=Get-AuthenticodeSignature -LiteralPath $p;"
        "[PSCustomObject]@{Status=[string]$s.Status;"
        "Subject=[string]$s.SignerCertificate.Subject}|ConvertTo-Json -Compress"
    )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-Command", script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            creationflags=creation_flags,
        )
        signature = json.loads(completed.stdout.strip())
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return False
    subject = str(signature.get("Subject") or "").casefold()
    return (
        completed.returncode == 0
        and str(signature.get("Status") or "").casefold() == "valid"
        and ("杭州乐于战网络科技有限公司" in subject or "leyuzhan" in subject)
    )


def _show_5e_executable_picker() -> Path | None:
    if sys.platform != "win32":
        return None
    script = (
        "$OutputEncoding=[Text.UTF8Encoding]::new($false);"
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$owner=New-Object System.Windows.Forms.Form;"
        "$owner.TopMost=$true;$owner.ShowInTaskbar=$false;$owner.Opacity=0;"
        "$dialog=New-Object System.Windows.Forms.OpenFileDialog;"
        "$dialog.Title='选择 5EClient.exe';"
        "$dialog.Filter='5E 客户端 (5EClient.exe)|5EClient.exe';"
        "$dialog.CheckFileExists=$true;$dialog.Multiselect=$false;"
        "$result=$dialog.ShowDialog($owner);$owner.Dispose();"
        "if($result -eq [System.Windows.Forms.DialogResult]::OK){"
        "[Console]::Out.Write($dialog.FileName)}"
    )
    try:
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-Command", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = completed.stdout.strip()
    return Path(value).resolve() if completed.returncode == 0 and value else None


def configure_5e_executable(selected: str | os.PathLike[str]) -> dict[str, object]:
    try:
        path = Path(selected).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return {
            "ready": False,
            "code": "invalid_path",
            "message": "选择的 5E 程序不存在",
            "path": "",
        }
    if not path.is_file() or path.name.casefold() != "5eclient.exe":
        return {
            "ready": False,
            "code": "wrong_file",
            "message": "请选择官方 5EClient.exe",
            "path": str(path),
        }
    if not _official_5e_signature(str(path)):
        return {
            "ready": False,
            "code": "invalid_signature",
            "message": "所选程序未通过 5E 官方签名验证",
            "path": str(path),
        }
    _save_5e_executable(path)
    return {
        "ready": True,
        "code": "ready",
        "message": "已记住 5E 客户端位置",
        "path": str(path),
    }


def choose_5e_executable() -> dict[str, object]:
    selected = _show_5e_executable_picker()
    if selected is None:
        located = locate_5e_executable()
        return {"selected": False, "cancelled": True, "executable": located}
    result = configure_5e_executable(selected)
    return {
        "selected": bool(result["ready"]),
        "cancelled": False,
        "executable": result,
    }


def _loopback_port_in_use(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.25)
            return probe.connect_ex(("127.0.0.1", int(port))) == 0
    except (OSError, TypeError, ValueError):
        return False


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _run_elevated_powershell(script: str, working_dir: Path) -> None:
    """Run a hidden elevated PowerShell helper script via ShellExecuteW."""
    import ctypes

    encoded_script = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    powershell = str(
        Path(os.getenv("WINDIR", r"C:\Windows"))
        / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )
    shell_execute = ctypes.windll.shell32.ShellExecuteW
    shell_execute.restype = ctypes.c_void_p
    result = shell_execute(
        None,
        "runas",
        powershell,
        subprocess.list2cmdline([
            "-NoLogo", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
            "-EncodedCommand", encoded_script,
        ]),
        str(working_dir),
        0,
    )
    result_code = int(result or 0)
    if result_code <= 32:
        raise OSError(result_code, "Windows did not start 5E with elevation")


def launch_5e_with_cdp(
    executable: str, port: int, *, restart: bool = False
) -> None:
    """Start or restart the official client with loopback-only CDP."""
    path = Path(executable).resolve(strict=True)
    if path.name.casefold() != "5eclient.exe":
        raise ValueError("invalid 5E executable")
    if not _official_5e_signature(str(path)):
        raise PermissionError("5E executable does not have the expected official signature")
    arguments = [
        f"--remote-debugging-port={int(port)}",
        "--remote-debugging-address=127.0.0.1",
    ]
    launch_data = base64.b64encode(json.dumps({
        "path": str(path),
        "cwd": str(path.parent),
        "arguments": subprocess.list2cmdline(arguments),
    }).encode("utf-8")).decode("ascii")
    start_block = (
        f"$d=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{launch_data}'))|ConvertFrom-Json;"
        "$p=New-Object Diagnostics.ProcessStartInfo;"
        "$p.FileName=$d.path;$p.WorkingDirectory=$d.cwd;$p.Arguments=$d.arguments;"
        "$p.UseShellExecute=$false;$p.CreateNoWindow=$true;"
        "$p.RedirectStandardOutput=$true;$p.RedirectStandardError=$true;"
        "$c=[Diagnostics.Process]::Start($p);"
        "$c.BeginOutputReadLine();$c.BeginErrorReadLine();$c.WaitForExit()"
    )
    if restart and sys.platform == "win32":
        restart_script = (
            "$ErrorActionPreference='Stop';"
            "$procs=@(Get-Process -Name 5EClient -ErrorAction SilentlyContinue);"
            "foreach($proc in $procs){try{$null=$proc.CloseMainWindow()}catch{}};"
            "$deadline=(Get-Date).AddSeconds(3);"
            "while((Get-Date) -lt $deadline){"
            "if(@(Get-Process -Name 5EClient -ErrorAction SilentlyContinue).Count -eq 0){break};"
            "Start-Sleep -Milliseconds 150"
            "};"
            "if(@(Get-Process -Name 5EClient -ErrorAction SilentlyContinue).Count -gt 0){"
            "Stop-Process -Name 5EClient -Force -ErrorAction SilentlyContinue;"
            "$deadline=(Get-Date).AddSeconds(5);"
            "while((Get-Date) -lt $deadline){"
            "if(@(Get-Process -Name 5EClient -ErrorAction SilentlyContinue).Count -eq 0){break};"
            "Start-Sleep -Milliseconds 150"
            "}"
            "};"
            + start_block
        )
        _run_elevated_powershell(restart_script, path.parent)
        return

    try:
        subprocess.Popen(
            [str(path), *arguments],
            cwd=str(path.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        return
    except OSError as exc:
        if sys.platform != "win32" or getattr(exc, "winerror", None) != 740:
            raise

    # Current 5E releases request elevation in their application manifest.
    # Launch through a hidden elevated PowerShell helper which drains the child
    # stdout/stderr.  Direct ShellExecute inheritance lets 5E print its bearer
    # token into the CS-Scout console, which is both noisy and unsafe to share.
    _run_elevated_powershell("$ErrorActionPreference='Stop';" + start_block, path.parent)


def _matching_roster_uuid_in_page(ws_url: str, roster: list[str], websocket_module) -> str:
    """Ask the page to return only a roster UUID match, never its storage."""
    expression = """
(() => {
  const roster = %s;
  const chunks = [];
  try { chunks.push(String(document.cookie || "")); } catch (_) {}
  for (const storageName of ["localStorage", "sessionStorage"]) {
    try {
      const storage = globalThis[storageName];
      for (let index = 0; index < storage.length; index += 1) {
        const key = storage.key(index);
        chunks.push(String(key || ""), String(storage.getItem(key) || ""));
      }
    } catch (_) {}
  }
  const haystack = chunks.join("\n");
  const matches = roster.filter(value => haystack.includes(value));
  return matches.length === 1 ? matches[0] : "";
})()
""" % json.dumps(roster, ensure_ascii=True)
    connection = None
    try:
        connection = websocket_module.create_connection(
            ws_url, timeout=4, suppress_origin=True
        )
        message_id = 9017
        connection.send(json.dumps({
            "id": message_id,
            "method": "Runtime.evaluate",
            "params": {"expression": expression, "returnByValue": True},
        }))
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            message = json.loads(connection.recv())
            if message.get("id") != message_id:
                continue
            value = (
                message.get("result", {})
                .get("result", {})
                .get("value", "")
            )
            return value if value in roster else ""
    except Exception:
        return ""
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass
    return ""


class FiveEAutoScoutService:
    """Thread-safe 5E detector with an explicit confirmation state."""

    _BUSY_PHASES = frozenset({"queued", "analyzing"})

    def __init__(
        self,
        *,
        max_demos: int = 6,
        mode: str = "normal",
        window_start_s: float = 0.0,
        window_end_s: float | None = None,
        cdp_port: int | None = None,
        auto_launch: bool | None = None,
        auto_analyze: bool | None = None,
        on_auto_analyze=None,
        enrich_stats: bool = True,
        http_session=None,
        websocket_module=None,
        capture_responses: bool | None = None,
    ):
        self.max_demos = max(1, min(10, int(max_demos)))
        self.mode = mode if mode in {"normal", "fast"} else "normal"
        self.window_start_s, self.window_end_s = config.normalize_time_window(
            window_start_s, window_end_s
        )
        self.cdp_port = cdp_port or _port_from_environment()
        if auto_launch is None:
            auto_launch = os.getenv("CS_SCOUT_5E_AUTO_LAUNCH", "0").strip().casefold() in {
                "1", "true", "yes", "on",
            }
        self.auto_launch = bool(auto_launch)
        if auto_analyze is None:
            auto_analyze = _auto_analyze_from_environment()
        self.auto_analyze = bool(auto_analyze)
        self._on_auto_analyze = on_auto_analyze
        self.enrich_stats = bool(enrich_stats)
        self._http_injected = http_session is not None
        self._http = http_session or requests.Session()
        self._http_lock = threading.Lock()
        self._websocket_module = websocket_module
        if capture_responses is None:
            capture_responses = _capture_enabled_from_environment()
        self.capture_responses = bool(capture_responses)
        self._capture = (
            fivee_capture.ResponseCapture() if self.capture_responses else None
        )
        self._capture_lock = threading.Lock()
        self._capture_stats: dict[str, int] = {}
        self._capture_ingested_count = 0
        self._aggregator = fivee_prep.FiveEMatchAggregator()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._target_threads: dict[str, threading.Thread] = {}
        self._connections: set[object] = set()
        self._connected_target_ids: set[str] = set()
        self._processing_ids: set[str] = set()
        self._seen_ids: list[str] = []
        self._auto_triggered_ids: list[str] = []
        self._active_match_id = ""
        self._active_match_started = 0.0
        self._active_target_ws_url = ""
        self._pending_match: dict | None = None
        self._next_match_retry = 0.0
        self._targets_first_seen = 0.0
        self._launched_by_scout = False
        self._launch_requested = False
        self._launch_is_restart = False
        self._launch_started_at = 0.0
        self._last_launch_failed = False
        self._launch_failure: dict[str, object] | None = None
        self._next_launch_attempt = 0.0
        self._client_was_running = False
        self._waiting_for_client_exit = False
        self._exit_relaunches = 0
        self._last_cdp_owned = False
        self._candidate_teams: dict[str, list[dict]] = {}
        self._resolved_teams: dict[str, list[dict]] = {}
        self._resolved_rooms: dict[str, list[list[str]]] = {}
        self._resolved_own_team: str | None = None
        self._state = {
            "platform": "fivee",
            "phase": "standby" if not self.auto_launch else "connecting",
            "message": "正在检测 5E 客户端…" if not self.auto_launch else "正在连接 5E 自动侦察…",
            "auto_available": False,
            "manual_fallback": False,
            "client_running": False,
            "launched_by_scout": False,
            "connection_code": "initializing",
            "last_error": "",
            "needs_executable": False,
            "executable_found": False,
            "executable_path": "",
            "cdp_listening": False,
            "cdp_port": self.cdp_port,
            "max_demos": self.max_demos,
            "mode": self.mode,
            "window_start_s": self.window_start_s,
            "window_end_s": self.window_end_s,
            "auto_analyze": self.auto_analyze,
            "map": None,
            "needs_map": False,
            "current_match_id": None,
            "roster_count": 0,
            "self_player": None,
            "identity_confirmed": False,
            "identity_source": None,
            "targets": [],
            "team_options": [],
            "prep": None,
            "analysis_active": False,
            "analysis_id": None,
            "updated_at": time.time(),
        }
        if self._capture is not None:
            self._capture_stats = self._capture.stats()
            self._state["capture"] = dict(self._capture_stats)
            self._state["captured_payloads"] = []

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            snapshot = deepcopy(self._state)
            snapshot["monitor_running"] = bool(
                self._thread and self._thread.is_alive()
            )
            return snapshot

    def _update(self, **changes) -> None:
        with self._lock:
            self._state.update(changes)
            self._state["updated_at"] = time.time()

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._supervisor_loop,
                name="fivee-cdp-supervisor",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            connections = list(self._connections)
        for connection in connections:
            try:
                connection.close()
            except Exception:
                pass

    def _record_launch_failure(
        self,
        *,
        connection_code: str,
        message: str,
        last_error: str,
        needs_executable: bool = False,
        extra: dict[str, object] | None = None,
    ) -> dict[str, object]:
        failure: dict[str, object] = {
            "connection_code": connection_code,
            "message": message,
            "last_error": last_error,
            "needs_executable": bool(needs_executable),
        }
        if extra:
            failure.update(extra)
        self._last_launch_failed = True
        self._launch_failure = failure
        self._launched_by_scout = False
        self._launch_started_at = 0.0
        self._next_launch_attempt = 0.0
        return failure

    def _clear_launch_failure(self) -> None:
        self._last_launch_failed = False
        self._launch_failure = None

    def _publish_recorded_launch_failure(
        self,
        *,
        phase: str,
        manual_fallback: bool,
        client_running: bool,
        default_failure: dict[str, object],
    ) -> None:
        failure = self._launch_failure or default_failure
        extra = {
            key: value for key, value in failure.items()
            if key not in {
                "connection_code", "message", "last_error", "needs_executable",
            }
        }
        self._connection_state(
            phase=phase,
            message=str(failure["message"]),
            connection_code=str(failure["connection_code"]),
            last_error=str(failure["last_error"]),
            auto_available=False,
            manual_fallback=manual_fallback,
            client_running=client_running,
            cdp_listening=False,
            launched_by_scout=False,
            needs_executable=bool(failure.get("needs_executable", False)),
            **extra,
        )

    def _record_and_publish_standby_timeout(self, *, client_running: bool) -> None:
        failure = self._record_launch_failure(
            connection_code="launch_timeout",
            message=(
                "5E 在 30 秒内未能开启监听，请重试"
                if client_running
                else "5E 在 30 秒内未能启动，请重试"
            ),
            last_error=(
                "5E did not open CDP within 30 seconds"
                if client_running
                else "5E did not start within 30 seconds"
            ),
            needs_executable=False,
        )
        self._launch_requested = False
        self._launch_is_restart = False
        self._publish_recorded_launch_failure(
            phase="standby",
            manual_fallback=False,
            client_running=client_running,
            default_failure=failure,
        )

    def configure(
        self,
        *,
        max_demos: int,
        mode: str,
        auto_analyze: bool | None = None,
        window_start_s: float | None = None,
        window_end_s: float | None = None,
        retry_launch: bool = True,
    ) -> dict[str, object]:
        max_demos = max(1, min(10, int(max_demos)))
        if mode not in {"normal", "fast"}:
            raise ValueError("mode must be 'normal' or 'fast'")
        window_supplied = window_start_s is not None or window_end_s is not None
        next_window = None
        if window_supplied:
            next_window = config.normalize_time_window(
                self.window_start_s if window_start_s is None else window_start_s,
                self.window_end_s if window_end_s is None else window_end_s,
            )
        with self._lock:
            busy = self._state.get("phase") in self._BUSY_PHASES
            if not busy:
                self.max_demos = max_demos
                self.mode = mode
                self._state["max_demos"] = max_demos
                self._state["mode"] = mode
                if auto_analyze is not None:
                    self.auto_analyze = bool(auto_analyze)
                    self._state["auto_analyze"] = self.auto_analyze
                if next_window is not None:
                    self.window_start_s, self.window_end_s = next_window
                    self._state["window_start_s"] = self.window_start_s
                    self._state["window_end_s"] = self.window_end_s
                self._state["updated_at"] = time.time()
                if self.auto_launch and retry_launch and self._state.get("phase") in {"manual", "connecting"}:
                    self._clear_launch_failure()
                    self._next_launch_attempt = 0.0
                    self._waiting_for_client_exit = False
                    self._exit_relaunches = 0
                    if not self._state.get("client_running"):
                        self._launched_by_scout = False
                        self._launch_started_at = 0.0
                        if self._state.get("phase") == "manual":
                            self._state.update({
                                "phase": "connecting",
                                "message": "正在尝试启动 5E…",
                                "connection_code": "retrying_launch",
                                "last_error": "",
                                "manual_fallback": False,
                                "needs_executable": False,
                                "launched_by_scout": False,
                            })
            result: dict[str, object] = {
                "max_demos": self.max_demos,
                "mode": self.mode,
                "busy": busy,
            }
            if auto_analyze is not None:
                result["auto_analyze"] = self.auto_analyze
            if window_supplied:
                result["window_start_s"] = self.window_start_s
                result["window_end_s"] = self.window_end_s
            return result

    def choose_executable(self) -> dict[str, object]:
        selected = choose_5e_executable()
        executable = selected.get("executable", {})
        if selected.get("selected") and executable.get("ready"):
            exe_path = str(executable.get("path") or "")
            running = False if self.auto_launch else (is_5e_running() is True)
            with self._lock:
                self._launched_by_scout = False
                self._launch_requested = False
                self._launch_is_restart = False
                self._launch_started_at = 0.0
                self._clear_launch_failure()
                self._next_launch_attempt = 0.0
                self._waiting_for_client_exit = False
                self._exit_relaunches = 0
                if self.auto_launch:
                    self._state.update({
                        "phase": "connecting",
                        "message": "已选择 5E，正在准备自动启动…",
                        "connection_code": "executable_selected",
                        "last_error": "",
                        "needs_executable": False,
                        "executable_found": True,
                        "executable_path": exe_path,
                        "manual_fallback": False,
                        "updated_at": time.time(),
                    })
                elif running:
                    self._client_was_running = True
                    self._state.update({
                        "phase": "standby",
                        "message": "5E 未开启监听，请点击重启 5E",
                        "connection_code": "client_running_without_cdp",
                        "last_error": "",
                        "auto_available": False,
                        "client_running": True,
                        "cdp_listening": False,
                        "launched_by_scout": False,
                        "needs_executable": False,
                        "executable_found": True,
                        "executable_path": exe_path,
                        "manual_fallback": False,
                        "updated_at": time.time(),
                    })
                else:
                    self._client_was_running = False
                    self._state.update({
                        "phase": "standby",
                        "message": "5E 未启动，请点击打开 5E",
                        "connection_code": "client_not_running",
                        "last_error": "",
                        "auto_available": False,
                        "client_running": False,
                        "cdp_listening": False,
                        "launched_by_scout": False,
                        "needs_executable": False,
                        "executable_found": True,
                        "executable_path": exe_path,
                        "manual_fallback": False,
                        "updated_at": time.time(),
                    })
        elif not selected.get("cancelled"):
            msg = str(executable.get("message") or "所选 5E 程序不可用")
            code = str(executable.get("code") or "invalid_executable")
            with self._lock:
                self._record_launch_failure(
                    connection_code=code,
                    message=msg,
                    last_error=str(executable.get("message") or "invalid executable"),
                    needs_executable=True,
                    extra={"executable_found": False},
                )
            self._connection_state(
                phase="standby" if not self.auto_launch else "manual",
                message=msg,
                connection_code=code,
                last_error=str(executable.get("message") or "invalid executable"),
                needs_executable=True,
                executable_found=False,
                manual_fallback=bool(self.auto_launch),
            )
        return selected

    def request_client_launch(self, *, restart: bool = False) -> dict[str, object]:
        """Explicitly launch or restart 5EClient.exe with loopback CDP enabled."""
        with self._lock:
            if self._state.get("phase") in self._BUSY_PHASES:
                return {
                    "accepted": False,
                    "code": "busy",
                    "message": "分析进行中，请稍后再操作 5E",
                }
            was_running = bool(self._state.get("client_running"))

        located = locate_5e_executable()
        if not located.get("found"):
            message = str(located.get("message") or "未找到 5E 客户端，请选择 5EClient.exe")
            with self._lock:
                self._launch_requested = False
                self._launch_is_restart = False
                self._record_launch_failure(
                    connection_code="executable_not_found",
                    message=message,
                    last_error="5EClient.exe was not found",
                    needs_executable=True,
                    extra={"executable_found": False, "executable_path": ""},
                )
            self._connection_state(
                phase="standby" if not self.auto_launch else "manual",
                message=message,
                connection_code="executable_not_found",
                last_error="5EClient.exe was not found",
                auto_available=False,
                manual_fallback=bool(self.auto_launch),
                cdp_listening=False,
                launched_by_scout=False,
                needs_executable=True,
                executable_found=False,
                executable_path="",
            )
            return {
                "accepted": False,
                "code": "executable_not_found",
                "needs_executable": True,
                "message": message,
            }

        executable = str(located["path"])
        if _loopback_port_in_use(self.cdp_port) and not cdp_listener_is_5e(self.cdp_port):
            previous_port = self.cdp_port
            new_port = _free_loopback_port()
            with self._lock:
                self.cdp_port = new_port
                self._state["cdp_port"] = new_port
            log.info("5E CDP port %s was occupied; selected %s", previous_port, new_port)

        try:
            launch_5e_with_cdp(executable, self.cdp_port, restart=restart)
        except Exception as exc:
            log.exception("Could not %s 5E with loopback CDP", "restart" if restart else "launch")
            if isinstance(exc, PermissionError):
                code = "invalid_signature"
                message = "5E 客户端未通过官方签名验证，请重新选择 5E"
                last_error = type(exc).__name__
                needs_executable = True
                executable_found = False
            elif isinstance(exc, OSError) and getattr(exc, "errno", None) in {5, 1223}:
                code = "launch_cancelled"
                message = "未确认 5E 管理员权限，请重试"
                last_error = "Windows elevation prompt was declined"
                needs_executable = False
                executable_found = True
            else:
                code = "relaunch_failed" if restart else "launch_failed"
                message = "无法重启 5E，请重试" if restart else "无法启动 5E，请重试"
                last_error = type(exc).__name__
                needs_executable = False
                executable_found = True

            with self._lock:
                self._launch_requested = False
                self._launch_is_restart = False
                if restart or was_running:
                    self._client_was_running = True
                self._record_launch_failure(
                    connection_code=code,
                    message=message,
                    last_error=last_error,
                    needs_executable=needs_executable,
                    extra={
                        "executable_found": executable_found,
                        "executable_path": executable,
                    },
                )
            self._connection_state(
                phase="standby",
                message=message,
                connection_code=code,
                last_error=last_error,
                auto_available=False,
                manual_fallback=False,
                cdp_listening=False,
                launched_by_scout=False,
                needs_executable=needs_executable,
                executable_found=executable_found,
                executable_path=executable,
            )
            response: dict[str, object] = {
                "accepted": False,
                "code": code,
                "message": message,
            }
            if needs_executable:
                response["needs_executable"] = True
            return response

        now = time.monotonic()
        action = "restart" if restart else "launch"
        code = "restarting" if restart else "launching"
        message = (
            "正在重启 5E，请确认 Windows 权限提示…"
            if restart
            else "正在启动 5E，请确认 Windows 权限提示…"
        )
        with self._lock:
            self._launched_by_scout = True
            self._launch_requested = True
            self._launch_is_restart = bool(restart)
            self._launch_started_at = now
            self._clear_launch_failure()
            self._next_launch_attempt = 0.0
        self._connection_state(
            phase="connecting",
            message=message,
            connection_code=code,
            last_error="",
            auto_available=False,
            manual_fallback=False,
            cdp_listening=False,
            launched_by_scout=True,
            needs_executable=False,
            executable_found=True,
            executable_path=executable,
            cdp_port=self.cdp_port,
        )
        self.start()
        return {
            "accepted": True,
            "action": action,
            "code": code,
            "cdp_port": self.cdp_port,
            "message": message,
        }

    def select_own_team(self, team_id: str) -> dict[str, object]:
        trigger_match_id = ""
        trigger_map = ""
        with self._lock:
            accepted = (
                self._state.get("phase") == "awaiting_team_selection"
                and team_id in self._candidate_teams
            )
            if accepted:
                opponent_id = "t2" if team_id == "t1" else "t1"
                targets = deepcopy(self._candidate_teams[opponent_id])
                self._resolved_teams = deepcopy(self._candidate_teams)
                self._resolved_own_team = team_id
                trigger_match_id = str(self._state.get("current_match_id") or "")
                trigger_map = str(self._state.get("map") or "")
                self._state.update({
                    "phase": "awaiting_confirmation",
                    "message": f"已识别 {len(targets)} 名对手，请确认后开始分析",
                    "self_player": None,
                    "identity_confirmed": True,
                    "identity_source": "user_team_selection",
                    "targets": targets,
                    "team_options": [],
                    "updated_at": time.time(),
                })
            result = {
                "accepted": accepted,
                "phase": str(self._state.get("phase", "connecting")),
            }
        if accepted:
            self._refresh_prep_panel()
            self._maybe_trigger_auto_analyze(trigger_match_id, trigger_map)
        return result

    def analysis_payload(
        self,
        *,
        map_override: str = "",
        target_usernames: Iterable[str] | None = None,
    ) -> dict[str, object] | None:
        with self._lock:
            if self._state.get("phase") != "awaiting_confirmation":
                return None
            targets = deepcopy(self._state.get("targets", []))
            map_name = str(self._state.get("map") or map_override or "").strip()
            if target_usernames is not None:
                raw_items = (
                    [target_usernames]
                    if isinstance(target_usernames, str)
                    else list(target_usernames)
                )
                wanted = {
                    str(item or "").strip().casefold()
                    for item in raw_items
                    if str(item or "").strip()
                }
            else:
                wanted = set()
            if wanted:
                targets = [
                    player for player in targets
                    if any(
                        str(player.get(field) or "").strip().casefold() in wanted
                        for field in ("username", "domain", "steamid")
                    )
                ]
                if not targets:
                    return None
            elif len(targets) != 5:
                return None
            if (
                not map_name
                or not all(_player_has_exact_identity(player) for player in targets)
            ):
                return None
            return {
                "usernames": [str(player.get("username") or "") for player in targets],
                "player_hints": targets,
                "map": map_name,
                "max_demos": self.max_demos,
                "mode": self.mode,
                "window_start_s": self.window_start_s,
                "window_end_s": self.window_end_s,
            }

    def apply_selected_map(self, map_name: str) -> bool:
        """Apply a user-selected or newly detected map to the active match."""
        normalized = normalize_map_name(map_name, maps.available_maps())
        if not normalized:
            return False
        with self._lock:
            match_id = str(self._state.get("current_match_id") or "")
            if not match_id:
                return False
            if self._state.get("map") == normalized and not self._state.get("needs_map"):
                return False
            self._state["map"] = normalized
            self._state["needs_map"] = False
            if self._state.get("phase") == "awaiting_confirmation":
                self._state["message"] = "已识别 5 名 5E 对手，请确认后开始分析"
            self._state["updated_at"] = time.time()
        self._refresh_prep_panel()
        return True

    def _apply_detected_map(self, match_id: str, map_name: str) -> bool:
        """Update the active match once BP completes and reveals the map."""
        normalized = normalize_map_name(map_name, maps.available_maps())
        if not normalized or not match_id:
            return False
        with self._lock:
            if str(self._state.get("current_match_id") or "") != match_id:
                return False
            if self._state.get("map") == normalized and not self._state.get("needs_map"):
                return False
            self._state["map"] = normalized
            self._state["needs_map"] = False
            if self._state.get("phase") == "awaiting_confirmation":
                self._state["message"] = "已识别 5 名 5E 对手，请确认后开始分析"
            self._state["updated_at"] = time.time()
        log.info("5E match %s map detected after BP: %s", match_id, normalized)
        self._refresh_prep_panel()
        self._maybe_trigger_auto_analyze(match_id, normalized)
        return True

    def _poll_pending_map(self) -> None:
        with self._lock:
            phase = self._state.get("phase")
            needs_map = bool(self._state.get("needs_map"))
            match_id = str(self._state.get("current_match_id") or "")
            ws_url = self._active_target_ws_url
        if (
            not needs_map
            or not match_id
            or not ws_url
            or match_id.startswith("cdp_")
            or phase not in {"awaiting_confirmation", "awaiting_team_selection"}
        ):
            return
        detected = _matching_map_in_page(ws_url, match_id, self._websocket())
        if detected:
            self._apply_detected_map(match_id, detected)

    def mark_analysis_started(self, analysis_id=None) -> None:
        self._update(
            phase="analyzing",
            message="已确认对手，正在开始 5E 分析…",
            analysis_active=True,
            analysis_id=analysis_id,
        )

    def mark_analysis_start_failed(self) -> None:
        with self._lock:
            if self._state.get("phase") == "analyzing":
                self._state.update({
                    "phase": "awaiting_confirmation",
                    "message": "分析未能启动，请重试",
                    "analysis_active": False,
                    "analysis_id": None,
                    "updated_at": time.time(),
                })

    def finish_analysis(self, *, success: bool, message: str) -> None:
        with self._lock:
            if not self._state.get("analysis_active"):
                return
            match_id = str(self._state.get("current_match_id") or "")
            if match_id and match_id not in self._seen_ids:
                self._seen_ids.append(match_id)
                self._seen_ids = self._seen_ids[-MAX_SEEN_MATCHES:]
            # Keep the resolved roster and map after every completed run. This
            # lets the user correct the map/depth/mode and analyze the same
            # opponents again, while a newly detected match can still replace
            # this retained snapshot.
            self._active_match_id = ""
            self._active_match_started = 0.0
            self._pending_match = None
            self._candidate_teams = {}
            retry_label = "可重新分析" if success else "可修改后重试"
            self._state.update({
                "phase": "awaiting_confirmation",
                "message": f"{message}；{retry_label}",
                "analysis_active": False,
                "updated_at": time.time(),
            })

    def _websocket(self):
        if self._websocket_module is None:
            import websocket
            self._websocket_module = websocket
        return self._websocket_module

    def _cdp_targets(self) -> list[dict]:
        with self._lock:
            self._last_cdp_owned = False
        with self._http_lock:
            response = self._http.get(
                f"http://127.0.0.1:{self.cdp_port}/json/list",
                timeout=2,
                proxies={"http": None, "https": None},
            )
        response.raise_for_status()
        if not cdp_listener_is_5e(self.cdp_port):
            raise RuntimeError("CDP listener is not owned by 5EClient.exe")
        with self._lock:
            self._last_cdp_owned = True
        targets = response.json()
        if not isinstance(targets, list):
            raise RuntimeError("CDP target list is not an array")
        primary = []
        fallback = []
        for target in targets:
            if not isinstance(target, dict) or target.get("type") not in {None, "page", "webview"}:
                continue
            ws_url = target.get("webSocketDebuggerUrl")
            page_url = target.get("url")
            if not isinstance(ws_url, str) or not ws_url or not isinstance(page_url, str):
                continue
            parsed = urlparse(page_url)
            host = (parsed.hostname or "").casefold()
            if parsed.scheme != "https" or not host:
                continue
            if host == "view-arena.5eplay.com":
                primary.append(target)
            elif host == "5eplay.com" or host.endswith(".5eplay.com"):
                fallback.append(target)
        return primary if primary else fallback

    def _connection_state(self, *, phase: str, message: str, **changes) -> None:
        with self._lock:
            current_phase = self._state.get("phase")
            previous = (
                str(self._state.get("phase") or ""),
                str(self._state.get("connection_code") or ""),
                str(self._state.get("message") or ""),
            )
            protected = current_phase in {
                "detected", "awaiting_team_selection", "awaiting_confirmation",
                "queued", "analyzing", "ready",
            } or (current_phase == "error" and bool(self._state.get("current_match_id")))
            self._state.update(changes)
            if not protected:
                self._state["phase"] = phase
                self._state["message"] = message
                if phase in {"connecting", "waiting", "manual", "standby"}:
                    self._state.update({
                        "current_match_id": None,
                        "roster_count": 0,
                        "self_player": None,
                        "targets": [],
                        "team_options": [],
                    })
            self._state["updated_at"] = time.time()
            current = (
                str(self._state.get("phase") or ""),
                str(self._state.get("connection_code") or ""),
                str(self._state.get("message") or ""),
            )
        if current != previous:
            log.info("5E state [%s]: %s", current[1] or current[0], current[2])

    def _supervisor_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._supervisor_iteration()
                self._prune_target_workers()
                self._expire_stale_candidate()
                self._retry_pending_match()
                self._poll_pending_map()
            except Exception as exc:
                log.exception("5E automatic scout supervisor failed")
                self._connection_state(
                    phase="manual",
                    message="5E 自动侦察发生异常，请选择程序或切换手动模式",
                    connection_code="monitor_error",
                    last_error=type(exc).__name__,
                    auto_available=False,
                    manual_fallback=True,
                )
            self._stop.wait(CDP_RETRY_SECONDS)

    def _supervisor_iteration(self) -> None:
        try:
            self._websocket()
        except ImportError:
            self._connection_state(
                phase="manual",
                message="5E 自动监听组件未安装，请切换手动模式",
                connection_code="websocket_missing",
                last_error="websocket-client is not installed",
                auto_available=False,
                manual_fallback=True,
            )
            return

        try:
            targets = self._cdp_targets()
        except Exception:
            with self._lock:
                self._last_cdp_owned = False
            targets = []

        if targets:
            now = time.monotonic()
            self._client_was_running = True
            self._waiting_for_client_exit = False
            self._exit_relaunches = 0
            self._clear_launch_failure()
            self._next_launch_attempt = 0.0
            self._launch_requested = False
            self._launch_is_restart = False
            if not self._targets_first_seen:
                self._targets_first_seen = now
            self._start_target_workers(targets)
            with self._lock:
                connected = bool(self._connected_target_ids)
            if connected:
                self._connection_state(
                    phase="waiting",
                    message="已连接 5E，等待匹配到对局…",
                    connection_code="connected",
                    last_error="",
                    auto_available=True,
                    manual_fallback=False,
                    client_running=True,
                    cdp_listening=True,
                    needs_executable=False,
                    launched_by_scout=self._launched_by_scout,
                )
            else:
                elapsed = now - self._targets_first_seen
                self._connection_state(
                    phase="manual" if elapsed >= 10 else "connecting",
                    message=(
                        "5E 页面连接失败，请重新打开 5E 或切换手动模式"
                        if elapsed >= 10 else "已找到 5E 页面，正在建立监听…"
                    ),
                    connection_code=(
                        "websocket_failed" if elapsed >= 10 else "websocket_connecting"
                    ),
                    last_error="CDP WebSocket handshake failed" if elapsed >= 10 else "",
                    auto_available=False,
                    manual_fallback=elapsed >= 10,
                    client_running=True,
                    cdp_listening=True,
                    launched_by_scout=self._launched_by_scout,
                )
            return

        self._targets_first_seen = 0.0
        with self._lock:
            listener_owned = self._last_cdp_owned
        if listener_owned:
            self._client_was_running = True
            self._waiting_for_client_exit = False
            self._exit_relaunches = 0
            self._clear_launch_failure()
            self._next_launch_attempt = 0.0
            self._launch_requested = False
            self._launch_is_restart = False
            self._connection_state(
                phase="connecting",
                message="已连接 5E，等待平台页面…",
                connection_code="listener_waiting_page",
                last_error="",
                auto_available=False,
                manual_fallback=False,
                client_running=True,
                cdp_listening=True,
                needs_executable=False,
                launched_by_scout=self._launched_by_scout,
            )
            return

        running = is_5e_running()
        now = time.monotonic()
        launch_in_flight = bool(self._launched_by_scout or self._launch_requested)
        if running is True:
            was_running = self._client_was_running
            self._client_was_running = True
            elapsed = now - self._launch_started_at if self._launch_started_at else 0.0
            if launch_in_flight and elapsed < CLIENT_LAUNCH_TIMEOUT:
                self._connection_state(
                    phase="connecting",
                    message=(
                        "正在重启 5E，请确认 Windows 权限提示…"
                        if self._launch_is_restart
                        else "5E 已启动，正在等待自动侦察端口…"
                    ),
                    connection_code="restarting" if self._launch_is_restart else "waiting_for_cdp",
                    last_error="",
                    auto_available=False,
                    manual_fallback=False,
                    client_running=True,
                    cdp_listening=False,
                    launched_by_scout=True,
                )
            elif not self.auto_launch:
                if launch_in_flight:
                    self._record_and_publish_standby_timeout(client_running=True)
                elif self._last_launch_failed and was_running:
                    self._publish_recorded_launch_failure(
                        phase="standby",
                        manual_fallback=False,
                        client_running=True,
                        default_failure={
                            "connection_code": "relaunch_failed",
                            "message": "无法重启 5E，请重试",
                            "last_error": "Relaunch failed",
                            "needs_executable": False,
                        },
                    )
                else:
                    self._clear_launch_failure()
                    self._connection_state(
                        phase="standby",
                        message="5E 未开启监听，请点击重启 5E",
                        connection_code="client_running_without_cdp",
                        last_error="5E is running without a compatible CDP listener",
                        auto_available=False,
                        manual_fallback=False,
                        client_running=True,
                        cdp_listening=False,
                        launched_by_scout=False,
                    )
            else:
                self._waiting_for_client_exit = True
                self._connection_state(
                    phase="manual",
                    message=(
                        "5E 已启动但未开放自动侦察，请完全退出 5E；CS-Scout 随后会自动启动它"
                    ),
                    connection_code="client_running_without_cdp",
                    last_error="5E is running without a compatible CDP listener",
                    auto_available=False,
                    manual_fallback=True,
                    client_running=True,
                    cdp_listening=False,
                    launched_by_scout=self._launched_by_scout,
                )
            return

        if running is None:
            self._connection_state(
                phase="standby" if not self.auto_launch else "manual",
                message=(
                    "无法确认 5E 是否正在运行，请选择程序或重试"
                    if not self.auto_launch
                    else "无法确认 5E 是否正在运行，请选择程序或切换手动模式"
                ),
                connection_code="process_check_failed",
                last_error="Could not inspect 5E process state",
                auto_available=False,
                manual_fallback=bool(self.auto_launch),
                client_running=False,
                cdp_listening=False,
            )
            return

        if not self.auto_launch:
            self._client_was_running = False
            self._waiting_for_client_exit = False
            if launch_in_flight:
                elapsed = now - self._launch_started_at if self._launch_started_at else 0.0
                if elapsed < CLIENT_LAUNCH_TIMEOUT:
                    self._connection_state(
                        phase="connecting",
                        message=(
                            "正在重启 5E，请确认 Windows 权限提示…"
                            if self._launch_is_restart
                            else "正在启动 5E，请确认 Windows 权限提示…"
                        ),
                        connection_code="restarting" if self._launch_is_restart else "launching",
                        last_error="",
                        auto_available=False,
                        manual_fallback=False,
                        client_running=False,
                        cdp_listening=False,
                        launched_by_scout=True,
                    )
                else:
                    self._record_and_publish_standby_timeout(client_running=False)
                return

            if self._last_launch_failed:
                self._publish_recorded_launch_failure(
                    phase="standby",
                    manual_fallback=False,
                    client_running=False,
                    default_failure={
                        "connection_code": "launch_failed",
                        "message": "无法启动 5E，请重试",
                        "last_error": "Launch failed",
                        "needs_executable": False,
                    },
                )
                return

            located = locate_5e_executable()
            if located["found"]:
                self._connection_state(
                    phase="standby",
                    message="5E 未启动，请点击打开 5E",
                    connection_code="client_not_running",
                    last_error="",
                    auto_available=False,
                    manual_fallback=False,
                    client_running=False,
                    cdp_listening=False,
                    launched_by_scout=False,
                    needs_executable=False,
                    executable_found=True,
                    executable_path=str(located["path"]),
                )
            else:
                self._connection_state(
                    phase="standby",
                    message="未找到 5E 客户端，请选择 5EClient.exe",
                    connection_code="executable_not_found",
                    last_error="",
                    auto_available=False,
                    manual_fallback=False,
                    client_running=False,
                    cdp_listening=False,
                    launched_by_scout=False,
                    needs_executable=True,
                    executable_found=False,
                    executable_path="",
                )
            return

        if self._client_was_running:
            previously_launched = self._launched_by_scout
            should_relaunch = self._waiting_for_client_exit or previously_launched
            self._client_was_running = False
            self._waiting_for_client_exit = False
            self._launch_started_at = 0.0
            self._launched_by_scout = False
            if should_relaunch and self._exit_relaunches < MAX_EXIT_RELAUNCHES:
                self._exit_relaunches += 1
                self._clear_launch_failure()
                self._next_launch_attempt = now + CLIENT_RELAUNCH_DELAY
            elif should_relaunch:
                self._record_launch_failure(
                    connection_code="relaunch_failed",
                    message="5E 自动重启未成功，可重试启动或切换手动模式",
                    last_error="Controlled 5E relaunch did not enable CDP",
                    needs_executable=False,
                )

        if self._last_launch_failed:
            self._publish_recorded_launch_failure(
                phase="manual",
                manual_fallback=True,
                client_running=False,
                default_failure={
                    "connection_code": "relaunch_failed",
                    "message": "5E 自动重启未成功，可重试启动或切换手动模式",
                    "last_error": "Controlled 5E relaunch did not enable CDP",
                    "needs_executable": False,
                },
            )
            return

        if self._next_launch_attempt and now < self._next_launch_attempt:
            self._connection_state(
                phase="connecting",
                message="5E 已退出，正在准备重新启动…",
                connection_code="relaunch_pending",
                last_error="",
                auto_available=False,
                manual_fallback=False,
                client_running=False,
                cdp_listening=False,
                launched_by_scout=False,
                needs_executable=False,
            )
            return

        if self._launched_by_scout and self._launch_started_at:
            elapsed = now - self._launch_started_at
            if elapsed < CLIENT_LAUNCH_TIMEOUT:
                self._connection_state(
                    phase="connecting",
                    message="正在启动 5E，请确认 Windows 权限提示…",
                    connection_code="launching",
                    last_error="",
                    auto_available=False,
                    manual_fallback=False,
                    client_running=False,
                    cdp_listening=False,
                    launched_by_scout=True,
                )
            else:
                failure = self._record_launch_failure(
                    connection_code="launch_timeout",
                    message="5E 在 30 秒内未能启动，可重试启动或切换手动模式",
                    last_error="5E did not start within 30 seconds",
                    needs_executable=False,
                )
                self._connection_state(
                    phase="manual",
                    message=str(failure["message"]),
                    connection_code=str(failure["connection_code"]),
                    last_error=str(failure["last_error"]),
                    auto_available=False,
                    manual_fallback=True,
                    client_running=False,
                    cdp_listening=False,
                    launched_by_scout=False,
                    needs_executable=False,
                )
            return

        located = locate_5e_executable()
        if not located["found"]:
            self._connection_state(
                phase="manual",
                message=str(located["message"]),
                connection_code="executable_not_found",
                last_error="5EClient.exe was not found",
                auto_available=False,
                manual_fallback=True,
                client_running=False,
                cdp_listening=False,
                needs_executable=True,
                executable_found=False,
                executable_path="",
            )
            return

        executable = str(located["path"])
        if _loopback_port_in_use(self.cdp_port) and not cdp_listener_is_5e(self.cdp_port):
            previous_port = self.cdp_port
            self.cdp_port = _free_loopback_port()
            log.info("5E CDP port %s was occupied; selected %s", previous_port, self.cdp_port)

        try:
            launch_5e_with_cdp(executable, self.cdp_port)
        except Exception as exc:
            log.exception("Could not launch 5E with loopback CDP")
            if isinstance(exc, PermissionError):
                failure = self._record_launch_failure(
                    connection_code="invalid_signature",
                    message="5E 客户端未通过官方签名验证，请重新选择 5E 或切换手动模式",
                    last_error=type(exc).__name__,
                    needs_executable=True,
                    extra={"executable_found": False, "executable_path": executable},
                )
            elif isinstance(exc, OSError) and getattr(exc, "errno", None) in {5, 1223}:
                failure = self._record_launch_failure(
                    connection_code="launch_cancelled",
                    message="未确认 5E 管理员权限，可重试启动或切换手动模式",
                    last_error="Windows elevation prompt was declined",
                    needs_executable=False,
                    extra={"executable_found": True, "executable_path": executable},
                )
            else:
                failure = self._record_launch_failure(
                    connection_code="launch_failed",
                    message="无法启动 5E，可重试启动或切换手动模式",
                    last_error=type(exc).__name__,
                    needs_executable=False,
                    extra={"executable_found": True, "executable_path": executable},
                )
            self._connection_state(
                phase="manual",
                message=str(failure["message"]),
                connection_code=str(failure["connection_code"]),
                last_error=str(failure["last_error"]),
                auto_available=False,
                manual_fallback=True,
                client_running=False,
                cdp_listening=False,
                launched_by_scout=False,
                needs_executable=bool(failure["needs_executable"]),
                executable_found=bool(failure.get("executable_found", True)),
                executable_path=str(failure.get("executable_path", executable)),
            )
            return

        self._launched_by_scout = True
        self._launch_started_at = now
        self._clear_launch_failure()
        self._next_launch_attempt = 0.0
        self._connection_state(
            phase="connecting",
            message="正在启动 5E，请确认 Windows 权限提示…",
            connection_code="launching",
            last_error="",
            auto_available=False,
            manual_fallback=False,
            client_running=False,
            cdp_listening=False,
            launched_by_scout=True,
            needs_executable=False,
            executable_found=True,
            executable_path=executable,
            cdp_port=self.cdp_port,
        )

    def _start_target_workers(self, targets: list[dict]) -> None:
        with self._lock:
            existing = dict(self._target_threads)
        for index, target in enumerate(targets):
            target_id = str(target.get("id") or target.get("targetId") or index)
            current = existing.get(target_id)
            if current and current.is_alive():
                continue
            thread = threading.Thread(
                target=self._target_loop,
                args=(target_id, target["webSocketDebuggerUrl"]),
                name=f"fivee-cdp-{target_id[:12]}",
                daemon=True,
            )
            with self._lock:
                self._target_threads[target_id] = thread
            thread.start()

    def _prune_target_workers(self) -> None:
        with self._lock:
            self._target_threads = {
                key: thread for key, thread in self._target_threads.items()
                if thread.is_alive()
            }

    def _active_roster_uuids(self) -> list[str]:
        with self._lock:
            teams = self._resolved_teams or self._candidate_teams
            uuids = [
                str(player.get("uuid") or "")
                for team_key in ("t1", "t2")
                for player in teams.get(team_key, [])
                if isinstance(player, dict) and player.get("uuid")
            ]
            if len(uuids) == 10:
                return uuids
            pending = self._pending_match
            if isinstance(pending, dict):
                return list(pending.get("team_1") or []) + list(pending.get("team_2") or [])
            return []

    def _refresh_prep_panel(self) -> None:
        with self._lock:
            teams = deepcopy(self._resolved_teams)
            rooms = deepcopy(self._resolved_rooms)
            own_team = self._resolved_own_team
            match_id = str(self._state.get("current_match_id") or "")
            map_name = str(self._state.get("map") or "")
            cdp_listening = bool(self._state.get("cdp_listening"))
        if not teams.get("t1") and not teams.get("t2"):
            return
        with self._capture_lock:
            panel = self._aggregator.build_prep_panel(
                match_id=match_id or None,
                map_name=map_name or None,
                team_1=teams.get("t1", []),
                team_2=teams.get("t2", []),
                own_team=own_team,
                team_1_rooms=rooms.get("t1"),
                team_2_rooms=rooms.get("t2"),
                fresh=cdp_listening or True,
                allowed_maps=maps.available_maps(),
            )
        with self._lock:
            if (self._state.get("current_match_id") or "") != match_id:
                return
            self._state["prep"] = panel
            if not self._state.get("map") and panel.get("map"):
                self._state["map"] = panel["map"]
                self._state["needs_map"] = False
            self._state["updated_at"] = time.time()

    def _maybe_trigger_auto_analyze(self, match_id: str, map_name: str) -> None:
        if not match_id or not map_name or self._on_auto_analyze is None:
            return
        with self._lock:
            if (
                not self.auto_analyze
                or self._state.get("phase") != "awaiting_confirmation"
                or match_id in self._auto_triggered_ids
            ):
                return
            self._auto_triggered_ids.append(match_id)
            self._auto_triggered_ids = self._auto_triggered_ids[-MAX_SEEN_MATCHES:]
        callback = self._on_auto_analyze

        def runner() -> None:
            try:
                callback(self)
            except Exception:
                log.exception("5E automatic analysis trigger failed for %s", match_id)

        threading.Thread(
            target=runner,
            name=f"fivee-auto-{match_id[:16]}",
            daemon=True,
        ).start()

    def _handle_capture_message(
        self, message: dict, connection, *, ws_url: str = ""
    ) -> None:
        capture = self._capture
        if capture is None:
            return
        fallback_matches: list[dict] = []
        captured_new = False
        active_roster = self._active_roster_uuids()
        with self._capture_lock:
            methods = capture.on_message(message)
            commands = capture.take_commands()
            stats = capture.stats()
            if (
                stats.get("ignored", 0) >= WATCHDOG_IGNORED_THRESHOLD
                and stats.get("captured", 0) == 0
            ):
                stats["watchdog_warning"] = True
            changed = bool(methods or commands or stats != self._capture_stats)
            if not changed:
                return
            payloads = None
            if stats["captured"] != self._capture_stats.get("captured", 0):
                all_payloads = capture.results()["payloads"]
                new_payloads = all_payloads[self._capture_ingested_count:]
                self._capture_ingested_count = len(all_payloads)
                payloads = all_payloads[-MAX_CAPTURED_PAYLOADS:]
                captured_new = bool(new_payloads)
                allowed = maps.available_maps()
                for item in new_payloads:
                    candidate = self._aggregator.ingest_capture(
                        item,
                        allowed_maps=allowed,
                        active_roster=active_roster,
                    )
                    if candidate is not None:
                        fallback_matches.append(candidate)
            self._capture_stats = stats
            if payloads is None:
                self._update(capture=stats)
            else:
                self._update(capture=stats, captured_payloads=payloads)
        for command in commands:
            connection.send(json.dumps(command))
        if captured_new:
            self._refresh_prep_panel()
        for candidate in fallback_matches:
            candidate["target_ws_url"] = ws_url
            self._queue_match(candidate)

    def _target_loop(self, target_id: str, ws_url: str) -> None:
        websocket_module = self._websocket()
        connection = None

        def handle_message(message: object) -> None:
            if not isinstance(message, dict):
                return
            self._handle_capture_message(message, connection, ws_url=ws_url)
            if message.get("method") != "Network.webSocketFrameReceived":
                return
            response = message.get("params", {}).get("response", {})
            opcode = response.get("opcode")
            payload_data = response.get("payloadData")
            rooms_by_id = parse_websocket_frame_rooms(opcode, payload_data)
            for match in parse_websocket_frame(
                opcode,
                payload_data,
                maps.available_maps(),
            ):
                match["target_ws_url"] = ws_url
                rooms = rooms_by_id.get(match["match_id"])
                if rooms:
                    match["team_1_rooms"] = rooms.get("t1", [])
                    match["team_2_rooms"] = rooms.get("t2", [])
                self._queue_match(match)

        try:
            connection = websocket_module.create_connection(
                ws_url, timeout=5, suppress_origin=True
            )
            with self._lock:
                self._connections.add(connection)
            connection.send(json.dumps({"id": 1, "method": "Network.enable", "params": {}}))
            connection.settimeout(1)
            enabled = False
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not self._stop.is_set():
                try:
                    raw = connection.recv()
                except websocket_module.WebSocketTimeoutException:
                    continue
                message = json.loads(raw)
                if message.get("id") == 1:
                    if message.get("error"):
                        raise RuntimeError("5E CDP rejected Network.enable")
                    enabled = True
                    break
                handle_message(message)
            if not enabled:
                raise RuntimeError("5E CDP did not confirm Network.enable")
            with self._lock:
                self._connected_target_ids.add(target_id)
                self._active_target_ws_url = ws_url
            self._connection_state(
                phase="waiting",
                message="已连接 5E，等待匹配到对局…",
                connection_code="connected",
                last_error="",
                auto_available=True,
                manual_fallback=False,
                client_running=True,
                cdp_listening=True,
                needs_executable=False,
                launched_by_scout=self._launched_by_scout,
            )
            while not self._stop.is_set():
                try:
                    raw = connection.recv()
                except websocket_module.WebSocketTimeoutException:
                    continue
                if not raw:
                    break
                try:
                    message = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    continue
                handle_message(message)
        except Exception as exc:
            if not self._stop.is_set():
                log.info("5E CDP target disconnected: %s", type(exc).__name__)
        finally:
            if connection is not None:
                with self._lock:
                    self._connections.discard(connection)
                    self._connected_target_ids.discard(target_id)
                try:
                    connection.close()
                except Exception:
                    pass

    def _queue_match(self, match: dict) -> None:
        match_id = match["match_id"]
        now = time.monotonic()
        late_map = ""
        with self._lock:
            if match.get("target_ws_url"):
                self._active_target_ws_url = str(match["target_ws_url"])
            if match_id in self._seen_ids or match_id in self._processing_ids:
                return
            if self._state.get("phase") in self._BUSY_PHASES:
                return
            if self._active_match_id and self._active_match_id != match_id:
                return
            if (
                self._active_match_id == match_id
                and self._state.get("phase") in {
                    "detected", "awaiting_team_selection", "awaiting_confirmation",
                }
            ):
                if match.get("map") and not self._state.get("map"):
                    late_map = str(match["map"])
                else:
                    return
            if not late_map:
                if not self._active_match_id:
                    self._active_match_id = match_id
                    self._active_match_started = now
                self._pending_match = deepcopy(match)
                self._processing_ids.add(match_id)
        if late_map:
            self._apply_detected_map(match_id, late_map)
            return
        threading.Thread(
            target=self._resolve_match,
            args=(match,),
            name=f"fivee-match-{match_id[:16]}",
            daemon=True,
        ).start()

    def _retry_pending_match(self) -> None:
        with self._lock:
            match = deepcopy(self._pending_match)
            retry_at = self._next_match_retry
            processing = bool(match and match.get("match_id") in self._processing_ids)
        if match and not processing and time.monotonic() >= retry_at:
            self._queue_match(match)

    def _expire_stale_candidate(self) -> None:
        with self._lock:
            if (
                not self._active_match_id
                or self._state.get("analysis_active")
                or self._active_match_id in self._processing_ids
                or time.monotonic() - self._active_match_started < MATCH_CANDIDATE_TTL
            ):
                return
            self._active_match_id = ""
            self._active_match_started = 0.0
            self._pending_match = None
            self._next_match_retry = 0.0
            self._candidate_teams = {}
            self._resolved_teams = {}
            self._resolved_rooms = {}
            self._resolved_own_team = None
            self._state.update({
                "phase": "waiting",
                "message": "上一场候选对局已过期，正在等待新的 5E 匹配…",
                "current_match_id": None,
                "map": None,
                "needs_map": False,
                "roster_count": 0,
                "self_player": None,
                "identity_confirmed": False,
                "identity_source": None,
                "targets": [],
                "team_options": [],
                "prep": None,
                "analysis_active": False,
                "analysis_id": None,
                "updated_at": time.time(),
            })

    def _fetch_user_info(self, roster: list[str]) -> tuple[dict[str, dict], dict]:
        with self._http_lock:
            response = self._http.post(
                PLATFORM_USER_INFO_URL,
                json={"uuids": roster},
                headers={
                    "User-Agent": api_client.HEADERS["User-Agent"],
                    "Content-Type": "application/json",
                },
                timeout=15,
            )
        response.raise_for_status()
        payload = response.json()
        raw_data = payload.get("data") if isinstance(payload, dict) else None
        return (
            _players_from_user_info(payload, roster),
            raw_data if isinstance(raw_data, dict) else {},
        )

    def _fetch_gate_batch(self, url: str, body: dict) -> dict:
        headers = {
            "User-Agent": api_client.HEADERS["User-Agent"],
            "Content-Type": "application/json",
            "Referer": GATE_REFERER,
        }
        try:
            with self._http_lock:
                post = getattr(self._http, "post", None)
                if not callable(post):
                    return {}
                response = post(url, json=body, headers=headers, timeout=6)
            response.raise_for_status()
            payload = response.json()
        except Exception:
            return {}
        if not isinstance(payload, dict) or payload.get("code") != 0:
            return {}
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    def _fetch_gate_recent_matches(self, uuid: str) -> list[dict]:
        quoted = requests.utils.quote(uuid, safe="")
        url = f"{GATE_MATCH_LIST_URL}?uuid={quoted}&page=1&limit=10&match_type=-1&cs_type=0"
        headers = {
            "User-Agent": api_client.HEADERS["User-Agent"],
            "Referer": GATE_REFERER,
        }
        try:
            if self._http_injected:
                with self._http_lock:
                    get = getattr(self._http, "get", None)
                    if not callable(get):
                        return []
                    response = get(url, headers=headers, timeout=5)
            else:
                response = requests.get(url, headers=headers, timeout=5)
            response.raise_for_status()
            payload = response.json()
        except Exception:
            return []
        if not isinstance(payload, dict) or payload.get("code") != 0:
            return []
        data = payload.get("data")
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def _enrich_prep_stats(self, match_id: str, roster: list[str]) -> None:
        """Best-effort background fetch of 5E ELO, map-ext, and recent-match K/D."""
        if not self.enrich_stats or self._stop.is_set():
            return
        try:
            with self._capture_lock:
                has_elo, has_map_ext = self._aggregator.has_batch_stats_for(roster)
            updated = False
            if not has_elo and not self._stop.is_set():
                elo_data = self._fetch_gate_batch(
                    GATE_ELO_BATCH_URL, {"user": roster, "match_mode": [9]}
                )
                if elo_data:
                    with self._capture_lock:
                        self._aggregator.ingest_elo_info(elo_data, mode_key="9")
                    updated = True
            if not has_map_ext and not self._stop.is_set():
                map_data = self._fetch_gate_batch(
                    GATE_MAP_EXT_BATCH_URL, {"uuids": roster}
                )
                if map_data:
                    with self._capture_lock:
                        self._aggregator.ingest_map_ext(map_data)
                    updated = True
            if updated:
                self._refresh_prep_panel()

            recent_updated = False
            if not self._stop.is_set():
                if self._http_injected:
                    for uid in roster:
                        if self._stop.is_set():
                            break
                        rows = self._fetch_gate_recent_matches(uid)
                        if rows:
                            with self._capture_lock:
                                if self._aggregator.ingest_recent_matches(uid, rows):
                                    recent_updated = True
                else:
                    with ThreadPoolExecutor(
                        max_workers=min(5, max(1, len(roster))),
                        thread_name_prefix="fivee-prep-stats",
                    ) as pool:
                        futures = {
                            pool.submit(self._fetch_gate_recent_matches, uid): uid
                            for uid in roster
                        }
                        for future in as_completed(futures):
                            if self._stop.is_set():
                                break
                            uid = futures[future]
                            try:
                                rows = future.result()
                            except Exception:
                                continue
                            if rows:
                                with self._capture_lock:
                                    if self._aggregator.ingest_recent_matches(uid, rows):
                                        recent_updated = True
            if recent_updated:
                self._refresh_prep_panel()
        except Exception:
            log.debug("5E prep stats enrichment skipped for %s", match_id, exc_info=True)

    def _start_prep_enrichment(self, match_id: str, roster: list[str]) -> None:
        if not self.enrich_stats:
            return
        threading.Thread(
            target=self._enrich_prep_stats,
            args=(match_id, list(roster)),
            name=f"fivee-enrich-{match_id[:16]}",
            daemon=True,
        ).start()

    def _resolve_match(self, match: dict) -> None:
        match_id = match["match_id"]
        roster = match["team_1"] + match["team_2"]
        is_capture_candidate = match.get("source") == "cdp_capture" or match_id.startswith("cdp_")
        self._update(
            phase="detected",
            message="已匹配到 5E 对局，正在识别地图和对手…",
            auto_available=True,
            manual_fallback=False,
            current_match_id=match_id,
            map=match.get("map") or None,
            roster_count=10,
            targets=[],
            team_options=[],
            analysis_active=False,
        )
        final_error = "暂时无法解析 5E 对局名单"
        try:
            for attempt in range(MATCH_RESOLVE_ATTEMPTS):
                if self._stop.is_set():
                    return
                detail = {}
                if not is_capture_candidate:
                    try:
                        detail = api_client.get_match_detail(match_id)
                    except Exception:
                        detail = {}
                    if isinstance(detail, dict) and detail:
                        with self._capture_lock:
                            self._aggregator.ingest_match_detail(match_id, detail)
                detail_players, detail_map = players_from_match_detail(detail)

                with self._capture_lock:
                    cached_users = self._aggregator.cached_user_players(roster)

                need_user_fetch = not all(
                    _player_has_exact_identity(
                        _merge_player_records(
                            detail_players.get(uuid, {}),
                            cached_users.get(uuid, {}),
                        )
                    )
                    for uuid in roster
                )
                user_players = dict(cached_users)
                if need_user_fetch:
                    raw_in_page: dict = {}
                    fetched = _fetch_user_info_in_page(
                        str(match.get("target_ws_url") or ""),
                        roster,
                        self._websocket(),
                        raw_out=raw_in_page,
                    )
                    if raw_in_page:
                        with self._capture_lock:
                            self._aggregator.ingest_user_info(raw_in_page)
                    if not fetched:
                        try:
                            fetched, raw_http = self._fetch_user_info(roster)
                        except Exception:
                            fetched, raw_http = {}, {}
                        if raw_http:
                            with self._capture_lock:
                                self._aggregator.ingest_user_info(raw_http)
                    for uuid, record in fetched.items():
                        user_players[uuid] = _merge_player_records(
                            record, user_players.get(uuid, {})
                        )

                players_by_uuid: dict[str, dict] = {}
                for uuid in roster:
                    player = _merge_player_records(
                        detail_players.get(uuid, {}),
                        user_players.get(uuid, {}),
                    )
                    player["uuid"] = uuid
                    players_by_uuid[uuid] = player
                if not all(players_by_uuid[uuid]["username"] for uuid in roster):
                    final_error = "5E 玩家资料尚未就绪，正在重试"
                    if attempt + 1 < MATCH_RESOLVE_ATTEMPTS:
                        self._stop.wait(1.5 * (attempt + 1))
                        continue
                    raise RuntimeError(final_error)

                self_uuid = match.get("self_uuid") or ""
                if self_uuid not in roster:
                    self_uuid = ""
                identity_source = "game_ctx" if self_uuid else ""
                if not self_uuid:
                    self_uuid = _matching_roster_uuid_in_page(
                        match.get("target_ws_url", ""), roster, self._websocket()
                    )
                    if self_uuid:
                        identity_source = "fivee_session"
                if not self_uuid:
                    local_steam_id = active_steam_id()
                    steam_matches = [
                        uuid for uuid, player in players_by_uuid.items()
                        if local_steam_id and player.get("steamid") == local_steam_id
                    ]
                    if len(steam_matches) == 1:
                        self_uuid = steam_matches[0]
                        identity_source = "steam_active_user"

                map_name = (
                    match.get("map")
                    or detail_map
                    or (
                        ""
                        if is_capture_candidate
                        else _matching_map_in_page(
                            str(match.get("target_ws_url") or ""),
                            match_id,
                            self._websocket(),
                        )
                    )
                    or ""
                )
                team_1 = [deepcopy(players_by_uuid[uuid]) for uuid in match["team_1"]]
                team_2 = [deepcopy(players_by_uuid[uuid]) for uuid in match["team_2"]]
                for player in team_1:
                    player["team"] = "t1"
                for player in team_2:
                    player["team"] = "t2"

                rooms = {
                    "t1": deepcopy(match.get("team_1_rooms") or []),
                    "t2": deepcopy(match.get("team_2_rooms") or []),
                }

                if self_uuid:
                    own_team_id = "t1" if self_uuid in match["team_1"] else "t2"
                    targets = team_2 if own_team_id == "t1" else team_1
                    if not all(_player_has_exact_identity(player) for player in targets):
                        final_error = "5E 对手的稳定账号标识尚未就绪，正在重试"
                        if attempt + 1 < MATCH_RESOLVE_ATTEMPTS:
                            self._stop.wait(min(8.0, 1.5 * (attempt + 1)))
                            continue
                        raise RuntimeError(final_error)
                    self_player = deepcopy(players_by_uuid[self_uuid])
                    with self._lock:
                        self._candidate_teams = {}
                        self._resolved_teams = {"t1": deepcopy(team_1), "t2": deepcopy(team_2)}
                        self._resolved_rooms = rooms
                        self._resolved_own_team = own_team_id
                    self._publish_resolved_match(
                        match_id=match_id,
                        map_name=map_name,
                        targets=targets,
                        self_player=self_player,
                        identity_source=identity_source,
                    )
                else:
                    if not all(_player_has_exact_identity(player) for player in team_1 + team_2):
                        final_error = "5E 队伍的稳定账号标识尚未就绪，正在重试"
                        if attempt + 1 < MATCH_RESOLVE_ATTEMPTS:
                            self._stop.wait(min(8.0, 1.5 * (attempt + 1)))
                            continue
                        raise RuntimeError(final_error)
                    with self._lock:
                        self._candidate_teams = {"t1": team_1, "t2": team_2}
                        self._resolved_teams = {"t1": deepcopy(team_1), "t2": deepcopy(team_2)}
                        self._resolved_rooms = rooms
                        self._resolved_own_team = None
                    self._update(
                        phase="awaiting_team_selection",
                        message="已识别十名玩家，但无法唯一确认本人；请选择你的队伍",
                        map=map_name or None,
                        needs_map=not bool(map_name),
                        identity_confirmed=False,
                        identity_source=None,
                        self_player=None,
                        targets=[],
                        team_options=[
                            {"id": "t1", "players": deepcopy(team_1)},
                            {"id": "t2", "players": deepcopy(team_2)},
                        ],
                    )
                    self._refresh_prep_panel()
                self._start_prep_enrichment(match_id, roster)
                with self._lock:
                    self._pending_match = None
                    self._next_match_retry = 0.0
                return
        except Exception as exc:
            log.warning("Could not resolve 5E match %s: %s", match_id, exc)
            self._update(
                phase="error",
                message=f"5E 对局识别失败：{final_error}；自动监听会继续重试",
                manual_fallback=False,
            )
            with self._lock:
                self._next_match_retry = time.monotonic() + 10
        finally:
            with self._lock:
                self._processing_ids.discard(match_id)

    def _publish_resolved_match(
        self,
        *,
        match_id: str,
        map_name: str,
        targets: list[dict],
        self_player: dict,
        identity_source: str,
    ) -> None:
        if len(targets) != 5:
            raise RuntimeError("opponent team is not five players")
        if map_name:
            message = "已识别 5 名 5E 对手，请确认后开始分析"
        else:
            message = "已识别 5 名 5E 对手，请选择地图并确认开始分析"
        self._update(
            phase="awaiting_confirmation",
            message=message,
            current_match_id=match_id,
            map=map_name or None,
            needs_map=not bool(map_name),
            roster_count=10,
            self_player=self_player,
            identity_confirmed=True,
            identity_source=identity_source,
            targets=deepcopy(targets),
            team_options=[],
            manual_fallback=False,
            analysis_active=False,
            analysis_id=None,
        )
        self._refresh_prep_panel()
        self._maybe_trigger_auto_analyze(match_id, map_name)
