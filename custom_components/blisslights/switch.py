"""Rotation (motor) switch for the BlissLights Sky Lite projector."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import BlissLightsEntity, apply_state_payload
from .const import DOMAIN

FULL_CONTROL = 0x47
POWER = 0x41


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            BlissPowerSwitch(data["coordinator"], entry, data["client"]),
            BlissRotationSwitch(data["coordinator"], entry, data["client"]),
        ]
    )


class BlissPowerSwitch(BlissLightsEntity, SwitchEntity):
    """Master hardware power switch ({0x41, onOff, 0x01})."""

    def __init__(self, coordinator, entry, client):
        super().__init__(coordinator, entry, kind="power", name_suffix="Power")
        self._client = client

    @property
    def is_on(self) -> bool:
        data = self.coordinator.data
        return bool(
            data.get("r", 0)
            or data.get("g", 0)
            or data.get("b", 0)
            or data.get("laser", 0)
        )

    async def _set_power(self, on: bool) -> None:
        _, state = await self._client.exchange_many(
            [
                (bytes([POWER, 0x01 if on else 0x00, 0x01]), None),
                (bytes([0x48]), 0x48),
            ]
        )
        updated = dict(self.coordinator.data or {})
        apply_state_payload(updated, state)
        self.coordinator.async_set_updated_data(updated)

    async def async_turn_on(self, **kwargs) -> None:
        await self._set_power(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set_power(False)


class BlissRotationSwitch(BlissLightsEntity, SwitchEntity):
    """Laser rotation — implemented via the 0x47 full-control command.

    The motor byte is 0-255 (slider); app semantics: motor != 0 = rotation on.
    We toggle between the cached value and 0.
    """

    def __init__(self, coordinator, entry, client):
        super().__init__(coordinator, entry, kind="rotation", name_suffix="Rotation")
        self._client = client

    @property
    def is_on(self) -> bool:
        motor = self.coordinator.data.get("motor", 0)
        return bool(motor)

    async def async_turn_on(self, **kwargs) -> None:
        await self._set_motor(255)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set_motor(0)

    async def _set_motor(self, value: int) -> None:
        current = self.coordinator.data
        params = bytes(
            [
                FULL_CONTROL,
                current.get("r", 0),
                current.get("g", 0),
                current.get("b", 0),
                current.get("laser", 0),
                value,
                current.get("bright", 0),
                current.get("breathe", 0),
            ]
        )
        _, state = await self._client.exchange_many(
            [
                (params, None),
                (bytes([0x48]), 0x48),
            ]
        )
        updated = dict(self.coordinator.data or {})
        apply_state_payload(updated, state)
        self.coordinator.async_set_updated_data(updated)