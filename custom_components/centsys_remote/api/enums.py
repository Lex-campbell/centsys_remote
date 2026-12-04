"""Status enums that decode the integers returned by ``GetOperatorOverview``."""

from __future__ import annotations

from enum import IntEnum


class OperatorStatus(IntEnum):
    UNKNOWN = 0
    OPEN = 1
    CLOSED = 2
    PARTLY_OPEN = 3
    PARTLY_CLOSED = 4
    OPENING = 5
    CLOSING = 6


class PowerStatus(IntEnum):
    NORMAL = 0
    LOW = 1
    OFF = 2
    UNKNOWN = 3


class TheftAlarmState(IntEnum):
    ACTIVATED = 0
    CLEARED = 1
    DISABLED = 2


class BeamStatus(IntEnum):
    DISABLED = 0
    NEVER_ACTIVATED = 1
    IO_MADE_BLE_NC = 2
    IO_MADE_BLE_MADE = 3
    IO_MADE_BLE_BROKEN = 4
    IO_MADE_BLE_WAITING = 5
    IO_MADE_BLE_DISCONNECTED = 6
    IO_BROKEN_BLE_NC = 7
    IO_BROKEN_BLE_BROKEN = 8
    IO_BROKEN_BLE_MADE = 9
    IO_BROKEN_BLE_WAITING = 10
    IO_BROKEN_BLE_DISCONNECTED = 11
    IO_NC_BLE_MADE = 12
    IO_NC_BLE_BROKEN = 13
    IO_NC_BLE_WAITING = 14
    IO_NC_BLE_DISCONNECTED = 15
    IO_8K2ERR_BLE_NC = 16
    IO_8K2ERR_BLE_MADE = 17
    IO_8K2ERR_BLE_BROKEN = 18
    IO_8K2ERR_BLE_WAITING = 19
    IO_8K2ERR_BLE_DISCONNECTED = 20
    IO_MADE_BLE_SLEEP = 21
    IO_BROKEN_BLE_SLEEP = 22
    IO_NC_BLE_SLEEP = 23
    IO_8K2ERR_BLE_SLEEP = 24


# Operator families keyed by the product code the operator reports about itself
# (the "PC" field in its live telemetry). This is normalised before lookup. Note
# this is NOT the cloud device listing's ``productType``/``productCode``, which
# are a different numbering; for that fallback see ``family_from_product_type``.
# Prefer this reported code when telemetry is available -- it is authoritative.
_SLIDER_PRODUCT_CODES = frozenset({34, 43, 44, 45})
_SWING_PRODUCT_CODES = frozenset({25})
_GARAGE_PRODUCT_CODES = frozenset({41})


def product_family(code: int | None) -> str | None:
    """Return "slider", "swing" or "garage" for an operator-reported product code.

    Returns None for a code we don't recognise, so callers fall back to the
    telemetry frame shape (or the safe default) rather than guessing.
    """
    if code is None or code < 1:
        return None
    if code < 28:
        internal = code
    elif code == 34:
        internal = 0
    elif code <= 43:
        internal = code + 2
    else:
        return None
    if internal in _SLIDER_PRODUCT_CODES:
        return "slider"
    if internal in _SWING_PRODUCT_CODES:
        return "swing"
    if internal in _GARAGE_PRODUCT_CODES:
        return "garage"
    return None


def gate_or_garage(code: int | None) -> str | None:
    """Collapse a reported product code to the control-relevant distinction.

    Sliders and swings are both "gate" (they share the same activation set);
    garages are "garage". None when the code is unrecognised, so callers take a
    safe default rather than guessing.
    """
    family = product_family(code)
    if family == "garage":
        return "garage"
    if family in ("slider", "swing"):
        return "gate"
    return None


# Cloud device-listing ``productType`` -> operator family. This is the listing's
# own numbering (NOT the operator-reported "PC" code above); the two never share
# a value. It is used only as a fallback when live telemetry is unavailable: a
# battery-backed garage keeps its Wi-Fi telemetry asleep and never reports a PC
# code, so ``product_family`` can't classify it, yet its family is well-defined
# by the model it ships as. The garage types are the sectional-door operators
# (``productType`` 2 = SDO4, 51 = SDO5); every other listed type is a sliding or
# swing gate. Only garage types are enumerated: a non-garage falls through to the
# safe default, so a missing gate type never routes to a garage command.
_GARAGE_PRODUCT_TYPES = frozenset({2, 51})


def family_from_product_type(product_type: int | None) -> str | None:
    """Return "garage" for a sectional-door ``productType``, else None.

    A fallback classifier for the cloud listing's ``productType`` when no live
    telemetry is available (see :func:`product_family`). Returns None for any
    type that is not a known garage, so the caller keeps its safe default rather
    than guessing a gate is a garage.
    """
    if product_type in _GARAGE_PRODUCT_TYPES:
        return "garage"
    return None


def _label(enum_cls: type[IntEnum], value: int | None) -> str | None:
    """Human-friendly lower_snake label for a raw int, or None if unmappable."""
    if value is None:
        return None
    try:
        return enum_cls(value).name.lower()
    except ValueError:
        return None


# The raw BeamStatus encodes both the wired IO line and a BLE mirror in 25
# states; we collapse them to the meaningful physical condition of the beam.
BEAM_STATE_OPTIONS = (
    "disabled",
    "idle",
    "clear",
    "obstructed",
    "not_connected",
    "wiring_error",
    "sleep",
)


def beam_state(value: int | None) -> str | None:
    """Collapse a raw BeamStatus int to a simple beam condition label."""
    if value is None:
        return None
    try:
        name = BeamStatus(value).name
    except ValueError:
        return None
    if name == "DISABLED":
        return "disabled"
    if name == "NEVER_ACTIVATED":
        return "idle"
    if name.endswith("BLE_SLEEP"):
        return "sleep"
    if name.startswith("IO_MADE"):
        return "clear"
    if name.startswith("IO_BROKEN"):
        return "obstructed"
    if name.startswith("IO_NC"):
        return "not_connected"
    if name.startswith("IO_8K2ERR"):
        return "wiring_error"
    return None
