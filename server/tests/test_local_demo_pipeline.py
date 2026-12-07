"""Unit and optional real-demo smoke tests for server/local_demo_pipeline.py."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import local_demo_pipeline
import pipeline


# ── Session helpers ───────────────────────────────────────────────────────────


def test_validate_session_id_accepts_hex_and_rejects_traversal():
    valid = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    assert local_demo_pipeline.validate_session_id(valid) == valid

    for bad in [
        "",
        "short",
        "A" * 32,
        "g" * 32,
        "../" + "0" * 29,
        "0" * 16 + "/" + "0" * 15,
        "0" * 16 + "\\" + "0" * 15,
        None,
        12345,
    ]:
        with pytest.raises(ValueError):
            local_demo_pipeline.validate_session_id(bad)  # type: ignore[arg-type]


def test_sanitize_demo_filename_strips_traversal_and_handles_collisions():
    assert local_demo_pipeline.sanitize_demo_filename("../../../etc/match.dem") == "match.dem"
    assert local_demo_pipeline.sanitize_demo_filename(r"C:\Users\me\..\..\replay.DEM") == "replay.dem"
    assert local_demo_pipeline.sanitize_demo_filename("CON.dem") == "demo_CON.dem"
    assert local_demo_pipeline.sanitize_demo_filename("no_ext") == "no_ext.dem"
    assert local_demo_pipeline.sanitize_demo_filename("match.dem", index=1) == "01_match.dem"

    existing = {"match.dem", "match_2.dem"}
    assert local_demo_pipeline.sanitize_demo_filename("match.dem", existing=existing) == "match_3.dem"

    with pytest.raises(ValueError):
        local_demo_pipeline.sanitize_demo_filename("   ")


def test_session_lifecycle_manifest_ttl_and_cleanup(tmp_path: Path):
    base = tmp_path / "sessions"
    sid, sdir = local_demo_pipeline.create_session(base_dir=base)
    assert local_demo_pipeline.SESSION_ID_RE.fullmatch(sid)
    assert sdir.is_dir()

    demo_file = sdir / "01_match.dem"
    demo_file.write_bytes(b"demo-bytes")

    manifest = {
        "session_id": sid,
        "map": "de_dust2",
        "files": [{"name": "match.dem", "saved_name": "01_match.dem", "size_bytes": 10}],
        "players": [{"steamid": "76561198000000001", "username": "Alice", "appearances": 1}],
    }
    local_demo_pipeline.write_manifest(sdir, manifest)

    loaded = local_demo_pipeline.load_manifest(sid, base_dir=base)
    assert loaded["map"] == "de_dust2"
    assert loaded["paths"] == [str(demo_file.resolve())]

    # Expired TTL -> FileNotFoundError
    expired_manifest = {**manifest, "created_at": time.time() - 7200}
    local_demo_pipeline.write_manifest(sdir, expired_manifest)
    with pytest.raises(FileNotFoundError):
        local_demo_pipeline.load_manifest(sid, base_dir=base, ttl_seconds=60)

    # Path traversal inside manifest saved_name -> LocalDemoError
    evil_manifest = {
        "session_id": sid,
        "created_at": time.time(),
        "files": [{"name": "evil.dem", "saved_name": "../escape.dem", "size_bytes": 10}],
    }
    local_demo_pipeline.write_manifest(sdir, evil_manifest)
    with pytest.raises(local_demo_pipeline.LocalDemoError):
        local_demo_pipeline.load_manifest(sid, base_dir=base)

    # Cleanup
    assert local_demo_pipeline.cleanup_session(sid, base_dir=base) is True
    assert not sdir.exists()
    assert local_demo_pipeline.cleanup_session(sid, base_dir=base) is False
    with pytest.raises(FileNotFoundError):
        local_demo_pipeline.load_manifest(sid, base_dir=base)


def test_cleanup_expired_sessions_respects_active_and_ttl(tmp_path: Path):
    base = tmp_path / "sessions"
    expired_sid, expired_dir = local_demo_pipeline.create_session(base_dir=base)
    active_sid, active_dir = local_demo_pipeline.create_session(base_dir=base)
    fresh_sid, fresh_dir = local_demo_pipeline.create_session(base_dir=base)
    unrelated_dir = base / "not-a-session"
    unrelated_dir.mkdir()

    old_ts = time.time() - 10_000
    local_demo_pipeline.write_manifest(expired_dir, {"session_id": expired_sid, "created_at": old_ts})
    local_demo_pipeline.write_manifest(active_dir, {"session_id": active_sid, "created_at": old_ts})
    local_demo_pipeline.write_manifest(fresh_dir, {"session_id": fresh_sid, "created_at": time.time()})

    removed = local_demo_pipeline.cleanup_expired_sessions(
        base_dir=base,
        ttl_seconds=3600,
        active_session_ids={active_sid},
    )
    assert removed == 1
    assert not expired_dir.exists()
    assert active_dir.is_dir()
    assert fresh_dir.is_dir()
    assert unrelated_dir.is_dir()


# ── Inspection ────────────────────────────────────────────────────────────────


class _FakeDemoParser:
    """Stub DemoParser keyed by filename stem for fast deterministic tests."""

    registry: dict[str, dict] = {}

    def __init__(self, path: str):
        self.path = Path(path)
        self.spec = self.registry[self.path.name]

    def parse_header(self):
        return {"map_name": self.spec["map"]}

    def parse_events(self, names, other=None):
        return list(self.spec["events"].items())

    def parse_ticks(self, cols, ticks=None):
        rows = [r for r in self.spec["tick_rows"] if ticks is None or r["tick"] in set(ticks)]
        return pd.DataFrame(rows)


def _make_round_events(fe_ticks: list[int]) -> dict[str, pd.DataFrame]:
    return {
        "round_announce_match_start": pd.DataFrame({"tick": [fe_ticks[0] - 10]}),
        "round_freeze_end": pd.DataFrame({"tick": fe_ticks}),
        "round_end": pd.DataFrame({"tick": [t + 2000 for t in fe_ticks]}),
    }


def test_inspect_demos_union_late_joiners_and_sorting(tmp_path: Path, monkeypatch):
    dem1 = tmp_path / "01_a.dem"
    dem2 = tmp_path / "02_b.dem"
    dem1.write_bytes(b"12345")
    dem2.write_bytes(b"1234567890")

    _FakeDemoParser.registry = {
        dem1.name: {
            "map": "de_mirage",
            "events": _make_round_events([100, 3000]),
            "tick_rows": [
                # Round 1
                {"tick": 100, "steamid": "76561198000000001", "name": "OldAlice"},
                {"tick": 100, "steamid": "0", "name": "BOT Gabe"},
                {"tick": 100, "steamid": float("nan"), "name": "Ghost"},
                # Round 2: late joiner + Alice renamed
                {"tick": 3000, "steamid": "76561198000000001", "name": "Alice"},
                {"tick": 3000, "steamid": "76561198000000002", "name": "LateBob"},
            ],
        },
        dem2.name: {
            "map": "de_mirage",
            "events": _make_round_events([200]),
            "tick_rows": [
                {"tick": 200, "steamid": "76561198000000001", "name": "AliceNew"},
                {"tick": 200, "steamid": "76561198000000003", "name": "Charlie"},
            ],
        },
    }

    monkeypatch.setattr(local_demo_pipeline, "DemoParser", _FakeDemoParser)
    monkeypatch.setattr(local_demo_pipeline.maps, "available_maps", lambda: ["de_mirage", "de_dust2"])

    info = local_demo_pipeline.inspect_demos(
        [dem1, dem2], display_names=["first.dem", "second.dem"]
    )
    assert info["map"] == "de_mirage"
    assert info["total_files"] == 2
    assert len(info["maps"]) == 1
    assert info["maps"][0]["map"] == "de_mirage"
    assert info["files"] == [
        {"name": "first.dem", "saved_name": dem1.name, "size_bytes": 5, "rounds": 2},
        {"name": "second.dem", "saved_name": dem2.name, "size_bytes": 10, "rounds": 1},
    ]
    assert info["players"] == [
        {"steamid": "76561198000000001", "username": "AliceNew", "rounds": 3, "appearances": 2},
        {"steamid": "76561198000000003", "username": "Charlie", "rounds": 1, "appearances": 1},
        {"steamid": "76561198000000002", "username": "LateBob", "rounds": 1, "appearances": 1},
    ]


def test_inspect_demos_allows_unlimited_files_by_default_and_enforces_positive_override(
    tmp_path: Path, monkeypatch
):
    demos = []
    registry = {}
    for idx in range(12):
        dem = tmp_path / f"match_{idx:02d}.dem"
        dem.write_bytes(b"demo-data")
        demos.append(dem)
        registry[dem.name] = {
            "map": "de_dust2",
            "events": _make_round_events([100]),
            "tick_rows": [{"tick": 100, "steamid": "76561198000000001", "name": "Alice"}],
        }

    _FakeDemoParser.registry = registry
    monkeypatch.setattr(local_demo_pipeline, "DemoParser", _FakeDemoParser)
    monkeypatch.setattr(local_demo_pipeline.maps, "available_maps", lambda: ["de_dust2"])
    monkeypatch.setattr(local_demo_pipeline.config, "LOCAL_DEMO_MAX_FILES", 0, raising=False)
    monkeypatch.setattr(local_demo_pipeline.config, "LOCAL_DEMO_MAX_TOTAL_BYTES", 0, raising=False)

    info = local_demo_pipeline.inspect_demos(demos)
    assert info["total_files"] == 12
    assert len(info["files"]) == 12
    assert info["players"] == [
        {"steamid": "76561198000000001", "username": "Alice", "rounds": 12, "appearances": 12},
    ]

    # Explicit positive overrides still enforce limits.
    monkeypatch.setattr(local_demo_pipeline.config, "LOCAL_DEMO_MAX_FILES", 2, raising=False)
    with pytest.raises(local_demo_pipeline.LocalDemoError, match="最多"):
        local_demo_pipeline.inspect_demos(demos[:3])

    monkeypatch.setattr(local_demo_pipeline.config, "LOCAL_DEMO_MAX_FILES", 0, raising=False)
    monkeypatch.setattr(local_demo_pipeline.config, "LOCAL_DEMO_MAX_TOTAL_BYTES", 10, raising=False)
    with pytest.raises(local_demo_pipeline.LocalDemoError, match="总大小"):
        local_demo_pipeline.inspect_demos(demos[:2])


def test_inspect_demos_groups_multiple_maps_and_rejects_unsupported_map(tmp_path: Path, monkeypatch):
    d_d2 = tmp_path / "d1_dust2.dem"
    d_m1 = tmp_path / "d2_mirage.dem"
    d_m2 = tmp_path / "d3_mirage.dem"
    d_bad = tmp_path / "d4_bad.dem"
    txt = tmp_path / "bad.txt"
    for f in (d_d2, d_m1, d_m2, d_bad, txt):
        f.write_bytes(b"abc")

    with pytest.raises(local_demo_pipeline.LocalDemoError, match="至少"):
        local_demo_pipeline.inspect_demos([])

    with pytest.raises(local_demo_pipeline.LocalDemoError, match="只支持"):
        local_demo_pipeline.inspect_demos([txt])

    monkeypatch.setattr(local_demo_pipeline.config, "LOCAL_DEMO_MAX_FILE_BYTES", 2, raising=False)
    with pytest.raises(local_demo_pipeline.LocalDemoError, match="大小"):
        local_demo_pipeline.inspect_demos([d_d2])
    monkeypatch.setattr(local_demo_pipeline.config, "LOCAL_DEMO_MAX_FILE_BYTES", 1024, raising=False)

    _FakeDemoParser.registry = {
        d_d2.name: {
            "map": "de_dust2",
            "events": _make_round_events([100, 200]),
            "tick_rows": [
                {"tick": 100, "steamid": "76561198000000001", "name": "DustPlayer"},
                {"tick": 200, "steamid": "76561198000000001", "name": "DustPlayer"},
            ],
        },
        d_m1.name: {
            "map": "de_mirage",
            "events": _make_round_events([100]),
            "tick_rows": [{"tick": 100, "steamid": "76561198000000002", "name": "MiragePlayer"}],
        },
        d_m2.name: {
            "map": "de_mirage",
            "events": _make_round_events([100]),
            "tick_rows": [{"tick": 100, "steamid": "76561198000000002", "name": "MiragePlayer"}],
        },
        d_bad.name: {
            "map": "de_custom_bad",
            "events": _make_round_events([100]),
            "tick_rows": [{"tick": 100, "steamid": "76561198000000003", "name": "BadMapPlayer"}],
        },
    }
    monkeypatch.setattr(local_demo_pipeline, "DemoParser", _FakeDemoParser)
    monkeypatch.setattr(local_demo_pipeline.maps, "available_maps", lambda: ["de_dust2", "de_mirage"])

    # Multiple valid supported maps are grouped (NOT rejected), sorted by file count desc.
    info = local_demo_pipeline.inspect_demos([d_d2, d_m1, d_m2])
    assert info["total_files"] == 3
    assert info["map"] == "de_mirage"
    assert [g["map"] for g in info["maps"]] == ["de_mirage", "de_dust2"]
    assert len(info["maps"][0]["files"]) == 2
    assert len(info["maps"][1]["files"]) == 1
    assert info["files"] == info["maps"][0]["files"]
    assert info["players"] == info["maps"][0]["players"]

    # Any unsupported map still raises LocalDemoError naming map & file.
    with pytest.raises(local_demo_pipeline.LocalDemoError, match=r"de_custom_bad.*d4_bad\.dem"):
        local_demo_pipeline.inspect_demos([d_d2, d_bad])


def test_load_manifest_resolves_multi_map_paths_and_rejects_traversal(tmp_path: Path):
    base = tmp_path / "sessions"
    sid, sdir = local_demo_pipeline.create_session(base_dir=base)
    f_m = sdir / "00_mirage.dem"
    f_d = sdir / "01_dust2.dem"
    f_m.write_bytes(b"mirage")
    f_d.write_bytes(b"dust2")

    manifest = {
        "session_id": sid,
        "map": "de_mirage",
        "total_files": 2,
        "files": [{"name": "mirage.dem", "saved_name": f_m.name, "size_bytes": 6, "rounds": 10}],
        "players": [{"steamid": "76561198000000001", "username": "Alice", "rounds": 10, "appearances": 1}],
        "maps": [
            {
                "map": "de_mirage",
                "files": [{"name": "mirage.dem", "saved_name": f_m.name, "size_bytes": 6, "rounds": 10}],
                "players": [{"steamid": "76561198000000001", "username": "Alice", "rounds": 10, "appearances": 1}],
            },
            {
                "map": "de_dust2",
                "files": [{"name": "dust2.dem", "saved_name": f_d.name, "size_bytes": 5, "rounds": 8}],
                "players": [{"steamid": "76561198000000002", "username": "Bob", "rounds": 8, "appearances": 1}],
            },
        ],
    }
    local_demo_pipeline.write_manifest(sdir, manifest)

    loaded = local_demo_pipeline.load_manifest(sid, base_dir=base)
    assert loaded["paths"] == [str(f_m.resolve())]
    assert loaded["maps"][0]["paths"] == [str(f_m.resolve())]
    assert loaded["maps"][1]["paths"] == [str(f_d.resolve())]

    # Path traversal inside a map group is rejected.
    evil = {
        **manifest,
        "maps": [
            {
                "map": "de_mirage",
                "files": [{"name": "evil.dem", "saved_name": "../escape.dem", "size_bytes": 6, "rounds": 1}],
                "players": [],
            }
        ],
    }
    local_demo_pipeline.write_manifest(sdir, evil)
    with pytest.raises(local_demo_pipeline.LocalDemoError):
        local_demo_pipeline.load_manifest(sid, base_dir=base)


def test_inspect_demos_sorts_players_strictly_by_rounds_descending(tmp_path: Path, monkeypatch):
    dem1 = tmp_path / "long_match.dem"
    dem2 = tmp_path / "short_match.dem"
    dem1.write_bytes(b"long")
    dem2.write_bytes(b"short")

    # Player A: 1 demo x 24 rounds = 24 rounds, 1 appearance
    # Player B: 2 demos x 4 rounds each = 8 rounds, 2 appearances
    # Player C: 1 demo x 8 rounds = 8 rounds, 1 appearance (ties B on rounds, loses on appearances)
    ticks_24 = [100 + i * 2000 for i in range(24)]
    ticks_4 = [100 + i * 2000 for i in range(4)]

    dem1_rows = (
        [{"tick": t, "steamid": "76561198000000010", "name": "PlayerA"} for t in ticks_24]
        + [{"tick": t, "steamid": "76561198000000020", "name": "PlayerB"} for t in ticks_24[:4]]
        + [{"tick": t, "steamid": "76561198000000030", "name": "PlayerC"} for t in ticks_24[:8]]
    )
    dem2_rows = [
        {"tick": t, "steamid": "76561198000000020", "name": "PlayerB"} for t in ticks_4
    ]

    _FakeDemoParser.registry = {
        dem1.name: {
            "map": "de_dust2",
            "events": _make_round_events(ticks_24),
            "tick_rows": dem1_rows,
        },
        dem2.name: {
            "map": "de_dust2",
            "events": _make_round_events(ticks_4),
            "tick_rows": dem2_rows,
        },
    }
    monkeypatch.setattr(local_demo_pipeline, "DemoParser", _FakeDemoParser)
    monkeypatch.setattr(local_demo_pipeline.maps, "available_maps", lambda: ["de_dust2"])

    info = local_demo_pipeline.inspect_demos([dem1, dem2])
    assert info["players"] == [
        {"steamid": "76561198000000010", "username": "PlayerA", "rounds": 24, "appearances": 1},
        {"steamid": "76561198000000020", "username": "PlayerB", "rounds": 8, "appearances": 2},
        {"steamid": "76561198000000030", "username": "PlayerC", "rounds": 8, "appearances": 1},
    ]


# ── Single-pass multi-player analysis ─────────────────────────────────────────


def test_run_local_demos_multi_single_pass_assembly_and_window_forwarding(tmp_path: Path, monkeypatch):
    dem1 = tmp_path / "m1.dem"
    dem2 = tmp_path / "m2.dem"
    dem1.write_bytes(b"demo1")
    dem2.write_bytes(b"demo2")
    out_dir = tmp_path / "output"

    parse_calls = []
    combat_calls = []

    def fake_parse_demo_multi(path, steamids, *, window_start_s=0.0, window_end_s=None):
        parse_calls.append((Path(path).name, list(steamids), window_start_s, window_end_s))
        if Path(path).name == "m1.dem":
            records = {
                "76561198000000001": [
                    {"side": "CT", "rtype": "Pistol", "official_num": 1, "path": [[5.0, 10.0, 20.0]], "grenades": [], "death_t": None},
                    {"side": "CT", "rtype": "Buy", "official_num": 4, "path": [[5.0, 15.0, 25.0]], "grenades": [], "death_t": None},
                ],
                "76561198000000002": [
                    {"side": "T", "rtype": "Buy", "official_num": 4, "path": [[5.0, 30.0, 40.0]], "grenades": [], "death_t": 12.0},
                ],
                "76561198000000003": [],
            }
        else:
            records = {
                "76561198000000001": [
                    {"side": "T", "rtype": "Buy", "official_num": 3, "path": [[6.0, 50.0, 60.0]], "grenades": [], "death_t": None},
                ],
                "76561198000000002": [],
                "76561198000000003": [],
            }
        return records, object(), {}, {sid: [] for sid in steamids}

    def fake_combat_multi(parser, evts, steamids, classified_by):
        combat_calls.append(list(steamids))
        return {
            "76561198000000001": {"kd": 1.5, "awp_rounds": 2, "total_rounds": 10},
            "76561198000000002": {"kd": 0.9, "awp_rounds": 0, "total_rounds": 8},
            "76561198000000003": {"kd": 0.0, "awp_rounds": 0, "total_rounds": 0},
        }

    monkeypatch.setattr(local_demo_pipeline.maps, "available_maps", lambda: ["de_dust2"])
    monkeypatch.setattr(
        local_demo_pipeline.maps,
        "load_map",
        lambda name: {"transform": {"pos_x": -2476, "pos_y": 3239, "scale": 4.4}, "radar_rel": "/maps/de_dust2/radar.png"},
    )
    monkeypatch.setattr(local_demo_pipeline.parse, "parse_demo_multi", fake_parse_demo_multi)
    monkeypatch.setattr(local_demo_pipeline.combat, "parse_combat_stats_multi", fake_combat_multi)

    progress_events = []
    emitted_results = []
    players = [
        {"steamid": "76561198000000001", "username": "Alice"},
        {"steamid": "76561198000000002", "username": "Bob"},
        {"steamid": "76561198000000003", "username": "NoRounds"},
    ]

    summary = local_demo_pipeline.run_local_demos_multi(
        [dem1, dem2],
        players,
        "de_dust2",
        out_dir,
        progress_cb=lambda idx, total, msg: progress_events.append((idx, total, msg)),
        result_cb=lambda entry: emitted_results.append(entry),
        window_start_s=5.0,
        window_end_s=35.0,
    )

    # Single decode pass per demo (2 demos -> 2 calls, NOT 2 * 3 = 6!)
    assert len(parse_calls) == 2
    assert len(combat_calls) == 2
    assert parse_calls[0][2:] == (5.0, 35.0)
    assert parse_calls[1][2:] == (5.0, 35.0)

    assert summary["platform"] == "localdemos"
    assert summary["map"] == "de_dust2"
    assert summary["window_start_s"] == 5.0
    assert summary["window_end_s"] == 35.0
    assert len(summary["results"]) == 2
    assert len(emitted_results) == 2
    assert [f["username"] for f in summary["failed"]] == ["NoRounds"]
    assert len(progress_events) == 3  # dem 0, dem 1, final write

    alice_file = out_dir / "player_local_76561198000000001.json"
    assert alice_file.is_file()
    alice_json = json.loads(alice_file.read_text(encoding="utf-8"))
    assert alice_json["domain"] == "local_76561198000000001"
    assert alice_json["demos_found"] == 2
    assert alice_json["round_count"] == 3
    # Round IDs offset by dem_idx * 1000
    assert [r["round_id"] for r in alice_json["rounds"]] == [1, 4, 1003]
    assert alice_json["window_start_s"] == 5.0
    assert alice_json["window_end_s"] == 35.0
    assert alice_json["combat_stats"] == {"kd": 1.5, "awp_rate": 20.0}

    summary_file = out_dir / "analysis_summary.json"
    assert summary_file.is_file()
    disk_summary = json.loads(summary_file.read_text(encoding="utf-8"))
    assert disk_summary["platform"] == "localdemos"
    assert disk_summary["window_start_s"] == 5.0
    assert disk_summary["window_end_s"] == 35.0


def test_run_local_demos_multi_respects_cancel_event(tmp_path: Path, monkeypatch):
    dem1 = tmp_path / "m1.dem"
    dem2 = tmp_path / "m2.dem"
    dem1.write_bytes(b"demo1")
    dem2.write_bytes(b"demo2")
    out_dir = tmp_path / "output"

    cancel_event = threading.Event()
    calls = []

    def fake_parse_demo_multi(path, steamids, **_kwargs):
        calls.append(Path(path).name)
        cancel_event.set()
        return {sid: [] for sid in steamids}, object(), {}, {sid: [] for sid in steamids}

    monkeypatch.setattr(local_demo_pipeline.maps, "available_maps", lambda: ["de_dust2"])
    monkeypatch.setattr(local_demo_pipeline.parse, "parse_demo_multi", fake_parse_demo_multi)
    monkeypatch.setattr(
        local_demo_pipeline.combat,
        "parse_combat_stats_multi",
        lambda _p, _e, sids, _c: {sid: {"kd": 0.0, "awp_rounds": 0, "total_rounds": 0} for sid in sids},
    )

    with pytest.raises(pipeline.AnalysisCancelled):
        local_demo_pipeline.run_local_demos_multi(
            [dem1, dem2],
            [{"steamid": "76561198000000001", "username": "Alice"}],
            "de_dust2",
            out_dir,
            cancel_event=cancel_event,
        )

    assert calls == ["m1.dem"]
    assert not (out_dir / "analysis_summary.json").exists()


# ── Optional real-demo smoke test ─────────────────────────────────────────────


def _find_fixture_demo() -> Path | None:
    root = Path(__file__).resolve().parents[1] / "demos_opponents"
    if not root.is_dir():
        return None
    for candidate in sorted(root.rglob("*.dem")):
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def test_real_demo_inspect_and_multi_parse_smoke(tmp_path: Path):
    demo = _find_fixture_demo()
    if demo is None:
        pytest.skip("No real .dem fixture under server/demos_opponents/")

    info = local_demo_pipeline.inspect_demos([demo])
    assert info["map"] in set(local_demo_pipeline.maps.available_maps())
    assert info["total_files"] == 1
    assert len(info["maps"]) == 1
    assert len(info["players"]) >= 2
    assert all(p["rounds"] > 0 for p in info["players"])
    assert [p["rounds"] for p in info["players"]] == sorted(
        (p["rounds"] for p in info["players"]), reverse=True
    )

    selected = info["players"][:2]
    out_dir = tmp_path / "out"
    summary = local_demo_pipeline.run_local_demos_multi(
        [demo],
        selected,
        info["map"],
        out_dir,
        window_start_s=0.0,
        window_end_s=20.0,
    )
    assert summary["platform"] == "localdemos"
    assert summary["map"] == info["map"]
    assert len(summary["results"]) >= 1
    first_domain = summary["results"][0]["domain"]
    player_doc = json.loads((out_dir / f"player_{first_domain}.json").read_text(encoding="utf-8"))
    assert player_doc["round_count"] > 0
    assert player_doc["window_start_s"] == 0.0
    assert player_doc["window_end_s"] == 20.0


# ── Zero-copy reference sessions & native file picker ────────────────────────


def test_choose_local_demo_files_windows_sta_and_non_win32(monkeypatch, tmp_path):
    monkeypatch.setattr(local_demo_pipeline.sys, "platform", "linux")
    assert local_demo_pipeline.choose_local_demo_files() is None

    dem1 = tmp_path / "a.dem"
    dem2 = tmp_path / "b.dem"
    dem1.write_bytes(b"a")
    dem2.write_bytes(b"b")

    monkeypatch.setattr(local_demo_pipeline.sys, "platform", "win32")
    captured = []

    def fake_run(cmd, **_kwargs):
        captured.append(cmd)
        return type(
            "Completed",
            (),
            {"returncode": 0, "stdout": json.dumps([str(dem1), str(dem2)])},
        )()

    monkeypatch.setattr(local_demo_pipeline.subprocess, "run", fake_run)
    selected = local_demo_pipeline.choose_local_demo_files()
    assert selected == [dem1.resolve(), dem2.resolve()]
    assert "-STA" in captured[0]
    script = captured[0][-1]
    assert "Title='选择 CS2 Demo 文件'" in script
    assert "Filter='CS2 Demo (*.dem)|*.dem'" in script
    assert "Multiselect=$true" in script
    assert "CheckFileExists=$true" in script

    # Single string output from PowerShell is also normalized to list[Path]
    monkeypatch.setattr(
        local_demo_pipeline.subprocess,
        "run",
        lambda *_a, **_kw: type(
            "Completed", (), {"returncode": 0, "stdout": json.dumps(str(dem1))}
        )(),
    )
    assert local_demo_pipeline.choose_local_demo_files() == [dem1.resolve()]

    # Cancelled dialog returns None
    monkeypatch.setattr(
        local_demo_pipeline.subprocess,
        "run",
        lambda *_a, **_kw: type("Completed", (), {"returncode": 0, "stdout": ""})(),
    )
    assert local_demo_pipeline.choose_local_demo_files() is None


def test_create_reference_session_zero_copy_and_cleanup_safety(tmp_path: Path, monkeypatch):
    external_a = tmp_path / "user_demos" / "dir1" / "match.dem"
    external_b = tmp_path / "user_demos" / "dir2" / "match.dem"
    external_a.parent.mkdir(parents=True, exist_ok=True)
    external_b.parent.mkdir(parents=True, exist_ok=True)
    bytes_a = b"EXTERNAL-DEMO-A-DO-NOT-DELETE"
    bytes_b = b"EXTERNAL-DEMO-B-DO-NOT-DELETE"
    external_a.write_bytes(bytes_a)
    external_b.write_bytes(bytes_b)

    # Mock DemoParser by full path so identical filenames in different folders map accurately
    class PathAwareFakeDemoParser:
        def __init__(self, path: str):
            self.path = Path(path).resolve()

        def parse_header(self):
            return {"map_name": "de_mirage" if self.path == external_a.resolve() else "de_dust2"}

        def parse_events(self, names, other=None):
            return list(_make_round_events([100]).items())

        def parse_ticks(self, cols, ticks=None):
            if self.path == external_a.resolve():
                return pd.DataFrame([{"tick": 100, "steamid": "76561198000000001", "name": "MirageAce"}])
            return pd.DataFrame([{"tick": 100, "steamid": "76561198000000002", "name": "DustAce"}])

    monkeypatch.setattr(local_demo_pipeline, "DemoParser", PathAwareFakeDemoParser)
    monkeypatch.setattr(local_demo_pipeline.maps, "available_maps", lambda: ["de_mirage", "de_dust2"])

    sessions_base = tmp_path / "sessions"
    sid, sdir, manifest = local_demo_pipeline.create_reference_session(
        [external_a, external_b],
        base_dir=sessions_base,
    )

    # Zero-copy guarantee: session_dir holds ONLY manifest.json (no .dem copies!)
    assert [p.name for p in sdir.iterdir()] == ["manifest.json"]
    assert manifest["storage_mode"] == "reference"
    assert manifest["total_files"] == 2
    assert {g["map"]: g["paths"] for g in manifest["maps"]} == {
        "de_dust2": [str(external_b.resolve())],
        "de_mirage": [str(external_a.resolve())],
    }

    loaded = local_demo_pipeline.load_manifest(sid, base_dir=sessions_base)
    assert loaded["storage_mode"] == "reference"
    assert loaded["paths"] == [str(external_b.resolve())]  # de_dust2 sorts before de_mirage on tie

    # CRITICAL SAFETY: deleting the reference session must NEVER delete original .dem files
    assert local_demo_pipeline.cleanup_session(sid, base_dir=sessions_base) is True
    assert not sdir.exists()
    assert external_a.is_file() and external_a.read_bytes() == bytes_a
    assert external_b.is_file() and external_b.read_bytes() == bytes_b

    # CRITICAL SAFETY: cleanup_expired_sessions must ALSO leave original .dem files intact
    sid2, sdir2, manifest2 = local_demo_pipeline.create_reference_session(
        [external_a],
        base_dir=sessions_base,
    )
    local_demo_pipeline.write_manifest(
        sdir2,
        {**manifest2, "created_at": time.time() - 7200},
    )
    removed = local_demo_pipeline.cleanup_expired_sessions(
        base_dir=sessions_base,
        ttl_seconds=60,
    )
    assert removed == 1
    assert not sdir2.exists()
    assert external_a.is_file() and external_a.read_bytes() == bytes_a


def test_create_reference_session_validation_and_load_manifest_containment(
    tmp_path: Path, monkeypatch
):
    sessions_base = tmp_path / "sessions"
    empty_dem = tmp_path / "empty.dem"
    empty_dem.write_bytes(b"")
    txt_file = tmp_path / "notes.txt"
    txt_file.write_bytes(b"hello")
    missing_dem = tmp_path / "missing.dem"
    dir_as_dem = tmp_path / "folder.dem"
    dir_as_dem.mkdir()

    for bad in ([empty_dem], [txt_file], [missing_dem], [dir_as_dem]):
        with pytest.raises(local_demo_pipeline.LocalDemoError):
            local_demo_pipeline.create_reference_session(bad, base_dir=sessions_base)

    # Size & count limits respected
    valid_dem = tmp_path / "valid.dem"
    valid_dem.write_bytes(b"123456")
    monkeypatch.setattr(local_demo_pipeline.config, "LOCAL_DEMO_MAX_FILE_BYTES", 4, raising=False)
    with pytest.raises(local_demo_pipeline.LocalDemoError, match="大小"):
        local_demo_pipeline.create_reference_session([valid_dem], base_dir=sessions_base)
    monkeypatch.setattr(local_demo_pipeline.config, "LOCAL_DEMO_MAX_FILE_BYTES", 1024, raising=False)

    # Reference load_manifest rejects missing, relative, non-.dem, and directory paths
    sid, sdir = local_demo_pipeline.create_session(base_dir=sessions_base)
    for bad_path in (str(missing_dem),):
        local_demo_pipeline.write_manifest(
            sdir,
            {
                "session_id": sid,
                "storage_mode": "reference",
                "created_at": time.time(),
                "paths": [bad_path],
            },
        )
        with pytest.raises(FileNotFoundError):
            local_demo_pipeline.load_manifest(sid, base_dir=sessions_base)

    for bad_path in ("relative.dem", str(txt_file), str(dir_as_dem)):
        local_demo_pipeline.write_manifest(
            sdir,
            {
                "session_id": sid,
                "storage_mode": "reference",
                "created_at": time.time(),
                "paths": [bad_path],
            },
        )
        with pytest.raises(local_demo_pipeline.LocalDemoError):
            local_demo_pipeline.load_manifest(sid, base_dir=sessions_base)

    # Uploaded / omitted storage_mode still strictly enforces session_dir containment
    for mode in (None, "uploaded"):
        payload = {
            "session_id": sid,
            "created_at": time.time(),
            "files": [{"name": "evil.dem", "saved_name": str(valid_dem), "size_bytes": 6}],
        }
        if mode is not None:
            payload["storage_mode"] = mode
        local_demo_pipeline.write_manifest(sdir, payload)
        with pytest.raises(local_demo_pipeline.LocalDemoError):
            local_demo_pipeline.load_manifest(sid, base_dir=sessions_base)
