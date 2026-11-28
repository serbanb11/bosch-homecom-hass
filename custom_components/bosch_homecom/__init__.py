"""Bosch HomeCom Custom Component."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
import re
from typing import Any

from aiohttp.client_exceptions import ClientConnectorError, ClientError
from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICES, CONF_TOKEN, Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from homecom_alt import (
    ApiError,
    AuthFailedError,
    BaconMqttClient,
    ConnectionOptions,
    HomeComAlt,
    HomeComBaconAp,
    HomeComBaconDh,
    HomeComBaconRac,
    HomeComCommodule,
    HomeComGeneric,
    HomeComIcom,
    HomeComK40,
    HomeComK40Local,
    HomeComRac,
    HomeComRrc2,
    HomeComWddw2,
    NotRespondingError,
    async_classify_bacon_device,
    async_get_bacon_devices,
    decode_jwt_sub,
    generate_client_id,
)
from homecom_alt.const import BACON_DEFAULT_REGION
import voluptuous as vol

from .const import (
    BACON_AP_TYPE,
    BACON_DEVICE_TYPES,
    BACON_DH_TYPE,
    BACON_PRESENCE_HEARTBEAT,
    BACON_RAC_TYPE,
    CAPTURE_RAW_DEFAULT_SECONDS,
    CAPTURE_RAW_MAX_SECONDS,
    CONF_BACON_CLIENT_ID,
    CONF_BACON_REGION,
    CONF_BRAND_BUDERUS,
    CONF_LOCAL,
    CONF_LOCAL_HOST,
    CONF_LOCAL_TOKEN,
    CONF_REFRESH,
    CONF_UPDATE_SECONDS,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    MODEL,
)
from .bacon_heartbeat import async_start_bacon_heartbeat
from .coordinator import (
    BoschComModuleCoordinatorBaconRac,
    BoschComModuleCoordinatorCommodule,
    BoschComModuleCoordinatorGeneric,
    BoschComModuleCoordinatorIcom,
    BoschComModuleCoordinatorK40,
    BoschComModuleCoordinatorRac,
    BoschComModuleCoordinatorRrc2,
    BoschComModuleCoordinatorWddw2,
)
from .diagnostics import TO_REDACT_RAW, _mask_serial, _redact_raw_snapshot
from .statistics import zero_only_store

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.FAN,
    Platform.HUMIDIFIER,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.WATER_HEATER,
]

# The library facade per resolved bacon type; anything else is driven as an AC.
_BACON_FACADES: dict[str, type[HomeComBaconRac]] = {
    BACON_AP_TYPE: HomeComBaconAp,
    BACON_DH_TYPE: HomeComBaconDh,
}

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# The DHW actions used to be registered without a schema, so a call with a
# missing or misspelt field wrote ``null`` to the device and reported success
# (#219). ``entity_id`` comes from the action's target; other target keys
# (device, area, label) are not resolved here and are left alone.
SET_DHW_TEMPERATURE_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_ids,
        vol.Required("level"): cv.string,
        vol.Required("temperature"): vol.Coerce(float),
    },
    extra=vol.ALLOW_EXTRA,
)
SET_DHW_EXTRAHOT_WATER_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_ids,
        vol.Required("mode"): vol.In(["start", "stop"]),
        vol.Optional("duration"): vol.All(vol.Coerce(int), vol.Range(min=1)),
    },
    extra=vol.ALLOW_EXTRA,
)
SET_DATE_TIME_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_ids,
        vol.Optional("date_time"): cv.datetime,
    },
    extra=vol.ALLOW_EXTRA,
)

# The gateway keeps its clock as local time without an offset; after a power
# cut it can come back with a wrong date and time and raise alarms until set.
GATEWAY_DATE_TIME_PATH = "/resource/gateway/DateTime"
GATEWAY_DATE_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S"


def _local_only_devices(entry: ConfigEntry) -> list[dict[str, str]]:
    """Return the selected gateways that can be read without the cloud.

    The device list normally comes from the cloud. Without it, the K40 gateways
    with local access configured can still be set up from what the entry
    stores: the selected ``{deviceId}_{deviceType}`` keys and the local host and
    token.
    """
    local = entry.data.get(CONF_LOCAL) or {}
    devices = []
    for key, selected in (entry.data.get(CONF_DEVICES) or {}).items():
        device_id, _, device_type = key.rpartition("_")
        conf = local.get(device_id) or {}
        if (
            selected
            and device_type in ("k40", "k30")
            and conf.get(CONF_LOCAL_HOST)
            and conf.get(CONF_LOCAL_TOKEN)
        ):
            devices.append({"deviceId": device_id, "deviceType": device_type})
    return devices


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up platform from a ConfigEntry."""
    coordinators: list[any] = []
    token: str | None = entry.data.get(CONF_TOKEN)
    refresh: str | None = entry.data.get(CONF_REFRESH)

    brand_buderus = entry.data.get(
        CONF_BRAND_BUDERUS, entry.options.get(CONF_BRAND_BUDERUS, False)
    )
    brand = "buderus" if brand_buderus else "bosch"

    if token and refresh:
        options = ConnectionOptions(token=token, refresh_token=refresh, brand=brand)
    else:
        _LOGGER.error("No valid credentials provided")
        return False
    websession = async_get_clientsession(hass)

    bhc = await HomeComAlt.create(websession, options, True)

    cloud_ok = True
    try:
        devices = await bhc.async_get_devices()
    except (
        ApiError,
        ClientError,
        ClientConnectorError,
        NotRespondingError,
        TimeoutError,
    ) as err:
        devices = _local_only_devices(entry)
        if not devices:
            raise ConfigEntryNotReady from err
        cloud_ok = False
        _LOGGER.warning(
            "Bosch cloud unreachable (%s); setting up the gateways with local "
            "access from the LAN until it is back",
            err,
        )
    except AuthFailedError as err:
        devices = _local_only_devices(entry)
        if not devices:
            raise ConfigEntryAuthFailed from err
        cloud_ok = False
        entry.async_start_reauth(hass)
        _LOGGER.warning(
            "SingleKey login expired; setting up the gateways with local access "
            "from the LAN until you re-authenticate"
        )

    # Every pointt client shares the setup client's options, so a rotation by
    # the auth provider reaches all token readers at once, including the bacon
    # heartbeat and AC history, which read the setup client's token. A copy
    # here kept those on the setup-time access token until it expired.
    coordinator_options = options
    if token != bhc.token or refresh != bhc.refresh_token:
        new_data = dict(entry.data)
        new_data[CONF_TOKEN] = bhc.token
        new_data[CONF_REFRESH] = bhc.refresh_token
        hass.config_entries.async_update_entry(entry, data=new_data)

    if asyncio.iscoroutine(devices):
        devices = await devices
    if not isinstance(devices, list):
        # A refused or malformed gateway listing is no pointt devices, not a
        # failed setup: an account with only Matter devices has none (#203).
        devices = []

    # Matter/Bacon devices are not in the pointt gateway listing; re-discover
    # them here so previously-selected ones are set up on reload.
    bacon_region = entry.data.get(CONF_BACON_REGION) or BACON_DEFAULT_REGION
    if cloud_ok:
        try:
            devices = list(devices) + await async_get_bacon_devices(
                websession, bhc.token, bacon_region
            )
        except Exception:  # noqa: BLE001 - never block pointt setup
            _LOGGER.warning("Could not fetch Bacon devices at setup", exc_info=True)

    config_devices: dict | None = entry.data.get(CONF_DEVICES)
    filtered_devices = [
        device
        for device in devices
        if config_devices.get(f"{device['deviceId']}_{device['deviceType']}", False)
    ]

    is_first = True
    for device in filtered_devices:
        if device["deviceType"] in BACON_DEVICE_TYPES:
            # Matter/Bacon devices are set up below over MQTT, not pointt REST.
            continue
        device_id = device["deviceId"]
        firmware = None
        if cloud_ok:
            try:
                firmware = await bhc.async_get_firmware(device_id)
            except (ApiError, NotRespondingError, TimeoutError):
                firmware = None
        if not firmware or "value" not in firmware:
            firmware = {"value": "unknown"}
        auth_provider = False
        if is_first:
            auth_provider = True
            is_first = False

        if device["deviceType"] == "rac":
            coordinators.append(
                BoschComModuleCoordinatorRac(
                    hass,
                    HomeComRac(
                        websession, coordinator_options, device_id, auth_provider
                    ),
                    device,
                    firmware,
                    entry,
                    auth_provider,
                )
            )
        elif device["deviceType"] in ("k40", "k30"):
            # Optional read-only LAN access, configured per gateway in the
            # options flow. Absent -> cloud-only, exactly as before.
            local_conf = (entry.data.get(CONF_LOCAL) or {}).get(device_id) or {}
            local_client = None
            if local_conf.get(CONF_LOCAL_HOST) and local_conf.get(CONF_LOCAL_TOKEN):
                local_client = HomeComK40Local(
                    websession,
                    local_conf[CONF_LOCAL_HOST],
                    local_conf[CONF_LOCAL_TOKEN],
                    device_id=device_id,
                )
                # The host identifies the home network; diagnostics redacts it.
                _LOGGER.debug("Device_Id: %s, local API enabled", device_id)
            coordinators.append(
                BoschComModuleCoordinatorK40(
                    hass,
                    HomeComK40(
                        websession, coordinator_options, device_id, auth_provider
                    ),
                    device,
                    firmware,
                    entry,
                    auth_provider,
                    local_client,
                )
            )
            coordinators[-1].cloud_setup_pending = not cloud_ok
        elif device["deviceType"] == "icom":
            coordinators.append(
                BoschComModuleCoordinatorIcom(
                    hass,
                    HomeComIcom(
                        websession, coordinator_options, device_id, auth_provider
                    ),
                    device,
                    firmware,
                    entry,
                    auth_provider,
                )
            )
        elif device["deviceType"] == "rrc2":
            coordinators.append(
                BoschComModuleCoordinatorRrc2(
                    hass,
                    HomeComRrc2(
                        websession, coordinator_options, device_id, auth_provider
                    ),
                    device,
                    firmware,
                    entry,
                    auth_provider,
                )
            )
        elif device["deviceType"] == "wddw2":
            coordinators.append(
                BoschComModuleCoordinatorWddw2(
                    hass,
                    HomeComWddw2(
                        websession, coordinator_options, device_id, auth_provider
                    ),
                    device,
                    firmware,
                    entry,
                    auth_provider,
                )
            )
        elif device["deviceType"] == "commodule":
            coordinators.append(
                BoschComModuleCoordinatorCommodule(
                    hass,
                    HomeComCommodule(
                        websession, coordinator_options, device_id, auth_provider
                    ),
                    device,
                    firmware,
                    entry,
                    auth_provider,
                )
            )
        else:
            coordinators.append(
                BoschComModuleCoordinatorGeneric(
                    hass,
                    HomeComGeneric(
                        websession, coordinator_options, device_id, auth_provider
                    ),
                    device,
                    firmware,
                    entry,
                    auth_provider,
                )
            )

    # Matter/Bacon-commissioned devices (ACs and air purifiers): one shared MQTT
    # device-shadow connection, one coordinator per device.
    bacon_devices = [
        device
        for device in filtered_devices
        if device["deviceType"] in BACON_DEVICE_TYPES
    ]
    if bacon_devices:
        client_id = entry.data.get(CONF_BACON_CLIENT_ID)
        if not client_id:
            client_id = generate_client_id()
            new_data = dict(entry.data)
            new_data[CONF_BACON_CLIENT_ID] = client_id
            hass.config_entries.async_update_entry(entry, data=new_data)

        bacon_client = BaconMqttClient(client_id, region=bacon_region)
        sub = decode_jwt_sub(bhc.token)
        if not sub:
            raise ConfigEntryAuthFailed("Could not derive user id from token")
        try:
            await bacon_client.async_connect(bhc.token, sub)
        except AuthFailedError as err:
            raise ConfigEntryAuthFailed from err
        except (ApiError, ClientError, ClientConnectorError, TimeoutError) as err:
            raise ConfigEntryNotReady from err
        entry.async_on_unload(bacon_client.async_disconnect)
        if BACON_PRESENCE_HEARTBEAT:
            # Keeps the backend relaying the push topics (#203), see bacon_heartbeat.py.
            async_start_bacon_heartbeat(
                hass, entry, websession, bhc, bacon_client, bacon_region
            )

        bacon_lock = asyncio.Lock()
        # A single token owner (refresh tokens are single-use). If there are no
        # pointt coordinators, the first bacon coordinator owns the refresh.
        bacon_auth_provider = len(coordinators) == 0
        for device in bacon_devices:
            # Discovery only returns serials (every bacon device is selected
            # as "{serial}_bacon_rac"); whether this one is an AC, an air
            # purifier (#203) or a dehumidifier (#248) is told from what it
            # publishes after the connect.
            device = {
                **device,
                "deviceType": await _async_bacon_device_type(
                    bacon_client, device["deviceId"]
                ),
            }
            facade = _BACON_FACADES.get(device["deviceType"], HomeComBaconRac)
            coordinators.append(
                BoschComModuleCoordinatorBaconRac(
                    hass,
                    facade(bacon_client, device["deviceId"]),
                    device,
                    {"value": "unknown"},
                    entry,
                    bacon_client,
                    bhc,
                    bacon_lock,
                    bacon_auth_provider,
                )
            )
            bacon_auth_provider = False

    # One unreachable device must not take the reachable ones down with it
    # (#180): set up whatever answered, and keep polling the rest so the entry
    # reloads itself once they are back.
    results = await asyncio.gather(
        *[
            coordinator.async_config_entry_first_refresh()
            for coordinator in coordinators
        ],
        return_exceptions=True,
    )
    pending = []
    for coordinator, result in zip(list(coordinators), results):
        if not isinstance(result, BaseException):
            continue
        if not isinstance(result, ConfigEntryNotReady):
            raise result
        coordinators.remove(coordinator)
        pending.append((coordinator, result))
    if pending and not coordinators:
        raise pending[0][1]
    for coordinator, result in pending:
        _LOGGER.warning(
            "Device %s is not responding and was skipped; it is set up "
            "automatically once it answers again: %s",
            getattr(coordinator, "log_id", coordinator.unique_id),
            result,
        )
        _async_reload_when_back(hass, entry, coordinator)

    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)

    # Create a new Device for each coorodinator to represent each module
    for c in coordinators:
        dev_name = c.device["deviceId"]
        # Bacon devices carry a friendly name (customTitle) in their shadow;
        # the coordinator stores it on device_info once the first state arrives.
        if c.device["deviceType"] in BACON_DEVICE_TYPES:
            dev_name = c.device_info.get("name") or dev_name
        if c.device["deviceType"] in _MISFILED_BACON_ENTITIES:
            _async_remove_misfiled_bacon_entities(entity_registry, c)
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, c.device["deviceId"])},
            name=dev_name,
            manufacturer="Bosch",
            model=MODEL.get(c.device["deviceType"], c.device["deviceType"]),
            sw_version=c.firmware,
        )
    # Module sub-devices hang off the appliance's device, which exists only now.
    for c in coordinators:
        if hasattr(c, "async_sync_module_devices"):
            c.async_sync_module_devices()

    entry.runtime_data = coordinators
    # Forward the setup to the sensor platform.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if CONF_UPDATE_SECONDS not in entry.options:
        new_options = dict(entry.options)
        new_options[CONF_UPDATE_SECONDS] = int(DEFAULT_UPDATE_INTERVAL.total_seconds())
        hass.config_entries.async_update_entry(entry, options=new_options)

    def _get_update_interval(entry: ConfigEntry) -> timedelta:
        seconds = int(
            entry.options.get(
                CONF_UPDATE_SECONDS, int(DEFAULT_UPDATE_INTERVAL.total_seconds())
            )
        )
        return timedelta(seconds=seconds)

    # Apply the configured interval to all coordinators. Changing it later goes
    # through the options flow, which reloads the entry (OptionsFlowWithReload),
    # re-running this setup — so no config-entry update listener is needed.
    for coordinator in [*entry.runtime_data, *(c for c, _ in pending)]:
        coordinator.update_interval = _get_update_interval(entry)

    return True


@callback
def _async_reload_when_back(
    hass: HomeAssistant, entry: ConfigEntry, coordinator
) -> None:
    """Keep polling a device that failed its first refresh; reload once it answers.

    The platforms read ``coordinator.data`` at setup, so a device without data
    cannot be given entities yet. Subscribing keeps its coordinator polling —
    which also keeps the token refresh alive when it is the ``auth_provider`` —
    and the first successful poll reloads the entry to set the device up.
    """

    @callback
    def _on_update() -> None:
        if coordinator.last_update_success:
            hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(coordinator.async_add_listener(_on_update))


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Let the user delete a gateway module device the gateway no longer lists.

    Appliances and the modules of the latest inventory stay: setup would only
    register them again.
    """
    for coordinator in getattr(entry, "runtime_data", None) or []:
        if not hasattr(coordinator, "module_device_removable"):
            continue
        removable = coordinator.module_device_removable(device_entry)
        if removable is not None:
            return removable
    # A module device of an appliance that is no longer part of this entry.
    return any(
        domain == DOMAIN and "-module-" in identifier
        for domain, identifier in device_entry.identifiers
    )


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the zero-only counters the statistics import stored per device."""
    for key in entry.data.get(CONF_DEVICES) or {}:
        device_id = key.rpartition("_")[0]
        await zero_only_store(hass, entry.entry_id, device_id).async_remove()


def _find_coordinator_by_device_id(hass: HomeAssistant, device_id: str):
    """Find the coordinator that owns a Bosch device ID."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        for c in getattr(entry, "runtime_data", None) or []:
            if c.device["deviceId"] == device_id:
                return c
    return None


_DHW_CIRCUIT_RE = re.compile(r"dhw\d+")


def _resolve_target(hass: HomeAssistant, entity_id: str):
    """Return ``(coordinator, registry_entry)`` for an entity of this integration.

    Resolved through the registries, never from the entity id: the id is
    whatever the user renamed the device or entity to, so splitting it on
    underscores only ever worked for the auto-generated name (#200). The
    device comes from the entity's device identifiers.
    """
    registry_entry = er.async_get(hass).async_get(entity_id)
    if registry_entry is None or registry_entry.platform != DOMAIN:
        raise ServiceValidationError(f"{entity_id} is not a {DOMAIN} entity")

    device = (
        dr.async_get(hass).async_get(registry_entry.device_id)
        if registry_entry.device_id
        else None
    )
    for domain, device_id in device.identifiers if device else ():
        if domain == DOMAIN:
            coordinator = _find_coordinator_by_device_id(hass, device_id)
            if coordinator is not None:
                return coordinator, registry_entry
    raise ServiceValidationError(f"No Bosch HomeCom device is set up for {entity_id}")


def _resolve_dhw_target(hass: HomeAssistant, entity_id: str):
    """Return ``(coordinator, dhw_id)`` for a DHW-related entity.

    The circuit is the ``dhwN`` token of the unique id (wddw2 water heaters,
    DHW sensors); a K40 water heater has none, so its coordinator's single
    circuit is used, the same way the entity itself writes.
    """
    coordinator, registry_entry = _resolve_target(hass, entity_id)

    for token in (registry_entry.unique_id or "").split("-"):
        if _DHW_CIRCUIT_RE.fullmatch(token):
            return coordinator, token
    circuits = [
        ref["id"].split("/")[-1]
        for ref in getattr(coordinator.data, "dhw_circuits", None) or []
        if isinstance(ref, dict) and isinstance(ref.get("id"), str)
    ]
    if len(circuits) == 1:
        return coordinator, circuits[0]
    raise ServiceValidationError(
        f"Cannot tell which DHW circuit {entity_id} belongs to"
    )


async def _async_bacon_device_type(client: BaconMqttClient, serial: str) -> str:
    """Resolve a bacon serial to its device type, defaulting to bacon_rac.

    Classification reads the retained ``topics/info`` and, failing that, the
    ``$package`` and state shadows; a device that answers none of them is set up
    as the AC it would have been before other families were supported, so a flaky
    connect never turns a known device into an unknown one.
    """
    try:
        return await async_classify_bacon_device(client, serial)
    except (ApiError, TimeoutError) as err:
        _LOGGER.warning(
            "Could not tell what kind of bacon device %s is, assuming an AC: %s",
            _mask_serial(serial),
            err,
        )
        return BACON_RAC_TYPE


# Entities a non-AC bacon device was given while every bacon device was set up
# as an AC: a climate entity that only ever showed "unknown" (#203, #248), and on
# a purifier the AC-only room temperature sensor. A dehumidifier keeps
# room-temperature: it reports roomTemperature, and its own sensor reuses that
# unique id, so the entity and its history carry over.
_MISFILED_BACON_ENTITIES: dict[str, tuple[tuple[str, str], ...]] = {
    BACON_AP_TYPE: (
        (Platform.CLIMATE, "climate"),
        (Platform.SENSOR, "room-temperature"),
    ),
    BACON_DH_TYPE: ((Platform.CLIMATE, "climate"),),
}


@callback
def _async_remove_misfiled_bacon_entities(
    entity_registry: er.EntityRegistry, coordinator: BoschComModuleCoordinatorBaconRac
) -> None:
    """Drop the AC entities a device got before its real type was recognised."""
    device_type = coordinator.device["deviceType"]
    sensor = getattr(coordinator.data, "sensor", None) or {}
    for platform, suffix in _MISFILED_BACON_ENTITIES.get(device_type, ()):
        if suffix == "room-temperature" and "roomTemperature" in sensor:
            # A purifier model that does report a room temperature keeps it.
            continue
        entity_id = entity_registry.async_get_entity_id(
            platform, DOMAIN, f"{coordinator.unique_id}-{suffix}"
        )
        if entity_id is not None:
            _LOGGER.debug("Removing %s: not applicable to a %s", entity_id, device_type)
            entity_registry.async_remove(entity_id)


def _find_bacon_client(hass: HomeAssistant) -> BaconMqttClient | None:
    """Return the shared bacon MQTT client, if any bacon device is set up.

    One client per config entry serves every bacon device on it and is subscribed
    to the whole user namespace, so any bacon coordinator's client can observe
    every device.
    """
    for entry in hass.config_entries.async_entries(DOMAIN):
        for c in getattr(entry, "runtime_data", None) or []:
            client = getattr(c, "client", None)
            if isinstance(client, BaconMqttClient):
                return client
    return None


def _admin_only(
    hass: HomeAssistant,
    handler: Callable[[ServiceCall], Awaitable[ServiceResponse]],
) -> Callable[[ServiceCall], Awaitable[ServiceResponse]]:
    """Restrict a debug service to admin users.

    The debug services return raw cloud and MQTT payloads, so a non-admin user
    must not be able to read them. HA's async_register_admin_service has no
    supports_response, so this mirrors its check: calls without a user (scripts,
    automations) run, a user that is not an admin is refused.
    """

    async def _checked(call: ServiceCall) -> ServiceResponse:
        if call.context.user_id:
            user = await hass.auth.async_get_user(call.context.user_id)
            if user is None:
                raise UnknownUser(context=call.context)
            if not user.is_admin:
                raise Unauthorized(context=call.context)
        return await handler(call)

    return _checked


async def async_setup(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Add custom action."""

    async def set_dhw_tempreture_service(call: ServiceCall) -> None:
        """Service to change temperature."""
        for entity_id in call.data["entity_id"]:
            coordinator, dhw_id = _resolve_dhw_target(hass, entity_id)
            await coordinator.bhc.async_set_dhw_temp_level(
                coordinator.unique_id,
                dhw_id,
                call.data["level"],
                call.data["temperature"],
            )
            await coordinator.async_request_refresh()

    # Register our service with Home Assistant.
    hass.services.async_register(
        DOMAIN,
        "set_dhw_tempreture",
        set_dhw_tempreture_service,
        schema=SET_DHW_TEMPERATURE_SCHEMA,
    )

    async def set_dhw_extrahot_water_service(call: ServiceCall) -> None:
        """Service to control extrahot water service."""
        for entity_id in call.data["entity_id"]:
            coordinator, dhw_id = _resolve_dhw_target(hass, entity_id)
            # The duration is only meaningful for a start, and only when
            # given: writing a null duration is not what anyone asked for.
            if call.data["mode"] == "start" and "duration" in call.data:
                await coordinator.bhc.async_set_dhw_charge_duration(
                    coordinator.unique_id,
                    dhw_id,
                    call.data["duration"],
                )
            await coordinator.bhc.async_set_dhw_charge(
                coordinator.unique_id,
                dhw_id,
                call.data["mode"],
            )
            await coordinator.async_request_refresh()

    # Register our service with Home Assistant.
    hass.services.async_register(
        DOMAIN,
        "set_dhw_extrahot_water",
        set_dhw_extrahot_water_service,
        schema=SET_DHW_EXTRAHOT_WATER_SCHEMA,
    )

    async def set_date_time_service(call: ServiceCall) -> None:
        """Service to set the gateway's date and time.

        Writes Home Assistant's local time unless a date and time is given.
        The gateway stores local time without an offset, so an aware value is
        converted to Home Assistant's time zone and written as wall-clock time.
        """
        value = call.data.get("date_time") or dt_util.now()
        if value.tzinfo is not None:
            value = dt_util.as_local(value)
        written = value.strftime(GATEWAY_DATE_TIME_FORMAT)
        # Resolve every target first, so a bad one writes nothing, and write
        # each device once however many of its entities were targeted.
        targets: dict[str, tuple[Any, str]] = {}
        for entity_id in call.data["entity_id"]:
            coordinator, _ = _resolve_target(hass, entity_id)
            if coordinator.device["deviceType"] in BACON_DEVICE_TYPES:
                # Matter devices have no pointt gateway, so no clock to set.
                raise ServiceValidationError(
                    f"{entity_id} belongs to a Matter device, which does not "
                    "support setting the date and time"
                )
            targets.setdefault(coordinator.unique_id, (coordinator, entity_id))
        for coordinator, entity_id in targets.values():
            try:
                await coordinator.bhc.async_action_universal_put(
                    coordinator.unique_id, GATEWAY_DATE_TIME_PATH, written
                )
            except ApiError as err:
                raise HomeAssistantError(
                    f"Could not set the date and time on {entity_id}: {err}"
                ) from err

    # Register our service with Home Assistant.
    hass.services.async_register(
        DOMAIN,
        "set_date_time",
        set_date_time_service,
        schema=SET_DATE_TIME_SCHEMA,
    )

    async def get_custom_path_service(call: ServiceCall) -> ServiceResponse:
        """Service to query any endpoint."""
        device_id = str(call.data.get("device_id"))
        coordinator = _find_coordinator_by_device_id(hass, device_id)
        if coordinator is None:
            _LOGGER.error("Coordinator not found for device %s", device_id)
            return {}
        result = await coordinator.bhc.async_action_universal_get(
            device_id,
            call.data.get("path"),
        )
        return result or {}

    # Register our service with Home Assistant.
    hass.services.async_register(
        DOMAIN,
        "get_custom_path_service",
        _admin_only(hass, get_custom_path_service),
        supports_response=SupportsResponse.ONLY,
    )

    async def get_recordings_service(call: ServiceCall) -> ServiceResponse:
        """Service to fetch /recordings/* endpoints via bulk POST.

        The single-endpoint universal GET returns empty for /recordings/*
        (that tier is only exposed via POST /pointt-api/api/v1/bulk).
        Reuses async_request_bulk from homecom_alt.
        """
        device_id = str(call.data.get("device_id"))
        coordinator = _find_coordinator_by_device_id(hass, device_id)
        if coordinator is None:
            _LOGGER.error("Coordinator not found for device %s", device_id)
            return {}
        paths = call.data.get("paths")
        if paths is None:
            _LOGGER.error("Missing paths argument")
            return {}
        if isinstance(paths, str):
            paths = [paths]
        if not isinstance(paths, list) or not paths:
            _LOGGER.error("paths must be a non-empty list of strings")
            return {}
        result = await coordinator.bhc.async_request_bulk(device_id, paths)
        return result or {}

    # Register our service with Home Assistant.
    hass.services.async_register(
        DOMAIN,
        "get_recordings_service",
        _admin_only(hass, get_recordings_service),
        supports_response=SupportsResponse.ONLY,
    )

    async def get_shadow_service(call: ServiceCall) -> ServiceResponse:
        """Return the raw MQTT device shadow for a Matter/Bacon device.

        Bacon devices are not pointt/REST devices, so get_custom_path_service
        cannot reach them. Their whole state lives in an MQTT device shadow,
        already cached on the coordinator; this returns reported/desired so the
        exact field layout can be inspected (see issues #160/#162).
        """
        device_id = str(call.data.get("device_id"))
        coordinator = _find_coordinator_by_device_id(hass, device_id)
        if coordinator is None:
            _LOGGER.error(
                "Coordinator not found for device %s", _mask_serial(device_id)
            )
            return {}
        if coordinator.device.get("deviceType") not in BACON_DEVICE_TYPES:
            _LOGGER.error("Device %s is not a Matter/bacon device", device_id)
            return {}
        data = coordinator.data
        # The shadow comes off the same MQTT account as capture_raw_service and
        # may carry the same pairing and network fields.
        return {
            "reported": async_redact_data(
                getattr(data, "reported", None), TO_REDACT_RAW
            ),
            "desired": async_redact_data(getattr(data, "desired", None), TO_REDACT_RAW),
        }

    # Register our service with Home Assistant.
    hass.services.async_register(
        DOMAIN,
        "get_shadow_service",
        _admin_only(hass, get_shadow_service),
        supports_response=SupportsResponse.ONLY,
    )

    async def capture_raw_service(call: ServiceCall) -> ServiceResponse:
        """Record everything a bacon device publishes over a fixed window.

        A deliberate counterpart to get_shadow_service rather than an option on
        it. The shadow is request/response, so it can be *fetched*; the ``topics``
        channel that carries roomTemperature is push-only, with no request verb
        anywhere in the protocol. Nothing can be asked for here, only waited for —
        hence a duration instead of a path, and a default window long enough to
        outlast the device's own publish interval (1800 s in the wild).
        """
        device_id = call.data.get("device_id")
        seconds = min(
            float(call.data.get("seconds", CAPTURE_RAW_DEFAULT_SECONDS)),
            CAPTURE_RAW_MAX_SECONDS,
        )
        client = _find_bacon_client(hass)
        if client is None:
            _LOGGER.error("No bacon (MQTT) devices are set up; nothing to capture")
            return {}

        serial = str(device_id) if device_id else None
        captured: dict[str, dict[str, Any]] = {}

        @callback
        def _record(message_serial: str | None, path: str, payload: Any) -> None:
            if serial is not None and message_serial != serial:
                return
            captured[f"{message_serial or '-'}/{path}"] = {
                "payload": payload,
                "received_at": dt_util.utcnow().isoformat(),
            }

        client.register_raw_listener(_record)
        try:
            await asyncio.sleep(seconds)
        finally:
            client.remove_raw_listener(_record)

        # The subscription covers the whole account, so the capture carries Matter
        # pairing secrets, MAC/SSID and serials: redact as diagnostics does.
        redacted = _redact_raw_snapshot(captured)
        return {
            "window_seconds": seconds,
            "device_id": _mask_serial(serial) if serial else None,
            "topics_seen": sorted(redacted),
            "captured": redacted,
        }

    hass.services.async_register(
        DOMAIN,
        "capture_raw_service",
        _admin_only(hass, capture_raw_service),
        supports_response=SupportsResponse.ONLY,
    )

    # Return boolean to indicate that initialization was successfully.
    return True
