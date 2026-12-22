"""Geely TSP remote-control lock platform.

Talks to the local `geely-tsp` bridge (127.0.0.1:8899) which holds the GRIC
tokens and signs requests. Vehicle lock state comes from
drivingSafetyStatus.centralLockingStatus (1 = locked).
"""
from __future__ import annotations

import asyncio
import logging

import aiohttp
import voluptuous as vol

from homeassistant.components.lock import PLATFORM_SCHEMA, LockEntity
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.exceptions import HomeAssistantError
import homeassistant.helpers.config_validation as cv

_LOGGER = logging.getLogger(__name__)

DEFAULT_NAME = "星越L"

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Optional(CONF_HOST, default="127.0.0.1"): cv.string,
        vol.Optional(CONF_PORT, default=8899): cv.port,
        vol.Optional(CONF_NAME, default=DEFAULT_NAME): cv.string,
    }
)


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    async_add_entities([GeelyTspLock(config)], update_before_add=True)


class GeelyTspLock(LockEntity):
    _attr_should_poll = True
    _attr_assumed_state = False
    _attr_icon = "mdi:car-key"

    def __init__(self, config):
        self._host = config[CONF_HOST]
        self._port = config[CONF_PORT]
        self._attr_name = config[CONF_NAME]
        self._attr_unique_id = f"geely_tsp_lock_{self._host}_{self._port}"
        self.entity_id = "lock.xingyue_l"
        self._extra: dict = {}
        self._attr_available = True

    @property
    def base_url(self) -> str:
        return f"http://{self._host}:{self._port}"

    @property
    def extra_state_attributes(self):
        return self._extra

    async def _request_json(self, method: str, path: str, timeout: int):
        async with aiohttp.ClientSession() as session:
            async with session.request(
                method,
                self.base_url + path,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                return await resp.json(content_type=None)

    async def async_update(self):
        try:
            data = await self._request_json("GET", "/status", 15)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("geely-tsp status request failed: %s", err)
            self._attr_available = False
            return
        if not data.get("ok"):
            _LOGGER.warning("geely-tsp status not ok: %s", data)
            self._attr_available = False
            return
        self._attr_available = True
        self._attr_is_locked = bool(data.get("locked"))
        self._extra = {
            "central_locking_status": data.get("centralLockingStatus"),
            "snapshot_update_time": data.get("updateTime"),
            "door_locked": data.get("doors"),
        }

    async def async_lock(self, **kwargs):
        await self._command("/lock", True)

    async def async_unlock(self, **kwargs):
        await self._command("/unlock", False)

    async def _command(self, path: str, expect_locked: bool):
        try:
            data = await self._request_json("POST", path, 50)
        except Exception as err:  # noqa: BLE001
            raise HomeAssistantError(f"geely-tsp {path} request failed: {err}") from err
        if not data.get("ok"):
            raise HomeAssistantError(f"geely-tsp {path} failed: {data}")
        self._attr_is_locked = expect_locked
        self.async_write_ha_state()
        await self.async_update()
        self.async_write_ha_state()
