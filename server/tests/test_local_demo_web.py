import copy
import io
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import local_demo_pipeline
import web_server


LOCAL_HEADERS = {"X-CS-Scout-Request": "1"}


@pytest.fixture(autouse=True)
def local_demo_test_env(monkeypatch, tmp_path):
    local_dir = tmp_path / "local_sessions"
    output_dir = tmp_path / "output"
    demo_dir = tmp_path / "demos_5e"
    pwa_dir = tmp_path / "demos_pwa"

    monkeypatch.setattr(web_server.config, "SECRET_KEY", "test-secret")
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", True)
    monkeypatch.setattr(web_server.config, "HOST", "127.0.0.1")
    monkeypatch.setattr(web_server.config, "LOCAL_DEMO_DIR", str(local_dir))
    monkeypatch.setattr(web_server.config, "OUTPUT_DIR", str(output_dir))
    monkeypatch.setattr(web_server.config, "DEMO_DIR", str(demo_dir))
    monkeypatch.setenv("CS_SCOUT_PWA_DEMO_DIR", str(pwa_dir))
    monkeypatch.setattr(web_server.maps, "available_maps", lambda: ["de_dust2", "de_mirage"])

    with web_server.state_lock:
        previous_state = copy.deepcopy(web_server.state)
        previous_pwa_token = web_server._pwa_analysis_token
        previous_cancel_event = web_server._analysis_cancel_event
        previous_cancel_id = web_server._analysis_cancel_id
        previous_local_sid = web_server._active_local_session_id
        previous_local_aid = web_server._active_local_session_analysis_id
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
        web_server._pwa_analysis_token = None
        web_server._analysis_cancel_event = None
        web_server._analysis_cancel_id = None
        web_server._active_local_session_id = None
        web_server._active_local_session_analysis_id = None
    try:
        yield {
            "local_dir": local_dir,
            "output_dir": output_dir,
            "demo_dir": demo_dir,
            "pwa_dir": pwa_dir,
        }
    finally:
        with web_server.state_lock:
            web_server.state.clear()
            web_server.state.update(previous_state)
            web_server._pwa_analysis_token = previous_pwa_token
            web_server._analysis_cancel_event = previous_cancel_event
            web_server._analysis_cancel_id = previous_cancel_id
            web_server._active_local_session_id = previous_local_sid
            web_server._active_local_session_analysis_id = previous_local_aid


def _stub_inspect_success(map_name="de_dust2"):
    def _fake_inspect(demo_paths, *, display_names=None):
        files = []
        for idx, path in enumerate(demo_paths):
            p = Path(path)
            name = display_names[idx] if display_names else p.name
            files.append({
                "name": name,
                "saved_name": p.name,
                "size_bytes": p.stat().st_size,
                "rounds": 12,
            })
        players = [
            {
                "steamid": "76561198000000001",
                "username": "Alice",
                "rounds": 12 * len(files),
                "appearances": len(files),
            },
            {
                "steamid": "76561198000000002",
                "username": "Bob",
                "rounds": 8,
                "appearances": 1,
            },
        ]
        return {
            "map": map_name,
            "total_files": len(files),
            "files": files,
            "players": players,
            "maps": [
                {
                    "map": map_name,
                    "files": files,
                    "players": players,
                }
            ],
        }

    return _fake_inspect


def _upload_and_inspect(client, monkeypatch, payload_size=64):
    monkeypatch.setattr(local_demo_pipeline, "inspect_demos", _stub_inspect_success())
    resp = client.post(
        "/api/local-demos/inspect",
        data={
            "files": [
                (io.BytesIO(b"D" * payload_size), "match_one.dem"),
                (io.BytesIO(b"E" * (payload_size + 10)), "match_two.dem"),
            ]
        },
        content_type="multipart/form-data",
        headers=LOCAL_HEADERS,
    )
    return resp


def test_local_demo_inspect_success_and_manifest(monkeypatch, local_demo_test_env):
    client = web_server.app.test_client()
    resp = _upload_and_inspect(client, monkeypatch, payload_size=32 * 1024)

    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "no-store"
    body = resp.get_json()
    assert local_demo_pipeline.SESSION_ID_RE.fullmatch(body["session_id"])
    assert body["map"] == "de_dust2"
    assert body["total_files"] == 2
    assert body["files"] == [
        {"name": "match_one.dem", "size_bytes": 32 * 1024, "rounds": 12},
        {"name": "match_two.dem", "size_bytes": 32 * 1024 + 10, "rounds": 12},
    ]
    assert all("saved_name" not in item for item in body["files"])
    assert len(body["players"]) == 2
    assert body["players"][0]["username"] == "Alice"
    assert body["players"][0]["rounds"] == 24
    assert body["players"][1]["rounds"] == 8
    assert len(body["maps"]) == 1
    assert body["maps"][0]["map"] == "de_dust2"
    assert all("saved_name" not in item for item in body["maps"][0]["files"])

    manifest = local_demo_pipeline.load_manifest(body["session_id"])
    assert manifest["session_id"] == body["session_id"]
    assert isinstance(manifest["created_at"], float)
    assert manifest["map"] == "de_dust2"
    assert manifest["total_files"] == 2
    assert len(manifest["saved_files"]) == 2
    assert len(manifest["paths"]) == 2
    assert len(manifest["maps"]) == 1
    assert all(Path(p).is_file() for p in manifest["paths"])


def test_local_demo_inspect_validation_errors_and_cleanup(monkeypatch, local_demo_test_env):
    client = web_server.app.test_client()
    local_dir = local_demo_test_env["local_dir"]

    missing = client.post(
        "/api/local-demos/inspect",
        data={},
        content_type="multipart/form-data",
        headers=LOCAL_HEADERS,
    )
    assert missing.status_code == 400
    assert missing.headers["Cache-Control"] == "no-store"

    bad_ext = client.post(
        "/api/local-demos/inspect",
        data={"files": [(io.BytesIO(b"not-a-demo"), "notes.txt")]},
        content_type="multipart/form-data",
        headers=LOCAL_HEADERS,
    )
    assert bad_ext.status_code == 400
    assert not local_dir.exists() or list(local_dir.iterdir()) == []

    def unsupported_map(_paths, *, display_names=None):
        raise local_demo_pipeline.LocalDemoError(
            "暂不支持地图 de_custom_bad（m2.dem 未找到对应雷达图资源）"
        )

    monkeypatch.setattr(local_demo_pipeline, "inspect_demos", unsupported_map)
    rejected = client.post(
        "/api/local-demos/inspect",
        data={
            "files": [
                (io.BytesIO(b"A" * 64), "m1.dem"),
                (io.BytesIO(b"B" * 64), "m2.dem"),
            ]
        },
        content_type="multipart/form-data",
        headers=LOCAL_HEADERS,
    )
    assert rejected.status_code == 400
    assert "暂不支持地图" in rejected.get_json()["error"]
    assert list(local_dir.iterdir()) == []


def test_local_demo_routes_require_loopback_and_csrf_marker(monkeypatch):
    client = web_server.app.test_client()
    fake_sid = "a" * 32

    # Missing X-CS-Scout-Request header -> 403
    for method, url in (
        ("POST", "/api/local-demos/inspect"),
        ("POST", "/api/local-demos/analyze"),
        ("DELETE", f"/api/local-demos/session/{fake_sid}"),
    ):
        resp = client.open(url, method=method)
        assert resp.status_code == 403
        assert resp.headers["Cache-Control"] == "no-store"

    # Non-loopback REMOTE_ADDR -> 403
    remote_inspect = client.post(
        "/api/local-demos/inspect",
        headers=LOCAL_HEADERS,
        environ_base={"REMOTE_ADDR": "203.0.113.10"},
    )
    assert remote_inspect.status_code == 403

    remote_analyze = client.post(
        "/api/local-demos/analyze",
        json={"session_id": fake_sid, "steamids": ["76561198000000001"]},
        headers=LOCAL_HEADERS,
        environ_base={"REMOTE_ADDR": "203.0.113.10"},
    )
    assert remote_analyze.status_code == 403

    remote_delete = client.delete(
        f"/api/local-demos/session/{fake_sid}",
        headers=LOCAL_HEADERS,
        environ_base={"REMOTE_ADDR": "203.0.113.10"},
    )
    assert remote_delete.status_code == 403

    # Hosted mode (LOCAL_MODE=False) -> 403
    monkeypatch.setattr(web_server.config, "LOCAL_MODE", False)
    assert client.post("/api/local-demos/inspect", headers=LOCAL_HEADERS).status_code == 403
    assert client.post(
        "/api/local-demos/analyze", json={}, headers=LOCAL_HEADERS
    ).status_code == 403
    assert client.delete(
        f"/api/local-demos/session/{fake_sid}", headers=LOCAL_HEADERS
    ).status_code == 403


def test_per_route_max_content_length_and_413_json(monkeypatch, local_demo_test_env):
    client = web_server.app.test_client()

    # Default 16 KiB limit preserved on JSON routes and returns JSON 413 with no-store.
    oversized_json = "x" * (web_server.app.config["MAX_CONTENT_LENGTH"] + 100)
    resp_json = client.post(
        "/api/analyze",
        data=oversized_json,
        content_type="application/json",
    )
    assert resp_json.status_code == 413
    assert resp_json.is_json
    assert resp_json.get_json() == {"error": "上传文件体积超过限制"}
    assert resp_json.headers["Cache-Control"] == "no-store"

    resp_local_json = client.post(
        "/api/local-demos/analyze",
        data=oversized_json,
        content_type="application/json",
        headers=LOCAL_HEADERS,
    )
    assert resp_local_json.status_code == 413
    assert resp_local_json.get_json() == {"error": "上传文件体积超过限制"}

    # Multipart inspect allows payloads well above 16 KiB.
    ok_resp = _upload_and_inspect(client, monkeypatch, payload_size=40 * 1024)
    assert ok_resp.status_code == 200

    # Per-file limit exceeded while streaming returns 413 JSON and cleans up session.
    monkeypatch.setattr(web_server.config, "LOCAL_DEMO_MAX_FILE_BYTES", 1024)
    too_big = client.post(
        "/api/local-demos/inspect",
        data={"files": [(io.BytesIO(b"Z" * 2048), "huge.dem")]},
        content_type="multipart/form-data",
        headers=LOCAL_HEADERS,
    )
    assert too_big.status_code == 413
    assert too_big.headers["Cache-Control"] == "no-store"
    assert "超过大小限制" in too_big.get_json()["error"]


def test_local_demo_analyze_runs_with_custom_window_and_retains_session(
    monkeypatch, local_demo_test_env
):
    client = web_server.app.test_client()
    inspected = _upload_and_inspect(client, monkeypatch).get_json()
    session_id = inspected["session_id"]

    captured = []
    done_event = threading.Event()

    def fake_run_local_demos_multi(
        demo_paths,
        players,
        map_name,
        output_dir,
        *,
        progress_cb=None,
        result_cb=None,
        cancel_event=None,
        window_start_s=0.0,
        window_end_s=None,
    ):
        captured.append({
            "demo_paths": list(demo_paths),
            "players": list(players),
            "map_name": map_name,
            "output_dir": output_dir,
            "window_start_s": window_start_s,
            "window_end_s": window_end_s,
        })
        if progress_cb:
            progress_cb(0, len(demo_paths), "正在解析 Demo 1/2")
            progress_cb(len(demo_paths), len(demo_paths), "正在生成回放数据…")
        entry = {
            "username": "Alice",
            "domain": "local_76561198000000001",
            "steamid": "76561198000000001",
            "player_json": "/output/player_local_76561198000000001.json",
            "combat_stats": {"kd": 1.4, "awp_rate": 25.0},
            "demos_found": 2,
            "round_count": 10,
        }
        if result_cb:
            result_cb(entry)
        done_event.set()
        return {
            "platform": "localdemos",
            "map": map_name,
            "window_start_s": window_start_s,
            "window_end_s": window_end_s,
            "results": [entry],
            "failed": [],
        }

    monkeypatch.setattr(
        local_demo_pipeline, "run_local_demos_multi", fake_run_local_demos_multi
    )

    resp = client.post(
        "/api/local-demos/analyze",
        json={
            "session_id": session_id,
            "steamids": ["76561198000000001", "76561198000000001"],
            "window_start_s": 15,
            "window_end_s": 45,
        },
        headers=LOCAL_HEADERS,
    )
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "no-store"
    body = resp.get_json()
    assert body["ok"] is True
    assert body["map"] == "de_dust2"
    assert body["players_count"] == 1
    assert isinstance(body["analysis_id"], int)

    assert done_event.wait(timeout=3.0)
    deadline = time.monotonic() + 2.0
    status_body = {}
    while time.monotonic() < deadline:
        status_body = client.get("/api/status").get_json()
        if status_body.get("status") == "done":
            break
        time.sleep(0.02)

    assert status_body["status"] == "done"
    assert status_body["platform"] == "localdemos"
    assert status_body["map"] == "de_dust2"
    assert status_body["window_start_s"] == 15.0
    assert status_body["window_end_s"] == 45.0
    assert len(status_body["results"]) == 1
    assert status_body["results"][0]["domain"] == "local_76561198000000001"

    assert len(captured) == 1
    assert captured[0]["players"] == [{"steamid": "76561198000000001", "username": "Alice"}]
    assert captured[0]["window_start_s"] == 15.0
    assert captured[0]["window_end_s"] == 45.0

    # Session remains intact after analysis completes so user can re-analyze.
    reloaded = local_demo_pipeline.load_manifest(session_id)
    assert reloaded["session_id"] == session_id
    assert len(reloaded["paths"]) == 2


def test_local_demo_analyze_validation_and_conflict(monkeypatch, local_demo_test_env):
    client = web_server.app.test_client()
    inspected = _upload_and_inspect(client, monkeypatch).get_json()
    session_id = inspected["session_id"]

    # Invalid session_id format -> 400
    assert client.post(
        "/api/local-demos/analyze",
        json={"session_id": "../bad", "steamids": ["76561198000000001"]},
        headers=LOCAL_HEADERS,
    ).status_code == 400

    # Missing session -> 404
    assert client.post(
        "/api/local-demos/analyze",
        json={"session_id": "0" * 32, "steamids": ["76561198000000001"]},
        headers=LOCAL_HEADERS,
    ).status_code == 404

    # Expired session -> 404
    expired_sid, expired_dir = local_demo_pipeline.create_session()
    local_demo_pipeline.write_manifest(
        expired_dir,
        {
            "session_id": expired_sid,
            "created_at": time.time() - (web_server.config.LOCAL_DEMO_SESSION_TTL_SECONDS + 120),
            "map": "de_dust2",
            "files": [],
            "players": [{"steamid": "76561198000000001", "username": "Alice", "appearances": 1}],
        },
    )
    assert client.post(
        "/api/local-demos/analyze",
        json={"session_id": expired_sid, "steamids": ["76561198000000001"]},
        headers=LOCAL_HEADERS,
    ).status_code == 404

    # Invalid steamids -> 400
    for bad_steamids in ([], "76561198000000001", [""], ["99999999999999999"]):
        resp = client.post(
            "/api/local-demos/analyze",
            json={"session_id": session_id, "steamids": bad_steamids},
            headers=LOCAL_HEADERS,
        )
        assert resp.status_code == 400

    # Invalid time window -> 400
    for bad_window in (
        {"window_start_s": -1, "window_end_s": 20},
        {"window_start_s": 30, "window_end_s": 20},
        {"window_start_s": 0, "window_end_s": 120},
        {"window_start_s": 10, "window_end_s": 10.5},
        {"window_start_s": True, "window_end_s": 20},
    ):
        resp = client.post(
            "/api/local-demos/analyze",
            json={
                "session_id": session_id,
                "steamids": ["76561198000000001"],
                **bad_window,
            },
            headers=LOCAL_HEADERS,
        )
        assert resp.status_code == 400

    # Mutual exclusion against running 5E/local analysis -> 409
    with web_server.state_lock:
        web_server.state["status"] = "running"
    assert client.post(
        "/api/local-demos/analyze",
        json={"session_id": session_id, "steamids": ["76561198000000001"]},
        headers=LOCAL_HEADERS,
    ).status_code == 409

    # Mutual exclusion against active PW analysis token -> 409
    with web_server.state_lock:
        web_server.state["status"] = "idle"
        web_server._pwa_analysis_token = 77
    assert client.post(
        "/api/local-demos/analyze",
        json={"session_id": session_id, "steamids": ["76561198000000001"]},
        headers=LOCAL_HEADERS,
    ).status_code == 409


def test_local_demo_cancel_and_session_delete_lifecycle(monkeypatch, local_demo_test_env):
    client = web_server.app.test_client()
    inspected = _upload_and_inspect(client, monkeypatch).get_json()
    session_id = inspected["session_id"]

    started = threading.Event()
    finished = threading.Event()

    def cancellable_runner(*_args, cancel_event=None, **_kwargs):
        started.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                finished.set()
                raise web_server.pipeline.AnalysisCancelled("cancelled")
            time.sleep(0.02)
        finished.set()
        return {"results": [], "failed": []}

    monkeypatch.setattr(local_demo_pipeline, "run_local_demos_multi", cancellable_runner)

    start_resp = client.post(
        "/api/local-demos/analyze",
        json={"session_id": session_id, "steamids": ["76561198000000001"]},
        headers=LOCAL_HEADERS,
    )
    assert start_resp.status_code == 200
    assert started.wait(timeout=2.0)

    # Cannot delete session while it is actively being analyzed -> 409
    busy_delete = client.delete(
        f"/api/local-demos/session/{session_id}", headers=LOCAL_HEADERS
    )
    assert busy_delete.status_code == 409

    # Cancel via /api/cancel
    cancel_resp = client.post("/api/cancel", json={})
    assert cancel_resp.status_code == 202
    assert cancel_resp.get_json() == {"status": "cancelling", "platform": "localdemos"}
    assert finished.wait(timeout=2.0)

    deadline = time.monotonic() + 2.0
    status_body = {}
    while time.monotonic() < deadline:
        status_body = client.get("/api/status").get_json()
        if status_body.get("status") == "cancelled":
            break
        time.sleep(0.02)
    assert status_body["status"] == "cancelled"

    # Invalid session ID delete -> 400
    assert client.delete(
        "/api/local-demos/session/not-valid-id", headers=LOCAL_HEADERS
    ).status_code == 400

    # Once idle, DELETE removes the session cleanly
    deleted_first = client.delete(
        f"/api/local-demos/session/{session_id}", headers=LOCAL_HEADERS
    )
    assert deleted_first.status_code == 200
    assert deleted_first.headers["Cache-Control"] == "no-store"
    assert deleted_first.get_json() == {"ok": True, "deleted": True}

    deleted_second = client.delete(
        f"/api/local-demos/session/{session_id}", headers=LOCAL_HEADERS
    )
    assert deleted_second.status_code == 200
    assert deleted_second.get_json() == {"ok": True, "deleted": False}


def test_local_cache_includes_and_clears_local_demo_sessions(
    monkeypatch, local_demo_test_env
):
    client = web_server.app.test_client()
    inspected = _upload_and_inspect(client, monkeypatch, payload_size=1024).get_json()
    session_id = inspected["session_id"]
    local_dir = local_demo_test_env["local_dir"]

    cache_info = client.get("/api/local/cache").get_json()
    assert cache_info["demo_bytes"] == 2058
    assert cache_info["file_count"] == 2
    assert cache_info["busy"] is False

    # Busy state blocks cache clear with 409
    with web_server.state_lock:
        web_server.state["status"] = "running"
        web_server.state["platform"] = "localdemos"
    assert client.post(
        "/api/local/cache/clear", headers=LOCAL_HEADERS
    ).status_code == 409

    # Idle cache clear deletes uploaded .dem files, manifest.json, and empty session dir
    with web_server.state_lock:
        web_server.state["status"] = "idle"
    cleared = client.post("/api/local/cache/clear", headers=LOCAL_HEADERS)
    assert cleared.status_code == 200
    body = cleared.get_json()
    assert body["cleared_files"] == 2
    assert body["freed_bytes"] == 2058
    assert body["remaining_bytes"] == 0
    assert not (local_dir / session_id).exists()


def test_development_server_startup_cleans_expired_local_sessions(monkeypatch):
    cleaned = []
    monkeypatch.setattr(
        local_demo_pipeline,
        "cleanup_expired_sessions",
        lambda *, active_session_ids=None: cleaned.append(active_session_ids) or 0,
    )

    class StopImmediatelyServer:
        server_port = 5055

        def serve_forever(self):
            raise KeyboardInterrupt()

        def server_close(self):
            return None

    monkeypatch.setattr(
        web_server, "make_server", lambda *_args, **_kwargs: StopImmediatelyServer()
    )
    web_server._run_development_server()
    assert len(cleaned) == 1


def test_local_demo_unlimited_files_and_optional_positive_limits(
    monkeypatch, local_demo_test_env
):
    client = web_server.app.test_client()
    local_dir = local_demo_test_env["local_dir"]
    monkeypatch.setattr(local_demo_pipeline, "inspect_demos", _stub_inspect_success())

    # Defaults are 0 (unlimited): >10 files upload succeeds.
    assert web_server.config.LOCAL_DEMO_MAX_FILES == 0
    assert web_server.config.LOCAL_DEMO_MAX_TOTAL_BYTES == 0
    twelve_files = [
        (io.BytesIO(b"D" * 64), f"demo_{idx:02d}.dem") for idx in range(12)
    ]
    resp = client.post(
        "/api/local-demos/inspect",
        data={"files": twelve_files},
        content_type="multipart/form-data",
        headers=LOCAL_HEADERS,
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["total_files"] == 12
    assert len(body["files"]) == 12

    # Non-upload JSON routes still strictly enforce the 16 KiB limit when total limit == 0.
    oversized_json = "x" * (web_server.app.config["MAX_CONTENT_LENGTH"] + 32)
    assert client.post(
        "/api/analyze", data=oversized_json, content_type="application/json"
    ).status_code == 413
    assert client.post(
        "/api/local-demos/analyze",
        data=oversized_json,
        content_type="application/json",
        headers=LOCAL_HEADERS,
    ).status_code == 413

    # Explicit positive LOCAL_DEMO_MAX_FILES override enforces count cap.
    monkeypatch.setattr(web_server.config, "LOCAL_DEMO_MAX_FILES", 2)
    too_many = client.post(
        "/api/local-demos/inspect",
        data={
            "files": [
                (io.BytesIO(b"A" * 16), "a.dem"),
                (io.BytesIO(b"B" * 16), "b.dem"),
                (io.BytesIO(b"C" * 16), "c.dem"),
            ]
        },
        content_type="multipart/form-data",
        headers=LOCAL_HEADERS,
    )
    assert too_many.status_code == 400
    assert "最多同时分析 2 个 Demo 文件" in too_many.get_json()["error"]

    # Explicit positive LOCAL_DEMO_MAX_TOTAL_BYTES override enforces total byte cap and cleans up.
    monkeypatch.setattr(web_server.config, "LOCAL_DEMO_MAX_FILES", 0)
    monkeypatch.setattr(web_server.config, "LOCAL_DEMO_MAX_TOTAL_BYTES", 100)
    before_sessions = set(local_dir.iterdir()) if local_dir.exists() else set()
    too_heavy = client.post(
        "/api/local-demos/inspect",
        data={
            "files": [
                (io.BytesIO(b"A" * 60), "a.dem"),
                (io.BytesIO(b"B" * 60), "b.dem"),
            ]
        },
        content_type="multipart/form-data",
        headers=LOCAL_HEADERS,
    )
    assert too_heavy.status_code == 413
    assert too_heavy.get_json()["error"] == "上传文件体积超过限制"
    after_sessions = set(local_dir.iterdir()) if local_dir.exists() else set()
    assert after_sessions == before_sessions


def test_local_demo_multi_map_inspect_and_switch_analyze(
    monkeypatch, local_demo_test_env
):
    client = web_server.app.test_client()

    def multi_map_inspect(demo_paths, *, display_names=None):
        dust2_files = []
        mirage_files = []
        for idx, path in enumerate(demo_paths):
            p = Path(path)
            name = display_names[idx] if display_names else p.name
            item = {
                "name": name,
                "saved_name": p.name,
                "size_bytes": p.stat().st_size,
                "rounds": 15 if "dust2" in name else 22,
            }
            if "mirage" in name:
                mirage_files.append(item)
            else:
                dust2_files.append(item)
        dust2_players = [
            {
                "steamid": "76561198000000001",
                "username": "Alice",
                "rounds": 30,
                "appearances": 2,
            },
            {
                "steamid": "76561198000000002",
                "username": "Bob",
                "rounds": 15,
                "appearances": 1,
            },
        ]
        mirage_players = [
            {
                "steamid": "76561198000000003",
                "username": "Charlie",
                "rounds": 22,
                "appearances": 1,
            },
        ]
        return {
            "map": "de_dust2",
            "total_files": len(dust2_files) + len(mirage_files),
            "files": dust2_files,
            "players": dust2_players,
            "maps": [
                {"map": "de_dust2", "files": dust2_files, "players": dust2_players},
                {"map": "de_mirage", "files": mirage_files, "players": mirage_players},
            ],
        }

    monkeypatch.setattr(local_demo_pipeline, "inspect_demos", multi_map_inspect)
    resp = client.post(
        "/api/local-demos/inspect",
        data={
            "files": [
                (io.BytesIO(b"A" * 64), "m1_dust2.dem"),
                (io.BytesIO(b"B" * 64), "m2_dust2.dem"),
                (io.BytesIO(b"C" * 64), "m3_mirage.dem"),
            ]
        },
        content_type="multipart/form-data",
        headers=LOCAL_HEADERS,
    )
    assert resp.status_code == 200
    body = resp.get_json()
    session_id = body["session_id"]
    assert body["map"] == "de_dust2"
    assert body["total_files"] == 3
    assert [g["map"] for g in body["maps"]] == ["de_dust2", "de_mirage"]
    assert body["maps"][0]["players"][0]["rounds"] == 30
    assert body["maps"][1]["players"][0]["rounds"] == 22
    assert all(
        "saved_name" not in f
        for g in body["maps"]
        for f in g["files"]
    )

    # Reject unknown map not in session -> 400
    unknown_map = client.post(
        "/api/local-demos/analyze",
        json={
            "session_id": session_id,
            "map": "de_inferno",
            "steamids": ["76561198000000001"],
        },
        headers=LOCAL_HEADERS,
    )
    assert unknown_map.status_code == 400

    # Reject player belonging only to de_mirage when analyzing de_dust2 -> 400
    wrong_player = client.post(
        "/api/local-demos/analyze",
        json={
            "session_id": session_id,
            "map": "de_dust2",
            "steamids": ["76561198000000003"],
        },
        headers=LOCAL_HEADERS,
    )
    assert wrong_player.status_code == 400

    runs = []
    run_done = threading.Event()

    def fake_run_multi(
        demo_paths,
        players,
        map_name,
        output_dir,
        *,
        progress_cb=None,
        result_cb=None,
        cancel_event=None,
        window_start_s=0.0,
        window_end_s=None,
    ):
        runs.append({
            "demo_paths": [Path(p).name for p in demo_paths],
            "players": list(players),
            "map_name": map_name,
        })
        entry = {
            "username": players[0]["username"],
            "domain": f"local_{players[0]['steamid']}",
            "steamid": players[0]["steamid"],
            "player_json": f"/output/player_local_{players[0]['steamid']}.json",
            "combat_stats": {"kd": 1.1, "awp_rate": 10.0},
            "demos_found": len(demo_paths),
            "round_count": 10,
        }
        if result_cb:
            result_cb(entry)
        run_done.set()
        return {
            "platform": "localdemos",
            "map": map_name,
            "results": [entry],
            "failed": [],
        }

    monkeypatch.setattr(local_demo_pipeline, "run_local_demos_multi", fake_run_multi)

    # First analyze de_mirage from this session
    run_done.clear()
    r1 = client.post(
        "/api/local-demos/analyze",
        json={
            "session_id": session_id,
            "map": "de_mirage",
            "steamids": ["76561198000000003"],
        },
        headers=LOCAL_HEADERS,
    )
    assert r1.status_code == 200
    assert r1.get_json()["map"] == "de_mirage"
    assert run_done.wait(timeout=3.0)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if client.get("/api/status").get_json().get("status") == "done":
            break
        time.sleep(0.02)

    assert len(runs) == 1
    assert runs[0]["map_name"] == "de_mirage"
    assert len(runs[0]["demo_paths"]) == 1
    assert "mirage" in runs[0]["demo_paths"][0]

    # Re-analyze de_dust2 from the SAME session without re-uploading
    run_done.clear()
    r2 = client.post(
        "/api/local-demos/analyze",
        json={
            "session_id": session_id,
            "map": "de_dust2",
            "steamids": ["76561198000000001"],
        },
        headers=LOCAL_HEADERS,
    )
    assert r2.status_code == 200
    assert r2.get_json()["map"] == "de_dust2"
    assert run_done.wait(timeout=3.0)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if client.get("/api/status").get_json().get("status") == "done":
            break
        time.sleep(0.02)

    assert len(runs) == 2
    assert runs[1]["map_name"] == "de_dust2"
    assert len(runs[1]["demo_paths"]) == 2
    assert all("dust2" in name for name in runs[1]["demo_paths"])


def test_local_demo_pick_requires_local_and_rejects_busy(monkeypatch, local_demo_test_env):
    client = web_server.app.test_client()

    # Missing CSRF marker -> 403
    no_marker = client.post("/api/local-demos/pick")
    assert no_marker.status_code == 403
    assert no_marker.headers["Cache-Control"] == "no-store"

    # Non-loopback -> 403
    remote = client.post(
        "/api/local-demos/pick",
        headers=LOCAL_HEADERS,
        environ_base={"REMOTE_ADDR": "203.0.113.10"},
    )
    assert remote.status_code == 403

    # Busy analysis -> 409
    with web_server.state_lock:
        web_server.state["status"] = "running"
    busy = client.post("/api/local-demos/pick", headers=LOCAL_HEADERS)
    assert busy.status_code == 409


def test_local_demo_pick_cancel_and_reference_success(monkeypatch, local_demo_test_env, tmp_path):
    client = web_server.app.test_client()

    monkeypatch.setattr(
        local_demo_pipeline, "choose_local_demo_files", lambda: None, raising=False
    )
    cancelled = client.post("/api/local-demos/pick", headers=LOCAL_HEADERS)
    assert cancelled.status_code == 200
    assert cancelled.headers["Cache-Control"] == "no-store"
    assert cancelled.get_json() == {"cancelled": True}

    ext_dir = tmp_path / "external_demos"
    ext_dir.mkdir(parents=True)
    ext_demo = ext_dir / "external_match.dem"
    ext_demo.write_bytes(b"DEMO_BYTES_12345")

    monkeypatch.setattr(
        local_demo_pipeline,
        "choose_local_demo_files",
        lambda: [ext_demo],
        raising=False,
    )
    session_id = "b" * 32
    session_dir = local_demo_test_env["local_dir"] / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    public_payload = {
        "session_id": session_id,
        "map": "de_mirage",
        "total_files": 1,
        "files": [
            {
                "name": "external_match.dem",
                "saved_name": "external_match.dem",
                "size_bytes": ext_demo.stat().st_size,
                "rounds": 15,
            }
        ],
        "players": [
            {
                "steamid": "76561198000000001",
                "username": "Alice",
                "rounds": 15,
                "appearances": 1,
            }
        ],
        "maps": [
            {
                "map": "de_mirage",
                "files": [
                    {
                        "name": "external_match.dem",
                        "saved_name": "external_match.dem",
                        "size_bytes": ext_demo.stat().st_size,
                        "rounds": 15,
                    }
                ],
                "players": [
                    {
                        "steamid": "76561198000000001",
                        "username": "Alice",
                        "rounds": 15,
                        "appearances": 1,
                    }
                ],
            }
        ],
    }
    monkeypatch.setattr(
        local_demo_pipeline,
        "create_reference_session",
        lambda paths: (session_id, session_dir, public_payload),
        raising=False,
    )

    picked = client.post("/api/local-demos/pick", headers=LOCAL_HEADERS)
    assert picked.status_code == 200
    body = picked.get_json()
    assert body["cancelled"] is False
    assert body["storage_mode"] == "reference"
    assert body["session_id"] == session_id
    assert body["map"] == "de_mirage"
    assert body["total_files"] == 1
    assert body["files"] == [
        {"name": "external_match.dem", "size_bytes": ext_demo.stat().st_size, "rounds": 15}
    ]
    assert all("saved_name" not in item for item in body["maps"][0]["files"])

    def bad_pick():
        raise local_demo_pipeline.LocalDemoError("无效的选择")

    monkeypatch.setattr(local_demo_pipeline, "choose_local_demo_files", bad_pick)
    err = client.post("/api/local-demos/pick", headers=LOCAL_HEADERS)
    assert err.status_code == 400
    assert "无效的选择" in err.get_json()["error"]


def test_local_cache_clear_removes_reference_manifest_without_touching_external_demos(
    local_demo_test_env, tmp_path
):
    client = web_server.app.test_client()
    ext_dir = tmp_path / "user_demos"
    ext_dir.mkdir(parents=True)
    ext_demo = ext_dir / "keep_me.dem"
    ext_demo.write_bytes(b"ORIGINAL_USER_DEMO")

    sid = "c" * 32
    session_dir = local_demo_test_env["local_dir"] / sid
    session_dir.mkdir(parents=True)
    manifest_path = session_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps({
            "session_id": sid,
            "storage_mode": "reference",
            "created_at": time.time(),
            "map": "de_mirage",
            "total_files": 1,
            "paths": [str(ext_demo)],
            "files": [{"name": "keep_me.dem", "size_bytes": ext_demo.stat().st_size}],
            "players": [],
            "maps": [],
        }),
        encoding="utf-8",
    )

    resp = client.post("/api/local/cache/clear", headers=LOCAL_HEADERS)
    assert resp.status_code == 200
    assert not manifest_path.exists()
    assert not session_dir.exists()
    # External user .dem file MUST remain completely untouched!
    assert ext_demo.is_file()
    assert ext_demo.read_bytes() == b"ORIGINAL_USER_DEMO"
