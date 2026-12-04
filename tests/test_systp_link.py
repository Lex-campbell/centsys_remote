"""Tests for the kept-open garage trigger connection (``mqtt_remote.SystpLink``).

The broker and operator are faked: a stand-in paho client records publishes and
answers them the way the operator does, so the press sequence, the stale-session
retry and the movement confirmation run without a network. Needs ``paho-mqtt``
(for the MQTT v5 publish properties) but no Home Assistant install.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
import types
from pathlib import Path

_API = Path(__file__).resolve().parents[1] / "custom_components" / "centsys_remote" / "api"

_pkg = sys.modules.get("centsys_api") or types.ModuleType("centsys_api")
_pkg.__path__ = [str(_API)]
sys.modules["centsys_api"] = _pkg


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"centsys_api.{name}", _API / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"centsys_api.{name}"] = mod
    spec.loader.exec_module(mod)
    return mod


_load("enums")
mqtt_remote = _load("mqtt_remote")

SERIAL = "S1"


class _Msg:
    def __init__(self, topic: str, payload: bytes) -> None:
        self.topic = topic
        self.payload = payload


class FakeOperator:
    """A connected paho stand-in that replies like an SDO5 operator."""

    def __init__(self, link, *, grants: list[bytes], moves: bool = True) -> None:
        self.link = link
        self.grants = list(grants)
        self.moves = moves
        self.published: list[str] = []

    def is_connected(self) -> bool:
        return True

    def subscribe(self, topics):
        threading.Timer(0.01, self.link._on_subscribe, (self, None, 7, [])).start()
        return 0, 7

    def publish(self, topic, payload, qos=0, properties=None):
        self.published.append(topic.split("/", 1)[1])
        kind = topic.split("/", 1)[1]
        reply = None
        if kind == "connectionRequest":
            reply = ("connectionRequestResponse", self.grants.pop(0))
        elif kind == "userRemoteTrigger":
            reply = ("userRemoteTriggerResponse", b"\x01\x01\x02")
        elif kind == "systp":
            reply = ("responseTest", b"\x00\x00")
            if self.moves and payload == b"TRIGGER":
                threading.Timer(
                    0.02, self.link._on_message, (self, None, _Msg(f"{SERIAL}/sysTpUrc", b"\x00\x2e"))
                ).start()
        if reply is not None:
            self.link._on_message(self, None, _Msg(f"{SERIAL}/{reply[0]}", reply[1]))

    def loop_stop(self) -> None:
        pass

    def disconnect(self) -> None:
        pass


def _link(*, grants: list[bytes], moves: bool = True):
    link = mqtt_remote.SystpLink(
        host="h", port=1, conn_client_id="+27:ha-t", user_client_id="+27",
        cert_pem=b"c", key_pem=b"k",
    )
    link.RELEASE_PAUSE = 0.0
    fake = FakeOperator(link, grants=grants, moves=moves)

    def _connect(timeout):
        link._client = fake
        link._connected.set()

    link._connect = _connect
    return link, fake


def _press(link, timeout=0.5):
    return link.trigger(
        serial=SERIAL, cmd01=b"CMD01", systp_auth=b"AUTH", systp_trigger=b"TRIGGER",
        timeout=timeout,
    )


def test_free_session_goes_straight_to_trigger() -> None:
    link, fake = _link(grants=[b"\xff"])
    assert _press(link) is True
    # No up-front release: ask, wake, auth, trigger, then release the session.
    assert fake.published == [
        "connectionRequest", "userRemoteTrigger", "systp", "systp", "disconnect",
    ]


def test_held_session_is_released_then_retried() -> None:
    link, fake = _link(grants=[b"\x00", b"\xff"])
    assert _press(link) is True
    assert fake.published[:3] == ["connectionRequest", "disconnect", "connectionRequest"]


def test_no_free_session_fails_without_triggering() -> None:
    link, fake = _link(grants=[b"\x00"] * 5)
    assert _press(link) is False
    assert "systp" not in fake.published


def test_no_movement_is_a_failure() -> None:
    link, fake = _link(grants=[b"\xff"], moves=False)
    assert _press(link, timeout=0.1) is False


def test_connection_is_reused_across_presses() -> None:
    link, fake = _link(grants=[b"\xff", b"\xff"])
    connects = []
    inner = link._connect
    link._connect = lambda t: (connects.append(t), inner(t))
    assert _press(link) is True
    assert _press(link) is True
    assert len(connects) == 1


def test_closed_link_refuses_presses() -> None:
    link, _fake = _link(grants=[b"\xff"])
    link.close()
    try:
        _press(link)
    except RuntimeError:
        return
    raise AssertionError("a closed link must not press")


def _frame(status: int) -> bytes:
    # Synthetic garage frame: 4-byte header + 44-byte body, status at body[12].
    body = bytearray(44)
    body[12] = status
    return b"\x00\x2e\x00\x00" + bytes(body)


def test_garage_status_from_frame() -> None:
    assert mqtt_remote.garage_status_from_frame(_frame(2)) == "opening"
    assert mqtt_remote.garage_status_from_frame(_frame(1)) == "open"
    assert mqtt_remote.garage_status_from_frame(_frame(4)) == "closing"
    assert mqtt_remote.garage_status_from_frame(_frame(3)) == "closed"
    assert mqtt_remote.garage_status_from_frame(_frame(99)) is None
    assert mqtt_remote.garage_status_from_frame(b"\x00\x2e") is None


def test_status_frames_reach_on_frame_in_and_out_of_a_press() -> None:
    link, _fake = _link(grants=[b"\xff"])
    seen: list[tuple[str, bytes]] = []
    link.on_frame = lambda serial, msg: seen.append((serial, msg.payload))
    assert _press(link) is True
    # A frame outside any press (e.g. the end-of-travel deviceOverview).
    link._on_message(None, None, _Msg(f"{SERIAL}/deviceOverview", _frame(3)))
    link._on_message(None, None, _Msg(f"{SERIAL}/responseTest", b"\x00\x00"))
    assert [s for s, _ in seen] == [SERIAL, SERIAL]
    assert seen[-1][1] == _frame(3)


def test_on_frame_errors_do_not_break_a_press() -> None:
    link, _fake = _link(grants=[b"\xff"])

    def boom(serial, msg):
        raise RuntimeError("consumer bug")

    link.on_frame = boom
    assert _press(link) is True


def test_tagged_garage_overview_decodes_in_full() -> None:
    # The garage tags deviceOverview with its product code (PC); the trigger
    # link's consumer decodes such a frame in full via overview_from_message.
    msg = _Msg(f"{SERIAL}/deviceOverview", _frame(3))
    msg.properties = types.SimpleNamespace(UserProperty=[("PC", "39")])
    assert mqtt_remote.reported_product_code(msg.properties) == 39
    overview = mqtt_remote.overview_from_message(msg)
    assert overview is not None
    assert overview.family == "sdo5"
    assert overview.gate_status == "closed"
