import time
from types import SimpleNamespace

from perfectworld_experiment.web_server import AutoScoutService, create_app


def test_isolated_web_ui_starts_without_touching_watcher():
    app = create_app(start_watcher=False)
    client = app.test_client()

    index = client.get("/")
    assert index.status_code == 200
    assert "无需输入用户名" in index.get_data(as_text=True)

    status = client.get("/api/status")
    assert status.status_code == 200
    assert status.get_json()["platform"] == "perfectworld"
    assert status.get_json()["phase"] == "waiting"

    assert client.get("/core/replay.js").status_code == 200
    assert client.get("/api/player/not-safe").status_code == 404


def test_auto_scout_depth_can_change_only_between_analyses():
    service = AutoScoutService(max_demos=3)

    assert service.configure(max_demos=7) == {"max_demos": 7, "busy": False}
    assert service.snapshot()["max_demos"] == 7

    service._update(phase="analyzing")
    assert service.configure(max_demos=2) == {"max_demos": 7, "busy": True}
    assert service.snapshot()["max_demos"] == 7


def test_auto_scout_requires_confirmation_before_analysis(monkeypatch):
    monkeypatch.setattr(
        "perfectworld_experiment.native_signer.get_dll_status",
        lambda **_kwargs: {
            "ready": True, "code": "ready", "message": "ready",
            "path": "C:/client/plugin/PvpAlive.dll", "source": "test",
        },
    )
    service = AutoScoutService(max_demos=3)

    assert service.request_analysis() == {"accepted": False, "phase": "waiting"}

    service._update(phase="awaiting_confirmation")
    assert service.request_analysis() == {"accepted": True, "phase": "queued"}
    assert service.snapshot()["phase"] == "queued"
    assert service._analysis_requested.is_set()


def test_auto_scout_blocks_analysis_when_official_component_is_unavailable(
    monkeypatch
):
    monkeypatch.setattr(
        "perfectworld_experiment.native_signer.get_dll_status",
        lambda **_kwargs: {
            "ready": False, "code": "invalid_signature",
            "message": "完美平台组件签名无效", "path": None, "source": None,
        },
    )
    service = AutoScoutService(max_demos=3)
    service._update(phase="awaiting_confirmation")

    result = service.request_analysis()

    assert result["accepted"] is False
    assert result["phase"] == "setup_required"
    assert result["error"] == "完美平台组件签名无效"
    # A missing component blocks the analysis, but it must not erase the
    # detected match: log-based detection works without the component.
    assert service.snapshot()["phase"] == "awaiting_confirmation"
    assert service.snapshot()["signer"]["ready"] is False


def test_missing_component_keeps_detection_phase(monkeypatch):
    monkeypatch.setattr(
        "perfectworld_experiment.native_signer.get_dll_status",
        lambda **_kwargs: {
            "ready": False, "code": "not_found",
            "message": "未找到完美平台组件", "path": None, "source": None,
        },
    )
    service = AutoScoutService(max_demos=3)
    service._update(phase="awaiting_confirmation")

    signer = service.refresh_signer_status()

    assert signer["ready"] is False
    assert service.snapshot()["phase"] == "awaiting_confirmation"
    assert service.snapshot()["signer"]["message"] == "未找到完美平台组件"


def test_auto_scout_detects_matches_without_ready_component(monkeypatch):
    """Log-based detection must not wait for the official component."""
    monkeypatch.setattr(
        "perfectworld_experiment.native_signer.get_dll_status",
        lambda **_kwargs: {
            "ready": False, "code": "not_found",
            "message": "未找到完美平台组件", "path": None, "source": None,
        },
    )
    local = SimpleNamespace(current_match=SimpleNamespace(
        match_id="match-1", map_name="de_dust2", players=[object()],
    ))
    monkeypatch.setattr(
        "perfectworld_experiment.web_server.wait_for_current_match",
        lambda *_args, **_kwargs: local,
    )

    class FakeFollower:
        def __init__(self, *_args, **_kwargs):
            pass

        def poll(self):
            return False

        def snapshot(self):
            return local

        def diagnostics(self):
            return {"file_exists": False, "watching": None}

    monkeypatch.setattr(
        "perfectworld_experiment.web_server.LogFollower", FakeFollower,
    )
    monkeypatch.setattr(
        "perfectworld_experiment.web_server.prepare_auto_state",
        lambda *_args, **_kwargs: SimpleNamespace(
            players=[SimpleNamespace(nickname="Opponent")],
        ),
    )

    service = AutoScoutService(max_demos=3)
    service.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if service.snapshot()["phase"] == "awaiting_confirmation":
                break
            time.sleep(0.05)
        assert service.snapshot()["phase"] == "awaiting_confirmation"
        assert service.snapshot()["signer"]["ready"] is False
    finally:
        service.stop()


def test_auto_scout_cancel_keeps_task_in_cancelling_until_worker_stops():
    service = AutoScoutService(max_demos=3)
    service._update(
        phase="analyzing",
        targets=[{"username": "Opponent"}],
        map="de_mirage",
    )

    cancelled = service.cancel_analysis()

    assert cancelled == {"accepted": True, "phase": "cancelling"}
    assert service._analysis_cancel.is_set()
    snapshot = service.snapshot()
    assert snapshot["phase"] == "cancelling"
    assert snapshot["targets"] == [{"username": "Opponent"}]
    assert snapshot["map"] == "de_mirage"


def test_service_reports_log_directory_diagnostics(tmp_path):
    """The panel must be able to explain a missing client log directory."""
    service = AutoScoutService(max_demos=3, log_dir=tmp_path / "missing")
    service.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if service.snapshot()["log"]["watching"]:
                break
            time.sleep(0.05)
        log = service.snapshot()["log"]
        assert log["file_exists"] is False
        # The follower watches the nearest existing ancestor, so a log
        # directory created later is picked up without a restart.
        assert log["watching"] == str(tmp_path)
    finally:
        service.stop()


def test_auto_scout_configure_updates_auto_analyze_flag():
    service = AutoScoutService(max_demos=3)
    assert service.snapshot()["auto_analyze"] is False

    result = service.configure(max_demos=5, auto_analyze=True)
    assert result == {"max_demos": 5, "auto_analyze": True, "busy": False}
    assert service.snapshot()["auto_analyze"] is True


def test_auto_scout_auto_analyze_starts_and_recovers_after_match_end(monkeypatch):
    """Covers both auto_analyze trigger and the post-ready match-end loop."""
    monkeypatch.setattr(
        "perfectworld_experiment.native_signer.get_dll_status",
        lambda **_kwargs: {
            "ready": True, "code": "ready", "message": "ready",
            "path": "C:/client/plugin/PvpAlive.dll", "source": "test",
        },
    )
    active = {"match": SimpleNamespace(
        match_id="match-auto-1", map_name="de_mirage", players=[object()],
    )}
    session = SimpleNamespace(account_steamid="76561198000000000")
    local_active = SimpleNamespace(current_match=active["match"], session=session)

    def fake_wait(*_args, **_kwargs):
        if active["match"] is None:
            raise TimeoutError("no match")
        return local_active

    class FakeFollower:
        def __init__(self, *_args, **_kwargs):
            self.state = SimpleNamespace(account_steamid=None)

        def poll(self):
            return False

        def snapshot(self):
            return SimpleNamespace(current_match=active["match"], session=session)

        def diagnostics(self):
            return {"file_exists": True, "watching": "logs", "log_dir": "logs"}

    claimed = []
    ran = []

    def fake_run_auto_state(_local, max_demos, **_kwargs):
        ran.append(max_demos)
        # End the match right after analysis so the post-ready wait loop
        # exercises follower.poll() (formerly crashed with NameError).
        active["match"] = None
        return {
            "results": [{"username": "Enemy1", "domain": "pwa_76561198000000001"}],
            "failed": [],
            "map": "de_mirage",
        }

    monkeypatch.setattr("perfectworld_experiment.web_server.wait_for_current_match", fake_wait)
    monkeypatch.setattr("perfectworld_experiment.web_server.LogFollower", FakeFollower)
    monkeypatch.setattr(
        "perfectworld_experiment.web_server.prepare_auto_state",
        lambda *_args, **_kwargs: SimpleNamespace(
            players=[SimpleNamespace(nickname="Enemy1")],
        ),
    )
    monkeypatch.setattr("perfectworld_experiment.web_server.run_auto_state", fake_run_auto_state)

    service = AutoScoutService(
        max_demos=4,
        auto_analyze=True,
        claim_analysis_slot=lambda: (claimed.append(True) or True),
    )
    service.start()
    try:
        deadline = time.monotonic() + 8.0
        saw_waiting_after_run = False
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if ran and snap["phase"] == "waiting" and snap["prep"]["available"] is False:
                saw_waiting_after_run = True
                break
            time.sleep(0.05)
        assert claimed == [True]
        assert ran == [4]
        assert saw_waiting_after_run is True
        # Watcher thread must stay alive after transitioning past ready.
        assert service._thread is not None and service._thread.is_alive()
    finally:
        service.stop()


def test_auto_scout_surfaces_v2_encrypted_log_warning(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "perfectworld_experiment.native_signer.get_dll_status",
        lambda **_kwargs: {
            "ready": False, "code": "not_found", "message": "未找到完美平台组件",
            "path": None, "source": None,
        },
    )
    log = tmp_path / "pvpClient.2026-11-24.log"
    log.write_text(
        "[2026-11-24T03:10:00.000] [TRACE] main - W1~1.2026/11/24 03:10:00." + "A" * 344 + "\n"
        "[2026-11-24T03:10:01.000] [TRACE] matchMgr - L1~Bsy3u3+aRl3X4+Rl." + "B" * 80 + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "perfectworld_experiment.web_server.wait_for_current_match",
        lambda *_args, follower=None, **_kwargs: (
            follower.poll() if follower else None,
            (_ for _ in ()).throw(TimeoutError("timeout")),
        ),
    )

    service = AutoScoutService(
        max_demos=3,
        log_dir=tmp_path,
        live_match_discoverer=lambda _sid: None,
    )
    service.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if snap["log"].get("unsupported_log_encryption"):
                break
            time.sleep(0.05)
        snap = service.snapshot()
        assert snap["log"]["unsupported_log_encryption"] is True
        assert "W1/L1" in snap["message"]
    finally:
        service.stop()


def test_auto_scout_configure_updates_verify_only_only_when_specified():
    service = AutoScoutService(max_demos=3)
    assert service.snapshot()["verify_only"] is False

    res = service.configure(max_demos=4, verify_only=True)
    assert res == {"max_demos": 4, "verify_only": True, "busy": False}
    assert service.snapshot()["verify_only"] is True


def test_two_stage_fragmented_match_enriches_10_players_resolves_teams_and_verifies_only(
    monkeypatch, tmp_path
):
    from perfectworld_experiment.current_match import (
        CurrentMatch,
        RawMatchPlayer,
        SessionCredentials,
    )
    from perfectworld_experiment.player_stats import PlayerStats
    from perfectworld_experiment.pwa_auth import PerfectWorldAuthManager
    from perfectworld_experiment.watch_stage import WatchStageTeams

    monkeypatch.setattr(
        "perfectworld_experiment.native_signer.get_dll_status",
        lambda **_kwargs: {
            "ready": True,
            "code": "ready",
            "message": "ready",
            "path": "C:/client/plugin/PvpAlive.dll",
            "source": "test",
        },
    )

    pids = [f"7656119810000000{i}" for i in range(10)]
    own_id = pids[0]
    match_id = "9212362930912028428"
    state_box = {
        "match": CurrentMatch(
            match_id=match_id,
            map_name="de_mirage",
            players=tuple(RawMatchPlayer(player_id=pid, steam_id=pid) for pid in pids),
            session_phase="all-ready",
            ready_players=tuple(pids),
            lobby_members=(pids[0], pids[1]),
        ),
        "session": None,
    }

    class FakeFollower:
        def __init__(self, *_args, **_kwargs):
            self.state = SimpleNamespace(account_steamid=own_id)

        def poll(self):
            return False

        def snapshot(self):
            return SimpleNamespace(
                current_match=state_box["match"], session=state_box["session"]
            )

        def diagnostics(self):
            return {"file_exists": True, "watching": "logs", "log_dir": "logs"}

    class FakeAuthManager(PerfectWorldAuthManager):
        def __init__(self):
            super().__init__(storage_path=tmp_path / "none.json")
            self._credentials = SessionCredentials(own_id, "qr-secret-tok", "")
            self._state.update({
                "phase": "authenticated",
                "authenticated": True,
                "steam_id": own_id,
                "nickname": "MePlayer",
            })

    class FakeWebApi:
        def __init__(self, sid, tok):
            assert sid == own_id
            assert tok == "qr-secret-tok"

        def fetch_roster_stats(self, steam_ids, *, map_name=None):
            return {
                sid: PlayerStats(
                    steam_id=sid,
                    nickname=f"Nick_{sid[-1]}",
                    score=2100,
                    kd=1.25,
                    recent_rating=1.12,
                    recent_win_rate=0.6,
                )
                for sid in steam_ids
            }

        def fetch_recent_match_evidence(self, *_args, **_kwargs):
            return {}

    def fake_team_resolver(expected_mid, expected_pids):
        assert expected_mid == match_id
        assert len(expected_pids) == 10
        return WatchStageTeams(
            match_id=match_id,
            map_name="de_mirage",
            team_ct=tuple(pids[:5]),
            team_t=tuple(pids[5:]),
        )

    ran_calls = []

    def fake_run_auto_state(local, max_demos, **kwargs):
        ran_calls.append((local, max_demos, kwargs))
        assert kwargs.get("verify_only") is True
        target_ids = [p.steamid for p in kwargs["targets"].players]
        assert target_ids == pids[5:]
        return {
            "platform": "perfectworld",
            "verify_only": True,
            "unique_demos_downloaded": 0,
            "unique_demos_verified": 5,
            "unique_demos_downloadable": 5,
            "map": "de_mirage",
            "failed": [],
            "results": [
                {
                    "username": p.nickname,
                    "steamid": p.steamid,
                    "domain": f"pwa_{p.steamid}",
                    "verify_only": True,
                    "demos_found": 1,
                    "demos_downloadable": 1,
                    "verified_demos": [{"match_id": "m1", "downloadable": True}],
                }
                for p in kwargs["targets"].players
            ],
        }

    monkeypatch.setattr("perfectworld_experiment.web_server.LogFollower", FakeFollower)
    monkeypatch.setattr(
        "perfectworld_experiment.web_server.wait_for_current_match",
        lambda *_a, **_kw: SimpleNamespace(
            current_match=state_box["match"], session=state_box["session"]
        ),
    )
    monkeypatch.setattr("perfectworld_experiment.web_server.run_auto_state", fake_run_auto_state)

    service = AutoScoutService(
        max_demos=3,
        auto_analyze=True,
        verify_only=True,
        auth_manager=FakeAuthManager(),
        web_api_factory=FakeWebApi,
        team_resolver=fake_team_resolver,
        team_retry_interval=0.05,
    )
    service.start()
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if snap["phase"] == "ready" and ran_calls:
                break
            time.sleep(0.05)
        snap = service.snapshot()
        assert snap["phase"] == "ready"
        assert snap["verify_only_result"] is True
        assert len(snap["results"]) == 5
        assert len(snap["prep"]["teams"]) == 2
        assert snap["prep"]["stats_coverage"] == {"with_stats": 10, "total": 10}
        assert len(ran_calls) == 1
        assert "未下载" in snap["message"]
    finally:
        service.stop()


def test_watch_stage_discovers_live_match_when_logs_are_v2_encrypted(
    monkeypatch, tmp_path
):
    import threading
    from perfectworld_experiment.current_match import SessionCredentials
    from perfectworld_experiment.player_stats import PlayerStats
    from perfectworld_experiment.pwa_auth import PerfectWorldAuthManager
    from perfectworld_experiment.watch_stage import WatchStageTeams

    monkeypatch.setattr(
        "perfectworld_experiment.native_signer.get_dll_status",
        lambda **_kwargs: {
            "ready": False,
            "code": "not_found",
            "message": "未找到完美平台组件",
            "path": None,
            "source": None,
        },
    )
    log = tmp_path / "pvpClient.2026-11-28.log"
    log.write_text(
        "[2026-11-28T07:04:12.751] [TRACE] game - L1~q1KCtu81+nnLUR8k." + "A" * 100 + "\n",
        encoding="utf-8",
    )
    pids = [f"7656119810000000{i}" for i in range(10)]
    own_id = pids[0]

    class FakeAuthManager(PerfectWorldAuthManager):
        def __init__(self):
            super().__init__(storage_path=tmp_path / "no-auth.json")
            self._credentials = SessionCredentials(own_id, "qr-tok", "")
            self._state.update({
                "phase": "authenticated",
                "authenticated": True,
                "steam_id": own_id,
                "nickname": "Me",
            })

    class FakeWebApi:
        def __init__(self, sid, tok):
            pass

        def fetch_roster_stats(self, steam_ids, *, map_name=None):
            return {
                sid: PlayerStats(
                    steam_id=sid,
                    nickname=f"P{sid[-1]}",
                    score=1300,
                    kd=1.15,
                    recent_rating=1.10,
                    recent_win_rate=0.6,
                )
                for sid in steam_ids
            }

        def fetch_recent_match_evidence(self, *_args, **_kwargs):
            return {}

    live = WatchStageTeams(
        match_id="9215740947875977484",
        map_name="de_dust2",
        team_ct=tuple(pids[:5]),
        team_t=tuple(pids[5:]),
    )
    monkeypatch.setattr(
        "perfectworld_experiment.web_server.wait_for_current_match",
        lambda *_a, follower=None, **_kw: (
            follower.poll() if follower else None,
            (_ for _ in ()).throw(TimeoutError("v2 log")),
        ),
    )

    service = AutoScoutService(
        max_demos=3,
        log_dir=tmp_path,
        auth_manager=FakeAuthManager(),
        web_api_factory=FakeWebApi,
        live_match_discoverer=lambda sid: live if sid == own_id else None,
        watch_stage_poll_interval=0.1,
    )
    service.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if (
                snap["phase"] == "awaiting_confirmation"
                and snap["prep"]["stats_coverage"]["with_stats"] == 10
                and any(t["username"] == "P5" for t in snap["targets"])
            ):
                break
            time.sleep(0.05)
        snap = service.snapshot()
        assert snap["phase"] == "awaiting_confirmation"
        assert snap["map"] == "de_dust2"
        assert snap["current_match_id"] == "9215740947875977484"
        assert [t["username"] for t in snap["targets"]] == ["P5", "P6", "P7", "P8", "P9"]
        assert snap["prep"]["available"] is True
        assert snap["prep"]["stats_coverage"] == {"with_stats": 10, "total": 10}
        assert len(snap["prep"]["teams"]) == 2
    finally:
        service.stop()


def test_watch_stage_warmup_partial_roster_progresses_to_full_5v5_with_nicknames(
    monkeypatch, tmp_path
):
    import threading
    from perfectworld_experiment.current_match import SessionCredentials
    from perfectworld_experiment.player_stats import PlayerStats
    from perfectworld_experiment.pwa_auth import PerfectWorldAuthManager
    from perfectworld_experiment.watch_stage import WatchStageTeams

    monkeypatch.setattr(
        "perfectworld_experiment.native_signer.get_dll_status",
        lambda **_kwargs: {
            "ready": True,
            "code": "ready",
            "message": "完美平台组件已就绪",
            "path": "C:/client/plugin/PvpAlive.dll",
            "source": "test",
        },
    )
    log = tmp_path / "pvpClient.2026-11-28.log"
    log.write_text(
        "[2026-11-28T07:32:09.000] [TRACE] game - L1~q1KCtu81+nnLUR8k." + "A" * 100 + "\n",
        encoding="utf-8",
    )
    pids = [f"7656119820000000{i}" for i in range(10)]
    own_id = pids[0]

    class FakeAuthManager(PerfectWorldAuthManager):
        def __init__(self):
            super().__init__(storage_path=tmp_path / "no-auth2.json")
            self._credentials = SessionCredentials(own_id, "qr-tok", "")
            self._state.update({
                "phase": "authenticated",
                "authenticated": True,
                "steam_id": own_id,
                "nickname": "Me",
            })

    class FakeWebApi:
        def __init__(self, sid, tok):
            pass

        def fetch_roster_stats(self, steam_ids, *, map_name=None):
            return {
                sid: PlayerStats(
                    steam_id=sid,
                    nickname=f"Hero_{sid[-1]}",
                    score=1200,
                    kd=1.10,
                    recent_rating=1.05,
                    recent_win_rate=0.5,
                )
                for sid in steam_ids
            }

        def fetch_recent_match_evidence(self, *_args, **_kwargs):
            return {}

    calls = {"n": 0}
    partial_seen = threading.Event()

    def live_discover(sid):
        assert sid == own_id
        calls["n"] += 1
        if calls["n"] == 1:
            return WatchStageTeams(
                match_id="9213911360748561548",
                map_name="de_mirage",
                team_ct=(pids[0], pids[1]),
                team_t=(pids[5],),
                unassigned=(pids[6],),
            )
        partial_seen.wait(timeout=2.0)
        return WatchStageTeams(
            match_id="9213911360748561548",
            map_name="de_mirage",
            team_ct=tuple(pids[:5]),
            team_t=tuple(pids[5:]),
        )

    captured_targets = []

    def fake_run_auto_state(_local, _max_demos, **kwargs):
        captured_targets.extend(p.nickname for p in kwargs["targets"].players)
        return {
            "platform": "perfectworld",
            "verify_only": True,
            "unique_demos_downloaded": 0,
            "unique_demos_verified": 0,
            "unique_demos_downloadable": 0,
            "map": "de_mirage",
            "results": [],
            "failed": [
                {
                    "username": "Hero_5",
                    "reason": "已发现 2 场 de_mirage 历史对局，但当前完美客户端签名组件不兼容",
                    "discovered_match_ids": ["9216022422798112140", "9208422504206730636"],
                }
            ],
        }

    monkeypatch.setattr(
        "perfectworld_experiment.web_server.wait_for_current_match",
        lambda *_a, follower=None, **_kw: (
            follower.poll() if follower else None,
            (_ for _ in ()).throw(TimeoutError("v2 log")),
        ),
    )
    monkeypatch.setattr("perfectworld_experiment.web_server.run_auto_state", fake_run_auto_state)

    service = AutoScoutService(
        max_demos=6,
        log_dir=tmp_path,
        auto_analyze=True,
        verify_only=True,
        auth_manager=FakeAuthManager(),
        web_api_factory=FakeWebApi,
        live_match_discoverer=live_discover,
        watch_stage_poll_interval=0.1,
    )
    service.start()
    try:
        saw_warmup = False
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if snap["phase"] == "awaiting_teams" and snap["prep"]["available"]:
                saw_warmup = True
                assert snap["map"] == "de_mirage"
                assert "热身中" in snap["message"]
                assert snap["prep"]["stats_coverage"]["total"] == 4
                partial_seen.set()
                break
            time.sleep(0.05)
        assert saw_warmup is True

        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if snap["phase"] == "ready":
                break
            time.sleep(0.05)
        snap = service.snapshot()
        assert snap["phase"] == "ready"
        assert captured_targets == ["Hero_5", "Hero_6", "Hero_7", "Hero_8", "Hero_9"]
        assert [t["username"] for t in snap["targets"]] == [
            "Hero_5", "Hero_6", "Hero_7", "Hero_8", "Hero_9"
        ]
        assert "已查到 1 名对手共 2 场 de_mirage 历史对局" in snap["message"]
    finally:
        partial_seen.set()
        service.stop()


def test_ipc_pregame_shows_10_players_immediately_and_uses_watch_stage_signal_for_map(
    monkeypatch, tmp_path
):
    import threading
    from dataclasses import replace
    from perfectworld_experiment.current_match import RawMatchPlayer, SessionCredentials
    from perfectworld_experiment.ipc_cache import IpcMatchRoster
    from perfectworld_experiment.player_stats import PlayerStats
    from perfectworld_experiment.pwa_auth import PerfectWorldAuthManager
    from perfectworld_experiment.watch_stage import WatchStageTeams

    monkeypatch.setattr(
        "perfectworld_experiment.native_signer.get_dll_status",
        lambda **_kwargs: {
            "ready": True,
            "code": "ready",
            "message": "完美平台组件已就绪",
            "path": "C:/client/plugin/PvpAlive.dll",
            "source": "test",
        },
    )
    log_dir = tmp_path / "Log"
    log_dir.mkdir()
    (log_dir / "pvpClient.2026-11-28.log").write_text(
        "[2026-11-28T08:02:49.000] [TRACE] game - L1~q1KCtu81+nnLUR8k." + "A" * 100 + "\n",
        encoding="utf-8",
    )
    pids = [f"7656119850000000{i}" for i in range(10)]
    own_id = pids[0]

    class FakeAuthManager(PerfectWorldAuthManager):
        def __init__(self):
            super().__init__(storage_path=tmp_path / "no-auth3.json")
            self._credentials = SessionCredentials(own_id, "qr-tok", "")
            self._state.update({
                "phase": "authenticated",
                "authenticated": True,
                "steam_id": own_id,
                "nickname": "Me",
            })

    class FakeIpcWatcher:
        def __init__(self):
            self.roster = IpcMatchRoster(
                row_id=91,
                update_time_ms=2000,
                players=tuple(
                    RawMatchPlayer(player_id=pid, steam_id=pid, nickname=f"Nick_{i}", score=1200 + i)
                    for i, pid in enumerate(pids)
                ),
                extras={
                    pid: PlayerStats(
                        steam_id=pid,
                        nickname=f"Nick_{i}",
                        score=1200 + i,
                        perfect_power=1800 + i * 20,
                    )
                    for i, pid in enumerate(pids)
                },
            )
            self.dismissed = set()

        def poll(self, sid):
            if sid == own_id and self.roster.roster_key not in self.dismissed:
                return self.roster
            return None

        def dismiss(self, key):
            self.dismissed.add(key)

        def latest_finished_ms(self):
            return 1000

    class FakeWebApi:
        def __init__(self, sid, tok):
            self.map_applied = []

        def fetch_roster_stats(self, steam_ids, *, map_name=None):
            return {
                sid: PlayerStats(
                    steam_id=sid,
                    nickname=f"Nick_{sid[-1]}",
                    score=1200,
                    kd=1.12,
                    recent_rating=1.08,
                    recent_win_rate=0.55,
                    map_win_rate=0.65 if map_name == "de_dust2" else None,
                    map_total=10 if map_name == "de_dust2" else None,
                )
                for sid in steam_ids
            }

        def apply_map_stats(self, stats_by_sid, map_name):
            self.map_applied.append(map_name)
            return {
                sid: replace(stat, map_win_rate=0.65, map_total=10, map_sample_low=False)
                for sid, stat in stats_by_sid.items()
            }

        def fetch_recent_match_evidence(self, *_args, **_kwargs):
            return {}

    pregame_seen = threading.Event()
    ws_calls = {"n": 0}

    def live_discover(sid):
        assert sid == own_id
        ws_calls["n"] += 1
        # First poll: CS2 hasn't launched yet -> WatchStage has no data!
        if ws_calls["n"] == 1 or not pregame_seen.is_set():
            return None
        # WatchStage's map signal is enough; IPC already fixed the 5v5 split.
        return WatchStageTeams(
            match_id="9220103810471854476",
            map_name="de_dust2",
            team_ct=(pids[0],),
            team_t=(pids[5],),
        )

    ran_targets = []

    def fake_run_auto_state(_local, _max_demos, **kwargs):
        ran_targets.extend(p.nickname for p in kwargs["targets"].players)
        return {
            "platform": "perfectworld",
            "verify_only": True,
            "unique_demos_downloaded": 0,
            "unique_demos_verified": 5,
            "unique_demos_downloadable": 5,
            "map": "de_dust2",
            "results": [
                {
                    "username": p.nickname,
                    "steamid": p.steamid,
                    "domain": f"pwa_{p.steamid}",
                    "verify_only": True,
                    "demos_found": 1,
                    "demos_downloadable": 1,
                    "verified_demos": [{"match_id": "m1", "downloadable": True}],
                }
                for p in kwargs["targets"].players
            ],
            "failed": [],
        }

    monkeypatch.setattr(
        "perfectworld_experiment.web_server.wait_for_current_match",
        lambda *_a, follower=None, **_kw: (
            follower.poll() if follower else None,
            (_ for _ in ()).throw(TimeoutError("v2 log")),
        ),
    )
    monkeypatch.setattr("perfectworld_experiment.web_server.run_auto_state", fake_run_auto_state)

    service = AutoScoutService(
        max_demos=6,
        log_dir=log_dir,
        ipc_watcher=FakeIpcWatcher(),
        auto_analyze=True,
        verify_only=True,
        auth_manager=FakeAuthManager(),
        web_api_factory=FakeWebApi,
        live_match_discoverer=live_discover,
        watch_stage_poll_interval=0.1,
    )
    service.start()
    try:
        # Phase 1: Immediately shows 5v5 teams, stats, perfectPower & 5 opponents BEFORE CS2 starts!
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if (
                snap["phase"] == "awaiting_teams"
                and snap["prep"]["available"]
                and snap["prep"]["team_source"] == "ipc_pregame"
                and snap["prep"]["stats_coverage"] == {"with_stats": 10, "total": 10}
            ):
                assert len(snap["prep"]["teams"]) == 2
                assert [len(t["players"]) for t in snap["prep"]["teams"]] == [5, 5]
                assert snap["prep"]["unassigned"] == []
                assert [t["username"] for t in snap["targets"]] == [
                    "Nick_5", "Nick_6", "Nick_7", "Nick_8", "Nick_9"
                ]
                assert snap["prep"]["teams"][0]["players"][0]["perfect_power"] == 1800
                assert snap["prep"]["teams"][0]["players"][0]["kd"] == 1.12
                pregame_seen.set()
                break
            time.sleep(0.05)
        assert pregame_seen.is_set()

        # Phase 2: WatchStage reveals the map (even a partial 1v1 frame is
        # enough); the IPC halves stay authoritative and verify_only finishes.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if snap["phase"] == "ready":
                break
            time.sleep(0.05)
        snap = service.snapshot()
        assert snap["phase"] == "ready"
        assert snap["map"] == "de_dust2"
        assert ran_targets == ["Nick_5", "Nick_6", "Nick_7", "Nick_8", "Nick_9"]
        assert snap["prep"]["stats_coverage"] == {"with_stats": 10, "total": 10}
        assert [len(t["players"]) for t in snap["prep"]["teams"]] == [5, 5]
        # Cached season_stats map win rates were applied automatically!
        assert snap["prep"]["teams"][0]["players"][0]["map_win_rate"] == 0.65
    finally:
        pregame_seen.set()
        service.stop()


def _install_fake_maps(monkeypatch, tmp_path, *map_names):
    """Provide temporary map metadata so CI passes without generated map assets."""
    maps_dir = tmp_path / "maps"
    for name in map_names:
        meta = maps_dir / name / "meta.json"
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("perfectworld_experiment.web_server.MAPS_DIR", maps_dir)
    return maps_dir


def _ipc_pregame_service(
    monkeypatch,
    tmp_path,
    *,
    first_live,
    next_live,
    log_records=None,
    auto_analyze=True,
    stale_ipc=False,
):
    """Build the encrypted-log + IPC + WatchStage pre-game fixture."""
    import logging
    from perfectworld_experiment.current_match import RawMatchPlayer, SessionCredentials
    from perfectworld_experiment.ipc_cache import IpcMatchRoster
    from perfectworld_experiment.player_stats import PlayerStats
    from perfectworld_experiment.pwa_auth import PerfectWorldAuthManager

    _install_fake_maps(monkeypatch, tmp_path, "de_dust2")
    monkeypatch.setattr(
        "perfectworld_experiment.native_signer.get_dll_status",
        lambda **_kwargs: {
            "ready": True,
            "code": "ready",
            "message": "完美平台组件已就绪",
            "path": "C:/client/plugin/PvpAlive.dll",
            "source": "test",
        },
    )
    log_dir = tmp_path / "Log"
    log_dir.mkdir()
    (log_dir / "pvpClient.2026-11-29.log").write_text(
        "[2026-11-29T05:13:58.000] [TRACE] game - L1~q1KCtu81+nnLUR8k." + "A" * 100 + "\n",
        encoding="utf-8",
    )
    pids = [f"7656119850000000{i}" for i in range(10)]
    own_id = pids[0]

    class FakeAuthManager(PerfectWorldAuthManager):
        def __init__(self):
            super().__init__(storage_path=tmp_path / "no-auth-empty.json")
            self._credentials = SessionCredentials(own_id, "qr-tok", "")
            self._state.update({
                "phase": "authenticated",
                "authenticated": True,
                "steam_id": own_id,
                "nickname": "Me",
            })

    class FakeIpcWatcher:
        def __init__(self):
            self.roster = IpcMatchRoster(
                row_id=92,
                update_time_ms=2000,
                players=tuple(
                    RawMatchPlayer(
                        player_id=pid,
                        steam_id=pid,
                        nickname=f"Nick_{i}",
                        score=1200 + i,
                        team_id=1 if i < 5 else 2,
                        slot_id=i,
                    )
                    for i, pid in enumerate(pids)
                ),
                extras={
                    pid: PlayerStats(
                        steam_id=pid,
                        nickname=f"Nick_{i}",
                        score=1200 + i,
                        perfect_power=1800 + i * 20,
                    )
                    for i, pid in enumerate(pids)
                },
            )
            self.dismissed = set()

        def poll(self, sid, *, max_file_age_s=None):
            if sid == own_id and self.roster.roster_key not in self.dismissed:
                if stale_ipc and max_file_age_s is None:
                    return None
                return self.roster
            return None

        def dismiss(self, key):
            self.dismissed.add(key)

        def latest_finished_ms(self):
            return 1000

    class FakeWebApi:
        def __init__(self, sid, tok):
            pass

        def fetch_roster_stats(self, steam_ids, *, map_name=None):
            return {
                sid: PlayerStats(
                    steam_id=sid,
                    nickname=f"Nick_{sid[-1]}",
                    score=1200,
                    kd=1.12,
                    recent_rating=1.08,
                    recent_win_rate=0.55,
                )
                for sid in steam_ids
            }

        def fetch_recent_match_evidence(self, *_args, **_kwargs):
            return {}

    calls = {"n": 0}

    def live_discover(sid):
        assert sid == own_id
        calls["n"] += 1
        return first_live if calls["n"] == 1 else next_live

    ran_targets = []

    def fake_run_auto_state(_local, _max_demos, **kwargs):
        ran_targets.extend(p.nickname for p in kwargs["targets"].players)
        if log_records is not None:
            log_records.append(
                {
                    "map": getattr(_local.current_match, "map_name", None),
                    "match_id": getattr(_local.current_match, "match_id", None),
                    "targets": [p.nickname for p in kwargs["targets"].players],
                }
            )
        return {
            "platform": "perfectworld",
            "verify_only": True,
            "unique_demos_downloaded": 0,
            "unique_demos_verified": 5,
            "unique_demos_downloadable": 5,
            "map": getattr(_local.current_match, "map_name", None),
            "results": [
                {
                    "username": p.nickname,
                    "steamid": p.steamid,
                    "domain": f"pwa_{p.steamid}",
                    "verify_only": True,
                    "demos_found": 1,
                    "demos_downloadable": 1,
                    "verified_demos": [{"match_id": "m1", "downloadable": True}],
                }
                for p in kwargs["targets"].players
            ],
            "failed": [],
        }

    monkeypatch.setattr(
        "perfectworld_experiment.web_server.wait_for_current_match",
        lambda *_a, follower=None, **_kw: (
            follower.poll() if follower else None,
            (_ for _ in ()).throw(TimeoutError("v2 log")),
        ),
    )
    monkeypatch.setattr(
        "perfectworld_experiment.web_server.run_auto_state", fake_run_auto_state
    )

    service = AutoScoutService(
        max_demos=6,
        log_dir=log_dir,
        ipc_watcher=FakeIpcWatcher(),
        auto_analyze=auto_analyze,
        verify_only=True,
        auth_manager=FakeAuthManager(),
        web_api_factory=FakeWebApi,
        live_match_discoverer=live_discover,
        watch_stage_poll_interval=0.1,
        pregame_poll_interval=0.1,
    )
    return service, pids, own_id, ran_targets, logging


def test_ipc_pregame_map_only_watch_stage_frame_starts_analysis_before_cs2(
    monkeypatch, tmp_path, caplog
):
    from perfectworld_experiment.watch_stage import WatchStageTeams

    match_id = "9220103810471854476"
    live = WatchStageTeams(
        match_id=match_id,
        map_name="de_dust2",
        team_ct=(),
        team_t=(),
    )
    service, pids, own_id, ran_targets, logging = _ipc_pregame_service(
        monkeypatch,
        tmp_path,
        first_live=None,
        next_live=live,
    )
    with caplog.at_level(logging.INFO, logger="pwa-web"):
        service.start()
        try:
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                snap = service.snapshot()
                if snap["phase"] == "ready":
                    break
                time.sleep(0.05)
            snap = service.snapshot()
            assert snap["phase"] == "ready"
            assert snap["map"] == "de_dust2"
            assert snap["current_match_id"] == match_id
            assert ran_targets == [f"Nick_{i}" for i in range(5, 10)]
            assert [t["username"] for t in snap["targets"]] == [
                f"Nick_{i}" for i in range(5, 10)
            ]
            assert snap["prep"]["team_source"] == "ipc_pregame"
            assert [len(t["players"]) for t in snap["prep"]["teams"]] == [5, 5]
            timing = snap["pregame_timing"]
            assert timing is not None
            assert timing["map"] == "de_dust2"
            assert timing["watch_stage_players"] == 0
            assert timing["split_confirmed"] is None
            assert 0.0 <= timing["watch_stage_wait_s"] < 3.0
            assert "IPC pregame map resolved" in caplog.text
            assert "playerList=0" in caplog.text
        finally:
            service.stop()


def test_ipc_pregame_keeps_trusted_split_when_watch_stage_conflicts(
    monkeypatch, tmp_path
):
    from perfectworld_experiment.watch_stage import WatchStageTeams

    pids = [f"7656119850000000{i}" for i in range(10)]
    # Same 10 players but a genuinely different grouping than IPC's [0:5]/[5:10].
    conflicting = WatchStageTeams(
        match_id="9220103810471854476",
        map_name="de_dust2",
        team_ct=(pids[0], pids[6], pids[7], pids[8], pids[9]),
        team_t=(pids[1], pids[2], pids[3], pids[4], pids[5]),
    )
    service, _pids, _own, ran_targets, _logging = _ipc_pregame_service(
        monkeypatch,
        tmp_path,
        first_live=None,
        next_live=conflicting,
    )
    service.start()
    try:
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if snap["phase"] == "ready":
                break
            time.sleep(0.05)
        snap = service.snapshot()
        assert snap["phase"] == "ready"
        # IPC halves stay authoritative: [5..9] are still the opponents.
        assert ran_targets == [f"Nick_{i}" for i in range(5, 10)]
        assert snap["pregame_timing"]["split_confirmed"] is False
        assert [len(t["players"]) for t in snap["prep"]["teams"]] == [5, 5]
        assert snap["prep"]["team_source"] == "ipc_pregame"
    finally:
        service.stop()


def test_ipc_pregame_skips_watch_stage_wait_when_map_is_already_known(
    monkeypatch, tmp_path
):
    from perfectworld_experiment.watch_stage import WatchStageTeams

    live = WatchStageTeams(
        match_id="9220103810471854476",
        map_name="de_dust2",
        team_ct=(),
        team_t=(),
    )
    service, _pids, _own, ran_targets, _logging = _ipc_pregame_service(
        monkeypatch,
        tmp_path,
        first_live=live,
        next_live=live,
    )
    service.start()
    try:
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if snap["phase"] == "ready":
                break
            time.sleep(0.05)
        snap = service.snapshot()
        assert snap["phase"] == "ready"
        assert ran_targets == [f"Nick_{i}" for i in range(5, 10)]
        assert snap["pregame_timing"]["watch_stage_players"] == 0
        assert snap["pregame_timing"]["map"] == "de_dust2"
        # IPC was detected in the same poll, so the map wait is ~0s.
        assert snap["pregame_timing"]["watch_stage_wait_s"] < 1.0
    finally:
        service.stop()


def test_pregame_prefetch_targets_opponents_and_shares_the_page_cache(monkeypatch):
    import threading
    from perfectworld_experiment.current_match import (
        CurrentMatch,
        RawMatchPlayer,
        SessionCredentials,
    )
    from perfectworld_experiment.pwa_client import PerfectWorldClient

    pids = [f"7656119860000000{i}" for i in range(10)]
    own = pids[0]
    match = CurrentMatch(
        match_id="",
        map_name="",
        players=tuple(
            RawMatchPlayer(
                player_id=pid,
                steam_id=pid,
                team_id=1 if index < 5 else 2,
                slot_id=index,
            )
            for index, pid in enumerate(pids)
        ),
        session_phase="assigned",
        team_source="ipc_pregame",
    )
    prefetched = threading.Event()
    seen = {}

    class FakeWeb:
        def __init__(self):
            self.cache = {}
            self.lock = threading.Lock()

        def prefetch_match_list(self, steam_ids, *, pages=3):
            seen["ids"] = list(steam_ids)
            seen["pages"] = pages
            prefetched.set()
            return len(steam_ids)

        def match_list_cache_bundle(self):
            return self.cache, self.lock

    fake_web = FakeWeb()
    service = AutoScoutService(max_demos=3)
    service._active_web_client = fake_web
    service._active_match_key = "k"
    service._start_match_list_prefetch(fake_web, match, "k", own)
    assert prefetched.wait(timeout=2.0)
    assert seen == {"ids": pids[5:], "pages": 3}

    client = service._pipeline_client_for(
        SessionCredentials(own, "access-token", "")
    )
    assert isinstance(client, PerfectWorldClient)
    assert client._match_list_cache is fake_web.cache
    assert client._match_list_cache_lock is fake_web.lock


def test_watch_stage_end_detection_does_not_abort_ipc_pregame_without_cs2():
    from perfectworld_experiment.watch_stage import WatchStageTeams

    service = AutoScoutService(max_demos=3)
    active = WatchStageTeams(
        match_id="9220103810471854476",
        map_name="de_dust2",
        team_ct=(),
        team_t=(),
    )
    # Before CS2 launches WatchStage may return 10003 for an IPC-backed match.
    assert service._watch_stage_reports_match_end(
        None, active.match_id, has_ipc_roster=True
    ) is False
    # Pure WatchStage matches keep the old behavior.
    assert service._watch_stage_reports_match_end(
        None, active.match_id, has_ipc_roster=False
    ) is True
    # A different match id is always a real match change.
    other = WatchStageTeams(
        match_id="9220103810471854477",
        map_name="de_dust2",
        team_ct=(),
        team_t=(),
    )
    assert service._watch_stage_reports_match_end(
        other, active.match_id, has_ipc_roster=True
    ) is True
    assert service._watch_stage_reports_match_end(
        active, active.match_id, has_ipc_roster=True
    ) is False
    # Manual-map IPC matches use a pending key until WatchStage provides an id;
    # a real WatchStage id must not be read as "the previous match ended".
    assert service._watch_stage_reports_match_end(
        other, "pending:de_dust2:76561198500000000", has_ipc_roster=True
    ) is False


def test_ipc_pregame_manual_map_starts_analysis_without_watch_stage(
    monkeypatch, tmp_path
):
    service, _pids, _own, ran_targets, _logging = _ipc_pregame_service(
        monkeypatch,
        tmp_path,
        first_live=None,
        next_live=None,
        auto_analyze=False,
    )
    service.start()
    try:
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if (
                snap["phase"] == "awaiting_teams"
                and snap["prep"]["available"]
                and not snap["map"]
            ):
                break
            time.sleep(0.05)
        snap = service.snapshot()
        assert snap["phase"] == "awaiting_teams"
        assert snap["prep"]["team_source"] == "ipc_pregame"
        assert not snap["map"]
        assert snap["pregame_timing"] is None

        result, status = service.choose_pregame_map("de_dust2", start=True)
        assert status == 200
        assert result == {
            "accepted": True,
            "map": "de_dust2",
            "start": True,
        }

        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if snap["phase"] == "ready":
                break
            time.sleep(0.05)
        snap = service.snapshot()
        assert snap["phase"] == "ready"
        assert snap["map"] == "de_dust2"
        assert ran_targets == [f"Nick_{i}" for i in range(5, 10)]
        timing = snap["pregame_timing"]
        assert timing["source"] == "manual"
        assert timing["map"] == "de_dust2"
        assert timing["watch_stage_players"] is None
        assert snap["prep"]["map"] == "de_dust2"
    finally:
        service.stop()


def test_age_stale_ipc_roster_is_recovered_when_watch_stage_players_match(
    monkeypatch, tmp_path
):
    from perfectworld_experiment.watch_stage import WatchStageTeams

    pids = [f"7656119850000000{i}" for i in range(10)]
    live = WatchStageTeams(
        match_id="9222285251939984140",
        map_name="de_dust2",
        team_ct=tuple(pids[:5]),
        team_t=tuple(pids[5:9]),
    )
    service, _pids, _own, ran_targets, _logging = _ipc_pregame_service(
        monkeypatch,
        tmp_path,
        first_live=live,
        next_live=live,
        stale_ipc=True,
    )
    service.start()
    try:
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if snap["phase"] == "ready":
                break
            time.sleep(0.05)
        snap = service.snapshot()
        assert snap["phase"] == "ready"
        assert snap["map"] == "de_dust2"
        assert snap["prep"]["team_source"] == "ipc_pregame"
        assert ran_targets == [f"Nick_{i}" for i in range(5, 10)]
        timing = snap["pregame_timing"]
        assert timing["watch_stage_players"] == 9
        assert timing["split_confirmed"] is True
    finally:
        service.stop()


def test_choose_pregame_map_validates_map_and_wait_state(monkeypatch, tmp_path):
    _install_fake_maps(monkeypatch, tmp_path, "de_dust2")
    service = AutoScoutService(max_demos=3)
    body, status = service.choose_pregame_map("not_a_map", start=True)
    assert status == 400
    assert "地图" in body["error"]

    body, status = service.choose_pregame_map("de_mirage", start=True)
    assert status == 400
    assert "地图资源不存在" in body["error"]

    body, status = service.choose_pregame_map("de_dust2", start=True)
    assert status == 409
    assert "等待地图" in body["error"]

    event = service._begin_pregame_map_wait("pending:de_dust2:test")
    try:
        body, status = service.choose_pregame_map("炙热沙城II", start=False)
        assert status == 200
        assert body == {
            "accepted": True,
            "map": "de_dust2",
            "start": False,
        }
        assert event.is_set()
        assert service._pregame_map_choice == "de_dust2"
        assert service._manual_start_match_key is None
    finally:
        service._clear_pregame_map_wait("pending:de_dust2:test")


def test_auto_scout_service_configure_and_request_analysis_time_window(monkeypatch):
    import pytest

    monkeypatch.setattr(
        "perfectworld_experiment.web_server.native_signer.get_dll_status",
        lambda force=False: {"ready": True, "code": "ready", "message": "ok", "path": None, "source": None},
    )
    service = AutoScoutService(max_demos=3)
    assert service.snapshot()["window_start_s"] == 0.0
    assert service.snapshot()["window_end_s"] == 20.0

    configured = service.configure(max_demos=4, window_start_s=15, window_end_s=45)
    assert configured == {
        "max_demos": 4,
        "busy": False,
        "window_start_s": 15.0,
        "window_end_s": 45.0,
    }
    assert service.snapshot()["window_start_s"] == 15.0
    assert service.snapshot()["window_end_s"] == 45.0

    service._update(phase="awaiting_confirmation")
    queued = service.request_analysis(window_start_s=10, window_end_s=40)
    assert queued["accepted"] is True
    assert service._pending_window == (10.0, 40.0)

    with pytest.raises(ValueError):
        service.configure(max_demos=4, window_start_s=45, window_end_s=15)


def test_frozen_paths_resolve_under_meipass(monkeypatch, tmp_path):
    import importlib
    import sys
    from perfectworld_experiment import web_server

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    try:
        reloaded = importlib.reload(web_server)
        assert reloaded.ROOT == tmp_path
        assert reloaded.SERVER_DIR == tmp_path / "server"
        assert reloaded.MAPS_DIR == tmp_path / "server" / "data" / "maps"
        assert reloaded.ICONS_DIR == tmp_path / "radar" / "icons"
        assert reloaded.CORE_REPLAY_JS == tmp_path / "server" / "static" / "replay.js"
    finally:
        monkeypatch.undo()
        importlib.reload(web_server)


def test_auto_scout_service_tracks_per_player_progress_schema(monkeypatch):
    monkeypatch.setattr(
        "perfectworld_experiment.native_signer.get_dll_status",
        lambda **_kwargs: {
            "ready": True, "code": "ready", "message": "ready",
            "path": "C:/client/plugin/PvpAlive.dll", "source": "test",
        },
    )
    active = {
        "match": SimpleNamespace(
            match_id="match-prog-1",
            map_name="de_mirage",
            players=[object(), object()],
        )
    }
    session = SimpleNamespace(account_steamid="76561198000000000")
    local_active = SimpleNamespace(current_match=active["match"], session=session)

    def fake_wait(*_args, **_kwargs):
        if active["match"] is None:
            raise TimeoutError("no match")
        return local_active

    class FakeFollower:
        def __init__(self, *_args, **_kwargs):
            self.state = SimpleNamespace(account_steamid=None)

        def poll(self):
            return False

        def snapshot(self):
            return SimpleNamespace(current_match=active["match"], session=session)

        def diagnostics(self):
            return {"file_exists": True, "watching": "logs", "log_dir": "logs"}

    observed_snapshots = []

    def fake_run_auto_state(_local, _max_demos, **kwargs):
        cb = kwargs["progress_cb"]
        cb(0, 2, "EnemyA", 1, "正在查询对局列表…")
        cb(1, 2, "EnemyB", 3, "下载 Demo 1/2 · 50%…")
        observed_snapshots.append(service.snapshot())
        cb(0, 2, "EnemyA", 6, "完成")
        cb(1, 2, "EnemyB", 6, "失败")
        observed_snapshots.append(service.snapshot())
        return {
            "results": [{"username": "EnemyA", "domain": "pwa_76561198000000001"}],
            "failed": [{"username": "EnemyB", "reason": "失败"}],
            "map": "de_mirage",
        }

    monkeypatch.setattr("perfectworld_experiment.web_server.wait_for_current_match", fake_wait)
    monkeypatch.setattr("perfectworld_experiment.web_server.LogFollower", FakeFollower)
    monkeypatch.setattr(
        "perfectworld_experiment.web_server.prepare_auto_state",
        lambda *_args, **_kwargs: SimpleNamespace(
            players=[
                SimpleNamespace(nickname="EnemyA", steamid="76561198000000001"),
                SimpleNamespace(nickname="EnemyB", steamid="76561198000000002"),
            ],
        ),
    )
    monkeypatch.setattr("perfectworld_experiment.web_server.run_auto_state", fake_run_auto_state)

    service = AutoScoutService(max_demos=3, auto_analyze=True)
    initial = service.snapshot()
    assert initial["progress"] == []
    assert initial["total_players"] == 0

    service.start()
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if snap["phase"] == "ready":
                break
            time.sleep(0.05)
        ready_snap = service.snapshot()
        assert ready_snap["phase"] == "ready"
        assert ready_snap["total_players"] == 2
        assert len(observed_snapshots) == 2
        mid_progress = observed_snapshots[0]["progress"]
        assert mid_progress[0]["id"] == "EnemyA"
        assert mid_progress[0]["step"] == 1
        assert mid_progress[0]["msg"] == "正在查询对局列表…"
        assert mid_progress[0]["index"] == 0
        assert mid_progress[0]["total"] == 2
        assert isinstance(mid_progress[0]["updated_at"], float)

        end_progress = ready_snap["progress"]
        assert [(item["id"], item["step"], item["msg"]) for item in end_progress] == [
            ("EnemyA", 6, "完成"),
            ("EnemyB", 6, "失败"),
        ]
    finally:
        service.stop()


def test_auto_scout_transitions_to_error_when_run_raises_base_exception(monkeypatch):
    class _FakePanicException(BaseException):
        pass

    monkeypatch.setattr(
        "perfectworld_experiment.native_signer.get_dll_status",
        lambda **_kwargs: {
            "ready": True, "code": "ready", "message": "ready",
            "path": "C:/client/plugin/PvpAlive.dll", "source": "test",
        },
    )
    match = SimpleNamespace(
        match_id="match-panic-1", map_name="de_mirage", players=[object()],
    )
    session = SimpleNamespace(account_steamid="76561198000000000")
    local_active = SimpleNamespace(current_match=match, session=session)

    class FakeFollower:
        def __init__(self, *_args, **_kwargs):
            self.state = SimpleNamespace(account_steamid=None)

        def poll(self):
            return False

        def snapshot(self):
            return local_active

        def diagnostics(self):
            return {"file_exists": True, "watching": "logs", "log_dir": "logs"}

    def panicking_run(*_args, **_kwargs):
        raise _FakePanicException("No module named 'polars'")

    monkeypatch.setattr(
        "perfectworld_experiment.web_server.wait_for_current_match",
        lambda *_args, **_kwargs: local_active,
    )
    monkeypatch.setattr("perfectworld_experiment.web_server.LogFollower", FakeFollower)
    monkeypatch.setattr(
        "perfectworld_experiment.web_server.prepare_auto_state",
        lambda *_args, **_kwargs: SimpleNamespace(
            players=[SimpleNamespace(nickname="Enemy1", steamid="76561198000000001")],
        ),
    )
    monkeypatch.setattr("perfectworld_experiment.web_server.run_auto_state", panicking_run)

    service = AutoScoutService(max_demos=3, auto_analyze=True)
    service.start()
    try:
        deadline = time.monotonic() + 8.0
        snap = None
        while time.monotonic() < deadline:
            snap = service.snapshot()
            if snap["phase"] == "error":
                break
            time.sleep(0.05)
        assert snap is not None
        assert snap["phase"] == "error"
        assert "No module named 'polars'" in str(snap["message"])
        assert service._thread is not None and service._thread.is_alive()
    finally:
        service.stop()
