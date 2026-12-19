"""BlissLights Sky Lite (Telink mesh v1) Home Assistant integration."""

from __future__ import annotations

import asyncio
import logging
import os
from collections import deque
from datetime import timedelta
from typing import Any

from bleak import BleakClient, BleakError
from bleak.backends.device import BLEDevice
from bleak_retry_connector import establish_connection

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, CONF_NAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import (
    CHAR_COMMAND,
    CHAR_NOTIFY,
    CHAR_PAIR,
    CONF_MESH_ADDRESS,
    CONF_MESH_NAME,
    CONF_PASSWORD,
    CONNECT_TIMEOUT,
    DOMAIN,
    MESH_ADDRESS,
    RESPONSE_TIMEOUT,
    UPDATE_INTERVAL_SECONDS,
    VENDOR_ID,
)
from .telink_protocol import (
    build_packet,
    cmd_iv,
    decrypt_packet,
    encrypt_packet,
    key0,
    login_write,
    mac_le_from_address,
    new_seq,
    notify_iv,
    session_key,
    strip_notify_prefix,
    verify_check,
    PAIR_OP_SUCCESS,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.LIGHT, Platform.SELECT, Platform.SWITCH]


class TelinkAuthError(Exception):
    """Raised when the Telink 1914 login handshake fails."""


async def async_telink_login(
    client: BleakClient, mesh_name: str, password: str
) -> bytes:
    """Run the 1914 handshake on an open BleakClient and return the session key."""
    k0 = key0(mesh_name, password)
    rand8 = os.urandom(8)
    await client.write_gatt_char(CHAR_PAIR, login_write(k0, rand8), response=True)
    resp = bytes(await client.read_gatt_char(CHAR_PAIR))
    if len(resp) < 17:
        raise UpdateFailed(f"Short login response ({len(resp)} bytes)")
    op = resp[0]
    if op != PAIR_OP_SUCCESS:
        raise TelinkAuthError(
            f"Login rejected (op=0x{op:02x}) — wrong mesh name/password?"
        )
    r2 = resp[1:9]
    check = resp[9:17]
    if check != verify_check(k0, r2):
        raise TelinkAuthError("Login check bytes mismatch")
    return session_key(k0, rand8, r2)


def apply_state_payload(data: dict[str, Any], state: bytes | None) -> None:
    """Merge a 0x48 LED state response into a coordinator data dict."""
    if state is not None and len(state) >= 8:
        (
            data["r"],
            data["g"],
            data["b"],
            data["laser"],
            data["motor"],
            data["bright"],
            data["breathe"],
        ) = state[1:8]


def apply_cfg_payload(data: dict[str, Any], cfg: bytes | None) -> None:
    """Merge a 0x44 0xFF config response into a coordinator data dict."""
    if cfg is not None and len(cfg) >= 10:
        data["default_scene"] = cfg[6]
        data["last_scene"] = cfg[7]


class TelinkClient:
    """Persistent BLE client that reuses one connection & session key across calls."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        mesh_name: str,
        password: str,
        mesh_address: int = MESH_ADDRESS,
    ):
        self.hass = hass
        self.address = address
        self.mesh_name = mesh_name
        self.password = password
        self.mesh_address = mesh_address
        self._lock = asyncio.Lock()
        self._mac_le = mac_le_from_address(address)
        self._client: BleakClient | None = None
        self._session_key: bytes | None = None
        self._seq = new_seq()
        self._notifications: deque[bytes] = deque()
        self._notify_event = asyncio.Event()

    def _device(self) -> BLEDevice:
        device = bluetooth.async_ble_device_from_address(self.hass, self.address)
        if device is None:
            raise UpdateFailed(f"Device not discoverable: {self.address}")
        return device

    def _on_notify(self, _char: int, data: bytearray) -> None:
        self._notifications.append(bytes(data))
        self._notify_event.set()

    def _on_disconnect(self, _client: BleakClient) -> None:
        _LOGGER.debug("BlissLights %s: BLE connection dropped", self.address)
        self._client = None
        self._session_key = None
        self._notify_event.set()

    async def _close_locked(self) -> None:
        client = self._client
        self._client = None
        self._session_key = None
        self._notifications.clear()
        self._notify_event.clear()
        if client is None:
            return
        try:
            await client.stop_notify(CHAR_NOTIFY)
        except (BleakError, EOFError, OSError):
            _LOGGER.debug(
                "BlissLights %s: ignoring stop_notify error during cleanup",
                self.address,
            )
        try:
            await client.disconnect()
        except (BleakError, EOFError, OSError):
            _LOGGER.debug(
                "BlissLights %s: ignoring disconnect error during cleanup",
                self.address,
            )

    async def async_disconnect(self) -> None:
        """Explicitly close the persistent BLE connection (e.g. on unload)."""
        async with self._lock:
            await self._close_locked()

    async def _ensure_connected_locked(self) -> tuple[BleakClient, bytes]:
        if (
            self._client is not None
            and self._client.is_connected
            and self._session_key is not None
        ):
            return self._client, self._session_key

        await self._close_locked()
        device = self._device()
        client = await establish_connection(
            BleakClient,
            device,
            self.address,
            disconnected_callback=self._on_disconnect,
            timeout=CONNECT_TIMEOUT,
        )
        self._client = client
        try:
            await client.start_notify(CHAR_NOTIFY, self._on_notify)
            sk = await async_telink_login(client, self.mesh_name, self.password)
        except TelinkAuthError as err:
            await self._close_locked()
            raise UpdateFailed(str(err)) from err
        except Exception:
            await self._close_locked()
            raise
        self._session_key = sk
        self._seq = new_seq()
        return client, sk

    async def _run_batch_locked(
        self,
        client: BleakClient,
        sk: bytes,
        commands: list[tuple[bytes, int | None]],
    ) -> list[bytes | None]:
        results: list[bytes | None] = []
        for params, expect in commands:
            self._notifications.clear()
            self._notify_event.clear()
            self._seq = (self._seq + 1) & 0xFFFFFF
            pkt = build_packet(
                self._seq, self.mesh_address, 0xF0, VENDOR_ID, bytes(params)
            )
            enc = encrypt_packet(sk, cmd_iv(self._mac_le, self._seq), pkt)
            await client.write_gatt_char(CHAR_COMMAND, enc, response=True)
            if expect is None:
                results.append(None)
                continue
            matched: bytes | None = None
            deadline = asyncio.get_running_loop().time() + RESPONSE_TIMEOUT
            while True:
                while self._notifications:
                    raw = self._notifications.popleft()
                    if len(raw) < 20:
                        continue
                    dec = decrypt_packet(sk, notify_iv(self._mac_le, raw), raw)
                    if dec is None:
                        continue
                    payload = strip_notify_prefix(dec[7:])
                    if payload and payload[0] == expect:
                        matched = payload
                        break
                if matched is not None or self._client is None:
                    break
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                self._notify_event.clear()
                if self._notifications:
                    continue
                try:
                    await asyncio.wait_for(self._notify_event.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
            results.append(matched)
        return results

    async def exchange_many(
        self, commands: list[tuple[bytes, int | None]]
    ) -> list[bytes | None]:
        """Send commands sequentially, reusing the open BLE session when possible.

        If reusing an existing connection fails, reconnects once and retries.
        Each item is (params, expect), where expect is the first payload byte
        of the awaited response (e.g. 0x48) or None for fire-and-forget writes.
        """
        async with self._lock:
            for attempt in range(2):
                reused = (
                    self._client is not None
                    and self._client.is_connected
                    and self._session_key is not None
                )
                try:
                    client, sk = await self._ensure_connected_locked()
                    return await self._run_batch_locked(client, sk, commands)
                except UpdateFailed:
                    raise
                except (BleakError, TimeoutError, asyncio.TimeoutError, OSError, EOFError) as err:
                    await self._close_locked()
                    if reused and attempt == 0:
                        _LOGGER.debug(
                            "BlissLights %s: reused connection failed (%s), reconnecting once",
                            self.address,
                            err,
                        )
                        continue
                    raise UpdateFailed(f"Bluetooth error: {err}") from err
        raise UpdateFailed("Bluetooth exchange failed")

    async def exchange(self, params: bytes, expect: int | None) -> bytes | None:
        """Send one vendor command and return its matching notify payload."""
        return (await self.exchange_many([(params, expect)]))[0]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})
    client = TelinkClient(
        hass,
        entry.data[CONF_ADDRESS],
        entry.data[CONF_MESH_NAME],
        entry.data[CONF_PASSWORD],
        entry.data.get(CONF_MESH_ADDRESS, MESH_ADDRESS),
    )

    async def _async_update() -> dict[str, Any]:
        data: dict[str, Any] = {}
        # Batch both read queries into a single BLE connection:
        # {0x48} -> R, G, B, laser, motor, bright, breathe
        # {0x44, 0xFF} -> [0x44, 0xFF, motor, bright, onTime, offTime,
        #                  defaultScene, lastScene, loopTime, isLoop]
        state, cfg = await client.exchange_many(
            [
                (bytes([0x48]), 0x48),
                (bytes([0x44, 0xFF]), 0x44),
            ]
        )
        apply_state_payload(data, state)
        apply_cfg_payload(data, cfg)
        if not data:
            raise UpdateFailed("Device did not answer state queries")
        return data

    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=entry.data.get(CONF_NAME, DOMAIN),
        update_method=_async_update,
        update_interval=timedelta(seconds=UPDATE_INTERVAL_SECONDS),
    )

    # Verify we can talk to the device before creating entities (retries via
    # ConfigEntryNotReady). Give the scanner a moment on first setup.
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as err:
        await client.async_disconnect()
        raise ConfigEntryNotReady(f"Device unreachable at setup: {err}") from err

    hass.data[DOMAIN][entry.entry_id] = {
        "client": client,
        "coordinator": coordinator,
    }
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        entry_data = hass.data[DOMAIN].pop(entry.entry_id, None)
        if entry_data and "client" in entry_data:
            await entry_data["client"].async_disconnect()
    return unload_ok


class BlissLightsEntity(CoordinatorEntity):
    """Shared coordinator-entity base for all BlissLights entities."""

    def __init__(self, coordinator, entry, kind: str, name_suffix: str | None = None):
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.data[CONF_ADDRESS]}_{kind}"
        base_name = entry.data.get(CONF_NAME, "BlissLights")
        self._attr_name = base_name if name_suffix is None else f"{base_name} {name_suffix}"

    @property
    def device_info(self):
        from homeassistant.helpers.device_registry import DeviceInfo

        return DeviceInfo(
            identifiers={(DOMAIN, self._entry.data[CONF_ADDRESS])},
            name=self._entry.data.get(CONF_NAME, "BlissLights"),
            manufacturer="BlissLights",
            model="Sky Lite (Telink TLSR8250)",
        )