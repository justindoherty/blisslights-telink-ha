"""Light entity for the BlissLights Sky Lite projector."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import BlissLightsEntity, apply_state_payload
from .const import DOMAIN

# 0x47 full-control payload: R, G, B, laser, motor, bright, breathe — all raw
# 0-255 bytes (app sliders are android:max="255", sent unscaled).
FULL_CONTROL = 0x47
# {0x41, onOff, 0x01} = power; {0x41, sceneId, 0x00} = scene switch (0x41 with
# 0x00 third byte is power, which we use for on/off).
POWER = 0x41


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            BlissLight(data["coordinator"], entry, data["client"]),
            BlissLaserLight(data["coordinator"], entry, data["client"]),
        ]
    )


class _BlissBaseLight(BlissLightsEntity, LightEntity):
    """Shared state/command helpers for BlissLights light entities."""

    def __init__(self, coordinator, entry, client, kind: str, name_suffix: str | None = None):
        super().__init__(coordinator, entry, kind=kind, name_suffix=name_suffix)
        self._client = client

    def _byte(self, key: str, default: int = 0) -> int:
        value = self.coordinator.data.get(key, default)
        return value if isinstance(value, int) else default

    async def _send_and_refresh(self, params: bytes) -> None:
        _, state = await self._client.exchange_many(
            [
                (params, None),
                (bytes([0x48]), 0x48),
            ]
        )
        updated = dict(self.coordinator.data or {})
        apply_state_payload(updated, state)
        self.coordinator.async_set_updated_data(updated)

    async def _apply_full_control(
        self,
        r: int | None = None,
        g: int | None = None,
        b: int | None = None,
        laser: int | None = None,
        bright: int | None = None,
        motor: int | None = None,
    ) -> None:
        params = bytes(
            [
                FULL_CONTROL,
                r if r is not None else self._byte("r"),
                g if g is not None else self._byte("g"),
                b if b is not None else self._byte("b"),
                laser if laser is not None else self._byte("laser"),
                motor if motor is not None else self._byte("motor"),
                bright if bright is not None else self._byte("bright"),
                self._byte("breathe"),
            ]
        )
        await self._send_and_refresh(params)


def _normalize_rgb(r: int, g: int, b: int) -> tuple[int, int, int]:
    """Scale an RGB tuple up so its brightest channel is 255."""
    peak = max(r, g, b)
    if peak <= 0:
        return (255, 255, 255)
    scale = 255.0 / peak
    return (
        min(255, round(r * scale)),
        min(255, round(g * scale)),
        min(255, round(b * scale)),
    )


def _scale_rgb(rgb: tuple[int, int, int], brightness: int) -> tuple[int, int, int]:
    """Scale a normalized RGB color by a 0-255 brightness value."""
    peak = max(rgb)
    if peak <= 0 or brightness <= 0:
        return (0, 0, 0)
    scale = brightness / peak
    return (
        max(0, min(255, round(rgb[0] * scale))),
        max(0, min(255, round(rgb[1] * scale))),
        max(0, min(255, round(rgb[2] * scale))),
    )


class BlissLight(_BlissBaseLight):
    """Sky Lite projector: on/off, RGB-scaled brightness, and RGB color."""

    _attr_color_mode = ColorMode.RGB
    _attr_supported_color_modes = {ColorMode.RGB}

    def __init__(self, coordinator, entry, client):
        super().__init__(coordinator, entry, client, kind="light", name_suffix="Nebula")
        self._base_rgb: tuple[int, int, int] | None = None
        self._last_brightness = 255

    # ------------------------------------------------------------ state

    def _raw_rgb(self) -> tuple[int, int, int]:
        return (self._byte("r"), self._byte("g"), self._byte("b"))

    def _resolved_base_rgb(self) -> tuple[int, int, int] | None:
        raw = self._raw_rgb()
        peak = max(raw)
        if peak == 0:
            return self._base_rgb
        self._last_brightness = peak
        if self._base_rgb is not None:
            expected = _scale_rgb(self._base_rgb, peak)
            if all(abs(a - b) <= 1 for a, b in zip(raw, expected)):
                return self._base_rgb
        self._base_rgb = _normalize_rgb(*raw)
        return self._base_rgb

    @property
    def is_on(self) -> bool:
        return bool(self._byte("r") or self._byte("g") or self._byte("b"))

    @property
    def brightness(self) -> int | None:
        if "r" not in self.coordinator.data:
            return None
        return max(self._raw_rgb())

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        if "r" not in self.coordinator.data:
            return None
        return self._resolved_base_rgb()

    # ------------------------------------------------------------ commands

    async def async_turn_on(self, **kwargs: Any) -> None:
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        rgb = kwargs.get(ATTR_RGB_COLOR)
        current_peak = max(self._raw_rgb())
        if rgb is not None:
            base_rgb = _normalize_rgb(int(rgb[0]), int(rgb[1]), int(rgb[2]))
            self._base_rgb = base_rgb
        else:
            base_rgb = self._resolved_base_rgb() or (255, 255, 255)

        if brightness is not None:
            target_brightness = max(0, min(255, int(brightness)))
        elif current_peak > 0:
            target_brightness = current_peak
        else:
            target_brightness = self._last_brightness or 255

        if target_brightness > 0:
            self._last_brightness = target_brightness
        r, g, b = _scale_rgb(base_rgb, target_brightness)
        await self._apply_full_control(r=r, g=g, b=b, bright=target_brightness)

    async def async_turn_off(self, **kwargs: Any) -> None:
        current_peak = max(self._raw_rgb())
        if current_peak > 0:
            self._resolved_base_rgb()
            self._last_brightness = current_peak
        await self._apply_full_control(r=0, g=0, b=0)


class BlissLaserLight(_BlissBaseLight):
    """Sky Lite laser channel: on/off and raw 0-255 intensity via 0x47."""

    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}

    def __init__(self, coordinator, entry, client):
        super().__init__(coordinator, entry, client, kind="laser", name_suffix="Laser")
        self._last_laser = 255

    @property
    def is_on(self) -> bool:
        return bool(self._byte("laser"))

    @property
    def brightness(self) -> int | None:
        if "laser" not in self.coordinator.data:
            return None
        return self._byte("laser")

    async def async_turn_on(self, **kwargs: Any) -> None:
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        if brightness is not None:
            level = max(0, min(255, int(brightness)))
            if level > 0:
                self._last_laser = level
        else:
            level = self._last_laser or 255
        await self._apply_full_control(laser=level)

    async def async_turn_off(self, **kwargs: Any) -> None:
        current = self._byte("laser")
        if current > 0:
            self._last_laser = current
        await self._apply_full_control(laser=0)