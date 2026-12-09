import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import combat
import config
import parse


def _round(number, freeze_tick):
    return {
        "official_num": number,
        "fe_tick": freeze_tick,
        "end_tick": freeze_tick + 64,
    }


class ClassificationParser:
    def parse_ticks(self, fields, ticks):
        return pd.DataFrame([
            # Pistols are kept even below the equipment floor.
            {"tick": 100, "steamid": 765, "team_name": "CT",
             "current_equip_value": 0},
            {"tick": 100, "steamid": 999, "team_name": "CT",
             "current_equip_value": 9999},
            # Personal value, rather than team average, controls Buy.
            {"tick": 200, "steamid": 765, "team_name": "CT",
             "current_equip_value": 2000},
            {"tick": 200, "steamid": 999, "team_name": "CT",
             "current_equip_value": 0},
            {"tick": 300, "steamid": 765, "team_name": "CT",
             "current_equip_value": 1999},
            {"tick": 300, "steamid": 999, "team_name": "CT",
             "current_equip_value": 9999},
            # Tick 400 is intentionally missing.  It must not reset the half.
            {"tick": 500, "steamid": 765, "team_name": "CT",
             "current_equip_value": "2500"},
            {"tick": 600, "steamid": 765, "team_name": "TERRORIST",
             "current_equip_value": 0},
            {"tick": 700, "steamid": 765, "team_name": "TERRORIST",
             "current_equip_value": "3000"},
            {"tick": 800, "steamid": 765, "team_name": "CT",
             "current_equip_value": None},
        ])


def test_classify_uses_personal_equipment_and_side_segments():
    rounds = [_round(number, number * 100) for number in range(1, 9)]

    result = parse.classify_rounds(ClassificationParser(), rounds, {765})

    assert [r["side"] for r in result] == [
        "CT", "CT", "CT", None, "CT", "T", "T", "CT"]
    assert [r["rtype"] for r in result] == [
        "Pistol", "Buy", None, None, "Buy", "Pistol", "Buy", "Pistol"]


class ReplayParser:
    def __init__(self):
        self.position_ticks = None

    def parse_ticks(self, fields, ticks):
        self.position_ticks = list(ticks)
        return pd.DataFrame([
            {"tick": 0, "steamid": "765", "X": 10.0, "Y": 20.0},
            {"tick": 8, "steamid": "765", "X": 11.0, "Y": 21.0},
            {"tick": 16, "steamid": "765", "X": np.nan, "Y": 22.0},
        ])

    def parse_grenades(self):
        return pd.DataFrame([
            {"tick": 0, "steamid": "765",
             "grenade_type": "CSmokeGrenadeProjectile",
             "grenade_entity_id": 1, "x": 0.0, "y": 0.0},
            {"tick": 8, "steamid": "765",
             "grenade_type": "CSmokeGrenadeProjectile",
             "grenade_entity_id": 1, "x": 4.0, "y": 0.0},
            {"tick": 100, "steamid": "765",
             "grenade_type": "CFlashbangProjectile",
             "grenade_entity_id": 2, "x": 0.0, "y": 0.0},
        ])


def test_replay_parsers_exclude_dropped_rounds():
    classified = [
        {**_round(1, 0), "side": "CT", "rtype": "Buy"},
        {**_round(2, 100), "side": "CT", "rtype": None},
        {**_round(3, 200), "side": None, "rtype": "Buy"},
    ]
    parser = ReplayParser()

    positions = parse.parse_positions(parser, classified, "765")
    grenades = parse.parse_grenades_for_rounds(parser, classified, "765")
    deaths = parse.parse_deaths_for_rounds(
        {"player_death": pd.DataFrame([
            {"tick": 8, "user_steamid": "765"},
            {"tick": 108, "user_steamid": "765"},
        ])},
        classified,
        "765",
    )

    assert all(tick < 64 for tick in parser.position_ticks)
    assert positions == [{
        "official_num": 1,
        "side": "CT",
        "rtype": "Buy",
        "path": [[0.0, 10.0, 20.0], [0.125, 11.0, 21.0]],
    }]
    assert set(grenades) == {1}
    assert len(grenades[1]) == 1
    assert deaths == {1: 0.125}


class CombatParser:
    def parse_events(self, names, other):
        return {
            "round_announce_match_start": pd.DataFrame([{"tick": 50}]),
            "round_freeze_end": pd.DataFrame([
                {"tick": 100}, {"tick": 2000}, {"tick": 4000}]),
            "round_end": pd.DataFrame([
                {"tick": 1900}, {"tick": 3900}, {"tick": 5900}]),
            "player_death": pd.DataFrame(),
        }

    def parse_ticks(self, fields, ticks):
        if "kills_total" in fields:
            return pd.DataFrame([{
                "tick": 5900, "steamid": "765",
                "kills_total": 6, "deaths_total": 4,
            }])
        if "current_equip_value" in fields:
            return pd.DataFrame([
                {"tick": 100, "steamid": "765", "team_name": "CT",
                 "current_equip_value": 0},
                {"tick": 2000, "steamid": "765", "team_name": "CT",
                 "current_equip_value": 500},
                {"tick": 4000, "steamid": "765", "team_name": "TERRORIST",
                 "current_equip_value": 0},
            ])
        if "inventory" in fields:
            return pd.DataFrame([
                {"tick": 100, "steamid": "765", "inventory": ["USP-S"]},
                # AWP is held only in the dropped-economy round.  That round
                # still belongs in both the numerator and denominator.  It is
                # first seen 21 seconds after freeze_end, beyond replay time.
                {"tick": 3344, "steamid": "765",
                 "inventory": np.array(["AWP"])},
                {"tick": 3352, "steamid": "765", "inventory": ["AWP"]},
                {"tick": 4000, "steamid": "765", "inventory": ["Glock-18"]},
                {"tick": 3344, "steamid": "999", "inventory": ["AWP"]},
            ])
        raise AssertionError(f"unexpected fields: {fields}")


def test_parse_combat_counts_awp_hold_across_all_played_rounds(monkeypatch):
    monkeypatch.setattr(combat, "DemoParser", lambda path: CombatParser())

    stats = combat.parse_combat_stats("fake.dem", "765")

    assert stats == {"kd": 1.5, "awp_rounds": 1, "total_rounds": 3}


def test_runtime_window_remains_the_deliberate_20_second_contract():
    assert config.WINDOW_S == 20
    assert config.WINDOW_START_DEFAULT_S == 0
    assert config.WINDOW_END_DEFAULT_S == 20
    assert config.WINDOW_MAX_S == 115
    assert config.WINDOW_MIN_SPAN_S == 1


def test_normalize_time_window_defaults_valid_and_invalid():
    import pytest

    assert config.normalize_time_window() == (0.0, 20.0)
    assert config.normalize_time_window(0, 45) == (0.0, 45.0)
    assert config.normalize_time_window(15, 45) == (15.0, 45.0)
    assert config.normalize_time_window(0, 115) == (0.0, 115.0)
    assert config.normalize_time_window(10.5, 11.5) == (10.5, 11.5)

    for bad_args in (
        (True, 20),
        (0, False),
        ("abc", 20),
        (0, "xyz"),
        (float("nan"), 20),
        (0, float("inf")),
        (-1, 20),
        (0, 116),
        (20, 20),
        (25, 20),
        (10.0, 10.5),
    ):
        with pytest.raises(ValueError):
            config.normalize_time_window(*bad_args)


def test_local_demo_config_constants_and_bounded_int_env(monkeypatch):
    assert os.path.normcase(config.LOCAL_DEMO_DIR) != os.path.normcase(config.DEMO_DIR)
    assert config.LOCAL_DEMO_MAX_FILES == 0
    assert config.LOCAL_DEMO_MAX_FILE_BYTES == 1024 * 1024 * 1024
    assert config.LOCAL_DEMO_MAX_TOTAL_BYTES == 0
    assert config.LOCAL_DEMO_SESSION_TTL_SECONDS == 24 * 3600

    monkeypatch.setenv("CS_SCOUT_TEST_BOUNDED", "999")
    assert config._bounded_int_env("CS_SCOUT_TEST_BOUNDED", 10, min_value=1, max_value=50) == 50
    assert config._bounded_int_env("CS_SCOUT_TEST_BOUNDED", 0, min_value=0, max_value=None) == 999
    monkeypatch.setenv("CS_SCOUT_TEST_BOUNDED", "0")
    assert config._bounded_int_env("CS_SCOUT_TEST_BOUNDED", 10, min_value=1, max_value=50) == 1
    assert config._bounded_int_env("CS_SCOUT_TEST_BOUNDED", 10, min_value=0, max_value=None) == 0
    monkeypatch.setenv("CS_SCOUT_TEST_BOUNDED", "-5")
    assert config._bounded_int_env("CS_SCOUT_TEST_BOUNDED", 10, min_value=0, max_value=None) == 0
    monkeypatch.setenv("CS_SCOUT_TEST_BOUNDED", "not-an-int")
    assert config._bounded_int_env("CS_SCOUT_TEST_BOUNDED", 10, min_value=1, max_value=50) == 10


def test_parse_positions_custom_window_and_short_round_skip():
    class WindowPosParser:
        def __init__(self):
            self.ticks_seen = None

        def parse_ticks(self, fields, ticks):
            self.ticks_seen = list(ticks)
            return pd.DataFrame([
                {"tick": t, "steamid": "765", "X": float(t), "Y": 5.0}
                for t in ticks
            ])

    # Round 1: 50s long (0..3200); Round 2: ends at 10s (5000..5640) -> skipped for [15, 45].
    classified = [
        {"official_num": 1, "fe_tick": 0, "end_tick": 3200, "side": "CT", "rtype": "Buy"},
        {"official_num": 2, "fe_tick": 5000, "end_tick": 5640, "side": "CT", "rtype": "Buy"},
    ]
    parser = WindowPosParser()
    out = parse.parse_positions(
        parser, classified, "765", window_start_s=15, window_end_s=45
    )

    assert len(out) == 1
    assert out[0]["official_num"] == 1
    # 15s = tick 960, 45s = tick 2880 (step 8)
    assert parser.ticks_seen[0] == 960
    assert parser.ticks_seen[-1] == 2872
    ts = [pt[0] for pt in out[0]["path"]]
    assert ts[0] == 15.0 and ts[-1] < 45.0


def test_grenades_custom_window_preserves_pre_window_throw_overlapping_window():
    classified = [
        {"official_num": 1, "fe_tick": 0, "end_tick": 3200, "side": "T", "rtype": "Buy"},
    ]
    # Entity 1: smoke thrown at 10s (tick 640), lands at 12s (tick 768), lingers to 25s (tick 1600).
    # True land_t=12.0, expire_t=30.0 -> overlaps [15, 45] and must be kept with exact land_t=12.0!
    # Entity 2: flash thrown at 4s (tick 256), lands at 5.5s (tick 352), expire_t=6.0 -> dropped!
    # Entity 3: molotov thrown at 14s (tick 896), lands at 16s (tick 1024), expire_t=23.0 -> kept with full arc!
    frame = pd.DataFrame([
        {"tick": 640, "steamid": "765", "grenade_type": "CSmokeGrenadeProjectile", "grenade_entity_id": 1, "x": 0.0, "y": 0.0},
        {"tick": 768, "steamid": "765", "grenade_type": "CSmokeGrenadeProjectile", "grenade_entity_id": 1, "x": 100.0, "y": 0.0},
        {"tick": 1024, "steamid": "765", "grenade_type": "CSmokeGrenadeProjectile", "grenade_entity_id": 1, "x": 100.0, "y": 0.0},
        {"tick": 1600, "steamid": "765", "grenade_type": "CSmokeGrenadeProjectile", "grenade_entity_id": 1, "x": 100.0, "y": 0.0},
        {"tick": 256, "steamid": "765", "grenade_type": "CFlashbangProjectile", "grenade_entity_id": 2, "x": 0.0, "y": 0.0},
        {"tick": 352, "steamid": "765", "grenade_type": "CFlashbangProjectile", "grenade_entity_id": 2, "x": 50.0, "y": 0.0},
        {"tick": 896, "steamid": "765", "grenade_type": "CMolotovProjectile", "grenade_entity_id": 3, "x": 10.0, "y": 10.0},
        {"tick": 1024, "steamid": "765", "grenade_type": "CMolotovProjectile", "grenade_entity_id": 3, "x": 80.0, "y": 10.0},
    ])

    result = parse.grenades_from_frame(
        frame, classified, "765", window_start_s=15, window_end_s=45
    )
    by_type = {item["type"]: item for item in result[1]}
    assert set(by_type) == {"smoke", "molotov"}
    assert by_type["smoke"]["throw_t"] == 10.0
    assert by_type["smoke"]["land_t"] == 12.0
    assert by_type["smoke"]["expire_t"] == 30.0
    assert by_type["molotov"]["throw_t"] == 14.0
    assert by_type["molotov"]["land_t"] == 16.0
    assert by_type["molotov"]["expire_t"] == 23.0


def test_parse_demo_and_multi_record_pre_window_death_and_death_pos(monkeypatch):
    import types

    class PreWindowDeathParser:
        def parse_events(self, names, other):
            return {
                "round_announce_match_start": pd.DataFrame([{"tick": 0}]),
                "round_freeze_end": pd.DataFrame([{"tick": 0}]),
                "round_end": pd.DataFrame([{"tick": 3200}]),
                # Target 765 died at 12s (tick 768) BEFORE window [20, 45];
                # target 888 died at 25s (tick 1600) INSIDE window [20, 45].
                "player_death": pd.DataFrame([
                    {"tick": 768, "user_steamid": "765"},
                    {"tick": 1600, "user_steamid": "888"},
                ]),
            }

        def parse_ticks(self, fields, ticks):
            if "current_equip_value" in fields:
                return pd.DataFrame([
                    {"tick": 0, "steamid": "765", "team_name": "CT", "current_equip_value": 4000},
                    {"tick": 0, "steamid": "888", "team_name": "CT", "current_equip_value": 4000},
                ])
            rows = []
            for t in ticks:
                if t == 768:
                    rows.append({"tick": 768, "steamid": "765", "X": 123.44, "Y": -56.78})
                elif t >= 1280:
                    # Frozen corpse ticks for 765 + live ticks for 888
                    rows.append({"tick": t, "steamid": "765", "X": 123.44, "Y": -56.78})
                    rows.append({"tick": t, "steamid": "888", "X": 200.0, "Y": 300.0})
            return pd.DataFrame(rows)

        def parse_grenades(self):
            return pd.DataFrame(columns=["tick", "steamid", "grenade_type", "grenade_entity_id", "x", "y"])

    fake_mod = types.ModuleType("demoparser2")
    fake_mod.DemoParser = lambda _path: PreWindowDeathParser()
    monkeypatch.setitem(sys.modules, "demoparser2", fake_mod)

    single_records, _p, _e, _c = parse.parse_demo_with_context(
        "fake.dem", "765", window_start_s=20, window_end_s=45
    )
    assert len(single_records) == 1
    assert single_records[0]["death_t"] == 12.0
    assert single_records[0]["death_pos"] == [123.4, -56.8]

    multi_records, _p2, _e2, _c2 = parse.parse_demo_multi(
        "fake.dem", ["765", "888"], window_start_s=20, window_end_s=45
    )
    assert multi_records["765"][0]["death_t"] == 12.0
    assert multi_records["765"][0]["death_pos"] == [123.4, -56.8]
    assert multi_records["888"][0]["death_t"] == 25.0
    assert "death_pos" not in multi_records["888"][0]


def test_config_frozen_bundle_root_and_version_resolution(monkeypatch, tmp_path):
    import importlib
    from pathlib import Path

    assert config.APP_VERSION == "2.5.0-alpha.6"
    assert config.IS_FROZEN is False
    assert config.BUNDLE_ROOT == Path(config.__file__).resolve().parent.parent

    meipass = tmp_path / "_internal"
    (meipass / "server" / "data").mkdir(parents=True)
    (meipass / "VERSION").write_text("2.5.0-alpha.6\n", encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    reloaded = importlib.reload(config)
    try:
        assert reloaded.IS_FROZEN is True
        assert reloaded.BUNDLE_ROOT == meipass
        assert Path(reloaded.BASE_DIR) == meipass / "server"
        assert Path(reloaded.DATA_DIR) == meipass / "server" / "data"
        assert reloaded.APP_VERSION == "2.5.0-alpha.6"

        # Missing VERSION falls back cleanly to 2.5.0-alpha.6
        (meipass / "VERSION").unlink()
        assert reloaded._load_app_version() == "2.5.0-alpha.6"
    finally:
        monkeypatch.undo()
        importlib.reload(config)
