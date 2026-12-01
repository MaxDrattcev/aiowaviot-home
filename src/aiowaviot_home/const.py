"""Constants of the WAVIoT HOME cloud API."""

from __future__ import annotations

API_BASE_URL = "https://api.waviot-home.ru"

HW_TYPE_PHOBOS = "phobos"
HW_TYPE_AQUA = "aqua"
HW_TYPE_GEFEST = "gefest"
HW_TYPE_BETAR = "betar"
HW_TYPE_LADOGA = "ladoga"
HW_TYPE_WALLHUB = "wallhub"
HW_TYPE_WBOX = "wbox"

ALL_HW_TYPES = (
    HW_TYPE_PHOBOS,
    HW_TYPE_AQUA,
    HW_TYPE_GEFEST,
    HW_TYPE_BETAR,
    HW_TYPE_LADOGA,
    HW_TYPE_WALLHUB,
    HW_TYPE_WBOX,
)

# EVSE states of a wbox charger (CHARGER_DEVICE_EVSE_SHORT_NEW_CMD.state).
EVSE_STATE_READY_TO_START = 1
EVSE_STATE_WAITING_START = 3
EVSE_STATE_CHARGING = 4

# State code -> stable machine-readable key. Codes the API does not document map to "unknown".
EVSE_STATE_KEYS: dict[int, str] = {
    EVSE_STATE_READY_TO_START: "free",
    EVSE_STATE_WAITING_START: "waiting_start",
    EVSE_STATE_CHARGING: "charging",
    5: "state_d",
    6: "rcd_error",
    7: "ground_lost",
    8: "overheat",
    9: "paused",
    10: "disabled",
}
EVSE_ERROR_STATES = frozenset({5, 6, 7, 8, 9, 10})

# A wbox is considered offline after 20 minutes when rssi == 50, otherwise after 120 minutes.
CHARGER_ONLINE_SECONDS_RSSI_50 = 20 * 60
CHARGER_ONLINE_SECONDS_DEFAULT = 120 * 60


def evse_state_key(state: int) -> str:
    """Return the machine-readable key of an EVSE state code."""
    return EVSE_STATE_KEYS.get(state, "unknown")


def detect_hw_type(hw_type: str) -> str | None:
    """Detect the device kind from the API ``hw_type`` string.

    The API returns suffixed values such as ``wbox_nvt_wa_stm``, so the match is a
    case-insensitive substring match.
    """
    lowered = hw_type.lower()
    for kind in ALL_HW_TYPES:
        if kind in lowered:
            return kind
    return None
