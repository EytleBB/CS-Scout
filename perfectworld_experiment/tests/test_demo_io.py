import io
from pathlib import Path
import zipfile

import pytest

from perfectworld_experiment import demo_io


class FakeResponse:
    def __init__(self, body: bytes, status_code=200, headers=None):
        self.raw = io.BytesIO(body)
        self.status_code = status_code
        self.headers = headers or {}

    def close(self):
        pass

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("http error")


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)

    def get(self, *args, **kwargs):
        return self.responses.pop(0)


def _zip_bytes(entries):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, payload in entries:
            archive.writestr(name, payload)
    return output.getvalue()


def test_download_extracts_demo_into_isolated_directory(tmp_path):
    response = FakeResponse(_zip_bytes([("nested/demo.dem", b"PBDEMS2")]))
    paths = demo_io.download_and_extract(
        "match-1",
        "https://pwaweblogin.wmpvp.com/demo",
        tmp_path,
        headers={"X-PWA-Signature": "secret"},
        session=FakeSession([response]),
        require_public_dns=False,
    )
    assert len(paths) == 1
    assert Path(paths[0]).read_bytes() == b"PBDEMS2"
    assert not list(tmp_path.glob("*.download"))


def test_zip_traversal_is_rejected_and_partial_files_are_removed(tmp_path):
    response = FakeResponse(_zip_bytes([("../escape.dem", b"bad")]))
    with pytest.raises(demo_io.PerfectWorldDownloadError, match="越界"):
        demo_io.download_and_extract(
            "match-1",
            "https://pwaweblogin.wmpvp.com/demo",
            tmp_path,
            headers={},
            session=FakeSession([response]),
            require_public_dns=False,
        )
    assert not list(tmp_path.rglob("*.dem"))
    assert not list(tmp_path.glob("*.download"))


@pytest.mark.parametrize("url", [
    "http://pwaweblogin.wmpvp.com/demo",
    "https://user:pass@pwaweblogin.wmpvp.com/demo",
    "https://127.0.0.1/demo",
])
def test_unsafe_urls_are_rejected(monkeypatch, url):
    if "127.0.0.1" in url:
        monkeypatch.setattr(
            demo_io.socket,
            "getaddrinfo",
            lambda *args, **kwargs: [(None, None, None, None, ("127.0.0.1", 443))],
        )
    with pytest.raises(demo_io.UnsafePerfectWorldUrl):
        demo_io.normalize_download_url(url)


def test_trusted_pwa_hosts_accept_local_proxy_fake_ip(monkeypatch):
    monkeypatch.setattr(
        demo_io.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (None, None, None, None, ("198.18.1.38", 443)),
            (None, None, None, None, ("fdfe:dcba:9876::113", 443)),
        ],
    )
    assert demo_io.normalize_download_url(
        "https://pwaweblogin.wmpvp.com/csgo/demo/example.dem"
    ).startswith("https://pwaweblogin.wmpvp.com/")
    assert demo_io.normalize_download_url(
        "https://pvp-demo-hz.oss-cn-hangzhou.aliyuncs.com/example.dem"
    ).startswith("https://pvp-demo-hz.oss-cn-hangzhou.aliyuncs.com/")
    assert demo_io.normalize_download_url(
        "https://pvp-demo-sh-1301671788.wmpvp.com/demo/normal/example.dem"
    ).startswith("https://pvp-demo-sh-1301671788.wmpvp.com/")
    assert demo_io.normalize_download_url(
        "https://pvp-demo-gz-1301671788.wmpvp.com/demo/normal/example.dem"
    ).startswith("https://pvp-demo-gz-1301671788.wmpvp.com/")


def test_untrusted_host_still_rejects_proxy_fake_ip(monkeypatch):
    monkeypatch.setattr(
        demo_io.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(None, None, None, None, ("198.18.1.38", 443))],
    )
    with pytest.raises(demo_io.UnsafePerfectWorldUrl):
        demo_io.normalize_download_url("https://example.test/demo.dem")


def test_verify_downloadable_uses_head_and_never_reads_body():
    class ProbeResponse:
        def __init__(self, status_code, headers):
            self.status_code = status_code
            self.headers = headers
            self.closed = False

        @property
        def raw(self):
            raise AssertionError("verify_downloadable must never read response body")

        def close(self):
            self.closed = True

    class ProbeSession:
        def __init__(self):
            self.calls = []
            self.responses = [
                ProbeResponse(302, {"Location": "https://oss.aliyuncs.com/m1.dem"}),
                ProbeResponse(
                    200,
                    {"Content-Type": "application/octet-stream", "Content-Length": "104857600"},
                ),
            ]

        def head(self, url, **kwargs):
            self.calls.append(("HEAD", url, kwargs))
            return self.responses.pop(0)

    session = ProbeSession()
    result = demo_io.verify_downloadable(
        "match-1",
        "https://pwaweblogin.wmpvp.com/csgo/demo/match-1_0.dem?access_token=secret",
        headers={"X-PWA-Signature": "sig"},
        session=session,
        require_public_dns=False,
    )
    assert result["downloadable"] is True
    assert result["method"] == "HEAD"
    assert result["status_code"] == 200
    assert result["content_length"] == 104857600
    assert "secret" not in str(result)


def test_verify_downloadable_falls_back_to_get_range_bytes_0_0_on_403():
    class ProbeResponse:
        def __init__(self, status_code, headers):
            self.status_code = status_code
            self.headers = headers
            self.closed = False

        @property
        def raw(self):
            raise AssertionError("verify_downloadable must never stream body bytes")

        def close(self):
            self.closed = True

    class FallbackSession:
        def __init__(self):
            self.calls = []

        def head(self, url, **kwargs):
            self.calls.append(("HEAD", url, kwargs))
            return ProbeResponse(403, {})

        def get(self, url, **kwargs):
            self.calls.append(("GET", url, kwargs))
            assert kwargs["headers"]["Range"] == "bytes=0-0"
            assert kwargs["stream"] is True
            return ProbeResponse(
                206,
                {
                    "Content-Type": "application/zip",
                    "Content-Range": "bytes 0-0/83886080",
                },
            )

    session = FallbackSession()
    result = demo_io.verify_downloadable(
        "match-2",
        "https://pwaweblogin.wmpvp.com/csgo/demo/match-2_0.dem",
        headers={"X-PWA-Signature": "sig"},
        session=session,
        require_public_dns=False,
    )
    assert result["downloadable"] is True
    assert result["method"] == "GET_RANGE"
    assert result["status_code"] == 206
    assert result["content_length"] == 83886080


def test_verify_downloadable_falls_back_to_get_range_on_head_200_json():
    class ProbeResponse:
        def __init__(self, status_code, headers):
            self.status_code = status_code
            self.headers = headers

        def close(self):
            pass

    class JsonHeadSession:
        def head(self, url, **kwargs):
            return ProbeResponse(200, {"Content-Type": "application/json; charset=utf-8"})

        def get(self, url, **kwargs):
            assert kwargs["headers"]["Range"] == "bytes=0-0"
            return ProbeResponse(
                206,
                {
                    "Content-Type": "application/octet-stream",
                    "Content-Range": "bytes 0-0/49925389",
                },
            )

    result = demo_io.verify_downloadable(
        "match-json-head",
        "https://pwaweblogin.wmpvp.com/csgo/demo/match-json-head_0.dem",
        headers={"Referer": "https://client.wmpvp.com"},
        session=JsonHeadSession(),
        require_public_dns=False,
    )
    assert result["downloadable"] is True
    assert result["method"] == "GET_RANGE"
    assert result["status_code"] == 206
    assert result["content_length"] == 49925389
