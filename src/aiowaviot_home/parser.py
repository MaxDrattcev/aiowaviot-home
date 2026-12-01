"""Parsing of WAVIoT device statuses by device kind."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from .const import (
    CHARGER_ONLINE_SECONDS_DEFAULT,
    CHARGER_ONLINE_SECONDS_RSSI_50,
    EVSE_ERROR_STATES,
    EVSE_STATE_CHARGING,
    EVSE_STATE_WAITING_START,
    HW_TYPE_AQUA,
    HW_TYPE_BETAR,
    HW_TYPE_GEFEST,
    HW_TYPE_LADOGA,
    HW_TYPE_PHOBOS,
    HW_TYPE_WALLHUB,
    HW_TYPE_WBOX,
)

# Battery-powered devices report rarely, so the offline threshold is large: 2 days.
DEFAULT_ONLINE_SECONDS = 86400 * 2


def _get_float(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0


def _get_optional_float(value: Any) -> float | None:
    """Return a number or None: missing data must not turn into a false 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _get_optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


# Energy A+ per tariff: OBIS 1.0.1.8.{1..4}.255 (as in the mobile app).
_PHOBOS_TARIFF_KEYS = {f"energy_t{i}": f"01000108{i:02d}FF" for i in range(1, 5)}

# Instantaneous profile field (report/history, profile 1.0.94.7.0.255) -> status key.
# Units as in the cloud response: V, A, P/Q/S in W/var/VA, frequency in Hz.
_PHOBOS_INSTANT_FIELDS = {
    "voltage": "32.7.0",
    "voltage_b": "52.7.0",
    "voltage_c": "72.7.0",
    "amperage": "31.7.0",
    "amperage_b": "51.7.0",
    "amperage_c": "71.7.0",
    "power": "21.7.0",
    "power_b": "41.7.0",
    "power_c": "61.7.0",
    "power_sum": "1.7.0",
    "reactive_a": "23.7.0",
    "reactive_b": "43.7.0",
    "reactive_c": "63.7.0",
    "reactive_sum": "3.7.0",
    "apparent_a": "29.7.0",
    "apparent_b": "49.7.0",
    "apparent_c": "69.7.0",
    "apparent_sum": "9.7.0",
    "frequency": "14.7.0",
    "neutral_current": "91.7.0",
}


def apply_instant(status: dict[str, Any], record: dict[str, Any]) -> None:
    """Complete a meter status with the instantaneous profile values.

    Values from the instantaneous profile take priority over the settings keys.
    """
    for key, obis in _PHOBOS_INSTANT_FIELDS.items():
        value = _get_optional_float(record.get(obis))
        if value is not None:
            status[key] = value


def _get_optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return None


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _to_kilo(value: Any) -> float | None:
    """Convert W to kW; None if there is no value."""
    number = _get_optional_float(value)
    return None if number is None else number / 1000


def _minutes_to_hhmm(value: Any) -> str | None:
    """Convert minutes since midnight to HH:MM (charger schedule)."""
    minutes = _get_optional_float(value)
    if minutes is None or not 0 <= minutes < 24 * 60:
        return None
    total = int(minutes)
    return f"{total // 60:02d}:{total % 60:02d}"


def _firmware_version(firmware: dict[str, Any]) -> str | None:
    """Return the controller firmware version in the app format: id.major.minor."""
    parts: list[str] = []
    for key in ("hw_ver_id", "hw_ver_major", "hw_ver_minor"):
        part = _get_optional_float(firmware.get(key))
        if part is None:
            return None
        parts.append(str(int(part)))
    return ".".join(parts)


def _controller_versions(raw: dict[str, Any], *keys: str) -> str | None:
    """Return controller versions joined by commas, as the app info card shows them."""
    versions = [_firmware_version(_as_dict(raw.get(key))) for key in keys]
    present = [version for version in versions if version]
    return ", ".join(present) if present else None


def parse_leak_event(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return the name and time of the last leak sensor event from a water7.event record."""
    if not isinstance(record, dict):
        return None
    entries = _as_dict(record.get("data"))
    entry = _as_dict(entries.get("0")) or next(
        (value for value in entries.values() if isinstance(value, dict)), {}
    )
    name = _get_optional_str(entry.get("name"))
    timestamp = _get_optional_float(record.get("timestamp"))
    if name is None or timestamp is None:
        return None
    return {"name": name, "timestamp": timestamp}


def parse_charge_session(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return the last finished charge session from an electro5.data_profile_charge record.

    Duration is OBIS 0100000809FF (s), per-tariff energy is 0100010801FF and
    0100010802FF (kWh), the time is the record timestamp (session end).
    """
    if not isinstance(record, dict):
        return None
    data = _as_dict(_as_dict(record.get("data")).get("data"))
    timestamp = _get_optional_float(record.get("timestamp"))
    duration = _get_optional_float(data.get("0100000809FF"))
    energy_t1 = _get_optional_float(data.get("0100010801FF"))
    energy_t2 = _get_optional_float(data.get("0100010802FF"))
    if timestamp is None or duration is None or (energy_t1 is None and energy_t2 is None):
        return None
    return {
        "last_session_end": timestamp,
        "last_session_duration": duration,
        "last_session_energy": (energy_t1 or 0.0) + (energy_t2 or 0.0),
    }


def parse_charge_history(records: Any) -> list[dict[str, float]]:
    """Return all finished charge sessions from an electro5.data_profile_charge response.

    Records are sorted by end time ascending: end is the end time (s), duration is the
    duration (s), t1 and t2 are per-tariff energy (kWh).
    Records without time or duration are skipped.
    """
    sessions: list[dict[str, float]] = []
    for record in records if isinstance(records, list) else []:
        data = _as_dict(_as_dict(_as_dict(record).get("data")).get("data"))
        end = _get_optional_float(_as_dict(record).get("timestamp"))
        duration = _get_optional_float(data.get("0100000809FF"))
        t1 = _get_optional_float(data.get("0100010801FF"))
        t2 = _get_optional_float(data.get("0100010802FF"))
        if end is None or duration is None or (t1 is None and t2 is None):
            continue
        sessions.append({"end": end, "duration": duration, "t1": t1 or 0.0, "t2": t2 or 0.0})
    return sorted(sessions, key=lambda session: session["end"])


# Phobos event journal: type=2 is the relay, event 6 is off, 7 is on (the same codes as
# 518/519 = type*256 + event in the instant event stream).
_RELAY_EVENT_TYPE = 2
_RELAY_EVENT_OFF = 6
_RELAY_EVENT_ON = 7


def parse_relay_state(records: Any) -> tuple[bool, float] | None:
    """Return the last relay event of the journal: (is_on, event time) or None.

    The 0.0.96.3.10.255_2 value of the batch status cannot replace this: meters stopped
    updating it long ago and it always reads "on", while the journal is alive.
    """
    newest: tuple[bool, float] | None = None
    for record in records if isinstance(records, list) else []:
        data = record.get("data") if isinstance(record, dict) else None
        for item in data.values() if isinstance(data, dict) else []:
            if not isinstance(item, dict) or item.get("type") != _RELAY_EVENT_TYPE:
                continue
            event = item.get("event")
            timestamp = item.get("timestamp")
            if event not in (_RELAY_EVENT_OFF, _RELAY_EVENT_ON) or not isinstance(
                timestamp, (int, float)
            ):
                continue
            if newest is None or timestamp > newest[1]:
                newest = (event == _RELAY_EVENT_ON, timestamp)
    return newest


# timer0_action is the relay command from the cloud: 2 turns on, 1 turns off.
_RELAY_COMMAND_ON = 2
_RELAY_COMMAND_OFF = 1


def parse_relay_command(records: Any) -> tuple[bool, float] | None:
    """Return the last relay command from EAV timer0_action: (is_on, time) or None."""
    if not isinstance(records, list) or not records or not isinstance(records[0], dict):
        return None
    value = records[0].get("value")
    timestamp = records[0].get("timestamp")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value not in (_RELAY_COMMAND_ON, _RELAY_COMMAND_OFF) or not isinstance(
        timestamp, (int, float)
    ):
        return None
    return value == _RELAY_COMMAND_ON, timestamp


def _get_common(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not raw:
        return None
    common = raw.get("common")
    return common if isinstance(common, dict) else None


def _get_heartbeat_voltage(raw: dict[str, Any]) -> float:
    heartbeat = raw.get("heartbeat")
    if isinstance(heartbeat, dict):
        return _get_float(heartbeat.get("voltage"))
    return 0.0


def _is_offline(common: dict[str, Any] | None) -> bool:
    """No common block means offline; otherwise offline if the data is older than 2 days."""
    if common is None:
        return True
    return time.time() - _get_float(common.get("time_saved")) > DEFAULT_ONLINE_SECONDS


def _is_charger_offline(common: dict[str, Any] | None) -> bool:
    """Offline threshold of a wbox: 20 min when rssi == 50, otherwise 120 min."""
    if common is None:
        return True
    time_saved = _get_float(common.get("time_saved"))
    if "time_saved" not in common:
        return True
    age = time.time() - time_saved
    if age < 0:
        return True
    threshold = (
        CHARGER_ONLINE_SECONDS_RSSI_50
        if _get_float(common.get("rssi")) == 50
        else CHARGER_ONLINE_SECONDS_DEFAULT
    )
    return age >= threshold


def _to_datetime(timestamp: float | None) -> datetime | None:
    """Convert unix seconds to datetime; None for zero, negative or out-of-range values
    (for example milliseconds): one bad device must not break polling of the others."""
    if not timestamp or timestamp <= 0:
        return None
    try:
        return datetime.fromtimestamp(timestamp, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def parse_link_info(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return link diagnostics from `common`: rssi, snr and the last contact time.

    Taken from offline devices too (the last contact matters most for them), so it lives
    apart from parse_device_status. Returns None without `common`.
    """
    common = _get_common(raw)
    if common is None:
        return None
    rssi = _get_optional_float(common.get("rssi"))
    saved = _get_optional_float(common.get("time_saved"))
    return {
        # rssi == 50 of a charger is a service marker, not a signal level (RSSI in dBm is
        # always negative), so positive values are treated as unknown.
        "rssi": rssi if rssi is not None and rssi <= 0 else None,
        "snr": _get_optional_float(common.get("snr")),
        "last_seen": _to_datetime(saved),
    }


def parse_device_status(kind: str, raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return device metrics, or None if the device is offline or has no data."""
    if raw is None:
        return None
    common = _get_common(raw)

    if kind == HW_TYPE_PHOBOS:
        if _is_offline(common):
            return None
        heartbeat = raw.get("heartbeat")
        heartbeat = heartbeat if isinstance(heartbeat, dict) else {}
        version = raw.get("version")
        version = version if isinstance(version, dict) else {}
        return {
            "on": bool(_get_float(raw.get("0.0.96.3.10.255_2"))),
            # Energy is cumulative and the cloud already reports kWh (confirmed against
            # the mobile app), not Wh, despite what the OBIS name may suggest.
            "meter": _get_optional_float(raw.get("0100010800FF")),
            **{
                key: _get_optional_float(raw.get(obis)) for key, obis in _PHOBOS_TARIFF_KEYS.items()
            },
            # Instantaneous values; None when the meter does not send them, not 0.
            "voltage": _get_optional_float(raw.get("0100200700FF")),
            "power": _get_optional_float(raw.get("0100150700FF")),
            "amperage": _get_optional_float(raw.get("01001F0700FF")),
            # Settings: the cloud reports them only after the meter has read them (for
            # example from the app), otherwise the key is absent and the value unknown.
            "instant_period": _get_optional_float(raw.get("1.0.0.8.9.255_2")),
            "power_limit": _get_optional_float(raw.get("0.0.17.0.0.255_3")),
            "time_turn_off": _get_optional_float(raw.get("0.0.17.0.0.255_6")),
            "time_turn_on": _get_optional_float(raw.get("0.0.17.0.0.255_7")),
            "powersharing_enabled": _get_optional_bool(
                _as_dict(raw.get("powersharing")).get("state")
            ),
            "powersharing_max": _to_kilo(_as_dict(raw.get("powersharing")).get("p_max")),
            "battery_voltage": _get_optional_float(heartbeat.get("voltage")),
            "sw_version": _get_optional_str(version.get("sw")),
        }

    if kind == HW_TYPE_AQUA:
        if _is_offline(common):
            return None
        return {
            "meter": _get_float(raw.get("liter_forw_VAL")),
            "voltage": _get_heartbeat_voltage(raw),
        }

    if kind == HW_TYPE_GEFEST:
        if _is_offline(common):
            return None
        # Gefest is a heat meter (Gcal). The reading comes from EAV `value` (like Betar,
        # filled by the caller); settings `full_1` is not used: its scale is unconfirmed.
        return {"meter": None, "voltage": _get_heartbeat_voltage(raw)}

    if kind == HW_TYPE_BETAR:
        if _is_offline(common):
            return None
        # Betar voltage is added separately by the caller from EAV, not here.
        # Gas reading and battery voltage come from EAV (as in the mobile app);
        # `full_1` of the settings response has another scale, so it is not used.
        return {"meter": None, "voltage": None}

    if kind == HW_TYPE_LADOGA:
        if _is_offline(common):
            return None
        return {"voltage": _get_heartbeat_voltage(raw)}

    if kind == HW_TYPE_WALLHUB:
        if _is_offline(common):
            return None
        sensor = _as_dict(raw.get("SSERIAL_CMD_TEMPERATURE"))
        indication = _as_dict(raw.get("SSERIAL_CMD_INDICATION_TIMEOUT"))
        return {
            "temperature": _get_optional_float(sensor.get("temperature")),
            "humidity": _get_optional_float(sensor.get("humidity")),
            # Hub software version is the ESP firmware version, as in the app
            "sw_version": _controller_versions(raw, "CHARGER_DEVICE_EVSE_ESP_FIRMWARE"),
            "indication_timeout": _get_optional_float(indication.get("timeout")),
            "indication_infinite": _get_optional_bool(indication.get("infinite")),
        }

    if kind == HW_TYPE_WBOX:
        if _is_charger_offline(common):
            return None
        short = raw.get("CHARGER_DEVICE_EVSE_SHORT_NEW_CMD")
        if not isinstance(short, dict):
            return None
        state = int(_get_float(short.get("state")))
        temp = _as_dict(raw.get("CHARGER_CMD_GET_TEMPERATURE"))
        settings = _as_dict(raw.get("CHARGER_CMD_CHARGE_SETTINGS"))
        schedule = _as_dict(raw.get("CHARGER_CMD_EVSE_SCHEDULER"))
        heartbeat = _as_dict(raw.get("heartbeat"))
        pair_device = raw.get("pair_device")
        return {
            "state": state,
            "on": state == EVSE_STATE_CHARGING,
            "power": _get_float(short.get("inst_power")),
            "max_power": _get_float(short.get("max_power")),
            "max_power_limit": _get_float(short.get("max_power_limit")),
            "meter": _get_float(short.get("count_power")),
            "temperature": _get_float(temp.get("temperature_avg")),
            "temp_input": _get_optional_float(temp.get("temperature_input")),
            "temp_output": _get_optional_float(temp.get("temperature_output")),
            # Session and state
            "duration": _get_optional_float(short.get("duration")),
            "cable_connected": state in (EVSE_STATE_WAITING_START, EVSE_STATE_CHARGING),
            "problem": state in EVSE_ERROR_STATES,
            # Settings shown in the app. Power in W -> kW.
            "balance_enabled": _get_optional_bool(settings.get("balance_enabled")),
            # The app uses the balancing maximum as the power slider bound
            "max_balancing_power": _to_kilo(settings.get("max_balancing_power")),
            # Charge limits: time in minutes, power W -> kW, case temperature limit in °C
            "charge_time_limit_enabled": _get_optional_bool(
                settings.get("charge_time_limit_enabled")
            ),
            "max_charge_time": _get_optional_float(settings.get("max_charge_time")),
            "charge_power_limit_enabled": _get_optional_bool(
                settings.get("charge_power_limit_enabled")
            ),
            "max_charge_power": _to_kilo(settings.get("max_charge_power")),
            "case_temp_limit": _get_optional_float(settings.get("case_temp_limit")),
            "use_two_tariff_enabled": _get_optional_bool(settings.get("use_two_tariff_enabled")),
            "hour_start_day_tariff": _get_optional_float(settings.get("hour_start_day_tariff")),
            "hour_start_night_tariff": _get_optional_float(settings.get("hour_start_night_tariff")),
            # Schedule
            "schedule_start_enabled": _get_optional_bool(schedule.get("start")),
            "schedule_start_time": _minutes_to_hhmm(schedule.get("start_time")),
            "schedule_stop_enabled": _get_optional_bool(schedule.get("stop")),
            "schedule_stop_time": _minutes_to_hhmm(schedule.get("stop_time")),
            # NFC and the paired meter
            "nfc_cards": _get_optional_float(
                _as_dict(raw.get("CHARGER_CMD_NFC_TAG_RW")).get("total")
            ),
            "nfc_confirmation": _get_optional_bool(
                _as_dict(raw.get("CHARGER_CMD_CHARGE_CONFIRMATION")).get("nfc_accept")
            ),
            "pair_device": None if pair_device is None else str(pair_device),
            # Info: software version (ESP and NVT controllers), battery
            "sw_version": _controller_versions(
                raw, "CHARGER_DEVICE_EVSE_ESP_FIRMWARE", "CHARGER_DEVICE_EVSE_NVT_FIRMWARE"
            ),
            "battery_voltage": _get_optional_float(heartbeat.get("voltage")),
        }

    return None
