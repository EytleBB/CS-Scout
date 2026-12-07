import base64
import json
from types import SimpleNamespace

import pytest

import fivee_monitor


def _uuid(index):
    return f"00000000-0000-0000-0000-{index:012d}"


def _game_ctx(*, map_name="de_mirage", self_uuid=None):
    team_1 = [_uuid(index) for index in range(1, 6)]
    team_2 = [_uuid(index) for index in range(6, 11)]
    value = {
        "id": "match_123",
        "mapName": map_name,
        "gmi": {
            "t1": {"rooms": [{"members": team_1[:2]}, {"members": team_1[2:]}]},
            "t2": {"rooms": [{"members": team_2}]},
        },
    }
    if self_uuid:
        value["current_user"] = {"uuid": self_uuid}
    return value, team_1, team_2


def test_text_frame_extracts_nested_match_map_and_explicit_self():
    game_ctx, team_1, team_2 = _game_ctx(self_uuid=_uuid(3))
    payload = "42/prefix" + json.dumps({"data": {"game_ctx": game_ctx}})

    matches = fivee_monitor.parse_websocket_frame(
        1, payload, ["de_mirage", "de_dust2"]
    )

    assert matches == [{
        "match_id": "match_123",
        "map": "de_mirage",
        "team_1": team_1,
        "team_2": team_2,
        "self_uuid": _uuid(3),
    }]


def test_text_frame_accepts_explicit_self_from_outer_envelope():
    game_ctx, _team_1, _team_2 = _game_ctx()
    payload = json.dumps({
        "current_user": {"uuid": _uuid(7)},
        "data": {"game_ctx": game_ctx},
    })

    matches = fivee_monitor.parse_websocket_frame(1, payload, ["de_mirage"])

    assert len(matches) == 1
    assert matches[0]["self_uuid"] == _uuid(7)


def test_outer_player_event_uuid_is_not_treated_as_logged_in_user():
    game_ctx, _team_1, _team_2 = _game_ctx()
    payload = json.dumps({
        "player_uuid": _uuid(7),
        "data": {"game_ctx": game_ctx},
    })

    matches = fivee_monitor.parse_websocket_frame(1, payload, ["de_mirage"])

    assert len(matches) == 1
    assert matches[0]["self_uuid"] == ""


def test_binary_frame_accepts_protocol_bytes_around_json():
    game_ctx, _team_1, _team_2 = _game_ctx(map_name="荒漠迷城")
    raw = b"\x00\x01comet:" + json.dumps(
        {"game_ctx": game_ctx}, ensure_ascii=False
    ).encode("utf-8") + b"\x00tail"

    matches = fivee_monitor.parse_websocket_frame(
        2, base64.b64encode(raw).decode("ascii"), ["de_mirage"]
    )

    assert len(matches) == 1
    assert matches[0]["map"] == "de_mirage"


def test_frame_rejects_incomplete_or_duplicate_roster():
    game_ctx, _team_1, _team_2 = _game_ctx()
    game_ctx["gmi"]["t2"]["rooms"][0]["members"][-1] = _uuid(1)
    payload = json.dumps({"game_ctx": game_ctx})

    assert fivee_monitor.parse_websocket_frame(1, payload, ["de_mirage"]) == []


def test_match_detail_resolves_stable_identity_and_map(monkeypatch):
    monkeypatch.setattr(
        fivee_monitor.maps, "available_maps", lambda: ["de_mirage"]
    )
    detail = {
        "main": {"map_info": {"name_en": "Mirage"}},
        "group_1": [{
            "user_info": {"user_data": {
                "uuid": _uuid(1),
                "username": "Alpha",
                "domain": "alpha-domain",
                "steam": {"steamId": "76561198000000001"},
            }}
        }],
        "group_2": [],
    }

    players, map_name = fivee_monitor.players_from_match_detail(detail)

    assert map_name == "de_mirage"
    assert players[_uuid(1)] == {
        "uuid": _uuid(1),
        "username": "Alpha",
        "domain": "alpha-domain",
        "steamid": "76561198000000001",
    }


def test_unknown_identity_requires_one_click_team_selection():
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=False, websocket_module=object()
    )
    team_1 = [{
        "uuid": _uuid(index),
        "username": f"Own {index}",
        "domain": f"own-{index}",
        "steamid": f"7656119800000{index:04d}",
        "team": "t1",
    } for index in range(1, 6)]
    team_2 = [{
        "uuid": _uuid(index),
        "username": f"Opponent {index}",
        "domain": f"opponent-{index}",
        "steamid": f"7656119800000{index:04d}",
        "team": "t2",
    } for index in range(6, 11)]
    with service._lock:
        service._candidate_teams = {"t1": team_1, "t2": team_2}
        service._state.update({
            "phase": "awaiting_team_selection",
            "map": "de_mirage",
            "team_options": [
                {"id": "t1", "players": team_1},
                {"id": "t2", "players": team_2},
            ],
        })

    selected = service.select_own_team("t1")
    payload = service.analysis_payload()

    assert selected == {"accepted": True, "phase": "awaiting_confirmation"}
    assert payload["usernames"] == [f"Opponent {index}" for index in range(6, 11)]
    assert payload["map"] == "de_mirage"
    assert len(payload["player_hints"]) == 5


def test_account_id_is_converted_to_steam_id_64():
    assert fivee_monitor._steam_id_from_account_id(39734273) == "76561198000000001"


def test_logged_in_renderer_resolves_players_without_returning_token():
    roster = [_uuid(index) for index in range(1, 11)]
    players = {
        uuid: {
            "uuid": uuid,
            "username": f"Player {index}",
            "domain": f"player-{index}",
            "steam_id": f"7656119800000{index:04d}",
        }
        for index, uuid in enumerate(roster, 1)
    }

    class FakeConnection:
        def __init__(self):
            self.request = None

        def send(self, raw):
            self.request = json.loads(raw)

        def recv(self):
            expression = self.request["params"]["expression"]
            assert "platform-api.5eplay.com" in expression
            assert 'localStorage.getItem(key)' in expression
            return json.dumps({
                "id": self.request["id"],
                "result": {"result": {"value": players}},
            })

        def close(self):
            pass

    websocket_module = SimpleNamespace(
        create_connection=lambda *_args, **_kwargs: FakeConnection()
    )

    resolved = fivee_monitor._fetch_user_info_in_page(
        "ws://127.0.0.1/devtools/page/1", roster, websocket_module
    )

    assert len(resolved) == 10
    assert resolved[roster[0]]["username"] == "Player 1"
    assert set(resolved[roster[0]]) == {"uuid", "username", "steamid", "domain"}


def test_selected_map_is_read_only_for_the_exact_cached_match(monkeypatch):
    class FakeConnection:
        def __init__(self):
            self.request = None

        def send(self, raw):
            self.request = json.loads(raw)

        def recv(self):
            assert "Recentcompetitioninformation" in self.request["params"]["expression"]
            return json.dumps({
                "id": self.request["id"],
                "result": {"result": {"value": "de_dust2"}},
            })

        def close(self):
            pass

    websocket_module = SimpleNamespace(
        create_connection=lambda *_args, **_kwargs: FakeConnection()
    )
    monkeypatch.setattr(
        fivee_monitor.maps, "available_maps", lambda: ["de_dust2", "de_mirage"]
    )

    assert fivee_monitor._matching_map_in_page(
        "ws://127.0.0.1/devtools/page/1", "match_123", websocket_module
    ) == "de_dust2"


def test_cdp_targets_only_include_verified_fivee_pages(monkeypatch):
    targets = [
        {
            "id": "main",
            "type": "page",
            "url": "https://view-arena.5eplay.com/home/room",
            "webSocketDebuggerUrl": "ws://127.0.0.1/main",
        },
        {
            "id": "blank",
            "type": "page",
            "url": "",
            "webSocketDebuggerUrl": "ws://127.0.0.1/blank",
        },
        {
            "id": "worker",
            "type": "worker",
            "url": "https://view-arena.5eplay.com/worker.js",
            "webSocketDebuggerUrl": "ws://127.0.0.1/worker",
        },
    ]

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return targets

    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=False,
        http_session=SimpleNamespace(get=lambda *_args, **_kwargs: FakeResponse()),
        websocket_module=object(),
    )
    monkeypatch.setattr(fivee_monitor, "cdp_listener_is_5e", lambda _port: True)

    assert [target["id"] for target in service._cdp_targets()] == ["main"]


def test_cdp_listener_must_be_owned_by_fivee(monkeypatch):
    monkeypatch.setattr(fivee_monitor.sys, "platform", "win32")

    def fake_run(command, **_kwargs):
        if command[0] == "netstat.exe":
            return SimpleNamespace(
                returncode=0,
                stdout="TCP 127.0.0.1:9222 0.0.0.0:0 LISTENING 321\n",
            )
        return SimpleNamespace(
            returncode=0,
            stdout='"5EClient.exe","321","Console","1","100 K"\n',
        )

    monkeypatch.setattr(fivee_monitor.subprocess, "run", fake_run)

    assert fivee_monitor.cdp_listener_is_5e(9222) is True


def test_unknown_process_state_does_not_claim_fivee_is_stopped(monkeypatch):
    monkeypatch.setattr(fivee_monitor.sys, "platform", "win32")
    monkeypatch.setattr(
        fivee_monitor.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stdout=""),
    )
    monkeypatch.setattr(
        fivee_monitor, "_fivee_running_via_powershell", lambda: None
    )

    assert fivee_monitor.is_5e_running() is None


def test_custom_executable_is_validated_saved_and_discovered(monkeypatch, tmp_path):
    executable = tmp_path / "Custom 5E" / "5EClient.exe"
    executable.parent.mkdir()
    executable.write_bytes(b"signed test executable")
    config_path = tmp_path / "data" / "fivee-install.json"
    monkeypatch.setenv("CS_SCOUT_5E_CONFIG", str(config_path))
    monkeypatch.setattr(fivee_monitor, "_official_5e_signature", lambda _path: True)

    configured = fivee_monitor.configure_5e_executable(executable)
    located = fivee_monitor.locate_5e_executable()

    assert configured["ready"] is True
    assert json.loads(config_path.read_text(encoding="utf-8"))["executable"] == str(
        executable.resolve()
    )
    assert located["found"] is True
    assert located["source"] == "saved"
    assert located["path"] == str(executable.resolve())


def test_custom_executable_rejects_wrong_file_or_signature(monkeypatch, tmp_path):
    wrong_name = tmp_path / "client.exe"
    wrong_name.write_bytes(b"not 5e")
    assert fivee_monitor.configure_5e_executable(wrong_name)["code"] == "wrong_file"

    executable = tmp_path / "5EClient.exe"
    executable.write_bytes(b"not signed")
    monkeypatch.setattr(fivee_monitor, "_official_5e_signature", lambda _path: False)
    assert fivee_monitor.configure_5e_executable(executable)["code"] == "invalid_signature"


def test_supervisor_launches_discovered_non_default_client(monkeypatch):
    launched = []
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=True, cdp_port=9222, websocket_module=object()
    )
    monkeypatch.setattr(service, "_cdp_targets", lambda: [])
    monkeypatch.setattr(fivee_monitor, "is_5e_running", lambda: False)
    monkeypatch.setattr(fivee_monitor, "locate_5e_executable", lambda: {
        "found": True,
        "path": r"D:\\Games\\5E\\5EClient.exe",
        "source": "saved",
        "message": "ready",
    })
    monkeypatch.setattr(fivee_monitor, "_loopback_port_in_use", lambda _port: False)
    monkeypatch.setattr(
        fivee_monitor, "launch_5e_with_cdp",
        lambda executable, port: launched.append((executable, port)),
    )

    service._supervisor_iteration()

    assert launched == [(r"D:\\Games\\5E\\5EClient.exe", 9222)]
    snapshot = service.snapshot()
    assert snapshot["phase"] == "connecting"
    assert snapshot["connection_code"] == "launching"
    assert snapshot["executable_found"] is True


def test_supervisor_chooses_free_port_when_default_is_occupied(monkeypatch):
    launched = []
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=True, cdp_port=9222, websocket_module=object()
    )
    monkeypatch.setattr(service, "_cdp_targets", lambda: [])
    monkeypatch.setattr(fivee_monitor, "is_5e_running", lambda: False)
    monkeypatch.setattr(fivee_monitor, "locate_5e_executable", lambda: {
        "found": True, "path": r"E:\\5E\\5EClient.exe", "source": "saved",
        "message": "ready",
    })
    monkeypatch.setattr(fivee_monitor, "_loopback_port_in_use", lambda _port: True)
    monkeypatch.setattr(fivee_monitor, "cdp_listener_is_5e", lambda _port: False)
    monkeypatch.setattr(fivee_monitor, "_free_loopback_port", lambda: 19333)
    monkeypatch.setattr(
        fivee_monitor, "launch_5e_with_cdp",
        lambda executable, port: launched.append((executable, port)),
    )

    service._supervisor_iteration()

    assert launched == [(r"E:\\5E\\5EClient.exe", 19333)]
    assert service.snapshot()["cdp_port"] == 19333


def test_running_client_without_cdp_stops_connecting_forever(monkeypatch):
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=True, websocket_module=object()
    )
    monkeypatch.setattr(service, "_cdp_targets", lambda: [])
    monkeypatch.setattr(fivee_monitor, "is_5e_running", lambda: True)

    service._supervisor_iteration()

    snapshot = service.snapshot()
    assert snapshot["phase"] == "manual"
    assert snapshot["connection_code"] == "client_running_without_cdp"
    assert snapshot["manual_fallback"] is True
    assert "CDP" in snapshot["last_error"]


def test_running_client_relaunches_once_after_user_exits(monkeypatch):
    launched = []
    running_states = iter((True, False, False))
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=True, cdp_port=9222, websocket_module=object()
    )
    monkeypatch.setattr(service, "_cdp_targets", lambda: [])
    monkeypatch.setattr(
        fivee_monitor, "is_5e_running", lambda: next(running_states)
    )
    monkeypatch.setattr(fivee_monitor, "locate_5e_executable", lambda: {
        "found": True,
        "path": r"D:\\Games\\5E\\5EClient.exe",
        "source": "saved",
        "message": "ready",
    })
    monkeypatch.setattr(fivee_monitor, "_loopback_port_in_use", lambda _port: False)
    monkeypatch.setattr(
        fivee_monitor, "launch_5e_with_cdp",
        lambda executable, port: launched.append((executable, port)),
    )

    service._supervisor_iteration()
    assert service.snapshot()["connection_code"] == "client_running_without_cdp"

    service._supervisor_iteration()
    assert launched == []
    assert service.snapshot()["connection_code"] == "relaunch_pending"

    service._next_launch_attempt = 0.0
    service._supervisor_iteration()
    assert launched == [(r"D:\\Games\\5E\\5EClient.exe", 9222)]
    assert service.snapshot()["connection_code"] == "launching"


def test_failed_controlled_relaunch_does_not_loop(monkeypatch):
    launched = []
    running_states = iter((True, False, False, True, False))
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=True, cdp_port=9222, websocket_module=object()
    )
    monkeypatch.setattr(service, "_cdp_targets", lambda: [])
    monkeypatch.setattr(
        fivee_monitor, "is_5e_running", lambda: next(running_states)
    )
    monkeypatch.setattr(fivee_monitor, "locate_5e_executable", lambda: {
        "found": True,
        "path": r"D:\\Games\\5E\\5EClient.exe",
        "source": "saved",
        "message": "ready",
    })
    monkeypatch.setattr(fivee_monitor, "_loopback_port_in_use", lambda _port: False)
    monkeypatch.setattr(
        fivee_monitor, "launch_5e_with_cdp",
        lambda executable, port: launched.append((executable, port)),
    )

    service._supervisor_iteration()
    service._supervisor_iteration()
    service._next_launch_attempt = 0.0
    service._supervisor_iteration()
    assert len(launched) == 1

    service._launch_started_at = fivee_monitor.time.monotonic() - (
        fivee_monitor.CLIENT_LAUNCH_TIMEOUT + 1
    )
    service._supervisor_iteration()
    assert service.snapshot()["connection_code"] == "client_running_without_cdp"
    service._supervisor_iteration()

    snapshot = service.snapshot()
    assert len(launched) == 1
    assert snapshot["connection_code"] == "relaunch_failed"
    assert snapshot["manual_fallback"] is True


def test_reentering_automatic_mode_resets_relaunch_limit():
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=True, websocket_module=object()
    )
    with service._lock:
        service._last_launch_failed = True
        service._exit_relaunches = fivee_monitor.MAX_EXIT_RELAUNCHES
        service._state.update({
            "phase": "manual",
            "client_running": False,
            "connection_code": "relaunch_failed",
        })

    service.configure(max_demos=6, mode="normal")

    assert service._last_launch_failed is False
    assert service._exit_relaunches == 0


@pytest.mark.parametrize("success", [False, True])
def test_completed_analysis_keeps_confirmed_roster_for_retry(success):
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=False, websocket_module=object()
    )
    targets = [{
        "uuid": _uuid(index),
        "username": f"Opponent {index}",
        "domain": f"opponent-{index}",
        "steamid": f"7656119800000{index:04d}",
        "team": "t2",
    } for index in range(1, 6)]
    with service._lock:
        service._active_match_id = "match_123"
        service._state.update({
            "phase": "awaiting_confirmation",
            "current_match_id": "match_123",
            "map": "de_mirage",
            "targets": targets,
        })

    service.mark_analysis_started(17)
    service.finish_analysis(
        success=success,
        message="分析完成" if success else "分析失败",
    )

    snapshot = service.snapshot()
    assert snapshot["phase"] == "awaiting_confirmation"
    assert snapshot["analysis_active"] is False
    assert snapshot["analysis_id"] == 17
    assert "重新分析" in snapshot["message"] or "重试" in snapshot["message"]
    assert service._active_match_id == ""
    assert service._seen_ids == ["match_123"]
    assert service.analysis_payload()["usernames"] == [
        f"Opponent {index}" for index in range(1, 6)
    ]


def test_cdp_targets_fall_back_to_other_fivee_subdomain_when_primary_missing(monkeypatch):
    targets = [
        {
            "id": "sub",
            "type": "page",
            "url": "https://arena-v2.5eplay.com/match",
            "webSocketDebuggerUrl": "ws://127.0.0.1/sub",
        },
        {
            "id": "evil",
            "type": "page",
            "url": "https://not5eplay.com/match",
            "webSocketDebuggerUrl": "ws://127.0.0.1/evil",
        },
        {
            "id": "worker",
            "type": "worker",
            "url": "https://arena-v2.5eplay.com/worker.js",
            "webSocketDebuggerUrl": "ws://127.0.0.1/worker",
        },
    ]

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return targets

    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=False,
        http_session=SimpleNamespace(get=lambda *_args, **_kwargs: FakeResponse()),
        websocket_module=object(),
    )
    monkeypatch.setattr(fivee_monitor, "cdp_listener_is_5e", lambda _port: True)

    assert [target["id"] for target in service._cdp_targets()] == ["sub"]


def test_resolve_match_publishes_prep_enriches_kd_and_triggers_auto_analyze_once(monkeypatch):
    team_1 = [_uuid(i) for i in range(1, 6)]
    team_2 = [_uuid(i) for i in range(6, 11)]
    roster = team_1 + team_2
    triggered = []

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    class FakeHttp:
        def post(self, url, json=None, **_kwargs):
            if "elo/info/batch" in url:
                return FakeResponse({
                    "code": 0,
                    "data": {
                        uid: {
                            "modes": {
                                "9": {
                                    "elo": 1850 + idx,
                                    "matchTotal": 25,
                                    "specialData": '{"match_data":[{"is_win":1,"match_id":"m1","change_elo":20}]}',
                                }
                            }
                        }
                        for idx, uid in enumerate(roster, 1)
                    },
                })
            if "map-ext/batch" in url:
                return FakeResponse({
                    "code": 0,
                    "data": {
                        uid: {
                            "de_mirage": {
                                "matchTotal": "10",
                                "winTotal": "6",
                                "perWin": 0.6,
                                "rating": 1.12,
                                "adr": 82.0,
                                "rws": 10.8,
                            }
                        }
                        for uid in roster
                    },
                })
            return FakeResponse({
                "code": 0,
                "data": {
                    uid: {
                        "uuid": uid,
                        "username": f"Player{idx}",
                        "domain": f"player-{idx}",
                        "steam_id": f"7656119800000{idx:04d}",
                    }
                    for idx, uid in enumerate(roster, 1)
                },
            })

        def get(self, url, **_kwargs):
            if "match/list" in url:
                return FakeResponse({
                    "code": 0,
                    "data": [
                        {"kill": "24", "death": "16", "round_total": "24", "is_win": "1"},
                    ],
                })
            return FakeResponse({})

    monkeypatch.setattr(fivee_monitor.maps, "available_maps", lambda: ["de_mirage"])
    monkeypatch.setattr(fivee_monitor.api_client, "get_match_detail", lambda _mid: {})
    monkeypatch.setattr(fivee_monitor, "_fetch_user_info_in_page", lambda *_a, **_kw: {})
    monkeypatch.setattr(fivee_monitor, "_matching_map_in_page", lambda *_a, **_kw: "")

    done_event = fivee_monitor.threading.Event()

    def on_auto(svc):
        triggered.append(svc.snapshot()["current_match_id"])
        done_event.set()

    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=False,
        auto_analyze=True,
        on_auto_analyze=on_auto,
        enrich_stats=True,
        http_session=FakeHttp(),
        websocket_module=object(),
    )

    match = {
        "match_id": "g161-auto-1",
        "map": "de_mirage",
        "team_1": team_1,
        "team_2": team_2,
        "self_uuid": team_1[0],
        "team_1_rooms": [team_1[:2], team_1[2:]],
        "team_2_rooms": [team_2],
        "target_ws_url": "",
    }
    service._resolve_match(match)
    assert done_event.wait(timeout=3.0)
    # Wait briefly for background enrichment thread using FakeHttp.
    for _ in range(40):
        prep = service.snapshot().get("prep")
        if prep and prep["teams"][0]["players"][0].get("kd") == 1.5:
            break
        fivee_monitor.time.sleep(0.05)

    snapshot = service.snapshot()
    assert snapshot["phase"] == "awaiting_confirmation"
    assert triggered == ["g161-auto-1"]
    prep = snapshot["prep"]
    assert prep["available"] is True
    assert prep["source"] == "fivee"
    assert prep["map"] == "de_mirage"
    assert [t["label"] for t in prep["teams"]] == ["ours", "theirs"]
    p1 = prep["teams"][0]["players"][0]
    assert p1["score"] == 1851
    assert p1["kd"] == 1.5
    assert p1["we_avg"] == 10.8
    assert p1["party_size"] == 2

    # Completing analysis returns to awaiting_confirmation without re-triggering auto_analyze.
    service.mark_analysis_started(99)
    service.finish_analysis(success=True, message="完成")
    service._maybe_trigger_auto_analyze("g161-auto-1", "de_mirage")
    assert triggered == ["g161-auto-1"]


def test_capture_fallback_queues_match_and_sets_watchdog_warning(monkeypatch):
    roster = [_uuid(i) for i in range(1, 11)]
    queued = []
    monkeypatch.setattr(fivee_monitor.maps, "available_maps", lambda: ["de_mirage"])

    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=False,
        capture_responses=True,
        enrich_stats=False,
        websocket_module=object(),
    )
    monkeypatch.setattr(service, "_queue_match", lambda match: queued.append(match))

    sent = []

    class FakeConn:
        def send(self, raw):
            sent.append(json.loads(raw))

    conn = FakeConn()
    # First verify zero-event watchdog after 20 ignored URLs.
    for idx in range(20):
        service._handle_capture_message(
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": f"ign-{idx}",
                    "request": {"url": f"https://example.com/static/{idx}.js"},
                },
            },
            conn,
            ws_url="ws://127.0.0.1/main",
        )
    assert service.snapshot()["capture"].get("watchdog_warning") is True

    # Feed user_info + elo_info_batch for 10 UUIDs -> fallback match queued and watchdog cleared.
    def deliver(req_id, url, req_body, resp_body):
        service._handle_capture_message(
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": req_id,
                    "request": {"url": url, "method": "POST", "postData": json.dumps(req_body)},
                },
            },
            conn,
            ws_url="ws://127.0.0.1/main",
        )
        service._handle_capture_message(
            {"method": "Network.loadingFinished", "params": {"requestId": req_id}},
            conn,
            ws_url="ws://127.0.0.1/main",
        )
        cmd = sent[-1]
        service._handle_capture_message(
            {
                "id": cmd["id"],
                "result": {"body": json.dumps(resp_body), "base64Encoded": False},
            },
            conn,
            ws_url="ws://127.0.0.1/main",
        )

    deliver(
        "r-user",
        "https://platform-api.5eplay.com/api/user/info",
        {"uuids": roster},
        {
            "code": 0,
            "data": {
                uid: {"uuid": uid, "username": f"P{i}", "domain": f"p{i}", "steam_id": f"7656119800000{i:04d}"}
                for i, uid in enumerate(roster, 1)
            },
        },
    )
    deliver(
        "r-elo",
        "https://gate.5eplay.com/cranenew/http/api/data/player/elo/info/batch",
        {"user": roster, "match_mode": [9]},
        {"code": 0, "data": {uid: {"modes": {"9": {"elo": 1750}}} for uid in roster}},
    )

    assert len(queued) == 1
    assert queued[0]["source"] == "cdp_capture"
    assert queued[0]["team_1"] == roster[:5]
    assert queued[0]["team_2"] == roster[5:]
    assert queued[0]["target_ws_url"] == "ws://127.0.0.1/main"
    assert "watchdog_warning" not in service.snapshot()["capture"]


def test_pending_map_detected_after_bp_refreshes_prep_and_triggers_auto_analyze(monkeypatch):
    team_1 = [_uuid(i) for i in range(1, 6)]
    team_2 = [_uuid(i) for i in range(6, 11)]
    roster = team_1 + team_2
    triggered = []
    done_event = fivee_monitor.threading.Event()

    monkeypatch.setattr(fivee_monitor.maps, "available_maps", lambda: ["de_mirage", "de_dust2"])
    monkeypatch.setattr(fivee_monitor.api_client, "get_match_detail", lambda _mid: {})
    monkeypatch.setattr(fivee_monitor, "_fetch_user_info_in_page", lambda *_a, **_kw: {})
    # At match-found, BP has not finished yet -> no map in page.
    map_polls = iter(["", "de_mirage"])
    monkeypatch.setattr(fivee_monitor, "_matching_map_in_page", lambda *_a, **_kw: next(map_polls))

    def on_auto(svc):
        triggered.append((svc.snapshot()["current_match_id"], svc.snapshot()["map"]))
        done_event.set()

    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=False,
        auto_analyze=True,
        on_auto_analyze=on_auto,
        enrich_stats=False,
        websocket_module=object(),
    )
    with service._capture_lock:
        service._aggregator.ingest_user_info({
            uid: {"uuid": uid, "username": f"P{i}", "domain": f"p-{i}", "steam_id": f"7656119800000{i:04d}"}
            for i, uid in enumerate(roster, 1)
        })
        service._aggregator.ingest_map_ext({
            uid: {
                "de_mirage": {"matchTotal": "10", "winTotal": "6", "perWin": 0.6, "rating": 1.1, "adr": 80.0, "rws": 10.5},
                "de_dust2": {"matchTotal": "8", "winTotal": "4", "perWin": 0.5, "rating": 1.0, "adr": 75.0, "rws": 9.5},
            }
            for uid in roster
        })

    service._resolve_match({
        "match_id": "g161-bp-1",
        "map": "",
        "team_1": team_1,
        "team_2": team_2,
        "self_uuid": team_1[0],
        "target_ws_url": "ws://127.0.0.1/main",
    })
    service._active_target_ws_url = "ws://127.0.0.1/main"

    snap_before = service.snapshot()
    assert snap_before["phase"] == "awaiting_confirmation"
    assert snap_before["needs_map"] is True
    assert snap_before["map"] is None
    assert snap_before["prep"]["teams"][0]["players"][0]["map_win_rate"] is None
    assert triggered == []

    # Next supervisor tick polls _matching_map_in_page -> BP finished with de_mirage!
    service._poll_pending_map()
    assert done_event.wait(timeout=3.0)

    snap_after = service.snapshot()
    assert snap_after["map"] == "de_mirage"
    assert snap_after["needs_map"] is False
    assert snap_after["prep"]["map"] == "de_mirage"
    assert snap_after["prep"]["teams"][0]["players"][0]["map_win_rate"] == 0.6
    assert triggered == [("g161-bp-1", "de_mirage")]


def test_fivee_service_configure_and_payload_track_time_window():
    service = fivee_monitor.FiveEAutoScoutService(auto_launch=False)
    assert service.snapshot()["window_start_s"] == 0.0
    assert service.snapshot()["window_end_s"] == 20.0

    # Omitting window keeps existing configured response shape without window keys
    plain = service.configure(max_demos=5, mode="fast")
    assert plain == {"max_demos": 5, "mode": "fast", "busy": False}

    configured = service.configure(
        max_demos=6, mode="normal", window_start_s=15, window_end_s=45
    )
    assert configured == {
        "max_demos": 6,
        "mode": "normal",
        "busy": False,
        "window_start_s": 15.0,
        "window_end_s": 45.0,
    }
    snap = service.snapshot()
    assert snap["window_start_s"] == 15.0
    assert snap["window_end_s"] == 45.0

    service._update(
        phase="awaiting_confirmation",
        map="de_mirage",
        targets=[
            {
                "username": f"Opp{i}",
                "domain": f"opp{i}",
                "steamid": f"7656119800000000{i}",
                "uuid": _uuid(i),
            }
            for i in range(1, 6)
        ],
    )
    payload = service.analysis_payload()
    assert payload is not None
    assert payload["window_start_s"] == 15.0
    assert payload["window_end_s"] == 45.0

    with pytest.raises(ValueError):
        service.configure(max_demos=6, mode="normal", window_start_s=40, window_end_s=20)


def test_launch_cancelled_is_not_overwritten_as_relaunch_failed(monkeypatch):
    attempts = []
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=True, cdp_port=9222, websocket_module=object()
    )
    monkeypatch.setattr(service, "_cdp_targets", lambda: [])
    monkeypatch.setattr(fivee_monitor, "is_5e_running", lambda: False)
    monkeypatch.setattr(fivee_monitor, "locate_5e_executable", lambda: {
        "found": True,
        "path": r"C:\Program Files\5EClient\5EClient.exe",
        "source": "default",
        "message": "ready",
    })
    monkeypatch.setattr(fivee_monitor, "_loopback_port_in_use", lambda _port: False)

    def decline_uac(executable, port):
        attempts.append((executable, port))
        raise OSError(5, "Windows did not start 5E with elevation")

    monkeypatch.setattr(fivee_monitor, "launch_5e_with_cdp", decline_uac)

    service._supervisor_iteration()
    first = service.snapshot()
    assert first["connection_code"] == "launch_cancelled"
    assert first["needs_executable"] is False
    assert first["executable_found"] is True
    assert first["launched_by_scout"] is False

    # Next supervisor tick must preserve launch_cancelled instead of overwriting with relaunch_failed
    service._supervisor_iteration()
    second = service.snapshot()
    assert len(attempts) == 1
    assert second["connection_code"] == "launch_cancelled"
    assert second["needs_executable"] is False
    assert second["manual_fallback"] is True
    assert second["launched_by_scout"] is False


def test_launch_timeout_and_invalid_signature_stay_distinct(monkeypatch):
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=True, cdp_port=9222, websocket_module=object()
    )
    monkeypatch.setattr(service, "_cdp_targets", lambda: [])
    monkeypatch.setattr(fivee_monitor, "is_5e_running", lambda: False)
    monkeypatch.setattr(fivee_monitor, "locate_5e_executable", lambda: {
        "found": True,
        "path": r"C:\Program Files\5EClient\5EClient.exe",
        "source": "default",
        "message": "ready",
    })
    monkeypatch.setattr(fivee_monitor, "_loopback_port_in_use", lambda _port: False)
    monkeypatch.setattr(fivee_monitor, "launch_5e_with_cdp", lambda *_args: None)

    service._supervisor_iteration()
    service._launch_started_at = fivee_monitor.time.monotonic() - (
        fivee_monitor.CLIENT_LAUNCH_TIMEOUT + 1
    )
    service._supervisor_iteration()
    service._supervisor_iteration()
    snap_timeout = service.snapshot()
    assert snap_timeout["connection_code"] == "launch_timeout"
    assert snap_timeout["needs_executable"] is False
    assert snap_timeout["launched_by_scout"] is False

    # Now verify invalid signature sets needs_executable=True and persists across ticks
    service.configure(max_demos=6, mode="normal", retry_launch=True)

    def bad_sig(*_args):
        raise PermissionError("bad signature")

    monkeypatch.setattr(fivee_monitor, "launch_5e_with_cdp", bad_sig)
    service._supervisor_iteration()
    service._supervisor_iteration()
    snap_sig = service.snapshot()
    assert snap_sig["connection_code"] == "invalid_signature"
    assert snap_sig["needs_executable"] is True


def test_settings_configure_does_not_reset_launch_failure_without_retry():
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=True, websocket_module=object()
    )
    with service._lock:
        service._record_launch_failure(
            connection_code="launch_cancelled",
            message="未确认 5E 管理员权限，可重试启动或切换手动模式",
            last_error="Windows elevation prompt was declined",
            needs_executable=False,
        )
        service._state.update({
            "phase": "manual",
            "client_running": False,
            "connection_code": "launch_cancelled",
            "manual_fallback": True,
        })

    service.configure(
        max_demos=4,
        mode="fast",
        window_start_s=0,
        window_end_s=115,
        retry_launch=False,
    )
    assert service._last_launch_failed is True
    assert service.snapshot()["phase"] == "manual"
    assert service.snapshot()["max_demos"] == 4
    assert service.snapshot()["mode"] == "fast"
    assert service.snapshot()["window_end_s"] == 115.0

    service.configure(max_demos=4, mode="fast", retry_launch=True)
    assert service._last_launch_failed is False
    assert service.snapshot()["phase"] == "connecting"
    assert service.snapshot()["connection_code"] == "retrying_launch"


def test_default_auto_launch_is_false_and_env_opt_in(monkeypatch):
    monkeypatch.delenv("CS_SCOUT_5E_AUTO_LAUNCH", raising=False)
    default_svc = fivee_monitor.FiveEAutoScoutService(websocket_module=object())
    assert default_svc.auto_launch is False

    for false_val in ("0", "false", "no", "off"):
        monkeypatch.setenv("CS_SCOUT_5E_AUTO_LAUNCH", false_val)
        assert fivee_monitor.FiveEAutoScoutService(websocket_module=object()).auto_launch is False

    for true_val in ("1", "true", "YES", "on"):
        monkeypatch.setenv("CS_SCOUT_5E_AUTO_LAUNCH", true_val)
        assert fivee_monitor.FiveEAutoScoutService(websocket_module=object()).auto_launch is True


def test_passive_supervisor_states_without_auto_launch(monkeypatch):
    launched = []
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=False, cdp_port=9222, websocket_module=object()
    )
    monkeypatch.setattr(
        fivee_monitor, "launch_5e_with_cdp",
        lambda executable, port, **_kw: launched.append((executable, port)),
    )

    # 1. Not running + exe not found -> standby / executable_not_found
    monkeypatch.setattr(service, "_cdp_targets", lambda: [])
    monkeypatch.setattr(fivee_monitor, "is_5e_running", lambda: False)
    monkeypatch.setattr(fivee_monitor, "locate_5e_executable", lambda: {
        "found": False,
        "path": "",
        "source": "",
        "message": "未找到 5E 客户端，请选择 5EClient.exe",
    })
    service._supervisor_iteration()
    snap = service.snapshot()
    assert snap["phase"] == "standby"
    assert snap["connection_code"] == "executable_not_found"
    assert snap["needs_executable"] is True
    assert snap["executable_found"] is False
    assert snap["executable_path"] == ""
    assert snap["manual_fallback"] is False
    assert launched == []

    # 2. Not running + exe found -> standby / client_not_running (no auto-launch!)
    monkeypatch.setattr(fivee_monitor, "locate_5e_executable", lambda: {
        "found": True,
        "path": r"D:\Games\5E\5EClient.exe",
        "source": "saved",
        "message": "已找到 5E 客户端",
    })
    service._supervisor_iteration()
    snap = service.snapshot()
    assert snap["phase"] == "standby"
    assert snap["connection_code"] == "client_not_running"
    assert snap["needs_executable"] is False
    assert snap["executable_found"] is True
    assert snap["executable_path"] == r"D:\Games\5E\5EClient.exe"
    assert snap["manual_fallback"] is False
    assert snap["message"] == "5E 未启动，请点击打开 5E"
    assert launched == []

    # 3. Running without CDP -> standby / client_running_without_cdp
    monkeypatch.setattr(fivee_monitor, "is_5e_running", lambda: True)
    service._supervisor_iteration()
    snap = service.snapshot()
    assert snap["phase"] == "standby"
    assert snap["connection_code"] == "client_running_without_cdp"
    assert snap["auto_available"] is False
    assert snap["manual_fallback"] is False
    assert snap["client_running"] is True
    assert snap["cdp_listening"] is False
    assert snap["message"] == "5E 未开启监听，请点击重启 5E"
    assert launched == []

    # 4. CDP targets connected -> waiting / connected
    monkeypatch.setattr(
        service, "_cdp_targets",
        lambda: [{"id": "main", "webSocketDebuggerUrl": "ws://127.0.0.1/main"}],
    )
    monkeypatch.setattr(service, "_start_target_workers", lambda _targets: None)
    with service._lock:
        service._connected_target_ids.add("main")
    service._supervisor_iteration()
    snap = service.snapshot()
    assert snap["phase"] == "waiting"
    assert snap["connection_code"] == "connected"
    assert snap["auto_available"] is True
    assert snap["manual_fallback"] is False
    assert snap["client_running"] is True
    assert snap["cdp_listening"] is True


def test_passive_choose_executable_transitions_to_standby_without_launching(monkeypatch):
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=False, websocket_module=object()
    )
    monkeypatch.setattr(fivee_monitor, "choose_5e_executable", lambda: {
        "selected": True,
        "cancelled": False,
        "executable": {
            "ready": True,
            "code": "ready",
            "message": "已记住 5E 客户端位置",
            "path": r"D:\5E\5EClient.exe",
        },
    })
    monkeypatch.setattr(fivee_monitor, "is_5e_running", lambda: False)
    service.choose_executable()
    snap = service.snapshot()
    assert snap["phase"] == "standby"
    assert snap["connection_code"] == "client_not_running"
    assert snap["executable_found"] is True
    assert snap["needs_executable"] is False
    assert snap["executable_path"] == r"D:\5E\5EClient.exe"

    monkeypatch.setattr(fivee_monitor, "is_5e_running", lambda: True)
    service.choose_executable()
    snap_running = service.snapshot()
    assert snap_running["phase"] == "standby"
    assert snap_running["connection_code"] == "client_running_without_cdp"
    assert snap_running["client_running"] is True


def test_connection_state_standby_clears_candidate_match_fields():
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=False, websocket_module=object()
    )
    with service._lock:
        service._state.update({
            "phase": "error",
            "current_match_id": None,
            "roster_count": 10,
            "self_player": {"uuid": _uuid(1)},
            "targets": [{"username": "A"}],
            "team_options": [{"id": "t1"}],
        })

    service._connection_state(
        phase="standby",
        message="5E 未启动，请点击打开 5E",
        connection_code="client_not_running",
    )
    snap = service.snapshot()
    assert snap["phase"] == "standby"
    assert snap["current_match_id"] is None
    assert snap["roster_count"] == 0
    assert snap["self_player"] is None
    assert snap["targets"] == []
    assert snap["team_options"] == []


def test_launch_5e_with_cdp_restart_runs_single_elevated_powershell_script(monkeypatch, tmp_path):
    exe = tmp_path / "5EClient.exe"
    exe.write_bytes(b"signed")
    monkeypatch.setattr(fivee_monitor.sys, "platform", "win32")
    monkeypatch.setattr(fivee_monitor, "_official_5e_signature", lambda _p: True)

    popen_calls = []
    monkeypatch.setattr(
        fivee_monitor.subprocess, "Popen",
        lambda *args, **kwargs: popen_calls.append((args, kwargs)),
    )

    shell_calls = []

    class FakeShellExecute:
        restype = None

        def __call__(self, hwnd, verb, file_path, params, directory, show_cmd):
            shell_calls.append((hwnd, verb, file_path, params, directory, show_cmd))
            return 42

    import ctypes
    fake_shell = SimpleNamespace(ShellExecuteW=FakeShellExecute())
    fake_windll = SimpleNamespace(shell32=fake_shell)
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)

    fivee_monitor.launch_5e_with_cdp(str(exe), 19222, restart=True)

    assert popen_calls == []
    assert len(shell_calls) == 1
    _hwnd, verb, file_path, params, _directory, show_cmd = shell_calls[0]
    assert verb == "runas"
    assert file_path.casefold().endswith("powershell.exe")
    assert show_cmd == 0
    assert "-WindowStyle Hidden" in params
    encoded = params.split("-EncodedCommand ")[1].strip().strip('"')
    script = base64.b64decode(encoded).decode("utf-16le")
    assert "Get-Process -Name 5EClient -ErrorAction SilentlyContinue" in script
    assert ".CloseMainWindow()" in script
    assert "AddSeconds(3)" in script
    assert "Stop-Process -Name 5EClient -Force -ErrorAction SilentlyContinue" in script
    assert "AddSeconds(5)" in script
    assert "ProcessStartInfo" in script
    assert "UseShellExecute=$false" in script
    assert "CreateNoWindow=$true" in script
    assert "BeginOutputReadLine()" in script
    assert "BeginErrorReadLine()" in script
    b64_payload = script.split("FromBase64String('")[1].split("')")[0]
    launch_payload = json.loads(base64.b64decode(b64_payload).decode("utf-8"))
    assert launch_payload["path"] == str(exe.resolve())
    assert launch_payload["arguments"] == (
        "--remote-debugging-port=19222 --remote-debugging-address=127.0.0.1"
    )

    # restart=False uses direct Popen when elevation is not required
    fivee_monitor.launch_5e_with_cdp(str(exe), 19223, restart=False)
    assert len(popen_calls) == 1
    assert popen_calls[0][0][0] == [
        str(exe.resolve()),
        "--remote-debugging-port=19223",
        "--remote-debugging-address=127.0.0.1",
    ]

    # Invalid signature must still reject even with restart=True
    monkeypatch.setattr(fivee_monitor, "_official_5e_signature", lambda _p: False)
    with pytest.raises(PermissionError):
        fivee_monitor.launch_5e_with_cdp(str(exe), 19222, restart=True)


def test_request_client_launch_and_restart_flows(monkeypatch):
    launched = []
    started = []
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=False, cdp_port=9222, websocket_module=object()
    )
    monkeypatch.setattr(service, "start", lambda: started.append(True))

    # Busy rejection
    with service._lock:
        service._state["phase"] = "analyzing"
    busy = service.request_client_launch(restart=False)
    assert busy == {
        "accepted": False,
        "code": "busy",
        "message": "分析进行中，请稍后再操作 5E",
    }

    with service._lock:
        service._state["phase"] = "standby"

    # Executable not found
    monkeypatch.setattr(fivee_monitor, "locate_5e_executable", lambda: {
        "found": False,
        "path": "",
        "source": "",
        "message": "未找到 5E 客户端，请选择 5EClient.exe",
    })
    not_found = service.request_client_launch(restart=False)
    assert not_found == {
        "accepted": False,
        "code": "executable_not_found",
        "needs_executable": True,
        "message": "未找到 5E 客户端，请选择 5EClient.exe",
    }
    assert service.snapshot()["needs_executable"] is True

    # Port occupied by non-5E -> free port selected & restart=True forwarded
    monkeypatch.setattr(fivee_monitor, "locate_5e_executable", lambda: {
        "found": True,
        "path": r"D:\Games\5E\5EClient.exe",
        "source": "saved",
        "message": "ready",
    })
    monkeypatch.setattr(fivee_monitor, "_loopback_port_in_use", lambda _p: True)
    monkeypatch.setattr(fivee_monitor, "cdp_listener_is_5e", lambda _p: False)
    monkeypatch.setattr(fivee_monitor, "_free_loopback_port", lambda: 19444)
    monkeypatch.setattr(
        fivee_monitor, "launch_5e_with_cdp",
        lambda exe, port, *, restart=False: launched.append((exe, port, restart)),
    )

    ok = service.request_client_launch(restart=True)
    assert ok == {
        "accepted": True,
        "action": "restart",
        "code": "restarting",
        "cdp_port": 19444,
        "message": "正在重启 5E，请确认 Windows 权限提示…",
    }
    assert launched == [(r"D:\Games\5E\5EClient.exe", 19444, True)]
    assert started == [True]
    snap = service.snapshot()
    assert snap["phase"] == "connecting"
    assert snap["connection_code"] == "restarting"
    assert snap["launched_by_scout"] is True

    # Timeout after 30s transitions to standby/launch_timeout with manual_fallback=False
    monkeypatch.setattr(service, "_cdp_targets", lambda: [])
    monkeypatch.setattr(fivee_monitor, "is_5e_running", lambda: False)
    service._launch_started_at = fivee_monitor.time.monotonic() - (
        fivee_monitor.CLIENT_LAUNCH_TIMEOUT + 1
    )
    service._supervisor_iteration()
    service._supervisor_iteration()
    snap_timeout = service.snapshot()
    assert snap_timeout["phase"] == "standby"
    assert snap_timeout["connection_code"] == "launch_timeout"
    assert snap_timeout["manual_fallback"] is False
    assert snap_timeout["launched_by_scout"] is False

    # configure(..., retry_launch=True) must NOT auto-launch when auto_launch=False
    service.configure(max_demos=6, mode="fast", retry_launch=True)
    assert service.snapshot()["phase"] == "standby"
    assert len(launched) == 1


def test_request_client_launch_error_mapping(monkeypatch):
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=False, cdp_port=9222, websocket_module=object()
    )
    monkeypatch.setattr(fivee_monitor, "locate_5e_executable", lambda: {
        "found": True,
        "path": r"D:\Games\5E\5EClient.exe",
        "source": "saved",
        "message": "ready",
    })
    monkeypatch.setattr(fivee_monitor, "_loopback_port_in_use", lambda _p: False)
    monkeypatch.setattr(service, "_cdp_targets", lambda: [])
    monkeypatch.setattr(fivee_monitor, "is_5e_running", lambda: False)

    def raise_perm(*_a, **_kw):
        raise PermissionError("bad sig")

    monkeypatch.setattr(fivee_monitor, "launch_5e_with_cdp", raise_perm)
    res_sig = service.request_client_launch(restart=False)
    assert res_sig["accepted"] is False
    assert res_sig["code"] == "invalid_signature"
    assert service.snapshot()["phase"] == "standby"
    assert service.snapshot()["manual_fallback"] is False
    assert service.snapshot()["needs_executable"] is True

    def raise_cancel(*_a, **_kw):
        raise OSError(5, "declined")

    monkeypatch.setattr(fivee_monitor, "launch_5e_with_cdp", raise_cancel)
    res_cancel = service.request_client_launch(restart=False)
    assert res_cancel["accepted"] is False
    assert res_cancel["code"] == "launch_cancelled"
    assert service.snapshot()["phase"] == "standby"
    assert service.snapshot()["manual_fallback"] is False
    # Subsequent supervisor tick preserves launch_cancelled in standby
    service._supervisor_iteration()
    assert service.snapshot()["connection_code"] == "launch_cancelled"

    def raise_generic(*_a, **_kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(fivee_monitor, "launch_5e_with_cdp", raise_generic)
    res_fail = service.request_client_launch(restart=False)
    assert res_fail["code"] == "launch_failed"
    res_relaunch = service.request_client_launch(restart=True)
    assert res_relaunch["code"] == "relaunch_failed"
    assert service.snapshot()["phase"] == "standby"
    assert service.snapshot()["manual_fallback"] is False


def test_analysis_payload_supports_target_usernames_subset_for_incremental_retry():
    service = fivee_monitor.FiveEAutoScoutService(
        auto_launch=False, websocket_module=object()
    )
    targets = [{
        "uuid": _uuid(index),
        "username": f"Opponent {index}",
        "domain": f"opponent-{index}",
        "steamid": f"7656119800000{index:04d}",
        "team": "t2",
    } for index in range(1, 6)]
    with service._lock:
        service._state.update({
            "phase": "awaiting_confirmation",
            "current_match_id": "match_retry",
            "map": "de_mirage",
            "targets": targets,
        })

    # Full payload requires 5
    full = service.analysis_payload()
    assert full is not None
    assert len(full["usernames"]) == 5

    # Subset matches case-insensitively on username, domain, or steamid
    subset = service.analysis_payload(
        target_usernames=["opponent 2", "OPPONENT-4", "76561198000000005"]
    )
    assert subset is not None
    assert subset["usernames"] == ["Opponent 2", "Opponent 4", "Opponent 5"]
    assert [p["uuid"] for p in subset["player_hints"]] == [
        _uuid(2), _uuid(4), _uuid(5)
    ]

    # Single opponent subset works
    single = service.analysis_payload(target_usernames=["Opponent 1"])
    assert single is not None
    assert single["usernames"] == ["Opponent 1"]

    # Non-matching filter returns None
    assert service.analysis_payload(target_usernames=["NoSuchPlayer"]) is None


