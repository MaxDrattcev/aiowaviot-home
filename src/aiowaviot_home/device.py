"""Device model of the WAVIoT HOME cloud."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .const import HW_TYPE_PHOBOS, detect_hw_type

# Phobos model names by hw_type fragment (case-insensitive); the most specific come first.
_PHOBOS_MODELS = (
    ("phobos3ti_wa_nvt_stm", "TEX-3"),
    ("phobos3l_wa_nvt_stm", "TEX-3"),
    ("phobos3", "PHOBOS-3"),
    ("phobosl_wa_nvt_stm", "TEX-1"),
    ("phobosl_wa_stm", "TEX-1"),
)
_PHOBOS_FALLBACK_MODEL = "PHOBOS"

_MODELS = {
    "wbox": "wbox",
    "ladoga": "LA-25",
    "aqua": "Aqua-2",
    "betar": "Betar",
    "gefest": "Gefest",
    "wallhub": "SH-211",
}


def is_three_phase(hw_type: str) -> bool:
    """Return True for three-phase meters (the API has no explicit flag, only the model)."""
    return "phobos3" in hw_type.lower()


@dataclass(frozen=True)
class WaviotDevice:
    """A device of a WAVIoT HOME account."""

    modem_id: str
    hw_type: str
    kind: str

    @property
    def model(self) -> str:
        """Return the human-readable model name."""
        if self.kind == HW_TYPE_PHOBOS:
            lowered = self.hw_type.lower()
            for fragment, model in _PHOBOS_MODELS:
                if fragment in lowered:
                    return model
            return _PHOBOS_FALLBACK_MODEL
        return _MODELS.get(self.kind, self.kind)

    @property
    def three_phase(self) -> bool:
        """Return True for three-phase meters."""
        return is_three_phase(self.hw_type)

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> WaviotDevice | None:
        """Build a device from a raw device record; None for unknown hardware."""
        hw_type = raw.get("hw_type", "")
        kind = detect_hw_type(hw_type)
        if kind is None:
            return None
        return cls(modem_id=str(raw["modem_id"]), hw_type=hw_type, kind=kind)
