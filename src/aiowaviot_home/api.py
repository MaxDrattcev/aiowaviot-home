"""Low-level asynchronous client of the WAVIoT HOME cloud API."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import aiohttp

from .const import API_BASE_URL

AUTH_URL = f"{API_BASE_URL}/auth"
DEVICES_URL = f"{API_BASE_URL}/telecom/api/device"
STATUS_URL = f"{API_BASE_URL}/driver_electro5/api/setting"
# Instantaneous meter values (per-phase U/I/P/Q/S, frequency), as the mobile app reads them.
INSTANT_URL = f"{API_BASE_URL}/driver_electro5/api/report/history"
INSTANT_PROFILE = "1.0.94.7.0.255"
INSTANT_LIMIT = "100"
DOWNLINK_URL = f"{API_BASE_URL}/api/dl"
EAV_URL = f"{API_BASE_URL}/api/eav"
ROLL_URL = f"{API_BASE_URL}/api/roll"

MAX_DOWNLINK_ATTEMPTS = 20
DOWNLINK_POLL_INTERVAL = 0.1
DOWNLINK_POLL_STEP = 0.1

# Charger (wbox) commands: 10 attempts, 2 seconds apart, no growing interval.
CHARGER_CMD_NAME = "CHARGER_DEVICE_EVSE_SHORT_NEW_CMD"
CHARGER_ACTION_START = 2
CHARGER_ACTION_STOP = 4
CHARGER_ACTION_SET_POWER = 0
# Charger settings objects: command -> every field the app writes as a whole.
CHARGER_SETTINGS_CMD = "CHARGER_CMD_CHARGE_SETTINGS"
CHARGER_SCHEDULER_CMD = "CHARGER_CMD_EVSE_SCHEDULER"
CHARGER_CONFIRMATION_CMD = "CHARGER_CMD_CHARGE_CONFIRMATION"
CHARGER_OBJECT_FIELDS: dict[str, tuple[str, ...]] = {
    CHARGER_SETTINGS_CMD: (
        "balance_enabled",
        "case_temp_limit",
        "charge_power_limit_enabled",
        "charge_time_limit_enabled",
        "hour_start_day_tariff",
        "hour_start_night_tariff",
        "max_balancing_power",
        "max_charge_power",
        "max_charge_time",
        "use_two_tariff_enabled",
    ),
    CHARGER_SCHEDULER_CMD: ("start", "start_time", "stop", "stop_time"),
    CHARGER_CONFIRMATION_CMD: ("charge_started", "nfc_accept"),
}

# Indication duration of the SmartHub (wallhub).
WALLHUB_INDICATION_CMD = "SSERIAL_CMD_INDICATION_TIMEOUT"

# Numeric settings of the Phobos meter (OBIS commands of the mobile app).
PHOBOS_POWERSHARING_CMD = "powersharing"
# Phobos settings that the cloud reports only after a read command: status key -> command.
PHOBOS_READ_COMMANDS: dict[str, str] = {
    "instant_period": "1.0.0.8.9.255_2",
    "power_limit": "0.0.17.0.0.255_3",
    "time_turn_off": "0.0.17.0.0.255_6",
    "time_turn_on": "0.0.17.0.0.255_7",
    "powersharing_enabled": PHOBOS_POWERSHARING_CMD,
}

CHARGER_POLL_ATTEMPTS = 10
CHARGER_POLL_INTERVAL = 2.0

# Substrings of an API error body meaning the refresh session is permanently dead
# and only a full re-login helps.
_PERMANENT_SESSION_ERRORS = (
    "session closed",
    "rt invalid sign",
    "old or non-existent refresh token",
)


class WaviotApiError(Exception):
    """The API answered with a non-200 status."""

    def __init__(self, status: int, body: str) -> None:
        """Initialize the error."""
        self.status = status
        self.body = body
        super().__init__(f"waviot api error: {status} {body}")

    @property
    def is_permanent_session_error(self) -> bool:
        """Return True if the refresh session is dead for good."""
        lowered = self.body.lower()
        return any(marker in lowered for marker in _PERMANENT_SESSION_ERRORS)


class WaviotAuthError(Exception):
    """The API answered 200 but returned empty tokens: wrong login or password."""


@dataclass
class WaviotTokens:
    """A JWT and its refresh token."""

    jwt: str
    refresh: str

    def to_json(self) -> dict[str, str]:
        """Return the tokens in the wire format of the refresh request."""
        return {"WAVIOT_JWT": self.jwt, "rt": self.refresh}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> WaviotTokens:
        """Build tokens from an auth response, rejecting empty ones."""
        jwt = data.get("WAVIOT_JWT") or ""
        refresh = data.get("rt") or ""
        if not jwt or not refresh:
            raise WaviotAuthError("empty tokens in waviot response")
        return cls(jwt=jwt, refresh=refresh)


def _bearer(jwt: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {jwt}", "no-redirect": "true"}


def _records(data: Any, modem_id: str) -> list[dict[str, Any]]:
    """Return the dict records of a per-modem response, or an empty list."""
    records = data.get(modem_id) if isinstance(data, dict) else None
    if not isinstance(records, list):
        return []
    return [record for record in records if isinstance(record, dict)]


class WaviotClient:
    """Thin asynchronous client of the WAVIoT HOME API."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        """Initialize the client."""
        self._session = session

    async def _get(self, url: str, jwt: str, params: dict[str, str]) -> Any:
        async with self._session.get(url, headers=_bearer(jwt), params=params) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise WaviotApiError(resp.status, text)
            return await resp.json(content_type=None)

    async def authorize(self, login: str, password: str) -> WaviotTokens:
        """Log in with a login and a password."""
        return await self._auth_request({"login": login, "password": password})

    async def refresh_tokens(self, tokens: WaviotTokens) -> WaviotTokens:
        """Exchange tokens for a fresh pair."""
        return await self._auth_request(tokens.to_json())

    async def _auth_request(self, body: dict[str, str]) -> WaviotTokens:
        async with self._session.post(AUTH_URL, json=body) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise WaviotApiError(resp.status, text)
            data = await resp.json(content_type=None)
        return WaviotTokens.from_json(data)

    async def get_devices(self, jwt: str) -> list[dict[str, Any]]:
        """Return the raw device list of the account."""
        data = await self._get(DEVICES_URL, jwt, {"offset": "0", "limit": "128"})
        return data  # type: ignore[no-any-return]

    async def get_status_devices_batch(
        self, modem_ids: list[str], jwt: str
    ) -> dict[str, dict[str, Any]]:
        """Return the raw status of several devices in one request."""
        if not modem_ids:
            return {}
        data = await self._get(STATUS_URL, jwt, {"modem": ",".join(modem_ids)})
        return data  # type: ignore[no-any-return]

    async def get_instant_batch(self, modem_ids: list[str], jwt: str) -> dict[str, dict[str, Any]]:
        """Return the last instantaneous-profile record of each meter.

        The mobile app requests limit=100 and takes the last record. Meters that do not
        send the profile are absent from the result.
        """
        if not modem_ids:
            return {}
        data = await self._get(
            INSTANT_URL,
            jwt,
            {
                "modem": ",".join(modem_ids),
                "profile": INSTANT_PROFILE,
                "limit": INSTANT_LIMIT,
            },
        )
        result: dict[str, dict[str, Any]] = {}
        if not isinstance(data, list):
            return result
        for item in data:
            if not isinstance(item, dict):
                continue
            meterings = item.get("meterings")
            if isinstance(meterings, list) and meterings and isinstance(meterings[-1], dict):
                result[str(item.get("modem"))] = meterings[-1]
        return result

    async def get_latest_eav(self, modem_id: str, jwt: str, obis_code: str) -> float | None:
        """Return the latest EAV value of a device (water, gas and heat readings)."""
        data = await self._get(
            EAV_URL,
            jwt,
            {"type": "value", "obis_code": obis_code, "modem_id": modem_id, "limit": "1"},
        )
        events = _records(data, modem_id)
        if not events:
            return None
        value = events[0].get("value")
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        return float(value)

    async def get_relay_command(self, modem_id: str, jwt: str) -> list[dict[str, Any]]:
        """Return the last timer0_action EAV record (relay command), newest first."""
        data = await self._get(
            EAV_URL,
            jwt,
            {"type": "value", "obis_code": "timer0_action", "modem_id": modem_id, "limit": "1"},
        )
        return _records(data, modem_id)

    async def _get_roll(
        self, modem_id: str, jwt: str, tag: str, limit: int | None
    ) -> list[dict[str, Any]]:
        params = {"modem_id": modem_id, "tag": tag}
        if limit is not None:
            params["limit"] = str(limit)
        data = await self._get(ROLL_URL, jwt, params)
        return _records(data, modem_id)

    async def get_last_leak_event(self, modem_id: str, jwt: str) -> dict[str, Any] | None:
        """Return the last water7.event record of a leak sensor."""
        records = await self._get_roll(modem_id, jwt, "water7.event", 1)
        return records[0] if records else None

    async def get_relay_journal(
        self, modem_id: str, jwt: str, limit: int = 30
    ) -> list[dict[str, Any]]:
        """Return the latest Phobos event journal batches (electro5.event), newest first."""
        return await self._get_roll(modem_id, jwt, "electro5.event", limit)

    async def get_last_charge_session(self, modem_id: str, jwt: str) -> dict[str, Any] | None:
        """Return the newest charging history record of a wbox."""
        records = await self._get_roll(modem_id, jwt, "electro5.data_profile_charge", 1)
        return records[0] if records else None

    async def get_charge_history(self, modem_id: str, jwt: str) -> list[dict[str, Any]]:
        """Return the whole charging history of a wbox (the app filters periods itself)."""
        return await self._get_roll(modem_id, jwt, "electro5.data_profile_charge", None)

    async def set_power_with_timer(
        self, modem_id: str, jwt: str, turn_on: bool, duration: int = 0
    ) -> None:
        """Switch the Phobos relay and wait until the command is executed.

        ``duration`` is the number of seconds after which the relay returns to its
        previous state (0 means never).
        """
        if duration < 0:
            raise ValueError("duration must be >= 0")
        body = {
            "cmd": "timer0",
            "data": {
                "action": 4 if turn_on else 3,
                "duration": duration,
                "number": 0,
                "period": 0,
                "timestamp": int(time.time()) + 86400,
            },
        }
        bd_id = await self._send_downlink(modem_id, jwt, body)
        await self._wait_downlink_executed(modem_id, bd_id, jwt)

    async def _send_downlink(self, modem_id: str, jwt: str, body: dict[str, Any]) -> str:
        headers = {**_bearer(jwt), "Content-Type": "application/json"}
        async with self._session.post(
            DOWNLINK_URL, headers=headers, params={"modem_id": modem_id}, json=body
        ) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise WaviotApiError(resp.status, text)
            data = await resp.json(content_type=None)
            status = resp.status
        modem_data = data.get(modem_id)
        if not modem_data or "bd_id" not in modem_data:
            raise WaviotApiError(status, f"bd_id not found for modem {modem_id}")
        return str(modem_data["bd_id"])

    async def _check_status_with_timer(self, modem_id: str, bd_id: str, jwt: str) -> str:
        data = await self._get(DOWNLINK_URL, jwt, {"modem_id": modem_id, "bd_id": bd_id})
        for item in data.get(modem_id, []):
            if item.get("db_id") == bd_id:
                status = item.get("dl_status")
                if not status:
                    raise WaviotApiError(200, f"empty dl_status for bd_id {bd_id}")
                return str(status)
        raise WaviotApiError(200, f"db_id {bd_id} not found for modem {modem_id}")

    async def _wait_downlink_executed(self, modem_id: str, bd_id: str, jwt: str) -> None:
        interval = DOWNLINK_POLL_INTERVAL
        for _ in range(MAX_DOWNLINK_ATTEMPTS):
            status = await self._check_status_with_timer(modem_id, bd_id, jwt)
            if status == "EXECUTED":
                return
            if status in ("FAILED", "TIMEOUT"):
                raise WaviotApiError(0, f"downlink for device {modem_id} failed: {status}")
            if status in ("PENDING", "WAIT_DATA"):
                interval += DOWNLINK_POLL_STEP
            await asyncio.sleep(interval)
        raise WaviotApiError(0, f"downlink for device {modem_id} exceeded timeout")

    async def charger_start_stop(self, modem_id: str, jwt: str, start: bool) -> None:
        """Start or stop charging on a wbox."""
        action = CHARGER_ACTION_START if start else CHARGER_ACTION_STOP
        await self._send_charger_cmd(modem_id, jwt, CHARGER_CMD_NAME, {"action": action})

    async def charger_set_max_power(self, modem_id: str, jwt: str, max_power_kw: float) -> None:
        """Set the charging power limit of a wbox.

        Mind the units: ``inst_power``/``max_power`` are read in kW, but the API expects
        W on write, hence the multiplication by 1000.
        """
        await self._send_charger_cmd(
            modem_id,
            jwt,
            CHARGER_CMD_NAME,
            {"action": CHARGER_ACTION_SET_POWER, "max_power": max_power_kw * 1000},
        )

    async def _send_charger_cmd(self, modem_id: str, jwt: str, cmd: str, data: Any) -> None:
        bd_id = await self._send_downlink(modem_id, jwt, {"cmd": cmd, "data": data})
        for _ in range(CHARGER_POLL_ATTEMPTS):
            await asyncio.sleep(CHARGER_POLL_INTERVAL)
            status = await self._check_status_with_timer(modem_id, bd_id, jwt)
            if status in ("FAILED", "TIMEOUT"):
                raise WaviotApiError(0, f"charger command for {modem_id} failed: {status}")
            if status == "EXECUTED":
                return
        raise WaviotApiError(0, f"charger command for {modem_id} exceeded timeout")

    async def charger_update_object(
        self, modem_id: str, jwt: str, cmd: str, changes: dict[str, Any]
    ) -> None:
        """Change fields of a charger settings object.

        The app writes these objects as a whole, so the current object is read from the
        cloud, patched and sent with every field. If the current values are unavailable,
        nothing is written: a partial or invented object would wipe the settings.
        """
        fields = CHARGER_OBJECT_FIELDS[cmd]
        unknown = set(changes) - set(fields)
        if unknown:
            raise ValueError(f"unknown fields for {cmd}: {sorted(unknown)}")
        raw = await self.get_status_devices_batch([modem_id], jwt)
        current = (raw.get(modem_id) or {}).get(cmd)
        if not isinstance(current, dict) or any(field not in current for field in fields):
            raise WaviotApiError(
                0, f"{cmd} for {modem_id}: current settings unavailable, refusing to write"
            )
        payload = {field: current[field] for field in fields}
        payload.update(changes)
        await self._send_charger_cmd(modem_id, jwt, cmd, payload)

    async def wallhub_write_indication(self, modem_id: str, jwt: str, data: dict[str, Any]) -> None:
        """Set the SmartHub indication: ``{"timeout": seconds}`` or ``{"infinite": True}``."""
        await self._send_charger_cmd(modem_id, jwt, WALLHUB_INDICATION_CMD, data)

    async def phobos_request_read(self, modem_id: str, jwt: str, cmd: str) -> None:
        """Ask a Phobos meter to read a setting into the cloud (does not wait for it)."""
        await self._send_downlink(modem_id, jwt, {"cmd": cmd, "data": None})

    async def phobos_write_number(self, modem_id: str, jwt: str, obis_cmd: str, value: int) -> None:
        """Write a numeric Phobos setting (the command is an OBIS like 0.0.17.0.0.255_3)."""
        bd_id = await self._send_downlink(modem_id, jwt, {"cmd": obis_cmd, "data": value})
        await self._wait_downlink_executed(modem_id, bd_id, jwt)

    async def phobos_write_powersharing(
        self, modem_id: str, jwt: str, enabled: bool, p_max_kw: float
    ) -> None:
        """Write Phobos power sharing: state plus p_max (W on the wire, kW here)."""
        body = {
            "cmd": PHOBOS_POWERSHARING_CMD,
            "data": {"state": enabled, "p_max": p_max_kw * 1000},
        }
        bd_id = await self._send_downlink(modem_id, jwt, body)
        await self._wait_downlink_executed(modem_id, bd_id, jwt)
