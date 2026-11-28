"""Bosch HomeCom Custom Component."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
import re
from typing import Any

from homeassistant import config_entries, core
from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import BACON_DEVICE_TYPES, BACON_DH_TYPE, PRIMARY_PUMP_VOLUME_FLOW
from .coordinator import (
    BoschComModuleCoordinatorBaconRac,
    BoschComModuleCoordinatorCommodule,
    BoschComModuleCoordinatorIcom,
    BoschComModuleCoordinatorK40,
)
from .local_sensor import is_low_flow
from .sensor import _add_or_defer, _add_pending_sensors_later

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: core.HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the BoschCom binary sensors."""
    coordinators = config_entry.runtime_data
    entities = []
    pending_pumps = []
    for coordinator in coordinators:
        if coordinator.data.device["deviceType"] == "commodule":
            entities.append(BoschComCommoduleNetworkSensor(coordinator=coordinator))
        if coordinator.data.device["deviceType"] in ("k30", "k40"):
            for dev in coordinator.data.devices or []:
                if dev.get("rfConnectionStatus"):
                    dev_id = dev["id"].split("/")[-1]
                    entities.append(
                        BoschComThermostatRfStatusSensor(
                            coordinator=coordinator, dev_id=dev_id
                        )
                    )
        if isinstance(coordinator, BoschComModuleCoordinatorK40):
            # Heat source status tiles the app's dashboard shows (#161). A tile
            # the system does not serve is a 404 and gets no entity; one hidden
            # by a transient failure at setup is added by a later update.
            flag_pending: list = []
            for candidate in _heat_source_flag_candidates(coordinator):
                _add_or_defer(candidate, entities, flag_pending)
            if flag_pending:
                _add_pending_sensors_later(
                    coordinator, config_entry, flag_pending, async_add_entities
                )
        if isinstance(coordinator, BoschComModuleCoordinatorIcom):
            # One per circuit whose holidayMode/activated the gateway serves.
            for kind, refs in (
                ("heating_circuits", coordinator.data.heating_circuits),
                ("dhw_circuits", coordinator.data.dhw_circuits),
            ):
                for ref in refs or []:
                    if isinstance(ref.get("holidayActivated"), dict):
                        entities.append(
                            BoschComIcomHolidayActiveSensor(
                                coordinator, kind, ref["id"].split("/")[-1]
                            )
                        )
        if (
            isinstance(coordinator, BoschComModuleCoordinatorK40)
            and coordinator.local_first is not None
        ):
            pending = set()
            resources = (
                getattr(getattr(coordinator, "local_data", None), "resources", {}) or {}
            )
            for circuit in coordinator.data.heating_circuits or []:
                circuit_id = circuit["id"].split("/")[-1]
                if f"/heatingCircuits/{circuit_id}/pumpStatus" in resources:
                    entities.append(
                        BoschComK40LocalPumpStatusSensor(coordinator, circuit_id)
                    )
                else:
                    pending.add(circuit_id)
            if pending:
                pending_pumps.append((coordinator, pending))
            local_pending: list = []
            for candidate in (
                *_local_on_off_candidates(coordinator),
                _primary_low_flow_candidate(coordinator),
            ):
                _add_or_defer(candidate, entities, local_pending)
            if local_pending:
                _add_pending_sensors_later(
                    coordinator, config_entry, local_pending, async_add_entities
                )
        if coordinator.data.device["deviceType"] in BACON_DEVICE_TYPES:
            # Comfort features are switch entities (see switch.py); only the
            # connectivity sensor lives here.
            entities.append(BoschComBaconOnlineSensor(coordinator=coordinator))
        if coordinator.data.device["deviceType"] == BACON_DH_TYPE:
            # Tank and defrost flags exist on every Dry model; the condensate
            # pump only on units that have one, so that one waits until the
            # device first reports it.
            dh_pending: list = []
            for description in BACON_DH_BINARY_SENSORS:
                if description.always:
                    entities.append(
                        BoschComBaconDhBinarySensor(coordinator, description)
                    )
                else:
                    _add_or_defer(
                        _bacon_dh_binary_candidate(coordinator, description),
                        entities,
                        dh_pending,
                    )
            if dh_pending:
                _add_pending_sensors_later(
                    coordinator, config_entry, dh_pending, async_add_entities
                )
    async_add_entities(entities)
    for coordinator, pending in pending_pumps:

        @callback
        def _add_pumps_when_served(coordinator=coordinator, pending=pending) -> None:
            resources = (
                getattr(getattr(coordinator, "local_data", None), "resources", {}) or {}
            )
            present = {
                circuit_id
                for circuit_id in pending
                if f"/heatingCircuits/{circuit_id}/pumpStatus" in resources
            }
            if present:
                pending.difference_update(present)
                async_add_entities(
                    BoschComK40LocalPumpStatusSensor(coordinator, circuit_id)
                    for circuit_id in sorted(present)
                )

        config_entry.async_on_unload(
            coordinator.async_add_listener(_add_pumps_when_served)
        )


class BoschComCommoduleNetworkSensor(CoordinatorEntity, BinarySensorEntity):
    """Representation of a commodule network connectivity sensor."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorCommodule,
    ) -> None:
        """Initialize binary sensor entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "wb_network"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-eth0-state"
        self._coordinator = coordinator

    @staticmethod
    def _get_state_value(state: dict | None) -> str | None:
        """Extract value from a state dict."""
        if isinstance(state, dict):
            return state.get("value")
        return None

    @property
    def is_on(self) -> bool | None:
        """Get network connectivity status (eth0 or wifi)."""
        eth0 = self._get_state_value(self._coordinator.data.eth0_state)
        wifi = self._get_state_value(self._coordinator.data.wifi_state)
        if eth0 is None and wifi is None:
            return None
        return eth0 in ("on", "connected") or wifi in ("on", "connected")

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        """Return which network interfaces are active."""
        eth0 = self._get_state_value(self._coordinator.data.eth0_state)
        wifi = self._get_state_value(self._coordinator.data.wifi_state)
        return {"eth0": eth0, "wifi": wifi}

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        eth0 = self._get_state_value(self._coordinator.data.eth0_state)
        wifi = self._get_state_value(self._coordinator.data.wifi_state)
        if eth0 is None and wifi is None:
            self._attr_is_on = None
        else:
            self._attr_is_on = eth0 in ("on", "connected") or wifi in (
                "on",
                "connected",
            )
        self.async_write_ha_state()


class BoschComThermostatRfStatusSensor(CoordinatorEntity, BinarySensorEntity):
    """Thermostat RF connection status binary sensor."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        dev_id: str,
    ) -> None:
        """Initialize RF status binary sensor."""
        super().__init__(coordinator)
        self._attr_translation_key = "thermostat_rf_status"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{dev_id}-rf_status"
        self._coordinator = coordinator
        self._dev_id = dev_id

    def _get_rf_status(self) -> str | None:
        """Get RF connection status value."""
        for dev in self._coordinator.data.devices or []:
            if dev.get("id", "").endswith(f"/{self._dev_id}"):
                return (dev.get("rfConnectionStatus") or {}).get("value")
        return None

    @property
    def is_on(self) -> bool | None:
        """Return True if RF connection is active."""
        status = self._get_rf_status()
        if status is None:
            return None
        return status.lower() in ("online", "connected", "on")

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        status = self._get_rf_status()
        if status is None:
            self._attr_is_on = None
        else:
            self._attr_is_on = status.lower() in ("online", "connected", "on")
        self.async_write_ha_state()


class BoschComK40LocalPumpStatusSensor(CoordinatorEntity, BinarySensorEntity):
    """K40 circuit pump status from the read-only Local API.

    This is an on/off status, not a measured water-flow rate. A missing
    resource or local outage must be unavailable rather than falsely off.
    """

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_should_poll = False
    _attr_translation_key = "local_hc_pump_status"

    def __init__(
        self, coordinator: BoschComModuleCoordinatorK40, circuit_id: str
    ) -> None:
        super().__init__(coordinator)
        self._resource = f"/heatingCircuits/{circuit_id}/pumpStatus"
        self._attr_unique_id = f"{coordinator.unique_id}-{circuit_id}-local_pump_status"
        self._attr_device_info = coordinator.device_info
        self._attr_translation_placeholders = {"circuit": circuit_id.upper()}
        self._attr_is_on = self._read_status()

    def _read_status(self) -> bool | None:
        local = getattr(self.coordinator, "local_data", None)
        resources = getattr(local, "resources", None) or {}
        payload = resources.get(self._resource)
        value = payload.get("value") if isinstance(payload, dict) else None
        if value == "on":
            return True
        if value == "off":
            return False
        return None

    @property
    def available(self) -> bool:
        return bool(
            getattr(self.coordinator, "local_healthy", False)
            and self._attr_is_on is not None
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._attr_is_on = self._read_status()
        self.async_write_ha_state()


def _primary_low_flow_candidate(coordinator: BoschComModuleCoordinatorK40) -> tuple:
    """Return the heat source low-flow sensor as a candidate, built once served."""

    def served() -> bool:
        resources = getattr(getattr(coordinator, "local_data", None), "resources", None)
        return isinstance(resources, dict) and PRIMARY_PUMP_VOLUME_FLOW in resources

    return served, lambda: BoschComK40LocalPrimaryLowFlowSensor(coordinator)


class BoschComK40LocalPrimaryLowFlowSensor(CoordinatorEntity, BinarySensorEntity):
    """Heat source circuit flow below the flow sensor's measuring range.

    The gateway then reports its LOW_FLOW marker (65535) in place of the flow,
    which the volume flow sensor shows as unknown. This keeps the information
    that the pump runs slowly rather than not at all: a stopped pump reads 0.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "local_primary_flow_low"
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: BoschComModuleCoordinatorK40) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.unique_id}-local_primary_flow_low"
        self._attr_device_info = coordinator.device_info
        self._attr_is_on = self._read()

    def _read(self) -> bool | None:
        local = getattr(self.coordinator, "local_data", None)
        resources = getattr(local, "resources", None) or {}
        return is_low_flow(resources.get(PRIMARY_PUMP_VOLUME_FLOW))

    @property
    def available(self) -> bool:
        """Follow the gateway, like the other local entities."""
        return bool(
            getattr(self.coordinator, "local_healthy", False)
            and self._attr_is_on is not None
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._attr_is_on = self._read()
        self.async_write_ha_state()


# Gateway resources that report on/off, as (key, resource, device class).
# Created once the gateway serves them, like the optional local sensors.
LOCAL_ON_OFF_SENSORS: tuple[tuple[str, str, BinarySensorDeviceClass | None], ...] = (
    ("local_power_limitation", "/system/powerLimitation/active", None),
    (
        "local_thermal_disinfection",
        "/dhwCircuits/dhw1/tdrunningStatus",
        BinarySensorDeviceClass.RUNNING,
    ),
)


def _local_on_off_candidates(coordinator: BoschComModuleCoordinatorK40) -> list:
    """Return the on/off gateway sensors as candidates, built once served."""

    def served(resource: str) -> bool:
        resources = getattr(getattr(coordinator, "local_data", None), "resources", None)
        return isinstance(resources, dict) and resource in resources

    return [
        (
            lambda resource=resource: served(resource),
            lambda key=key, resource=resource, device_class=device_class: (
                BoschComK40LocalOnOffSensor(coordinator, key, resource, device_class)
            ),
        )
        for key, resource, device_class in LOCAL_ON_OFF_SENSORS
    ]


class BoschComK40LocalOnOffSensor(CoordinatorEntity, BinarySensorEntity):
    """An on/off stringValue from the read-only Local API.

    Anything but ``on``/``off``, a missing resource or a local outage is
    unavailable rather than falsely off.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        key: str,
        resource: str,
        device_class: BinarySensorDeviceClass | None,
    ) -> None:
        super().__init__(coordinator)
        self._resource = resource
        self._attr_translation_key = key
        self._attr_device_class = device_class
        self._attr_unique_id = f"{coordinator.unique_id}-{key}"
        self._attr_device_info = coordinator.device_info
        self._attr_is_on = self._read()

    def _read(self) -> bool | None:
        local = getattr(self.coordinator, "local_data", None)
        payload = (getattr(local, "resources", None) or {}).get(self._resource)
        value = payload.get("value") if isinstance(payload, dict) else None
        return {"on": True, "off": False}.get(value)

    @property
    def available(self) -> bool:
        return bool(
            getattr(self.coordinator, "local_healthy", False)
            and self._attr_is_on is not None
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._attr_is_on = self._read()
        self.async_write_ha_state()


# --- Bacon (Matter-commissioned) RAC ------------------------------------------


class BoschComBaconOnlineSensor(CoordinatorEntity, BinarySensorEntity):
    """Connectivity of a bacon device, from the topics/info payload."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, coordinator: BoschComModuleCoordinatorBaconRac) -> None:
        """Initialize binary sensor entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "bacon_online"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-online"

    @property
    def _info(self) -> dict:
        data = self.coordinator.data
        return (getattr(data, "info", None) if data else None) or {}

    @property
    def is_on(self) -> bool | None:
        """Return the device's own online flag, or None before it is known."""
        value = self._info.get("online")
        return bool(value) if isinstance(value, bool) else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the link quality and the versions the device reports alongside.

        The appliance firmware and the installed firmware package (from the
        ``$package`` shadow) have no better home than the connectivity sensor.
        """
        attributes: dict[str, Any] = {}
        quality = (self._info.get("network") or {}).get("signalQuality")
        if quality:
            attributes["signal_quality"] = quality
        appliance = self._info.get("appliance")
        if isinstance(appliance, dict) and appliance.get("firmwareVersion"):
            attributes["appliance_firmware"] = appliance["firmwareVersion"]
        get_package = getattr(
            getattr(self.coordinator, "client", None), "get_package", None
        )
        package = (
            get_package(self.coordinator.unique_id) if callable(get_package) else None
        )
        if isinstance(package, dict):
            for name, node in package.items():
                if not isinstance(node, dict):
                    continue
                attributes["firmware_package"] = name
                if node.get("version") is not None:
                    attributes["firmware_package_version"] = node["version"]
                auto = (node.get("attributes") or {}).get("autoUpdate")
                if isinstance(auto, bool):
                    attributes["firmware_auto_update"] = auto
                break
        return attributes


# --- Bacon dehumidifier (#248) --------------------------------------------------


@dataclass(frozen=True)
class BaconDhBinarySensorDescription:
    """A flag on a dehumidifier's push-only ``topics/sensor`` item."""

    field: str
    translation_key: str
    unique_suffix: str
    device_class: BinarySensorDeviceClass
    # Created at setup; otherwise only once the device first reports the field.
    always: bool = True


BACON_DH_BINARY_SENSORS: tuple[BaconDhBinarySensorDescription, ...] = (
    BaconDhBinarySensorDescription(
        field="waterTankFull",
        translation_key="bacon_water_tank_full",
        unique_suffix="water-tank-full",
        device_class=BinarySensorDeviceClass.PROBLEM,
    ),
    BaconDhBinarySensorDescription(
        field="defrostingActive",
        translation_key="bacon_defrosting",
        unique_suffix="defrosting",
        device_class=BinarySensorDeviceClass.RUNNING,
    ),
    BaconDhBinarySensorDescription(
        field="condensatePumpRunning",
        translation_key="bacon_condensate_pump",
        unique_suffix="condensate-pump",
        device_class=BinarySensorDeviceClass.RUNNING,
        always=False,
    ),
)


def _bacon_dh_sensor(coordinator: BoschComModuleCoordinatorBaconRac) -> dict:
    data = coordinator.data
    return (getattr(data, "sensor", None) if data else None) or {}


def _bacon_dh_binary_candidate(
    coordinator: BoschComModuleCoordinatorBaconRac,
    description: BaconDhBinarySensorDescription,
):
    """Pair a dehumidifier flag's presence check with its builder."""
    return (
        lambda: description.field in _bacon_dh_sensor(coordinator),
        partial(BoschComBaconDhBinarySensor, coordinator, description),
    )


class BoschComBaconDhBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Water tank full, defrosting or condensate pump running on a dehumidifier."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorBaconRac,
        description: BaconDhBinarySensorDescription,
    ) -> None:
        """Initialize binary sensor entity."""
        super().__init__(coordinator)
        self._field = description.field
        self._attr_translation_key = description.translation_key
        self._attr_device_class = description.device_class
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{description.unique_suffix}"

    @property
    def is_on(self) -> bool | None:
        """Return the reported flag, or None before it is known."""
        value = _bacon_dh_sensor(self.coordinator).get(self._field)
        return value if isinstance(value, bool) else None


# --- icom holiday periods -----------------------------------------------------

_HOLIDAY_PERIOD_RE = re.compile(r"^hm[1-5]$")


class BoschComIcomHolidayActiveSensor(CoordinatorEntity, BinarySensorEntity):
    """Whether one of the icom's holiday periods is active on a circuit.

    ``holidayMode/activated`` names the period (``hm1`` to ``hm5``) while one
    applies and something else otherwise, as the app reads it. The period's
    dates and modes come from ``/system/holidayModes/hm{N}``, which the
    library already fetches, so they ride along as attributes.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "holiday_active"
    _attr_icon = "mdi:beach"

    def __init__(
        self, coordinator: BoschComModuleCoordinatorIcom, kind: str, circuit_id: str
    ) -> None:
        """Initialize for one heating or DHW circuit."""
        super().__init__(coordinator)
        self._kind = kind
        self._circuit_id = circuit_id
        self._attr_translation_placeholders = {"circuit": circuit_id}
        self._attr_unique_id = f"{coordinator.unique_id}-{circuit_id}-holiday_active"
        self._attr_device_info = coordinator.device_info

    def _activated(self) -> str | None:
        data = self.coordinator.data
        for ref in (getattr(data, self._kind, None) if data else None) or []:
            if ref.get("id", "").endswith(f"/{self._circuit_id}"):
                node = ref.get("holidayActivated")
                return node.get("value") if isinstance(node, dict) else None
        return None

    def _period(self) -> dict | None:
        value = self._activated()
        if not isinstance(value, str) or not _HOLIDAY_PERIOD_RE.match(value):
            return None
        data = self.coordinator.data
        for ref in (getattr(data, "holiday_mode", None) if data else None) or []:
            if isinstance(ref, dict) and ref.get("id", "").endswith(f"/{value}"):
                return ref
        return {"id": value}

    @property
    def is_on(self) -> bool | None:
        """Return whether a holiday period applies, None before the first read."""
        value = self._activated()
        if value is None:
            return None
        return bool(_HOLIDAY_PERIOD_RE.match(str(value)))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Describe the active period: id, dates, modes, fixed temperature."""
        period = self._period()
        if period is None:
            return {}

        def value(key: str) -> Any:
            node = period.get(key)
            return node.get("value") if isinstance(node, dict) else None

        start = end = None
        dates = value("startStop")
        if isinstance(dates, str) and "/" in dates:
            start, end = dates.split("/", 1)
        return {
            "period": period.get("id", "").split("/")[-1],
            "start": start,
            "end": end,
            "heating_mode": value("hcMode"),
            "dhw_mode": value("dhwMode"),
            "fixed_temperature": value("fixTemperature"),
        }


# --- K40 heat source status tiles ---------------------------------------------

# heat_sources key -> (translation key, device class, icon, "on" test). The
# app treats chStatus as active unless it is "off" and the others as active
# when "on" (LocalConnectKeyFeatureDetectionExtensions); pvContactState is the
# heat pump's SG-ready / PV contact, on or off.
_HEAT_SOURCE_FLAGS: dict[str, tuple[str, BinarySensorDeviceClass | None, str, bool]] = {
    "chStatus": ("hs_ch_status", BinarySensorDeviceClass.HEAT, "mdi:radiator", False),
    "standbyMode": ("hs_standby_mode", None, "mdi:power-standby", True),
    "emergencyMode": (
        "hs_emergency_mode",
        BinarySensorDeviceClass.PROBLEM,
        "mdi:alert-circle-outline",
        True,
    ),
    "pvContactState": ("hs_pv_contact", None, "mdi:solar-power", True),
}


class BoschComK40HeatSourceFlagSensor(CoordinatorEntity, BinarySensorEntity):
    """An on/off status of the heat source, from the heat sources bulk."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: BoschComModuleCoordinatorK40, key: str) -> None:
        """Initialize for one heat_sources key."""
        super().__init__(coordinator)
        translation_key, device_class, icon, self._on_is_on = _HEAT_SOURCE_FLAGS[key]
        self._key = key
        self._attr_translation_key = translation_key
        self._attr_device_class = device_class
        self._attr_icon = icon
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{translation_key}"
        self._attr_suggested_object_id = translation_key

    @property
    def is_on(self) -> bool | None:
        """Return the state, None while the value is unknown."""
        value = _heat_source_value(self.coordinator, self._key)
        if not isinstance(value, str):
            return None
        value = value.lower()
        if self._on_is_on:
            return value in ("on", "true", "active")
        return value != "off"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the raw value, since the vocabulary is only partly known."""
        value = _heat_source_value(self.coordinator, self._key)
        return {"raw_value": value} if value is not None else {}


def _heat_source_value(coordinator: BoschComModuleCoordinatorK40, key: str) -> Any:
    data = coordinator.data
    node = ((getattr(data, "heat_sources", None) if data else None) or {}).get(key)
    return node.get("value") if isinstance(node, dict) else None


def _heat_source_flag_candidates(coordinator: BoschComModuleCoordinatorK40) -> list:
    """Return the status tiles as pending candidates."""
    return [
        (
            lambda key=key: _heat_source_value(coordinator, key) is not None,
            lambda key=key: BoschComK40HeatSourceFlagSensor(coordinator, key),
        )
        for key in _HEAT_SOURCE_FLAGS
    ]
