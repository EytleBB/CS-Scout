import base64
import json
from urllib.parse import quote

import pytest

from perfectworld_experiment import pwa_auth


class FakeHttpResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")

    def json(self):
        return self._payload


class FakePassportSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def post(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return FakeHttpResponse(self.responses.pop(0))


def test_qr_svg_generator_produces_valid_scannable_matrix():
    url = (
        "https://passport.pwesports.cn/qrAuth/scan?"
        "accessToken=0123456789abcdef0123456789abcdef01234567&appId=7"
    )
    matrix = pwa_auth.build_qr_matrix(url)
    size = len(matrix)
    assert size in {17 + 4 * v for v in range(1, 11)}
    # Verify all three 7x7 finder pattern outer rings and 3x3 solid centers.
    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
        assert all(matrix[top][left + c] for c in range(7))
        assert all(matrix[top + 6][left + c] for c in range(7))
        assert all(matrix[top + r][left] for r in range(7))
        assert all(matrix[top + r][left + 6] for r in range(7))
        for dr in range(2, 5):
            for dc in range(2, 5):
                assert matrix[top + dr][left + dc] is True
    # Verify dark module at (size - 8, 8).
    assert matrix[size - 8][8] is True

    uri = pwa_auth.encode_qr_svg_data_uri(url)
    assert uri.startswith("data:image/svg+xml;base64,")
    svg = base64.b64decode(uri.split(",", 1)[1]).decode("utf-8")
    assert "<svg " in svg and 'fill="#000000"' in svg


def test_qr_login_lifecycle_dpapi_persistence_and_redaction(tmp_path):
    steam_id = "76561198104088654"
    secret_token = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
    qr_token = "qr-token-xyz"
    access_url = f"https://passport.pwesports.cn/qr?accessToken={quote(qr_token)}"

    http = FakePassportSession([
        {"code": 0, "result": {"accessUrl": access_url}},
        {"code": 0, "result": {"status": 0}},
        {"code": 0, "result": {"status": 1}},
        {
            "code": 0,
            "result": {
                "status": 2,
                "token": secret_token,
                "accountItem": {"steamId": steam_id},
            },
        },
    ])

    class FakeWebClient:
        def __init__(self, sid, tok):
            assert sid == steam_id
            assert tok == secret_token

        def fetch_overview(self, target):
            assert target == steam_id
            return {"steamId": steam_id, "name": "PerfectUser", "avatar": "/img/a.png"}

    storage = tmp_path / "pwa-auth.json"
    manager = pwa_auth.PerfectWorldAuthManager(
        storage_path=storage,
        session=http,
        web_client_factory=FakeWebClient,
    )
    started = manager.start_qr_login(start_poller=False)
    assert started["phase"] == "waiting_scan"
    assert str(started["qr_image_data_url"]).startswith("data:image/svg+xml;base64,")
    assert secret_token not in json.dumps(started)

    assert manager.poll_qr_once(qr_token) == "waiting_scan"
    assert manager.poll_qr_once(qr_token) == "scanned"
    assert manager.status()["phase"] == "scanned"

    assert manager.poll_qr_once(qr_token) == "authenticated"
    status = manager.status()
    assert status["authenticated"] is True
    assert status["steam_id"] == steam_id
    assert status["nickname"] == "PerfectUser"
    assert secret_token not in json.dumps(status)

    # Verify DPAPI disk file never contains plaintext access_token.
    disk_text = storage.read_text(encoding="utf-8")
    assert secret_token not in disk_text
    assert pwa_auth.DPAPI_SCHEMA in disk_text

    # Reload from disk into a fresh manager instance.
    reloaded = pwa_auth.PerfectWorldAuthManager(
        storage_path=storage,
        session=http,
        web_client_factory=FakeWebClient,
    )
    session = reloaded.get_session()
    assert session is not None
    assert session.account_steamid == steam_id
    assert session.access_token == secret_token
    assert session.jt == ""

    reloaded.clear_auth()
    assert reloaded.get_session() is None
    assert reloaded.status()["authenticated"] is False
    assert not storage.exists()


def test_qr_login_handles_code_1008_expiry(tmp_path):
    http = FakePassportSession([
        {"code": 1008, "message": "expired"},
    ])
    manager = pwa_auth.PerfectWorldAuthManager(
        storage_path=tmp_path / "pwa-auth.json",
        session=http,
    )
    assert manager.poll_qr_once("expired-token") == "expired"
    assert manager.status()["phase"] == "expired"
    assert manager.status()["authenticated"] is False
