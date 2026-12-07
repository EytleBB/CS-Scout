import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import player_json, maps, config, json

def test_build_schema(tmp_path, monkeypatch):
    d = tmp_path / "maps" / "de_mirage"; d.mkdir(parents=True)
    (d / "radar.png").write_bytes(b"x")
    (d / "meta.json").write_text(json.dumps({"transform":{"pos_x":-3230.0,"pos_y":1713.0,"scale":5.0}}))
    monkeypatch.setattr(config, "MAPS_DIR", str(tmp_path / "maps"))
    rounds = [{"side":"CT","rtype":"Buy","official_num":3,
               "path":[[0.0,-1.0,2.0]],
               "grenades":[{"type":"smoke","throw_t":1.0,"land_t":2.0,
                            "arc":[[1.0,0.0,0.0]],"land":[0.0,0.0],"expire_t":20.0}]},
              {"side":"T","rtype":None,"official_num":4,
               "path":[],"grenades":[]}]
    out = player_json.build("Neo","0705abc","765","de_mirage",rounds,{"kd":1.2,"awp_rate":40.0})
    assert out["map"] == "de_mirage"
    assert out["transform"]["scale"] == 5.0
    assert out["radar"] == "/maps/de_mirage/radar.png"
    assert out["combat_stats"]["kd"] == 1.2
    assert out["round_count"] == 1
    r0 = out["rounds"][0]
    assert r0["side"]=="CT" and r0["rtype"]=="Buy" and r0["round_id"]==3
    assert r0["grenades"][0]["type"]=="smoke"
    assert out["window_start_s"] == 0.0
    assert out["window_end_s"] == 20.0
    assert out["window_s"] == 20.0


def test_build_custom_time_window_and_death_pos(tmp_path, monkeypatch):
    d = tmp_path / "maps" / "de_mirage"
    d.mkdir(parents=True)
    (d / "radar.png").write_bytes(b"x")
    (d / "meta.json").write_text(
        json.dumps({"transform": {"pos_x": -3230.0, "pos_y": 1713.0, "scale": 5.0}})
    )
    monkeypatch.setattr(config, "MAPS_DIR", str(tmp_path / "maps"))
    rounds = [{
        "side": "CT",
        "rtype": "Buy",
        "official_num": 5,
        "path": [[15.0, 10.0, 20.0]],
        "grenades": [],
        "death_t": 12.0,
        "death_pos": [10.0, 20.0],
    }]
    out = player_json.build(
        "Neo", "0705abc", "765", "de_mirage", rounds, {"kd": 1.0, "awp_rate": 0.0},
        window_start_s=15, window_end_s=45,
    )
    assert out["window_start_s"] == 15.0
    assert out["window_end_s"] == 45.0
    assert out["window_s"] == 30.0
    assert out["rounds"][0]["death_pos"] == [10.0, 20.0]
