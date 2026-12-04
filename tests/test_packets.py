"""Tests for the trigger-activation selection in ``api/packets.py``.

The module is pure stdlib (no Home Assistant imports), so it is loaded directly
from its file path -- these tests run with plain ``pytest`` and no HA install.

The invariant under test is a safety one: the garage "RUN" activation must only
ever be selected for a telemetry-confirmed garage. Sending RUN to a gate
activates Holiday Lockout, so anything not positively a garage must fall back to
the universal TRG.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_PACKETS = Path(__file__).resolve().parents[1] / "custom_components" / "centsys_remote" / "api" / "packets.py"
_spec = importlib.util.spec_from_file_location("centsys_packets", _PACKETS)
assert _spec and _spec.loader
packets = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(packets)


def test_garage_gets_run() -> None:
    assert packets.trigger_activation_id(is_garage=True) == packets.ACTIVATION_GDO_RUN
    assert packets.ACTIVATION_GDO_RUN == 1


def test_gate_gets_trg() -> None:
    assert packets.trigger_activation_id(is_garage=False) == packets.ACTIVATION_TRG
    assert packets.ACTIVATION_TRG == 34


def test_default_is_safe_trg() -> None:
    # No positive garage signal -> never RUN (which would risk Holiday Lockout).
    assert packets.trigger_activation_id() == packets.ACTIVATION_TRG


def test_product_type_no_longer_selects_run() -> None:
    # productType is unreliable (type 50 ships as both gate and garage), so it
    # must not exist as a RUN fast path any more.
    assert not hasattr(packets, "GDO_PRODUCT_TYPES")


def test_holiday_lock_shares_the_garage_activation_id() -> None:
    # The operator reads this id by family: Holiday Lock on a gate, open on a
    # garage. If these ever diverge the callers' garage guards need revisiting.
    assert packets.ACTIVATION_HOLIDAY_LOCK == packets.ACTIVATION_GDO_RUN == 1


def test_holiday_lock_is_never_the_default_open() -> None:
    # A plain open must never resolve to the Holiday Lock / garage id on a gate.
    assert packets.trigger_activation_id() != packets.ACTIVATION_HOLIDAY_LOCK
    assert packets.trigger_activation_id(is_garage=False) == packets.ACTIVATION_TRG


def test_keep_open_activation_id() -> None:
    # Keep Open uses its own id on every family, distinct from the open ids.
    assert packets.ACTIVATION_KEEP_OPEN == 4
    assert packets.trigger_activation_id() != packets.ACTIVATION_KEEP_OPEN


# --- systp ("Wireless App") command channel ---------------------------------
#
# Garage operators reject the userRemoteTrigger channel and actuate only via a
# systp INFRATP frame. The one subtlety that makes or breaks it: the frame
# header is BIG-ENDIAN (little-endian is silently rejected as NotAuthenticated).
# Vectors below use a synthetic number/key -- never a real account number.

_MAC4 = bytes([0x11, 0x22, 0x33, 0x44])  # synthetic operator key


def test_encrypt_phone_number_algorithm() -> None:
    # Per UTF-8 byte: XOR with the cycled 4-byte key, then swap nibbles.
    #   '0'=0x30 ^ 0x11 = 0x21 -> 0x12
    #   '1'=0x31 ^ 0x22 = 0x13 -> 0x31
    #   '2'=0x32 ^ 0x33 = 0x01 -> 0x10
    #   '3'=0x33 ^ 0x44 = 0x77 -> 0x77
    assert packets.encrypt_phone_number("0123", _MAC4) == bytes([0x12, 0x31, 0x10, 0x77])
    # Zero key leaves only the nibble swap: 'A'=0x41 -> 0x14.
    assert packets.encrypt_phone_number("A", b"\x00\x00\x00\x00") == b"\x14"


def test_systp_frame_header_is_big_endian() -> None:
    # 134217816 = 0x08000058, payload b"\x01\x00" (size 2). Header: type, addr
    # BE, size BE, isLastChunk.
    frame = packets.build_systp_frame(packets.SYSTP_TRIGGER, b"\x01\x00")
    assert frame == bytes.fromhex("0208000058000000020001" "00")
    assert frame[0] == 2
    assert frame[1:5] == (0x08000058).to_bytes(4, "big")
    assert frame[5:9] == (2).to_bytes(4, "big")
    assert frame[9] == 0
    assert frame[10:] == b"\x01\x00"


def test_build_systp_trigger_default_opens() -> None:
    frame = packets.build_systp_trigger()
    assert frame[1:5] == packets.SYSTP_TRIGGER.to_bytes(4, "big")
    # TriggerInd is u16 LITTLE-endian in the payload (open = 1).
    assert frame[10:] == b"\x01\x00"


def test_build_systp_auth_wraps_encrypted_phone() -> None:
    frame = packets.build_systp_auth(_MAC4, "0123")
    assert frame[1:5] == packets.SYSTP_AUTH_MOBILE_PHONE_A.to_bytes(4, "big")
    assert frame[10:] == packets.encrypt_phone_number("0123", _MAC4)
