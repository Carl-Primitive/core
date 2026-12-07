"""Tests for the external arm profile switches (local build)."""

from unittest.mock import AsyncMock

import pytest
from uiprotect.data import ExternalArmProfileState
from uiprotect.exceptions import BadRequest

from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .test_alarm_control_panel import _make_profile, _profiles_changed, _setup_external
from .utils import MockUFPFixture, init_entry

ARM_HOME = "switch.unifiprotect_arm_home"
ARM_AWAY = "switch.unifiprotect_arm_away"


async def test_a_switch_per_profile_follows_its_state(
    hass: HomeAssistant, ufp: MockUFPFixture
) -> None:
    """Each profile gets an Arm switch that is on while the profile is armed."""
    home = _make_profile("p1", "Home", ExternalArmProfileState.ARMED)
    away = _make_profile("p2", "Away")
    _setup_external(ufp, home, away)
    await init_entry(hass, ufp, [])

    assert hass.states.get(ARM_HOME).state == STATE_ON
    assert hass.states.get(ARM_AWAY).state == STATE_OFF

    home.state = ExternalArmProfileState.DISARMED
    away.state = ExternalArmProfileState.ARMING
    _profiles_changed(ufp)
    await hass.async_block_till_done()

    assert hass.states.get(ARM_HOME).state == STATE_OFF
    assert hass.states.get(ARM_AWAY).state == STATE_ON


async def test_switch_arms_and_disarms(
    hass: HomeAssistant, ufp: MockUFPFixture
) -> None:
    """Turning the switch on arms the profile; off disarms it."""
    _setup_external(ufp, _make_profile("p1", "Home"))
    ufp.api.arm_external_arm_profile_public = AsyncMock()
    ufp.api.disarm_external_arm_profile_public = AsyncMock()
    await init_entry(hass, ufp, [])

    for service in (SERVICE_TURN_ON, SERVICE_TURN_OFF):
        await hass.services.async_call(
            SWITCH_DOMAIN, service, {ATTR_ENTITY_ID: ARM_HOME}, blocking=True
        )

    ufp.api.arm_external_arm_profile_public.assert_awaited_once_with("p1")
    ufp.api.disarm_external_arm_profile_public.assert_awaited_once_with("p1")


async def test_switch_reports_not_ready(
    hass: HomeAssistant, ufp: MockUFPFixture
) -> None:
    """A refused arm raises the same not-ready error as the panel."""
    pb = _setup_external(ufp, _make_profile("p1", "Home"))
    pb.alarm_hubs = {}
    ufp.api.arm_external_arm_profile_public = AsyncMock(
        side_effect=BadRequest("arm - Status: 409 - Reason: Conflict")
    )
    ufp.api.get_alarm_hubs_public = AsyncMock(return_value=[])
    await init_entry(hass, ufp, [])

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: ARM_HOME}, blocking=True
        )

    assert err.value.translation_key == "arm_not_ready"


async def test_switch_unavailable_when_profiles_are_not_live(
    hass: HomeAssistant, ufp: MockUFPFixture
) -> None:
    """Without the live profile feed the switch is unavailable."""
    _setup_external(ufp, _make_profile("p1", "Home"), live=False)
    await init_entry(hass, ufp, [])

    assert hass.states.get(ARM_HOME).state == STATE_UNAVAILABLE


async def test_deleted_profile_loses_its_switch(
    hass: HomeAssistant, ufp: MockUFPFixture
) -> None:
    """A profile removed from the live list loses its switch."""
    pb = _setup_external(ufp, _make_profile("p1", "Home"), _make_profile("p2", "Away"))
    await init_entry(hass, ufp, [])
    assert hass.states.get(ARM_AWAY) is not None

    del pb.external_arm_profiles["p2"]
    _profiles_changed(ufp)
    await hass.async_block_till_done()

    assert hass.states.get(ARM_AWAY) is None


async def test_no_switches_without_the_external_manager(
    hass: HomeAssistant, ufp: MockUFPFixture
) -> None:
    """The local alarm manager gets no profile switches."""
    pb = _setup_external(ufp, _make_profile("p1", "Home"))
    pb.uses_external_alarm_manager = False
    await init_entry(hass, ufp, [])

    assert hass.states.get(ARM_HOME) is None
