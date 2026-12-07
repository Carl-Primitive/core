"""Arm switches for the external alarm manager's profiles (local build).

Each profile also has an alarm control panel, whose only arm mode HA names
"Away". A switch per profile reads as "Arm <profile>" on a dashboard: on arms
the profile, off disarms it.
"""

from collections.abc import Collection
from typing import Any, override

from uiprotect.data import NVR, ExternalArmProfile, ExternalArmProfileState

from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN, SwitchEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .alarm_control_panel import async_arm_profile
from .data import ProtectData, ProtectDeviceType, UFPConfigEntry
from .entity import ProtectNVREntity
from .utils import async_ufp_instance_command

_KEY_PREFIX = "arm_"
_ARMED_STATES = frozenset(
    {
        ExternalArmProfileState.ARMING,
        ExternalArmProfileState.ARMED,
        ExternalArmProfileState.BREACHING,
        ExternalArmProfileState.BREACHED,
    }
)


@callback
def async_setup_arm_profile_switches(
    hass: HomeAssistant,
    entry: UFPConfigEntry,
    nvr: NVR,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a switch per external arm profile and keep the set current."""
    data = entry.runtime_data
    api = data.api
    entity_registry = er.async_get(hass)
    unique_id_prefix = f"{nvr.mac}_{_KEY_PREFIX}"

    @callback
    def _async_remove_switches(keep: Collection[str]) -> None:
        for entity_entry in er.async_entries_for_config_entry(
            entity_registry, entry.entry_id
        ):
            if (
                entity_entry.domain == SWITCH_DOMAIN
                and entity_entry.unique_id.startswith(unique_id_prefix)
                and entity_entry.unique_id.removeprefix(unique_id_prefix) not in keep
            ):
                entity_registry.async_remove(entity_entry.entity_id)

    if api.public_bootstrap.uses_external_alarm_manager is not True:
        if api.public_bootstrap.uses_external_alarm_manager is False:
            _async_remove_switches(())
        return

    known_profile_ids: set[str] = set()

    @callback
    def _async_sync_profiles() -> None:
        profiles = api.public_bootstrap.external_arm_profiles
        live = api.is_external_arm_profiles_live
        if live:
            known_profile_ids.intersection_update(profiles)
        if new_profile_ids := profiles.keys() - known_profile_ids:
            known_profile_ids.update(new_profile_ids)
            async_add_entities(
                ProtectArmProfileSwitch(data, nvr, profiles[profile_id])
                for profile_id in new_profile_ids
            )
        if live:
            _async_remove_switches(profiles)

    _async_sync_profiles()
    entry.async_on_unload(
        async_dispatcher_connect(hass, data.external_arm_signal, _async_sync_profiles)
    )


class ProtectArmProfileSwitch(ProtectNVREntity, SwitchEntity):
    """Arms and disarms one external arm profile."""

    _attr_translation_key = "arm_profile"
    _state_attrs = (
        "_attr_available",
        "_attr_is_on",
        "_attr_translation_placeholders",
    )

    def __init__(
        self, data: ProtectData, device: NVR, profile: ExternalArmProfile
    ) -> None:
        """Initialize the switch."""
        self._profile_id = profile.id
        self._attr_translation_placeholders = {"profile": profile.title}
        super().__init__(
            data, device, EntityDescription(key=f"{_KEY_PREFIX}{profile.id}")
        )
        self._refresh_profile_state()

    @callback
    def _refresh_profile_state(self) -> None:
        api = self.data.api
        if (
            not api.has_public_bootstrap
            or (
                profile := api.public_bootstrap.external_arm_profiles.get(
                    self._profile_id
                )
            )
            is None
        ):
            self._attr_available = False
            return
        self._attr_available = api.is_external_arm_profiles_live
        self._attr_translation_placeholders = {"profile": profile.title}
        self._attr_is_on = profile.state in _ARMED_STATES

    @callback
    @override
    def _async_update_device_from_protect(self, device: ProtectDeviceType) -> None:
        super()._async_update_device_from_protect(device)
        self._refresh_profile_state()

    @callback
    def _async_profile_changed(self) -> None:
        self._async_updated_event(self.device)

    @override
    async def async_added_to_hass(self) -> None:
        """Subscribe to the external arm profile updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.data.external_arm_signal, self._async_profile_changed
            )
        )

    @async_ufp_instance_command
    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Arm the profile."""
        await async_arm_profile(self.data, self._profile_id)

    @async_ufp_instance_command
    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disarm the profile."""
        await self.data.api.disarm_external_arm_profile_public(self._profile_id)
