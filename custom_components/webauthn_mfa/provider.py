"""WebAuthn authentication provider for Home Assistant."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import logging
import secrets
import time
from typing import Any
import weakref

import voluptuous as vol

from homeassistant.auth.models import Credentials, UserMeta
from homeassistant.auth.providers import AuthProvider, LoginFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult, UnknownFlow

from .const import PROVIDER_TYPE
from .store import WebAuthnStore

_LOGGER = logging.getLogger(__name__)

# How long a device login QR code stays usable, in seconds.
DEVICE_LOGIN_TTL = 180


@dataclass
class DeviceLogin:
    """A sign-in on one device, waiting to be approved from another.

    The device asking to sign in shows ``code`` as a QR code, and only it
    knows ``poll_secret``. The approving device proves a passkey against
    ``code`` but never receives the login token: that only goes to whoever
    polls with ``poll_secret``, so scanning someone else's QR code cannot
    hand their session to the scanner.
    """

    code: str
    poll_secret: str
    remote: str
    user_agent: str
    expires_at: float
    # Set by WebAuthnChallengeView for the approving device.
    challenge: bytes | None = None
    # Set once the approving device has verified a passkey.
    token: str | None = None

    @property
    def expired(self) -> bool:
        """Return whether the code can no longer be approved."""
        return time.monotonic() >= self.expires_at

    @property
    def expires_in(self) -> int:
        """Return the seconds left before the code expires."""
        return max(0, round(self.expires_at - time.monotonic()))


class WebAuthnAuthProvider(AuthProvider):
    """Auth provider that authenticates users via WebAuthn / FIDO2 passkeys.

    This provider is injected at runtime into ``hass.auth._providers`` by
    ``async_setup``.  It surfaces as the *Passkey / Security Key* button on
    the native HA login page.

    The login flow is a single ``init`` step:
    1.  HA displays a text field (``webauthn_token``).
    2.  Our JS layer silently fills the field and clicks *Submit*.
    3.  ``async_step_init`` redeems the single-use token issued by
        ``WebAuthnVerifyView`` and completes the flow.
    """

    DEFAULT_TITLE = "Passkey / Security Key"

    def __init__(
        self,
        hass: HomeAssistant,
        store: Any,
        webauthn_store: WebAuthnStore,
        config: dict[str, Any],
    ) -> None:
        """Initialise the provider."""
        super().__init__(hass, store, config)
        self.webauthn_store = webauthn_store
        # Login flows in progress, keyed by flow_id. Held weakly so an entry
        # goes away once Home Assistant drops the flow (finished, aborted or
        # cleaned up) and it is garbage collected, so this map can never
        # outgrow core's own.
        self._login_flows: weakref.WeakValueDictionary[str, WebAuthnLoginFlow] = (
            weakref.WeakValueDictionary()
        )
        # Verified-login tokens, mapped to the flow holding the result. The
        # frontend redeems the token from a fresh login flow after redirecting
        # back to /auth/authorize, so it can't be looked up on the redeeming
        # flow itself.
        #
        # This relies on the verifying flow staying alive until the token is
        # redeemed. That holds today: neither the frontend nor core removes an
        # in-progress login flow on its own, and we abort it ourselves once
        # the token is redeemed. If core ever starts expiring login flows, a
        # passkey login would fail with invalid_auth after a slow redirect.
        self._verified_flows: weakref.WeakValueDictionary[str, WebAuthnLoginFlow] = (
            weakref.WeakValueDictionary()
        )
        # Pending device logins, mapped by QR code to the flow they sign in.
        self._device_flows: weakref.WeakValueDictionary[str, WebAuthnLoginFlow] = (
            weakref.WeakValueDictionary()
        )

    @callback
    def async_register_login_flow(self, flow: WebAuthnLoginFlow) -> None:
        """Make *flow* reachable by its flow_id from the HTTP views."""
        self._login_flows[flow.flow_id] = flow

    @callback
    def async_get_login_flow(self, flow_id: str) -> WebAuthnLoginFlow | None:
        """Return the in-progress WebAuthn login flow for *flow_id*, if any."""
        return self._login_flows.get(flow_id)

    @callback
    def async_register_verified_token(
        self, token: str, flow: WebAuthnLoginFlow
    ) -> None:
        """Make the verified result on *flow* redeemable with *token*."""
        self._verified_flows[token] = flow

    @callback
    def async_unregister_verified_token(self, token: str) -> None:
        """Stop *token* from redeeming anything."""
        self._verified_flows.pop(token, None)

    @callback
    def async_redeem_verified_token(
        self, token: str, redeeming_flow: WebAuthnLoginFlow | None = None
    ) -> dict[str, str] | None:
        """Return and clear the verified user for *token* (single use).

        The flow the passkey was verified in has served its purpose once its
        token is redeemed, so it is aborted, unless it is the flow redeeming
        the token (which finishes on its own).
        """
        flow = self._verified_flows.pop(token, None)
        if flow is None:
            return None
        user = flow.async_pop_verified_user(token)
        if user is not None and flow is not redeeming_flow:
            with contextlib.suppress(UnknownFlow):
                self.hass.auth.login_flow.async_abort(flow.flow_id)
        return user

    @callback
    def async_start_device_login(
        self, flow: WebAuthnLoginFlow, remote: str, user_agent: str
    ) -> DeviceLogin:
        """Start a device login on *flow*, replacing any earlier one."""
        self.async_cancel_device_login(flow)
        login = DeviceLogin(
            code=secrets.token_urlsafe(16),
            poll_secret=secrets.token_urlsafe(32),
            remote=remote,
            user_agent=user_agent,
            expires_at=time.monotonic() + DEVICE_LOGIN_TTL,
        )
        flow.device_login = login
        self._device_flows[login.code] = flow
        return login

    @callback
    def async_cancel_device_login(self, flow: WebAuthnLoginFlow) -> None:
        """Drop the device login on *flow*, so its QR code stops working."""
        if flow.device_login is not None:
            self._device_flows.pop(flow.device_login.code, None)
            flow.device_login = None

    @callback
    def async_get_device_login(
        self, code: str
    ) -> tuple[WebAuthnLoginFlow, DeviceLogin] | None:
        """Return the flow and device login a QR *code* can still approve."""
        flow = self._device_flows.get(code)
        login = flow.device_login if flow is not None else None
        if login is None or login.code != code or login.token is not None:
            return None
        if login.expired:
            return None
        return flow, login

    @callback
    def async_approve_device_login(
        self, flow: WebAuthnLoginFlow, login: DeviceLogin, user_id: str, username: str
    ) -> bool:
        """Sign *flow* in as the user who approved *login* (single use).

        Returns False if the login was replaced, cancelled, already approved or
        expired while the passkey was being verified.
        """
        if flow.device_login is not login or login.token is not None:
            return False
        if login.expired:
            return False
        self._device_flows.pop(login.code, None)
        login.token = flow.async_set_verified(user_id, username)
        return True

    # ── AuthProvider interface ────────────────────────────────────────────────

    @property
    def type(self) -> str:
        """Return the provider type identifier."""
        return PROVIDER_TYPE

    @property
    def id(self) -> str | None:
        """Return ``None`` — only one WebAuthn provider is supported."""
        return None

    @property
    def name(self) -> str:
        """Return the label shown on the HA login page."""
        return self.config.get("name", self.DEFAULT_TITLE)

    @property
    def support_mfa(self) -> bool:
        """WebAuthn is a primary authenticator, not a second factor."""
        return False

    async def async_login_flow(self, context: dict[str, Any] | None) -> LoginFlow:
        """Create and return a new login flow instance."""
        return WebAuthnLoginFlow(self)

    async def async_get_or_create_credentials(
        self, flow_result: dict[str, Any]
    ) -> Credentials:
        """Return the existing HA credential pre-linked during passkey registration.

        The credential is created and linked to the correct HA user by
        ``WebAuthnRegisterVerifyView.async_post`` at registration time, so at
        login we simply look it up by ``user_id``.
        """
        user_id: str = flow_result.get("user_id", "")
        username: str = flow_result.get("username", "")

        for credential in await self.async_credentials():
            if credential.data.get("user_id") == user_id:
                return credential

        # Fallback — should not happen if registration completed successfully.
        _LOGGER.warning(
            "WebAuthn: no pre-linked credential found for user_id=%s; "
            "a new (unlinked) credential will be created",
            user_id,
        )
        return self.async_create_credentials({"username": username, "user_id": user_id})

    async def async_user_meta_for_credentials(
        self, credentials: Credentials
    ) -> UserMeta:
        """Return metadata used to create a new HA user (fallback only)."""
        return UserMeta(
            name=credentials.data.get("username", "WebAuthn User"),
            is_active=True,
        )


class WebAuthnLoginFlow(LoginFlow):
    """Single-step login flow for WebAuthn passkey authentication.

    The WebAuthn challenge and the verification result live on the flow
    itself, so they share its lifetime: they cannot outlive the login attempt
    and there is no separate store to grow or clean up.
    """

    def __init__(self, auth_provider: WebAuthnAuthProvider) -> None:
        """Initialise the flow."""
        super().__init__(auth_provider)
        self._auth_provider = auth_provider
        # Set by WebAuthnChallengeView, consumed by WebAuthnVerifyView.
        self.challenge: bytes | None = None
        # Set by WebAuthnVerifyView once the assertion has been verified,
        # together with the only token that can redeem it.
        self._verified_user: dict[str, str] | None = None
        self._verified_token: str | None = None
        # Set by WebAuthnDeviceStartView when this device asks another one to
        # approve its sign-in.
        self.device_login: DeviceLogin | None = None

    @callback
    def async_set_verified(self, user_id: str, username: str) -> str:
        """Record a verified assertion and return the token that redeems it.

        A flow holds at most one verified result. Verifying again replaces it
        and revokes the previous token, so a token always redeems the user it
        was issued for.
        """
        if self._verified_token is not None:
            self._auth_provider.async_unregister_verified_token(self._verified_token)
        token = secrets.token_urlsafe(16)
        self._verified_user = {"user_id": user_id, "username": username}
        self._verified_token = token
        self._auth_provider.async_register_verified_token(token, self)
        return token

    @callback
    def async_pop_verified_user(self, token: str) -> dict[str, str] | None:
        """Return and clear the verified user, if *token* is the one issued."""
        if self._verified_token is None or not secrets.compare_digest(
            token, self._verified_token
        ):
            return None
        user, self._verified_user = self._verified_user, None
        self._verified_token = None
        return user

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the (only) login step.

        The step exposes a ``webauthn_token`` field.  The token is a random
        string issued by ``WebAuthnVerifyView`` after a successful
        cryptographic verification.  The verified result lives on the flow the
        passkey was verified in, which may not be this one: the frontend
        redeems the token from a fresh flow after redirecting back.  Our
        injected JS fills the field automatically so the user never has to
        type it manually.
        """
        # flow_id is only assigned once the flow manager has created us, so
        # register here rather than in __init__.
        self._auth_provider.async_register_login_flow(self)

        schema = vol.Schema({vol.Required("webauthn_token"): str})
        placeholders = {
            "auth_url": f"/api/webauthn_mfa/authenticate?flow_id={self.flow_id}"
        }

        if user_input is not None:
            token = (user_input.get("webauthn_token") or "").strip()

            if not token:
                return self.async_show_form(
                    step_id="init",
                    data_schema=schema,
                    errors={"base": "invalid_auth"},
                    description_placeholders=placeholders,
                )

            result = self._auth_provider.async_redeem_verified_token(token, self)
            if result is None:
                return self.async_show_form(
                    step_id="init",
                    data_schema=schema,
                    errors={"base": "invalid_auth"},
                    description_placeholders=placeholders,
                )

            user_id: str = result.get("user_id", "")
            username: str = result.get("username", "")

            if not user_id and not username:
                return self.async_abort(reason="invalid_auth")

            _LOGGER.info(
                "WebAuthn: authentication successful for user_id=%s (%s)",
                user_id,
                username,
            )
            return await self.async_finish({"username": username, "user_id": user_id})

        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            description_placeholders=placeholders,
        )
