import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import pinned_http


def test_resolve_public_ips_rejects_private_and_link_local(monkeypatch):
    for address in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "::1",
                    "224.0.0.1", "ff02::1"):
        def fake_getaddrinfo(host, port, *args, _address=address, **kwargs):
            family = socket.AF_INET6 if ":" in _address else socket.AF_INET
            return [(family, socket.SOCK_STREAM, 6, "", (_address, port))]
        monkeypatch.setattr(pinned_http.socket, "getaddrinfo", fake_getaddrinfo)
        with pytest.raises(pinned_http.UnsafeTarget):
            pinned_http.resolve_public_ips("example.test", 443)


def test_open_pinned_translates_truncated_body_to_fetch_error(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        monkeypatch.setattr(
            pinned_http, "resolve_public_ips",
            lambda host, port=443: ["127.0.0.1"],
        )
        response = pinned_http.open_pinned(
            f"http://pinned.invalid:{port}/short", timeout=2,
        )
        try:
            with pytest.raises(pinned_http.PinnedFetchError):
                _ = response.text
        finally:
            response.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_open_pinned_connects_to_validated_ip_and_keeps_host(monkeypatch):
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen["path"] = self.path
            seen["host"] = self.headers.get("Host")
            seen["user_agent"] = self.headers.get("User-Agent")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        monkeypatch.setattr(
            pinned_http, "resolve_public_ips",
            lambda host, port=443: ["127.0.0.1"],
        )
        response = pinned_http.open_pinned(
            f"http://pinned.invalid:{port}/deal?x=1",
            headers={"User-Agent": "test-agent"},
            timeout=2,
        )
        try:
            assert response.status_code == 200
            assert response.text == "ok"
        finally:
            response.close()
        assert seen["path"] == "/deal?x=1"
        assert seen["host"] == f"pinned.invalid:{port}"
        assert seen["user_agent"] == "test-agent"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
