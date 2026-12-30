"""Tests for the alarm hub entry and motion sensors and their reconcile (local build)."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant.common import async_fire_time_changed
from uiprotect import EventChange
from uiprotect.data import EventType, LinkStation
from uiprotect.data.public_event import PublicEventMetadata
from uiprotect.exceptions import ClientError
from uiprotect.websocket import WebsocketState

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.unifiprotect import alarm_hub_inputs
from homeassistant.components.unifiprotect.alarm_hub_inputs import RECONCILE_INTERVAL
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .test_alarm_hub import _hub_event, _make_alarm_hub, _make_public_bootstrap
from .utils import MockUFPFixture, init_entry

DOOR = "binary_sensor.alarm_hub_input_26"
MOTION = "binary_sensor.alarm_hub_hallway"


def _hub() -> LinkStation:
    """Build the sample hub with every input at rest."""
    hub = _make_alarm_hub()
    for raw in hub.alarm_hub["input"].values():
        raw["status"] = "normal"
    return hub


@pytest.fixture(name="alarm_hub")
def _alarm_hub_fixture() -> LinkStation:
    return _hub()


@pytest.fixture(name="ufp_with_alarm_hub")
def _ufp_with_alarm_hub(ufp: MockUFPFixture, alarm_hub: LinkStation) -> MockUFPFixture:
    ufp.api.has_public_bootstrap = True
    ufp.api.public_bootstrap = _make_public_bootstrap(alarm_hub)
    return ufp


def _event(
    hub_id: str | None,
    event_type: EventType = EventType.ALARM_HUB_ENTRY_OPENED,
    event_id: str = "evt-1",
):
    """Build a hub event the way Protect sends it: the hub only in metadata."""
    event = _hub_event(
        _hub(), event_type, PublicEventMetadata(device_id=hub_id), event_id
    )
    return event.model_copy(update={"device_id": "not-the-hub"})


@pytest.fixture(name="no_delays")
def _no_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(alarm_hub_inputs, "EVENT_READ_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(alarm_hub_inputs, "MOTION_CLEAR_DELAYS", (0.0, 0.0, 0.0))


def _set_status(hub: LinkStation, input_id: int, status: str) -> None:
    hub.alarm_hub["input"][str(input_id)]["status"] = status


async def test_hub_inputs_cover_and_battery_get_sensors(
    hass: HomeAssistant, ufp_with_alarm_hub: MockUFPFixture
) -> None:
    """Every enabled input gets a sensor, plus the hub's tamper and battery."""
    await init_entry(hass, ufp_with_alarm_hub, [])

    door = hass.states.get(DOOR)
    assert door is not None
    assert door.state == STATE_OFF
    assert door.attributes[ATTR_DEVICE_CLASS] == BinarySensorDeviceClass.OPENING
    motion = hass.states.get(MOTION)
    assert motion is not None
    assert motion.state == STATE_OFF
    assert motion.attributes[ATTR_DEVICE_CLASS] == BinarySensorDeviceClass.MOTION
    classes = {
        state.attributes.get(ATTR_DEVICE_CLASS)
        for state in hass.states.async_all("binary_sensor")
        if state.entity_id.startswith("binary_sensor.alarm_hub")
    }
    assert {
        BinarySensorDeviceClass.TAMPER,
        BinarySensorDeviceClass.BATTERY,
        BinarySensorDeviceClass.SMOKE,
    } <= classes


@pytest.mark.usefixtures("no_delays")
async def test_a_read_updates_tamper_and_battery(
    hass: HomeAssistant, ufp_with_alarm_hub: MockUFPFixture, alarm_hub: LinkStation
) -> None:
    """A read after an event copies the cover, battery and last event."""
    await init_entry(hass, ufp_with_alarm_hub, [])
    tamper_id, battery_id = (
        state.entity_id
        for device_class in (
            BinarySensorDeviceClass.TAMPER,
            BinarySensorDeviceClass.BATTERY,
        )
        for state in hass.states.async_all("binary_sensor")
        if state.entity_id.startswith("binary_sensor.alarm_hub")
        and state.attributes.get(ATTR_DEVICE_CLASS) == device_class
    )
    assert hass.states.get(tamper_id).state == STATE_OFF
    fresh = _hub()
    fresh.alarm_hub["cover"] = {"status": "open"}
    fresh.alarm_hub["battery"] = {
        "connection": "connected",
        "batteryStatus": "low",
        "voltage": 11.2,
    }
    ufp_with_alarm_hub.api.get_alarm_hub_public = AsyncMock(return_value=fresh)

    ufp_with_alarm_hub.events_msg(
        _event(alarm_hub.id, EventType.ALARM_HUB_TAMPER), EventChange.STARTED
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(tamper_id).state == STATE_ON
    assert hass.states.get(battery_id).state == STATE_ON


async def test_door_starts_open_from_the_hub(
    hass: HomeAssistant, ufp_with_alarm_hub: MockUFPFixture, alarm_hub: LinkStation
) -> None:
    """The initial state is the input status the hub reported at startup."""
    _set_status(alarm_hub, 25, "alarm")
    await init_entry(hass, ufp_with_alarm_hub, [])

    assert hass.states.get(DOOR).state == STATE_ON


@pytest.mark.usefixtures("no_delays")
async def test_events_read_the_hub_named_in_metadata(
    hass: HomeAssistant, ufp_with_alarm_hub: MockUFPFixture, alarm_hub: LinkStation
) -> None:
    """An entry event reads the hub from metadata.deviceId and opens the door."""
    await init_entry(hass, ufp_with_alarm_hub, [])
    opened = _hub()
    _set_status(opened, 25, "alarm")
    ufp_with_alarm_hub.api.get_alarm_hub_public = AsyncMock(return_value=opened)

    ufp_with_alarm_hub.events_msg(_event(alarm_hub.id), EventChange.STARTED)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(DOOR).state == STATE_ON
    assert alarm_hub.alarm_hub_inputs[25].status.value == "alarm"
    ufp_with_alarm_hub.api.get_alarm_hub_public.assert_awaited_with(alarm_hub.id)
    assert ufp_with_alarm_hub.api.get_alarm_hub_public.await_count == 2

    ufp_with_alarm_hub.api.get_alarm_hub_public.return_value = _hub()
    ufp_with_alarm_hub.events_msg(
        _event(alarm_hub.id, EventType.ALARM_HUB_ENTRY_CLOSED, "evt-2"),
        EventChange.STARTED,
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(DOOR).state == STATE_OFF


@pytest.mark.usefixtures("no_delays")
async def test_event_without_a_hub_reads_every_hub(
    hass: HomeAssistant, ufp_with_alarm_hub: MockUFPFixture, alarm_hub: LinkStation
) -> None:
    """An event that names no known hub reads all of them."""
    await init_entry(hass, ufp_with_alarm_hub, [])
    opened = _hub()
    _set_status(opened, 25, "alarm")
    ufp_with_alarm_hub.api.get_alarm_hub_public = AsyncMock(return_value=opened)

    ufp_with_alarm_hub.events_msg(_event(None), EventChange.STARTED)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(DOOR).state == STATE_ON
    ufp_with_alarm_hub.api.get_alarm_hub_public.assert_awaited_with(alarm_hub.id)


@pytest.mark.usefixtures("no_delays")
async def test_removed_and_other_events_read_nothing(
    hass: HomeAssistant, ufp_with_alarm_hub: MockUFPFixture, alarm_hub: LinkStation
) -> None:
    """Only alarm hub events that are not evictions start a read."""
    await init_entry(hass, ufp_with_alarm_hub, [])
    ufp_with_alarm_hub.api.get_alarm_hub_public = AsyncMock(return_value=alarm_hub)

    ufp_with_alarm_hub.events_msg(_event(alarm_hub.id), EventChange.REMOVED)
    ufp_with_alarm_hub.events_msg(
        _event(alarm_hub.id).model_copy(update={"type": EventType.MOTION}),
        EventChange.STARTED,
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    ufp_with_alarm_hub.api.get_alarm_hub_public.assert_not_awaited()


@pytest.mark.usefixtures("no_delays")
async def test_a_failed_read_is_retried(
    hass: HomeAssistant, ufp_with_alarm_hub: MockUFPFixture, alarm_hub: LinkStation
) -> None:
    """A read that fails is followed by the next one."""
    await init_entry(hass, ufp_with_alarm_hub, [])
    opened = _hub()
    _set_status(opened, 25, "alarm")
    ufp_with_alarm_hub.api.get_alarm_hub_public = AsyncMock(
        side_effect=[ClientError("boom"), opened]
    )

    ufp_with_alarm_hub.events_msg(_event(alarm_hub.id), EventChange.STARTED)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(DOOR).state == STATE_ON


async def test_door_unavailable_without_events_ws(
    hass: HomeAssistant, ufp_with_alarm_hub: MockUFPFixture
) -> None:
    """Without the events websocket the door state cannot be trusted."""
    await init_entry(hass, ufp_with_alarm_hub, [])

    ufp_with_alarm_hub.events_ws_state_subscription(WebsocketState.DISCONNECTED)
    await hass.async_block_till_done()
    assert hass.states.get(DOOR).state == STATE_UNAVAILABLE

    ufp_with_alarm_hub.events_ws_state_subscription(WebsocketState.CONNECTED)
    await hass.async_block_till_done()
    assert hass.states.get(DOOR).state == STATE_OFF


async def test_reconcile_logs_and_corrects_a_mismatch(
    hass: HomeAssistant,
    ufp_with_alarm_hub: MockUFPFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The hourly read corrects a stale door and logs the mismatch."""
    await init_entry(hass, ufp_with_alarm_hub, [])
    fresh = _hub()
    _set_status(fresh, 25, "alarm")
    ufp_with_alarm_hub.api.get_alarm_hubs_public = AsyncMock(return_value=[fresh])

    async_fire_time_changed(hass, dt_util.utcnow() + RECONCILE_INTERVAL)
    await hass.async_block_till_done()

    assert hass.states.get(DOOR).state == STATE_ON
    assert "input 26 (unnamed) was normal here but alarm on the hub" in caplog.text


async def test_reconcile_is_quiet_when_in_sync(
    hass: HomeAssistant,
    ufp_with_alarm_hub: MockUFPFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A matching read logs no warning and changes nothing."""
    await init_entry(hass, ufp_with_alarm_hub, [])
    ufp_with_alarm_hub.api.get_alarm_hubs_public = AsyncMock(return_value=[_hub()])

    async_fire_time_changed(hass, dt_util.utcnow() + RECONCILE_INTERVAL)
    await hass.async_block_till_done()

    ufp_with_alarm_hub.api.get_alarm_hubs_public.assert_awaited_once()
    assert hass.states.get(DOOR).state == STATE_OFF
    assert "on the hub" not in caplog.text


async def test_reconcile_survives_a_failed_read(
    hass: HomeAssistant,
    ufp_with_alarm_hub: MockUFPFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed read leaves the state alone and logs no warning."""
    await init_entry(hass, ufp_with_alarm_hub, [])
    ufp_with_alarm_hub.api.get_alarm_hubs_public = AsyncMock(
        side_effect=ClientError("boom")
    )

    async_fire_time_changed(hass, dt_util.utcnow() + RECONCILE_INTERVAL)
    await hass.async_block_till_done()

    assert hass.states.get(DOOR).state == STATE_OFF
    assert "on the hub" not in caplog.text


@pytest.mark.usefixtures("no_delays")
async def test_motion_clears_from_a_later_read(
    hass: HomeAssistant, ufp_with_alarm_hub: MockUFPFixture, alarm_hub: LinkStation
) -> None:
    """Motion turns the sensor on and later reads turn it off without an event."""
    await init_entry(hass, ufp_with_alarm_hub, [])
    moving = _hub()
    _set_status(moving, 24, "alarm")
    states: list[str] = []

    async def _read(_hub_id: str) -> LinkStation:
        states.append(hass.states.get(MOTION).state)
        return moving if len(states) <= 3 else _hub()

    ufp_with_alarm_hub.api.get_alarm_hub_public = AsyncMock(side_effect=_read)

    ufp_with_alarm_hub.events_msg(
        _event(alarm_hub.id, EventType.ALARM_HUB_MOTION), EventChange.STARTED
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert STATE_ON in states
    assert hass.states.get(MOTION).state == STATE_OFF
    assert ufp_with_alarm_hub.api.get_alarm_hub_public.await_count == 4


@pytest.mark.usefixtures("no_delays")
async def test_motion_reads_stop_after_the_last_delay(
    hass: HomeAssistant, ufp_with_alarm_hub: MockUFPFixture, alarm_hub: LinkStation
) -> None:
    """A hub that keeps reporting motion is read once per delay, then left alone."""
    await init_entry(hass, ufp_with_alarm_hub, [])
    moving = _hub()
    _set_status(moving, 24, "alarm")
    ufp_with_alarm_hub.api.get_alarm_hub_public = AsyncMock(return_value=moving)

    ufp_with_alarm_hub.events_msg(
        _event(alarm_hub.id, EventType.ALARM_HUB_MOTION), EventChange.STARTED
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(MOTION).state == STATE_ON
    assert ufp_with_alarm_hub.api.get_alarm_hub_public.await_count == 5


def _alarm_event(
    hub_id: str,
    event_type: EventType,
    input_id: int,
    event_id: str = "alarm-1",
    *,
    status: str = "alarm",
    age: timedelta = timedelta(0),
):
    """Build the event of an input that goes into alarm."""
    start = dt_util.utcnow() - age
    metadata = PublicEventMetadata(
        device_id=hub_id, pin=str(input_id), status_text=status
    )
    return _event(hub_id, event_type, event_id).model_copy(
        update={"metadata": metadata, "start": start, "end": start}
    )


HELD_INPUTS = pytest.mark.parametrize(
    ("event_type", "input_id", "entity_id"),
    [
        (EventType.ALARM_HUB_SMOKE, 4, "binary_sensor.alarm_hub_kitchen_smoke"),
        (
            EventType.ALARM_HUB_GLASS_BREAK,
            8,
            "binary_sensor.alarm_hub_living_room_window",
        ),
        (
            EventType.ALARM_HUB_BUTTON_PRESS,
            16,
            "binary_sensor.alarm_hub_24_hour_tamper",
        ),
    ],
)


@HELD_INPUTS
@pytest.mark.parametrize("read_status", ["normal", "short"])
@pytest.mark.usefixtures("no_delays")
async def test_a_brief_alarm_is_held(
    hass: HomeAssistant,
    ufp_with_alarm_hub: MockUFPFixture,
    alarm_hub: LinkStation,
    event_type: EventType,
    input_id: int,
    entity_id: str,
    read_status: str,
) -> None:
    """An alarm that no read sees still turns the sensor on for the hold."""
    await init_entry(hass, ufp_with_alarm_hub, [])
    assert hass.states.get(entity_id).state == STATE_OFF
    fresh = _hub()
    _set_status(fresh, input_id, read_status)
    ufp_with_alarm_hub.api.get_alarm_hub_public = AsyncMock(return_value=fresh)

    ufp_with_alarm_hub.events_msg(
        _alarm_event(alarm_hub.id, event_type, input_id), EventChange.STARTED
    )
    assert hass.states.get(entity_id).state == STATE_ON
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(entity_id).state == STATE_ON
    assert ufp_with_alarm_hub.api.get_alarm_hub_public.await_count == 5
    assert hass.states.get(DOOR).state == STATE_OFF


@HELD_INPUTS
@pytest.mark.usefixtures("no_delays")
async def test_a_held_alarm_clears_and_only_a_new_event_repeats_it(
    hass: HomeAssistant,
    ufp_with_alarm_hub: MockUFPFixture,
    alarm_hub: LinkStation,
    monkeypatch: pytest.MonkeyPatch,
    event_type: EventType,
    input_id: int,
    entity_id: str,
) -> None:
    """A read after the hold turns the sensor off; the same event cannot undo it."""
    monkeypatch.setattr(alarm_hub_inputs, "ALARM_HOLD", timedelta(0))
    await init_entry(hass, ufp_with_alarm_hub, [])
    ufp_with_alarm_hub.api.get_alarm_hub_public = AsyncMock(return_value=_hub())
    event = _alarm_event(alarm_hub.id, event_type, input_id)

    ufp_with_alarm_hub.events_msg(event, EventChange.STARTED)
    assert hass.states.get(entity_id).state == STATE_ON
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(entity_id).state == STATE_OFF

    for change in (EventChange.UPDATED, EventChange.ENDED):
        ufp_with_alarm_hub.events_msg(event, change)
        assert hass.states.get(entity_id).state == STATE_OFF

    ufp_with_alarm_hub.events_msg(
        _alarm_event(alarm_hub.id, event_type, input_id, "alarm-2"),
        EventChange.STARTED,
    )
    assert hass.states.get(entity_id).state == STATE_ON


@pytest.mark.parametrize(
    ("event_type", "input_id", "status", "age", "entity_id"),
    [
        pytest.param(
            EventType.ALARM_HUB_SMOKE,
            4,
            "alarm",
            timedelta(minutes=30),
            "binary_sensor.alarm_hub_kitchen_smoke",
            id="old",
        ),
        pytest.param(
            EventType.ALARM_HUB_SMOKE,
            4,
            "normal",
            timedelta(0),
            "binary_sensor.alarm_hub_kitchen_smoke",
            id="back-to-rest",
        ),
        pytest.param(
            EventType.ALARM_HUB_MOTION, 24, "alarm", timedelta(0), MOTION, id="motion"
        ),
        pytest.param(
            EventType.ALARM_HUB_ENTRY_OPENED,
            25,
            "alarm",
            timedelta(0),
            DOOR,
            id="entry",
        ),
    ],
)
@pytest.mark.usefixtures("no_delays")
async def test_other_events_only_read_the_hub(
    hass: HomeAssistant,
    ufp_with_alarm_hub: MockUFPFixture,
    alarm_hub: LinkStation,
    event_type: EventType,
    input_id: int,
    status: str,
    age: timedelta,
    entity_id: str,
) -> None:
    """Old and at-rest events, doors and motion follow the reads alone."""
    await init_entry(hass, ufp_with_alarm_hub, [])
    ufp_with_alarm_hub.api.get_alarm_hub_public = AsyncMock(return_value=_hub())

    ufp_with_alarm_hub.events_msg(
        _alarm_event(alarm_hub.id, event_type, input_id, status=status, age=age),
        EventChange.STARTED,
    )
    assert hass.states.get(entity_id).state == STATE_OFF
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(entity_id).state == STATE_OFF
    ufp_with_alarm_hub.api.get_alarm_hub_public.assert_awaited()


@pytest.mark.parametrize("pin", [None, "emergency", "99"])
@pytest.mark.usefixtures("no_delays")
async def test_an_alarm_without_a_known_input_only_reads(
    hass: HomeAssistant,
    ufp_with_alarm_hub: MockUFPFixture,
    alarm_hub: LinkStation,
    pin: str | None,
) -> None:
    """An alarm event that names no known input turns nothing on."""
    await init_entry(hass, ufp_with_alarm_hub, [])
    ufp_with_alarm_hub.api.get_alarm_hub_public = AsyncMock(return_value=_hub())
    event = _alarm_event(alarm_hub.id, EventType.ALARM_HUB_SMOKE, 4)

    ufp_with_alarm_hub.events_msg(
        event.model_copy(
            update={"metadata": event.metadata.model_copy(update={"pin": pin})}
        ),
        EventChange.STARTED,
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get("binary_sensor.alarm_hub_kitchen_smoke").state == STATE_OFF
    ufp_with_alarm_hub.api.get_alarm_hub_public.assert_awaited()
