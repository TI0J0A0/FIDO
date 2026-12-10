"""The public gateway must keep serving under hostile or broken clients (D40)."""

from __future__ import annotations

import http.server
import json
import socket
import threading
import time
from collections.abc import Iterator

import pytest

from fido.config import FidoConfig
from fido.core.clock import FixedClock
from fido.gateway import server
from fido.gateway.server import UNAUTHORIZED_PER_MINUTE, make_handler
from tests.test_commands import gateway_saying
from tests.test_gateway import AUTH


@pytest.fixture
def live(config: FidoConfig, clock: FixedClock, monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    monkeypatch.setattr(server, "SOCKET_TIMEOUT_SECONDS", 1)
    gw, _ = gateway_saying(config, clock, "oi")
    handler = make_handler(gw)
    handler.timeout = 1
    srv = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def get_health(port: int) -> bytes:
    s = socket.create_connection(("127.0.0.1", port))
    s.settimeout(5)
    s.sendall(b"GET /v1/health HTTP/1.0\r\n\r\n")
    data = s.recv(200)
    s.close()
    return data


def test_silent_client_does_not_freeze_the_gateway(live: int) -> None:
    slow = socket.create_connection(("127.0.0.1", live))
    slow.sendall(b"POST /v1/voice HTTP/1.1\r\nContent-Length: 1000\r\n\r\nabc")  # then silence
    started = time.monotonic()
    assert b"200" in get_health(live).split(b"\r\n")[0]
    assert time.monotonic() - started < 4  # served after the 1 s read deadline
    slow.close()


def test_bad_content_length_is_rejected(live: int) -> None:
    s = socket.create_connection(("127.0.0.1", live))
    s.settimeout(5)
    s.sendall(b"POST /v1/events HTTP/1.0\r\nContent-Length: banana\r\n\r\n")
    assert b"400" in s.recv(200).split(b"\r\n")[0]
    assert b"200" in get_health(live)


def test_wrong_tokens_are_throttled(config: FidoConfig, clock: FixedClock) -> None:
    gw, _ = gateway_saying(config, clock, "oi")
    for _ in range(UNAUTHORIZED_PER_MINUTE):
        assert gw.handle("GET", "/v1/visual", "Bearer wrong", b"").status == 401
    assert gw.handle("GET", "/v1/visual", "Bearer wrong", b"").status == 429
    assert gw.handle("GET", "/v1/visual", AUTH, b"").status == 200  # the owner still gets in
    assert gw.handle("GET", "/v1/health", None, b"").status == 200  # health stays up


def test_status_is_authenticated_and_has_no_personal_data(
    config: FidoConfig, clock: FixedClock
) -> None:
    gw, _ = gateway_saying(config, clock, "me conta um segredo")
    assert gw.handle("GET", "/v1/status", None, b"").status == 401
    data = json.loads(gw.handle("GET", "/v1/status", AUTH, b"").body)
    assert data["counts"]["unauthorized"] == 1
    assert {"version", "uptime_s", "spend_micro_usd", "limits_micro_usd"} <= data.keys()
    assert "segredo" not in json.dumps(data)
