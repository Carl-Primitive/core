"""State of alarm hub inputs, tamper cover and backup battery (local build).

Protect sends no devices-websocket update when an alarm hub input changes, and
the events it does send name the hub only in ``metadata.deviceId`` (the
top-level device is not the hub). So after every ``alarmHub*`` event the hub is
read over REST, which reports each input's live status:

- a few reads right after the event, in case REST lags it;
- then, while an input other than an entry (motion, smoke, glass break, ...)
  still reads ``alarm``, reads on a bounded backoff, since Protect may send no
  event when those clear.

A smoke, glass break or button alarm can clear before the first read. So its
event turns the input on by itself, and reads cannot turn it off again for
``ALARM_HOLD``.

Each read also copies the hub's tamper cover, backup battery and last event.

An event without a usable ``metadata.deviceId`` refreshes every alarm hub.

An hourly reconcile reads every hub, logs a warning for each input whose cached
status disagrees, and corrects it.
"""

import asyncio
from collections.abc import Iterable
from datetime import datetime, timedelta
import logging
from typing import Any

from uiprotect import ProtectEvent
from uiprotect.data import EventType, OnOffState
from uiprotect.data.public_devices import LinkStation
from uiprotect.data.types import AlarmHubInputStatus, AlarmHubInputType
from uiprotect.exceptions import ClientError

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .data import ProtectData

_LOGGER = logging.getLogger(__name__)

RECONCILE_INTERVAL = timedelta(hours=1)
# Seconds before each read that always follows an alarm hub event.
EVENT_READ_DELAYS: tuple[float, ...] = (0.0, 1.0, 2.0, 4.0)
# Seconds between further reads while an input other than an entry reads ``alarm``.
MOTION_CLEAR_DELAYS: tuple[float, ...] = (
    15.0,
    15.0,
    30.0,
    30.0,
    60.0,
    60.0,
    120.0,
    120.0,
    300.0,
    300.0,
)

# Shortest time an input stays on after an event in ``_HELD_EVENT_TYPES``.
ALARM_HOLD = timedelta(seconds=30)
# The library reports an event again on updates and when it expires, long after
# the alarm. Only a recent event turns its input on.
ALARM_EVENT_MAX_AGE = timedelta(minutes=2)
_HELD_EVENT_TYPES = frozenset(
    {
        EventType.ALARM_HUB_SMOKE,
        EventType.ALARM_HUB_GLASS_BREAK,
        EventType.ALARM_HUB_BUTTON_PRESS,
    }
)

_HUB_STATE_KEYS = ("battery", "cover")


def tracked_input_ids(hub: LinkStation) -> list[int]:
    """Return the enabled inputs of a hub that have a type."""
    return [
        input_id
        for input_id, hub_input in hub.alarm_hub_inputs.items()
        if hub_input.enable is OnOffState.ON and hub_input.input_type is not None
    ]


def _raw_input(hub: LinkStation, input_id: int) -> dict[str, Any] | None:
    raw_inputs = (hub.alarm_hub or {}).get("input")
    if not isinstance(raw_inputs, dict):
        return None
    raw = raw_inputs.get(str(input_id))
    return raw if isinstance(raw, dict) else None


def _input_label(hub: LinkStation, input_id: int, raw: dict[str, Any]) -> str:
    return f"{hub.name or hub.id} input {input_id + 1} ({raw.get('name') or 'unnamed'})"


class AlarmHubInputTracker:
    """Keeps the cached alarm hub inputs, cover and battery current."""

    def __init__(self, hass: HomeAssistant, data: ProtectData) -> None:
        """Initialize the tracker."""
        self._hass = hass
        self._data = data
        self._refresh_tasks: dict[str, asyncio.Task[None]] = {}
        self._unsubs: list[CALLBACK_TYPE] = []
        self._reconciling = False
        # Loop time until which an input stays on, by hub and input id.
        self._held_until: dict[tuple[str, int], float] = {}
        # Start of the recent events that already turned their input on, by id.
        self._held_events: dict[str, datetime] = {}

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Follow alarm hub events and start the hourly reconcile."""
        self._unsubs.append(
            self._data.async_subscribe_alarm_hub_events(self._async_hub_event)
        )
        self._unsubs.append(
            async_track_time_interval(
                self._hass,
                self._async_reconcile_interval,
                RECONCILE_INTERVAL,
                name="UniFi Protect alarm hub input reconcile",
            )
        )
        return self.async_stop

    @callback
    def async_stop(self) -> None:
        """Stop tracking."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for task in self._refresh_tasks.values():
            task.cancel()
        self._refresh_tasks.clear()

    def _alarm_hubs(self) -> dict[str, LinkStation]:
        api = self._data.api
        if not api.has_public_bootstrap:
            return {}
        return api.public_bootstrap.alarm_hubs

    @callback
    def _async_hub_event(self, event: ProtectEvent) -> None:
        hubs = self._alarm_hubs()
        hub_id = event.metadata.device_id if event.metadata is not None else None
        if hub_id not in hubs and event.device_id in hubs:
            hub_id = event.device_id
        targets = [hub_id] if hub_id in hubs else list(hubs)
        _LOGGER.debug(
            "Alarm hub event %s (%s); reading %s", event.type.value, event.id, targets
        )
        if hub_id in hubs:
            self._async_hold_alarm(hubs[hub_id], event)
        for target in targets:
            self._async_schedule_refresh(target)

    @callback
    def _async_hold_alarm(self, hub: LinkStation, event: ProtectEvent) -> None:
        """Turn on the input of an alarm event, once per event."""
        if (
            event.type not in _HELD_EVENT_TYPES
            or (metadata := event.metadata) is None
            or metadata.status_text == AlarmHubInputStatus.NORMAL
            or (pin := metadata.pin) is None
            or not pin.isdecimal()
        ):
            return
        now = dt_util.utcnow()
        self._held_events = {
            event_id: start
            for event_id, start in self._held_events.items()
            if now - start <= ALARM_EVENT_MAX_AGE
        }
        if event.id in self._held_events or now - event.start > ALARM_EVENT_MAX_AGE:
            return
        input_id = int(pin)
        if (
            input_id not in tracked_input_ids(hub)
            or (raw := _raw_input(hub, input_id)) is None
        ):
            return
        self._held_events[event.id] = event.start
        self._held_until[hub.id, input_id] = (
            self._hass.loop.time() + ALARM_HOLD.total_seconds()
        )
        if raw.get("status") == AlarmHubInputStatus.ALARM:
            return
        _LOGGER.debug(
            "Alarm hub %s now alarm (event)", _input_label(hub, input_id, raw)
        )
        raw["status"] = AlarmHubInputStatus.ALARM.value
        self._data._async_signal_public_update(hub.mac, hub)  # noqa: SLF001

    def _is_held(self, hub_id: str, input_id: int) -> bool:
        """Return whether an input stays on whatever a read reports."""
        return self._held_until.get((hub_id, input_id), 0) > self._hass.loop.time()

    @callback
    def _async_schedule_refresh(self, hub_id: str) -> None:
        if (task := self._refresh_tasks.get(hub_id)) is not None and not task.done():
            task.cancel()
        self._refresh_tasks[hub_id] = self._hass.async_create_background_task(
            self._async_refresh(hub_id),
            f"UniFi Protect alarm hub {hub_id} refresh",
        )

    def _transient_alarm_inputs(self, hub: LinkStation) -> list[int]:
        return [
            input_id
            for input_id, hub_input in hub.alarm_hub_inputs.items()
            if hub_input.enable is OnOffState.ON
            and hub_input.input_type is not None
            and hub_input.input_type is not AlarmHubInputType.ENTRY
            and hub_input.status is AlarmHubInputStatus.ALARM
        ]

    async def _async_read(self, hub_id: str) -> bool:
        """Read one hub into the cache; return whether it is still known."""
        try:
            fresh = await self._data.api.get_alarm_hub_public(hub_id)
        except (ClientError, TimeoutError) as err:
            _LOGGER.debug("Alarm hub %s not read: %s", hub_id, err)
            return hub_id in self._alarm_hubs()
        if (cached := self._alarm_hubs().get(hub_id)) is None:
            return False
        self._copy_fresh_statuses(fresh, cached, log_mismatch=False)
        return True

    async def _async_refresh(self, hub_id: str) -> None:
        for delay in EVENT_READ_DELAYS:
            await asyncio.sleep(delay)
            if not await self._async_read(hub_id):
                return
        for delay in MOTION_CLEAR_DELAYS:
            if (cached := self._alarm_hubs().get(hub_id)) is None:
                return
            if not self._transient_alarm_inputs(cached):
                return
            await asyncio.sleep(delay)
            if not await self._async_read(hub_id):
                return
        if (cached := self._alarm_hubs().get(hub_id)) is not None and (
            still := self._transient_alarm_inputs(cached)
        ):
            _LOGGER.debug(
                "Alarm hub %s inputs %s still read alarm; the reconcile "
                "will check them",
                hub_id,
                [input_id + 1 for input_id in still],
            )

    def _copy_fresh_statuses(
        self, fresh: LinkStation, cached: LinkStation, *, log_mismatch: bool
    ) -> tuple[int, int]:
        """Copy tracked input statuses from a fresh read; return (checked, changed)."""
        checked = 0
        changed = 0
        for input_id in tracked_input_ids(fresh):
            fresh_raw = _raw_input(fresh, input_id)
            cached_raw = _raw_input(cached, input_id)
            if fresh_raw is None or cached_raw is None:
                continue
            checked += 1
            fresh_status = fresh_raw.get("status")
            if self._is_held(cached.id, input_id):
                fresh_status = AlarmHubInputStatus.ALARM.value
            cached_status = cached_raw.get("status")
            if fresh_status == cached_status:
                continue
            changed += 1
            if log_mismatch:
                _LOGGER.warning(
                    "Alarm hub %s was %s here but %s on the hub; correcting it",
                    _input_label(cached, input_id, cached_raw),
                    cached_status,
                    fresh_status,
                )
            else:
                _LOGGER.debug(
                    "Alarm hub %s now %s (was %s)",
                    _input_label(cached, input_id, cached_raw),
                    fresh_status,
                    cached_status,
                )
            cached_raw["status"] = fresh_status
        hub_changed = self._copy_hub_state(fresh, cached)
        if changed or hub_changed:
            self._data._async_signal_public_update(cached.mac, cached)  # noqa: SLF001
        return checked, changed

    def _copy_hub_state(self, fresh: LinkStation, cached: LinkStation) -> bool:
        """Copy the tamper cover, battery and last event; return whether any changed."""
        fresh_hub = fresh.alarm_hub or {}
        if cached.alarm_hub is None:
            return False
        changed = False
        for key in _HUB_STATE_KEYS:
            if key in fresh_hub and fresh_hub[key] != cached.alarm_hub.get(key):
                _LOGGER.debug(
                    "Alarm hub %s %s now %s",
                    cached.name or cached.id,
                    key,
                    fresh_hub[key],
                )
                cached.alarm_hub[key] = fresh_hub[key]
                changed = True
        if fresh.last_event is not None and fresh.last_event != cached.last_event:
            cached.last_event = fresh.last_event
            changed = True
        return changed

    async def _async_reconcile_interval(self, _now: datetime) -> None:
        await self.async_reconcile()

    async def async_reconcile(self) -> int:
        """Compare the cached inputs with the hubs; return the mismatches."""
        if self._reconciling or not self._alarm_hubs():
            return 0
        self._reconciling = True
        try:
            fresh_hubs: Iterable[
                LinkStation
            ] = await self._data.api.get_alarm_hubs_public()
        except (ClientError, TimeoutError) as err:
            _LOGGER.debug("Alarm hub input reconcile skipped: %s", err)
            return 0
        finally:
            self._reconciling = False
        checked = 0
        mismatches = 0
        for fresh in fresh_hubs:
            if (cached := self._alarm_hubs().get(fresh.id)) is None:
                continue
            if (task := self._refresh_tasks.get(fresh.id)) is not None and (
                not task.done()
            ):
                continue
            hub_checked, hub_changed = self._copy_fresh_statuses(
                fresh, cached, log_mismatch=True
            )
            checked += hub_checked
            mismatches += hub_changed
        _LOGGER.debug(
            "Alarm hub input reconcile: %s inputs checked, %s mismatches",
            checked,
            mismatches,
        )
        return mismatches
