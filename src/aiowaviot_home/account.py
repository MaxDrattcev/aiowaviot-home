"""Token management and data fetching of one WAVIoT HOME account."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp

from .api import WaviotApiError, WaviotAuthError, WaviotClient, WaviotTokens
from .const import HW_TYPE_PHOBOS
from .device import WaviotDevice
from .parser import apply_instant, parse_device_status

_LOGGER = logging.getLogger(__name__)


class WaviotSessionExpiredError(Exception):
    """The session is dead and the stored password no longer works: log in again."""


class WaviotAccount:
    """Hold the current tokens of an account and refresh them when needed.

    When the refresh session is permanently dead, a silent full re-login with the stored
    credentials is tried first; only if that fails too is WaviotSessionExpiredError raised.
    """

    def __init__(
        self,
        client: WaviotClient,
        login: str,
        password: str,
        tokens: WaviotTokens,
        on_tokens_updated: Callable[[WaviotTokens], None] | None = None,
    ) -> None:
        """Initialize the account."""
        self._client = client
        self._login = login
        self._password = password
        self._tokens = tokens
        self._on_tokens_updated = on_tokens_updated
        # The refresh token is single-use: concurrent requests with one expired token must
        # not refresh it one after another, the second refresh would kill the session.
        self._refresh_lock = asyncio.Lock()

    @property
    def jwt(self) -> str:
        """Return the current JWT."""
        return self._tokens.jwt

    @property
    def tokens(self) -> WaviotTokens:
        """Return the current tokens."""
        return self._tokens

    async def async_refresh(self) -> str:
        """Refresh the tokens; on a dead session fall back to a full re-login."""
        try:
            new_tokens = await self._client.refresh_tokens(self._tokens)
        except WaviotApiError as err:
            if not err.is_permanent_session_error:
                raise
            _LOGGER.warning(
                "Refresh token of %s is dead (%s), trying a full re-login", self._login, err
            )
            try:
                new_tokens = await self._client.authorize(self._login, self._password)
            except (WaviotApiError, WaviotAuthError) as reauth_err:
                raise WaviotSessionExpiredError(
                    "The session expired and the stored password was rejected"
                ) from reauth_err
        self._tokens = new_tokens
        if self._on_tokens_updated is not None:
            self._on_tokens_updated(new_tokens)
        return new_tokens.jwt

    async def async_call[T](self, func: Callable[[str], Awaitable[T]]) -> T:
        """Call ``func(jwt)``; on 401 refresh the token and retry once."""
        jwt = self.jwt
        try:
            return await func(jwt)
        except WaviotApiError as err:
            if err.status != 401:
                raise
        async with self._refresh_lock:
            # A neighbour request may have refreshed the token while we waited for the lock.
            jwt = await self.async_refresh() if self.jwt == jwt else self.jwt
        return await func(jwt)

    async def async_get_devices(self) -> list[WaviotDevice]:
        """Return the known devices of the account."""
        raw_devices = await self.async_call(self._client.get_devices)
        devices = (WaviotDevice.from_api(raw) for raw in raw_devices)
        return [device for device in devices if device is not None]

    async def async_get_statuses(self, devices: list[WaviotDevice]) -> dict[str, dict[str, Any]]:
        """Return parsed statuses of the given devices, keyed by modem id.

        Offline devices and devices without data are absent from the result.
        """
        modem_ids = [device.modem_id for device in devices]
        raw_batch = await self.async_call(
            lambda jwt: self._client.get_status_devices_batch(modem_ids, jwt)
        )
        result: dict[str, dict[str, Any]] = {}
        for device in devices:
            status = parse_device_status(device.kind, raw_batch.get(device.modem_id))
            if status is not None:
                result[device.modem_id] = status

        phobos_ids = [
            device.modem_id
            for device in devices
            if device.kind == HW_TYPE_PHOBOS and device.modem_id in result
        ]
        if phobos_ids:
            # The instantaneous profile is a supplement: its failure must not fail the poll.
            try:
                instant = await self.async_call(
                    lambda jwt: self._client.get_instant_batch(phobos_ids, jwt)
                )
            except (WaviotApiError, aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.warning("Failed to get instantaneous values: %s", err)
            else:
                for modem_id, record in instant.items():
                    if modem_id in result:
                        apply_instant(result[modem_id], record)
        return result
