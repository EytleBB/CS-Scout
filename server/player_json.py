"""Assemble per-player JSON from parsed rounds + combat stats."""
import config
import maps


def build(
    username,
    domain,
    steamid,
    map_name,
    rounds,
    combat,
    window_start_s=0.0,
    window_end_s=None,
):
    start_s, end_s = config.normalize_time_window(window_start_s, window_end_s)
    m = maps.load_map(map_name)
    out_rounds = []
    for r in rounds:
        # parse_demo already excludes dropped economy rounds.  Keep this final
        # guard so callers cannot accidentally publish a side-only/None round.
        if r.get("side") not in {"CT", "T"} or r.get("rtype") not in {"Pistol", "Buy"}:
            continue
        entry = {
            "side": r["side"], "rtype": r["rtype"], "round_id": r["official_num"],
            "path": r["path"], "grenades": r["grenades"],
            "death_t": r.get("death_t"),
        }
        if r.get("death_pos") is not None:
            entry["death_pos"] = r["death_pos"]
        out_rounds.append(entry)
    return {
        "username": username, "domain": domain, "steamid": str(steamid),
        "map": map_name, "transform": m["transform"], "radar": m["radar_rel"],
        "combat_stats": combat or {"kd": 0.0, "awp_rate": 0.0},
        "window_start_s": float(start_s),
        "window_end_s": float(end_s),
        "window_s": round(float(end_s - start_s), 3),
        "demos_found": 0,   # filled by pipeline
        "round_count": len(out_rounds),
        "rounds": out_rounds,
    }
