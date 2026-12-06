from dataclasses import dataclass

import pytest

from perfectworld_experiment.pwa_client import (
    PerfectWorldClient,
    normalize_map_name,
    validate_access_token,
    validate_steamid,
)


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, payload):
        self.payload = payload
        self.request = None

    def get(self, url, **kwargs):
        self.request = (url, kwargs)
        return FakeResponse(self.payload)


class HistorySession:
    def __init__(self):
        self.posts = []

    def get(self, url, **kwargs):
        return FakeResponse(
            {
                "code": 0,
                "data": [
                    {"match": "match-new"},
                    {"match": "match-expired"},
                ],
            }
        )

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        match_id = __import__("json").loads(kwargs["data"])["match_id"]
        return FakeResponse(
            {
                "code": 0,
                "data": {
                    "baseInfo": {
                        "match": match_id,
                        "cup_id": None,
                        "map_info": {"name_en": "de_mirage"},
                    },
                    "demo_info": {
                        "demo_is_available": match_id == "match-new",
                        "expired": match_id == "match-expired",
                    },
                },
            }
        )


class PlayerSearchSession:
    def __init__(self, users):
        self.users = users
        self.request = None

    def post(self, url, **kwargs):
        self.request = (url, kwargs)
        return FakeResponse({
            "code": 0,
            "data": {"users": self.users, "total": len(self.users)},
        })


@dataclass
class Metadata:
    match_id: str
    demo_url: str
    map_name: str | None = None
    map_label: str | None = None


def test_map_aliases_cover_platform_labels():
    assert normalize_map_name("荒漠迷城") == "de_mirage"
    assert normalize_map_name("Mirage") == "de_mirage"
    assert normalize_map_name("炙热沙城II") == "de_dust2"


def test_credentials_are_strictly_validated():
    assert validate_steamid("76561198123456789") == "76561198123456789"
    with pytest.raises(ValueError):
        validate_steamid("123")
    with pytest.raises(ValueError):
        validate_access_token("bad\ntoken")


def test_discovery_filters_map_deduplicates_and_never_returns_token():
    token = "secret-token"

    def fetcher(steamid, access_token, size):
        assert access_token == token
        assert size == 12
        return [
            Metadata("match-a", f"https://example.test/a?access_token={token}", "荒漠迷城"),
            Metadata("match-a", "https://example.test/duplicate", "de_mirage"),
            Metadata("match-b", "https://example.test/b", "de_inferno"),
            Metadata("match-c", "https://example.test/c", None, "Mirage"),
        ]

    client = PerfectWorldClient(
        "76561198123456789",
        token,
        metadata_fetcher=fetcher,
        header_builder=lambda steamid: {"X-PWA-SteamId": steamid},
    )
    demos = client.discover(map_name="de_mirage", limit=3)
    assert [item.match_id for item in demos] == ["match-a", "match-c"]
    public_result = [{"match_id": item.match_id, "map": item.map_name} for item in demos]
    assert token not in repr(public_result)


def test_backend_exception_is_sanitized():
    token = "secret-token"

    def failed_fetcher(*args, **kwargs):
        raise RuntimeError(f"request failed: ?access_token={token}")

    client = PerfectWorldClient(
        "76561198123456789",
        token,
        metadata_fetcher=failed_fetcher,
        header_builder=lambda steamid: {},
    )
    with pytest.raises(RuntimeError) as captured:
        client.discover(map_name="de_mirage", limit=1)
    assert token not in str(captured.value)


def test_recent_keeps_cross_map_order():
    client = PerfectWorldClient(
        "76561198123456789",
        "secret-token",
        metadata_fetcher=lambda *args, **kwargs: [
            Metadata("new", "https://example.test/new", "Mirage"),
            Metadata("old", "https://example.test/old", "Inferno"),
        ],
        header_builder=lambda steamid: {},
    )
    assert [(item.match_id, item.map_name) for item in client.recent(limit=2)] == [
        ("new", "de_mirage"),
        ("old", "de_inferno"),
    ]


def test_resolve_players_uses_account_session_and_keeps_roster_order(monkeypatch):
    session = FakeSession(
        {
            "code": 0,
            "data": {
                "players_info": {
                    "1001": {"uid": "76561198123456789", "nickname": "Alpha"},
                    "1002": {"uid": "76561198987654321", "nickname": "Bravo"},
                }
            },
        }
    )
    captured = {}

    def signed(params):
        captured.update(params)
        return {"signed": "yes", **{key: str(value) for key, value in params.items()}}

    monkeypatch.setattr("perfectworld_experiment.pwa_client.build_signed_params", signed)
    client = PerfectWorldClient(
        "76561198000000000",
        "access-secret",
        metadata_fetcher=lambda *args, **kwargs: [],
        header_builder=lambda steamid: {},
        session=session,
    )
    players = client.resolve_players(["1002", "1001"], jt="session-jt")

    assert [player.nickname for player in players] == ["Bravo", "Alpha"]
    assert captured["uid_list"] == "1002,1001"
    assert captured["token"] == "access-secret"
    url, request = session.request
    assert url == "https://pwa-account.wmpvp.com/user/playersInfo"
    assert request["headers"]["Pwa-Jt"] == "session-jt"
    assert request["headers"]["PwaSteamId"] == "76561198000000000"


def test_resolve_player_uses_perfect_search_and_exact_chinese_nickname(monkeypatch):
    session = PlayerSearchSession([
        {
            "steam_id": "76561198123456789",
            "zq_id": "1001",
            "nickname": "深渊之王",
        },
        {
            "steam_id": "76561198987654321",
            "zq_id": "1002",
            "nickname": "深渊之王2",
        },
    ])
    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.build_signature_params",
        lambda body: {"signed": "yes"},
    )
    client = PerfectWorldClient(
        "76561198000000000",
        "access-secret",
        session=session,
    )

    player = client.resolve_player("深渊之王")

    assert player.player_id == "1001"
    assert player.steamid == "76561198123456789"
    assert player.nickname == "深渊之王"
    url, request = session.request
    assert url == "https://pwaweblogin.wmpvp.com/api-user/search"
    assert __import__("json").loads(request["data"])["keyword"] == "深渊之王"
    assert request["params"] == {"signed": "yes"}
    assert request["headers"]["PwaSteamId"] == "76561198000000000"


def test_resolve_player_rejects_ambiguous_nickname(monkeypatch):
    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.build_signature_params",
        lambda body: {"signed": "yes"},
    )
    session = PlayerSearchSession([
        {"steam_id": "76561198123456789", "zq_id": "1001", "nickname": "同名"},
        {"steam_id": "76561198987654321", "zq_id": "1002", "nickname": "同名"},
    ])
    client = PerfectWorldClient(
        "76561198000000000",
        "access-secret",
        session=session,
    )

    with pytest.raises(RuntimeError, match="SteamID64"):
        client.resolve_player("同名")


def test_resolve_player_keeps_steamid64_support(monkeypatch):
    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.build_signature_params",
        lambda body: {"signed": "yes"},
    )
    steamid = "76561198123456789"
    session = PlayerSearchSession([
        {"steam_id": steamid, "zq_id": "1001", "nickname": "中文昵称"},
    ])
    client = PerfectWorldClient(
        "76561198000000000",
        "access-secret",
        session=session,
    )

    player = client.resolve_player(steamid)

    assert player.steamid == steamid
    assert player.nickname == "中文昵称"


def test_discover_can_query_an_opponent_with_the_logged_in_account():
    seen = {}

    def fetcher(steamid, access_token, size):
        seen.update(steamid=steamid, access_token=access_token, size=size)
        return [Metadata("match-a", "https://example.test/a", "Mirage")]

    client = PerfectWorldClient(
        "76561198000000000",
        "access-secret",
        metadata_fetcher=fetcher,
        header_builder=lambda steamid: {},
    )
    demos = client.discover(
        map_name="de_mirage",
        limit=1,
        target_steamid="76561198123456789",
    )
    assert [demo.match_id for demo in demos] == ["match-a"]
    assert seen["steamid"] == "76561198123456789"


def test_real_history_shape_is_enriched_by_match_detail(monkeypatch):
    session = HistorySession()
    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.build_signed_params",
        lambda params: {key: str(value) for key, value in params.items()},
    )
    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.build_signature_params",
        lambda body: {"signed": "yes"},
    )
    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.build_demo_url",
        lambda match_id, cup_id, token: f"https://example.test/{match_id}/{cup_id}",
    )
    client = PerfectWorldClient(
        "76561198000000000",
        "access-secret",
        header_builder=lambda steamid: {},
        session=session,
    )

    demos = client.discover(map_name="de_mirage", limit=2)
    assert [(demo.match_id, demo.map_name) for demo in demos] == [
        ("match-new", "de_mirage")
    ]
    assert len(session.posts) == 2
    assert all(url.endswith("/match-api/detail") for url, _ in session.posts)


def test_discover_supplements_from_paginated_match_list_when_recent_is_short(monkeypatch):
    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.build_signed_params",
        lambda params: {key: str(value) for key, value in params.items()},
    )
    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.build_signature_params",
        lambda body: {"signed": "yes"},
    )
    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.build_demo_url",
        lambda match_id, cup_id, token: f"https://example.test/{match_id}/{cup_id}",
    )

    class PaginatedSession:
        def __init__(self):
            self.gets = []
            self.posts = []

        def get(self, url, **kwargs):
            self.gets.append((url, kwargs))
            if url.endswith("/recent-ladder-score-list"):
                return FakeResponse({
                    "code": 0,
                    "data": [{"match": "m-recent-1"}],
                })
            if url.endswith("/user-info/match-list"):
                page = int(kwargs["params"]["page"])
                if page == 1:
                    return FakeResponse({
                        "code": 0,
                        "data": {
                            "list": [
                                {"match": "m-recent-1", "map": "de_mirage"},
                                {"match": "m-other-map", "map": "de_nuke"},
                                {"match": "m-page1-2", "map": "de_mirage"},
                                {"match": "m-page1-3", "map": "de_mirage"},
                            ]
                        },
                    })
                return FakeResponse({"code": 0, "data": {"list": []}})
            raise AssertionError(f"unexpected GET {url}")

        def post(self, url, **kwargs):
            self.posts.append((url, kwargs))
            mid = __import__("json").loads(kwargs["data"])["match_id"]
            return FakeResponse({
                "code": 0,
                "data": {
                    "baseInfo": {
                        "match": mid,
                        "cup_id": 7,
                        "map_info": {"name_en": "de_mirage"},
                    },
                    "demo_info": {"demo_is_available": True, "expired": False},
                },
            })

    session = PaginatedSession()
    client = PerfectWorldClient(
        "76561198000000000",
        "access-secret",
        header_builder=lambda steamid: {},
        session=session,
    )
    demos = client.discover(map_name="de_mirage", limit=3)
    assert [demo.match_id for demo in demos] == [
        "m-recent-1",
        "m-page1-2",
        "m-page1-3",
    ]
    # m-other-map (de_nuke) must be filtered before calling /match-api/detail.
    detail_ids = [__import__("json").loads(kw["data"])["match_id"] for _, kw in session.posts]
    assert "m-other-map" not in detail_ids


def test_discover_falls_back_to_unsigned_match_list_when_signer_incompatible(monkeypatch):
    from perfectworld_experiment.native_signer import PerfectWorldSigningError
    from perfectworld_experiment.pwa_client import PerfectWorldSigningBlockedError

    def broken_signer(_params):
        raise PerfectWorldSigningError("完美平台组件版本不兼容", code="incompatible_version")

    monkeypatch.setattr("perfectworld_experiment.pwa_client.build_signed_params", broken_signer)
    monkeypatch.setattr("perfectworld_experiment.pwa_client.build_signature_params", broken_signer)

    class UnsignedOnlySession:
        def __init__(self, rows):
            self.rows = rows

        def get(self, url, **kwargs):
            assert url.endswith("/user-info/match-list")
            page = int(kwargs["params"]["page"])
            return FakeResponse({
                "code": 0,
                "data": {"list": self.rows if page == 1 else []},
            })

    rows = [
        {"match": "m-mirage-1", "map": {"name_en": "de_mirage", "name_cn": "荒漠迷城"}},
        {"match": "m-dust2-1", "map": {"name_en": "de_dust2"}},
        {"match": "m-mirage-2", "match_result": {"map": "de_mirage"}},
    ]
    client = PerfectWorldClient(
        "76561198000000000",
        "access-secret",
        header_builder=lambda steamid: {},
        session=UnsignedOnlySession(rows),
    )
    with pytest.raises(PerfectWorldSigningBlockedError) as exc_info:
        client.discover(map_name="de_mirage", limit=6)
    assert exc_info.value.discovered_match_ids == ("m-mirage-1", "m-mirage-2")
    assert exc_info.value.map_name == "de_mirage"

    # Player with zero matches on requested map returns [] cleanly instead of raising.
    empty_client = PerfectWorldClient(
        "76561198000000000",
        "access-secret",
        header_builder=lambda steamid: {},
        session=UnsignedOnlySession([{"match": "m-dust2-1", "map": {"name_en": "de_dust2"}}]),
    )
    assert empty_client.discover(map_name="de_mirage", limit=6) == []


def test_discover_reuses_prefetched_match_list_pages(monkeypatch):
    target = "76561198123456789"
    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.build_signature_params",
        lambda body: {"signed": "yes"},
    )

    class CachedPageSession:
        def __init__(self):
            self.match_list_calls = 0

        def get(self, url, **kwargs):
            if url.endswith("/user-info/match-list"):
                self.match_list_calls += 1
                return FakeResponse({"code": 0, "data": {"list": []}})
            return FakeResponse({"code": 0, "data": []})

        def post(self, url, **kwargs):
            return FakeResponse({
                "code": 0,
                "data": {
                    "baseInfo": {
                        "cup_id": 7,
                        "map_info": {"name_en": "de_mirage"},
                    },
                    "demo_info": {
                        "demo_is_available": True,
                        "expired": False,
                        "demo_url": "https://demo.example.test/m-prefetched.dem",
                    },
                },
            })

    session = CachedPageSession()
    cache = {
        (target, 1, 15): (
            {"match": "m-prefetched", "map": {"name_en": "de_mirage"}},
        )
    }
    client = PerfectWorldClient(
        "76561198000000000",
        "access-secret",
        header_builder=lambda steamid: {},
        session=session,
        match_list_cache=cache,
    )
    demos = client.discover(
        map_name="de_mirage", limit=1, target_steamid=target
    )
    assert [demo.match_id for demo in demos] == ["m-prefetched"]
    # The whole page came from the pre-game cache, so no list GET was needed.
    assert session.match_list_calls == 0


def test_discover_populates_the_shared_match_list_page_cache(monkeypatch):
    target = "76561198123456789"
    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.build_signature_params",
        lambda body: {"signed": "yes"},
    )

    class OneRowSession:
        def get(self, url, **kwargs):
            return FakeResponse({
                "code": 0,
                "data": {"list": [{"match": "m-live", "map": "de_mirage"}]},
            })

        def post(self, url, **kwargs):
            return FakeResponse({
                "code": 0,
                "data": {
                    "baseInfo": {"cup_id": 7, "map_info": {"name_en": "de_mirage"}},
                    "demo_info": {"demo_is_available": True, "expired": False},
                },
            })

    cache = {}
    client = PerfectWorldClient(
        "76561198000000000",
        "access-secret",
        header_builder=lambda steamid: {},
        session=OneRowSession(),
        match_list_cache=cache,
    )
    demos = client.discover(
        map_name="de_mirage", limit=1, target_steamid=target
    )
    assert [demo.match_id for demo in demos] == ["m-live"]
    assert len(cache[(target, 1, 15)]) == 1
    assert cache[(target, 1, 15)][0]["match"] == "m-live"


def test_fetch_match_detail_uses_direct_demo_url_and_shares_cache(monkeypatch):
    import threading

    monkeypatch.setattr(
        "perfectworld_experiment.pwa_client.build_signature_params",
        lambda body: {"signed": "yes"},
    )
    post_calls = []

    class DirectUrlSession:
        def get(self, url, **kwargs):
            if url.endswith("/user-info/match-list"):
                page = int(kwargs["params"]["page"])
                if page == 1:
                    return FakeResponse({
                        "code": 0,
                        "data": {
                            "list": [
                                {"match": "m-dust2-ok", "map": {"name_en": "de_dust2"}},
                                {"match": "m-dust2-disabled", "map": {"name_en": "de_dust2"}},
                                {"match": "m-nuke-skip", "map": {"name_en": "de_nuke"}},
                            ]
                        },
                    })
                return FakeResponse({"code": 0, "data": {"list": []}})
            return FakeResponse({"code": 0, "data": []})

        def post(self, url, **kwargs):
            mid = __import__("json").loads(kwargs["data"])["match_id"]
            post_calls.append(mid)
            if mid == "m-dust2-disabled":
                return FakeResponse({
                    "code": 0,
                    "data": {
                        "baseInfo": {"cup_id": 0, "map_info": {"name_en": "de_dust2"}},
                        "demo_info": {
                            "demo_is_available": True,
                            "is_disabled": True,
                            "demo_url": "https://pvp-demo-sh-1301671788.wmpvp.com/demo/disabled.dem",
                        },
                    },
                })
            return FakeResponse({
                "code": 0,
                "data": {
                    "baseInfo": {"cup_id": 0, "map_info": {"name_en": "de_dust2"}},
                    "demo_info": {
                        "demo_is_available": True,
                        "is_disabled": False,
                        "demo_url": "https://pvp-demo-sh-1301671788.wmpvp.com/demo/ok.dem?Signature=abc",
                    },
                },
            })

    shared_cache = {}
    shared_lock = threading.Lock()
    client_a = PerfectWorldClient(
        "76561198000000000",
        "access-secret",
        header_builder=lambda steamid: {},
        session=DirectUrlSession(),
        detail_cache=shared_cache,
        detail_cache_lock=shared_lock,
    )
    client_b = PerfectWorldClient(
        "76561198000000000",
        "access-secret",
        header_builder=lambda steamid: {},
        session=DirectUrlSession(),
        detail_cache=shared_cache,
        detail_cache_lock=shared_lock,
    )

    demos_a = client_a.discover(map_name="de_dust2", limit=6, target_steamid="76561198111111111")
    demos_b = client_b.discover(map_name="de_dust2", limit=6, target_steamid="76561198222222222")

    assert len(demos_a) == 1
    assert demos_a[0].match_id == "m-dust2-ok"
    assert demos_a[0].demo_url.startswith("https://pvp-demo-sh-1301671788.wmpvp.com/")
    assert demos_b == demos_a
    # Non-target map skipped cleanly, and second player reused shared detail cache.
    assert post_calls == ["m-dust2-ok", "m-dust2-disabled"]
