import io
import socket

import pinned_http
from PIL import Image

import app as app_module
import deal_images


class FakeResponse:
    def __init__(self, payload, content_type="image/png", status=200):
        self.payload = payload
        self.status_code = status
        self.headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(payload)),
        }

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"status {self.status_code}")

    def iter_content(self, _size):
        yield self.payload

    def close(self):
        pass


def _png():
    buffer = io.BytesIO()
    Image.new("RGB", (320, 240), (220, 40, 40)).save(buffer, "PNG")
    return buffer.getvalue()


def test_deal_image_host_allowlist():
    assert deal_images.allowed_url("https://www.techbargains.com/imagery/x.png")
    assert deal_images.allowed_url("https://c1.neweggimages.com/x.jpg")
    assert deal_images.allowed_url("https://d.dlnws.com/deal.jpg")
    assert not deal_images.allowed_url("http://127.0.0.1/x.png")
    assert not deal_images.allowed_url("https://www.techbargains.com:8443/x.png")
    assert not deal_images.allowed_url("https://user@www.techbargains.com/x.png")
    assert not deal_images.allowed_url(r"http://127.0.0.1\www.newegg.com/x")
    assert not deal_images.allowed_url("javascript:alert(1)")
    assert not deal_images.allowed_url("file:///etc/passwd")


def test_fetch_resizes_and_caches(tmp_path, monkeypatch):
    monkeypatch.setattr(deal_images, "CACHE_DIR", str(tmp_path))
    calls = []

    def fake_download(url):
        calls.append(url)
        return _png()

    monkeypatch.setattr(deal_images, "_download", fake_download)
    url = "https://www.techbargains.com/imagery/deal.png"
    first = deal_images.fetch(url, 160)
    second = deal_images.fetch(url, 160)
    assert first and first[:4] == b"RIFF"
    assert second == first
    assert calls == [url]


def test_fetch_rejects_oversize_and_non_image(tmp_path, monkeypatch):
    monkeypatch.setattr(deal_images, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(
        deal_images, "_open_pinned",
        lambda *a, **k: FakeResponse(b"x" * (deal_images.MAX_BYTES + 1)),
    )
    assert deal_images.fetch("https://www.techbargains.com/big.png", 160) is None
    monkeypatch.setattr(
        deal_images, "_open_pinned",
        lambda *a, **k: FakeResponse(b"<html>", content_type="text/html"),
    )
    assert deal_images.fetch("https://www.techbargains.com/bad.png", 160) is None


def test_fetch_rejects_private_resolved_addresses(tmp_path, monkeypatch):
    monkeypatch.setattr(deal_images, "CACHE_DIR", str(tmp_path))
    for address in ("127.0.0.1", "10.0.0.5", "169.254.169.254"):
        def fake_getaddrinfo(host, port, *args, _address=address, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_address, port))]
        monkeypatch.setattr(pinned_http.socket, "getaddrinfo", fake_getaddrinfo)
        assert deal_images.fetch("https://www.techbargains.com/x.png", 160) is None


class RedirectResponse:
    status_code = 302
    headers = {"Location": "http://127.0.0.1/private.png"}

    def close(self):
        pass


def test_fetch_does_not_follow_redirects_off_the_allowlist(tmp_path, monkeypatch):
    monkeypatch.setattr(deal_images, "CACHE_DIR", str(tmp_path))
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        return RedirectResponse()

    monkeypatch.setattr(deal_images, "_open_pinned", fake_get)
    url = "https://www.techbargains.com/redirect.png"
    assert deal_images.fetch(url, 160) is None
    assert calls == [url]


def test_fetch_handles_body_read_errors(tmp_path, monkeypatch):
    class BrokenResponse(FakeResponse):
        def iter_content(self, _size):
            raise pinned_http.PinnedFetchError("connection reset")

    monkeypatch.setattr(deal_images, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(
        deal_images, "_open_pinned",
        lambda *a, **k: BrokenResponse(_png()),
    )
    assert deal_images.fetch("https://www.techbargains.com/reset.png", 160) is None


def test_fetch_rejects_decompression_bombs(tmp_path, monkeypatch):
    monkeypatch.setattr(deal_images, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(deal_images, "MAX_PIXELS", 1000)
    monkeypatch.setattr(
        deal_images, "_open_pinned", lambda *a, **k: FakeResponse(_png())
    )
    assert deal_images.fetch("https://www.techbargains.com/huge.png", 160) is None


def test_deal_image_route_serves_webp(monkeypatch):
    monkeypatch.setattr(app_module.deal_images, "fetch", lambda url, width: b"RIFFxxxx")
    response = app_module.app.test_client().get(
        "/api/deal-image?url=https://www.techbargains.com/x.png&cat=cpu"
    )
    assert response.status_code == 200
    assert response.mimetype == "image/webp"
    assert "max-age=604800" in response.headers["Cache-Control"]


def test_deal_image_route_redirects_for_untrusted_url():
    response = app_module.app.test_client().get(
        "/api/deal-image?url=http://127.0.0.1/private.png&cat=cpu"
    )
    assert response.status_code == 302
    assert "/api/placeholder" in response.headers["Location"]
