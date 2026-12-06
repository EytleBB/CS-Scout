import hashlib
import json

from perfectworld_experiment import watch_stage


class FakeDiscoverySession:
    def __init__(self, payload):
        self.payload = payload
        self.request = None

    def get(self, url, **kwargs):
        self.request = (url, kwargs)

        class Resp:
            def raise_for_status(self_inner):
                pass

            def json(self_inner):
                return payload

        payload = self.payload
        return Resp()


class FakeWebSocket:
    def __init__(self, responses):
        self.responses = list(responses)
        self.sent = []
        self.closed = False
        self.timeout = None

    def settimeout(self, timeout):
        self.timeout = timeout

    def send(self, message):
        self.sent.append(message)

    def recv(self):
        if not self.responses:
            return None
        return self.responses.pop(0)

    def close(self):
        self.closed = True


def test_watch_stage_md5_sign_matches_protocol():
    steam_id = "76561198104088654"
    expected = hashlib.md5(
        f"steamId={steam_id}&securityKey=b2K%$5k*o^j!@Qp".encode("utf-8")
    ).hexdigest()
    assert watch_stage.build_watch_stage_sign(steam_id) == expected


def test_resolve_match_teams_validates_heartbeat_and_strict_5v5():
    pids = [f"7656119800000000{i}" for i in range(10)]
    match_id = "9221862701033987212"
    discovery = FakeDiscoverySession({
        "code": 0,
        "result": {"websocketUrl": "wss://watch.example.test/ws"},
    })
    player_list = [
        {"steamId": pid, "side": "CT" if i < 5 else "TERRORIST"}
        for i, pid in enumerate(pids)
    ]
    ws = FakeWebSocket([
        "pong",
        json.dumps({"messageType": 10003, "messageData": {}}),
        json.dumps({
            "messageType": 10002,
            "messageData": {
                "matchId": match_id,
                "map": "de_mirage",
                "playerList": player_list,
            },
        }),
    ])
    captured = {}

    def ws_factory(url, *, origin, timeout):
        captured["url"] = url
        captured["origin"] = origin
        captured["timeout"] = timeout
        return ws

    teams = watch_stage.resolve_match_teams(
        match_id,
        pids,
        session=discovery,
        ws_factory=ws_factory,
    )

    assert teams is not None
    assert teams.match_id == match_id
    assert teams.map_name == "de_mirage"
    assert teams.team_ct == tuple(pids[:5])
    assert teams.team_t == tuple(pids[5:])
    assert captured["url"] == "wss://watch.example.test/ws"
    assert captured["origin"] == "app://."
    assert ws.sent[0] == "ping"
    assert json.loads(ws.sent[1]) == {
        "messageType": 10001,
        "messageData": {"steam_id": pids[0]},
    }
    assert json.loads(ws.sent[2]) == {
        "messageType": 10001,
        "messageData": {"steam_id": pids[1]},
    }
    assert ws.closed is True


def test_resolve_match_teams_rejects_mismatched_match_id():
    pids = [f"7656119800000000{i}" for i in range(10)]
    discovery = FakeDiscoverySession({
        "code": 0,
        "result": {"websocketUrl": "wss://watch.example.test/ws"},
    })
    ws = FakeWebSocket([
        "pong",
        json.dumps({
            "messageType": 10002,
            "messageData": {
                "matchId": "9999999999999999999",
                "map": "de_mirage",
                "playerList": [
                    {"steamId": pid, "side": "CT" if i < 5 else "TERRORIST"}
                    for i, pid in enumerate(pids)
                ],
            },
        }),
    ])
    teams = watch_stage.resolve_match_teams(
        "9221862701033987212",
        pids,
        session=discovery,
        ws_factory=lambda *a, **kw: ws,
        max_players_to_query=1,
    )
    assert teams is None


def test_discover_live_match_accepts_code_1_and_extracts_5v5_from_own_steamid():
    pids = [f"7656119800000000{i}" for i in range(10)]
    own = pids[4]
    discovery = FakeDiscoverySession({
        "code": 1,
        "message": "success",
        "result": {"websocketUrl": "wss://wss-csgo-pwa.wmpvp.com"},
    })
    ws = FakeWebSocket([
        "pong",
        json.dumps({
            "messageType": 10002,
            "messageData": {
                "matchId": "9215740947875977484",
                "map": "de_dust2",
                "playerList": [
                    {"steamId": pid, "side": "CT" if i < 5 else "TERRORIST"}
                    for i, pid in enumerate(pids)
                ],
            },
        }),
    ])
    teams = watch_stage.discover_live_match(
        own,
        session=discovery,
        ws_factory=lambda *a, **kw: ws,
    )
    assert teams is not None
    assert teams.match_id == "9215740947875977484"
    assert teams.map_name == "de_dust2"
    assert teams.team_ct == tuple(pids[:5])
    assert teams.team_t == tuple(pids[5:])
    assert teams.is_complete_5v5 is True
    assert ws.closed is True


def test_discover_live_match_accepts_map_only_frame_before_cs2_launches():
    own = "76561198000000000"
    discovery = FakeDiscoverySession({
        "code": 1,
        "result": {"websocketUrl": "wss://wss-csgo-pwa.wmpvp.com"},
    })
    ws = FakeWebSocket([
        "pong",
        json.dumps({
            "messageType": 10002,
            "messageData": {
                "matchId": "9215740947875977484",
                "map": "de_dust2",
                "startTime": 1764385082000,
                "playerList": [],
            },
        }),
    ])
    teams = watch_stage.discover_live_match(
        own,
        session=discovery,
        ws_factory=lambda *a, **kw: ws,
    )
    assert teams is not None
    assert teams.match_id == "9215740947875977484"
    assert teams.map_name == "de_dust2"
    assert teams.team_ct == ()
    assert teams.team_t == ()
    assert teams.all_players == ()
    assert teams.is_complete_5v5 is False
    assert ws.closed is True


def test_discover_live_match_returns_partial_warmup_snapshot_before_all_10_join():
    pids = [f"7656119800000000{i}" for i in range(6)]
    own = pids[0]
    discovery = FakeDiscoverySession({
        "code": 1,
        "result": {"websocketUrl": "wss://wss-csgo-pwa.wmpvp.com"},
    })
    ws = FakeWebSocket([
        "pong",
        json.dumps({
            "messageType": 10002,
            "messageData": {
                "matchId": "9213911360748561548",
                "map": "de_mirage",
                "warmUpStatus": True,
                "playerList": [
                    {"steamId": pids[1], "side": "CT"},
                    {"steamId": pids[2], "side": "CT"},
                    {"steamId": pids[3], "side": "TERRORIST"},
                    {"steamId": pids[4], "side": "UNASSIGNED"},
                    {"steamId": pids[5], "side": ""},
                ],
            },
        }),
    ])
    teams = watch_stage.discover_live_match(
        own,
        session=discovery,
        ws_factory=lambda *a, **kw: ws,
    )
    assert teams is not None
    assert teams.match_id == "9213911360748561548"
    assert teams.map_name == "de_mirage"
    assert teams.is_complete_5v5 is False
    assert teams.team_ct == (pids[1], pids[2])
    assert teams.team_t == (pids[3],)
    assert teams.unassigned == (pids[4], pids[5])


def test_stdlib_websocket_handshake_and_text_roundtrip(monkeypatch):
    import base64

    class MockSocket:
        def __init__(self):
            self.sent = bytearray()
            self.rx = bytearray()
            self.handshook = False
            self.closed = False

        def settimeout(self, _timeout):
            pass

        def sendall(self, data):
            self.sent.extend(data)
            if not self.handshook and b"\r\n\r\n" in self.sent:
                self.handshook = True
                head = bytes(self.sent).decode("ascii")
                key = next(
                    line.split(":", 1)[1].strip()
                    for line in head.split("\r\n")
                    if line.lower().startswith("sec-websocket-key:")
                )
                accept = base64.b64encode(
                    hashlib.sha1((key + watch_stage._WS_GUID).encode("ascii")).digest()
                ).decode("ascii")
                response = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
                # Append an unmasked server text frame: "pong"
                pong_frame = bytes([0x81, 4]) + b"pong"
                self.rx.extend(response + pong_frame)

        def recv(self, size):
            if not self.rx:
                return b""
            chunk = bytes(self.rx[:size])
            del self.rx[:size]
            return chunk

        def close(self):
            self.closed = True

    sock = MockSocket()
    monkeypatch.setattr(
        watch_stage.socket, "create_connection", lambda addr, timeout=None: sock
    )
    ws = watch_stage._StdlibWebSocket(
        "ws://watch.example.test/ws", origin="app://.", timeout=5.0
    )
    ws.send("ping")
    assert ws.recv() == "pong"
    ws.close()
    assert sock.closed is True


def test_complete_with_roster_deduces_exact_5v5_from_4v5_and_1v5():
    pids = [f"7656119800000000{i}" for i in range(10)]
    # 4 CT + 5 T connected in warmup -> exact 10th player deduced onto CT.
    partial_4v5 = watch_stage.WatchStageTeams(
        match_id="9220103810471854476",
        map_name="de_dust2",
        team_ct=tuple(pids[:4]),
        team_t=tuple(pids[5:]),
    )
    assert partial_4v5.has_full_opponents(pids[0]) is True
    assert partial_4v5.has_full_opponents(pids[5]) is False
    solved = partial_4v5.complete_with_roster(pids)
    assert solved.is_complete_5v5 is True
    assert solved.team_ct == tuple(pids[:5])
    assert solved.team_t == tuple(pids[5:])

    # Even 1 CT + 5 T (only 6 connected) -> exact 5v5 deduced by pigeonhole.
    partial_1v5 = watch_stage.WatchStageTeams(
        match_id="9220103810471854476",
        map_name="de_dust2",
        team_ct=(pids[0],),
        team_t=tuple(pids[5:]),
    )
    solved2 = partial_1v5.complete_with_roster(pids)
    assert solved2.is_complete_5v5 is True
    assert set(solved2.team_ct) == set(pids[:5])
    assert solved2.team_t == tuple(pids[5:])

    # Unrelated roster must NOT be used to guess teams.
    wrong_roster = [f"7656119899999999{i}" for i in range(10)]
    unchanged = partial_4v5.complete_with_roster(wrong_roster)
    assert unchanged.is_complete_5v5 is False
    assert unchanged == partial_4v5


def test_complete_with_roster_ordered_halves_confirms_at_1v1_and_guards_conflicts():
    pids = [f"7656119800000000{i}" for i in range(10)]

    # 1v1 matching [Team A (0..4), Team B (5..9)] confirms full 5v5 immediately.
    partial_1v1 = watch_stage.WatchStageTeams(
        match_id="9220103810471854476",
        map_name="de_dust2",
        team_ct=(pids[0],),
        team_t=(pids[5],),
    )
    solved = partial_1v1.complete_with_roster(pids, ordered_halves=True)
    assert solved.is_complete_5v5 is True
    assert solved.team_ct == tuple(pids[:5])
    assert solved.team_t == tuple(pids[5:])

    # Swapped sides (Team B starts CT, Team A starts T) confirms inverted 5v5.
    swapped_1v1 = watch_stage.WatchStageTeams(
        match_id="9220103810471854476",
        map_name="de_dust2",
        team_ct=(pids[6],),
        team_t=(pids[1],),
    )
    solved_swap = swapped_1v1.complete_with_roster(pids, ordered_halves=True)
    assert solved_swap.is_complete_5v5 is True
    assert solved_swap.team_ct == tuple(pids[5:])
    assert solved_swap.team_t == tuple(pids[:5])

    # Conflicting side assignment (both halves appear on CT) must NOT guess.
    conflict = watch_stage.WatchStageTeams(
        match_id="9220103810471854476",
        map_name="de_dust2",
        team_ct=(pids[0], pids[5]),
        team_t=(pids[1],),
    )
    unchanged = conflict.complete_with_roster(pids, ordered_halves=True)
    assert unchanged.is_complete_5v5 is False
    assert unchanged == conflict
