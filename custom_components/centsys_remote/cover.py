"""Cover entity representing the gate's open/closed state.

State comes from ``GetOperatorOverview`` (``operatorStatus``) for steady state,
and from the live MQTT ``deviceOverview`` stream while the gate is moving (see
``CentsysCoordinator.start_live_follow``). The operator is a single-button trigger, so both open
and close pulse the same MQTT trigger (the gate decides direction from its own
state) -- exactly how the physical remote and the app's button behave.

We deliberately do NOT use ``assumed_state`` here: with the live follow keeping
the reported state accurate, HA's default greying (open disabled when open,
close disabled when closed) correctly reflects the real gate position.
"""

from __future__ import annotations

import asyncio
import logging
import time

from homeassistant.components.cover import (
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api.exceptions import CentsysCertExpiredError, CentsysError
from .const import DOMAIN
from .coordinator import CentsysCoordinator
from .entity import (
    CentsysEntity,
    CentsysGsmEntity,
    CentsysSharedEntity,
    async_setup_dynamic_entities,
)

# How long / how often to re-poll a GSM operator's live IO states after a trigger.
LIVE_FOLLOW_SECONDS = 75.0
GSM_LIVE_POLL_SECONDS = 3.0


_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: CentsysCoordinator = hass.data[DOMAIN][entry.entry_id]

    def _factory(serial: str):
        data = coordinator.data.get(serial) or {}
        kind = data.get("kind")
        if kind == "gsm":
            return [CentsysGsmGateCover(coordinator, serial)]
        if kind == "shared":
            access = data.get("shared")
            # Only GSM/ULTRA shares are controllable (SMART shares are read-only,
            # BLE-at-the-gate). A cover needs an open/close action to drive.
            if (
                access is not None
                and access.is_ultra
                and access.gate_action is not None
            ):
                return [CentsysSharedGateCover(coordinator, serial)]
            return []
        return [CentsysGateCover(coordinator, serial)]

    async_setup_dynamic_entities(entry, coordinator, async_add_entities, _factory)


class CentsysGateCover(CentsysEntity, CoverEntity):
    """The gate operator as an HA cover."""

    _attr_device_class = CoverDeviceClass.GATE
    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE
    _attr_name = None  # primary entity -> use the device name

    def __init__(self, coordinator: CentsysCoordinator, serial: str) -> None:
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_gate"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Open the garage trigger connection now, so the first press does not
        # pay for the TLS connect. Only for an operator already known to be a
        # garage -- classifying one here must not wake it.
        if self._known_family() == "garage":
            self.coordinator.async_spawn(
                self._warm_trigger(), name=f"centsys warm trigger {self._serial}"
            )

    async def _warm_trigger(self) -> None:
        try:
            await self.coordinator.client.warm_trigger_link(self._serial)
        except Exception as err:  # noqa: BLE001 - the press connects on demand
            _LOGGER.debug("Garage trigger warm-up failed for %s: %s", self._serial, err)

    @property
    def _status(self):
        data = self._device_data
        return data.get("status") if data else None

    @property
    def _live(self) -> str | None:
        """Live gate status from the coordinator, if still within its TTL."""
        return self.coordinator.live_gate_status(self._serial)

    @property
    def is_closed(self) -> bool | None:
        live = self._live
        if live is not None:
            return live == "closed"
        status = self._status
        return status.is_closed if status else None

    @property
    def is_opening(self) -> bool:
        live = self._live
        if live is not None:
            return live == "opening"
        status = self._status
        return bool(status and status.is_opening)

    @property
    def is_closing(self) -> bool:
        live = self._live
        if live is not None:
            return live == "closing"
        status = self._status
        return bool(status and status.is_closing)

    async def _trigger(self) -> None:
        data = self._device_data or {}
        device = data.get("device")
        mac = getattr(device, "mac_address", None)
        if not mac:
            raise HomeAssistantError(
                "Gate has no MAC address in the cloud device list; cannot build "
                "the trigger packet."
            )
        # RUN must only ever go to a confirmed garage: on a gate the same
        # activation triggers Holiday Lock. Anything not positively a garage
        # (including an operator we can't classify) falls back to the safe TRG.
        is_garage = await self._resolve_family(mac) == "garage"
        try:
            ok = await self.coordinator.client.open_gate(
                self._serial,
                mac=mac,
                is_garage=is_garage,
            )
        except CentsysCertExpiredError as err:
            raise HomeAssistantError(str(err)) from err
        except CentsysError as err:
            raise HomeAssistantError(f"Failed to trigger gate: {err}") from err
        if not ok:
            raise HomeAssistantError(
                "Gate did not acknowledge the trigger (offline or busy?)."
            )
        await self.coordinator.async_request_refresh()
        self.coordinator.note_activation(self._serial)

    async def async_open_cover(self, **kwargs) -> None:
        await self._trigger()

    async def async_close_cover(self, **kwargs) -> None:
        await self._trigger()


class CentsysSharedGateCover(CentsysSharedEntity, CoverEntity):
    """A community / shared-access gate as an HA cover.

    Triggered server-side via the AccessSharing ``SendActivation`` call (the
    recipient has no operator certificate), so there is no live position: the
    cover is ``assumed_state`` and both open and close send the gate action --
    the operator decides direction, like the app's button.
    """

    _attr_device_class = CoverDeviceClass.GATE
    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE
    _attr_assumed_state = True
    _attr_name = None  # primary entity -> use the device (site) name

    def __init__(self, coordinator: CentsysCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        self._attr_unique_id = self._uid("gate")

    @property
    def is_closed(self) -> bool | None:
        # No telemetry for shared gates; leave state unknown (assumed_state
        # keeps both open and close pressable).
        return None

    async def _trigger(self) -> None:
        access = self._access
        action = access.gate_action if access else None
        if access is None or action is None:
            raise HomeAssistantError("This shared gate is no longer available.")
        try:
            await self.coordinator.client.trigger_shared_action(access, action)
        except CentsysError as err:
            raise HomeAssistantError(f"Failed to trigger gate: {err}") from err

    async def async_open_cover(self, **kwargs) -> None:
        await self._trigger()

    async def async_close_cover(self, **kwargs) -> None:
        await self._trigger()


class CentsysGsmGateCover(CentsysGsmEntity, CoverEntity):
    """A legacy GSM/ULTRA gate as an HA cover.

    Operators with a status-feedback input report their live position (via the
    ``AppIOStatesEN`` poll), so the cover greys the open/close buttons to match
    the real state and follows the poll more closely just after a trigger. When
    an operator provides no feedback, the cover falls back to ``assumed_state``
    (both buttons always pressable). Either way, both open and close activate the
    device's gate-trigger IO (a momentary pulse), like the remote/app button.
    """

    _attr_device_class = CoverDeviceClass.GATE
    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE
    _attr_name = None  # primary entity -> use the device name

    def __init__(self, coordinator: CentsysCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        self._attr_unique_id = f"{key}_gate"
        self._polling = False

    @property
    def _live(self) -> str | None:
        """Live gate position from the coordinator, if still within its TTL."""
        return self.coordinator.live_gate_status(self._key)

    @property
    def _gate_state(self) -> str | None:
        """Best current gate position ('open'/'closed'/...), or None if unknown."""
        live = self._live
        if live is not None:
            return live
        status = self._status
        return status.gate_state if status else None

    @property
    def assumed_state(self) -> bool:
        # Only assume state when the operator reports no position feedback.
        return self._gate_state is None

    @property
    def is_closed(self) -> bool | None:
        state = self._gate_state
        return None if state is None else state == "closed"

    @property
    def is_opening(self) -> bool:
        return self._gate_state == "opening"

    @property
    def is_closing(self) -> bool:
        return self._gate_state == "closing"

    def _start_live_poll(self) -> None:
        """Poll the live IO states for one open/close cycle after a trigger."""
        if self._polling:
            return
        device = self._gsm_device
        if device is None:
            return
        self._polling = True

        async def _runner() -> None:
            try:
                deadline = time.monotonic() + LIVE_FOLLOW_SECONDS
                while time.monotonic() < deadline:
                    status = await self.coordinator.client.get_gsm_io_states(
                        device.device_id
                    )
                    if status is not None and status.gate_state is not None:
                        self.coordinator.set_live_gate_status(
                            self._key, status.gate_state
                        )
                    await asyncio.sleep(GSM_LIVE_POLL_SECONDS)
            except Exception:  # noqa: BLE001 - live poll is best-effort
                pass
            finally:
                self._polling = False
                self.coordinator.set_live_gate_status(self._key, None)
                await self.coordinator.async_request_refresh()

        self.coordinator.async_spawn(
            _runner(), name=f"centsys_gsm_follow_{self._key}"
        )

    async def _trigger(self) -> None:
        device = self._gsm_device
        io = device.trigger_io if device else None
        if device is None or io is None:
            raise HomeAssistantError("No trigger button configured for this gate.")
        try:
            await self.coordinator.client.trigger_gsm_activation(
                device.device_id, io.io_number
            )
        except CentsysError as err:
            raise HomeAssistantError(f"Failed to trigger gate: {err}") from err
        # Follow the live status only if this operator actually reports one.
        status = self._status
        if status is not None and status.has_feedback:
            self._start_live_poll()

    async def async_open_cover(self, **kwargs) -> None:
        await self._trigger()

    async def async_close_cover(self, **kwargs) -> None:
        await self._trigger()
