import base64
import json

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from perfectworld_experiment.pwa_protocol import RESPONSE_KEY_PREFIX
from perfectworld_experiment.pwa_web_api import (
    PerfectWorldWebApiClient,
    infer_party_groups,
    search_board_user,
)


def _encrypt_payload(payload: dict, token: str = "123456") -> dict:
    key = (RESPONSE_KEY_PREFIX + token).encode("utf-8")
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    padder = padding.PKCS7(128).padder()
    padded = padder.update(raw) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    ct = base64.b64encode(enc.update(padded) + enc.finalize()).decode("ascii")
    return {"code": 0, "data": {"e": ct, "t": token}}


class FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class FakeWebSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return FakeResp(self.routes[url])

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return FakeResp(self.routes[url])


def test_web_api_fetches_encrypted_overview_season_list_and_season_stats():
    own = "76561198104088654"
    target = "76561198174270877"
    overview_plain = {
        "steamId": target,
        "name": "StarPlayer",
        "avatar": "/avatars/star.jpg",
        "pvpScore": 2350,
        "historyPwRatings": [1.30, 1.20, 1.10],
        "recent_10_stats": {
            "win_stats": ["win", "win", "lose", "win"],
        },
        "weList": [11.0, 13.0],
    }
    season_list_plain = {"list": [{"season": "S24"}]}
    season_stats_plain = {
        "ladder": {
            "pw_rating_avg": 1.18,
            "adpr": 89.5,
            "kill_num": 420,
            "death_num": 300,
            "round_count": 500,
            "win_num": 15,
            "match_count": 25,
            "hs_kill_rate": 0.54,
            "first_kill_win_round": 18,
            "first_kill_num": 30,
        },
        "map": [
            {"map": "de_mirage", "totalMatch": 10, "winCount": 7},
            {"map": "de_inferno", "totalMatch": 2, "winCount": 2},
        ],
        "radar_new": {
            "description": "突破手",
            "fire_power": {"score": 82, "level": "A", "detail": {"we_raw": 12.1}},
            "marksmanship": {"score": 76, "level": "B"},
            "first": {"score": 70, "level": "B"},
        },
    }

    session = FakeWebSession({
        "https://pwaweblogin.wmpvp.com/user-info/overview": _encrypt_payload(overview_plain),
        "https://pwaweblogin.wmpvp.com/user-info/season-ladder-score-list": _encrypt_payload(season_list_plain),
        "https://pwaweblogin.wmpvp.com/user-info/season-stats": _encrypt_payload(season_stats_plain),
    })

    client = PerfectWorldWebApiClient(own, "test-token", session=session)
    stats = client.fetch_player_stats(target, map_name="de_mirage")

    assert stats.nickname == "StarPlayer"
    assert stats.avatar == "https://img.wmpvp.com/avatars/star.jpg"
    assert stats.score == 2350
    assert stats.recent_rating == 1.2
    assert stats.season_rating == 1.18
    assert stats.kd == 420 / 300
    assert stats.adpr == 89.5
    assert stats.season_win_rate == 0.6
    assert stats.recent_win_rate == 0.75
    assert stats.map_win_rate == 0.7
    assert stats.map_total == 10
    assert stats.map_sample_low is False
    assert stats.headshot_rate == 0.54
    assert stats.kills_per_round == 420 / 500
    assert stats.first_kill_rate == 0.6
    assert stats.radar["fire_power"].score == 82

    # Ensure zero native signature parameters (a/r/s/t) were needed.
    for method, _url, kwargs in session.calls:
        params = kwargs.get("params") or {}
        assert "s" not in params
        assert kwargs["headers"]["PwaSteamId"] == own


def test_board_search_resolves_public_identity():
    target = "76561198174270877"
    session = FakeWebSession({
        "https://gwapi.pwesports.cn/acty/api/v1/search": {
            "code": 0,
            "result": [
                {
                    "itemType": "USER",
                    "data": [
                        {
                            "steamId64Str": target,
                            "wanmeiId": 998877,
                            "name": "BoardNick",
                            "avatar": "/pic/head.png",
                        }
                    ],
                }
            ],
        }
    })
    info = search_board_user(target, session=session)
    assert info == {
        "steam_id": target,
        "wanmei_id": "998877",
        "nickname": "BoardNick",
        "avatar": "https://img.wmpvp.com/pic/head.png",
    }


def test_infer_party_groups_combines_lobby_and_recent_coplay():
    ids = [f"7656119800000000{i}" for i in range(10)]
    cutoff = 1_760_000_000_000
    day = 86400 * 1000

    # Players 0 & 1 are confirmed via lobby_members on team 1.
    # Players 5, 6, 7 share 3 recent wins (and >=5 samples each) on team 2.
    def make_matches(shared_ids, extra_prefix):
        rows = [
            {"match_id": mid, "played_at": cutoff - (idx + 1) * day, "outcome": "win"}
            for idx, mid in enumerate(shared_ids)
        ]
        for k in range(3):
            rows.append({
                "match_id": f"{extra_prefix}{k}",
                "played_at": cutoff - (k + 10) * day,
                "outcome": "loss",
            })
        return rows

    shared = ["900001", "900002", "900003"]
    history = {
        ids[5]: make_matches(shared, "500"),
        ids[6]: make_matches(shared, "600"),
        ids[7]: make_matches(shared, "700"),
        # Player 2 is on team 1 even if sharing history -> filtered by different side!
        ids[2]: make_matches(shared, "200"),
    }
    team_map = {sid: (1 if idx < 5 else 2) for idx, sid in enumerate(ids)}

    groups = infer_party_groups(
        ids,
        history,
        cutoff_ms=cutoff,
        current_match_id="999999",
        lobby_members=(ids[0], ids[1]),
        team_by_steamid=team_map,
    )
    assert (ids[0], ids[1]) in groups
    assert (ids[5], ids[6], ids[7]) in groups
    assert all(ids[2] not in g for g in groups)


def test_match_list_prefetch_caches_pages_and_stops_on_short_tail():
    own = "76561198104088654"
    target = "76561198174270877"
    page_one = _encrypt_payload({
        "list": [
            {"match": f"m-page1-{index}", "map": "de_mirage"}
            for index in range(15)
        ]
    })
    page_two = _encrypt_payload({
        "list": [{"match": "m-page2-0", "map": "de_dust2"}]
    })

    class PagedSession:
        def __init__(self):
            self.pages = []

        def get(self, url, **kwargs):
            assert url.endswith("/user-info/match-list")
            page = int(kwargs["params"]["page"])
            self.pages.append(page)
            return FakeResp(page_one if page == 1 else page_two)

    session = PagedSession()
    client = PerfectWorldWebApiClient(own, "test-token", session=session)

    assert client.prefetch_match_list(
        [target], pages=3, skip_first_page=False
    ) == 2
    assert session.pages == [1, 2]

    # A second prefetch is served entirely from the shared page cache.
    assert client.prefetch_match_list(
        [target], pages=3, skip_first_page=False
    ) == 2
    assert session.pages == [1, 2]

    cache, _lock = client.match_list_cache_bundle()
    assert len(cache[(target, 1, 15)]) == 15
    assert cache[(target, 2, 15)][0]["match"] == "m-page2-0"