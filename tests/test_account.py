"""WaviotAccount: token refresh, re-login and data fetching."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from aiowaviot_home import (
    WaviotAccount,
    WaviotApiError,
    WaviotAuthError,
    WaviotSessionExpiredError,
    WaviotTokens,
)


def _account() -> tuple[WaviotAccount, MagicMock, MagicMock]:
    client = MagicMock()
    client.refresh_tokens = AsyncMock(return_value=WaviotTokens(jwt="new", refresh="r2"))
    client.authorize = AsyncMock(return_value=WaviotTokens(jwt="relogin", refresh="r3"))
    saved = MagicMock()
    account = WaviotAccount(client, "login", "pass", WaviotTokens("old", "r1"), saved)
    return account, client, saved


async def test_concurrent_401_refreshes_token_once() -> None:
    account, client, saved = _account()
    both_got_401 = asyncio.Barrier(2)

    async def call(jwt: str) -> str:
        if jwt == "old":
            await both_got_401.wait()
            raise WaviotApiError(401, "expired")
        return jwt

    results = await asyncio.gather(account.async_call(call), account.async_call(call))

    assert results == ["new", "new"]
    client.refresh_tokens.assert_awaited_once()
    saved.assert_called_once_with(WaviotTokens("new", "r2"))


async def test_non_401_error_is_not_retried() -> None:
    account, client, _ = _account()
    call = AsyncMock(side_effect=WaviotApiError(500, "boom"))

    with pytest.raises(WaviotApiError):
        await account.async_call(call)

    call.assert_awaited_once()
    client.refresh_tokens.assert_not_awaited()


async def test_dead_session_falls_back_to_relogin() -> None:
    account, client, saved = _account()
    client.refresh_tokens.side_effect = WaviotApiError(401, "session closed")

    assert await account.async_refresh() == "relogin"
    client.authorize.assert_awaited_once_with("login", "pass")
    saved.assert_called_once_with(WaviotTokens("relogin", "r3"))


@pytest.mark.parametrize("error", [WaviotAuthError("empty"), WaviotApiError(401, "bad")])
async def test_relogin_failure_expires_session(error: Exception) -> None:
    account, client, _ = _account()
    client.refresh_tokens.side_effect = WaviotApiError(401, "rt invalid sign")
    client.authorize.side_effect = error

    with pytest.raises(WaviotSessionExpiredError):
        await account.async_refresh()


async def test_transient_refresh_error_is_raised_as_is() -> None:
    account, client, _ = _account()
    client.refresh_tokens.side_effect = WaviotApiError(503, "unavailable")

    with pytest.raises(WaviotApiError):
        await account.async_refresh()
    client.authorize.assert_not_awaited()


async def test_get_devices_skips_unknown_hardware() -> None:
    account, client, _ = _account()
    client.get_devices = AsyncMock(
        return_value=[
            {"modem_id": 1, "hw_type": "phobosL_wa_nvt_stm"},
            {"modem_id": 2, "hw_type": "something_else"},
        ]
    )

    devices = await account.async_get_devices()

    assert [(d.modem_id, d.kind, d.model) for d in devices] == [("1", "phobos", "TEX-1")]


async def test_get_statuses_merges_instant_values_and_survives_their_failure() -> None:
    account, client, _ = _account()
    client.get_devices = AsyncMock(return_value=[{"modem_id": 1, "hw_type": "phobosL_wa_stm"}])
    (device,) = await account.async_get_devices()
    import time

    client.get_status_devices_batch = AsyncMock(
        return_value={
            "1": {"common": {"time_saved": time.time()}, "0100010800FF": 5.0},
        }
    )
    client.get_instant_batch = AsyncMock(return_value={"1": {"32.7.0": 231.5}})

    statuses = await account.async_get_statuses([device])
    assert statuses["1"]["meter"] == 5.0
    assert statuses["1"]["voltage"] == 231.5

    for error in (WaviotApiError(500, "boom"), aiohttp.ClientConnectionError(), TimeoutError()):
        client.get_instant_batch.side_effect = error
        statuses = await account.async_get_statuses([device])
        assert statuses["1"]["meter"] == 5.0
