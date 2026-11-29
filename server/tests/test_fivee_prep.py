"""Unit tests for 5E pre-match aggregation and prep-panel assembly."""

from __future__ import annotations

import json

import fivee_prep


def _uuid(index: int) -> str:
    return f"11111111-2222-3333-4444-{index:012d}"


def _sample_roster():
    return [_uuid(i) for i in range(1, 11)]


def _user_info_payload(uuids):
    return {
        "kind": "user_info",
        "request_body": {"uuids": uuids},
        "response_body": {
            "code": 0,
            "msg": "success",
            "data": {
                uid: {
                    "uuid": uid,
                    "username": f"Player{idx}",
                    "domain": f"player-{idx}",
                    "steam_id": f"7656119800000{idx:04d}",
                    "avatar_url": f"avatar/p{idx}.png",
                    "csgo_elo_9": 1700 + idx * 10,
                    "csgo_elo": 500,
                    "csgo_rating": 0,
                    "csgo_match_count_9": 20 + idx,
                    "special_data": json.dumps({
                        "csgo_level_id_9": {
                            "rating": f"{0.95 + idx * 0.02:.2f}",
                            "rws": f"{9.5 + idx * 0.2:.2f}",
                            "adr": f"{72.0 + idx * 1.5:.2f}",
                            "level_id": "11",
                        }
                    }),
                }
                for idx, uid in enumerate(uuids, 1)
            },
        },
        "captured_at": 1000.0,
    }


def _elo_payload(uuids, *, mode=9):
    return {
        "kind": "elo_info_batch",
        "request_body": {"user": uuids, "match_mode": [mode]},
        "response_body": {
            "code": 0,
            "data": {
                uid: {
                    "modes": {
                        str(mode): {
                            "uid": 10000 + idx,
                            "elo": 1800.4 + idx * 10,
                            "matchTotal": 30 + idx,
                            "rank": 5000 - idx * 100,
                            "season": "2026s3",
                            "specialData": json.dumps({
                                "match_data": [
                                    {"is_win": 1, "match_id": f"g161-{idx}-1", "change_elo": 24.5},
                                    {"is_win": -1, "match_id": f"g161-{idx}-2", "change_elo": -21.0},
                                    {"is_win": 1, "match_id": f"g161-{idx}-3", "change_elo": 26.2},
                                    {"is_win": 0, "match_id": "", "change_elo": 0},
                                ]
                            }),
                        }
                    }
                }
                for idx, uid in enumerate(uuids, 1)
            },
        },
        "captured_at": 1001.0,
    }


def _map_ext_payload(uuids, *, map_name="de_mirage", total="12", wins="7", extra_maps=False):
    def entry(idx):
        maps_dict = {
            map_name: {
                "matchTotal": total,
                "winTotal": wins,
                "perWin": 0.58,
                "recentPerWin": 0.6,
                "rating": 1.05 + idx * 0.01,
                "adr": 78.5 + idx,
                "rws": 10.2 + idx * 0.1,
            }
        }
        if extra_maps:
            maps_dict["de_dust2"] = {
                "matchTotal": "40",
                "winTotal": "20",
                "perWin": 0.5,
                "rating": 1.0,
                "adr": 75.0,
                "rws": 9.5,
            }
        return maps_dict

    return {
        "kind": "map_ext_batch",
        "request_body": {"uuids": uuids},
        "response_body": {
            "code": 0,
            "data": {uid: entry(idx) for idx, uid in enumerate(uuids, 1)},
        },
        "captured_at": 1002.0,
    }


def test_aggregator_emits_fallback_match_and_allows_rematch_after_ttl():
    uuids = _sample_roster()
    agg = fivee_prep.FiveEMatchAggregator(bucket_window_s=60.0, dedup_ttl_s=30.0)

    assert agg.ingest_capture(_user_info_payload(uuids), now=1000.0) is None
    candidate = agg.ingest_capture(_elo_payload(uuids), now=1001.0)
    assert candidate is not None
    assert candidate["source"] == "cdp_capture"
    assert candidate["team_1"] == uuids[:5]
    assert candidate["team_2"] == uuids[5:]
    assert candidate["match_id"].startswith("cdp_")

    # Within dedup TTL the same 10-UUID set must not emit again.
    assert agg.ingest_capture(_user_info_payload(uuids), now=1010.0) is None
    assert agg.ingest_capture(_map_ext_payload(uuids), now=1011.0) is None

    # After dedup TTL expires (rematch with same 10 players), emit again.
    assert agg.ingest_capture(_user_info_payload(uuids), now=1040.0) is None
    rematch = agg.ingest_capture(_elo_payload(uuids), now=1041.0)
    assert rematch is not None
    assert rematch["match_id"] != candidate["match_id"]


def test_aggregator_skips_fallback_emit_when_active_roster_matches():
    uuids = _sample_roster()
    agg = fivee_prep.FiveEMatchAggregator()

    assert agg.ingest_capture(_user_info_payload(uuids), active_roster=uuids, now=1000.0) is None
    assert agg.ingest_capture(_elo_payload(uuids), active_roster=uuids, now=1001.0) is None
    # Stats are still cached for the active roster.
    assert agg.has_batch_stats_for(uuids, now=1002.0) == (True, False)


def test_build_prep_panel_merges_all_sources_parties_and_genuine_kd():
    uuids = _sample_roster()
    agg = fivee_prep.FiveEMatchAggregator()
    agg.ingest_capture(_user_info_payload(uuids), now=1000.0)
    agg.ingest_capture(_elo_payload(uuids), now=1001.0)
    agg.ingest_capture(_map_ext_payload(uuids, map_name="de_mirage", total="2", wins="1"), now=1002.0)

    # Genuine recent match rows populate K/D, KPR, headshot%, first-kill%.
    agg.ingest_recent_matches(
        uuids[0],
        [
            {"kill": "22", "death": "16", "round_total": "24", "per_headshot": "0.50", "first_kill": "4", "is_win": "1"},
            {"kill": "18", "death": "16", "round_total": "24", "per_headshot": "0.40", "first_kill": "2", "is_win": "0"},
        ],
        now=1003.0,
    )

    team_1 = [
        {"uuid": uid, "username": f"Player{i}", "steamid": f"7656119800000{i:04d}", "domain": f"player-{i}"}
        for i, uid in enumerate(uuids[:5], 1)
    ]
    team_2 = [
        {"uuid": uid, "username": f"Player{i}", "steamid": f"7656119800000{i:04d}", "domain": f"player-{i}"}
        for i, uid in enumerate(uuids[5:], 6)
    ]

    panel = agg.build_prep_panel(
        match_id="g161-live",
        map_name="de_mirage",
        team_1=team_1,
        team_2=team_2,
        own_team="t1",
        team_1_rooms=[uuids[:2], uuids[2:5]],
        team_2_rooms=[uuids[5:10]],
        fresh=True,
        allowed_maps=["de_mirage", "de_dust2"],
        now=1005.0,
    )

    assert panel["available"] is True
    assert panel["source"] == "fivee"
    assert panel["map"] == "de_mirage"
    assert panel["own_side"] == 1
    assert panel["stats_coverage"] == {"with_stats": 10, "total": 10}
    assert [team["label"] for team in panel["teams"]] == ["ours", "theirs"]

    p1 = panel["teams"][0]["players"][0]
    assert p1["nickname"] == "Player1"
    assert p1["steam_id"] == "76561198000000001"
    assert p1["avatar"] == "https://oss-arena.5eplay.com/avatar/p1.png"
    # ELO from elo_info_batch (1810.4 -> 1810) overrides user_info csgo_elo_9 (1710).
    assert p1["score"] == 1810
    assert p1["recent_rating"] == 0.97
    assert p1["season_rating"] == 1.06
    # 40 kills / 32 deaths = 1.25 K/D (genuine, never fabricated).
    assert p1["kd"] == 1.25
    assert p1["kills_per_round"] == 0.83
    assert p1["headshot_rate"] == 0.45
    assert p1["adpr"] == 79.5
    assert p1["we_avg"] == 10.3
    assert p1["map_total"] == 2
    assert p1["map_sample_low"] is True
    # Empty match_id placeholder was ignored -> 3 decided games (2W 1L -> 66.67%).
    assert p1["recent_results"] == ["win", "lose", "win"]
    assert round(p1["recent_win_rate"], 4) == round(2 / 3, 4)
    # Premade party marks from game_ctx rooms.
    assert p1["party"] == 1
    assert p1["party_size"] == 2
    assert panel["teams"][1]["players"][0]["party"] == 1
    assert panel["teams"][1]["players"][0]["party_size"] == 5

    # Players without recent_matches do NOT get a fabricated K/D.
    p2 = panel["teams"][0]["players"][1]
    assert p2["kd"] is None

    ours_agg = panel["teams"][0]["aggregates"]
    assert ours_agg["avg_kd"] == 1.25
    assert ours_agg["avg_rws"] is not None
    assert ours_agg["map_sample_low"] == 5


def test_build_prep_panel_degrades_cleanly_without_stats_and_unknown_own_side():
    uuids = _sample_roster()
    agg = fivee_prep.FiveEMatchAggregator()
    team_1 = [{"uuid": uid, "username": f"U{i}", "steamid": f"7656119800000{i:04d}", "domain": f"u{i}"} for i, uid in enumerate(uuids[:5], 1)]
    team_2 = [{"uuid": uid, "username": f"U{i}", "steamid": f"7656119800000{i:04d}", "domain": f"u{i}"} for i, uid in enumerate(uuids[5:], 6)]

    panel = agg.build_prep_panel(
        match_id="m1",
        map_name="",
        team_1=team_1,
        team_2=team_2,
        own_team=None,
        now=1000.0,
    )

    assert panel["available"] is True
    assert panel["own_side"] is None
    assert [t["label"] for t in panel["teams"]] == ["unknown", "unknown"]
    assert panel["stats_coverage"] == {"with_stats": 0, "total": 10}
    assert all(p["has_stats"] is False and p["kd"] is None for t in panel["teams"] for p in t["players"])


def test_single_map_inference_refuses_to_guess_across_multiple_maps():
    uuids = _sample_roster()
    agg = fivee_prep.FiveEMatchAggregator()
    agg.ingest_capture(_map_ext_payload(uuids, map_name="de_mirage", extra_maps=True), now=1000.0)
    team_1 = [{"uuid": uid, "username": f"U{i}", "steamid": f"7656119800000{i:04d}", "domain": f"u{i}"} for i, uid in enumerate(uuids[:5], 1)]
    team_2 = [{"uuid": uid, "username": f"U{i}", "steamid": f"7656119800000{i:04d}", "domain": f"u{i}"} for i, uid in enumerate(uuids[5:], 6)]

    panel = agg.build_prep_panel(
        match_id="m1", map_name="", team_1=team_1, team_2=team_2,
        allowed_maps=["de_mirage", "de_dust2"], now=1001.0,
    )
    assert panel["map"] is None
