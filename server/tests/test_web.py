import copy
import functools
import json
import os, sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import web_server


@pytest.fixture(autouse=True)
def configured_analysis_secret(monkeypatch):
    monkeypatch.setattr(web_server.config, "SECRET_KEY", "test-secret")
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", False)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    with web_server.state_lock:
        previous_pwa_token = web_server._pwa_analysis_token
        previous_cancel_event = web_server._analysis_cancel_event
        previous_cancel_id = web_server._analysis_cancel_id
        previous_local_sid = web_server._active_local_session_id
        previous_local_aid = web_server._active_local_session_analysis_id
        web_server._pwa_analysis_token = None
        web_server._analysis_cancel_event = None
        web_server._analysis_cancel_id = None
        web_server._active_local_session_id = None
        web_server._active_local_session_analysis_id = None
    yield
    with web_server.state_lock:
        web_server._pwa_analysis_token = previous_pwa_token
        web_server._analysis_cancel_event = previous_cancel_event
        web_server._analysis_cancel_id = previous_cancel_id
        web_server._active_local_session_id = previous_local_sid
        web_server._active_local_session_analysis_id = previous_local_aid


@pytest.fixture
def isolated_web_state():
    with web_server.state_lock:
        previous_state = copy.deepcopy(web_server.state)
        web_server.state.clear()
        web_server.state.update({
            "status": "idle",
            "platform": "fivee",
            "message": "",
            "progress": [],
            "results": [],
            "failed": [],
            "total_players": 0,
            "max_demos": 10,
            "map": "",
            "mode": "normal",
            "window_start_s": float(web_server.config.WINDOW_START_DEFAULT_S),
            "window_end_s": float(web_server.config.WINDOW_END_DEFAULT_S),
            "analysis_id": None,
        })
    try:
        yield
    finally:
        with web_server.state_lock:
            web_server.state.clear()
            web_server.state.update(previous_state)

def test_status_shape():
    c = web_server.app.test_client()
    r = c.get("/api/status")
    assert r.status_code == 200
    assert "status" in r.get_json()
    assert r.headers["Cache-Control"] == "no-store"


def test_cancel_running_analysis_sets_cooperative_event(isolated_web_state):
    cancel_event = threading.Event()
    with web_server.state_lock:
        web_server.state.update({
            "status": "running",
            "platform": "fivee",
            "message": "working",
            "analysis_id": 41,
        })
        web_server._analysis_cancel_event = cancel_event
        web_server._analysis_cancel_id = 41

    response = web_server.app.test_client().post(
        "/api/cancel",
        json={},
        headers={"Authorization": f"Bearer {web_server.config.SECRET_KEY}"},
    )

    assert response.status_code == 202
    assert response.get_json() == {"status": "cancelling", "platform": "fivee"}
    assert response.headers["Cache-Control"] == "no-store"
    assert cancel_event.is_set()
    with web_server.state_lock:
        assert web_server.state["status"] == "cancelling"
        assert web_server.state["message"] == "正在取消分析…"


def test_cancel_requires_auth_and_rejects_when_idle(isolated_web_state):
    client = web_server.app.test_client()
    unauthorized = client.post("/api/cancel", json={})
    assert unauthorized.status_code == 401

    idle = client.post(
        "/api/cancel",
        json={},
        headers={"Authorization": f"Bearer {web_server.config.SECRET_KEY}"},
    )
    assert idle.status_code == 409
    assert idle.get_json()["error"] == "No analysis is running"


def test_background_runner_publishes_cancelled_state(monkeypatch, isolated_web_state):
    cancel_event = threading.Event()
    cancel_event.set()

    def cancelled_runner(usernames, map_name, **options):
        assert options["cancel_event"] is cancel_event
        raise web_server.pipeline.AnalysisCancelled("cancelled")

    monkeypatch.setattr(web_server.pipeline, "run", cancelled_runner)
    with web_server.state_lock:
        web_server.state.update({
            "status": "cancelling",
            "platform": "fivee",
            "analysis_id": 42,
        })
        web_server._analysis_cancel_event = cancel_event
        web_server._analysis_cancel_id = 42

    completed, message = web_server._run_analysis(
        ["Alpha"], "de_mirage", cancel_event=cancel_event, analysis_id=42
    )

    assert completed is False
    assert message == "分析已取消，可重新开始"
    with web_server.state_lock:
        assert web_server.state["status"] == "cancelled"
        assert web_server._analysis_cancel_event is None
        assert web_server._analysis_cancel_id is None


def test_unified_cancel_routes_to_perfectworld_service(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)

    class FakeService:
        def __init__(self):
            self.calls = 0

        def cancel_analysis(self):
            self.calls += 1
            return {"accepted": True, "phase": "cancelling"}

    service = FakeService()
    monkeypatch.setattr(web_server, "_pwa_service", service)
    with web_server.state_lock:
        web_server._pwa_analysis_token = 91

    response = web_server.app.test_client().post("/api/cancel", json={})

    assert response.status_code == 202
    assert response.get_json() == {
        "status": "cancelling", "platform": "perfectworld"
    }
    assert service.calls == 1


def test_public_routes_do_not_require_access_key(monkeypatch, tmp_path):
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])
    monkeypatch.setattr(web_server.config, "OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setattr(web_server.config, "DEMO_DIR", str(tmp_path / "demos"))
    c = web_server.app.test_client()

    assert c.get("/").status_code == 200
    assert c.get("/api/maps").status_code == 200
    assert c.get("/healthz").get_json() == {"status": "alive"}
    ready = c.get("/readyz")
    assert ready.status_code == 200
    assert ready.get_json()["status"] == "ready"


def test_result_routes_are_public_and_do_not_cache(monkeypatch, tmp_path):
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    player_payload = {"username": "Alpha", "rounds": []}
    player_path = output_dir / "player_safe-domain.json"
    player_path.write_text(json.dumps(player_payload), encoding="utf-8")
    (output_dir / "analysis_summary.json").write_text(json.dumps({
        "results": [{"username": "Alpha", "domain": "safe-domain"}],
        "failed": [], "map": "de_mirage", "max_demos": 2, "mode": "normal",
    }), encoding="utf-8")
    monkeypatch.setattr(web_server.config, "OUTPUT_DIR", str(output_dir))
    c = web_server.app.test_client()

    for path in ("/api/status", "/api/results", "/api/player/safe-domain",
                 "/output/player_safe-domain.json"):
        response = c.get(path)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Pragma"] == "no-cache"


def test_status_restores_latest_saved_results_after_restart(
    monkeypatch, tmp_path, isolated_web_state
):
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    saved_result = {"username": "Alpha", "domain": "safe-domain"}
    (output_dir / "analysis_summary.json").write_text(json.dumps({
        "results": [saved_result], "failed": [], "map": "de_mirage",
        "max_demos": 4, "mode": "fast",
    }), encoding="utf-8")
    monkeypatch.setattr(web_server.config, "OUTPUT_DIR", str(output_dir))

    response = web_server.app.test_client().get("/api/status")
    body = response.get_json()

    assert response.status_code == 200
    assert body["status"] == "done"
    assert body["message"] == "已加载最近一次分析结果"
    assert body["results"] == [saved_result]
    assert body["map"] == "de_mirage"
    assert body["max_demos"] == 4
    assert body["mode"] == "fast"


def test_authorization_header_takes_precedence_over_legacy_body_key(monkeypatch):
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])
    c = web_server.app.test_client()
    response = c.post("/api/analyze", json={
        "usernames": ["Alpha"],
        "map": "de_mirage",
        "key": web_server.config.SECRET_KEY,
    }, headers={"Authorization": "Bearer wrong"})

    assert response.status_code == 403
    assert response.headers["Cache-Control"] == "no-store"


def test_health_and_readiness_are_generic_and_self_cleaning(monkeypatch, tmp_path):
    output_dir = tmp_path / "new-output"
    demo_dir = tmp_path / "new-demos"
    monkeypatch.setattr(web_server.config, "OUTPUT_DIR", str(output_dir))
    monkeypatch.setattr(web_server.config, "DEMO_DIR", str(demo_dir))
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])
    c = web_server.app.test_client()

    health = c.get("/healthz")
    assert health.status_code == 200
    assert health.get_json() == {"status": "alive"}

    ready = c.get("/readyz")
    assert ready.status_code == 200
    assert ready.get_json() == {
        "status": "ready",
        "checks": {
            "secret_configured": True,
            "maps_available": True,
            "output_writable": True,
            "demo_cache_writable": True,
        },
    }
    assert ready.headers["Cache-Control"] == "no-store"
    assert list(output_dir.iterdir()) == []
    assert list(demo_dir.iterdir()) == []


def test_local_mode_is_ready_without_a_server_secret(monkeypatch, tmp_path):
    monkeypatch.setattr(web_server.config, "SECRET_KEY", "")
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    monkeypatch.setattr(web_server.config, "OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setattr(web_server.config, "DEMO_DIR", str(tmp_path / "demos"))
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])

    response = web_server.app.test_client().get("/readyz")

    assert response.status_code == 200
    assert response.get_json()["checks"]["secret_configured"] is True


def test_readiness_failure_does_not_expose_paths_or_errors(monkeypatch, tmp_path):
    monkeypatch.setattr(web_server.config, "SECRET_KEY", "")
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: [])
    monkeypatch.setattr(web_server, "_directory_is_writable", lambda _path: False)
    c = web_server.app.test_client()

    response = c.get("/readyz")
    body = response.get_json()
    assert response.status_code == 503
    assert body["status"] == "not_ready"
    assert set(body) == {"status", "checks"}
    assert set(body["checks"]) == {
        "secret_configured", "maps_available", "output_writable",
        "demo_cache_writable",
    }
    assert not any(body["checks"].values())
    assert str(tmp_path) not in response.get_data(as_text=True)

def test_analyze_requires_map():
    c = web_server.app.test_client()
    r = c.post("/api/analyze", json={
        "usernames": ["x"], "key": web_server.config.SECRET_KEY
    })
    assert r.status_code == 400          # missing map
    body = r.get_json()
    assert "map" in body["error"].lower()

def test_analyze_bad_key():
    c = web_server.app.test_client()
    r = c.post("/api/analyze", json={"usernames":["x"],"map":"de_mirage","key":"wrong"})
    assert r.status_code == 403


def test_analyze_requires_access_key():
    c = web_server.app.test_client()
    response = c.post("/api/analyze", json={
        "usernames": ["x"], "map": "de_mirage",
    })
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == 'Bearer realm="CS-Scout"'


def test_loopback_local_mode_allows_keyless_analysis(monkeypatch, isolated_web_state):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])
    launched = []

    class CapturedThread:
        def __init__(self, target, args=(), daemon=None):
            launched.append((target, args, daemon))

        def start(self):
            return None

    monkeypatch.setattr(web_server.threading, "Thread", CapturedThread)
    response = web_server.app.test_client().post("/api/analyze", json={
        "usernames": ["Alpha"], "map": "de_mirage", "max_demos": 1,
    })

    assert response.status_code == 200
    assert len(launched) == 1


def test_local_mode_never_bypasses_key_for_non_loopback_request(monkeypatch):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    response = web_server.app.test_client().post(
        "/api/analyze",
        json={"usernames": ["Alpha"], "map": "de_mirage"},
        environ_base={"REMOTE_ADDR": "203.0.113.10"},
    )
    assert response.status_code == 401


def test_local_index_hides_key_field_and_hosted_index_has_blank_field(monkeypatch):
    client = web_server.app.test_client()
    hosted_html = client.get("/").get_data(as_text=True)
    assert 'id="key"' in hosted_html
    assert 'id="key" type="password"' in hosted_html
    assert 'placeholder=' not in hosted_html[hosted_html.index('id="key"'):hosted_html.index('id="key"') + 180]
    assert 'data-local-analysis="false"' in hosted_html

    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    local_html = client.get("/").get_data(as_text=True)
    assert 'id="key"' not in local_html
    assert 'data-local-analysis="true"' in local_html

    monkeypatch.setattr(web_server.config, "HOST", "0.0.0.0")
    unsafe_html = client.get("/").get_data(as_text=True)
    assert 'id="key"' in unsafe_html
    assert 'data-local-analysis="false"' in unsafe_html


def test_index_contains_unified_replay_layout():
    c = web_server.app.test_client()
    r = c.get("/")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "/static/style.css" in html
    assert 'id="speed-1"' in html
    assert 'id="speed-2"' in html
    assert 'id="speed-4"' in html
    assert 'data-playback-speed="2" class="active" aria-pressed="true"' in html
    assert 'id="side-ct"' in html
    assert 'id="side-t"' in html
    assert 'id="playpause"' in html
    assert 'id="scrub"' in html
    assert 'id="view-switcher"' in html
    assert 'id="view-toolbar"' in html
    assert 'role="group" aria-label="回放视图选择"' in html
    assert 'id="buy-all"' in html
    assert 'id="buy-all-canvas"' in html
    assert 'id="pistol"' in html
    assert 'id="pistol-canvas"' in html
    assert 'class="replay-canvas"' in html
    assert 'id="cards"' in html
    assert 'id="settings-drawer"' in html
    assert 'id="mode-normal"' in html
    assert 'id="mode-fast"' in html
    normal_start = html.index('<button id="mode-normal"')
    normal_tag = html[normal_start:html.index(">", normal_start)]
    assert 'data-analysis-mode="normal"' in normal_tag
    assert 'class="active"' in normal_tag
    assert 'aria-pressed="true"' in normal_tag
    assert html.index('id="run"') < html.index('id="settings-drawer"')
    css_resp = c.get("/static/style.css")
    assert css_resp.status_code == 200
    css = css_resp.get_data(as_text=True)
    assert "max-height: min(72dvh, calc(100dvh - var(--header-height) - 190px), 760px)" in css
    assert "<h2>扫描设置</h2>" not in html
    assert "<h1>对手回放分析</h1>" not in html
    assert "20 秒战术窗口" not in html
    assert "<h2>合并手枪局</h2>" not in html
    assert "0.0 / 20.0s" in html
    header = html[html.index("<header"):html.index("</header>")]
    assert 'id="speed-2"' in header
    assert 'id="side-ct"' not in header
    assert html.index('id="view-switcher"') < html.index('id="side-ct"') < html.index('id="pistol"')


def test_index_places_platform_switch_above_shared_map_controls(monkeypatch):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    html = web_server.app.test_client().get("/").get_data(as_text=True)

    assert '<div class="brand-copy">CS-Scout</div>' in html
    assert "Replay intelligence" not in html
    assert 'id="mode-match"' in html
    assert 'id="mode-review"' in html
    assert 'data-app-mode="match" class="active" aria-pressed="true"' in html
    assert 'id="platform-5e"' in html
    assert 'id="platform-perfectworld"' in html
    assert 'id="platform-local-demos"' in html
    assert html.index('id="mode-match"') < html.index('id="platform-5e"')
    assert html.index('id="platform-5e"') < html.index('id="map"')
    assert 'id="fivee-client-bar"' in html
    assert 'id="fivee-launch-btn"' in html
    assert 'id="fivee-select-executable"' in html
    assert 'id="pwa-component"' in html
    assert 'id="pwa-select-directory"' in html
    assert 'data-platform="5e" class="active" aria-pressed="true"' in html
    assert 'id="player-input-label"' in html
    assert 'id="platform-player-list"' in html
    assert 'id="platform-actions"' in html
    assert 'id="pwa-hint"' not in html
    assert 'id="player-input-label"' in html and '>对手</label>' in html
    assert '<button id="run" type="button">开始分析</button>' in html
    assert '<strong id="empty-title">等待对局</strong>' in html
    assert 'id="empty-fivee-action"' in html
    assert 'id="local-demo-workspace"' in html
    assert 'id="local-demo-pick-btn"' in html
    assert 'id="analysis-board"' in html
    assert 'id="settings-drawer"' in html
    assert 'id="cache-clear-btn"' in html
    assert 'id="check-update-btn"' in html
    assert 'id="shutdown-server-btn"' in html
    assert 'id="mode-fast"' not in html
    assert 'class="sidebar-scroll"' in html
    assert 'id="progress-panel"' in html
    assert 'id="progress-track"' in html
    assert 'id="progress-fill"' in html
    assert 'id="failure-details"' in html


def test_hosted_index_hides_desktop_only_perfectworld_switch(monkeypatch):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", False)
    html = web_server.app.test_client().get("/").get_data(as_text=True)

    assert 'id="platform-5e"' in html
    assert 'id="platform-perfectworld"' not in html


def test_desktop_platform_routes_are_disabled_outside_local_mode(monkeypatch):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", False)

    assert web_server.app.test_client().get("/api/pwa/status").status_code == 404
    assert web_server.app.test_client().get("/api/5e/status").status_code == 404
    assert web_server.app.test_client().post(
        "/api/pwa/manual/analyze", json={}
    ).status_code == 404


def test_manual_pwa_analysis_starts_shared_cancellable_job(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])

    class FakeService:
        def snapshot(self):
            return {"signer": {"ready": True}}

    started = []

    class FakeThread:
        def __init__(self, *, target, args, daemon):
            started.append((target, args, daemon))

        def start(self):
            return None

    monkeypatch.setattr(web_server, "_pwa_service", FakeService())
    monkeypatch.setattr(web_server.threading, "Thread", FakeThread)

    response = web_server.app.test_client().post(
        "/api/pwa/manual/analyze",
        json={
            "usernames": ["Alpha", "Bravo"],
            "map": "de_mirage",
            "max_demos": 4,
        },
    )

    assert response.status_code == 200
    assert response.get_json() == {"status": "started", "count": 2}
    assert started[0][0] is web_server._run_pwa_manual_analysis
    assert started[0][1][:3] == (["Alpha", "Bravo"], "de_mirage", 4)
    with web_server.state_lock:
        assert web_server.state["status"] == "running"
        assert web_server.state["platform"] == "perfectworld"
        assert web_server.state["total_players"] == 2
        assert web_server._analysis_cancel_event is started[0][1][3]


def test_manual_pwa_analysis_requires_ready_component(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])

    class FakeService:
        def snapshot(self):
            return {"signer": {"ready": False}}

    monkeypatch.setattr(web_server, "_pwa_service", FakeService())
    response = web_server.app.test_client().post(
        "/api/pwa/manual/analyze",
        json={"usernames": ["Alpha"], "map": "de_mirage", "max_demos": 2},
    )

    assert response.status_code == 409
    assert response.get_json()["error"] == "Perfect World component is not ready"


def test_pwa_status_includes_manual_analysis_results(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)

    class FakeService:
        def snapshot(self):
            return {
                "platform": "perfectworld",
                "phase": "waiting",
                "signer": {"ready": True},
            }

    monkeypatch.setattr(web_server, "_pwa_service", FakeService())
    with web_server.state_lock:
        web_server.state.update({
            "status": "done",
            "platform": "perfectworld",
            "message": "done",
            "results": [{"username": "Alpha", "domain": "pwa_76561198000000001"}],
            "failed": [],
        })

    body = web_server.app.test_client().get("/api/pwa/status").get_json()

    assert body["analysis"]["status"] == "done"
    assert body["analysis"]["results"][0]["username"] == "Alpha"


def test_manual_pwa_runner_publishes_results_and_can_run_again(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(
        web_server,
        "_execute_pwa_manual_analysis",
        lambda usernames, map_name, max_demos, **options: {
            "results": [{"username": usernames[0], "domain": "pwa_76561198000000001"}],
            "failed": [],
        },
    )
    cancel_event = threading.Event()
    with web_server.state_lock:
        web_server.state.update({
            "status": "running",
            "platform": "perfectworld",
            "analysis_id": 73,
        })
        web_server._analysis_cancel_event = cancel_event
        web_server._analysis_cancel_id = 73

    assert web_server._run_pwa_manual_analysis(
        ["Alpha"], "de_mirage", 2, cancel_event, 73
    ) is True

    with web_server.state_lock:
        assert web_server.state["status"] == "done"
        assert web_server.state["results"][0]["username"] == "Alpha"
        assert web_server._analysis_cancel_event is None


def test_manual_pwa_identity_failure_does_not_discard_other_players(monkeypatch):
    from perfectworld_experiment.pwa_client import PerfectWorldPlayer

    class FakePerfectClient:
        def __init__(self, account_steamid, access_token):
            assert account_steamid == "76561198000000000"
            assert access_token == "session-secret"

        def resolve_player(self, username):
            if username == "Missing":
                raise LookupError("not found")
            return PerfectWorldPlayer(
                "1001", "76561198000000001", username
            )

    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.PerfectWorldClient",
        FakePerfectClient,
    )
    players, failed = web_server._resolve_pwa_manual_players(
        ["Alpha", "Missing"],
        SimpleNamespace(
            current_match=None,
            session=SimpleNamespace(
                account_steamid="76561198000000000",
                access_token="session-secret",
            ),
        ),
    )

    assert [player.nickname for player in players] == ["Alpha"]
    assert failed == [{
        "username": "Missing",
        "reason": "未找到完美平台玩家，请检查用户名或改用 SteamID64",
    }]


def test_manual_pwa_identity_preserves_safe_ambiguity_message(monkeypatch):
    from perfectworld_experiment.pwa_client import PerfectWorldLookupError

    class AmbiguousPerfectClient:
        def __init__(self, account_steamid, access_token):
            pass

        def resolve_player(self, username):
            raise PerfectWorldLookupError("完美平台用户名不唯一，请改用 SteamID64")

    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.PerfectWorldClient",
        AmbiguousPerfectClient,
    )
    players, failed = web_server._resolve_pwa_manual_players(
        ["同名玩家"],
        SimpleNamespace(
            current_match=None,
            session=SimpleNamespace(
                account_steamid="76561198000000000",
                access_token="session-secret",
            ),
        ),
    )

    assert players == []
    assert failed == [{
        "username": "同名玩家",
        "reason": "完美平台用户名不唯一，请改用 SteamID64",
    }]


def test_perfectworld_routes_share_the_main_app_and_stay_loopback_only(
    monkeypatch, tmp_path, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    output_dir = tmp_path / "pwa-output"
    output_dir.mkdir()
    domain = "pwa_76561198000000000"
    payload = {"username": "Opponent", "rounds": []}
    (output_dir / f"player_{domain}.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )

    class FakeService:
        def __init__(self):
            self.started = 0
            self.max_demos = 6
            self.directory_selections = 0

        def start(self):
            self.started += 1

        def snapshot(self):
            return {
                "platform": "perfectworld", "phase": "waiting",
                "message": "waiting", "results": [], "failed": [],
            }

        def configure(self, *, max_demos):
            self.max_demos = max_demos
            return {"max_demos": max_demos, "busy": False}

        def request_analysis(self):
            return {"accepted": True, "phase": "queued"}

        def choose_install_directory(self):
            self.directory_selections += 1
            return {
                "selected": True,
                "cancelled": False,
                "signer": {
                    "ready": True,
                    "code": "ready",
                    "message": "完美平台组件已就绪",
                    "path": "C:/Perfect/plugin/PvpAlive.dll",
                    "source": "selected",
                },
            }

    service = FakeService()
    monkeypatch.setattr(web_server, "_pwa_service", service)
    monkeypatch.setattr(web_server, "_pwa_output_dir", str(output_dir))
    client = web_server.app.test_client()

    configured = client.post("/api/pwa/config", json={"max_demos": 4})
    assert configured.status_code == 200
    assert configured.get_json() == {"max_demos": 4, "busy": False}
    assert service.max_demos == 4

    status = client.get("/api/pwa/status")
    assert status.status_code == 200
    assert status.get_json()["platform"] == "perfectworld"
    assert status.headers["Cache-Control"] == "no-store"

    assert client.post("/api/pwa/dll/select").status_code == 403
    selected = client.post(
        "/api/pwa/dll/select", headers={"X-CS-Scout-Request": "1"}
    )
    assert selected.status_code == 200
    assert selected.get_json()["signer"]["code"] == "ready"
    assert service.directory_selections == 1
    assert selected.headers["Cache-Control"] == "no-store"

    with web_server.state_lock:
        web_server.state.update({
            "status": "done",
            "platform": "perfectworld",
            "results": [{"username": "Old manual result"}],
        })
    analyze = client.post("/api/pwa/analyze")
    assert analyze.status_code == 200
    assert analyze.get_json() == {"accepted": True, "phase": "queued"}
    with web_server.state_lock:
        assert web_server.state["status"] == "idle"
        assert web_server.state["results"] == []

    player = client.get(f"/api/pwa/player/{domain}")
    assert player.status_code == 200
    assert player.get_json() == payload
    assert player.headers["Cache-Control"] == "no-store"

    remote = client.get(
        "/api/pwa/status", environ_base={"REMOTE_ADDR": "203.0.113.10"}
    )
    assert remote.status_code == 404


def test_fivee_routes_detect_confirm_and_start_shared_pipeline(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])
    launched = []

    class CapturedThread:
        def __init__(self, target, args=(), daemon=None):
            self.target = target
            self.args = args

        def start(self):
            launched.append((self.target, self.args))

    class FakeService:
        def __init__(self):
            self.started = 0
            self.phase = "awaiting_confirmation"
            self.analysis_started = 0
            self.executable_selections = 0

        def start(self):
            self.started += 1

        def configure(self, *, max_demos, mode):
            return {"max_demos": max_demos, "mode": mode, "busy": False}

        def choose_executable(self):
            self.executable_selections += 1
            return {
                "selected": True,
                "cancelled": False,
                "executable": {
                    "ready": True,
                    "path": r"D:\Games\5E\5EClient.exe",
                },
            }

        def snapshot(self):
            return {
                "platform": "fivee",
                "phase": self.phase,
                "message": "ready",
                "analysis_id": getattr(self, "analysis_id", None),
                "targets": [{"username": f"Opponent {index}"} for index in range(5)],
            }

        def select_own_team(self, team):
            self.phase = "awaiting_confirmation"
            return {"accepted": team == "t1", "phase": self.phase}

        def analysis_payload(self, *, map_override=""):
            targets = [{
                "username": f"Opponent {index}",
                "domain": f"opponent-{index}",
                "steamid": f"7656119800000{index:04d}",
            } for index in range(5)]
            return {
                "usernames": [target["username"] for target in targets],
                "player_hints": targets,
                "map": map_override or "de_mirage",
                "max_demos": 4,
                "mode": "fast",
            }

        def mark_analysis_started(self, analysis_id=None):
            self.analysis_started += 1
            self.analysis_id = analysis_id
            self.phase = "analyzing"

        def mark_analysis_start_failed(self):
            self.phase = "awaiting_confirmation"

    service = FakeService()
    monkeypatch.setattr(web_server, "_fivee_service", service)
    monkeypatch.setattr(web_server, "threading", SimpleNamespace(Thread=CapturedThread))
    client = web_server.app.test_client()

    configured = client.post("/api/5e/config", json={
        "max_demos": 4, "mode": "fast",
    })
    assert configured.status_code == 200
    assert configured.get_json() == {"max_demos": 4, "mode": "fast", "busy": False}

    status = client.get("/api/5e/status")
    assert status.status_code == 200
    assert status.get_json()["platform"] == "fivee"
    assert status.headers["Cache-Control"] == "no-store"

    missing_marker = client.post("/api/5e/exe/select")
    assert missing_marker.status_code == 403
    executable = client.post(
        "/api/5e/exe/select", headers={"X-CS-Scout-Request": "1"}
    )
    assert executable.status_code == 200
    assert executable.get_json()["selected"] is True
    assert service.executable_selections == 1

    selected = client.post("/api/5e/team", json={"team": "t1"})
    assert selected.status_code == 200

    analyze = client.post("/api/5e/analyze", json={"map": "de_mirage"})
    assert analyze.status_code == 200
    assert analyze.get_json() == {"status": "started", "count": 5, "mode": "fast"}
    assert service.analysis_started == 1
    assert len(launched) == 1
    assert launched[0][0] is web_server._run_fivee_analysis
    assert launched[0][1][4][0]["domain"] == "opponent-0"
    with web_server.state_lock:
        assert web_server.state["status"] == "running"
        assert web_server.state["map"] == "de_mirage"

    remote = client.get(
        "/api/5e/status", environ_base={"REMOTE_ADDR": "203.0.113.10"}
    )
    assert remote.status_code == 404


def test_fivee_status_is_read_only_and_merges_same_run_results(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)

    class FakeService:
        def __init__(self):
            self.started = 0

        def start(self):
            self.started += 1

        def snapshot(self):
            return {
                "platform": "fivee", "phase": "ready", "message": "ready",
                "analysis_id": 12, "targets": [], "team_options": [],
            }

    service = FakeService()
    monkeypatch.setattr(web_server, "_fivee_service", service)
    with web_server.state_lock:
        web_server.state.update({
            "status": "done", "platform": "fivee", "analysis_id": 12,
            "message": "done", "results": [{"domain": "exact-domain"}],
            "failed": [], "progress": [],
        })

    body = web_server.app.test_client().get("/api/5e/status").get_json()

    assert service.started == 0
    assert body["analysis"]["status"] == "done"
    assert body["analysis"]["results"] == [{"domain": "exact-domain"}]


def test_fivee_status_keeps_completed_manual_results_without_service_run_id(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)

    class FakeService:
        def snapshot(self):
            return {
                "platform": "fivee", "phase": "waiting", "message": "waiting",
                "analysis_id": None, "targets": [], "team_options": [],
            }

    monkeypatch.setattr(web_server, "_fivee_service", FakeService())
    with web_server.state_lock:
        web_server.state.update({
            "status": "done", "platform": "fivee", "analysis_id": 99,
            "message": "done", "results": [
                {"domain": "first"}, {"domain": "last-finished"}
            ],
            "failed": [], "progress": [],
        })

    body = web_server.app.test_client().get("/api/5e/status").get_json()

    assert [item["domain"] for item in body["analysis"]["results"]] == [
        "first", "last-finished",
    ]


def test_perfectworld_and_fivee_analysis_are_mutually_exclusive(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])

    class FakePwaService:
        def request_analysis(self):
            raise AssertionError("busy coordinator should reject before queueing")

    monkeypatch.setattr(web_server, "_pwa_service", FakePwaService())
    with web_server.state_lock:
        web_server.state["status"] = "running"

    client = web_server.app.test_client()
    assert client.post("/api/pwa/analyze").status_code == 409

    with web_server.state_lock:
        web_server.state["status"] = "idle"
        web_server._pwa_analysis_token = 99
    response = client.post("/api/analyze", json={
        "usernames": ["Alpha"], "map": "de_mirage", "max_demos": 1,
    })
    assert response.status_code == 409


def test_frontend_registers_button_switched_replay_views():
    c = web_server.app.test_client()
    response = c.get("/static/app.js")
    assert response.status_code == 200
    source = response.get_data(as_text=True)
    assert 'registerReplayView("buy-all", "常规局（全员）"' in source
    assert 'registerReplayView("pistol", "手枪局（全员）"' in source
    assert 'registerReplayView(`buy:${domain}`, username, card, buyPlayer, color, `${username} 常规局`)' in source
    assert 'button.setAttribute("aria-pressed", String(active))' in source
    assert 'replayViews.get(activeViewKey)' in source
    assert 'clock = { elapsed: 0, playing: true, speed: 2' in source
    assert 'requestProtectedJSON("/api/analyze"' in source
    assert 'requestJSON("/api/status")' in source
    assert 'requestJSON(`/api/player/${encodeURIComponent(domain)}`' in source
    assert 'requestJSON("/api/pwa/status")' in source
    assert 'requestJSON(`/api/pwa/player/${encodeURIComponent(domain)}`' in source
    assert 'requestJSON("/api/pwa/config"' in source
    assert 'requestJSON("/api/pwa/analyze"' in source
    assert 'requestJSON("/api/pwa/dll/select"' in source
    assert 'automaticMode && pwaSignerReady &&' in source
    assert 'requestJSON("/api/pwa/manual/analyze"' in source
    assert 'else if (publicMonitoringEnabled) schedulePoll(epoch, 5000)' in source
    assert 'void poll(pollEpoch)' in source


def test_analyze_mode_defaults_to_normal_and_accepts_fast(monkeypatch):
    launched = []

    class CapturedThread:
        def __init__(self, target, args=(), daemon=None):
            self.target = target
            self.args = args

        def start(self):
            launched.append(self.args)

    monkeypatch.setattr(web_server, "threading", SimpleNamespace(Thread=CapturedThread))
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])
    with web_server.state_lock:
        previous_state = copy.deepcopy(web_server.state)
    try:
        client = web_server.app.test_client()
        normal = client.post("/api/analyze", json={
            "usernames": ["Alpha"], "map": "de_mirage",
            "max_demos": 2, "key": web_server.config.SECRET_KEY,
        })
        assert normal.status_code == 200
        assert normal.get_json()["mode"] == "normal"
        assert launched[-1][-1] == "normal"
        with web_server.state_lock:
            assert web_server.state["mode"] == "normal"
            web_server.state["status"] = "idle"

        fast = client.post("/api/analyze", json={
            "usernames": ["Bravo"], "map": "de_mirage", "mode": "fast",
            "max_demos": 2,
        }, headers={"Authorization": f"Bearer {web_server.config.SECRET_KEY}"})
        assert fast.status_code == 200
        assert fast.get_json()["mode"] == "fast"
        assert launched[-1][-1] == "fast"
        with web_server.state_lock:
            assert web_server.state["mode"] == "fast"
    finally:
        with web_server.state_lock:
            web_server.state.clear()
            web_server.state.update(previous_state)


def test_analyze_rejects_invalid_mode(monkeypatch):
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])
    client = web_server.app.test_client()
    base = {
        "usernames": ["Alpha"], "map": "de_mirage",
        "max_demos": 1, "key": web_server.config.SECRET_KEY,
    }
    for invalid_mode in ("turbo", "", 1, True, None):
        response = client.post(
            "/api/analyze", json={**base, "mode": invalid_mode}
        )
        assert response.status_code == 400
        assert "mode" in response.get_json()["error"]


def test_concurrent_analyze_requests_start_only_one_job(
    monkeypatch, isolated_web_state
):
    request_barrier = threading.Barrier(2)
    map_barrier = threading.Barrier(2)
    started = []
    started_lock = threading.Lock()

    class CapturedThread:
        def __init__(self, target, args=(), daemon=None):
            self.target = target
            self.args = args

        def start(self):
            with started_lock:
                started.append((self.target, self.args))

    def available_maps():
        map_barrier.wait(timeout=5)
        return ["de_mirage"]

    monkeypatch.setattr(web_server, "threading", SimpleNamespace(Thread=CapturedThread))
    monkeypatch.setattr(web_server.maps, "available_maps", available_maps)

    def post_analyze(username):
        request_barrier.wait(timeout=5)
        with web_server.app.test_client() as client:
            response = client.post("/api/analyze", json={
                "usernames": [username],
                "map": "de_mirage",
                "max_demos": 1,
                "key": web_server.config.SECRET_KEY,
            })
            return response.status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(post_analyze, "Alpha"),
            executor.submit(post_analyze, "Bravo"),
        ]
        statuses = [future.result(timeout=5) for future in futures]

    assert sorted(statuses) == [200, 409]
    assert len(started) == 1
    with web_server.state_lock:
        assert web_server.state["status"] == "running"


def test_analyze_thread_start_failure_restores_api_state(
    monkeypatch, isolated_web_state
):
    class FailingThread:
        def __init__(self, target, args=(), daemon=None):
            self.target = target
            self.args = args

        def start(self):
            raise RuntimeError("worker unavailable")

    monkeypatch.setattr(web_server, "threading", SimpleNamespace(Thread=FailingThread))
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])

    client = web_server.app.test_client()
    response = client.post("/api/analyze", json={
        "usernames": ["Alpha"],
        "map": "de_mirage",
        "mode": "fast",
        "max_demos": 1,
        "key": web_server.config.SECRET_KEY,
    })

    assert response.status_code == 503
    assert response.is_json
    assert response.get_json().get("error")
    with web_server.state_lock:
        assert web_server.state["status"] == "error"
        assert web_server.state["message"]


def test_run_analysis_dispatches_fast_pipeline(monkeypatch):
    called = []

    def fake_fast(usernames, map_name, max_demos, progress_cb, result_cb):
        called.append((usernames, map_name, max_demos))
        progress_cb(0, 1, "Alpha input", 2, "解析 Steam ID...")
        progress_cb(0, 1, "Alpha", 4, "解析 demo 1/2...")
        return [], []

    monkeypatch.setattr(web_server.pipeline, "run_fast", fake_fast)
    with web_server.state_lock:
        previous_state = copy.deepcopy(web_server.state)
        web_server.state.update({"status": "running", "results": [], "failed": []})
    try:
        web_server._run_analysis(["Alpha"], "de_mirage", max_demos=2, mode="fast")
        assert called == [(["Alpha"], "de_mirage", 2)]
        with web_server.state_lock:
            assert web_server.state["status"] == "done"
            assert web_server.state["message"].startswith("快速分析完成")
            progress = web_server.state["progress"]
            assert len(progress) == 1
            assert progress[0]["id"] == "Alpha"
            assert progress[0]["step"] == 4
            assert progress[0]["msg"] == "解析 demo 1/2..."
            assert progress[0]["index"] == 0
            assert progress[0]["total"] == 1
            assert isinstance(progress[0]["updated_at"], float)
    finally:
        with web_server.state_lock:
            web_server.state.clear()
            web_server.state.update(previous_state)


def test_run_analysis_does_not_publish_internal_exception_details(monkeypatch):
    internal_detail = "private-path /var/lib/cs-scout/demos/example.dem"

    def failing_run(*args, **kwargs):
        raise RuntimeError(internal_detail)

    monkeypatch.setattr(web_server.pipeline, "run", failing_run)
    with web_server.state_lock:
        previous_state = copy.deepcopy(web_server.state)
        web_server.state.update({"status": "running", "results": [], "failed": []})
    try:
        web_server._run_analysis(["Alpha"], "de_mirage", max_demos=1)
        with web_server.state_lock:
            assert web_server.state["status"] == "error"
            assert internal_detail not in web_server.state["message"]
            assert web_server.state["message"] == "分析失败，请查看服务器日志"
    finally:
        with web_server.state_lock:
            web_server.state.clear()
            web_server.state.update(previous_state)

def test_grenade_icon_route_is_allowlisted():
    c = web_server.app.test_client()
    expected = {
        "smokegrenade.svg", "flashbang.svg", "hegrenade.svg",
        "incgrenade.svg", "molotov_bottle.svg", "inferno.svg", "map_smoke.svg",
    }
    for filename in expected:
        r = c.get(f"/icons/{filename}")
        assert r.status_code == 200
        assert r.mimetype == "image/svg+xml"
        assert b"<svg" in r.data

    assert c.get("/icons/decoy.svg").status_code == 404
    assert c.get("/icons/%2e%2e/AGENTS.md").status_code == 404


def test_analyze_rejects_non_object_json():
    c = web_server.app.test_client()
    assert c.post("/api/analyze", json=["not", "an", "object"]).status_code == 400
    assert c.post("/api/analyze", data="not-json",
                  content_type="application/json").status_code == 400


def test_analyze_rejects_invalid_usernames():
    c = web_server.app.test_client()
    key = web_server.config.SECRET_KEY
    base = {"map": "de_mirage", "key": key}
    assert c.post("/api/analyze", json={**base, "usernames": "player"}).status_code == 400
    assert c.post("/api/analyze", json={**base, "usernames": [""]}).status_code == 400
    assert c.post("/api/analyze", json={**base, "usernames": [123]}).status_code == 400
    assert c.post("/api/analyze", json={
        **base, "usernames": ["x" * (web_server.MAX_USERNAME_LENGTH + 1)]
    }).status_code == 400


def test_analyze_rejects_unknown_map_and_bad_depth(monkeypatch):
    c = web_server.app.test_client()
    key = web_server.config.SECRET_KEY
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])
    unknown = c.post("/api/analyze", json={
        "usernames": ["player"], "map": "de_fake", "max_demos": 2, "key": key
    })
    assert unknown.status_code == 400
    assert "map" in unknown.get_json()["error"].lower()

    malformed = c.post("/api/analyze", json={
        "usernames": ["player"], "map": "de_mirage", "max_demos": "many", "key": key
    })
    assert malformed.status_code == 400
    assert "max_demos" in malformed.get_json()["error"]


def test_player_domain_rejects_unsafe_identifier():
    c = web_server.app.test_client()
    headers = {"Authorization": f"Bearer {web_server.config.SECRET_KEY}"}
    assert c.get("/api/player/not.a.domain", headers=headers).status_code == 404
    assert c.get("/api/player/%2e%2e", headers=headers).status_code == 404


def test_analyze_is_disabled_without_configured_secret(monkeypatch):
    monkeypatch.setattr(web_server.config, "SECRET_KEY", "")
    c = web_server.app.test_client()
    response = c.post("/api/analyze", json={
        "usernames": ["player"], "map": "de_mirage", "key": "anything"
    })
    assert response.status_code == 503
    assert "CS_SCOUT_SECRET_KEY" in response.get_json()["error"]


def test_analyze_rejects_oversized_request_body():
    c = web_server.app.test_client()
    response = c.post(
        "/api/analyze",
        data="x" * (web_server.app.config["MAX_CONTENT_LENGTH"] + 1),
        content_type="application/json",
    )
    assert response.status_code == 413


def test_analysis_publishes_each_player_result_incrementally(monkeypatch):
    result = {
        "username": "Neo", "domain": "safe-domain",
        "player_json": "/output/player_safe-domain.json",
        "combat_stats": {"kd": 1.2, "awp_rate": 40.0},
        "demos_found": 1, "round_count": 3,
    }
    observed_during_run = []

    def fake_run(usernames, map_name, max_demos, progress_cb, result_cb):
        result_cb(result)
        with web_server.state_lock:
            observed_during_run.extend(web_server.state["results"])
        return [result], []

    monkeypatch.setattr(web_server.pipeline, "run", fake_run)
    with web_server.state_lock:
        previous_state = copy.deepcopy(web_server.state)
        web_server.state.update({"status": "running", "results": [], "failed": []})
    try:
        web_server._run_analysis(["Neo"], "de_mirage", max_demos=1)
        assert observed_during_run == [result]
        with web_server.state_lock:
            assert web_server.state["status"] == "done"
            assert web_server.state["results"] == [result]
    finally:
        with web_server.state_lock:
            web_server.state.clear()
            web_server.state.update(previous_state)


# ── Perfect World automatic analysis: ownership monitor must not leak ────────


def test_automatic_pwa_analysis_releases_slot_when_monitor_cannot_start(
    monkeypatch, isolated_web_state
):
    """A failed ownership monitor must not leave the analysis slot claimed."""
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    cancelled = []

    class FakeService:
        def request_analysis(self):
            return {"accepted": True, "phase": "queued"}

        def snapshot(self):
            return {"phase": "queued"}

        def cancel_analysis(self):
            cancelled.append(True)
            return {"accepted": True}

    class ExplodingThread:
        def __init__(self, *, target, args, daemon):
            self.target, self.args = target, args

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(web_server, "_pwa_service", FakeService())
    monkeypatch.setattr(web_server.threading, "Thread", ExplodingThread)

    response = web_server.app.test_client().post("/api/pwa/analyze")

    assert response.status_code == 503
    assert cancelled, "the untracked analysis must be cancelled"
    with web_server.state_lock:
        assert web_server._pwa_analysis_token is None


def test_pwa_ownership_monitor_times_out_and_releases_slot(isolated_web_state):
    """A service stuck in 'queued' must not hold the analysis slot forever."""

    class StuckService:
        def snapshot(self):
            return {"phase": "queued"}

    with web_server.state_lock:
        web_server._pwa_analysis_token = 11

    worker = threading.Thread(
        target=web_server._watch_pwa_analysis,
        args=(StuckService(), 11),
        kwargs={"timeout_s": 0.05},
        daemon=True,
    )
    worker.start()
    worker.join(2.0)

    assert not worker.is_alive(), "the monitor must stop after its timeout"
    with web_server.state_lock:
        assert web_server._pwa_analysis_token is None


# ── Pre-match panel endpoint ────────────────────────────────────────────────


def test_prep_endpoint_returns_the_service_panel(monkeypatch, isolated_web_state):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    panel = {
        "available": True,
        "source": "perfectworld",
        "match_id": "match-1",
        "map": "de_dust2",
        "own_side": 1,
        "teams": [
            {"side": 1, "label": "ours", "players": []},
            {"side": 2, "label": "theirs", "players": []},
        ],
        "unassigned": [],
        "stats_coverage": {"with_stats": 10, "total": 10},
    }

    class FakeService:
        def snapshot(self):
            return {"prep": dict(panel), "log": {"file_mtime": None}}

    monkeypatch.setattr(web_server, "_pwa_service", FakeService())

    response = web_server.app.test_client().get("/api/prep/current")

    assert response.status_code == 200
    body = response.get_json()
    assert body["map"] == "de_dust2"
    assert body["own_side"] == 1
    assert [team["label"] for team in body["teams"]] == ["ours", "theirs"]
    assert body["fresh"] is False


def test_prep_endpoint_is_hidden_outside_local_mode(monkeypatch):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", False)

    assert web_server.app.test_client().get("/api/prep/current").status_code == 404


def test_prep_endpoint_degrades_when_no_match_is_detected(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)

    class FakeService:
        def snapshot(self):
            return {"prep": None}

    monkeypatch.setattr(web_server, "_pwa_service", FakeService())

    response = web_server.app.test_client().get("/api/prep/current")

    assert response.status_code == 200
    body = response.get_json()
    assert body["available"] is False
    assert body["teams"] == []


def test_index_wires_the_pre_match_panel():
    html = web_server.app.test_client().get("/").get_data(as_text=True)

    assert 'id="prep-panel"' in html
    assert 'id="prep-teams"' in html
    assert 'id="prep-compare"' in html
    assert 'id="prep-insights"' in html
    assert "/static/prep.js" in html
    # The renderer must load before the app script that calls it.
    assert html.index("/static/prep.js") < html.index("/static/app.js")


def test_pwa_config_accepts_and_validates_auto_analyze(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")

    class FakeService:
        def __init__(self):
            self.started = 0
            self.calls = []

        def start(self):
            self.started += 1

        def configure(self, *, max_demos, auto_analyze=None):
            self.calls.append((max_demos, auto_analyze))
            result = {"max_demos": max_demos, "busy": False}
            if auto_analyze is not None:
                result["auto_analyze"] = auto_analyze
            return result

    service = FakeService()
    monkeypatch.setattr(web_server, "_pwa_service", service)
    client = web_server.app.test_client()

    bad = client.post(
        "/api/pwa/config", json={"max_demos": 4, "auto_analyze": "yes"}
    )
    assert bad.status_code == 400

    good = client.post(
        "/api/pwa/config", json={"max_demos": 5, "auto_analyze": True}
    )
    assert good.status_code == 200
    assert good.get_json() == {
        "max_demos": 5, "auto_analyze": True, "busy": False
    }
    assert service.calls == [(5, True)]

    prep = client.get("/api/prep/current")
    assert prep.headers["Cache-Control"] == "no-store"

    html = client.get("/").get_data(as_text=True)
    assert 'id="auto-analyze"' in html


def test_fivee_config_auto_analyze_and_prep_current_platform(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")

    fivee_panel = {
        "available": True,
        "source": "fivee",
        "match_id": "g161-live",
        "map": "de_mirage",
        "own_side": 1,
        "teams": [
            {"side": 1, "label": "ours", "players": []},
            {"side": 2, "label": "theirs", "players": []},
        ],
        "unassigned": [],
        "stats_coverage": {"with_stats": 10, "total": 10},
    }

    class FakeFiveEService:
        def __init__(self):
            self.started = 0
            self.calls = []

        def start(self):
            self.started += 1

        def configure(self, *, max_demos, mode, auto_analyze=None):
            self.calls.append((max_demos, mode, auto_analyze))
            result = {"max_demos": max_demos, "mode": mode, "busy": False}
            if auto_analyze is not None:
                result["auto_analyze"] = auto_analyze
            return result

        def snapshot(self):
            return {
                "platform": "fivee",
                "phase": "awaiting_confirmation",
                "cdp_listening": True,
                "auto_analyze": True,
                "prep": dict(fivee_panel),
                "targets": [],
                "team_options": [],
            }

    class EmptyPwaService:
        def snapshot(self):
            return {"prep": None, "log": {"file_mtime": None}}

    fivee_service = FakeFiveEService()
    monkeypatch.setattr(web_server, "_fivee_service", fivee_service)
    monkeypatch.setattr(web_server, "_pwa_service", EmptyPwaService())
    client = web_server.app.test_client()

    bad = client.post(
        "/api/5e/config", json={"max_demos": 4, "mode": "fast", "auto_analyze": "yes"}
    )
    assert bad.status_code == 400

    good = client.post(
        "/api/5e/config", json={"max_demos": 5, "mode": "fast", "auto_analyze": True}
    )
    assert good.status_code == 200
    assert good.get_json() == {
        "max_demos": 5, "mode": "fast", "auto_analyze": True, "busy": False
    }
    assert fivee_service.calls == [(5, "fast", True)]

    explicit_fivee = client.get("/api/prep/current?platform=5e")
    assert explicit_fivee.status_code == 200
    body = explicit_fivee.get_json()
    assert body["source"] == "fivee"
    assert body["map"] == "de_mirage"
    assert body["fresh"] is True

    # Default /api/prep/current falls back to active 5E panel when PWA has no match.
    fallback = client.get("/api/prep/current")
    assert fallback.status_code == 200
    assert fallback.get_json()["source"] == "fivee"

    # /api/5e/status also surfaces prep.fresh directly.
    status_body = client.get("/api/5e/status").get_json()
    assert status_body["prep"]["source"] == "fivee"
    assert status_body["prep"]["fresh"] is True


def test_fivee_auto_analyze_respects_pwa_analysis_mutex(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])

    class FakeFiveEService:
        def analysis_payload(self, *, map_override=""):
            return {
                "usernames": [f"Opp{i}" for i in range(5)],
                "player_hints": [{"username": f"Opp{i}", "domain": f"opp-{i}", "steamid": f"7656119800000{i:04d}"} for i in range(5)],
                "map": map_override or "de_mirage",
                "max_demos": 4,
                "mode": "fast",
            }

        def mark_analysis_started(self, _analysis_id=None):
            raise AssertionError("mutex should reject while PWA analysis holds slot")

    with web_server.state_lock:
        web_server._pwa_analysis_token = 42

    assert web_server._trigger_fivee_auto_analysis(FakeFiveEService()) is False


def test_pwa_auth_routes_and_verify_only_config_are_local_only(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", False)
    client = web_server.app.test_client()
    assert client.get("/api/pwa/auth/status").status_code == 404
    assert client.post("/api/pwa/auth/qr/start").status_code == 404
    assert client.post("/api/pwa/auth/cancel").status_code == 404
    assert client.post("/api/pwa/auth/clear").status_code == 404

    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)

    class FakePwaService:
        def __init__(self):
            self.configured = []

        def start(self):
            pass

        def configure(self, **kwargs):
            self.configured.append(kwargs)
            return {**kwargs, "busy": False}

        def auth_status(self):
            return {"phase": "idle", "authenticated": False}

        def start_qr_login(self):
            return {
                "phase": "waiting_scan",
                "authenticated": False,
                "qr_image_data_url": "data:image/svg+xml;base64,PHN2Zz4=",
            }

        def cancel_qr_login(self):
            return {"phase": "idle", "authenticated": False}

        def clear_auth(self):
            return {"phase": "idle", "authenticated": False}

    fake = FakePwaService()
    monkeypatch.setattr(web_server, "_pwa_service", fake)

    cfg = client.post(
        "/api/pwa/config",
        json={"max_demos": 4, "auto_analyze": True, "verify_only": True},
    )
    assert cfg.status_code == 200
    assert cfg.get_json() == {
        "max_demos": 4,
        "auto_analyze": True,
        "verify_only": True,
        "busy": False,
    }
    assert fake.configured[-1] == {
        "max_demos": 4,
        "auto_analyze": True,
        "verify_only": True,
    }
    assert client.post(
        "/api/pwa/config", json={"max_demos": 4, "verify_only": "yes"}
    ).status_code == 400

    assert client.get("/api/pwa/auth/status").get_json()["phase"] == "idle"
    qr = client.post("/api/pwa/auth/qr/start").get_json()
    assert qr["phase"] == "waiting_scan"
    assert qr["qr_image_data_url"].startswith("data:image/svg+xml;base64,")
    assert client.post("/api/pwa/auth/cancel").status_code == 200
    assert client.post("/api/pwa/auth/clear").status_code == 200


def test_pwa_pregame_map_route_forwards_to_service(monkeypatch):
    calls = []

    class FakeService:
        def choose_pregame_map(self, map_name, *, start=True):
            calls.append((map_name, start))
            if map_name == "not_a_map":
                return {"error": "不支持的地图"}, 400
            return {"accepted": True, "map": map_name, "start": start}, 200

    monkeypatch.setattr(web_server, "_pwa_service", FakeService())
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    client = web_server.app.test_client()

    response = client.post(
        "/api/pwa/pregame-map",
        json={"map": "de_dust2", "start": True},
    )
    assert response.status_code == 200
    assert response.get_json() == {
        "accepted": True, "map": "de_dust2", "start": True
    }
    assert response.headers["Cache-Control"] == "no-store"
    assert calls == [("de_dust2", True)]

    rejected = client.post(
        "/api/pwa/pregame-map", json={"map": "not_a_map"}
    )
    assert rejected.status_code == 400

    assert client.post(
        "/api/pwa/pregame-map", json={"map": 123}
    ).status_code == 400
    assert client.post(
        "/api/pwa/pregame-map", json={"map": "de_dust2", "start": "yes"}
    ).status_code == 400


def test_version_and_update_check_routes(monkeypatch):
    c = web_server.app.test_client()
    ver = c.get("/api/version")
    assert ver.status_code == 200
    assert ver.headers["Cache-Control"] == "no-store"
    assert ver.get_json()["version"] == web_server.config.APP_VERSION

    monkeypatch.setattr(web_server.config, "LOCAL_MODE", False)
    assert c.get("/api/update-check").status_code == 404

    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")

    class FakeResp:
        status_code = 200
        def json(self):
            return {
                "tag_name": "v9.9.9",
                "html_url": "https://github.com/EytleBB/CS-Scout/releases/tag/v9.9.9",
            }

    monkeypatch.setattr(web_server.requests, "get", lambda *a, **kw: FakeResp())
    up = c.get("/api/update-check?force=1")
    assert up.status_code == 200
    data = up.get_json()
    assert data["checked"] is True
    assert data["has_update"] is True
    assert data["latest"] == "9.9.9"

    def fail_get(*a, **kw):
        raise OSError("offline")

    monkeypatch.setattr(web_server.requests, "get", fail_get)
    down = c.get("/api/update-check?force=1")
    assert down.status_code == 200
    assert down.get_json()["checked"] is False
    assert down.get_json()["has_update"] is False
    assert down.get_json()["error"]


def test_local_cache_inspection_and_clear(monkeypatch, tmp_path, isolated_web_state):
    demo_dir = tmp_path / "demos_5e"
    pwa_dir = tmp_path / "demos_pwa"
    (demo_dir / "alpha").mkdir(parents=True)
    (pwa_dir / "shared").mkdir(parents=True)
    (demo_dir / "alpha" / "match1.dem").write_bytes(b"a" * 1024)
    (demo_dir / ".demo_index.json").write_text("{}", encoding="utf-8")
    (pwa_dir / "shared" / "match2.dem").write_bytes(b"b" * 2048)
    (demo_dir / "keep.txt").write_text("do-not-delete", encoding="utf-8")

    monkeypatch.setattr(web_server.config, "LOCAL_MODE", False)
    client = web_server.app.test_client()
    assert client.get("/api/local/cache").status_code == 404

    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    monkeypatch.setattr(web_server.config, "DEMO_DIR", str(demo_dir))
    monkeypatch.setattr(web_server.config, "LOCAL_DEMO_DIR", str(tmp_path / "local_sessions"))
    monkeypatch.setenv("CS_SCOUT_PWA_DEMO_DIR", str(pwa_dir))

    info = client.get("/api/local/cache").get_json()
    assert info["demo_bytes"] == 3072
    assert info["file_count"] == 2
    assert info["busy"] is False

    assert client.post("/api/local/cache/clear").status_code == 403

    with web_server.state_lock:
        web_server.state["status"] = "running"
    assert client.post(
        "/api/local/cache/clear", headers={"X-CS-Scout-Request": "1"}
    ).status_code == 409

    with web_server.state_lock:
        web_server.state["status"] = "idle"
    cleared = client.post(
        "/api/local/cache/clear", headers={"X-CS-Scout-Request": "1"}
    )
    assert cleared.status_code == 200
    body = cleared.get_json()
    assert body["cleared_files"] == 3
    assert body["freed_bytes"] == 3072
    assert body["remaining_bytes"] == 0
    assert (demo_dir / "keep.txt").is_file()


def test_local_shutdown_requires_local_marker_and_idle(monkeypatch, isolated_web_state):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    stopped = []

    class FakeServer:
        def shutdown(self):
            stopped.append(True)

    monkeypatch.setattr(web_server, "_active_server", FakeServer())
    client = web_server.app.test_client()
    assert client.post("/api/local/shutdown").status_code == 403

    with web_server.state_lock:
        web_server.state["status"] = "running"
    assert client.post(
        "/api/local/shutdown", headers={"X-CS-Scout-Request": "1"}
    ).status_code == 409

    with web_server.state_lock:
        web_server.state["status"] = "idle"
    resp = client.post("/api/local/shutdown", headers={"X-CS-Scout-Request": "1"})
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "shutting_down"
    deadline = time.monotonic() + 2.0
    while not stopped and time.monotonic() < deadline:
        time.sleep(0.05)
    assert stopped == [True]


def test_fivee_analyze_forwards_priority_players(monkeypatch, isolated_web_state):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])

    class FakeService:
        def analysis_payload(self, *, map_override=""):
            targets = [{
                "username": f"Opp{i}",
                "domain": f"opp-{i}",
                "steamid": f"7656119800000000{i}",
            } for i in range(5)]
            return {
                "usernames": [t["username"] for t in targets],
                "player_hints": targets,
                "map": map_override or "de_mirage",
                "max_demos": 4,
                "mode": "fast",
            }
        def apply_selected_map(self, _m): pass
        def mark_analysis_started(self, _id): pass
        def mark_analysis_start_failed(self): pass

    captured = []
    class FakeThread:
        def __init__(self, target, args=(), daemon=None):
            captured.append((target, args))
        def start(self): pass

    monkeypatch.setattr(web_server, "_fivee_service", FakeService())
    monkeypatch.setattr(web_server, "threading", SimpleNamespace(Thread=FakeThread))
    client = web_server.app.test_client()
    res = client.post("/api/5e/analyze", json={
        "map": "de_mirage",
        "priority_players": ["76561198000000003"],
    })
    assert res.status_code == 200
    assert len(captured) == 1
    target_fn, _args = captured[0]
    assert isinstance(target_fn, functools.partial)
    assert target_fn.keywords["player_priorities"] == [0.0, 0.0, 0.0, 100.0, 0.0]


def test_pwa_analyze_forwards_priority_players(monkeypatch, isolated_web_state):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    calls = []

    class FakeService:
        def request_analysis(self, *, priority_players=None):
            calls.append(priority_players)
            return {"accepted": True, "phase": "queued"}

        def snapshot(self):
            return {"phase": "ready"}

    monkeypatch.setattr(web_server, "_pwa_service", FakeService())
    client = web_server.app.test_client()

    r1 = client.post("/api/pwa/analyze", json={"priority_players": ["76561198000000001"]})
    assert r1.status_code == 200
    assert calls == [["76561198000000001"]]

    # Wait briefly for ownership monitor thread to release token before empty-body test
    deadline = time.monotonic() + 2.0
    while web_server._pwa_analysis_token is not None and time.monotonic() < deadline:
        time.sleep(0.05)

    r2 = client.post("/api/pwa/analyze")
    assert r2.status_code == 200
    assert calls == [["76561198000000001"], None]


def test_status_exposes_default_and_restored_time_window(
    monkeypatch, tmp_path, isolated_web_state
):
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    monkeypatch.setattr(web_server.config, "OUTPUT_DIR", str(output_dir))
    client = web_server.app.test_client()

    idle_body = client.get("/api/status").get_json()
    assert idle_body["window_start_s"] == 0.0
    assert idle_body["window_end_s"] == 20.0

    (output_dir / "analysis_summary.json").write_text(
        json.dumps({
            "results": [{"username": "Alpha", "domain": "alpha-1"}],
            "failed": [],
            "map": "de_mirage",
            "max_demos": 3,
            "mode": "fast",
            "window_start_s": 15.0,
            "window_end_s": 45.0,
        }),
        encoding="utf-8",
    )
    restored = client.get("/api/status").get_json()
    assert restored["status"] == "done"
    assert restored["window_start_s"] == 15.0
    assert restored["window_end_s"] == 45.0


def test_analyze_validates_and_forwards_custom_time_window(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])
    launched = []

    class CapturedThread:
        def __init__(self, target, args=(), daemon=None):
            self.target = target
            self.args = args

        def start(self):
            launched.append((self.target, self.args))

    monkeypatch.setattr(web_server, "threading", SimpleNamespace(Thread=CapturedThread))
    client = web_server.app.test_client()
    base = {
        "usernames": ["Alpha"],
        "map": "de_mirage",
        "max_demos": 2,
        "key": web_server.config.SECRET_KEY,
    }

    for bad in (
        {"window_start_s": -1, "window_end_s": 20},
        {"window_start_s": 0, "window_end_s": 116},
        {"window_start_s": 30, "window_end_s": 20},
        {"window_start_s": 10, "window_end_s": 10.5},
        {"window_start_s": True, "window_end_s": 20},
        {"window_start_s": "abc", "window_end_s": 20},
    ):
        resp = client.post("/api/analyze", json={**base, **bad})
        assert resp.status_code == 400
        assert resp.get_json().get("error")

    ok = client.post(
        "/api/analyze",
        json={**base, "mode": "fast", "window_start_s": 15, "window_end_s": 45},
    )
    assert ok.status_code == 200
    assert len(launched) == 1
    target_fn, _args = launched[0]
    assert isinstance(target_fn, functools.partial)
    assert target_fn.keywords["window_start_s"] == 15.0
    assert target_fn.keywords["window_end_s"] == 45.0

    status_body = client.get("/api/status").get_json()
    assert status_body["window_start_s"] == 15.0
    assert status_body["window_end_s"] == 45.0

    # Verify _run_analysis forwards window_start_s / window_end_s to real-signature pipeline.
    forwarded = []

    def fake_run_fast(
        usernames,
        map_name,
        max_demos=10,
        progress_cb=None,
        result_cb=None,
        window_start_s=0.0,
        window_end_s=None,
        **_extra,
    ):
        forwarded.append((window_start_s, window_end_s))
        return [], []

    monkeypatch.setattr(web_server.pipeline, "run_fast", fake_run_fast)
    web_server._run_analysis(
        ["Alpha"],
        "de_mirage",
        max_demos=2,
        mode="fast",
        window_start_s=15.0,
        window_end_s=45.0,
    )
    assert forwarded == [(15.0, 45.0)]


def test_fivee_and_pwa_config_and_analyze_validate_and_forward_time_window(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])

    fivee_calls = []

    class FakeFiveEService:
        def start(self):
            pass

        def configure(self, **kwargs):
            fivee_calls.append(kwargs)
            return {**kwargs, "busy": False}

        def analysis_payload(self, *, map_override=""):
            targets = [{
                "username": f"Opp{i}",
                "domain": f"opp-{i}",
                "steamid": f"7656119800000000{i}",
            } for i in range(5)]
            return {
                "usernames": [t["username"] for t in targets],
                "player_hints": targets,
                "map": map_override or "de_mirage",
                "max_demos": 4,
                "mode": "fast",
                "window_start_s": 5.0,
                "window_end_s": 35.0,
            }

        def apply_selected_map(self, _m):
            pass

        def mark_analysis_started(self, _id):
            pass

        def mark_analysis_start_failed(self):
            pass

    pwa_config_calls = []
    pwa_analyze_calls = []

    class FakePwaService:
        def start(self):
            pass

        def snapshot(self):
            return {"phase": "ready", "signer": {"ready": True}}

        def configure(self, **kwargs):
            pwa_config_calls.append(kwargs)
            return {**kwargs, "busy": False}

        def request_analysis(self, **kwargs):
            pwa_analyze_calls.append(kwargs)
            return {"accepted": True, "phase": "queued"}

    launched = []

    class FakeThread:
        def __init__(self, target, args=(), daemon=None):
            launched.append((target, args))

        def start(self):
            pass

    monkeypatch.setattr(web_server, "_fivee_service", FakeFiveEService())
    monkeypatch.setattr(web_server, "_pwa_service", FakePwaService())
    monkeypatch.setattr(web_server, "threading", SimpleNamespace(Thread=FakeThread))
    client = web_server.app.test_client()

    # /api/5e/config invalid -> 400; valid -> forwarded
    assert client.post(
        "/api/5e/config",
        json={"max_demos": 4, "mode": "fast", "window_start_s": 50, "window_end_s": 20},
    ).status_code == 400
    fivee_cfg = client.post(
        "/api/5e/config",
        json={"max_demos": 4, "mode": "fast", "window_start_s": 5, "window_end_s": 35},
    )
    assert fivee_cfg.status_code == 200
    assert fivee_calls[-1]["window_start_s"] == 5.0
    assert fivee_calls[-1]["window_end_s"] == 35.0

    # /api/5e/analyze invalid -> 400; valid -> forwarded
    assert client.post(
        "/api/5e/analyze",
        json={"map": "de_mirage", "window_start_s": 0, "window_end_s": 200},
    ).status_code == 400
    fivee_run = client.post(
        "/api/5e/analyze",
        json={"map": "de_mirage", "window_start_s": 10, "window_end_s": 40},
    )
    assert fivee_run.status_code == 200
    target_fn, _args = launched[-1]
    assert isinstance(target_fn, functools.partial)
    assert target_fn.keywords["window_start_s"] == 10.0
    assert target_fn.keywords["window_end_s"] == 40.0
    with web_server.state_lock:
        assert web_server.state["window_start_s"] == 10.0
        assert web_server.state["window_end_s"] == 40.0
        web_server.state["status"] = "idle"

    # /api/pwa/config invalid -> 400; valid -> forwarded
    assert client.post(
        "/api/pwa/config",
        json={"max_demos": 4, "window_start_s": -5, "window_end_s": 20},
    ).status_code == 400
    pwa_cfg = client.post(
        "/api/pwa/config",
        json={"max_demos": 4, "window_start_s": 12, "window_end_s": 60},
    )
    assert pwa_cfg.status_code == 200
    assert pwa_config_calls[-1]["window_start_s"] == 12.0
    assert pwa_config_calls[-1]["window_end_s"] == 60.0

    # /api/pwa/analyze invalid -> 400; valid -> forwarded
    assert client.post(
        "/api/pwa/analyze",
        json={"window_start_s": 25, "window_end_s": 25},
    ).status_code == 400
    pwa_run = client.post(
        "/api/pwa/analyze",
        json={"window_start_s": 12, "window_end_s": 60},
    )
    assert pwa_run.status_code == 200
    assert pwa_analyze_calls[-1] == {"window_start_s": 12.0, "window_end_s": 60.0}
    with web_server.state_lock:
        assert web_server.state["window_start_s"] == 12.0
        assert web_server.state["window_end_s"] == 60.0
        web_server._pwa_analysis_token = None

    # /api/pwa/manual/analyze invalid -> 400; valid -> forwarded
    assert client.post(
        "/api/pwa/manual/analyze",
        json={
            "usernames": ["Alpha"],
            "map": "de_mirage",
            "max_demos": 2,
            "window_start_s": 0,
            "window_end_s": 0.5,
        },
    ).status_code == 400
    pwa_manual = client.post(
        "/api/pwa/manual/analyze",
        json={
            "usernames": ["Alpha"],
            "map": "de_mirage",
            "max_demos": 2,
            "window_start_s": 15,
            "window_end_s": 50,
        },
    )
    assert pwa_manual.status_code == 200
    manual_target, manual_args = launched[-1]
    assert manual_target is web_server._run_pwa_manual_analysis
    assert manual_args[-2:] == (15.0, 50.0)


def test_fivee_config_validates_and_forwards_retry_launch(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    calls = []

    class FakeFiveEService:
        def configure(self, **kwargs):
            calls.append(kwargs)
            return {
                "max_demos": kwargs["max_demos"],
                "mode": kwargs["mode"],
                "busy": False,
            }

        def start(self):
            pass

    monkeypatch.setattr(web_server, "_fivee_service", FakeFiveEService())
    client = web_server.app.test_client()

    bad = client.post(
        "/api/5e/config",
        json={"max_demos": 6, "mode": "fast", "retry_launch": "yes"},
    )
    assert bad.status_code == 400

    ok_no_retry = client.post(
        "/api/5e/config",
        json={"max_demos": 6, "mode": "fast", "retry_launch": False},
    )
    assert ok_no_retry.status_code == 200
    assert calls[-1]["retry_launch"] is False

    ok_retry = client.post(
        "/api/5e/config",
        json={"max_demos": 6, "mode": "fast", "retry_launch": True},
    )
    assert ok_retry.status_code == 200
    assert calls[-1]["retry_launch"] is True


def test_fivee_config_defaults_retry_launch_to_false_when_omitted(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    calls = []

    class FakeFiveEService:
        def configure(self, *, max_demos, mode, retry_launch=False, **_extra):
            calls.append({"max_demos": max_demos, "mode": mode, "retry_launch": retry_launch})
            return {"max_demos": max_demos, "mode": mode, "busy": False}

        def start(self):
            pass

    monkeypatch.setattr(web_server, "_fivee_service", FakeFiveEService())
    client = web_server.app.test_client()

    resp = client.post("/api/5e/config", json={"max_demos": 6, "mode": "fast"})
    assert resp.status_code == 200
    assert calls == [{"max_demos": 6, "mode": "fast", "retry_launch": False}]


def test_fivee_client_launch_endpoint_validation_and_dispatch(
    monkeypatch, isolated_web_state
):
    client = web_server.app.test_client()

    monkeypatch.setattr(web_server.config, "LOCAL_MODE", False)
    assert client.post(
        "/api/5e/client/launch",
        json={"action": "launch"},
        headers={"X-CS-Scout-Request": "1"},
    ).status_code == 404

    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")

    missing_marker = client.post("/api/5e/client/launch", json={"action": "launch"})
    assert missing_marker.status_code == 403
    assert missing_marker.headers["Cache-Control"] == "no-store"

    bad_action = client.post(
        "/api/5e/client/launch",
        json={"action": "kill"},
        headers={"X-CS-Scout-Request": "1"},
    )
    assert bad_action.status_code == 400

    bad_json = client.post(
        "/api/5e/client/launch",
        json=["launch"],
        headers={"X-CS-Scout-Request": "1"},
    )
    assert bad_json.status_code == 400

    with web_server.state_lock:
        web_server.state["status"] = "running"
    busy = client.post(
        "/api/5e/client/launch",
        json={"action": "launch"},
        headers={"X-CS-Scout-Request": "1"},
    )
    assert busy.status_code == 409

    with web_server.state_lock:
        web_server.state["status"] = "idle"

    calls = []

    class FakeFiveEService:
        def __init__(self, accepted=True):
            self.accepted = accepted
            self.started = 0

        def request_client_launch(self, *, restart=False):
            calls.append(restart)
            if self.accepted:
                return {
                    "accepted": True,
                    "action": "restart" if restart else "launch",
                    "code": "restarting" if restart else "launching",
                }
            return {"accepted": False, "code": "executable_not_found"}

        def start(self):
            self.started += 1

    svc = FakeFiveEService(accepted=True)
    monkeypatch.setattr(web_server, "_fivee_service", svc)

    default_launch = client.post(
        "/api/5e/client/launch",
        headers={"X-CS-Scout-Request": "1"},
    )
    assert default_launch.status_code == 200
    assert default_launch.headers["Cache-Control"] == "no-store"
    assert default_launch.get_json()["action"] == "launch"

    restart = client.post(
        "/api/5e/client/launch",
        json={"action": "restart"},
        headers={"X-CS-Scout-Request": "1"},
    )
    assert restart.status_code == 200
    assert restart.get_json()["action"] == "restart"
    assert calls == [False, True]
    assert svc.started == 2

    svc.accepted = False
    rejected = client.post(
        "/api/5e/client/launch",
        json={"action": "launch"},
        headers={"X-CS-Scout-Request": "1"},
    )
    assert rejected.status_code == 409
    assert rejected.get_json()["code"] == "executable_not_found"


def test_fivee_analyze_validates_and_forwards_target_usernames(
    monkeypatch, isolated_web_state
):
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_mirage"])

    payload_calls = []
    launched = []

    class FakeService:
        def analysis_payload(self, *, map_override="", target_usernames=None):
            payload_calls.append((map_override, target_usernames))
            names = list(target_usernames) if target_usernames else [f"Opp{i}" for i in range(5)]
            hints = [
                {"username": name, "domain": f"dom-{name.lower()}", "steamid": f"7656119800000000{i}"}
                for i, name in enumerate(names)
            ]
            return {
                "usernames": names,
                "player_hints": hints,
                "map": map_override or "de_mirage",
                "max_demos": 4,
                "mode": "fast",
            }

        def apply_selected_map(self, _m):
            pass

        def mark_analysis_started(self, _id):
            pass

        def mark_analysis_start_failed(self):
            pass

    class FakeThread:
        def __init__(self, target, args=(), daemon=None):
            launched.append((target, args))

        def start(self):
            pass

    monkeypatch.setattr(web_server, "_fivee_service", FakeService())
    monkeypatch.setattr(web_server, "threading", SimpleNamespace(Thread=FakeThread))
    client = web_server.app.test_client()

    for bad_usernames in ("Opp1", [], ["Opp1"] * 6, [""], [123]):
        bad = client.post(
            "/api/5e/analyze",
            json={"map": "de_mirage", "usernames": bad_usernames},
        )
        assert bad.status_code == 400

    ok = client.post(
        "/api/5e/analyze",
        json={"map": "de_mirage", "usernames": ["Opp1", " Opp3 ", "Opp1"]},
    )
    assert ok.status_code == 200
    assert ok.get_json() == {"status": "started", "count": 2, "mode": "fast"}
    assert payload_calls == [("de_mirage", ["Opp1", "Opp3"])]
    assert launched[0][1][0] == ["Opp1", "Opp3"]


def test_manual_pwa_analysis_publishes_per_player_progress_and_results(
    monkeypatch, isolated_web_state
):
    from perfectworld_experiment.pwa_client import PerfectWorldPlayer

    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")

    monkeypatch.setattr(
        "perfectworld_experiment.current_match.read_local_state",
        lambda: SimpleNamespace(
            current_match=None,
            session=SimpleNamespace(
                account_steamid="76561198000000000",
                access_token="token-123",
            ),
        ),
    )

    def fake_resolve(usernames, _local_state):
        return (
            [
                PerfectWorldPlayer("1001", "76561198000000001", "Alpha"),
                PerfectWorldPlayer("1003", "76561198000000003", "Charlie"),
            ],
            [{"username": "Missing", "reason": "未找到完美平台玩家"}],
        )

    monkeypatch.setattr(web_server, "_resolve_pwa_manual_players", fake_resolve)

    seen_progress_snapshots = []

    def fake_run_roster(
        players,
        account_steamid,
        access_token,
        map_name,
        max_demos,
        *,
        progress_cb=None,
        result_cb=None,
        **_kwargs,
    ):
        assert len(players) == 2
        assert progress_cb is not None
        assert result_cb is not None
        progress_cb(0, 2, "Alpha", 3, "下载 Demo 1/2…")
        progress_cb(1, 2, "Charlie", 4, "解析 Demo 1/2…")
        with web_server.state_lock:
            seen_progress_snapshots.append(copy.deepcopy(web_server.state["progress"]))
        r1 = {"username": "Alpha", "domain": "pwa_76561198000000001"}
        r2 = {"username": "Charlie", "domain": "pwa_76561198000000003"}
        progress_cb(0, 2, "Alpha", 6, "完成")
        result_cb(r1)
        progress_cb(1, 2, "Charlie", 6, "完成")
        result_cb(r2)
        return {"results": [r1, r2], "failed": []}

    monkeypatch.setattr(
        "perfectworld_experiment.pipeline.run_roster",
        fake_run_roster,
    )

    cancel_event = threading.Event()
    with web_server.state_lock:
        web_server.state.update({
            "status": "running",
            "platform": "perfectworld",
            "progress": [],
            "results": [],
            "failed": [],
            "analysis_id": 88,
        })
        web_server._analysis_cancel_event = cancel_event
        web_server._analysis_cancel_id = 88

    ok = web_server._run_pwa_manual_analysis(
        ["Alpha", "Missing", "Charlie"],
        "de_mirage",
        4,
        cancel_event,
        88,
    )
    assert ok is True
    assert len(seen_progress_snapshots) == 1
    mid = {item["index"]: item for item in seen_progress_snapshots[0]}
    assert mid[0]["id"] == "Alpha" and mid[0]["step"] == 3 and mid[0]["total"] == 3
    assert mid[1]["id"] == "Missing" and mid[1]["step"] == 6
    assert mid[2]["id"] == "Charlie" and mid[2]["step"] == 4 and mid[2]["total"] == 3

    with web_server.state_lock:
        assert web_server.state["status"] == "done"
        assert len(web_server.state["results"]) == 2
        assert web_server.state["failed"] == [
            {"username": "Missing", "reason": "未找到完美平台玩家"}
        ]


def test_flask_static_folder_and_icons_dir_use_config_bundle_root():
    from pathlib import Path

    assert Path(web_server.app.static_folder).resolve() == (
        Path(web_server.config.BASE_DIR) / "static"
    ).resolve()
    assert Path(web_server.ICONS_DIR).resolve() == (
        web_server.config.BUNDLE_ROOT / "radar" / "icons"
    ).resolve()


