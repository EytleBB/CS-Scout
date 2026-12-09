import json
import multiprocessing
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from concurrent.futures import ProcessPoolExecutor

import pytest

from perfectworld_experiment import pipeline
from perfectworld_experiment.pwa_client import PerfectWorldDemo, PerfectWorldPlayer


def test_roster_analysis_honors_cancel_before_start(tmp_path):
    cancel_event = threading.Event()
    cancel_event.set()

    with pytest.raises(pipeline.AnalysisCancelled):
        pipeline.run_roster(
            [PerfectWorldPlayer("1", "76561198000000001", "Opponent")],
            "76561198000000002",
            "token",
            "de_mirage",
            1,
            output_dir=tmp_path / "output",
            cancel_event=cancel_event,
        )

    assert not (tmp_path / "output" / "analysis_summary.json").exists()


class FakeClient:
    def discover(self, *, map_name, limit):
        assert map_name == "de_mirage"
        assert limit == 1
        return [
            PerfectWorldDemo(
                "match-a",
                "https://example.test/demo?access_token=never-write-this",
                "de_mirage",
            )
        ]

    def build_download_headers(self):
        return {"X-PWA-Signature": "never-write-this-either"}


def test_experiment_pipeline_writes_only_to_injected_output_and_redacts_secrets(
    tmp_path, monkeypatch
):
    fake_combat = SimpleNamespace(
        parse_combat_stats=lambda path, steamid: {
            "kills": 2,
            "deaths": 1,
            "awp_rounds": 1,
            "total_rounds": 2,
        },
        aggregate_combat_stats=lambda stats: {"kd": 2.0, "awp_rate": 50.0},
    )
    fake_maps = SimpleNamespace(load_map=lambda map_name: {"name": map_name})
    fake_parse = SimpleNamespace(
        parse_demo=lambda path, steamid: [
            {
                "official_num": 1,
                "side": "CT",
                "rtype": "Pistol",
                "path": [],
                "grenades": [],
            }
        ]
    )

    def build(username, domain, steamid, map_name, rounds, combat):
        return {
            "username": username,
            "domain": domain,
            "steamid": steamid,
            "map": map_name,
            "combat_stats": combat,
            "round_count": len(rounds),
            "rounds": rounds,
        }

    fake_player_json = SimpleNamespace(build=build)
    monkeypatch.setattr(
        pipeline,
        "_load_cs_scout_modules",
        lambda: (fake_combat, fake_maps, fake_parse, fake_player_json),
    )

    def downloader(match_id, demo_url, destination, **kwargs):
        assert "never-write-this" in demo_url
        demo = Path(destination) / "match-a.dem"
        demo.parent.mkdir(parents=True, exist_ok=True)
        demo.write_bytes(b"PBDEMS2")
        return [str(demo)]

    output_dir = tmp_path / "pwa-output"
    summary = pipeline.run(
        "76561198123456789",
        "never-write-this",
        "de_mirage",
        1,
        player_name="tester",
        demo_dir=tmp_path / "pwa-demos",
        output_dir=output_dir,
        client=FakeClient(),
        downloader=downloader,
        require_public_dns=False,
    )

    assert summary["platform"] == "perfectworld"
    serialized = "\n".join(
        path.read_text(encoding="utf-8") for path in output_dir.glob("*.json")
    )
    assert "never-write-this" not in serialized
    assert json.loads((output_dir / "analysis_summary.json").read_text("utf-8"))[
        "results"
    ][0]["round_count"] == 1


def test_roster_pipeline_downloads_a_shared_match_only_once(tmp_path, monkeypatch):
    fake_combat = SimpleNamespace(
        parse_combat_stats=lambda path, steamid: {
            "kills": 1,
            "deaths": 1,
            "awp_rounds": 0,
            "total_rounds": 1,
        },
        aggregate_combat_stats=lambda stats: {"kd": 1.0, "awp_rate": 0.0},
    )
    fake_maps = SimpleNamespace(load_map=lambda map_name: {"name": map_name})
    fake_parse = SimpleNamespace(
        parse_demo=lambda path, steamid: [
            {
                "official_num": 1,
                "side": "T",
                "rtype": "Buy",
                "path": [],
                "grenades": [],
            }
        ]
    )

    def build(username, domain, steamid, map_name, rounds, combat):
        return {
            "username": username,
            "domain": domain,
            "steamid": steamid,
            "map": map_name,
            "combat_stats": combat,
            "round_count": len(rounds),
            "rounds": rounds,
        }

    monkeypatch.setattr(
        pipeline,
        "_load_cs_scout_modules",
        lambda: (
            fake_combat,
            fake_maps,
            fake_parse,
            SimpleNamespace(build=build),
        ),
    )

    class RosterClient:
        def discover(self, *, map_name, limit, target_steamid):
            return [
                PerfectWorldDemo(
                    "shared-match",
                    "https://example.test/demo?access_token=never-write-this",
                    "de_mirage",
                )
            ]

        def build_download_headers(self):
            return {"X-PWA-Signature": "never-write-this-either"}

    calls = []

    def downloader(match_id, demo_url, destination, **kwargs):
        calls.append(match_id)
        path = Path(destination) / f"{match_id}.dem"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"PBDEMS2")
        return [str(path)]

    output_dir = tmp_path / "output"
    summary = pipeline.run_roster(
        [
            PerfectWorldPlayer("1001", "76561198123456789", "Alpha"),
            PerfectWorldPlayer("1002", "76561198987654321", "Bravo"),
        ],
        "76561198000000000",
        "never-write-this",
        "de_mirage",
        1,
        current_match_id="live-match",
        demo_dir=tmp_path / "demos",
        output_dir=output_dir,
        client=RosterClient(),
        downloader=downloader,
        require_public_dns=False,
        parse_workers=1,
    )

    assert calls == ["shared-match"]
    assert [result["username"] for result in summary["results"]] == ["Alpha", "Bravo"]
    assert summary["unique_demos_downloaded"] == 1
    serialized = "\n".join(path.read_text("utf-8") for path in output_dir.glob("*.json"))
    assert "never-write-this" not in serialized


def test_roster_pipeline_queries_and_downloads_concurrently_but_keeps_order(
    tmp_path, monkeypatch
):
    fake_combat = SimpleNamespace(
        parse_combat_stats=lambda path, steamid: {
            "kd": 1.0, "awp_rounds": 0, "total_rounds": 1,
        },
        aggregate_combat_stats=lambda stats: {"kd": 1.0, "awp_rate": 0.0},
    )
    fake_maps = SimpleNamespace(load_map=lambda map_name: {"name": map_name})
    fake_parse = SimpleNamespace(parse_demo=lambda path, steamid: [{
        "official_num": 1, "side": "CT", "rtype": "Buy",
        "path": [], "grenades": [],
    }])
    fake_player_json = SimpleNamespace(build=lambda username, domain, steamid,
        map_name, rounds, combat: {
            "username": username, "domain": domain, "steamid": steamid,
            "map": map_name, "combat_stats": combat,
            "round_count": len(rounds), "rounds": rounds,
        })
    monkeypatch.setattr(
        pipeline, "_load_cs_scout_modules",
        lambda: (fake_combat, fake_maps, fake_parse, fake_player_json),
    )

    players = [
        PerfectWorldPlayer("1001", "76561198111111111", "Alpha"),
        PerfectWorldPlayer("1002", "76561198222222222", "Bravo"),
        PerfectWorldPlayer("1003", "76561198333333333", "Charlie"),
    ]
    discovery_barrier = threading.Barrier(3)
    download_barrier = threading.Barrier(3)

    class ConcurrentClient:
        def discover(self, *, map_name, limit, target_steamid):
            discovery_barrier.wait(timeout=2)
            # Reverse completion order to prove final result ordering is stable.
            time.sleep((4 - int(target_steamid[-1])) * 0.01)
            return [PerfectWorldDemo(
                f"match-{target_steamid}",
                f"https://example.test/{target_steamid}",
                "de_mirage",
            )]

        def build_download_headers(self):
            return {"X-PWA-Signature": "safe-test-signature"}

    def downloader(match_id, demo_url, destination, **kwargs):
        download_barrier.wait(timeout=2)
        path = Path(destination) / f"{match_id}.dem"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"PBDEMS2")
        return [str(path)]

    summary = pipeline.run_roster(
        players,
        "76561198000000000",
        "safe-test-token",
        "de_mirage",
        1,
        demo_dir=tmp_path / "demos",
        output_dir=tmp_path / "output",
        client=ConcurrentClient(),
        downloader=downloader,
        require_public_dns=False,
        discovery_workers=3,
        download_workers=3,
        parse_workers=1,
    )

    assert [item["username"] for item in summary["results"]] == [
        "Alpha", "Bravo", "Charlie",
    ]
    assert summary["unique_demos_downloaded"] == 3
    assert summary["workers"] == {"discovery": 3, "download": 3, "parse": 1}


def test_parse_player_worker_is_spawn_picklable(tmp_path):
    player = PerfectWorldPlayer("1001", "76561198123456789", "Alpha")
    with ProcessPoolExecutor(
        max_workers=1,
        mp_context=multiprocessing.get_context("spawn"),
    ) as executor:
        result = executor.submit(
            pipeline._parse_player_output,
            0,
            player,
            [],
            "de_mirage",
            str(tmp_path),
            0,
        ).result(timeout=30)

    assert result[0] == 0
    assert result[1] is None
    assert result[2] == {
        "username": "Alpha",
        "reason": "历史 Demo 中没有解析出可用回合",
    }


def test_default_parse_parallelism_is_capped_by_available_memory(monkeypatch):
    gib = 1024 ** 3
    monkeypatch.setattr(pipeline, "_available_memory_bytes", lambda: 2 * gib)
    assert pipeline._memory_safe_parse_workers(4) == 1

    monkeypatch.setattr(pipeline, "_available_memory_bytes", lambda: 9 * gib)
    assert pipeline._memory_safe_parse_workers(4) == 4


def test_roster_pipeline_verify_only_never_downloads_or_parses(tmp_path, monkeypatch):
    fake_maps = SimpleNamespace(load_map=lambda map_name: {"name": map_name})
    monkeypatch.setattr(
        pipeline,
        "_load_cs_scout_modules",
        lambda: (None, fake_maps, None, None),
    )

    class RosterClient:
        def discover(self, *, map_name, limit, target_steamid):
            return [
                PerfectWorldDemo(
                    f"match-{target_steamid[-1]}",
                    f"https://example.test/demo/{target_steamid}?access_token=never-leak",
                    "de_mirage",
                )
            ]

        def build_download_headers(self):
            return {"X-PWA-Signature": "signed-header"}

    def forbidden_downloader(*_args, **_kwargs):
        raise AssertionError("downloader must never run when verify_only=True")

    verified_ids = []

    def fake_verifier(match_id, demo_url, *, headers, require_public_dns=True):
        verified_ids.append(match_id)
        assert headers["X-PWA-Signature"] == "signed-header"
        return {
            "match_id": match_id,
            "downloadable": True,
            "status_code": 206,
            "content_length": 52428800,
            "content_type": "application/zip",
            "method": "GET_RANGE",
            "reason": None,
        }

    demo_dir = tmp_path / "demos"
    output_dir = tmp_path / "output"
    summary = pipeline.run_roster(
        [
            PerfectWorldPlayer("1", "76561198111111111", "Enemy1"),
            PerfectWorldPlayer("2", "76561198222222222", "Enemy2"),
        ],
        "76561198000000000",
        "never-leak",
        "de_mirage",
        2,
        demo_dir=demo_dir,
        output_dir=output_dir,
        client=RosterClient(),
        downloader=forbidden_downloader,
        verifier=fake_verifier,
        verify_only=True,
        require_public_dns=False,
    )

    assert summary["verify_only"] is True
    assert summary["unique_demos_downloaded"] == 0
    assert summary["unique_demos_verified"] == 2
    assert summary["unique_demos_downloadable"] == 2
    assert sorted(verified_ids) == ["match-1", "match-2"]
    assert [r["username"] for r in summary["results"]] == ["Enemy1", "Enemy2"]
    assert all(r["verify_only"] is True and r["demos_downloadable"] == 1 for r in summary["results"])
    assert not demo_dir.exists()
    assert not output_dir.exists()
    assert "never-leak" not in json.dumps(summary)


def test_run_roster_threads_custom_time_window(monkeypatch, tmp_path):
    class WindowClient:
        def discover(self, *, map_name, limit, target_steamid=None):
            return [PerfectWorldDemo("match-w1", "https://signed.invalid/w1.zip", map_name)]

        def build_download_headers(self):
            return {"X-PWA-Signature": "signed-header"}

    seen = []

    def fake_parse_with_ctx(path, steamid, window_start_s=0.0, window_end_s=None):
        seen.append(("parse", window_start_s, window_end_s))
        return (
            [{"side": "CT", "rtype": "Buy", "official_num": 1, "path": [], "grenades": []}],
            object(),
            {},
            [],
        )

    def fake_build(
        username, domain, steamid, map_name, rounds, cstats,
        window_start_s=0.0, window_end_s=None,
    ):
        seen.append(("build", window_start_s, window_end_s))
        return {
            "username": username,
            "domain": domain,
            "steamid": steamid,
            "map": map_name,
            "round_count": len(rounds),
            "combat_stats": cstats,
            "window_start_s": window_start_s,
            "window_end_s": window_end_s,
            "window_s": round(window_end_s - window_start_s, 3),
            "rounds": rounds,
        }

    fake_combat = SimpleNamespace(
        parse_combat_stats_from_context=lambda *a, **kw: {"kd": 1.0, "awp_rounds": 0, "total_rounds": 1},
        aggregate_combat_stats=lambda items: {"kd": 1.0, "awp_rate": 0.0},
    )
    fake_maps = SimpleNamespace(load_map=lambda _m: {})
    fake_parse = SimpleNamespace(parse_demo_with_context=fake_parse_with_ctx)
    fake_player_json = SimpleNamespace(build=fake_build)
    monkeypatch.setattr(
        pipeline,
        "_load_cs_scout_modules",
        lambda: (fake_combat, fake_maps, fake_parse, fake_player_json),
    )

    output_dir = tmp_path / "output"
    summary = pipeline.run_roster(
        [PerfectWorldPlayer("1", "76561198111111111", "Enemy1")],
        "76561198000000000",
        "token-secret",
        "de_mirage",
        1,
        demo_dir=tmp_path / "demos",
        output_dir=output_dir,
        client=WindowClient(),
        downloader=lambda mid, url, dest, headers, require_public_dns=True: [str(tmp_path / f"{mid}.dem")],
        require_public_dns=False,
        parse_workers=1,
        window_start_s=15,
        window_end_s=45,
    )

    assert seen == [("parse", 15.0, 45.0), ("build", 15.0, 45.0)]
    assert summary["window_start_s"] == 15.0
    assert summary["window_end_s"] == 45.0
    player_doc = json.loads((output_dir / "player_pwa_76561198111111111.json").read_text(encoding="utf-8"))
    assert player_doc["window_start_s"] == 15.0
    assert player_doc["window_end_s"] == 45.0

    with pytest.raises(ValueError):
        pipeline.run_roster(
            [PerfectWorldPlayer("1", "76561198111111111", "Enemy1")],
            "76561198000000000",
            "token-secret",
            "de_mirage",
            1,
            window_start_s=50,
            window_end_s=20,
        )


def test_frozen_root_resolution(monkeypatch, tmp_path):
    import importlib
    import sys

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    try:
        reloaded = importlib.reload(pipeline)
        assert reloaded.ROOT == tmp_path
        assert reloaded.SERVER_DIR == tmp_path / "server"
    finally:
        monkeypatch.undo()
        importlib.reload(pipeline)


def test_run_roster_emits_per_player_progress_cb_steps(monkeypatch, tmp_path):
    fake_combat = SimpleNamespace(
        parse_combat_stats=lambda path, steamid: {
            "kills": 1, "deaths": 1, "awp_rounds": 0, "total_rounds": 1,
        },
        aggregate_combat_stats=lambda stats: {"kd": 1.0, "awp_rate": 0.0},
    )
    fake_maps = SimpleNamespace(load_map=lambda map_name: {"name": map_name})
    fake_parse = SimpleNamespace(
        parse_demo=lambda path, steamid: [
            {"official_num": 1, "side": "CT", "rtype": "Buy", "path": [], "grenades": []}
        ]
    )
    fake_player_json = SimpleNamespace(
        build=lambda username, domain, steamid, map_name, rounds, combat: {
            "username": username,
            "domain": domain,
            "steamid": steamid,
            "map": map_name,
            "combat_stats": combat,
            "round_count": len(rounds),
            "rounds": rounds,
        }
    )
    monkeypatch.setattr(
        pipeline,
        "_load_cs_scout_modules",
        lambda: (fake_combat, fake_maps, fake_parse, fake_player_json),
    )

    class ProgressClient:
        def discover(self, *, map_name, limit, target_steamid):
            if target_steamid == "76561198222222222":
                return []
            return [
                PerfectWorldDemo("m1", "https://example.test/m1.zip", map_name)
            ]

        def build_download_headers(self):
            return {"X-PWA-Signature": "sig"}

    def downloader_with_bytes(match_id, demo_url, destination, *, progress_cb=None, **kwargs):
        if progress_cb is not None:
            progress_cb(50, 100)
            progress_cb(100, 100)
        path = Path(destination) / f"{match_id}.dem"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"PBDEMS2")
        return [str(path)]

    events = []
    status_messages = []
    summary = pipeline.run_roster(
        [
            PerfectWorldPlayer("1", "76561198111111111", "Alpha"),
            PerfectWorldPlayer("2", "76561198222222222", "EmptyPlayer"),
        ],
        "76561198000000000",
        "token-secret",
        "de_mirage",
        1,
        demo_dir=tmp_path / "demos",
        output_dir=tmp_path / "output",
        client=ProgressClient(),
        downloader=downloader_with_bytes,
        require_public_dns=False,
        progress=status_messages.append,
        progress_cb=lambda idx, total, name, step, msg: events.append(
            (idx, total, name, step, msg)
        ),
        parse_workers=1,
    )

    assert len(summary["results"]) == 1
    assert len(summary["failed"]) == 1
    assert status_messages  # legacy progress callback remains active

    alpha_events = [(step, msg) for idx, total, name, step, msg in events if idx == 0]
    assert all(total == 2 and name == "Alpha" for idx, total, name, _, _ in events if idx == 0)
    assert alpha_events[0] == (1, "正在查询对局列表…")
    assert any(step == 3 and "50%" in msg for step, msg in alpha_events)
    assert any(step == 3 and "1/1" in msg for step, msg in alpha_events)
    assert (4, "解析 Demo 1/1…") in alpha_events
    assert (5, "生成回放数据…") in alpha_events
    assert alpha_events[-1] == (6, "完成")

    empty_events = [(step, msg) for idx, _total, name, step, msg in events if idx == 1]
    assert empty_events[0] == (1, "正在查询对局列表…")
    assert empty_events[-1] == (6, "失败")


def test_roster_pipeline_shares_multi_target_parse_for_shared_match(tmp_path, monkeypatch):
    multi_calls = []
    combat_multi_calls = []

    def fake_parse_multi(dem_file, steamids, window_start_s=0.0, window_end_s=None):
        multi_calls.append((dem_file, tuple(steamids)))
        return (
            {
                str(sid): [
                    {"official_num": 1, "side": "CT", "rtype": "Buy", "path": [], "grenades": []}
                ]
                for sid in steamids
            },
            object(),
            {},
            {str(sid): [] for sid in steamids},
        )

    def fake_combat_multi(parser, events, steamids, classified_by):
        combat_multi_calls.append(tuple(steamids))
        return {
            str(sid): {"kd": 1.25, "awp_rounds": 1, "total_rounds": 2}
            for sid in steamids
        }

    fake_combat = SimpleNamespace(
        parse_combat_stats_multi=fake_combat_multi,
        aggregate_combat_stats=lambda stats: {"kd": 1.25, "awp_rate": 50.0},
    )
    fake_maps = SimpleNamespace(load_map=lambda map_name: {"name": map_name})
    fake_parse = SimpleNamespace(parse_demo_multi=fake_parse_multi)
    fake_player_json = SimpleNamespace(
        build=lambda username, domain, steamid, map_name, rounds, combat: {
            "username": username,
            "domain": domain,
            "steamid": steamid,
            "map": map_name,
            "combat_stats": combat,
            "round_count": len(rounds),
            "rounds": rounds,
        }
    )
    monkeypatch.setattr(
        pipeline,
        "_load_cs_scout_modules",
        lambda: (fake_combat, fake_maps, fake_parse, fake_player_json),
    )

    class SharedClient:
        def discover(self, *, map_name, limit, target_steamid):
            return [
                PerfectWorldDemo("shared-m1", "https://example.test/shared.zip", map_name)
            ]

        def build_download_headers(self):
            return {"X-PWA-Signature": "sig"}

    def downloader(match_id, demo_url, destination, **kwargs):
        path = Path(destination) / f"{match_id}.dem"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"PBDEMS2")
        return [str(path)]

    summary = pipeline.run_roster(
        [
            PerfectWorldPlayer("1", "76561198111111111", "Alpha"),
            PerfectWorldPlayer("2", "76561198222222222", "Bravo"),
        ],
        "76561198000000000",
        "token-secret",
        "de_mirage",
        1,
        demo_dir=tmp_path / "demos",
        output_dir=tmp_path / "output",
        client=SharedClient(),
        downloader=downloader,
        require_public_dns=False,
        parse_workers=1,
    )

    assert len(multi_calls) == 1
    assert set(multi_calls[0][1]) == {"76561198111111111", "76561198222222222"}
    assert len(combat_multi_calls) == 1
    assert [r["username"] for r in summary["results"]] == ["Alpha", "Bravo"]


def test_parse_demo_group_worker_catches_non_exit_base_exception(monkeypatch):
    class _FakePanicException(BaseException):
        pass

    def panicking_multi(*_args, **_kwargs):
        raise _FakePanicException("called unwrap on No module named 'polars'")

    def panicking_single(*_args, **_kwargs):
        raise _FakePanicException("called unwrap on No module named 'polars'")

    fake_parse = SimpleNamespace(
        parse_demo_multi=panicking_multi,
        parse_demo_with_context=panicking_single,
    )
    fake_combat = SimpleNamespace(
        parse_combat_stats_multi=lambda *_a, **_kw: {},
        parse_combat_stats_from_context=lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        pipeline,
        "_load_cs_scout_modules",
        lambda: (fake_combat, SimpleNamespace(), fake_parse, SimpleNamespace()),
    )

    multi_entries = pipeline._parse_demo_group_worker(
        "shared.dem",
        ((0, "76561198111111111", 0, 0), (1, "76561198222222222", 0, 0)),
    )
    assert len(multi_entries) == 2
    assert all(entry["records"] == [] and entry["combat_stats"] is None for entry in multi_entries)

    single_entries = pipeline._parse_demo_group_worker(
        "single.dem",
        ((0, "76561198111111111", 0, 0),),
    )
    assert len(single_entries) == 1
    assert single_entries[0]["records"] == []
    assert single_entries[0]["combat_stats"] is None
