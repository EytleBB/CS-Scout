"""Turn an active Perfect World match into CS-Scout analysis targets."""

from __future__ import annotations

from dataclasses import dataclass

from .current_match import CurrentMatch, LocalPerfectWorldState, RawMatchPlayer
from .pipeline import run_roster
from .pwa_client import PerfectWorldClient, PerfectWorldPlayer, STEAM_ID_RE


@dataclass(frozen=True)
class AutoTargets:
    players: tuple[PerfectWorldPlayer, ...]
    scope: str


def _direct_steamid(player: RawMatchPlayer) -> str | None:
    for value in (player.steam_id, player.player_id):
        if value and STEAM_ID_RE.fullmatch(str(value)):
            return str(value)
    return None


def resolve_roster(
    state: LocalPerfectWorldState,
    *,
    client: PerfectWorldClient | None = None,
) -> tuple[PerfectWorldPlayer, ...]:
    match = state.current_match
    session = state.session
    if match is None:
        raise RuntimeError("尚未检测到可用的完美平台当前对局")
    extras = getattr(match, "extras", None) or {}
    has_direct_steamids = any(_direct_steamid(player) for player in match.players)
    has_jt = bool(session is not None and isinstance(session.jt, str) and session.jt.strip())
    resolved: list[PerfectWorldPlayer] = []
    if client is not None:
        if session is None:
            raise RuntimeError("尚未检测到可用的完美平台当前对局与登录会话")
        if has_jt:
            raw_ids = [player.player_id for player in match.players]
            resolved = client.resolve_players(raw_ids, jt=session.jt)
        elif not has_direct_steamids:
            raise RuntimeError("完美平台本地会话缺少 Pwa-Jt，无法解析非 SteamID 阵容")
    elif session is not None:
        if has_jt:
            pwa = PerfectWorldClient(session.account_steamid, session.access_token)
            raw_ids = [player.player_id for player in match.players]
            try:
                resolved = pwa.resolve_players(raw_ids, jt=session.jt)
            except Exception:
                # If every player in the create-game payload already carries a
                # SteamID64, we can still present opponents even when the signing
                # component or network lookup is temporarily unavailable.
                if not has_direct_steamids:
                    raise
                resolved = []
        elif not has_direct_steamids:
            raise RuntimeError("完美平台本地会话缺少 Pwa-Jt，无法解析非 SteamID 阵容")
    else:
        # Without a signed-in session, fall back to SteamID64 values shipped
        # directly in the create-game payload if any exist.
        if not has_direct_steamids:
            raise RuntimeError("尚未检测到可用的完美平台当前对局与登录会话")

    by_player_id = {player.player_id: player for player in resolved}
    by_steamid = {player.steamid: player for player in resolved}

    roster: list[PerfectWorldPlayer] = []
    seen: set[str] = set()
    for raw in match.players:
        direct = _direct_steamid(raw)
        info = by_player_id.get(raw.player_id)
        if info is None and direct:
            info = by_steamid.get(direct)
        steamid = info.steamid if info is not None else direct
        if not steamid or steamid in seen:
            continue
        seen.add(steamid)
        extra_stat = extras.get(steamid)
        extra_name = extra_stat.nickname if extra_stat is not None else None
        name = (
            info.nickname
            if info is not None
            else raw.nickname or extra_name or steamid
        )
        roster.append(PerfectWorldPlayer(raw.player_id, steamid, name))
    if not roster:
        raise RuntimeError("已检测到当前对局，但没有识别出可分析的 SteamID")
    return tuple(roster)


def _own_raw_player(match: CurrentMatch, account_steamid: str) -> RawMatchPlayer | None:
    for player in match.players:
        if account_steamid in {player.player_id, player.steam_id}:
            return player
    return None


def select_targets(
    match: CurrentMatch,
    roster: tuple[PerfectWorldPlayer, ...],
    account_steamid: str,
    *,
    all_players: bool = False,
) -> AutoTargets:
    if all_players:
        return AutoTargets(roster, "all_players")

    own = _own_raw_player(match, account_steamid)
    raw_by_id = {player.player_id: player for player in match.players}
    steam_by_player_id = {player.player_id: player.steamid for player in roster}
    if own is not None and own.team_id is not None:
        opponents = tuple(
            player
            for player in roster
            if raw_by_id.get(player.player_id) is not None
            and raw_by_id[player.player_id].team_id is not None
            and raw_by_id[player.player_id].team_id != own.team_id
        )
        if opponents:
            return AutoTargets(opponents, "opponents_by_team")

    if own is not None and own.slot_id is not None:
        own_half = own.slot_id // 5
        opponents = tuple(
            player
            for player in roster
            if raw_by_id.get(player.player_id) is not None
            and raw_by_id[player.player_id].slot_id is not None
            and raw_by_id[player.player_id].slot_id // 5 != own_half
        )
        if opponents:
            return AutoTargets(opponents, "opponents_by_slot")

    # Some mode payloads omit team metadata. In that case analyze everyone
    # except the signed-in player instead of guessing a team assignment.
    others = tuple(
        player
        for player in roster
        if player.steamid != account_steamid
        and steam_by_player_id.get(player.player_id) != account_steamid
    )
    if not others:
        raise RuntimeError("当前对局中没有识别到其他玩家")
    return AutoTargets(others, "other_players_team_unknown")


def run_auto_state(
    state: LocalPerfectWorldState,
    max_demos: int,
    *,
    all_players: bool = False,
    client: PerfectWorldClient | None = None,
    targets: AutoTargets | None = None,
    **pipeline_options,
) -> dict[str, object]:
    match = state.current_match
    session = state.session
    if match is None or session is None:
        raise RuntimeError("尚未检测到可用的完美平台当前对局与登录会话")
    pwa = client or PerfectWorldClient(session.account_steamid, session.access_token)
    selected = targets or prepare_auto_state(
        state, all_players=all_players, client=pwa
    )
    summary = run_roster(
        list(selected.players),
        session.account_steamid,
        session.access_token,
        match.map_name,
        max_demos,
        current_match_id=match.match_id,
        target_scope=selected.scope,
        client=pwa,
        **pipeline_options,
    )
    return summary


def prepare_auto_state(
    state: LocalPerfectWorldState,
    *,
    all_players: bool = False,
    client: PerfectWorldClient | None = None,
    account_steamid: str | None = None,
) -> AutoTargets:
    """Resolve displayable targets without starting Demo discovery or parsing."""
    match = state.current_match
    session = state.session
    own_steamid = (
        session.account_steamid if session is not None else account_steamid
    )
    if match is None or (session is None and not own_steamid):
        raise RuntimeError("尚未检测到可用的完美平台当前对局与登录会话")
    roster = resolve_roster(state, client=client)
    return select_targets(
        match,
        roster,
        own_steamid,
        all_players=all_players,
    )
