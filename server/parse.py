"""Demo parsing for 2.0 replay: round table, side+economy classification,
position sampling, grenade extraction."""
import logging
import numpy as np
import pandas as pd
import config

log = logging.getLogger("parse")

_NON_CATCHABLE_BASE = (KeyboardInterrupt, SystemExit, GeneratorExit)

_PARSE_EVENTS = [
    "round_freeze_end",
    "round_announce_match_start",
    "round_end",
    "player_death",
    "item_pickup",
    "item_equip",
]

_COMBINED_TICK_FIELDS = [
    "steamid",
    "team_name",
    "current_equip_value",
    "X",
    "Y",
    "yaw",
    "kills_total",
    "deaths_total",
]


def _event_ticks(evts, event_name):
    """Return sorted, finite integer ticks for a required event."""
    if not hasattr(evts, "get"):
        log.warning("round table events are not a mapping")
        return None
    raw = evts.get(event_name)
    if raw is None:
        log.warning("round table is missing required event %s", event_name)
        return None
    try:
        df = raw if isinstance(raw, pd.DataFrame) else pd.DataFrame(raw)
    except (TypeError, ValueError) as exc:
        log.warning("invalid %s event table: %s", event_name, exc)
        return None
    if df.empty or "tick" not in df.columns:
        log.warning("%s has no usable tick column", event_name)
        return None

    ticks = pd.to_numeric(df["tick"], errors="coerce")
    max_tick = np.iinfo(np.int64).max
    ticks = ticks[np.isfinite(ticks) & (ticks >= 0) & (ticks <= max_tick)]
    if ticks.empty:
        log.warning("%s has no finite ticks", event_name)
        return None
    return ticks.astype("int64").sort_values().drop_duplicates().reset_index(drop=True)


def get_round_table(evts):
    match_ticks = _event_ticks(evts, "round_announce_match_start")
    fe_all = _event_ticks(evts, "round_freeze_end")
    re_all = _event_ticks(evts, "round_end")
    if match_ticks is None or fe_all is None or re_all is None:
        return []

    match_tick = int(match_ticks.iloc[0])
    real_fe = fe_all[fe_all >= match_tick].reset_index(drop=True)
    if real_fe.empty:
        log.warning("round table has no freeze-end event after match start")
        return []
    rounds = []
    for i, fe_tick in enumerate(real_fe):
        later = re_all[re_all > fe_tick]
        end_tick = int(later.iloc[0]) if not later.empty else int(fe_tick) + 115 * config.TICK_RATE
        rounds.append({"official_num": i + 1, "fe_tick": int(fe_tick), "end_tick": end_tick})
    return rounds

def classify_rounds(parser, rounds, target_sids):
    """Classify each round's side (for the target) and economy type.
    Pistol is the first round of each observed half-segment.  Other rounds are
    kept as Buy only when the target's own freeze-end equipment value reaches
    EQ_BUY_MIN.  Low-economy rounds retain their side but have rtype=None so
    they cannot disturb half tracking and downstream parsers can drop them.
    """
    if not rounds:
        return []
    fe_ticks = [r["fe_tick"] for r in rounds]
    df = parser.parse_ticks(["steamid", "team_name", "current_equip_value"], ticks=fe_ticks)
    return classify_rounds_from_frame(rounds, df, target_sids)


def classify_rounds_from_frame(rounds, df, target_sids):
    """Same classification as :func:`classify_rounds` from an existing frame.

    Sharing one freeze-end tick frame across several targets removes a full
    ``parse_ticks`` pass per extra player in the same demo.
    """
    if not rounds:
        return []
    target_sids = {str(sid) for sid in target_sids}
    if not isinstance(df, pd.DataFrame):
        df = pd.DataFrame(df)
    required = {"tick", "steamid", "team_name", "current_equip_value"}
    if df.empty or not required.issubset(df.columns):
        return [{**r, "side": None, "rtype": None} for r in rounds]
    fe_set = {int(r["fe_tick"]) for r in rounds}
    if "tick" in df.columns:
        df = df.loc[df["tick"].isin(fe_set)]
    if df.empty:
        return [{**r, "side": None, "rtype": None} for r in rounds]
    steamids = df["steamid"] if df["steamid"].dtype == object else df["steamid"].astype(str)
    df = df.loc[steamids.isin(target_sids)].copy()
    if df.empty:
        return [{**r, "side": None, "rtype": None} for r in rounds]
    df["steamid"] = df["steamid"].astype(str)
    grouped = {tick: g for tick, g in df.groupby("tick")}

    result = []
    prev_side = None
    for r in rounds:
        g = grouped.get(r["fe_tick"])
        if g is None or g.empty:
            result.append({**r, "side": None, "rtype": None})
            continue
        tgt = g[g["steamid"].isin(target_sids)]
        if tgt.empty:
            result.append({**r, "side": None, "rtype": None})
            continue
        team_name = str(tgt["team_name"].iloc[0]).upper()
        side = {"CT": "CT", "T": "T", "TERRORIST": "T"}.get(team_name)
        if side is None:
            result.append({**r, "side": None, "rtype": None})
            continue
        if side != prev_side:
            # The first valid target snapshot, and every later side flip, starts
            # a half-segment.  Missing snapshots do not invent extra pistols.
            rtype = "Pistol"
        else:
            personal_eq = pd.to_numeric(
                tgt["current_equip_value"].iloc[0], errors="coerce")
            rtype = (
                "Buy"
                if pd.notna(personal_eq) and personal_eq >= config.EQ_BUY_MIN
                else None
            )
        prev_side = side
        result.append({**r, "side": side, "rtype": rtype})
    return result


def _resolve_window(window_start_s=0.0, window_end_s=None):
    """Return validated (start_s, end_s, start_off_ticks, end_off_ticks)."""
    start_s, end_s = config.normalize_time_window(window_start_s, window_end_s)
    start_off = int(round(start_s * config.TICK_RATE))
    end_off = int(round(end_s * config.TICK_RATE))
    return start_s, end_s, start_off, end_off


def positions_from_frame(
    df, classified, target_steamid, window_start_s=0.0, window_end_s=None
):
    """Extract per-round position paths for one target from an existing tick frame."""
    sid = str(target_steamid)
    active = [r for r in classified if r.get("side") and r.get("rtype")]
    _start_s, _end_s, start_off, end_off = _resolve_window(
        window_start_s, window_end_s
    )
    if not active or df is None:
        return []
    if not isinstance(df, pd.DataFrame):
        df = pd.DataFrame(df)
    required = {"tick", "steamid", "X", "Y"}
    if df.empty or not required.issubset(df.columns):
        return []
    tick_round = {}
    for r in active:
        lo = r["fe_tick"] + start_off
        hi = min(r["fe_tick"] + end_off, r["end_tick"])
        if lo >= hi:
            continue
        for t in range(lo, hi, config.SAMPLE_EVERY):
            tick_round[t] = r["official_num"]
    if not tick_round:
        return []
    steamids = df["steamid"] if df["steamid"].dtype == object else df["steamid"].astype(str)
    mask = (steamids == sid) & df["tick"].isin(tick_round)
    sub = df.loc[mask]
    if sub.empty:
        return []
    xs = pd.to_numeric(sub["X"], errors="coerce")
    ys = pd.to_numeric(sub["Y"], errors="coerce")
    yaws = (
        pd.to_numeric(sub["yaw"], errors="coerce")
        if "yaw" in sub.columns
        else pd.Series(np.nan, index=sub.index)
    )
    valid = np.isfinite(xs) & np.isfinite(ys)
    if not valid.any():
        return []
    sub = pd.DataFrame({
        "tick": sub["tick"].loc[valid].to_numpy(),
        "X": xs.loc[valid].to_numpy(),
        "Y": ys.loc[valid].to_numpy(),
        "yaw": yaws.loc[valid].to_numpy(),
    })
    sub["official_num"] = sub["tick"].map(tick_round)
    fe_by_num = {r["official_num"]: r["fe_tick"] for r in active}
    meta_by_num = {r["official_num"]: r for r in active}
    out = []
    for num, grp in sub.groupby("official_num"):
        grp = grp.sort_values("tick")
        fe = fe_by_num[num]
        path = []
        for t, x, y, yaw in zip(grp["tick"], grp["X"], grp["Y"], grp["yaw"]):
            entry = [round((int(t) - fe) / config.TICK_RATE, 3), float(x), float(y)]
            if pd.notna(yaw):
                entry.append(float(yaw))
            path.append(entry)
        m = meta_by_num[num]
        out.append({"official_num": int(num), "side": m["side"],
                    "rtype": m["rtype"], "path": path})
    return out


def parse_positions(
    parser, classified, target_steamid, window_start_s=0.0, window_end_s=None
):
    """Sample target's X/Y every SAMPLE_EVERY ticks across
    [fe + window_start_s, min(fe + window_end_s, end_tick)] for each kept
    classified round. Returns per-round path lists with timestamps relative
    to round_freeze_end."""
    sid = str(target_steamid)
    active = [r for r in classified if r.get("side") and r.get("rtype")]
    start_s, end_s, start_off, end_off = _resolve_window(
        window_start_s, window_end_s
    )
    if not active:
        return []
    sample_ticks = []
    for r in active:
        lo = r["fe_tick"] + start_off
        hi = min(r["fe_tick"] + end_off, r["end_tick"])
        if lo >= hi:
            continue
        sample_ticks.extend(range(lo, hi, config.SAMPLE_EVERY))
    if not sample_ticks:
        return []
    df = parser.parse_ticks(["X", "Y", "yaw", "steamid"], ticks=sample_ticks)
    return positions_from_frame(
        df, classified, sid, window_start_s=start_s, window_end_s=end_s
    )


_PROJ_TYPE = {
    "CSmokeGrenadeProjectile": "smoke",
    "CFlashbangProjectile": "flash",
    "CHEGrenadeProjectile": "he",
    "CMolotovProjectile": "molotov",
    "CDecoyProjectile": "decoy",
}
_DUR = {"smoke": 18.0, "molotov": 7.0, "flash": 0.5, "he": 0.3, "decoy": 15.0}

_GRENADE_COLUMNS = ("tick", "x", "y")


def load_grenade_frame(parser):
    """Decode every projectile once so several targets can share one pass.

    Filters out bare-inventory rows (which make up >95% of ``parse_grenades()``
    rows and have non-projectile types / NaN coordinates) *before* copying or
    converting columns so peak memory and per-target filtering stay minimal.
    """
    g = parser.parse_grenades()
    try:
        if not isinstance(g, pd.DataFrame):
            g = pd.DataFrame(g)
    except (TypeError, ValueError):
        return None
    required = {"tick", "steamid", "grenade_type", "grenade_entity_id", "x", "y"}
    if g.empty or not required.issubset(g.columns):
        return None
    proj_mask = g["grenade_type"].isin(_PROJ_TYPE.keys()) & g["x"].notna() & g["y"].notna()
    g = g.loc[proj_mask, ["tick", "steamid", "grenade_type", "grenade_entity_id", "x", "y"]].copy()
    if g.empty:
        return g
    g["steamid"] = g["steamid"].astype(str)
    for column in _GRENADE_COLUMNS:
        g[column] = pd.to_numeric(g[column], errors="coerce")
    g = g.loc[np.isfinite(g["tick"]) & np.isfinite(g["x"]) & np.isfinite(g["y"])]
    return g


def parse_grenades_for_rounds(
    parser, classified, target_steamid, window_start_s=0.0, window_end_s=None
):
    return grenades_from_frame(
        load_grenade_frame(parser),
        classified,
        target_steamid,
        window_start_s=window_start_s,
        window_end_s=window_end_s,
    )


def grenades_from_frame(
    g, classified, target_steamid, window_start_s=0.0, window_end_s=None
):
    """Select one target's grenades from an already decoded projectile frame.

    Always slices projectile rows from ``fe_tick`` (not ``fe_tick + start_off``)
    up to ``min(fe_tick + end_off, end_tick)`` so ``_landing_index``,
    ``throw_t``, ``land_t``, and ``expire_t`` remain exact, then keeps grenades
    whose active lifespan overlaps ``[window_start_s, window_end_s)``.
    """
    sid = str(target_steamid)
    active = [r for r in classified if r.get("side") and r.get("rtype")]
    start_s, end_s, start_off, end_off = _resolve_window(
        window_start_s, window_end_s
    )
    if not active or g is None:
        return {}
    g = g[(g["steamid"] == sid) & g["grenade_type"].isin(_PROJ_TYPE.keys())
          & np.isfinite(g["tick"]) & np.isfinite(g["x"]) & np.isfinite(g["y"])]
    if g.empty:
        return {}
    out = {r["official_num"]: [] for r in active}
    # assign each projectile-tick row to a round window, then group per entity
    for r in active:
        fe = r["fe_tick"]
        hi = min(fe + end_off, r["end_tick"])
        if fe + start_off >= hi:
            continue
        win = g[(g["tick"] >= fe) & (g["tick"] < hi)]
        if win.empty:
            continue
        for eid, grp in win.groupby("grenade_entity_id"):
            grp = grp.sort_values("tick")
            gtype = _PROJ_TYPE[grp["grenade_type"].iloc[0]]
            arc = [[round((int(t) - fe) / config.TICK_RATE, 3), float(x), float(y)]
                   for t, x, y in zip(grp["tick"], grp["x"], grp["y"])]
            # Projectile entities keep reporting their resting position long after
            # they land (smoke ~18s, decoy while beeping). Trim that stationary
            # tail so land_t is the real landing moment, not entity despawn.
            li = _landing_index(arc)
            arc = arc[:li + 1]
            throw_t, land_t = arc[0][0], arc[-1][0]
            land = [arc[-1][1], arc[-1][2]]
            expire_t = round(land_t + _DUR[gtype], 3)
            if expire_t < start_s or throw_t >= end_s:
                continue
            out[r["official_num"]].append(
                {"type": gtype, "throw_t": throw_t, "land_t": land_t,
                 "arc": arc, "land": land, "expire_t": expire_t})
    return out


def _parse_death_records(
    evts, classified, target_steamid, window_start_s=0.0, window_end_s=None
):
    """Return ``{official_num: (death_t, death_tick)}`` scanning from freeze_end
    up to ``min(fe_tick + end_off, end_tick)`` so players killed before
    ``window_start_s`` are still flagged as dead."""
    sid = str(target_steamid)
    active = [r for r in classified if r.get("side") and r.get("rtype")]
    _start_s, _end_s, start_off, end_off = _resolve_window(
        window_start_s, window_end_s
    )
    out = {}
    if not active or not hasattr(evts, "get"):
        return out
    dd = evts.get("player_death")
    if dd is None:
        return out
    try:
        if not isinstance(dd, pd.DataFrame):
            dd = pd.DataFrame(dd)
    except (TypeError, ValueError):
        return out
    required = {"tick", "user_steamid"}
    if dd.empty or not required.issubset(dd.columns):
        return out
    dd = dd.copy()
    dd["user_steamid"] = dd["user_steamid"].astype(str)
    dd["tick"] = pd.to_numeric(dd["tick"], errors="coerce")
    dd = dd[np.isfinite(dd["tick"])]
    if dd.empty:
        return out
    for r in active:
        fe = r["fe_tick"]
        hi = min(fe + end_off, r["end_tick"])
        if fe + start_off >= hi:
            continue
        d = dd[(dd["user_steamid"] == sid) &
               (dd["tick"] >= fe) & (dd["tick"] < hi)]
        if not d.empty:
            death_tick = int(d["tick"].min())
            death_t = round((death_tick - fe) / config.TICK_RATE, 3)
            out[r["official_num"]] = (death_t, death_tick)
    return out


def parse_deaths_for_rounds(
    evts, classified, target_steamid, window_start_s=0.0, window_end_s=None
):
    """Per-round death time of the target (seconds from freeze_end), scanning
    from freeze_end up to window_end_s. Dead players keep reporting a frozen
    position to the window end, so death must come from player_death events.
    Returns {official_num: death_t}."""
    records = _parse_death_records(
        evts,
        classified,
        target_steamid,
        window_start_s=window_start_s,
        window_end_s=window_end_s,
    )
    return {num: dt for num, (dt, _tick) in records.items()}


def _death_positions_from_frame(df, pre_window_ticks_by_sid):
    """Extract pre-window death coordinates from an already-fetched tick frame."""
    if df is None or not pre_window_ticks_by_sid:
        return {}
    if not isinstance(df, pd.DataFrame):
        df = pd.DataFrame(df)
    required = {"tick", "steamid", "X", "Y"}
    if df.empty or not required.issubset(df.columns):
        return {}
    needed_ticks = {
        int(tick)
        for rounds_map in pre_window_ticks_by_sid.values()
        for tick in rounds_map.values()
    }
    needed_sids = {str(sid) for sid in pre_window_ticks_by_sid}
    if not needed_ticks or not needed_sids:
        return {}
    steamids = df["steamid"] if df["steamid"].dtype == object else df["steamid"].astype(str)
    sub = df.loc[steamids.isin(needed_sids) & df["tick"].isin(needed_ticks)]
    if sub.empty:
        return {}
    ticks = pd.to_numeric(sub["tick"], errors="coerce")
    xs = pd.to_numeric(sub["X"], errors="coerce")
    ys = pd.to_numeric(sub["Y"], errors="coerce")
    valid = np.isfinite(ticks) & np.isfinite(xs) & np.isfinite(ys)
    if not valid.any():
        return {}
    coords = {}
    for sid, tick, x, y in zip(
        steamids.loc[sub.index[valid]],
        ticks.loc[valid],
        xs.loc[valid],
        ys.loc[valid],
    ):
        coords[(str(sid), int(tick))] = [round(float(x), 1), round(float(y), 1)]
    out = {}
    for sid, rounds_map in pre_window_ticks_by_sid.items():
        per_round = {}
        for num, tick in rounds_map.items():
            pos = coords.get((str(sid), int(tick)))
            if pos is not None:
                per_round[num] = pos
        if per_round:
            out[sid] = per_round
    return out


def _extract_death_positions(parser, pre_window_ticks_by_sid):
    """Fetch ``[round(x, 1), round(y, 1)]`` at death ticks occurring prior to
    ``window_start_s`` so replay can render an ``X`` marker even when
    ``death_t < path[0][0]``."""
    ticks = sorted({
        int(tick)
        for rounds_map in pre_window_ticks_by_sid.values()
        for tick in rounds_map.values()
    })
    if not ticks:
        return {}
    try:
        df = parser.parse_ticks(["X", "Y", "steamid"], ticks=ticks)
    except Exception as exc:
        log.warning("Could not sample pre-window death ticks: %s", exc)
        return {}
    return _death_positions_from_frame(df, pre_window_ticks_by_sid)


def _landing_index(arc):
    """Index of the projectile's resting point — the last sample where it still
    moved. Projectile entities linger stationary after landing; everything past
    this index is that stationary tail."""
    last_moving = 0
    for i in range(1, len(arc)):
        dx = arc[i][1] - arc[i - 1][1]
        dy = arc[i][2] - arc[i - 1][2]
        if (dx * dx + dy * dy) ** 0.5 > 3.0:
            last_moving = i
    return last_moving


def _merge_records(
    positions,
    nades,
    deaths,
    *,
    death_positions=None,
    classified=None,
    start_off=0,
    end_off=None,
):
    death_positions = death_positions or {}
    out = []
    seen_nums = set()
    for r in positions:
        num = r["official_num"]
        seen_nums.add(num)
        death_t = deaths.get(num)
        entry = {
            "side": r["side"],
            "rtype": r["rtype"],
            "official_num": num,
            "path": r["path"],
            "grenades": nades.get(num, []),
            "death_t": death_t,
        }
        death_pos = death_positions.get(num)
        if (
            death_pos is None
            and death_t is not None
            and r["path"]
            and death_t < r["path"][0][0]
        ):
            death_pos = [round(float(r["path"][0][1]), 1), round(float(r["path"][0][2]), 1)]
        if death_pos is not None:
            entry["death_pos"] = death_pos
        out.append(entry)

    # Include active rounds where the player died before window_start_s and
    # has a known death_pos even if no post-death position ticks were present.
    if classified and death_positions:
        for r in classified:
            if not (r.get("side") and r.get("rtype")):
                continue
            num = int(r["official_num"])
            if num in seen_nums or num not in death_positions:
                continue
            fe = r["fe_tick"]
            hi = min(fe + end_off, r["end_tick"]) if end_off is not None else r["end_tick"]
            if fe + start_off >= hi:
                continue
            out.append({
                "side": r["side"],
                "rtype": r["rtype"],
                "official_num": num,
                "path": [],
                "grenades": nades.get(num, []),
                "death_t": deaths.get(num),
                "death_pos": death_positions[num],
            })
        out.sort(key=lambda item: item["official_num"])
    return out


def _last_round_end_tick(evts):
    re_ticks = _event_ticks(evts, "round_end")
    if re_ticks is None or re_ticks.empty:
        return None
    return int(re_ticks.iloc[-1])


def _pre_window_death_ticks_for_targets(evts, rounds, target_sids, start_off):
    """Collect target death ticks in ``[fe_tick, fe_tick + start_off)`` before tick sampling."""
    if start_off <= 0 or not rounds or not target_sids or not hasattr(evts, "get"):
        return set()
    dd = evts.get("player_death")
    if dd is None:
        return set()
    try:
        if not isinstance(dd, pd.DataFrame):
            dd = pd.DataFrame(dd)
    except (TypeError, ValueError):
        return set()
    if dd.empty or not {"tick", "user_steamid"}.issubset(dd.columns):
        return set()
    sids = {str(s) for s in target_sids}
    sub = dd[dd["user_steamid"].astype(str).isin(sids)]
    if sub.empty:
        return set()
    ticks = pd.to_numeric(sub["tick"], errors="coerce")
    ticks = ticks[np.isfinite(ticks)].astype("int64")
    if ticks.empty:
        return set()
    found = set()
    for r in rounds:
        fe = r["fe_tick"]
        hi = min(fe + start_off, r["end_tick"])
        if fe >= hi:
            continue
        matched = ticks[(ticks >= fe) & (ticks < hi)]
        if not matched.empty:
            found.update(int(t) for t in matched.tolist())
    return found


def _scoreboard_from_tick_frame(df, last_tick):
    """Slice final scoreboard rows out of a consolidated tick DataFrame."""
    if df is None or last_tick is None or df.empty:
        return None
    required = {"tick", "steamid", "kills_total", "deaths_total"}
    if not required.issubset(df.columns):
        return None
    sub = df.loc[df["tick"] == last_tick, ["steamid", "kills_total", "deaths_total"]]
    if sub.empty:
        return None
    sub = sub.copy()
    sub["steamid"] = sub["steamid"].astype(str)
    return sub


def _parse_combined_tick_frame(parser, rounds, evts, target_sids, start_off, end_off):
    """Fetch freeze-end classification, position samples, pre-window death
    coords, and final scoreboard in a single ``parse_ticks`` pass."""
    fe_ticks = [r["fe_tick"] for r in rounds]
    all_ticks = set(fe_ticks)
    for r in rounds:
        lo = r["fe_tick"] + start_off
        hi = min(r["fe_tick"] + end_off, r["end_tick"])
        if lo < hi:
            all_ticks.update(range(lo, hi, config.SAMPLE_EVERY))
    all_ticks.update(
        _pre_window_death_ticks_for_targets(evts, rounds, target_sids, start_off)
    )
    last_re = _last_round_end_tick(evts)
    if last_re is not None:
        all_ticks.add(last_re)

    sorted_ticks = sorted(all_ticks)
    df = parser.parse_ticks(_COMBINED_TICK_FIELDS, ticks=sorted_ticks)
    if not isinstance(df, pd.DataFrame):
        df = pd.DataFrame(df)
    if not df.empty and "steamid" in df.columns:
        df["steamid"] = df["steamid"].astype(str)
    sb = _scoreboard_from_tick_frame(df, last_re)
    if sb is not None and isinstance(evts, dict):
        evts["_cached_scoreboard"] = sb
    return df


def parse_demo_with_context(
    path, target_steamid, window_start_s=0.0, window_end_s=None
):
    """Parse replay data and retain context reusable by combat statistics."""
    from demoparser2 import DemoParser

    start_s, end_s, start_off, end_off = _resolve_window(
        window_start_s, window_end_s
    )
    sid = str(target_steamid)
    try:
        p = DemoParser(path)
        evts = dict(p.parse_events(_PARSE_EVENTS, other=["tick"]))
        rounds = get_round_table(evts)
        if not rounds:
            log.warning("parse_demo failed %s: no valid round table", path)
            return [], p, evts, []

        tick_frame = _parse_combined_tick_frame(
            p, rounds, evts, {sid}, start_off, end_off
        )
        classified = classify_rounds_from_frame(rounds, tick_frame, {sid})
        has_pos_cols = {"tick", "steamid", "X", "Y"}.issubset(tick_frame.columns)
        if has_pos_cols:
            positions = positions_from_frame(
                tick_frame, classified, sid, window_start_s=start_s, window_end_s=end_s
            )
        else:
            positions = parse_positions(
                p, classified, sid, window_start_s=start_s, window_end_s=end_s
            )
        nades = parse_grenades_for_rounds(
            p, classified, sid, window_start_s=start_s, window_end_s=end_s
        )
        death_records = _parse_death_records(
            evts, classified, sid, window_start_s=start_s, window_end_s=end_s
        )
        deaths = {num: dt for num, (dt, _tick) in death_records.items()}
        pre_window_ticks = {
            num: tick for num, (dt, tick) in death_records.items() if dt < start_s
        }
        if pre_window_ticks:
            death_positions = (
                _death_positions_from_frame(tick_frame, {sid: pre_window_ticks}).get(sid, {})
                if has_pos_cols
                else _extract_death_positions(p, {sid: pre_window_ticks}).get(sid, {})
            )
        else:
            death_positions = {}
        out = _merge_records(
            positions,
            nades,
            deaths,
            death_positions=death_positions,
            classified=classified,
            start_off=start_off,
            end_off=end_off,
        )
        return out, p, evts, classified
    except _NON_CATCHABLE_BASE:
        raise
    except Exception:
        raise
    except BaseException as exc:
        # Convert PyO3 PanicException (a BaseException, not Exception) into a
        # picklable RuntimeError without chaining the unpicklable cause.
        log.exception("Demo parser runtime panic on %s", path)
        raise RuntimeError(f"Demo parser runtime panic ({type(exc).__name__}): {exc}") from None


def parse_demo(path, target_steamid, window_start_s=0.0, window_end_s=None):
    """Full single-demo parse: returns merged per-round dicts with path+grenades."""
    start_s, end_s = config.normalize_time_window(window_start_s, window_end_s)
    try:
        records, _parser, _events, _classified = parse_demo_with_context(
            path,
            target_steamid,
            window_start_s=start_s,
            window_end_s=end_s,
        )
        return records
    except _NON_CATCHABLE_BASE:
        raise
    except BaseException as exc:
        # A single malformed demo must not abort the pipeline for every player.
        log.warning("parse_demo failed %s: %s", path, exc)
        return []


def parse_demo_multi(path, steamids, window_start_s=0.0, window_end_s=None):
    """Parse one demo for several targets in a consolidated decode pass.

    Several opponents frequently appear in the same match, so decoding the same
    150 MB demo once per player repeats the parser construction, the event pass,
    the tick pass, and the projectile pass for every extra target.  This shares
    all of them and returns ``({steamid: records}, parser, events, {steamid: classified})``.
    """
    from demoparser2 import DemoParser

    start_s, end_s, start_off, end_off = _resolve_window(
        window_start_s, window_end_s
    )
    targets = [str(sid) for sid in dict.fromkeys(steamids)]
    try:
        p = DemoParser(path)
        evts = dict(p.parse_events(_PARSE_EVENTS, other=["tick"]))
        rounds = get_round_table(evts)
        if not rounds:
            log.warning("parse_demo_multi failed %s: no valid round table", path)
            return {sid: [] for sid in targets}, p, evts, {}

        tick_frame = _parse_combined_tick_frame(
            p, rounds, evts, set(targets), start_off, end_off
        )
        has_pos_cols = {"tick", "steamid", "X", "Y"}.issubset(tick_frame.columns)
        grenade_frame = load_grenade_frame(p)

        positions_by: dict[str, list] = {}
        nades_by: dict[str, dict] = {}
        deaths_by: dict[str, dict] = {}
        classified_by: dict[str, list] = {}
        pre_window_ticks_by_sid: dict[str, dict[int, int]] = {}
        for sid in targets:
            classified = classify_rounds_from_frame(rounds, tick_frame, {sid})
            classified_by[sid] = classified
            if has_pos_cols:
                positions_by[sid] = positions_from_frame(
                    tick_frame, classified, sid, window_start_s=start_s, window_end_s=end_s
                )
            else:
                positions_by[sid] = parse_positions(
                    p, classified, sid, window_start_s=start_s, window_end_s=end_s
                )
            nades_by[sid] = grenades_from_frame(
                grenade_frame,
                classified,
                sid,
                window_start_s=start_s,
                window_end_s=end_s,
            )
            death_records = _parse_death_records(
                evts, classified, sid, window_start_s=start_s, window_end_s=end_s
            )
            deaths_by[sid] = {num: dt for num, (dt, _tick) in death_records.items()}
            pre_ticks = {
                num: tick for num, (dt, tick) in death_records.items() if dt < start_s
            }
            if pre_ticks:
                pre_window_ticks_by_sid[sid] = pre_ticks

        if pre_window_ticks_by_sid:
            death_positions_by_sid = (
                _death_positions_from_frame(tick_frame, pre_window_ticks_by_sid)
                if has_pos_cols
                else _extract_death_positions(p, pre_window_ticks_by_sid)
            )
        else:
            death_positions_by_sid = {}

        results: dict[str, list] = {}
        for sid in targets:
            results[sid] = _merge_records(
                positions_by[sid],
                nades_by[sid],
                deaths_by[sid],
                death_positions=death_positions_by_sid.get(sid, {}),
                classified=classified_by[sid],
                start_off=start_off,
                end_off=end_off,
            )
        return results, p, evts, classified_by
    except _NON_CATCHABLE_BASE:
        raise
    except Exception:
        raise
    except BaseException as exc:
        log.exception("Demo parser runtime panic on %s", path)
        raise RuntimeError(f"Demo parser runtime panic ({type(exc).__name__}): {exc}") from None
