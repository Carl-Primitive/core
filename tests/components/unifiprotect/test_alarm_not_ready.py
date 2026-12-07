"""Tests for the not-ready message when an arm profile refuses to arm (local build)."""

from unittest.mock import AsyncMock

import pytest
from uiprotect.data import LinkStation
from uiprotect.exceptions import BadRequest, NvrError

from homeassistant.components.alarm_control_panel import DOMAIN as ALARM_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_ALARM_ARM_AWAY
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .test_alarm_control_panel import HOME_ENTITY_ID, _make_profile, _setup_external
from .test_alarm_hub import _make_alarm_hub
from .utils import MockUFPFixture, init_entry

_CONFLICT = BadRequest(
    "Request failed: /v1/external/arm-profiles/p1/actions/arm - Status: 409"
    " - Reason: Conflict"
)


def _hub_with(*inputs: tuple[int, str, list[str]], cover: str = "close") -> LinkStation:
    hub = _make_alarm_hub()
    raw_inputs = hub.alarm_hub["input"]
    for raw in raw_inputs.values():
        raw["allowedArmingProfiles"] = ["elsewhere"]
    for input_id, status, profiles in inputs:
        raw_inputs[str(input_id)]["status"] = status
        raw_inputs[str(input_id)]["allowedArmingProfiles"] = profiles
    hub.alarm_hub["cover"] = {"status": cover}
    return hub


async def _arm_home(hass: HomeAssistant, ufp: MockUFPFixture) -> HomeAssistantError:
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            ALARM_DOMAIN,
            SERVICE_ALARM_ARM_AWAY,
            {ATTR_ENTITY_ID: HOME_ENTITY_ID},
            blocking=True,
        )
    return err.value


async def test_not_ready_names_the_profiles_triggers(
    hass: HomeAssistant, ufp: MockUFPFixture
) -> None:
    """Only inputs in alarm that belong to the profile are named."""
    pb = _setup_external(ufp, _make_profile("p1", "Home"))
    hub = _hub_with(
        (25, "alarm", ["p1"]),
        (24, "alarm", ["p2"]),
        (8, "normal", ["p1"]),
    )
    pb.alarm_hubs = {}
    ufp.api.arm_external_arm_profile_public = AsyncMock(side_effect=_CONFLICT)
    ufp.api.get_alarm_hubs_public = AsyncMock(return_value=[hub])
    await init_entry(hass, ufp, [])

    err = await _arm_home(hass, ufp)

    assert err.translation_key == "arm_not_ready_triggers"
    label = hub.name or hub.model_name
    assert err.translation_placeholders == {
        "profile": "Home",
        "triggers": f"{label} input 26",
    }


async def test_not_ready_names_inputs_that_list_no_profiles(
    hass: HomeAssistant, ufp: MockUFPFixture
) -> None:
    """An input with no allowed profiles counts for every profile."""
    pb = _setup_external(ufp, _make_profile("p1", "Home"))
    hub = _hub_with((25, "alarm", []))
    pb.alarm_hubs = {}
    ufp.api.arm_external_arm_profile_public = AsyncMock(side_effect=_CONFLICT)
    ufp.api.get_alarm_hubs_public = AsyncMock(return_value=[hub])
    await init_entry(hass, ufp, [])

    err = await _arm_home(hass, ufp)

    assert err.translation_key == "arm_not_ready_triggers"
    label = hub.name or hub.model_name
    assert err.translation_placeholders["triggers"] == f"{label} input 26"


async def test_not_ready_names_an_open_cover(
    hass: HomeAssistant, ufp: MockUFPFixture
) -> None:
    """An open tamper cover is named too."""
    pb = _setup_external(ufp, _make_profile("p1", "Home"))
    hub = _hub_with(cover="open")
    pb.alarm_hubs = {}
    ufp.api.arm_external_arm_profile_public = AsyncMock(side_effect=_CONFLICT)
    ufp.api.get_alarm_hubs_public = AsyncMock(return_value=[hub])
    await init_entry(hass, ufp, [])

    err = await _arm_home(hass, ufp)

    label = hub.name or hub.model_name
    assert err.translation_placeholders["triggers"] == f"{label} tamper"


async def test_not_ready_without_a_known_trigger(
    hass: HomeAssistant, ufp: MockUFPFixture
) -> None:
    """With nothing to name, the message points at the Protect app."""
    pb = _setup_external(ufp, _make_profile("p1", "Home"))
    pb.alarm_hubs = {}
    ufp.api.arm_external_arm_profile_public = AsyncMock(side_effect=_CONFLICT)
    ufp.api.get_alarm_hubs_public = AsyncMock(return_value=[_hub_with()])
    await init_entry(hass, ufp, [])

    err = await _arm_home(hass, ufp)

    assert err.translation_key == "arm_not_ready"
    assert err.translation_placeholders == {"profile": "Home"}


async def test_not_ready_falls_back_to_the_cached_hubs(
    hass: HomeAssistant, ufp: MockUFPFixture
) -> None:
    """When the hubs cannot be read, the cached hubs are used."""
    pb = _setup_external(ufp, _make_profile("p1", "Home"))
    hub = _hub_with((25, "alarm", ["p1"]))
    pb.alarm_hubs = {hub.id: hub}
    ufp.api.arm_external_arm_profile_public = AsyncMock(side_effect=_CONFLICT)
    ufp.api.get_alarm_hubs_public = AsyncMock(side_effect=NvrError("down"))
    await init_entry(hass, ufp, [])

    err = await _arm_home(hass, ufp)

    assert err.translation_key == "arm_not_ready_triggers"


async def test_other_bad_request_keeps_the_generic_error(
    hass: HomeAssistant, ufp: MockUFPFixture
) -> None:
    """A refusal that is not a conflict keeps the generic command error."""
    _setup_external(ufp, _make_profile("p1", "Home"))
    ufp.api.arm_external_arm_profile_public = AsyncMock(
        side_effect=BadRequest("Request failed: x - Status: 400 - Reason: Bad")
    )
    ufp.api.get_alarm_hubs_public = AsyncMock()
    await init_entry(hass, ufp, [])

    err = await _arm_home(hass, ufp)

    assert err.translation_key == "command_error"
    ufp.api.get_alarm_hubs_public.assert_not_awaited()
