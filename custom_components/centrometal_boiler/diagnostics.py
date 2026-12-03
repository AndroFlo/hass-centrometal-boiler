"""Diagnostics download: what the portal reports for each BioTec-Plus, with personal data removed.

This is what to attach to an issue to name a new parameter or explain a setting.
"""

from __future__ import annotations

import hashlib
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .common import supported_devices
from .const import DOMAIN, WEB_BOILER_CLIENT

TO_REDACT = {
    CONF_EMAIL,
    CONF_PASSWORD,
    "id",
    "serial",
    "label",
    "place",
    "address",
    "city",
    "country",
    "countryCode",
}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry) -> dict[str, Any]:
    client = hass.data[DOMAIN][entry.data[CONF_EMAIL]][WEB_BOILER_CLIENT]
    devices = {}
    for device in supported_devices(client):
        key = "boiler_" + hashlib.sha256(str(device["serial"]).encode()).hexdigest()[:8]
        description = {k: v for k, v in device.items() if k not in ("parameters", "widgets")}
        description["parameters"] = {
            name: {"value": parameter.get("value"), "timestamp": parameter.get("timestamp")}
            for name, parameter in device["parameters"].items()
            # Transport fields such as _token (a portal session token) and _sign are not
            # boiler data, and this file is meant to be attached to public issues.
            if not name.startswith("_")
        }
        devices[key] = description
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "options": dict(entry.options),
        "websocket_connected": client.is_websocket_connected(),
        "devices": async_redact_data(devices, TO_REDACT),
    }
