"""Dashboard: revoke closes live sockets, /api/command honesty, body guards,
pairing-key supersession, limiter retry_after."""
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from dashboard.server import DashboardServer, _derive_key, _encrypt_gcm
from dashboard.mobile_api import RateLimiter


class _StubRegistry:
    def revoke_all(self):
        return 0


def _server():
    server = DashboardServer()
    # Never touch the operator's real device registry from tests.
    server.device_registry = lambda: _StubRegistry()
    server._mobile = None
    return server, TestClient(server.app, raise_server_exceptions=False)


def _login(server, client):
    pin, _ = server.new_pairing_keys()
    res = client.post("/login", json={"pin": pin})
    assert res.status_code == 200
    data = res.json()
    aes_k = _derive_key(pin, bytes.fromhex(data["salt"]))
    return data["token"], aes_k


def test_revoke_closes_established_websocket_and_blocks_commands():
    server, client = _server()
    token, aes_k = _login(server, client)
    auth = {"Authorization": f"Bearer {token}"}
    with client.websocket_connect(f"/ws?token={token}") as ws:
        res = client.post("/api/revoke-devices", headers=auth)
        assert res.status_code == 200
        disconnected = False
        for _ in range(10):
            try:
                ws.receive_json()
            except WebSocketDisconnect:
                disconnected = True
                break
            except Exception:
                disconnected = True
                break
        assert disconnected, "revoked socket stayed open"
        try:
            ws.send_json({"type": "command", "enc": _encrypt_gcm(aes_k, "after revoke")})
        except Exception:
            pass
    assert server._command_queue.empty()


def test_command_empty_rejected_and_duplicate_are_honest():
    server, client = _server()
    token, aes_k = _login(server, client)
    auth = {"Authorization": f"Bearer {token}"}

    # Whitespace-only plaintext decrypts to empty -> rejected by the gate.
    res = client.post("/api/command",
                      json={"enc": _encrypt_gcm(aes_k, "   "), "request_id": "rid-empty"},
                      headers=auth)
    assert res.status_code == 409
    assert res.json().get("ok") is not True

    # First use of a request id: accepted, honestly reported.
    res = client.post("/api/command",
                      json={"enc": _encrypt_gcm(aes_k, "first"), "request_id": "rid1"},
                      headers=auth)
    assert res.status_code == 200
    assert res.json()["ok"] is True and res.json()["status"] == "accepted"

    # Same request id, different text: collision -> 409, not silent success.
    res = client.post("/api/command",
                      json={"enc": _encrypt_gcm(aes_k, "second"), "request_id": "rid1"},
                      headers=auth)
    assert res.status_code == 409

    # Exact resend: duplicate, reported as such.
    res = client.post("/api/command",
                      json={"enc": _encrypt_gcm(aes_k, "first"), "request_id": "rid1"},
                      headers=auth)
    assert res.status_code == 200
    assert res.json()["duplicate"] is True


def test_command_malformed_bodies_are_400_not_500():
    server, client = _server()
    token, _aes_k = _login(server, client)
    auth = {"Authorization": f"Bearer {token}"}
    res = client.post("/api/command", json=[1, 2], headers=auth)
    assert res.status_code == 400
    res = client.post("/login", json=[1, 2])
    assert res.status_code == 400
    res = client.post("/api/device-login", json={"device_token": 123})
    assert res.status_code == 401  # not a 500 from int.strip()


def test_new_pairing_keys_supersede_previous():
    server, _client = _server()
    pin1, qr1 = server.new_pairing_keys()
    pin2, qr2 = server.new_pairing_keys()
    assert server._consume_key(pin1) is False
    assert server._consume_key(qr1) is False
    assert server._consume_key(pin2) is True
    assert server._consume_key(qr2) is False  # linked pair burned together


def test_login_429_carries_retry_after():
    server, client = _server()
    for _ in range(5):
        client.post("/login", json={"pin": "WRONG1"})
    res = client.post("/login", json={"pin": "WRONG1"})
    assert res.status_code == 429
    assert int(res.json().get("retry_after") or 0) >= 1


def test_rate_limiter_retry_after():
    limiter = RateLimiter(limit=2, window=60.0)
    assert limiter.allow("k") and limiter.allow("k")
    assert limiter.allow("k") is False
    assert limiter.retry_after("k") >= 1
    assert limiter.retry_after("unknown") == 1
