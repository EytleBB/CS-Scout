"""Perfect World Arena WatchStage WebSocket 5v5 team resolver.

When modern desktop logs emit only ``COMMON_GET_MAP_STATUS_REQ`` (map + 10
flat SteamID64s) and omit ``roll_team_id`` from ``game start notify``, the
official client queries the public WatchStage WebSocket channel to read live
``CT`` / ``TERRORIST`` team assignments.  This requires neither ``PvpAlive.dll``
nor an authenticated session.
"""

from __future__ import annotations

from dataclasses import dataclass
import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import time
from typing import Callable, Mapping, Sequence
from urllib.parse import urlsplit

import requests

from .pwa_client import STEAM_ID_RE, validate_steamid


WATCH_STAGE_DISCOVERY_URL = (
    "https://appactivity.wmpvp.com/steamcn/match/watchStage/getWebsocketInfo"
)
WATCH_STAGE_SECURITY_KEY = "b2K%$5k*o^j!@Qp"
WATCH_STAGE_ORIGIN = "app://."
WATCH_STAGE_PLATFORM = "2"
WATCH_STAGE_REQUEST_TYPE = 10001
WATCH_STAGE_SNAPSHOT_TYPE = 10002
WATCH_STAGE_NODATA_TYPE = 10003
WATCH_STAGE_RETRY_INTERVAL_S = 20.0
WATCH_STAGE_DEADLINE_S = 300.0
WATCH_STAGE_URL_CACHE_TTL_S = 600.0
_WS_URL_CACHE: dict[str, tuple[float, str]] = {}


class WatchStageError(RuntimeError):
    pass


@dataclass(frozen=True)
class WatchStageTeams:
    """Live side assignment returned by the WatchStage WebSocket.

    During warmup before all 10 players have loaded into CS2 and picked a side,
    ``unassigned`` may hold connected players whose ``side`` is not yet ``CT``
    or ``TERRORIST`` (or fewer than 10 players may be present).  Callers can
    check ``is_complete_5v5`` to distinguish full 5v5 snapshots from warmup
    partial snapshots.
    """

    match_id: str
    map_name: str
    team_ct: tuple[str, ...]
    team_t: tuple[str, ...]
    unassigned: tuple[str, ...] = ()

    @property
    def all_players(self) -> tuple[str, ...]:
        return (*self.team_ct, *self.team_t, *self.unassigned)

    @property
    def is_complete_5v5(self) -> bool:
        return (
            len(self.team_ct) == 5
            and len(self.team_t) == 5
            and not self.unassigned
        )

    def has_full_opponents(self, own_steamid: str | None) -> bool:
        """True once own side is known and all 5 opponents are on the other side."""
        if not own_steamid:
            return False
        if own_steamid in self.team_ct and len(self.team_t) == 5:
            return True
        if own_steamid in self.team_t and len(self.team_ct) == 5:
            return True
        return False

    def complete_with_roster(
        self,
        roster_ids: Sequence[str],
        *,
        ordered_halves: bool = False,
    ) -> "WatchStageTeams":
        """Deduce exact 5v5 teams by pigeonhole or verified pre-game halves.

        If ``roster_ids`` is the exact 10-player match roster (e.g. from local
        IPC cache or log) and WatchStage has placed all connected players into
        ``team_ct`` / ``team_t`` with one side already at 5 players, every
        remaining roster player belongs to the other side with 100% certainty.

        When ``ordered_halves=True`` and ``roster_ids`` is ordered as
        ``[Team A (0..4), Team B (5..9)]``, any conflict-free WatchStage
        observation (even 1v1) confirms both 5-player halves and maps them to
        CT/T immediately.
        """
        if self.is_complete_5v5:
            return self
        ordered_roster = list(
            dict.fromkeys(
                str(pid).strip()
                for pid in roster_ids
                if STEAM_ID_RE.fullmatch(str(pid).strip())
            )
        )
        if len(ordered_roster) != 10:
            return self
        roster_set = set(ordered_roster)
        if not set(self.all_players).issubset(roster_set):
            return self
        ct = list(self.team_ct)
        t = list(self.team_t)
        if len(ct) == 5 and len(t) <= 5:
            ct_set = set(ct)
            t_set = set(t)
            missing_t = [pid for pid in ordered_roster if pid not in ct_set and pid not in t_set]
            if len(t) + len(missing_t) == 5:
                return WatchStageTeams(
                    match_id=self.match_id,
                    map_name=self.map_name,
                    team_ct=tuple(ct),
                    team_t=tuple(t + missing_t),
                    unassigned=(),
                )
        elif len(t) == 5 and len(ct) <= 5:
            t_set = set(t)
            ct_set = set(ct)
            missing_ct = [pid for pid in ordered_roster if pid not in t_set and pid not in ct_set]
            if len(ct) + len(missing_ct) == 5:
                return WatchStageTeams(
                    match_id=self.match_id,
                    map_name=self.map_name,
                    team_ct=tuple(ct + missing_ct),
                    team_t=tuple(t),
                    unassigned=(),
                )
        if ordered_halves and (len(ct) + len(t)) >= 1:
            half_a = tuple(ordered_roster[:5])
            half_b = tuple(ordered_roster[5:])
            set_a = set(half_a)
            set_b = set(half_b)
            ct_set = set(ct)
            t_set = set(t)
            if ct_set <= set_a and t_set <= set_b:
                return WatchStageTeams(
                    match_id=self.match_id,
                    map_name=self.map_name,
                    team_ct=half_a,
                    team_t=half_b,
                    unassigned=(),
                )
            if ct_set <= set_b and t_set <= set_a:
                return WatchStageTeams(
                    match_id=self.match_id,
                    map_name=self.map_name,
                    team_ct=half_b,
                    team_t=half_a,
                    unassigned=(),
                )
        return self


def build_watch_stage_sign(steam_id: str) -> str:
    """Build the 32-character lowercase MD5 signature for getWebsocketInfo."""
    safe_id = validate_steamid(steam_id)
    raw = f"steamId={safe_id}&securityKey={WATCH_STAGE_SECURITY_KEY}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def discover_websocket_url(
    steam_id: str,
    *,
    session: requests.Session | None = None,
    timeout: tuple[float, float] = (5.0, 10.0),
    use_cache: bool = True,
) -> str:
    """Resolve the current WatchStage WebSocket endpoint for a player."""
    safe_id = validate_steamid(steam_id)
    now = time.monotonic()
    if use_cache and session is None:
        cached = _WS_URL_CACHE.get(safe_id)
        if cached is not None and cached[0] > now:
            return cached[1]
    client = session or requests.Session()
    try:
        response = client.get(
            WATCH_STAGE_DISCOVERY_URL,
            params={
                "steamId": safe_id,
                "platform": WATCH_STAGE_PLATFORM,
                "sign": build_watch_stage_sign(safe_id),
            },
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise WatchStageError("观战分队地址获取失败") from exc

    if not isinstance(payload, Mapping) or int(payload.get("code", -1)) not in {0, 1}:
        raise WatchStageError("观战分队地址接口返回非成功状态")
    result = payload.get("result")
    ws_url = result.get("websocketUrl") if isinstance(result, Mapping) else None
    if not isinstance(ws_url, str) or not ws_url.strip():
        raise WatchStageError("观战分队响应缺少 websocketUrl")
    cleaned = ws_url.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme.casefold() not in {"ws", "wss"} or not parsed.netloc:
        raise WatchStageError("观战分队 WebSocket 地址协议无效")
    if use_cache and session is None:
        _WS_URL_CACHE[safe_id] = (now + WATCH_STAGE_URL_CACHE_TTL_S, cleaned)
    return cleaned


def validate_team_snapshot(
    snapshot: WatchStageTeams,
    expected_match_id: str,
    expected_player_ids: Sequence[str],
) -> bool:
    """Verify exact match id, non-empty map, and strict 5v5 player equality."""
    if not expected_match_id or snapshot.match_id != str(expected_match_id).strip():
        return False
    if not isinstance(snapshot.map_name, str) or not snapshot.map_name.strip():
        return False
    if len(snapshot.team_ct) != 5 or len(snapshot.team_t) != 5:
        return False
    expected = [str(pid).strip() for pid in expected_player_ids]
    expected_set = set(expected)
    if len(expected) != 10 or len(expected_set) != 10:
        return False
    combined = (*snapshot.team_ct, *snapshot.team_t)
    if len(set(combined)) != 10:
        return False
    if not all(STEAM_ID_RE.fullmatch(pid) for pid in combined):
        return False
    return set(combined) == expected_set


def _parse_team_message(
    payload: Mapping[str, object],
    expected_match_id: str,
    expected_player_ids: Sequence[str],
) -> WatchStageTeams | None:
    data = payload.get("messageData")
    if not isinstance(data, Mapping):
        return None
    raw_match_id = data.get("matchId")
    if isinstance(raw_match_id, bool) or raw_match_id is None:
        return None
    match_id = str(raw_match_id).strip()
    if match_id != str(expected_match_id).strip():
        return None
    raw_map = data.get("map")
    map_name = raw_map.strip() if isinstance(raw_map, str) else ""
    if not map_name:
        return None
    player_list = data.get("playerList")
    if not isinstance(player_list, list):
        return None

    team_ct: list[str] = []
    team_t: list[str] = []
    for entry in player_list:
        if not isinstance(entry, Mapping):
            return None
        steam_id = str(entry.get("steamId") or "").strip()
        side = str(entry.get("side") or "").strip().upper()
        if not STEAM_ID_RE.fullmatch(steam_id):
            return None
        if side == "CT":
            team_ct.append(steam_id)
        elif side == "TERRORIST":
            team_t.append(steam_id)
        else:
            return None

    snapshot = WatchStageTeams(
        match_id=match_id,
        map_name=map_name,
        team_ct=tuple(team_ct),
        team_t=tuple(team_t),
    )
    if not validate_team_snapshot(snapshot, expected_match_id, expected_player_ids):
        return None
    return snapshot


_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class _StdlibWebSocket:
    """Minimal RFC 6455 text WebSocket fallback when websocket-client is absent."""

    def __init__(self, ws_url: str, *, origin: str, timeout: float = 10.0) -> None:
        parsed = urlsplit(ws_url)
        scheme = parsed.scheme.casefold()
        if scheme not in {"ws", "wss"} or not parsed.hostname:
            raise WatchStageError("观战分队 WebSocket 地址协议无效")
        host = parsed.hostname
        port = parsed.port or (443 if scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        raw_sock = socket.create_connection((host, port), timeout=timeout)
        if scheme == "wss":
            ctx = ssl.create_default_context()
            self._sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            self._sock = raw_sock
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._closed = False

        sec_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = f"{host}:{port}" if parsed.port else host
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Origin: {origin}\r\n"
            f"Sec-WebSocket-Key: {sec_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self._sock.sendall(handshake.encode("ascii"))

        header_end = -1
        while header_end < 0:
            chunk = self._sock.recv(4096)
            if not chunk:
                self.close()
                raise WatchStageError("观战分队 WebSocket 握手意外断开")
            self._buf.extend(chunk)
            if len(self._buf) > 65536:
                self.close()
                raise WatchStageError("观战分队 WebSocket 握手响应过大")
            header_end = self._buf.find(b"\r\n\r\n")

        header_bytes = bytes(self._buf[:header_end])
        del self._buf[: header_end + 4]
        lines = header_bytes.decode("iso-8859-1", errors="replace").split("\r\n")
        if not lines or " 101 " not in lines[0]:
            self.close()
            raise WatchStageError("观战分队 WebSocket 握手被拒绝")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().casefold()] = v.strip()
        expected_accept = base64.b64encode(
            hashlib.sha1((sec_key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected_accept:
            self.close()
            raise WatchStageError("观战分队 WebSocket 握手校验失败")

    def settimeout(self, timeout: float) -> None:
        self._sock.settimeout(timeout)

    def _read_exact(self, count: int) -> bytes:
        while len(self._buf) < count:
            chunk = self._sock.recv(max(4096, count - len(self._buf)))
            if not chunk:
                raise EOFError("websocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:count])
        del self._buf[:count]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + mask + masked)

    def send(self, text: str) -> None:
        data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
        self._send_frame(0x1, data)

    def recv(self) -> str | None:
        fragments: list[bytes] = []
        while True:
            try:
                head = self._read_exact(2)
            except EOFError:
                return None
            fin = bool(head[0] & 0x80)
            opcode = head[0] & 0x0F
            masked = bool(head[1] & 0x80)
            length = head[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            if length > 4 * 1024 * 1024:
                raise WatchStageError("观战分队 WebSocket 帧过大")
            mask_key = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # close
                self.close()
                return None
            if opcode == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in {0x0, 0x1, 0x2}:
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass


def _default_ws_factory(ws_url: str, *, origin: str, timeout: float):
    try:
        import websocket
    except ImportError:
        return _StdlibWebSocket(ws_url, origin=origin, timeout=timeout)
    return websocket.create_connection(
        ws_url,
        origin=origin,
        timeout=timeout,
    )


def _recv_text(ws) -> str | None:
    raw = ws.recv()
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def resolve_match_teams(
    expected_match_id: str,
    expected_player_ids: Sequence[str],
    *,
    session: requests.Session | None = None,
    ws_factory: Callable[..., object] | None = None,
    connect_timeout: float = 10.0,
    recv_timeout: float = 5.0,
    max_players_to_query: int | None = None,
) -> WatchStageTeams | None:
    """Query WatchStage WS once across the roster until a valid 5v5 split arrives."""
    match_id = str(expected_match_id or "").strip()
    if not match_id or not match_id.isdigit():
        return None
    ordered_ids = [str(pid).strip() for pid in expected_player_ids]
    if (
        len(ordered_ids) != 10
        or len(set(ordered_ids)) != 10
        or not all(STEAM_ID_RE.fullmatch(pid) for pid in ordered_ids)
    ):
        return None

    ws_url = discover_websocket_url(ordered_ids[0], session=session)
    connect = ws_factory or _default_ws_factory
    ws = None
    try:
        ws = connect(ws_url, origin=WATCH_STAGE_ORIGIN, timeout=connect_timeout)
        if hasattr(ws, "settimeout"):
            ws.settimeout(recv_timeout)

        # Verify liveness with text ping -> pong heartbeat.
        ws.send("ping")
        heartbeat_ok = False
        for _ in range(4):
            reply = _recv_text(ws)
            if reply is None:
                break
            if reply.strip().lower() == "pong":
                heartbeat_ok = True
                break
        if not heartbeat_ok:
            raise WatchStageError("观战分队心跳未收到 pong 响应")

        candidates = (
            ordered_ids[:max_players_to_query]
            if max_players_to_query is not None
            else ordered_ids
        )
        for pid in candidates:
            ws.send(
                json.dumps(
                    {
                        "messageType": WATCH_STAGE_REQUEST_TYPE,
                        "messageData": {"steam_id": pid},
                    },
                    separators=(",", ":"),
                )
            )
            deadline = time.monotonic() + recv_timeout
            for _ in range(6):
                if time.monotonic() >= deadline:
                    break
                try:
                    raw = _recv_text(ws)
                except Exception:
                    break
                if raw is None:
                    return None
                text = raw.strip()
                if not text or text.lower() == "pong":
                    continue
                try:
                    message = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(message, Mapping):
                    continue
                msg_type = message.get("messageType")
                if msg_type == WATCH_STAGE_NODATA_TYPE:
                    break
                if msg_type == WATCH_STAGE_SNAPSHOT_TYPE:
                    snapshot = _parse_team_message(message, match_id, ordered_ids)
                    if snapshot is not None:
                        return snapshot
                    break
    except WatchStageError:
        raise
    except Exception as exc:
        raise WatchStageError("观战分队 WebSocket 查询失败") from exc
    finally:
        if ws is not None and hasattr(ws, "close"):
            try:
                ws.close()
            except Exception:
                pass
    return None


def _parse_live_match_message(
    payload: Mapping[str, object],
    own_steamid: str,
) -> WatchStageTeams | None:
    data = payload.get("messageData")
    if not isinstance(data, Mapping):
        return None
    raw_match_id = data.get("matchId")
    if isinstance(raw_match_id, bool) or raw_match_id is None:
        return None
    match_id = str(raw_match_id).strip()
    if not match_id or not match_id.isdigit():
        return None
    raw_map = data.get("map")
    map_name = raw_map.strip() if isinstance(raw_map, str) else ""
    if not map_name:
        return None
    player_list = data.get("playerList")
    if not isinstance(player_list, list):
        return None

    team_ct: list[str] = []
    team_t: list[str] = []
    unassigned: list[str] = []
    seen: set[str] = set()
    for entry in player_list:
        if not isinstance(entry, Mapping):
            continue
        steam_id = str(entry.get("steamId") or entry.get("steam_id") or "").strip()
        if not STEAM_ID_RE.fullmatch(steam_id) or steam_id in seen:
            continue
        seen.add(steam_id)
        side = str(entry.get("side") or "").strip().upper()
        if side == "CT":
            team_ct.append(steam_id)
        elif side == "TERRORIST":
            team_t.append(steam_id)
        else:
            unassigned.append(steam_id)

    # A pre-game snapshot may carry only ``matchId`` + ``map`` with an empty
    # playerList before CS2 launches.  The map is exactly what callers need
    # then, so keep the frame instead of discarding it.
    if len(team_ct) == 5 and len(team_t) == 5 and not unassigned:
        combined = (*team_ct, *team_t)
        if own_steamid not in combined:
            return None
    return WatchStageTeams(
        match_id=match_id,
        map_name=map_name,
        team_ct=tuple(team_ct),
        team_t=tuple(team_t),
        unassigned=tuple(unassigned),
    )


def discover_live_match(
    own_steamid: str,
    *,
    session: requests.Session | None = None,
    ws_factory: Callable[..., object] | None = None,
    connect_timeout: float = 8.0,
    recv_timeout: float = 4.0,
) -> WatchStageTeams | None:
    """Detect the signed-in user's active 5v5 match directly via WatchStage WS.

    Used when modern Perfect World clients encrypt ``pvpClient.*.log`` with
    ``W1~/L1~`` so match detection still works without reading local logs.
    """
    safe_id = validate_steamid(own_steamid)
    ws_url = discover_websocket_url(safe_id, session=session)
    connect = ws_factory or _default_ws_factory
    ws = None
    try:
        ws = connect(ws_url, origin=WATCH_STAGE_ORIGIN, timeout=connect_timeout)
        if hasattr(ws, "settimeout"):
            ws.settimeout(recv_timeout)
        ws.send("ping")
        heartbeat_ok = False
        for _ in range(4):
            reply = _recv_text(ws)
            if reply is None:
                break
            if reply.strip().lower() == "pong":
                heartbeat_ok = True
                break
        if not heartbeat_ok:
            raise WatchStageError("观战通道心跳未收到 pong 响应")

        ws.send(
            json.dumps(
                {
                    "messageType": WATCH_STAGE_REQUEST_TYPE,
                    "messageData": {"steam_id": safe_id},
                },
                separators=(",", ":"),
            )
        )
        deadline = time.monotonic() + recv_timeout
        for _ in range(6):
            if time.monotonic() >= deadline:
                break
            try:
                raw = _recv_text(ws)
            except Exception:
                break
            if raw is None:
                return None
            text = raw.strip()
            if not text or text.lower() == "pong":
                continue
            try:
                message = json.loads(text)
            except ValueError:
                continue
            if not isinstance(message, Mapping):
                continue
            msg_type = message.get("messageType")
            if msg_type == WATCH_STAGE_NODATA_TYPE:
                return None
            if msg_type == WATCH_STAGE_SNAPSHOT_TYPE:
                return _parse_live_match_message(message, safe_id)
    except WatchStageError:
        raise
    except Exception as exc:
        raise WatchStageError("观战通道对局检测失败") from exc
    finally:
        if ws is not None and hasattr(ws, "close"):
            try:
                ws.close()
            except Exception:
                pass
    return None
