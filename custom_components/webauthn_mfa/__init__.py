"""
Configuration
-------------
The integration is set up from the Home Assistant UI, under Settings, Devices
and services, Add integration, WebAuthn / Passkey Authentication. Three values
are stored in the config entry:

* ``rp_id``           — the domain name, without scheme or port.
* ``rp_name``         — the label shown in passkey prompts.
* ``expected_origin`` — the full URL used to reach Home Assistant.

A legacy ``webauthn_mfa`` block in ``configuration.yaml`` is still read once at
startup and imported into a config entry, then a deprecation warning is logged.
The block can be removed afterwards.

Settings are read when the config entry is set up, so a restart is required
after changing them. Changing ``rp_id`` invalidates every registered passkey."
"""

from __future__ import annotations

from collections import OrderedDict
from http import HTTPStatus
from inspect import signature
from ipaddress import ip_address as _parse_ip
import logging
import os
import re
from typing import Any

from aiohttp.web import Response as AiohttpResponse
import voluptuous as vol

from custom_components.webauthn_mfa.frontend_translations import (
    async_get_all_strings,
    js_literal,
)
from homeassistant import data_entry_flow
from homeassistant.components.auth import DOMAIN as AUTH_DOMAIN
from homeassistant.components.auth import indieauth
from homeassistant.components.auth.login_flow import LoginFlowIndexView
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.components.http.data_validator import RequestDataValidator
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.core import HomeAssistant
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.typing import ConfigType

from . import panel as panel_module
from .const import (
    CONF_EXPECTED_ORIGIN,
    CONF_RP_ID,
    CONF_RP_NAME,
    DEFAULT_RP_NAME,
    DOMAIN,
)
from .http_views import (
    WebAuthnAuthenticateView,
    WebAuthnChallengeView,
    WebAuthnDeleteView,
    WebAuthnDevicePollView,
    WebAuthnDeviceStartView,
    WebAuthnListView,
    WebAuthnRegisterChallengeView,
    WebAuthnRegisterVerifyView,
    WebAuthnStringsView,
    WebAuthnVerifyView,
    WebAuthnWellKnownView,
)
from .origins import expected_origins, related_origins
from .provider import WebAuthnAuthProvider
from .store import WebAuthnStore

_LOGGER = logging.getLogger(__name__)

# S256 challenges are always 43 unpadded base64url characters.
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}\Z")

# Core 2026.11+ requires the request origin; older supported cores reject it.
_CLIENT_ID_REQUIRES_REQUEST_ORIGIN = (
    "request_scheme" in signature(indieauth.verify_client_id).parameters
)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required(CONF_RP_ID): cv.string,
                vol.Optional(CONF_RP_NAME, default=DEFAULT_RP_NAME): cv.string,
                vol.Required(CONF_EXPECTED_ORIGIN): vol.All(
                    cv.ensure_list, [cv.string]
                ),
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


# ---------------------------------------------------------------------------
# Custom LoginFlowIndexView
# ---------------------------------------------------------------------------


class WebAuthnLoginFlowIndexView(LoginFlowIndexView):
    """Extend the default ``LoginFlowIndexView`` to intercept WebAuthn flows.

    All non-WebAuthn handlers are forwarded to the original implementation so
    existing login methods continue to work unchanged.
    """

    @RequestDataValidator(
        vol.Schema(
            {
                vol.Required("client_id"): str,
                vol.Required("handler"): vol.Any(str, list),
                vol.Required("redirect_uri"): str,
                vol.Optional("type", default="authorize"): str,
            },
            # Newer cores accept more fields (PKCE). Delegated requests are
            # re-validated by core's own schema, so let them through here.
            extra=vol.ALLOW_EXTRA,
        )
    )
    async def post(self, request: Any, data: dict[str, Any]) -> Any:
        """Create a new login flow, routing WebAuthn flows through our logic."""
        handler = data.get("handler")
        handler_type = handler[0] if isinstance(handler, list) else handler

        if handler_type != "webauthn":
            # Delegate non-webauthn handlers to the HA default implementation.
            return await super().post(request)

        client_id: str = data.get("client_id", "")
        redirect_uri: str = data.get("redirect_uri", "")

        if _CLIENT_ID_REQUIRES_REQUEST_ORIGIN:
            valid_client_id = indieauth.verify_client_id(
                client_id, request_scheme=request.scheme, request_netloc=request.host
            )
        else:
            valid_client_id = indieauth.verify_client_id(client_id)

        if not valid_client_id:
            return self.json_message("Invalid client id", HTTPStatus.BAD_REQUEST)

        context: dict[str, Any] = {
            "request": request,
            "credential_only": data.get("type") == "link_user",
            "redirect_uri": redirect_uri,
        }

        # PKCE (core 2026.10+): mirror core's checks and keep the challenge in
        # the flow context, core stores it with the auth code and checks the
        # code_verifier at /auth/token.
        code_challenge = data.get("code_challenge")
        code_challenge_method = data.get("code_challenge_method")
        if code_challenge is not None or code_challenge_method is not None:
            if not isinstance(code_challenge, str) or not _PKCE_CHALLENGE_RE.match(
                code_challenge
            ):
                return self.json_message(
                    "Invalid code_challenge", HTTPStatus.BAD_REQUEST
                )
            if code_challenge_method != "S256":
                return self.json_message(
                    "Transform algorithm not supported", HTTPStatus.BAD_REQUEST
                )
            context["code_challenge"] = code_challenge
            context["code_challenge_method"] = code_challenge_method

        try:
            context["ip_address"] = _parse_ip(request.remote)
        except ValueError:
            context["ip_address"] = None

        try:
            result = await self._flow_mgr.async_init(
                ("webauthn", None), context=context
            )
        except data_entry_flow.UnknownHandler:
            return self.json_message("Invalid handler", HTTPStatus.NOT_FOUND)

        return await self._async_flow_result_to_response(request, client_id, result)


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Import the legacy configuration.yaml block into a config entry."""
    conf = config.get(DOMAIN)
    if conf is None:
        return True

    _LOGGER.warning(
        "WebAuthn: YAML configuration is deprecated. The settings have been "
        "imported into a config entry, you can now remove the webauthn_mfa "
        "block from configuration.yaml"
    )
    hass.async_create_task(
        hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_IMPORT}, data=conf
        )
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the WebAuthn / Passkey Authentication integration from a config entry."""
    rp_id: str = entry.data[CONF_RP_ID]
    rp_name: str = entry.data.get(CONF_RP_NAME, DEFAULT_RP_NAME)
    # Accept the origin with and without its default port, since the browser
    # decides which spelling it sends. Entries stored before this change are
    # normalised here, so no migration is needed.
    origins: list[str] = expected_origins(entry.data[CONF_EXPECTED_ORIGIN])
    external_origins: list[str] = related_origins(
        entry.data[CONF_EXPECTED_ORIGIN], rp_id
    )
    _LOGGER.debug("WebAuthn: accepted origins %s", origins)

    # 1. Persistent credential store.
    store = WebAuthnStore(hass)
    await store.async_load()
    hass.data[DOMAIN] = {"store": store}

    # 2. Inject the WebAuthn auth provider (appended so native login stays first).
    provider = WebAuthnAuthProvider(
        hass,
        hass.auth._store,  # noqa: SLF001
        store,
        {"type": "webauthn", CONF_RP_ID: rp_id},
    )
    providers: OrderedDict = OrderedDict(hass.auth._providers)  # noqa: SLF001
    providers[(provider.type, provider.id)] = provider
    hass.auth._providers = providers  # noqa: SLF001
    _LOGGER.info("WebAuthn: provider registered (rp_id=%s)", rp_id)

    # 3. Replace the default LoginFlowIndexView so we can intercept WebAuthn
    #    flow creation without breaking other auth providers.
    _replace_login_flow_view(hass)

    # 4. Register HTTP API views.
    if external_origins:
        hass.http.register_view(WebAuthnWellKnownView(external_origins))
    hass.http.register_view(WebAuthnAuthenticateView(provider, rp_id))
    hass.http.register_view(WebAuthnChallengeView(provider, store, rp_id))
    hass.http.register_view(WebAuthnVerifyView(hass, provider, store, rp_id, origins))
    hass.http.register_view(WebAuthnDeviceStartView(provider, origins))
    hass.http.register_view(WebAuthnDevicePollView(provider))
    hass.http.register_view(WebAuthnRegisterChallengeView(store, rp_id, rp_name))
    hass.http.register_view(WebAuthnRegisterVerifyView(hass, store, rp_id, origins))
    hass.http.register_view(WebAuthnListView(store))
    hass.http.register_view(WebAuthnDeleteView(store))
    hass.http.register_view(WebAuthnStringsView())

    # 5. Inject the login helper script into /auth/authorize.
    www_path = os.path.join(os.path.dirname(__file__), "www")
    await _inject_login_script(hass, www_path)

    # 6. Register the post-login JS (loaded on every HA page after login).
    webauthn_js = os.path.join(www_path, "webauthn.js")
    await hass.http.async_register_static_paths(
        [StaticPathConfig("/webauthn_mfa/webauthn.js", webauthn_js, cache_headers=True)]
    )
    add_extra_js_url(hass, "/webauthn_mfa/webauthn.js")

    # 7. Sidebar panel.
    await panel_module.async_setup(hass)

    _LOGGER.info("WebAuthn: setup complete")
    return True


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _replace_login_flow_view(hass: HomeAssistant) -> None:
    """Swap the default ``LoginFlowIndexView`` for our extended version."""
    store_result = hass.data.get(AUTH_DOMAIN)

    router = hass.http.app.router
    target_url = LoginFlowIndexView.url

    # Remove the existing route.
    for resource in list(router._resources):  # noqa: SLF001
        if getattr(resource, "canonical", None) == target_url:
            router._resources.remove(resource)  # noqa: SLF001
            break

    if hasattr(router, "_resource_index"):
        for route in list(router._resource_index.get(target_url, [])):  # noqa: SLF001
            if getattr(route, "canonical", None) == target_url:
                router._resource_index[target_url].remove(route)  # noqa: SLF001

    if store_result is not None:
        hass.http.register_view(
            WebAuthnLoginFlowIndexView(hass.auth.login_flow, store_result)
        )
    else:
        _LOGGER.warning(
            "WebAuthn: auth store_result unavailable — "
            "LoginFlowIndexView not replaced; text-token fallback will be used"
        )


async def _inject_login_script(hass: HomeAssistant, www_path: str) -> None:
    """Patch the ``/auth/authorize`` handler to inline the login helper script."""
    js_path = os.path.join(www_path, "webauthn-login.js")

    def _read_file(path: str) -> str:
        with open(path, encoding="utf-8") as f:
            return f.read()

    js_content: str = await hass.async_add_executor_job(_read_file, js_path)
    i18n = await async_get_all_strings(hass, "login")
    script_tag = (
        f"<script>window.__WEBAUTHN_I18N__={js_literal(i18n)};</script>"
        f'<script type="module">{js_content}</script>'
    )

    for resource in hass.http.app.router._resources:  # noqa: SLF001
        if getattr(resource, "canonical", None) != "/auth/authorize":
            continue
        for route in resource:
            if route.method not in ("GET", "*"):
                continue
            original = route._handler  # noqa: SLF001

            async def _patched(request: Any, _orig=original, _tag=script_tag) -> Any:
                response = await _orig(request)
                try:
                    if hasattr(response, "_path"):

                        def _read_bytes(path: str) -> bytes:
                            with open(path, "rb") as f:
                                return f.read()

                        body: bytes = await request.app["hass"].async_add_executor_job(
                            _read_bytes,
                            str(response._path),  # noqa: SLF001
                        )
                        html = body.decode("utf-8")
                    elif getattr(response, "body", None):
                        html = response.body.decode("utf-8")
                    else:
                        return response

                    if "</body>" in html:
                        html = html.replace("</body>", _tag + "\n</body>")
                        headers = {
                            k: v
                            for k, v in response.headers.items()
                            if k.lower() not in ("content-length", "transfer-encoding")
                        }
                        return AiohttpResponse(
                            text=html, content_type="text/html", headers=headers
                        )
                except Exception:
                    _LOGGER.warning(
                        "WebAuthn: failed to inject script into /auth/authorize",
                        exc_info=True,
                    )
                return response

            route._handler = _patched  # noqa: SLF001
            return

    _LOGGER.warning("WebAuthn: /auth/authorize route not found — script not injected")
