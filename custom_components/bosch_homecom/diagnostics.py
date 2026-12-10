"""Diagnostics support for BHC."""

from __future__ import annotations

import dataclasses
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_CODE, CONF_PASSWORD, CONF_TOKEN, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import (
    BACON_DEVICE_TYPES,
    CONF_BACON_TITLES,
    CONF_DEVICES,
    CONF_LOCAL_HOST,
    CONF_LOCAL_TOKEN,
    CONF_REFRESH,
)

# The local-API token never expires and is valid for anyone on the LAN, and the
# host identifies the home network; both sit nested under entry.data["local"].
TO_REDACT = {
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_CODE,
    CONF_TOKEN,
    CONF_REFRESH,
    CONF_LOCAL_TOKEN,
    CONF_LOCAL_HOST,
}

# The bacon MQTT client subscribes to users/{sub}/# — the whole account — so its
# raw capture also carries other devices and the sharing/claim traffic. Matter
# onboarding fields are pairing secrets and the network fields identify the home,
# so none of them may reach a dump a user pastes into an issue.
TO_REDACT_RAW = {
    "mac",
    "manualPairingCode",
    "matterOnboarding",
    "qrCodeData",
    "serialNumber",
    "sgtin",
    "ssid",
    "userId",
    CONF_CODE,
    CONF_TOKEN,
    CONF_REFRESH,
}

# The gateway's module inventory names each module's serial numbers.
TO_REDACT_MODULES = {"product_serial", "module_serial"}

# Leading characters of a serial kept in a raw-capture key, enough to tell two
# devices apart in a dump without publishing either serial.
_SERIAL_PREFIX_KEPT = 4


def _mask_serial(serial: str) -> str:
    """Shorten a serial so devices stay distinguishable but not identifiable."""
    if len(serial) <= _SERIAL_PREFIX_KEPT:
        return "***"
    return f"{serial[:_SERIAL_PREFIX_KEPT]}***"


def _mask_device_keys(info: dict[str, Any]) -> dict[str, Any]:
    """Mask the device ids used as keys in the entry data.

    ``devices`` is ``{"{deviceId}_{deviceType}": bool}`` and ``bacon_titles`` is
    ``{"{serial}": title}``; a bacon serial is the device's identity on Bosch's
    backend, so only its prefix is kept (the same as in the raw capture).
    """
    masked = dict(info)
    devices = masked.get(CONF_DEVICES)
    if isinstance(devices, dict):
        masked[CONF_DEVICES] = {
            _mask_device_key(key): value for key, value in devices.items()
        }
    titles = masked.get(CONF_BACON_TITLES)
    if isinstance(titles, dict):
        masked[CONF_BACON_TITLES] = {
            _mask_serial(str(key)): value for key, value in titles.items()
        }
    # Legacy entries also carry each "{deviceId}_{deviceType}" flag at top level.
    for key in list(masked):
        if isinstance(devices, dict) and key in devices:
            masked[_mask_device_key(key)] = masked.pop(key)
    return masked


def _mask_device_key(key: str) -> str:
    """Mask the id in a ``{deviceId}_{deviceType}`` key, keeping the type."""
    # Ids never contain "_" but a type can (bacon_rac), so split on the first.
    device_id, sep, device_type = key.partition("_")
    return f"{_mask_serial(device_id)}{sep}{device_type}"


def _redact_raw_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Redact a BaconMqttClient.raw_snapshot() for publication.

    Keys are ``"{serial}/{channel_path}"``, so the serial is masked in the key as
    well as inside the payloads.
    """
    redacted: dict[str, Any] = {}
    for key, entry in snapshot.items():
        serial, _, path = key.partition("/")
        safe_key = f"{_mask_serial(serial) if serial != '-' else '-'}/{path}"
        redacted[safe_key] = {
            "payload": (
                async_redact_data(entry.get("payload"), TO_REDACT_RAW)
                if isinstance(entry.get("payload"), (dict, list))
                else entry.get("payload")
            ),
            "received_at": entry.get("received_at"),
        }
    return redacted


def _bacon_raw_captures(coordinators: Any) -> dict[str, Any]:
    """Collect the raw MQTT capture once per distinct bacon client.

    One client is shared by every bacon device of the entry, so the snapshot is
    identical across their coordinators — take it from the first that has one.
    """
    for coordinator in coordinators:
        client = getattr(coordinator, "client", None)
        snapshot = getattr(client, "raw_snapshot", None)
        if callable(snapshot):
            return _redact_raw_snapshot(snapshot())
    return {}


_HEATING_FIELDS = (
    "heat_sources",
    "dhw_circuits",
    "heating_circuits",
    "ventilation",
    "zones",
    "solar_circuits",
    "holiday_mode",
    "away_mode",
    "outdoor_temp",
    "pool",
    # BHCDeviceK40.devices is the thermostat list; "devices" is taken above.
    ("devices", "thermostat_devices"),
)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    data_out: list[dict[str, Any]] = []
    for coordinator in config_entry.runtime_data:
        data = coordinator.data
        device = getattr(data, "device", {}) or {}
        if device.get("deviceType") in BACON_DEVICE_TYPES:
            # Matter/Bacon devices have no pointt function lists; their whole state
            # lives in the MQTT shadow (reported/desired) and the push-only topics
            # channel (sensor/metadata/info). Skip the empty pointt fields.
            # topics/info carries the Matter pairing secrets and the home network
            # identity, and the serial is the device's identity on Bosch's
            # backend: redact them the same way as the raw capture (#203).
            data_out.append(
                async_redact_data(
                    {
                        "devices": {
                            **device,
                            "deviceId": _mask_serial(str(device.get("deviceId", ""))),
                        },
                        "reported": getattr(data, "reported", None),
                        "desired": getattr(data, "desired", None),
                        "sensor": getattr(data, "sensor", None),
                        "metadata": getattr(data, "metadata", None),
                        "info": getattr(data, "info", None),
                        # Energy totals and extended readings from the history
                        # service (#202); the query asks for no serial number.
                        "history": getattr(data, "history", None),
                    },
                    TO_REDACT_RAW,
                )
            )
        else:
            entry = {
                # Same masking as the entry info: the id is the gateway's
                # identity on Bosch's backend (#252).
                "devices": (
                    {**device, "deviceId": _mask_serial(str(device["deviceId"]))}
                    if "deviceId" in device
                    else device
                ),
                "firmwares": getattr(data, "firmware", {}),
                "notifications": getattr(data, "notifications", []),
                # (mantém a grafia para compatibilidade)
                "stardard_functions": getattr(data, "stardard_functions", []),
                "advanced_functions": getattr(data, "advanced_functions", []),
                "switch_programs": getattr(data, "switch_programs", []),
            }
            # The heating-system payloads (K30/K40/icom/rrc2/wddw2). Twice a
            # report about a heating-circuit field came with a dump that could
            # not show it (#170, #186). Only fields the payload has are added,
            # so a RAC dump stays as it was.
            for field in _HEATING_FIELDS:
                attr, key = field if isinstance(field, tuple) else (field, field)
                if hasattr(data, attr):
                    entry[key] = getattr(data, attr)
            # K 40 RF with local access: the appliance's modules (model and
            # firmware of the indoor unit, the outdoor unit, the gateway...).
            modules = getattr(coordinator, "local_modules", None)
            if isinstance(modules, tuple):
                entry["local_modules"] = [
                    async_redact_data(dataclasses.asdict(module), TO_REDACT_MODULES)
                    for module in modules
                    if dataclasses.is_dataclass(module)
                ]
            data_out.append(entry)

    coordinators = config_entry.runtime_data
    return {
        "info": _mask_device_keys(async_redact_data(config_entry.data, TO_REDACT)),
        "data": data_out,
        # Everything seen on the bacon wildcard subscription, so a report is
        # actionable without another round trip asking the user to run a service.
        "bacon_raw": _bacon_raw_captures(coordinators),
    }
