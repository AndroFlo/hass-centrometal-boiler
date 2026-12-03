"""Editable controller settings, as number entities.

The portal's parameter list describes each setting in its "Temperatures" group (a row with
the controller slot `dbindex`, its title `naslov`, its type `tip` and the access `user`).
A row the account may change (`user` "rw", with the portal's edit button) gets a number
entity; the value, minimum, maximum and default are the slots PVAL/PMIN/PMAX/PDEF_<dbindex>_0.
The portal writes one with {"cmd-name": "PWR <dbindex>", "cmd-value": <value>}, the value in
the row's own unit.

The rules follow Internetrevizor/centrometal-cloud: Home Assistant refuses a value outside the
controller's own bounds, a write is finished only when the controller reports the new value,
a value the controller already holds is not written again, and one setting takes at most six
writes in ten minutes, so an automation stuck in a loop cannot wear out the controller.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import CONF_EMAIL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .common import format_name, format_time, supported_devices
from .const import DOMAIN, WEB_BOILER_CLIENT
from .entity import WebBoilerEntity
from .sensors.generic_sensors_all import is_editable_setting

_LOGGER = logging.getLogger(__name__)

# Resolution of a row by its type: whole degrees, or tenths (sent as 54.8, not scaled).
_STEP_BY_TYPE = {"temperatura": 1, "temperatura_0.1": 0.1}

CONFIRM_SECONDS = 15
SAME_VALUE = 0.05
WRITE_LIMIT = 6
WRITE_WINDOW_SECONDS = 600


async def async_setup_entry(hass: HomeAssistant, config_entry, async_add_entities):
    entities = []
    web_boiler_client = hass.data[DOMAIN][config_entry.data[CONF_EMAIL]][WEB_BOILER_CLIENT]
    for device in supported_devices(web_boiler_client):
        for row in device["temperatures"].values():
            # Only a setting the portal has reported a value for: an entity whose slot
            # never arrives would stay unavailable forever.
            if is_editable_setting(row) and device.has_parameter(f"PVAL_{row['dbindex']}_0"):
                entities.append(WebBoilerSettingNumber(hass, device, row))
    if entities:
        async_add_entities(entities)


def _number(parameter) -> float | None:
    if parameter is None:
        return None
    try:
        return float(str(parameter["value"]).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None  # "?" until the controller reports the slot


class WebBoilerSettingNumber(WebBoilerEntity, NumberEntity):
    """One editable controller setting."""

    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:thermometer-cog"

    def __init__(self, hass: HomeAssistant, device, row: dict) -> None:
        super().__init__(hass, device)
        self._dbindex = row["dbindex"]
        title = row.get("naslov") or str(self._dbindex)
        if self.web_boiler_system.product_prefix:
            title = f"{device['product']} {title}"
        self._attr_name = format_name(hass, device, title)
        # Distinct from the read-only sensor ("<serial>-PVAL_<dbindex>_0"), same shape as
        # the circuit switches ("<serial>_switch_<dbindex>").
        self._attr_unique_id = f"{device['serial']}_setting_{self._dbindex}"
        self._attr_native_unit_of_measurement = row.get("sufix") or None
        self._attr_native_step = _STEP_BY_TYPE.get(row.get("tip"), 1)
        self._slots = {
            role: f"{prefix}_{self._dbindex}_0"
            for role, prefix in (
                ("value", "PVAL"),
                ("minimum", "PMIN"),
                ("maximum", "PMAX"),
                ("default", "PDEF"),
            )
        }
        self._awaited: float | None = None
        self._confirmed = asyncio.Event()
        self._writes: deque[float] = deque()

    def _parameter(self, role: str):
        name = self._slots[role]
        return self.device.get_parameter(name) if self.device.has_parameter(name) else None

    def _watched(self) -> list:
        return [p for p in map(self._parameter, self._slots) if p is not None]

    async def update_callback(self, parameter) -> None:
        if self._awaited is not None and self._reports(self._awaited):
            self._confirmed.set()
        self.async_write_ha_state()

    def _reports(self, value: float) -> bool:
        current = _number(self._parameter("value"))
        return current is not None and abs(current - value) < SAME_VALUE

    @property
    def native_value(self) -> float | None:
        return _number(self._parameter("value"))

    @property
    def native_min_value(self) -> float:
        minimum = _number(self._parameter("minimum"))
        # Without bounds, offer no range beyond the current value rather than 0..100.
        return minimum if minimum is not None else (self.native_value or 0)

    @property
    def native_max_value(self) -> float:
        maximum = _number(self._parameter("maximum"))
        return maximum if maximum is not None else (self.native_value or 0)

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None

    @property
    def extra_state_attributes(self):
        attributes = {"Setting index": self._dbindex}
        default = _number(self._parameter("default"))
        if default is not None:
            attributes["Default"] = default
        value = self._parameter("value")
        if value is not None and "timestamp" in value:
            attributes["Last updated"] = format_time(self.hass, int(value["timestamp"]))
        return attributes

    async def async_set_native_value(self, value: float) -> None:
        minimum = _number(self._parameter("minimum"))
        maximum = _number(self._parameter("maximum"))
        if minimum is None or maximum is None:
            raise HomeAssistantError(
                "The controller has not reported the range of this setting yet, so it cannot be changed"
            )
        if not minimum <= value <= maximum:
            raise HomeAssistantError(
                f"{value:g} is outside the range the controller reports ({minimum:g} to {maximum:g})"
            )
        # 66 rather than 66.0 for a whole-degree row, one decimal for a tenth row.
        to_send = int(round(value)) if self.native_step >= 1 else round(value, 1)
        if self._reports(to_send):
            return  # the controller already holds it
        now = time.monotonic()
        while self._writes and now - self._writes[0] >= WRITE_WINDOW_SECONDS:
            self._writes.popleft()
        if len(self._writes) >= WRITE_LIMIT:
            raise HomeAssistantError(
                f"This setting was changed {WRITE_LIMIT} times in the last "
                f"{WRITE_WINDOW_SECONDS // 60} minutes; try again later"
            )
        self._writes.append(now)

        serial = self.device["serial"]
        self._awaited = float(to_send)
        self._confirmed.clear()
        try:
            await self.web_boiler_system.async_send_command(
                f"set {self.name} to {to_send:g}",
                lambda: self.web_boiler_client.set_parameter_value(serial, self._dbindex, to_send),
            )
            # Ask the boiler to send its values again, so the new one is read back.
            await self.web_boiler_client.refresh()
            if not self._reports(to_send):
                await asyncio.wait_for(self._confirmed.wait(), CONFIRM_SECONDS)
        except TimeoutError as err:
            raise HomeAssistantError(
                f"{self.name} was sent, but the controller has not reported {to_send:g} yet; "
                "it may still apply it"
            ) from err
        finally:
            self._awaited = None
