"""Data update coordinator for Centsys Gate Remote."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import CentsysRemoteClient, enums
from .api.exceptions import CentsysAuthError, CentsysError
from .api.models import SharedAccess, merge_devices, parse_shared_accesses
from .const import (
    AIRTIME_POLL_ATTEMPTS,
    AIRTIME_POLL_INTERVAL,
    CONF_ENABLE_LIVE_LISTENER,
    CONF_MOBILE_NUMBER,
    CONF_PRODUCT_CODES,
    CONF_REGION,
    CONF_TOKEN,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    GSM_SCAN_INTERVAL,
    LIVE_FOLLOW_SECONDS,
    LIVE_STATUS_TTL,
    NO_GATES_HELP_URL,
    SHARED_HELP_URL,
    SHARED_SCAN_INTERVAL,
    TELEMETRY_FORCE_MIN_INTERVAL,
    TELEMETRY_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


def _shape(value: Any) -> str:
    """Describe a response by structure, so diagnostics can be shared safely.

    A short string is one of the gateway's own status messages, so it is kept.
    """
    if isinstance(value, dict):
        return f"dict with keys {sorted(value)}"
    if isinstance(value, list):
        keys = sorted({k for v in value if isinstance(v, dict) for k in v})
        return f"list of {len(value)} entries, keys {keys}"
    if isinstance(value, str):
        return repr(value) if len(value) <= 80 else f"string, {len(value)} chars"
    return type(value).__name__


class CentsysCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Polls the Centsys backend for devices and live operator status.

    The cloud HTTP poll (device list + operator status) runs every
    ``DEFAULT_SCAN_INTERVAL``. Live MQTT telemetry (battery voltage etc.) is
    much heavier, so it is refreshed only every ``TELEMETRY_SCAN_INTERVAL`` and
    cached between cycles; a telemetry failure never fails the HTTP update.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.entry = entry
        session = async_get_clientsession(hass)
        self.client = CentsysRemoteClient(
            entry.data[CONF_MOBILE_NUMBER],
            session=session,
            session_token=entry.data[CONF_TOKEN],
            # Entries created before region support omit this; the client then
            # falls back to the default (ZA) datacentre.
            region=entry.data.get(CONF_REGION),
        )
        self._overview: dict[str, Any] = {}
        # Product codes the operator reported about itself over telemetry, kept
        # per serial so a gate/garage stays classified across restarts and the
        # gaps when telemetry doesn't arrive. Loaded from the config entry.
        self._reported_codes: dict[str, int] = dict(
            entry.data.get(CONF_PRODUCT_CODES) or {}
        )
        # Live gate-status pushed by a cover's follow after a press, keyed by the
        # entity key (Wi-Fi serial or GSM key): (label, monotonic expiry). It
        # takes precedence over the cloud poll while fresh so the cover *and*
        # the operator-status sensor reflect movement in real time.
        self._live_status: dict[str, tuple[str, float]] = {}
        # When the latest cloud poll started (monotonic). A live label past its
        # TTL is held until a poll that started after the TTL replaces it.
        self._poll_started = 0.0
        # Serials currently streaming deviceOverview after a TRG/PED press.
        self._live_following: set[str] = set()
        # -inf, not 0: monotonic() is time since boot, so a zero start would
        # skip the first fetch when HA starts within a poll interval of boot.
        self._last_telemetry = float("-inf")
        # Retry cadence for telemetry, widened on each empty cycle (see
        # _maybe_refresh_telemetry).
        self._telemetry_interval = float(DEFAULT_SCAN_INTERVAL)
        # Set when a user explicitly asks an entity to update, so the next
        # cycle reads MQTT telemetry instead of waiting for its slow cadence.
        self._force_telemetry = False
        self._no_devices_issue = f"no_devices_{entry.entry_id}"
        self._shared_readonly_issue = f"shared_readonly_{entry.entry_id}"
        self._backup_diagnostic_done = False
        # Serials the admin lookup adds over the remote-user list; cached so the
        # discovery notice is logged only when the set changes, not every poll.
        self._admin_only_serials: frozenset[str] = frozenset()
        self._gsm_devices: list[Any] = []
        self._gsm_loaded = False
        self._last_gsm = 0.0
        self._gsm_status: dict[str, Any] = {}
        self._gsm_diag: dict[str, Any] = {}
        self._last_gsm_diag = 0.0
        # Community / shared-access (AccessSharing) sites, refreshed on the slow
        # cadence like GSM; the cached list is reused between refreshes.
        self._shared: list[SharedAccess] = []
        self._shared_loaded = False
        self._last_shared = 0.0
        self._tasks: set[asyncio.Task] = set()
        # The persistent live listener (Wi-Fi), when enabled via options. None
        # means the legacy poll + post-press follow are the telemetry producers.
        self._live_listener: Any = None
        # Garage status frames from the kept-open trigger connection: the first
        # "opening"/"closing" frame of a press arrives only there.
        self.client.set_garage_frame_callback(self._on_garage_frame)

    def async_spawn(self, coro, *, name: str) -> None:
        """Start a best-effort background job owned by this config entry.

        Live follows and airtime polls run for over a minute, so they are
        tracked and cancelled by :meth:`async_shutdown` rather than left talking
        to the backend after the entry has been unloaded or reloaded.
        """
        task = self.hass.async_create_background_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def start_live_sources(self) -> None:
        """Start the persistent live listener if enabled in the entry options.

        The single place the ``CONF_ENABLE_LIVE_LISTENER`` flag is read. When it
        is off, the legacy periodic poll + post-press follow remain the telemetry
        producers; when on, the listener supplies live movement and idle refresh,
        and gates those legacy producers off via ``LiveListener.active``.
        """
        if not self.entry.options.get(CONF_ENABLE_LIVE_LISTENER, False):
            return
        from .live_listener import LiveListener

        self._live_listener = LiveListener(self)
        self._live_listener.start()

    async def async_shutdown(self) -> None:
        """Cancel in-flight background jobs, then stop polling."""
        if self._live_listener is not None:
            # Set the listener's stop event first so its executor thread returns
            # promptly, then cancel the tracked tasks.
            await self._live_listener.async_stop()
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        await self.client.close_trigger_link()
        await super().async_shutdown()

    def set_live_gate_status(self, key: str, label: str | None) -> None:
        """Push (or clear) a live gate-status label and refresh entities.

        Pass ``None`` to drop the live label so entities fall back to the poll.
        Entities must read via :meth:`gate_state` (TTL-aware).
        """
        if label is None:
            self._live_status.pop(key, None)
        else:
            self._live_status[key] = (label, time.monotonic() + LIVE_STATUS_TTL)
        self.async_update_listeners()

    def gate_state(self, key: str) -> str | None:
        """Gate position label for ``key``: the live one while fresh, else the poll's.

        The single source of an operator's open/closed/moving state, so the
        cover and the operator-status sensor can never disagree. None when
        neither source knows.
        """
        live = self._live_status_label(key)
        if live is not None:
            return live
        status = ((self.data or {}).get(key) or {}).get("status")
        return status.gate_state if status is not None else None

    def ingest_overview(
        self,
        serial: str,
        overview: Any,
        *,
        live: bool,
        notify: bool = True,
        counts_as_read: bool = True,
    ) -> None:
        """Single sink for every telemetry producer (poll, follow, on-demand, listener).

        Caches the overview, learns the operator's reported product code, and
        refreshes the per-serial ``data`` entry. When ``live`` it also pushes the
        gate status as the TTL-bounded live position, so a moving gate shows
        immediately. Producers must never touch ``_overview`` or the live-status
        map directly -- this is the seam the live listener feeds and the one the
        legacy poll/follow can be removed behind.

        ``notify`` is False only for the periodic poll, which runs inside the
        coordinator update cycle that notifies listeners itself; live frames and
        on-demand reads notify.

        ``counts_as_read`` is False for frames a garage pushes on the trigger
        link: they say nothing about the other operators, so they must not push
        back the shared telemetry read that also serves the gates.
        """
        if overview is None:
            return
        self._overview[serial] = overview
        if counts_as_read:
            # A real telemetry read counts as one, so the wake cadence doesn't
            # re-wake the operator right after.
            self._last_telemetry = time.monotonic()
        self._remember_product_code(
            serial, getattr(overview, "reported_product_code", None)
        )
        if self.data and serial in self.data:
            self.data[serial]["overview"] = overview
        if live and getattr(overview, "gate_status", None) is not None:
            # set_live_gate_status notifies listeners itself.
            self.set_live_gate_status(serial, overview.gate_status)
        elif notify:
            self.async_update_listeners()

    def _thread_safe_ingest(self, serial: str, overview: Any) -> None:
        """Ingest a frame arriving on an MQTT worker thread, on the event loop.

        Shared by the post-press follow and the live listener so both push their
        frames through :meth:`ingest_overview` (as live positions) safely from
        the network thread.
        """
        if overview is None:
            return
        self.hass.loop.call_soon_threadsafe(
            functools.partial(self.ingest_overview, serial, overview, live=True)
        )

    def _on_garage_frame(self, serial: str, msg: Any) -> None:
        """Ingest a status frame from the garage trigger link (worker thread).

        A ``deviceOverview`` tagged with a known garage product code is decoded
        in full (battery, beams, status ...) like any telemetry frame. Anything
        else -- the ``sysTpUrc`` push that starts a move, an untagged frame, or
        an unrecognised code (which would decode by length, possibly with a
        gate layout) -- updates only the door status, read from the garage
        layout.
        """
        from .api import mqtt_remote

        if msg.topic.endswith("/deviceOverview"):
            code = mqtt_remote.reported_product_code(msg.properties)
            if enums.gate_or_garage(code) == "garage":
                overview = mqtt_remote.overview_from_message(msg)
                if overview is not None:
                    self.hass.loop.call_soon_threadsafe(
                        functools.partial(
                            self.ingest_overview,
                            serial,
                            overview,
                            live=True,
                            counts_as_read=False,
                        )
                    )
                    return
        label = mqtt_remote.garage_status_from_frame(msg.payload)
        if label is None:
            return
        self.hass.loop.call_soon_threadsafe(self.set_live_gate_status, serial, label)

    def set_overview(self, serial: str, overview: Any) -> None:
        """Cache an on-demand MQTT overview and surface it to entities.

        Lets a cover that had no cached telemetry (cold start) store the
        overview it just fetched, so the garage/gate family is known for later
        presses and the pedestrian-button exposure without waiting for the slow
        telemetry poll. Thin wrapper over :meth:`ingest_overview` -- an on-demand
        read, not a live movement frame, so it does not push a live position.
        """
        self.ingest_overview(serial, overview, live=False)

    def _remember_product_code(self, serial: str, code: int | None) -> None:
        """Persist a newly-seen operator-reported product code on the entry."""
        if code is None or self._reported_codes.get(serial) == code:
            return
        self._reported_codes[serial] = code
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={**self.entry.data, CONF_PRODUCT_CODES: dict(self._reported_codes)},
        )

    def learned_product_code(self, serial: str) -> int | None:
        """The product code the operator last reported about itself.

        Persisted per-serial, so it stays available across telemetry gaps and
        restarts. None until the operator has reported one.
        """
        return self._reported_codes.get(serial)

    def learned_family(self, serial: str) -> str | None:
        """"garage" or "gate" from a product code the operator reported before.

        None when we've never seen a code for this serial, so a caller uses the
        safe default rather than guessing.
        """
        return enums.gate_or_garage(self._reported_codes.get(serial))

    def observed_family(self, serial: str) -> str | None:
        """"garage" or "gate" from what the operator itself reported, else None.

        Telemetry cached this run, then a product code it reported before
        (persisted). Unlike :meth:`known_family` this ignores the cloud
        listing's productType, so it is the one to use for decisions that stop
        us reading the operator: a label from the listing must stay correctable
        by the operator's own telemetry.
        """
        overview = self._overview.get(serial)
        if overview is not None:
            if overview.is_garage:
                return "garage"
            if overview.is_gate:
                return "gate"
        return self.learned_family(serial)

    def known_family(self, serial: str, device: Any = None) -> str | None:
        """"garage" or "gate" for this operator without waking it, else None.

        :meth:`observed_family` first, then the cloud listing's productType,
        which only ever answers "garage" (for the garage types) or None.
        ``device`` is the cloud listing entry; looked up from the last poll
        when omitted.
        """
        observed = self.observed_family(serial)
        if observed is not None:
            return observed
        if device is None:
            device = ((self.data or {}).get(serial) or {}).get("device")
        return enums.family_from_product_type(getattr(device, "product_type", None))

    def is_known_gate(self, serial: str) -> bool:
        """Whether this operator is positively known to be a gate (not a garage).

        True from live telemetry or a product code the operator reported before.
        Gate-only controls are created only when this is True, so an operator we
        haven't positively classified (unknown, or a garage) never gets them --
        the Holiday Lock id opens a garage, so guessing wrong would move a door.
        """
        overview = self._overview.get(serial)
        if overview is not None and overview.is_gate:
            return True
        return self.learned_family(serial) == "gate"

    def async_force_telemetry(self) -> None:
        """Let the next update read MQTT telemetry, ignoring its slow cadence.

        Used when a user asks an entity to update, so a change made elsewhere --
        Holiday Lock set from a remote or the app, say -- is picked up on demand.
        ``TELEMETRY_FORCE_MIN_INTERVAL`` still applies as a floor.
        """
        self._force_telemetry = True

    def note_activation(self, serial: str) -> None:
        """Signal that a trigger was just sent to this operator.

        The single hook the cover and pedestrian button call after a successful
        activation. Today it starts a short live-follow of the status stream so
        the open/close cycle shows in real time; when the persistent live
        listener is active it is a no-op (the listener already streams). Entities
        never branch on the mode -- they just report the press here.
        """
        if self._live_listener is not None and self._live_listener.active:
            return
        if self.observed_family(serial) == "garage":
            # The garage pushes its status on the kept-open trigger connection
            # (see _on_garage_frame); a follow would only open a second session.
            return
        self.start_live_follow(serial)

    def start_live_follow(self, serial: str) -> None:
        """Follow the MQTT status stream for one open/close cycle after a press.

        Shared by the Wi-Fi cover and the pedestrian button so both update live
        status through the same path. Concurrent follows for the same serial are
        coalesced.
        """
        if serial in self._live_following:
            return
        data = (self.data or {}).get(serial) or {}
        device = data.get("device")
        mac = getattr(device, "mac_address", None)
        self._live_following.add(serial)

        def _on_overview(overview) -> None:  # called from a worker thread
            # The stream is already open, so keep the whole frame (battery,
            # beams, Holiday Lock bit) as a live position via the shared sink.
            self._thread_safe_ingest(serial, overview)

        async def _runner() -> None:
            try:
                await self.client.follow_overview(
                    serial,
                    callback=_on_overview,
                    duration=LIVE_FOLLOW_SECONDS,
                    mac=mac,
                )
            except Exception:  # noqa: BLE001 - live follow is best-effort
                pass
            finally:
                self._live_following.discard(serial)
                # Hand over to the cloud poll. The live label is NOT dropped
                # here: the cloud status can still be the stale mid-travel
                # value, so the label stays until a poll that started after its
                # TTL replaces it (see _live_status_label).
                await self.async_request_refresh()

        self.async_spawn(_runner(), name=f"centsys_follow_{serial}")

    def _live_status_label(self, key: str) -> str | None:
        """The live gate-status label for ``key`` if still within its TTL."""
        entry = self._live_status.get(key)
        if entry is None:
            return None
        label, expiry = entry
        if time.monotonic() < expiry:
            return label
        # Past its TTL. The cloud status fetched while the door moved is stale
        # (it once showed a closed garage as "open"), so keep the last real
        # position until a poll that started after the TTL has replaced it.
        if self._poll_started > expiry:
            del self._live_status[key]
            return None
        return label

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        poll_started = time.monotonic()
        try:
            devices = await self.client.get_devices()
            # Union a second discovery source: operators where this number is an
            # admin (a separate authority from the remote-user list; each can
            # list operators the other omits). Tolerant, and deduped by serial.
            admin_devices = await self.client.get_admin_devices()
            remote_serials = {d.serial_number for d in devices}
            devices = merge_devices(devices, admin_devices)
            admin_only = frozenset(
                d.serial_number
                for d in admin_devices
                if d.serial_number and d.serial_number not in remote_serials
            )
            if admin_only != self._admin_only_serials:
                self._admin_only_serials = admin_only
                if admin_only:
                    _LOGGER.info(
                        "Admin lookup surfaced operator(s) not in the "
                        "remote-user list: %s",
                        sorted(admin_only),
                    )
            serials = [d.serial_number for d in devices if d.serial_number]
            statuses = {}
            if serials:
                for status in await self.client.get_operator_overview(serials):
                    statuses[status.operator_serial_number] = status
                    # Diagnostic aid for "theft alarm: Unknown": log the raw
                    # value so an absent field (None) can be told apart from an
                    # unmapped enum code for this operator model.
                    _LOGGER.debug(
                        "Operator %s: theftAlarmState=%r -> %s",
                        status.operator_serial_number,
                        status.theft_alarm_state,
                        status.theft_alarm_state_label,
                    )
            # Only a poll that fetched fresh cloud status may replace a held
            # live label; a failed one leaves the old (stale) data in place.
            self._poll_started = poll_started
        except CentsysAuthError as err:
            # Token rejected -> prompt the user to sign in again.
            raise ConfigEntryAuthFailed(str(err)) from err
        except CentsysError as err:
            raise UpdateFailed(str(err)) from err

        await self._maybe_refresh_telemetry(devices)
        await self._maybe_refresh_gsm()
        await self._refresh_gsm_status()
        await self._maybe_refresh_gsm_diag()
        await self._maybe_refresh_shared()

        data: dict[str, dict[str, Any]] = {
            d.serial_number: {
                "kind": "wifi",
                "device": d,
                "status": statuses.get(d.serial_number),
                "overview": self._overview.get(d.serial_number),
                "live_status": self._live_status_label(d.serial_number),
            }
            for d in devices
            if d.serial_number
        }
        for gsm in self._gsm_devices:
            data[gsm.key] = {
                "kind": "gsm",
                "gsm_device": gsm,
                "status": self._gsm_status.get(gsm.key),
                "diag": self._gsm_diag.get(gsm.key),
                "live_status": self._live_status_label(gsm.key),
            }

        has_readonly_shared = False
        for shared in self._shared:
            # Skip a share owned by this same account: the owner already has the
            # gate via GetDevices, so surfacing it again would double it up (and
            # collide with the recipient's copy in a multi-account HA).
            if shared.is_owned_by(self.client.mobile_number):
                continue
            # A shared SMART (Wi-Fi) gate is opened by the app over Bluetooth at
            # the gate, so HA can't drive it -- surface it read-only (share info
            # only, no controls) and flag the limitation via a repair. GSM/ULTRA
            # shares are triggered through the cellular gateway, so they are
            # fully controllable. The entity factories key off ``is_ultra``.
            data[shared.key] = {
                "kind": "shared",
                "shared": shared,
            }
            if not shared.is_ultra:
                has_readonly_shared = True

        has_devices = bool(data)
        if not has_devices:
            await self._log_backup_diagnostic()
        self._update_no_devices_issue(has_devices)
        self._update_shared_readonly_issue(has_readonly_shared)

        return data

    def dismiss_no_devices_issue(self) -> None:
        """Clear this integration's repair issues (e.g. on unload)."""
        ir.async_delete_issue(self.hass, DOMAIN, self._no_devices_issue)
        ir.async_delete_issue(self.hass, DOMAIN, self._shared_readonly_issue)

    def _update_no_devices_issue(self, has_devices: bool) -> None:
        """Raise or clear the repair explaining an account with no linked gates.

        This is a standing configuration problem the user has to fix in the
        official app, not a one-off alert, so it belongs in Repairs. New gates
        are picked up on the next poll and the issue clears itself.
        """
        if has_devices:
            ir.async_delete_issue(self.hass, DOMAIN, self._no_devices_issue)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._no_devices_issue,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="no_gates_linked",
            learn_more_url=NO_GATES_HELP_URL,
        )

    def _update_shared_readonly_issue(self, has_readonly_shared: bool) -> None:
        """Raise or clear the notice that a shared SMART gate is read-only.

        A gate shared with this number over SMART/Wi-Fi can only be opened from
        the app over Bluetooth at the gate, so HA shows its access details but
        can't control it. This isn't user-fixable -- it's how Centurion shares
        Wi-Fi gates -- so it's a non-fixable informational repair, matching the
        ``no_gates_linked`` pattern. It clears itself if the share goes away.
        """
        if not has_readonly_shared:
            ir.async_delete_issue(self.hass, DOMAIN, self._shared_readonly_issue)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._shared_readonly_issue,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="shared_smart_readonly",
            learn_more_url=SHARED_HELP_URL,
        )

    async def _log_backup_diagnostic(self) -> None:
        """Diagnose an account with no Wi-Fi gates (once per session).

        ``GetDevicesByRemoteUserNumber`` only returns SMART Wi-Fi operators
        where this number is a linked *remote user*. GSM/ULTRA units (and older
        non-Wi-Fi motors reached via an add-on module) live on the legacy GWeb
        gateway instead. This probes both fallback sources and logs what the
        backend holds, so a user can enable debug logging and share it.
        (Community / shared-access sites are handled by ``_maybe_refresh_shared``,
        which runs every poll regardless of whether owned gates exist.)
        """
        if self._backup_diagnostic_done:
            return
        self._backup_diagnostic_done = True
        await self._log_legacy_config()
        await self._log_gweb_backup()

    async def _maybe_refresh_shared(self) -> None:
        """Refresh the community / shared-access (AccessSharing) sites.

        Rate-limited to ``SHARED_SCAN_INTERVAL``; the cached list is reused
        between refreshes and a failure keeps the previous value. Runs for every
        account (not just empty ones), so a shared gate surfaces alongside any
        owned or GSM gates.
        """
        now = time.monotonic()
        if self._shared_loaded and (now - self._last_shared) < SHARED_SCAN_INTERVAL:
            return
        self._last_shared = now
        try:
            raw = await self.client.get_shared_accesses()
        except Exception as err:  # noqa: BLE001 - shared access is best-effort
            _LOGGER.debug("Shared-access fetch failed: %s", err)
            return

        self._shared = parse_shared_accesses(raw)
        self._shared_loaded = True

        if not self._shared:
            _LOGGER.debug("No community / shared-access sites for this number.")
            return

        summary = ", ".join(
            f"{s.device_name or s.guid or '?'} "
            f"[{', '.join(a.name for a in s.actions) or 'no actions'}]"
            for s in self._shared
        )
        _LOGGER.debug(
            "Found %d community / shared-access site(s): %s",
            len(self._shared),
            summary,
        )

    async def _log_legacy_config(self) -> None:
        """Log the legacy GWeb device config (GSM/ULTRA devices show up here)."""
        try:
            buttons = await self.client.get_buttons()
        except Exception as err:  # noqa: BLE001 - purely diagnostic
            _LOGGER.debug("Legacy config diagnostic fetch failed: %s", err)
            return

        if isinstance(buttons, list) and buttons:
            _LOGGER.info(
                "No Wi-Fi gates for this number, but the legacy GWeb gateway "
                "returned %s configured button(s) - this looks like a GSM/ULTRA "
                "or non-Wi-Fi device, which this integration does not control "
                "yet. Field names logged at debug level.",
                len(buttons),
            )
            _LOGGER.debug("Legacy GWeb device config: %s", _shape(buttons))
        else:
            _LOGGER.info(
                "Legacy GWeb gateway returned no configured devices for this "
                "number either (response: %s).",
                _shape(buttons),
            )

    async def _log_gweb_backup(self) -> None:
        """Log the account's GWeb app backup (the app's restore source)."""
        try:
            backup = await self.client.get_backup()
        except Exception as err:  # noqa: BLE001 - purely diagnostic
            _LOGGER.debug("Backup diagnostic fetch failed: %s", err)
            return

        if not backup:
            _LOGGER.info("No cloud backup is stored for this number.")
            return

        operators = None
        if isinstance(backup, dict):
            blob = backup.get("SerializedVersionedBackup") or backup.get("Backup")
            decoded = backup
            if isinstance(blob, str):
                try:
                    decoded = json.loads(blob)
                except (json.JSONDecodeError, ValueError):
                    decoded = backup
            if isinstance(decoded, dict):
                operators = decoded.get("Operators") or decoded.get("Devices")

        count = len(operators) if isinstance(operators, list) else "unknown"
        _LOGGER.info(
            "A cloud backup exists for this number (operators in backup: %s).",
            count,
        )
        _LOGGER.debug("GWeb app backup: %s", _shape(backup))

    async def _maybe_refresh_gsm(self) -> None:
        """Refresh the legacy GSM/ULTRA device list, best-effort.

        Rate-limited to ``GSM_SCAN_INTERVAL``; the cached list is reused between
        refreshes and a failure keeps the previous value. Wi-Fi-only accounts
        simply get an empty list here.
        """
        now = time.monotonic()
        if self._gsm_loaded and (now - self._last_gsm) < GSM_SCAN_INTERVAL:
            return
        self._last_gsm = now
        try:
            self._gsm_devices = await self.client.get_gsm_config()
            self._gsm_loaded = True
        except Exception as err:  # noqa: BLE001 - legacy config is best-effort
            _LOGGER.debug("GSM config fetch failed: %s", err)

    async def _refresh_gsm_status(self) -> None:
        """Refresh live IO states (gate position) for each GSM/ULTRA device.

        The ``AppIOStatesEN`` poll is lightweight (no auth, short timeout) and is
        the same status feed the app uses. Failures are swallowed and keep the
        previous value; a device with no status-feedback input simply never
        reports a gate position.
        """
        for gsm in self._gsm_devices:
            status = await self._fetch_gsm_status(gsm.device_id)
            if status is not None:
                self._gsm_status[gsm.key] = status
                _LOGGER.debug(
                    "GSM %s (id=%s) IO states=%s -> gate=%s (online=%s)",
                    gsm.name,
                    gsm.device_id,
                    status.io_states,
                    status.gate_state,
                    status.online,
                )

    async def _fetch_gsm_status(self, device_id: int | str) -> Any:
        """Fetch one GSM device's live IO states, best-effort (returns None on error)."""
        try:
            return await self.client.get_gsm_io_states(device_id)
        except Exception as err:  # noqa: BLE001 - status poll is best-effort
            _LOGGER.debug("GSM IO-state fetch failed for %s: %s", device_id, err)
            return None

    async def _maybe_refresh_gsm_diag(self) -> None:
        """Refresh GSM diagnostics (voltage/signal/airtime) on the slow cadence."""
        now = time.monotonic()
        if self._gsm_diag and (now - self._last_gsm_diag) < TELEMETRY_SCAN_INTERVAL:
            return
        self._last_gsm_diag = now
        for gsm in self._gsm_devices:
            try:
                diag = await self.client.get_gsm_status(gsm.device_id)
            except Exception as err:  # noqa: BLE001 - diagnostics are best-effort
                _LOGGER.debug("GSM diagnostics fetch failed for %s: %s", gsm.device_id, err)
                continue
            if diag is not None:
                self._gsm_diag[gsm.key] = diag

    def async_schedule_airtime_refresh(self, key: str, device_id: int | str) -> None:
        """Poll cached diagnostics after an on-demand airtime request.

        The balance answer lands a little after it is queued, so refresh in the
        background until the tokens appear (or attempts run out).
        """
        self.async_spawn(
            self._poll_airtime(key, device_id), name=f"{DOMAIN}_airtime_{key}"
        )

    async def _poll_airtime(self, key: str, device_id: int | str) -> None:
        for _ in range(AIRTIME_POLL_ATTEMPTS):
            await asyncio.sleep(AIRTIME_POLL_INTERVAL)
            try:
                diag = await self.client.get_gsm_status(device_id)
            except Exception as err:  # noqa: BLE001 - best-effort follow-up poll
                _LOGGER.debug("Airtime follow-up fetch failed for %s: %s", device_id, err)
                continue
            if diag is None:
                continue
            self._gsm_diag[key] = diag
            self._last_gsm_diag = time.monotonic()
            if self.data and key in self.data:
                self.data[key]["diag"] = diag
            self.async_update_listeners()
            if diag.call_tokens is not None or diag.sms_tokens is not None:
                return

    async def _maybe_refresh_telemetry(self, devices: list[Any]) -> None:
        """Refresh cached MQTT telemetry for Wi-Fi operators, best-effort.

        Each fetch opens a TLS session and wakes the operator's radio, so it is
        rate-limited to ``TELEMETRY_SCAN_INTERVAL`` once values are flowing.
        Before that it retries at the poll interval so a fresh install fills in
        quickly, doubling the wait after every cycle that yields nothing -- an
        operator that is asleep, offline or has no MAC would otherwise be woken
        every poll, forever. Failures are expected and keep the cached values.
        """
        # The persistent listener supplies live movement and its own periodic
        # idle wake, so the legacy poll stands down while it is connected.
        if self._live_listener is not None and self._live_listener.active:
            self._force_telemetry = False
            return

        now = time.monotonic()
        forced, self._force_telemetry = self._force_telemetry, False
        interval = (
            float(TELEMETRY_FORCE_MIN_INTERVAL) if forced else self._telemetry_interval
        )
        if (now - self._last_telemetry) < interval:
            return
        self._last_telemetry = now

        got_any = False
        for device in devices:
            serial = device.serial_number
            if not serial or not getattr(device, "is_wifi_device", False):
                continue
            if self.observed_family(serial) == "garage":
                # A garage keeps its telemetry asleep: the wake never gets an
                # answer and only blocks this loop for the full read timeout.
                # Its status and telemetry arrive on the trigger connection
                # instead (see _on_garage_frame). Skipped only once the operator
                # itself has said it is a garage, never on productType alone.
                continue
            try:
                overview = await self.client.get_overview(
                    serial, mac=getattr(device, "mac_address", None)
                )
            except CentsysError as err:
                _LOGGER.debug("Telemetry fetch failed for %s: %s", serial, err)
                continue
            except Exception as err:  # noqa: BLE001 - telemetry is best-effort
                _LOGGER.debug("Telemetry error for %s: %s", serial, err)
                continue
            if overview is not None:
                got_any = True
                # Funnel through the single sink (no per-frame notify: the update
                # cycle notifies at the end); learns product codes and refreshes
                # the cached data like the on-demand and live paths.
                self.ingest_overview(serial, overview, live=False, notify=False)
                # Diagnostic aid for "battery voltage: Unknown" reports: log the
                # decoded family and raw battery value so a genuine 0 (no
                # battery) can be told apart from a value that failed to decode.
                _LOGGER.debug(
                    "Telemetry %s: family=%s battery_raw=%s (%.2fV) input_raw=%s "
                    "power_raw=%s",
                    serial,
                    overview.family,
                    overview.battery_voltage_raw,
                    overview.battery_voltage or 0.0,
                    overview.input_voltage_raw,
                    overview.power_status_raw,
                )

        self._telemetry_interval = (
            float(TELEMETRY_SCAN_INTERVAL)
            if got_any
            else min(self._telemetry_interval * 2, float(TELEMETRY_SCAN_INTERVAL))
        )
