"""Tests for signing in from another device with a QR code."""

from __future__ import annotations

from http import HTTPStatus
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.webauthn_mfa import http_views
from custom_components.webauthn_mfa.const import PROVIDER_TYPE
from custom_components.webauthn_mfa.frontend_translations import js_literal
from custom_components.webauthn_mfa.http_views import (
    WebAuthnChallengeView,
    WebAuthnDevicePollView,
    WebAuthnDeviceStartView,
    WebAuthnVerifyView,
)
from custom_components.webauthn_mfa.provider import (
    WebAuthnAuthProvider,
    WebAuthnLoginFlow,
)

from .conftest import run

ORIGIN = "https://homeassistant.local"
RP_ID = "homeassistant.local"


def _request(hass, body, remote="10.0.0.5", user_agent="TeslaBrowser"):
    request = MagicMock()
    request.json = AsyncMock(return_value=body)
    request.app = {"hass": hass}
    request.remote = remote
    request.headers = {"User-Agent": user_agent}
    return request


def _body(response):
    return json.loads(response.text)


@pytest.fixture
def hass():
    """Return a minimal hass stand-in with one user owning one passkey."""
    fake = MagicMock()
    user = MagicMock(id="abc123", system_generated=False)
    user.name = "Ben"
    fake.auth.async_get_users = AsyncMock(return_value=[user])
    fake.auth.async_get_user = AsyncMock(return_value=user)
    return fake


@pytest.fixture
def provider(hass, mock_webauthn_store, sample_credential):
    """Return a provider whose store holds the sample credential."""
    mock_webauthn_store.get_credentials.return_value = [sample_credential]
    mock_webauthn_store.find_user_by_credential_id.return_value = (
        "abc123",
        sample_credential,
    )
    config = {"type": PROVIDER_TYPE, "rp_id": RP_ID}
    return WebAuthnAuthProvider(hass, MagicMock(), mock_webauthn_store, config)


@pytest.fixture
def flow(hass, provider):
    """Return the login flow of the device asking to sign in."""
    flow = WebAuthnLoginFlow(provider)
    flow.hass = hass
    flow.flow_id = "car-flow"
    run(flow.async_step_init(None))
    return flow


@pytest.fixture
def start(hass, provider, flow):
    """Start a device login on the flow and return the start response body."""
    view = WebAuthnDeviceStartView(provider, [ORIGIN])
    response = run(view.post(_request(hass, {"flow_id": "car-flow", "origin": ORIGIN})))
    assert response.status == HTTPStatus.OK
    return _body(response)


@pytest.fixture
def passkey_ok(monkeypatch):
    """Make every assertion pass the cryptographic check."""
    monkeypatch.setattr(
        http_views.webauthn,
        "verify_authentication_response",
        MagicMock(return_value=MagicMock(new_sign_count=1)),
    )


def _approve(hass, provider, store, code):
    """Run the approving device's challenge and verify steps."""
    challenge = WebAuthnChallengeView(provider, store, RP_ID)
    run(challenge.post(_request(hass, {"device_code": code})))
    verify = WebAuthnVerifyView(hass, provider, store, RP_ID, [ORIGIN])
    assertion = {
        "id": "AAAA",
        "rawId": "AAAA",
        "type": "public-key",
        "response": {
            "clientDataJSON": "AAAA",
            "authenticatorData": "AAAA",
            "signature": "AAAA",
        },
    }
    return run(
        verify.post(
            _request(hass, {"device_code": code, "response": assertion}, "10.0.0.9")
        )
    )


def _poll(hass, provider, secret):
    view = WebAuthnDevicePollView(provider)
    return _body(
        run(view.post(_request(hass, {"flow_id": "car-flow", "poll_secret": secret})))
    )


def test_start_rejects_unknown_flow(hass, provider):
    """No device login exists without a flow to sign in."""
    view = WebAuthnDeviceStartView(provider, [ORIGIN])

    response = run(view.post(_request(hass, {"flow_id": "nope", "origin": ORIGIN})))

    assert response.status == HTTPStatus.BAD_REQUEST
    assert _body(response) == {"error": "unknown_flow"}


def test_start_rejects_foreign_origin(hass, provider, flow):
    """The QR code can only point at an origin the passkeys accept."""
    view = WebAuthnDeviceStartView(provider, [ORIGIN])
    body = {"flow_id": "car-flow", "origin": "https://evil.example"}

    response = run(view.post(_request(hass, body)))

    assert response.status == HTTPStatus.BAD_REQUEST
    assert flow.device_login is None


def test_start_returns_qr_and_records_requester(provider, flow, start):
    """The QR code and poll secret are returned, the requester is recorded."""
    assert start["qr"].startswith("<svg")
    assert start["poll_secret"]
    assert start["expires_in"] > 0
    login = flow.device_login
    assert (login.remote, login.user_agent) == ("10.0.0.5", "TeslaBrowser")
    assert provider.async_get_device_login(login.code) == (flow, login)
    # The poll secret never leaves through the QR code.
    assert login.poll_secret not in start["qr"]


def test_restart_invalidates_previous_code(hass, provider, flow, start):
    """A new QR code replaces the earlier one."""
    old_code = flow.device_login.code
    view = WebAuthnDeviceStartView(provider, [ORIGIN])

    run(view.post(_request(hass, {"flow_id": "car-flow", "origin": ORIGIN})))

    assert provider.async_get_device_login(old_code) is None
    assert _poll(hass, provider, start["poll_secret"]) == {"status": "expired"}


def test_device_challenge_kept_off_the_flow(
    hass, provider, flow, start, mock_webauthn_store
):
    """Approving stores its challenge on the device login, not on the flow."""
    view = WebAuthnChallengeView(provider, mock_webauthn_store, RP_ID)

    response = run(view.post(_request(hass, {"device_code": flow.device_login.code})))

    assert response.status == HTTPStatus.OK
    assert len(flow.device_login.challenge) == 32  # noqa: PLR2004
    assert flow.challenge is None


@pytest.mark.usefixtures("passkey_ok")
def test_approval_hands_token_to_requester_only(
    hass, provider, flow, start, mock_webauthn_store
):
    """The approving device gets no token, the polling device gets it once."""
    code = flow.device_login.code
    assert _poll(hass, provider, start["poll_secret"])["status"] == "pending"

    response = _approve(hass, provider, mock_webauthn_store, code)

    assert response.status == HTTPStatus.OK
    assert _body(response) == {"success": True}

    polled = _poll(hass, provider, start["poll_secret"])
    assert polled["status"] == "approved"
    # A lost response can be fetched again, with the same token.
    assert _poll(hass, provider, start["poll_secret"]) == polled
    assert provider.async_redeem_verified_token(polled["token"]) == {
        "user_id": "abc123",
        "username": "Ben",
    }
    # Redeemed once only, and the code cannot be approved again.
    assert provider.async_redeem_verified_token(polled["token"]) is None
    assert provider.async_get_device_login(code) is None


@pytest.mark.usefixtures("passkey_ok", "start")
def test_code_is_single_use(hass, provider, flow, mock_webauthn_store):
    """A second approval with the same code is refused."""
    code = flow.device_login.code
    _approve(hass, provider, mock_webauthn_store, code)

    response = _approve(hass, provider, mock_webauthn_store, code)

    assert response.status == HTTPStatus.BAD_REQUEST
    assert _body(response) == {"error": "device_expired"}


def test_wrong_poll_secret_learns_nothing(hass, provider, flow, start):
    """Polling with a wrong secret neither succeeds nor cancels the login."""
    assert _poll(hass, provider, "guess") == {"status": "expired"}
    assert _poll(hass, provider, start["poll_secret"])["status"] == "pending"


def test_expired_code(hass, provider, flow, start, mock_webauthn_store):
    """Past its lifetime a code can neither be approved nor polled."""
    login = flow.device_login
    login.expires_at = 0
    view = WebAuthnChallengeView(provider, mock_webauthn_store, RP_ID)

    response = run(view.post(_request(hass, {"device_code": login.code})))

    assert _body(response) == {"error": "device_expired"}
    assert _poll(hass, provider, start["poll_secret"]) == {"status": "expired"}
    assert flow.device_login is None


def test_passkey_challenge_retires_qr_code(
    hass, provider, flow, start, mock_webauthn_store
):
    """Using a passkey on the flow itself makes its QR code unusable."""
    code = flow.device_login.code
    view = WebAuthnChallengeView(provider, mock_webauthn_store, RP_ID)

    run(view.post(_request(hass, {"flow_id": "car-flow"})))

    assert provider.async_get_device_login(code) is None
    assert _poll(hass, provider, start["poll_secret"]) == {"status": "expired"}


def test_qr_start_retires_passkey_attempt(hass, provider, flow):
    """Showing a QR code voids a passkey challenge pending on the flow."""
    flow.challenge = b"x" * 32
    view = WebAuthnDeviceStartView(provider, [ORIGIN])

    run(view.post(_request(hass, {"flow_id": "car-flow", "origin": ORIGIN})))

    assert flow.challenge is None


@pytest.mark.usefixtures("start")
def test_no_approval_after_expiry_during_verification(provider, flow):
    """A code that expires while its passkey is verified is not approved."""
    login = flow.device_login
    login.expires_at = 0

    assert not provider.async_approve_device_login(flow, login, "abc123", "Ben")
    assert login.token is None


def test_qr_scales_instead_of_clipping(start):
    """The QR SVG has a viewBox and no fixed size."""
    svg_tag = start["qr"].split(">", 1)[0]
    assert "viewBox" in svg_tag
    assert "width=" not in svg_tag


def test_js_literal_escapes_every_angle_bracket():
    """Text from the requester cannot open a comment or tag in the script."""
    literal = js_literal({"user_agent": "<!--<script></script>"})

    assert "<" not in literal
    assert json.loads(literal) == {"user_agent": "<!--<script></script>"}
