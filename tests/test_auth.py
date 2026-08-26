"""Bearer-token auth on the control plane.

Mirrors :mod:`tests.test_attach_ws` in fixture shape -- a real ``TestClient``,
not mocked headers -- so the wire behaviour (status codes, WS close codes) is
exercised for real rather than the dependency function in isolation.
"""

from __future__ import annotations

import inspect

import pytest
from continuum.server.app import create_app
from continuum.server.service import ControlPlane
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from .conftest import ECHO_SPEC

pytestmark = pytest.mark.slow

TOKEN = "s3cret-token"
WRONG = "not-the-token"


def _client(tmp_path, auth_token: str | None) -> TestClient:
    control = ControlPlane(tmp_path)
    test_client = TestClient(create_app(control, auth_token=auth_token))
    test_client.control = control
    return test_client


@pytest.fixture()
def open_client(tmp_path):
    with _client(tmp_path, None) as client:
        yield client


@pytest.fixture()
def guarded_client(tmp_path):
    with _client(tmp_path, TOKEN) as client:
        yield client


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _session_id(client: TestClient) -> str:
    # Sending the token unconditionally is fine for both fixtures: the open
    # client has nothing configured to check it against, and the guarded one
    # needs it to create a session at all.
    response = client.post(
        "/v1/sessions",
        json={"spec": ECHO_SPEC, "task": "ship it", "provider": "local"},
        headers=auth(TOKEN),
    )
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


# -- no token configured: open access -------------------------------------


def test_no_token_configured_rest_is_open(open_client):
    assert open_client.get("/v1/sessions").status_code == 200


def test_no_token_configured_ws_is_open(open_client):
    session_id = _session_id(open_client)
    with open_client.websocket_connect(
        f"/v1/sessions/{session_id}/attach?device=dev"
    ) as ws:
        assert ws.receive_json()["t"] == "welcome"


# -- a token is configured --------------------------------------------------


def test_missing_token_is_rejected_on_rest(guarded_client):
    response = guarded_client.get("/v1/sessions")
    assert response.status_code == 401


def test_wrong_token_is_rejected_on_rest(guarded_client):
    response = guarded_client.get("/v1/sessions", headers=auth(WRONG))
    assert response.status_code == 401


def test_correct_token_is_accepted_on_rest(guarded_client):
    response = guarded_client.get("/v1/sessions", headers=auth(TOKEN))
    assert response.status_code == 200


def test_every_v1_route_requires_the_token(guarded_client):
    """A route added later without the guard would silently reopen the API."""
    session_id = _session_id(guarded_client)
    unguarded = guarded_client.get(f"/v1/sessions/{session_id}")
    assert unguarded.status_code == 401
    guarded = guarded_client.get(f"/v1/sessions/{session_id}", headers=auth(TOKEN))
    assert guarded.status_code == 200


def test_missing_token_is_rejected_on_ws(guarded_client):
    session_id = _session_id(guarded_client)
    with pytest.raises(WebSocketDisconnect) as exc_info, guarded_client.websocket_connect(
        f"/v1/sessions/{session_id}/attach?device=dev"
    ) as ws:
        assert ws.receive_json()["t"] == "error"
        ws.receive_json()
    assert exc_info.value.code == 4401


def test_wrong_token_is_rejected_on_ws(guarded_client):
    session_id = _session_id(guarded_client)
    with pytest.raises(WebSocketDisconnect) as exc_info, guarded_client.websocket_connect(
        f"/v1/sessions/{session_id}/attach?device=dev&token={WRONG}"
    ) as ws:
        assert ws.receive_json()["t"] == "error"
        ws.receive_json()
    assert exc_info.value.code == 4401


def test_correct_token_in_query_string_is_accepted_on_ws(guarded_client):
    """Browsers cannot set headers on a WS handshake, so the query string
    must work on its own, not just as a fallback."""
    session_id = _session_id(guarded_client)
    with guarded_client.websocket_connect(
        f"/v1/sessions/{session_id}/attach?device=dev&token={TOKEN}"
    ) as ws:
        assert ws.receive_json()["t"] == "welcome"


def test_correct_token_in_header_is_accepted_on_ws(guarded_client):
    """Non-browser clients (the CLI) may present it as a header instead."""
    session_id = _session_id(guarded_client)
    with guarded_client.websocket_connect(
        f"/v1/sessions/{session_id}/attach?device=dev",
        headers=auth(TOKEN),
    ) as ws:
        assert ws.receive_json()["t"] == "welcome"


# -- /health is exempt either way -------------------------------------------


def test_health_is_open_without_a_token_configured(open_client):
    assert open_client.get("/health").status_code == 200


def test_health_is_open_even_with_a_token_configured(guarded_client):
    assert guarded_client.get("/health").status_code == 200


# -- comparison is constant-time --------------------------------------------


def test_token_comparison_uses_compare_digest():
    """Guard against a regression back to ``==``, which leaks timing."""
    import continuum.server.app as app_module

    source = inspect.getsource(app_module)
    assert "secrets.compare_digest" in source


def test_a_non_ascii_token_is_rejected_cleanly_not_with_a_500(tmp_path):
    """An unauthenticated caller must not be able to provoke a server error.

    secrets.compare_digest raises TypeError on str arguments containing
    non-ASCII. HTTP headers are ASCII-only so the header path cannot carry
    such a token, but a WebSocket query string is URL-decoded into a str and
    can, which makes this the reachable vector.
    """
    from continuum.server.app import create_app
    from continuum.server.service import ControlPlane
    from fastapi.testclient import TestClient

    with (
        TestClient(create_app(ControlPlane(tmp_path), auth_token="s3cret")) as client,
        client.websocket_connect("/v1/sessions/ses_x/attach?token=t%C3%B6k%C3%A9n") as ws,
    ):
        assert ws.receive_json()["t"] == "error"
