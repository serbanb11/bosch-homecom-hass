"""Bosch HomeCom Custom Component."""

from __future__ import annotations

import math
import time
from typing import Any

from homeassistant import config_entries, core
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import UnitOfElectricCurrent, UnitOfTemperature, UnitOfTime
from homeassistant.core import callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .bacon import (
    BACON_DH_LAUNDRY_MAX_HOURS,
    BACON_DH_MODE_LAUNDRY,
    bacon_meta_state,
    bacon_number,
)
from .const import BACON_AP_TYPE, BACON_DH_TYPE
from .coordinator import (
    BoschComModuleCoordinatorBaconRac,
    BoschComModuleCoordinatorCommodule,
    BoschComModuleCoordinatorIcom,
    BoschComModuleCoordinatorK40,
    BoschComModuleCoordinatorRrc2,
)
from .local_sensor import _state_values

PARALLEL_UPDATES = 1

# Air purifier duration timers: shadow field -> (translation key, unique suffix).
BACON_AP_TIMERS: dict[str, tuple[str, str]] = {
    "onTimer": ("bacon_on_timer", "on-timer"),
    "offTimer": ("bacon_off_timer", "off-timer"),
}
# Air 4000i bounds (minutes), used until topics/meta says otherwise.
BACON_AP_TIMER_DEFAULTS: dict[str, int] = {"min": 0, "max": 720, "step": 60}


async def async_setup_entry(
    hass: core.HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the BoschCom number entities."""
    coordinators = config_entry.runtime_data
    entities = []
    for coordinator in coordinators:
        if coordinator.data.device["deviceType"] == "commodule":
            for cp in coordinator.data.charge_points or []:
                cp_id = cp["id"].split("/")[-1]
                entities.append(
                    BoschComCommodulePriceNumber(coordinator=coordinator, cp_id=cp_id)
                )
                entities.append(
                    BoschComCommoduleLimitNumber(coordinator=coordinator, cp_id=cp_id)
                )
        if coordinator.data.device["deviceType"] in ("k30", "k40"):
            for entry in coordinator.data.ventilation or []:
                zone_id = entry["id"].split("/")[-1]
                duration = entry.get("summerBypassDuration") or {}
                if "value" in duration:
                    entities.append(
                        BoschComNumberVentilationSummerDuration(
                            coordinator=coordinator,
                            zone_id=zone_id,
                            min_value=duration.get("minValue", 1),
                            max_value=duration.get("maxValue", 12),
                        )
                    )
            pool = coordinator.data.pool
            if pool and (pool.get("setpointTemp") or {}).get("writeable"):
                setpoint = pool["setpointTemp"]
                entities.append(
                    BoschComK40PoolSetpointNumber(
                        coordinator=coordinator,
                        min_value=setpoint.get("minValue", 4),
                        max_value=setpoint.get("maxValue", 40),
                        step=setpoint.get("stepSize", 0.5),
                    )
                )
        if coordinator.data.device["deviceType"] == "rrc2":
            entities.extend(_build_rrc2_numbers(coordinator))
        if coordinator.data.device["deviceType"] == "icom":
            entities.extend(_build_icom_dhw_numbers(coordinator))
            entities.extend(_build_icom_hc_level_numbers(coordinator))
        if coordinator.data.device["deviceType"] == BACON_AP_TYPE:
            reported = getattr(coordinator.data, "reported", None) or {}
            entities.extend(
                BoschComBaconTimerNumber(coordinator=coordinator, field=field)
                for field in BACON_AP_TIMERS
                if field in reported
            )
        if coordinator.data.device["deviceType"] == BACON_DH_TYPE:
            entities.append(BoschComBaconLaundryTimerNumber(coordinator=coordinator))
    # Extra K40/ICOM number entities
    for coordinator in coordinators:
        if isinstance(
            coordinator,
            (BoschComModuleCoordinatorK40, BoschComModuleCoordinatorIcom),
        ):
            # DHW charge duration — available if extra_data has it
            dhw_dur = coordinator.extra_data.get("dhw_charge_duration")
            if isinstance(dhw_dur, dict) and dhw_dur.get("writeable"):
                entities.append(BoschComK40DhwChargeDurationNumber(coordinator))
            entities.extend(_build_k40_hc_tune_numbers(coordinator))

    async_add_entities(entities)


class BoschComCommodulePriceNumber(CoordinatorEntity, NumberEntity):
    """Representation of a commodule electricity price number."""

    _attr_has_entity_name = True
    _attr_mode = NumberMode.BOX
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorCommodule,
        cp_id: str,
    ) -> None:
        """Initialize number entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "wb_price"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{cp_id}-price"
        self._coordinator = coordinator
        self._cp_id = cp_id

    def _get_cp_data(self) -> dict | None:
        """Get charge point data."""
        for cp in self._coordinator.data.charge_points or []:
            if cp["id"].split("/")[-1] == self._cp_id:
                return cp
        return None

    @property
    def native_value(self) -> float | None:
        """Get current price value."""
        cp = self._get_cp_data()
        if cp is None:
            return None
        price = cp.get("price")
        if price is None:
            return None
        return price.get("value")

    async def async_set_native_value(self, value: float) -> None:
        """Set new price value."""
        device_id = self._coordinator.data.device["deviceId"]
        await self._coordinator.bhc.async_put_cp_conf_price(
            device_id, self._cp_id, value
        )
        await self._coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        cp = self._get_cp_data()
        if cp is not None:
            price = cp.get("price")
            if price is not None:
                self._attr_native_value = price.get("value")
            else:
                self._attr_native_value = None
        else:
            self._attr_native_value = None
        self.async_write_ha_state()


class BoschComCommoduleLimitNumber(CoordinatorEntity, NumberEntity):
    """Representation of a commodule charging current limit number."""

    _attr_has_entity_name = True
    _attr_mode = NumberMode.SLIDER
    _attr_should_poll = False
    _attr_native_min_value = 6
    _attr_native_max_value = 16
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorCommodule,
        cp_id: str,
    ) -> None:
        """Initialize number entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "wb_charge_limit"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{cp_id}-charge_limit"
        self._coordinator = coordinator
        self._cp_id = cp_id

    def _get_cp_data(self) -> dict | None:
        """Get charge point data."""
        for cp in self._coordinator.data.charge_points or []:
            if cp["id"].split("/")[-1] == self._cp_id:
                return cp
        return None

    @property
    def native_value(self) -> float | None:
        """Get current charging limit value."""
        cp = self._get_cp_data()
        if cp is None:
            return None
        raw = cp.get("telemetry") or {}
        telemetry = raw.get("values", raw)
        if not isinstance(telemetry, dict):
            return None
        val = telemetry.get("limit")
        if val is not None:
            try:
                return float(val)
            except (ValueError, TypeError):
                return None
        return None

    async def async_set_native_value(self, value: float) -> None:
        """Set new charging limit value."""
        device_id = self._coordinator.data.device["deviceId"]
        await self._coordinator.bhc.async_cp_set_limit(
            device_id, self._cp_id, int(value)
        )
        await self._coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        cp = self._get_cp_data()
        if cp is not None:
            raw = cp.get("telemetry") or {}
            telemetry = raw.get("values", raw)
            if isinstance(telemetry, dict):
                val = telemetry.get("limit")
                if val is not None:
                    try:
                        self._attr_native_value = float(val)
                    except (ValueError, TypeError):
                        self._attr_native_value = None
                else:
                    self._attr_native_value = None
            else:
                self._attr_native_value = None
        else:
            self._attr_native_value = None
        self.async_write_ha_state()


class BoschComNumberVentilationSummerDuration(CoordinatorEntity, NumberEntity):
    """Representation of ventilation summer-bypass manual override duration."""

    _attr_has_entity_name = True
    _attr_mode = NumberMode.SLIDER
    _attr_should_poll = False
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.HOURS

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        zone_id: str,
        min_value: float,
        max_value: float,
    ) -> None:
        """Initialize number entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "ventilation_summer_duration"
        self._attr_translation_placeholders = {"zone": zone_id}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = (
            f"{coordinator.unique_id}-{zone_id}-summerbypass-duration"
        )
        self._attr_suggested_object_id = zone_id + "_summerbypass_duration"
        self._attr_native_min_value = min_value
        self._attr_native_max_value = max_value
        self._coordinator = coordinator
        self._zone_id = zone_id

    def _get_zone(self) -> dict | None:
        """Return the ventilation zone entry."""
        for entry in self._coordinator.data.ventilation:
            if entry.get("id") == "/ventilation/" + self._zone_id:
                return entry
        return None

    @property
    def native_value(self) -> float | None:
        """Return current duration in hours."""
        zone = self._get_zone()
        if zone is None:
            return None
        val = (zone.get("summerBypassDuration") or {}).get("value")
        try:
            return float(val) if val is not None else None
        except (ValueError, TypeError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        """Send new duration to the device."""
        device_id = self._coordinator.data.device["deviceId"]
        await self._coordinator.bhc.async_set_ventilation_summer_duration(
            device_id, self._zone_id, value
        )
        await self._coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_native_value = self.native_value
        self.async_write_ha_state()


# ---- RRC2 numbers -----------------------------------------------------------


class BoschComRrc2Number(CoordinatorEntity, NumberEntity):
    """Writable scalar for one field of an RRC2 HC or DHW circuit."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorRrc2,
        *,
        scope: str,
        circuit_id: str,
        field: str,
        setter: str,
        name_suffix: str,
        unique_suffix: str,
        min_value: float,
        max_value: float,
        step: float,
        unit: str | None = None,
        icon: str | None = None,
        diagnostic: bool = True,
        cast: type = float,
    ) -> None:
        """Initialize one RRC2 number."""
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"
        self._attr_name = name_suffix
        self._attr_native_min_value = min_value
        self._attr_native_max_value = max_value
        self._attr_native_step = step
        self._attr_native_unit_of_measurement = unit
        self._attr_mode = NumberMode.BOX
        if icon:
            self._attr_icon = icon
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._scope = scope
        self._circuit_id = circuit_id
        self._field = field
        self._setter = setter
        self._cast = cast

    def _find_circuit(self) -> dict | None:
        refs = (
            self.coordinator.data.heating_circuits
            if self._scope == "hc"
            else self.coordinator.data.dhw_circuits
        )
        suffix = f"/{self._circuit_id}"
        for ref in refs or []:
            if ref.get("id", "").endswith(suffix):
                return ref
        return None

    @property
    def native_value(self) -> float | None:
        """Return the current value."""
        ref = self._find_circuit()
        if not ref:
            return None
        node = ref.get(self._field)
        if not isinstance(node, dict):
            return None
        val = node.get("value")
        if val is None:
            return None
        try:
            return float(val)
        except (ValueError, TypeError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        """Push the new value to the device."""
        device_id = self.coordinator.data.device["deviceId"]
        setter = getattr(self.coordinator.bhc, self._setter)
        await setter(device_id, self._circuit_id, self._cast(value))
        await self.coordinator.async_request_refresh()


def _build_rrc2_numbers(
    coordinator: BoschComModuleCoordinatorRrc2,
) -> list[NumberEntity]:
    """Build the standard RRC2 number set for one device."""
    entities: list[NumberEntity] = []

    hc_specs: list[dict[str, Any]] = [
        {
            "field": "heatCurveMax",
            "setter": "async_set_hc_heat_curve_max",
            "name": "heat_curve_max",
            "min": 40,
            "max": 90,
            "step": 1,
            "unit": UnitOfTemperature.CELSIUS,
        },
        {
            "field": "heatCurveMin",
            "setter": "async_set_hc_heat_curve_min",
            "name": "heat_curve_min",
            "min": 20,
            "max": 90,
            "step": 1,
            "unit": UnitOfTemperature.CELSIUS,
        },
        {
            "field": "maxSupply",
            "setter": "async_set_hc_max_supply",
            "name": "max_supply",
            "min": 25,
            "max": 90,
            "step": 1,
            "unit": UnitOfTemperature.CELSIUS,
        },
        {
            "field": "minSupply",
            "setter": "async_set_hc_min_supply",
            "name": "min_supply",
            "min": 10,
            "max": 90,
            "step": 1,
            "unit": UnitOfTemperature.CELSIUS,
        },
        {
            "field": "nightThreshold",
            "setter": "async_set_hc_night_threshold",
            "name": "night_threshold",
            "min": 5,
            "max": 30,
            "step": 0.5,
            "unit": UnitOfTemperature.CELSIUS,
        },
        {
            "field": "roomInfluence",
            "setter": "async_set_hc_room_influence",
            "name": "room_influence",
            "min": 0,
            "max": 3,
            "step": 1,
            "unit": None,
        },
    ]

    for ref in coordinator.data.heating_circuits or []:
        hc_id = ref["id"].split("/")[-1]
        for spec in hc_specs:
            if not isinstance(ref.get(spec["field"]), dict):
                continue
            entities.append(
                BoschComRrc2Number(
                    coordinator,
                    scope="hc",
                    circuit_id=hc_id,
                    field=spec["field"],
                    setter=spec["setter"],
                    name_suffix=f"{hc_id}_{spec['name']}",
                    unique_suffix=f"{hc_id}-{spec['name']}",
                    min_value=spec["min"],
                    max_value=spec["max"],
                    step=spec["step"],
                    unit=spec["unit"],
                )
            )

    dhw_specs: list[dict[str, Any]] = [
        {
            "field": "extraDhwDuration",
            "setter": "async_set_dhw_extra_dhw_duration",
            "name": "extra_dhw_duration",
            "min": 15,
            "max": 2880,
            "step": 15,
            "unit": UnitOfTime.MINUTES,
            "cast": int,
        },
        {
            "field": "temperatureLevelHigh",
            "setter": "async_set_dhw_temp_level_high",
            "name": "temperature_level_high",
            "min": 10,
            "max": 80,
            "step": 1,
            "unit": UnitOfTemperature.CELSIUS,
            "cast": float,
        },
        {
            "field": "thermalDisinfectTime",
            "setter": "async_set_dhw_thermal_disinfect_time",
            "name": "thermal_disinfect_time",
            "min": 0,
            "max": 1439,
            "step": 1,
            "unit": UnitOfTime.MINUTES,
            "cast": int,
        },
    ]

    for ref in coordinator.data.dhw_circuits or []:
        dhw_id = ref["id"].split("/")[-1]
        for spec in dhw_specs:
            if not isinstance(ref.get(spec["field"]), dict):
                continue
            entities.append(
                BoschComRrc2Number(
                    coordinator,
                    scope="dhw",
                    circuit_id=dhw_id,
                    field=spec["field"],
                    setter=spec["setter"],
                    name_suffix=f"{dhw_id}_{spec['name']}",
                    unique_suffix=f"{dhw_id}-{spec['name']}",
                    min_value=spec["min"],
                    max_value=spec["max"],
                    step=spec["step"],
                    unit=spec["unit"],
                    cast=spec.get("cast", float),
                )
            )

    return entities


# ---- ICOM DHW numbers -------------------------------------------------------


class BoschComIcomDhwNumber(CoordinatorEntity, NumberEntity):
    """Writable scalar for one DHW field of an icom heat pump."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorIcom,
        *,
        dhw_id: str,
        field: str,
        setter: str,
        name_suffix: str,
        unique_suffix: str,
        min_value: float,
        max_value: float,
        step: float,
        unit: str | None = None,
        icon: str | None = None,
        cast: type = float,
    ) -> None:
        """Initialize one icom DHW number."""
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"
        self._attr_name = name_suffix
        self._attr_native_min_value = min_value
        self._attr_native_max_value = max_value
        self._attr_native_step = step
        self._attr_native_unit_of_measurement = unit
        if icon:
            self._attr_icon = icon
        self._dhw_id = dhw_id
        self._field = field
        self._setter = setter
        self._cast = cast

    def _find_dhw(self) -> dict | None:
        suffix = f"/{self._dhw_id}"
        for ref in self.coordinator.data.dhw_circuits or []:
            if ref.get("id", "").endswith(suffix):
                return ref
        return None

    @property
    def native_value(self) -> float | None:
        """Return current value."""
        ref = self._find_dhw()
        if not ref:
            return None
        node = ref.get(self._field)
        if not isinstance(node, dict):
            return None
        val = node.get("value")
        if val is None:
            return None
        try:
            return float(val)
        except (ValueError, TypeError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        """Push new value to the device."""
        device_id = self.coordinator.data.device["deviceId"]
        setter = getattr(self.coordinator.bhc, self._setter)
        await setter(device_id, self._dhw_id, self._cast(value))
        await self.coordinator.async_request_refresh()


def _build_icom_dhw_numbers(
    coordinator: BoschComModuleCoordinatorIcom,
) -> list[NumberEntity]:
    """Build the writable icom DHW number set for one device."""
    entities: list[NumberEntity] = []

    for ref in coordinator.data.dhw_circuits or []:
        dhw_id = ref["id"].split("/")[-1]

        charge_dur = ref.get("chargeDuration")
        if isinstance(charge_dur, dict):
            entities.append(
                BoschComIcomDhwNumber(
                    coordinator,
                    dhw_id=dhw_id,
                    field="chargeDuration",
                    setter="async_set_dhw_charge_duration",
                    name_suffix=f"{dhw_id}_charge_duration",
                    unique_suffix=f"{dhw_id}-charge-duration",
                    min_value=charge_dur.get("minValue", 15),
                    max_value=charge_dur.get("maxValue", 2880),
                    step=15,
                    unit=UnitOfTime.MINUTES,
                    cast=int,
                )
            )

        single_setpoint = ref.get("singleChargeSetpoint")
        if isinstance(single_setpoint, dict):
            entities.append(
                BoschComIcomDhwNumber(
                    coordinator,
                    dhw_id=dhw_id,
                    field="singleChargeSetpoint",
                    setter="async_set_dhw_charge_setpoint",
                    name_suffix=f"{dhw_id}_single_charge_setpoint",
                    unique_suffix=f"{dhw_id}-single-charge-setpoint",
                    min_value=single_setpoint.get("minValue", 50),
                    max_value=single_setpoint.get("maxValue", 70),
                    step=1,
                    unit=UnitOfTemperature.CELSIUS,
                )
            )

    return entities


# Heating-circuit temperature levels the icom bulk already carries: ref key ->
# (translation key, unique suffix, library setter). Read from the circuit, so
# no extra request; the K40 exposes the same levels through HC_TUNE_FIELDS.
_ICOM_HC_LEVELS: dict[str, tuple[str, str, str]] = {
    "temperatureLevelComfort2": (
        "hc_comfort2",
        "comfort2",
        "async_set_hc_temp_level_comfort2",
    ),
    "temperatureLevelEco": ("hc_eco", "eco", "async_set_hc_temp_level_eco"),
}


class BoschComIcomHcLevelNumber(CoordinatorEntity, NumberEntity):
    """A heating-circuit temperature level (comfort or eco) of an icom."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorIcom,
        *,
        hc_id: str,
        field: str,
        min_value: float,
        max_value: float,
        step: float,
    ) -> None:
        """Initialize one level of one circuit."""
        super().__init__(coordinator)
        translation_key, suffix, setter = _ICOM_HC_LEVELS[field]
        self._hc_id = hc_id
        self._field = field
        self._setter = setter
        self._attr_translation_key = translation_key
        self._attr_translation_placeholders = {"circuit": hc_id}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{hc_id}-{suffix}"
        self._attr_native_min_value = min_value
        self._attr_native_max_value = max_value
        self._attr_native_step = step

    def _node(self) -> dict | None:
        for ref in self.coordinator.data.heating_circuits or []:
            if ref.get("id", "").endswith(f"/{self._hc_id}"):
                node = ref.get(self._field)
                return node if isinstance(node, dict) else None
        return None

    @property
    def native_value(self) -> float | None:
        """Return the level the device reports."""
        value = (self._node() or {}).get("value")
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        """Write the level and re-read."""
        setter = getattr(self.coordinator.bhc, self._setter)
        await setter(self.coordinator.unique_id, self._hc_id, float(value))
        await self.coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data."""
        self.async_write_ha_state()


def _build_icom_hc_level_numbers(
    coordinator: BoschComModuleCoordinatorIcom,
) -> list[NumberEntity]:
    """One number per level the circuit reports with a value."""
    entities: list[NumberEntity] = []
    for ref in coordinator.data.heating_circuits or []:
        hc_id = ref["id"].split("/")[-1]
        for field in _ICOM_HC_LEVELS:
            node = ref.get(field)
            if not isinstance(node, dict) or node.get("value") is None:
                continue
            entities.append(
                BoschComIcomHcLevelNumber(
                    coordinator,
                    hc_id=hc_id,
                    field=field,
                    min_value=float(node.get("minValue", 5)),
                    max_value=float(node.get("maxValue", 30)),
                    step=float(node.get("stepSize") or 0.5),
                )
            )
    return entities


# ===================================================================
# Extra K40 number (endpoints not yet in homecom_alt library)
# ===================================================================


class BoschComK40DhwChargeDurationNumber(CoordinatorEntity, NumberEntity):
    """Number entity for DHW charge duration in minutes."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: BoschComModuleCoordinatorK40) -> None:
        """Initialize DHW charge duration number."""
        super().__init__(coordinator)
        self._attr_translation_key = "dhw_charge_duration"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-dhw_charge_duration"
        self._attr_suggested_object_id = "dhw_charge_duration"
        self._attr_native_unit_of_measurement = "min"
        self._attr_native_min_value = 60
        self._attr_native_max_value = 2880
        self._attr_native_step = 30

    @property
    def native_value(self) -> float | None:
        """Return current duration value."""
        data = self.coordinator.extra_data.get("dhw_charge_duration")
        if data and isinstance(data, dict):
            return data.get("value")
        return None

    async def async_set_native_value(self, value: float) -> None:
        """Set the charge duration."""
        await self.coordinator.bhc.async_set_dhw_charge_duration(
            self.coordinator.data.device["deviceId"], "dhw1", int(value)
        )
        await self.coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data."""
        data = self.coordinator.extra_data.get("dhw_charge_duration")
        if data and isinstance(data, dict):
            self._attr_native_value = data.get("value")
        self.async_write_ha_state()


class BoschComK40PoolSetpointNumber(CoordinatorEntity, NumberEntity):
    """Number entity for the swimming pool target temperature."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        min_value: float,
        max_value: float,
        step: float,
    ) -> None:
        """Initialize pool setpoint number."""
        super().__init__(coordinator)
        self._attr_translation_key = "pool_setpoint_temp"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-pool_setpoint_temp"
        self._attr_suggested_object_id = "pool_setpoint_temp"
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_native_min_value = min_value
        self._attr_native_max_value = max_value
        self._attr_native_step = step

    def _value(self) -> float | None:
        pool = self.coordinator.data.pool
        if not pool:
            return None
        setpoint = pool.get("setpointTemp")
        if not setpoint:
            return None
        value = setpoint.get("value")
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @property
    def native_value(self) -> float | None:
        """Return the current pool setpoint."""
        return self._value()

    async def async_set_native_value(self, value: float) -> None:
        """Set the pool target temperature."""
        await self.coordinator.bhc.async_put_pool_setpoint_temp(
            self.coordinator.data.device["deviceId"], float(value)
        )
        await self.coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data."""
        self._attr_native_value = self._value()
        self.async_write_ha_state()


# HC_TUNE_FIELDS numbers -> step used when the device sends no stepSize.
# The range has no fallback: without the device's own minValue/maxValue there
# is no entity, since a guessed ceiling could let a floor-heating circuit run
# hotter than its installer allowed.
_HC_TUNE_NUMBER_STEPS: dict[str, float] = {
    "max_flow_temp": 1.0,
    "suwi_threshold": 1.0,
    "comfort2": 0.5,
    "eco": 0.5,
    "heat_curve_min": 1.0,
    "heat_curve_max": 1.0,
}


def _build_k40_hc_tune_numbers(
    coordinator: BoschComModuleCoordinatorK40 | BoschComModuleCoordinatorIcom,
) -> list:
    """Writable weather-comp / UFH settings the device reports, per circuit.

    ``extra_data`` carries only the coordinator's HC_TUNE_SETTINGS, so the
    others produce no entity.
    """
    entities = []
    for key, data in coordinator.extra_data.items():
        hc_id, _, setting = key.partition("_")
        if not hc_id.startswith("hc") or setting not in _HC_TUNE_NUMBER_STEPS:
            continue
        if not (
            isinstance(data, dict)
            and data.get("writeable")
            and data.get("value") is not None
            and data.get("minValue") is not None
            and data.get("maxValue") is not None
        ):
            continue
        entities.append(
            BoschComK40HcTuneNumber(
                coordinator,
                key=key,
                min_value=float(data["minValue"]),
                max_value=float(data["maxValue"]),
                step=float(data.get("stepSize") or _HC_TUNE_NUMBER_STEPS[setting]),
            )
        )
    return entities


class BoschComK40HcTuneNumber(CoordinatorEntity, NumberEntity):
    """Writable K40/icom heating-circuit temperature (flow, SuWi, heat curve)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40 | BoschComModuleCoordinatorIcom,
        *,
        key: str,
        min_value: float,
        max_value: float,
        step: float,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._key = key
        hc_id, _, setting = key.partition("_")
        self._attr_translation_key = f"hc_tune_{setting}"
        self._attr_translation_placeholders = {"number": hc_id.removeprefix("hc")}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{key}"
        self._attr_native_min_value = min_value
        self._attr_native_max_value = max_value
        self._attr_native_step = step

    def _data(self) -> dict | None:
        data = self.coordinator.extra_data.get(self._key)
        return data if isinstance(data, dict) else None

    def _device_limit(self, field: str) -> float | None:
        """The device's current ``minValue``/``maxValue``.

        Read on every update, not kept from setup: the levels bound each other
        (eco max = comfort2 - 0.5, comfort2 min = eco + 0.5, #252).
        """
        data = self._data()
        try:
            return float(data[field]) if data else None
        except (KeyError, TypeError, ValueError):
            return None

    def _off_value(self) -> float | None:
        """The value the device marks as OFF, when it lies below the range.

        A setback level reports ``"state": [{"off": 0.0}]`` and value 0.0 when
        it is switched off, outside its own minValue (#252).
        """
        data = self._data()
        low = self._device_limit("minValue")
        if data is None or low is None:
            return None
        offs = [
            float(value)
            for value in _state_values(data.get("state"))
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        ]
        below = [value for value in offs if value < low]
        return max(below) if below else None

    @property
    def native_min_value(self) -> float:
        """Lowest settable value: the OFF marker if there is one, else minValue."""
        off = self._off_value()
        if off is not None:
            return off
        low = self._device_limit("minValue")
        return self._attr_native_min_value if low is None else low

    @property
    def native_max_value(self) -> float:
        """Highest settable value, as the device reports it now."""
        high = self._device_limit("maxValue")
        return self._attr_native_max_value if high is None else high

    @property
    def native_value(self) -> float | None:
        """Return current value (the OFF marker itself when switched off)."""
        data = self._data()
        if data is None:
            return None
        try:
            return float(data["value"])
        except (KeyError, TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        """Write the value; anything below the device's minimum switches OFF.

        That mirrors the app, which offers OFF and then minValue..maxValue.
        """
        off = self._off_value()
        low = self._device_limit("minValue")
        if off is not None and low is not None and value < low:
            value = off
        await self.coordinator.async_set_hc_tune(self._key, float(value))

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data."""
        self.async_write_ha_state()


# --- Bacon (Matter-commissioned) air purifier --------------------------------


class BoschComBaconTimerNumber(
    CoordinatorEntity[BoschComModuleCoordinatorBaconRac], NumberEntity
):
    """A purifier duration timer: turn on (``onTimer``) or off (``offTimer``) after.

    Minutes, 0 cancels; bounds and step (0..720 by 60 on the Air 4000i) come
    from topics/meta when it has arrived.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:timer-outline"

    def __init__(
        self, coordinator: BoschComModuleCoordinatorBaconRac, field: str
    ) -> None:
        """Initialize the number entity."""
        super().__init__(coordinator)
        self._field = field
        key, suffix = BACON_AP_TIMERS[field]
        self._attr_translation_key = key
        self._attr_unique_id = f"{coordinator.unique_id}-{suffix}"
        self._attr_device_info = coordinator.device_info

    def _bound(self, name: str) -> float:
        data = self.coordinator.data
        meta = bacon_meta_state(getattr(data, "metadata", None) if data else None)
        field_meta = meta.get(self._field)
        value = field_meta.get(name) if isinstance(field_meta, dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        return float(BACON_AP_TIMER_DEFAULTS[name])

    @property
    def native_min_value(self) -> float:
        """Return the lower bound from topics/meta."""
        return self._bound("min")

    @property
    def native_max_value(self) -> float:
        """Return the upper bound from topics/meta."""
        return self._bound("max")

    @property
    def native_step(self) -> float:
        """Return the step from topics/meta."""
        return self._bound("step")

    @property
    def native_value(self) -> float | None:
        """Return the remaining/armed duration in minutes."""
        data = self.coordinator.data
        value = ((getattr(data, "reported", None) if data else None) or {}).get(
            self._field
        )
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    async def async_set_native_value(self, value: float) -> None:
        """Arm (or with 0, cancel) the timer."""
        await self.coordinator.bhc.async_set_timer(self._field, int(value))
        await self.coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()


# --- Bacon (Matter-commissioned) dehumidifier (#248) ---------------------------


class BoschComBaconLaundryTimerNumber(
    CoordinatorEntity[BoschComModuleCoordinatorBaconRac], NumberEntity
):
    """The dehumidifier's laundry timer, in hours; 0 is constant drying.

    The shadow holds the end time (``laundryModeTimestamp``, epoch seconds), so
    the value shown is the whole hours left, rounded up. As in the HomeCom app
    (1..12 hours, or "constant"), it is only offered in laundry mode.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_native_min_value = 0
    _attr_native_max_value = BACON_DH_LAUNDRY_MAX_HOURS
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:timer-outline"
    _attr_translation_key = "bacon_laundry_timer"

    def __init__(self, coordinator: BoschComModuleCoordinatorBaconRac) -> None:
        """Initialize the number entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.unique_id}-laundry-timer"
        self._attr_device_info = coordinator.device_info

    @property
    def _reported(self) -> dict:
        data = self.coordinator.data
        return (getattr(data, "reported", None) if data else None) or {}

    @property
    def available(self) -> bool:
        """Only in laundry mode, where the app offers the timer."""
        return (
            super().available and self._reported.get("opMode") == BACON_DH_MODE_LAUNDRY
        )

    @property
    def native_value(self) -> float | None:
        """Return the hours left on the timer, or 0 for constant drying."""
        end = bacon_number(self._reported.get("laundryModeTimestamp"))
        if end is None:
            return None
        remaining = end - time.time()
        if end <= 0 or remaining <= 0:
            return 0
        return float(min(BACON_DH_LAUNDRY_MAX_HOURS, math.ceil(remaining / 3600)))

    async def async_set_native_value(self, value: float) -> None:
        """Arm the timer for that many hours, or with 0 switch to constant."""
        await self.coordinator.bhc.async_set_laundry_timer(int(value))
        await self.coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()
