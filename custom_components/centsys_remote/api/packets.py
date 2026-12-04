"""Per-operator MQTT trigger-packet construction for SMART Wi-Fi gates.

Each packet is a 4-byte header plus an obfuscated body, keyed per operator from
the first 4 bytes of its ``macAddress`` (from the device listing), so packets
are rebuilt for each gate. The three packets are cmd 01 (identity), cmd 05 (time
sync) and cmd 03 (activation); the handshake appends the live challenge from
cmd 02 to cmd 03.
"""

from __future__ import annotations

import datetime
import struct

BASE_KEY = bytes.fromhex("38983fba4dbfab9c")

# Trigger activation ids (cmd 03). Garage-door operators use RUN; sliding /
# swing gates use TRG for a full open and PED for a pedestrian opening.
ACTIVATION_TRG = 34
ACTIVATION_PED = 35
ACTIVATION_GDO_RUN = 1

# Toggles Holiday Lock on a gate (the same id both sets and clears it). This is
# deliberately the same id as ``ACTIVATION_GDO_RUN``: the operator reads it by
# family, so on a garage it opens the door instead. Only send it once the family
# is known to be a gate.
ACTIVATION_HOLIDAY_LOCK = 1

# Toggles Keep Open (the same id both sets and clears it). Unlike Holiday Lock,
# this id means keep-open on every family, so it needs no gate-only guard.
ACTIVATION_KEEP_OPEN = 4

_ALGO_VERSION = 1
_KEY_VERSION = 1


def trigger_activation_id(*, is_garage: bool = False) -> int:
    """Return the activation id that opens an operator (RUN for garage, else TRG).

    ``is_garage`` is derived strictly from the live telemetry family (``sdo5``),
    never from ``productType``: the same product type can ship as either a garage
    or a gate, and sending the garage RUN to a gate can trigger the operator's
    Holiday Lockout. TRG is therefore the safe default for anything not positively
    confirmed as a garage.
    """
    return ACTIVATION_GDO_RUN if is_garage else ACTIVATION_TRG


def parse_mac(mac: str | bytes) -> bytes:
    """Return the 4-byte key from a ``macAddress`` string or byte sequence.

    Accepts "AA:BB:CC:DD:EE:FF", "AABBCCDD..", or raw bytes. Raises ValueError
    if fewer than 4 bytes are present.
    """
    if isinstance(mac, str):
        raw = bytes.fromhex(mac.replace(":", "").replace("-", "").strip())
    else:
        raw = bytes(mac)
    if len(raw) < 4:
        raise ValueError(f"MAC too short for key derivation: {mac!r}")
    return raw[:4]


def _key(mac4: bytes) -> bytes:
    return bytes(BASE_KEY[i] ^ mac4[i] if i < 4 else BASE_KEY[i] for i in range(8))


def _xor(data: bytes, key: bytes) -> bytes:
    return bytes(data[i] ^ key[i % len(key)] for i in range(len(data)))


def _header(packet_type: int) -> bytes:
    return bytes([_ALGO_VERSION, _KEY_VERSION, packet_type, 0])


def _phone_parts(phone: str) -> tuple[int, int, int]:
    """Encode the phone number into the three uint32 identity parts."""
    s = phone.replace("+", "")
    n = len(s)
    lower = mid = upper = 0
    for i in range(16, 24):
        if i < n:
            lower |= (ord(s[n - i - 1]) - 48) << (((23 - i) * 4) & 31)
    for i in range(8, 16):
        if i < n:
            mid |= (ord(s[n - i - 1]) - 48) << (((15 - i) * 4) & 31)
    for i in range(0, 8):
        if i < n:
            upper |= (ord(s[n - i - 1]) - 48) << (((7 - i) * 4) & 31)
    return lower & 0xFFFFFFFF, mid & 0xFFFFFFFF, upper & 0xFFFFFFFF


def build_cmd01(phone: str, mac4: bytes) -> bytes:
    """Identity packet built from the account phone number."""
    lower, mid, upper = _phone_parts(phone)
    body = struct.pack("<III", lower, mid, upper)
    return _header(1) + _xor(body, _key(mac4))


def build_cmd05(mac4: bytes, when: datetime.datetime | None = None) -> bytes:
    """Time-sync packet: the current local date/time."""
    dt = when or datetime.datetime.now()
    body = bytes(
        [
            dt.second,
            dt.minute,
            dt.hour,
            dt.weekday(),
            dt.day,
            dt.month - 1,
            dt.year - 2000,
            0,
        ]
    )
    return _header(5) + _xor(body, _key(mac4))


# Activation response codes returned in cmd 04.
ACTIVATION_OK = 1
ACTIVATION_CONFIGURATION_MISMATCH = 7


def build_cmd03_prefix(
    mac4: bytes, config_version: int = 0, activation_id: int = ACTIVATION_TRG
) -> bytes:
    """Activation packet prefix; the live challenge is appended by the handshake.

    ``activation_id`` selects the action (TRG opens the gate). A stricter gate
    rejects a ``config_version`` it disagrees with (see :func:`decode_cmd04`).
    """
    body = struct.pack("<BBH", config_version & 0xFF, 0, activation_id & 0xFFFF)
    return _header(3) + _xor(body, _key(mac4))


def decode_cmd04(mac4: bytes, payload: bytes) -> tuple[int, int]:
    """Decode a cmd 04 response into (response_code, config_version).

    On a configuration mismatch the gate reports the ``config_version`` it
    expects, so the trigger can be retried with that value.
    """
    body = _xor(bytes(payload)[4:], _key(mac4))
    return body[1], body[0]


def build_open_packets(
    phone: str,
    mac: str | bytes,
    *,
    config_version: int = 0,
    when: datetime.datetime | None = None,
) -> tuple[bytes, bytes, bytes]:
    """Build (cmd01, cmd05, cmd03_prefix) for one operator."""
    mac4 = parse_mac(mac)
    return (
        build_cmd01(phone, mac4),
        build_cmd05(mac4, when),
        build_cmd03_prefix(mac4, config_version),
    )


# ---------------------------------------------------------------------------
# systp ("Wireless App") command channel
#
# Garage-door operators (e.g. the SDO5 SMART+) reject the userRemoteTrigger
# "Activation Request" channel above -- the operator logs every such attempt as
# "WiFi Remote Trigger Fail". They actuate only through the app's systp channel
# (the operator logs it as "Door trigger through Wireless App"): an INFRATP
# command frame published to ``<serial>/systp``.
#
# INFRATP frame (ProtocolPacketChunkSending.SerializePacketChunk): a 10-byte
# header then the payload. The logical address and the payload size are stored
# BIG-ENDIAN (the app's Int32ToByteArray reverses them); getting this wrong
# (little-endian) is silently rejected as "not authenticated".
#   [0]    transfer type (2 = data)
#   [1:5]  command logical address, uint32 BE
#   [5:9]  payload size,            uint32 BE
#   [9]    isLastChunk (0 for these single, self-contained commands)
#   [10:]  payload
# ---------------------------------------------------------------------------

# Per-operator command logical addresses (SmartProducts.SDO5 BLE map). The same
# opcodes/addresses are used on the Wi-Fi module as over BLE.
SYSTP_AUTH_MOBILE_PHONE_A = 134217732  # AuthMobilePhoneA: payload = encrypted phone
SYSTP_TRIGGER = 134217816  # Trigger: payload = TriggerInd (u16 LE)
SYSTP_TRIGGER_IND_OPEN = 1  # TRG / full open (toggles open -> stop -> close)

_INFRATP_TYPE_DATA = 2


def build_systp_frame(
    logical_address: int, payload: bytes = b"", *, is_last_chunk: bool = False
) -> bytes:
    """Serialize one INFRATP command frame for the ``<serial>/systp`` topic.

    ``logical_address`` and the payload length are written BIG-ENDIAN; see the
    module notes above. The payload keeps its own byte order.
    """
    return (
        bytes([_INFRATP_TYPE_DATA])
        + struct.pack(">II", logical_address & 0xFFFFFFFF, len(payload))
        + bytes([1 if is_last_chunk else 0])
        + payload
    )


def encrypt_phone_number(phone: str, mac4: bytes) -> bytes:
    """Obfuscate the account number for the systp auth payload (AuthMobilePhoneA).

    Matches the app's ``EncryptPhoneNumber``: per UTF-8 byte, XOR with the
    operator key byte (the first 4 MAC bytes, cycled) then swap the nibbles.
    """
    out = bytearray()
    for i, ch in enumerate(phone.encode()):
        x = ch ^ mac4[i % 4]
        out.append(((x << 4) | (x >> 4)) & 0xFF)
    return bytes(out)


def build_systp_auth(mac4: bytes, phone: str) -> bytes:
    """AuthMobilePhoneA systp frame: authenticate the session as ``phone``."""
    return build_systp_frame(SYSTP_AUTH_MOBILE_PHONE_A, encrypt_phone_number(phone, mac4))


def build_systp_trigger(ind: int = SYSTP_TRIGGER_IND_OPEN) -> bytes:
    """Trigger systp frame: actuate the operator (toggle open/stop/close)."""
    return build_systp_frame(SYSTP_TRIGGER, struct.pack("<H", ind & 0xFFFF))
