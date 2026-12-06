"""Bosch HomeCom Custom Component."""

from datetime import timedelta
from typing import Any

from homeassistant import config_entries, core
from homeassistant.components.select import SelectEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import (
    BoschComModuleCoordinatorCommodule,
    BoschComModuleCoordinatorIcom,
    BoschComModuleCoordinatorK40,
    BoschComModuleCoordinatorRac,
    BoschComModuleCoordinatorRrc2,
)

SCAN_INTERVAL = timedelta(minutes=1440)


async def async_setup_entry(
    hass: core.HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the BoschCom airflows and porgram selects."""
    coordinators = config_entry.runtime_data
    entities = []
    for coordinator in coordinators:
        if coordinator.data.device["deviceType"] == "rac":
            if next(
                (
                    ref
                    for ref in coordinator.data.stardard_functions
                    if "airFlowHorizontal" in ref["id"]
                ),
                None,
            ):
                entities.append(
                    BoschComSelectAirflowHorizontal(
                        coordinator=coordinator, field="horizontal"
                    )
                )
            if next(
                (
                    ref
                    for ref in coordinator.data.stardard_functions
                    if "airFlowVertical" in ref["id"]
                ),
                None,
            ):
                entities.append(
                    BoschComSelectAirflowVertical(
                        coordinator=coordinator, field="vertical"
                    )
                )
            if next(
                (
                    ref
                    for ref in coordinator.data.switch_programs
                    if "activeProgram" in ref["id"]
                ),
                None,
            ):
                entities.append(
                    BoschComSelectProgram(coordinator=coordinator, field="program")
                )
        if coordinator.data.device["deviceType"] in ["k30", "k40", "icom"]:
            pool = getattr(coordinator.data, "pool", None)
            if pool and (pool.get("additionalHeaterMode") or {}).get("allowedValues"):
                entities.append(
                    BoschComK40PoolAdditionalHeaterSelect(
                        coordinator=coordinator,
                        allowedValues=pool["additionalHeaterMode"]["allowedValues"],
                    )
                )
            for entry in coordinator.data.dhw_circuits or []:
                dhw_id = entry["id"].split("/")[-1]
                if (
                    entry.get("operationMode")
                    and "allowedValues" in entry["operationMode"]
                ):
                    entities.append(
                        BoschComSelectDhwOperationMode(
                            coordinator=coordinator,
                            field=dhw_id,
                            allowedValues=entry["operationMode"]["allowedValues"],
                        )
                    )
                if (
                    entry.get("currentTemperatureLevel")
                    and "allowedValues" in entry["currentTemperatureLevel"]
                ):
                    entities.append(
                        BoschComSelectDhwCurrentTemp(
                            coordinator=coordinator,
                            field=dhw_id,
                            allowedValues=entry["currentTemperatureLevel"][
                                "allowedValues"
                            ],
                        )
                    )
            for entry in coordinator.data.heating_circuits or []:
                hc_id = entry["id"].split("/")[-1]
                if (
                    entry.get("operationMode")
                    and "allowedValues" in entry["operationMode"]
                ):
                    entities.append(
                        BoschComSelectHcOperationMode(
                            coordinator=coordinator,
                            field=hc_id,
                            allowedValues=entry["operationMode"]["allowedValues"],
                        )
                    )
                program = entry.get("activeSwitchProgram")
                if (
                    isinstance(coordinator, BoschComModuleCoordinatorIcom)
                    and isinstance(program, dict)
                    and program.get("value") is not None
                ):
                    entities.append(
                        BoschComSelectHcSwitchProgram(
                            coordinator=coordinator, field=hc_id
                        )
                    )
                suwi_source = _suwi_source(entry)
                if suwi_source is not None:
                    entities.append(
                        BoschComSelectHcSuwiMode(
                            coordinator=coordinator,
                            field=hc_id,
                            allowedValues=entry[suwi_source]["allowedValues"],
                            source=suwi_source,
                        )
                    )
                if (
                    entry.get("heatCoolMode")
                    and "allowedValues" in entry["heatCoolMode"]
                ):
                    entities.append(
                        BoschComSelectHcHeatcoolMode(
                            coordinator=coordinator,
                            field=hc_id,
                            allowedValues=entry["heatCoolMode"]["allowedValues"],
                        )
                    )
                if (
                    entry.get("coolingOperationMode")
                    and "allowedValues" in entry["coolingOperationMode"]
                ):
                    entities.append(
                        BoschComSelectHcCoolingOperationMode(
                            coordinator=coordinator,
                            field=hc_id,
                            allowedValues=entry["coolingOperationMode"][
                                "allowedValues"
                            ],
                        )
                    )
                if (
                    entry.get("nightSwitchMode")
                    and "allowedValues" in entry["nightSwitchMode"]
                ):
                    entities.append(
                        BoschComSelectHcNightSwitchMode(
                            coordinator=coordinator,
                            field=hc_id,
                            allowedValues=entry["nightSwitchMode"]["allowedValues"],
                        )
                    )
                if entry.get("control") and "allowedValues" in entry["control"]:
                    entities.append(
                        BoschComSelectHcControl(
                            coordinator=coordinator,
                            field=hc_id,
                            allowedValues=entry["control"]["allowedValues"],
                        )
                    )
            for entry in coordinator.data.ventilation or []:
                zone_id = entry["id"].split("/")[-1]
                if (
                    entry.get("summerBypassEnable")
                    and "allowedValues" in entry["summerBypassEnable"]
                ):
                    entities.append(
                        BoschComSelectVentilationSummerEnable(
                            coordinator=coordinator,
                            field=zone_id,
                            allowedValues=entry["summerBypassEnable"]["allowedValues"],
                        )
                    )
            holiday_mode = getattr(coordinator.data, "holiday_mode", None)
            if isinstance(holiday_mode, dict) and "allowedValues" in holiday_mode:
                entities.append(
                    BoschComSelectHolidayMode(
                        coordinator=coordinator,
                        field="holiday_mode",
                        allowedValues=holiday_mode["allowedValues"],
                    )
                )
            away_mode = getattr(coordinator.data, "away_mode", None)
            if isinstance(away_mode, dict) and "allowedValues" in away_mode:
                entities.append(
                    BoschComSelectAwayMode(
                        coordinator=coordinator,
                        field="away_mode",
                        allowedValues=away_mode["allowedValues"],
                    )
                )
        if coordinator.data.device["deviceType"] == "rrc2":
            entities.extend(_build_rrc2_selects(coordinator))
        if coordinator.data.device["deviceType"] == "commodule":
            for cp in coordinator.data.charge_points or []:
                cp_id = cp["id"].split("/")[-1]
                strategy = cp.get("chargingStrategy") or {}
                allowed_values = strategy.get("allowedValues")
                if allowed_values:
                    entities.append(
                        BoschComCommoduleChargingStrategySelect(
                            coordinator=coordinator,
                            cp_id=cp_id,
                            allowed_values=allowed_values,
                        )
                    )
    # Extra K40/ICOM select entities from extra_data
    for coordinator in coordinators:
        if isinstance(
            coordinator,
            (BoschComModuleCoordinatorK40, BoschComModuleCoordinatorIcom),
        ):
            extra = coordinator.extra_data
            ah = extra.get("additional_heater")
            if isinstance(ah, dict) and "allowedValues" in ah:
                entities.append(
                    BoschComK40ExtraSelect(
                        coordinator,
                        "additional_heater",
                        "additional_heater_mode",
                        "additional_heater",
                        ah["allowedValues"],
                        "async_put_additional_heater_mode",
                    )
                )
            sm = extra.get("silent_mode")
            if isinstance(sm, dict) and "allowedValues" in sm:
                entities.append(
                    BoschComK40ExtraSelect(
                        coordinator,
                        "silent_mode",
                        "silent_mode",
                        "silent_mode",
                        sm["allowedValues"],
                        "async_put_silent_mode",
                    )
                )
            if isinstance(coordinator, BoschComModuleCoordinatorK40):
                entities.extend(_build_k40_hc_control_type_selects(coordinator))

    async_add_entities(entities)


class BoschComSelectAirflowHorizontal(CoordinatorEntity, SelectEntity):
    """Representation of Horizontal airflow select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorRac,
        field: str,
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "airflow_horizontal"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field
        self._coordinator = coordinator
        self._attr_should_poll = False

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await self._coordinator.bhc.async_set_horizontal_swing_mode(
            self._coordinator.data.device["deviceId"], option
        )

        await self._coordinator.async_request_refresh()

    @property
    def options(self) -> list[str]:
        """Gets all of the names of rooms that we are currently aware of."""
        airFlowHorizontal = next(
            (
                ref
                for ref in self._coordinator.data.stardard_functions
                if "airFlowHorizontal" in ref["id"]
            ),
            None,
        )
        if airFlowHorizontal is None:
            return []
        return airFlowHorizontal.get("allowedValues", [])

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""
        airFlowHorizontal = next(
            (
                ref
                for ref in self._coordinator.data.stardard_functions
                if "airFlowHorizontal" in ref["id"]
            ),
            None,
        )
        if airFlowHorizontal is None:
            return None
        return airFlowHorizontal.get("value")

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        airFlowHorizontal = next(
            (
                ref
                for ref in self._coordinator.data.stardard_functions
                if "airFlowHorizontal" in ref["id"]
            ),
            None,
        )
        if airFlowHorizontal is not None:
            self._attr_current_option = airFlowHorizontal.get("value")
        self.async_write_ha_state()


class BoschComSelectAirflowVertical(CoordinatorEntity, SelectEntity):
    """Representation of Vertical airflow select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorRac,
        field: str,
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "airflow_vertical"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field
        self._coordinator = coordinator
        self._attr_should_poll = False

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await self._coordinator.bhc.async_set_vertical_swing_mode(
            self._coordinator.data.device["deviceId"], option
        )

        await self._coordinator.async_request_refresh()

    @property
    def options(self) -> list[str]:
        """Gets all of the names of rooms that we are currently aware of."""
        airFlowVertical = next(
            (
                ref
                for ref in self._coordinator.data.stardard_functions
                if "airFlowVertical" in ref["id"]
            ),
            None,
        )
        if airFlowVertical is None:
            return []
        return airFlowVertical.get("allowedValues", [])

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""
        airFlowVertical = next(
            (
                ref
                for ref in self._coordinator.data.stardard_functions
                if "airFlowVertical" in ref["id"]
            ),
            None,
        )
        if airFlowVertical is None:
            return None
        return airFlowVertical.get("value")

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        airFlowVertical = next(
            (
                ref
                for ref in self._coordinator.data.stardard_functions
                if "airFlowVertical" in ref["id"]
            ),
            None,
        )
        if airFlowVertical is not None:
            self._attr_current_option = airFlowVertical.get("value")
        self.async_write_ha_state()


class BoschComSelectProgram(CoordinatorEntity, SelectEntity):
    """Representation of program select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorRac,
        field: str,
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "program"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field
        self._coordinator = coordinator
        self._attr_should_poll = False

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await self._coordinator.bhc.async_control_program(
            self._coordinator.data.device["deviceId"], "on"
        )
        await self._coordinator.bhc.async_switch_program(
            self._coordinator.data.device["deviceId"], option
        )

        await self._coordinator.async_request_refresh()

    @property
    def options(self) -> list[str]:
        """Gets all of the names of rooms that we are currently aware of."""
        programs = next(
            (
                ref
                for ref in (self._coordinator.data.switch_programs or [])
                if "activeProgram" in ref["id"]
            ),
            None,
        )
        if programs is None:
            return ["off"]
        return programs.get("allowedValues", []) + ["off"]

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""
        programs = self._coordinator.data.switch_programs or []
        enabled = next(
            (ref for ref in programs if "switchPrograms/enabled" in ref["id"]),
            None,
        )
        if enabled is None:
            return None
        if enabled.get("value") == "off":
            return "off"

        program = next(
            (ref for ref in programs if "activeProgram" in ref["id"]),
            None,
        )
        return program.get("value") if program else None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()


class BoschComSelectDhwOperationMode(CoordinatorEntity, SelectEntity):
    """Representation of dhw operation mode select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
        allowedValues: list[str],
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "dhw_operation_mode"
        self._attr_translation_placeholders = {"circuit": field}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field
        self._coordinator = coordinator
        self._attr_should_poll = False
        self._attr_options = allowedValues
        self.field = field

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await self._coordinator.bhc.async_put_dhw_operation_mode(
            self._coordinator.data.device["deviceId"], self.field, option
        )

        await self._coordinator.async_request_refresh()

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""

        def safe_get(data, key, default="unknown"):
            """Return unknown if null."""
            value = data.get(key)
            return value if value is not None else default

        operationMode = None

        for entry in self.coordinator.data.dhw_circuits or []:
            if entry.get("id") == "/dhwCircuits/" + self.field:
                operationMode = safe_get(entry.get("operationMode") or {}, "value")

        return operationMode

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""

        def safe_get(data, key, default="unknown"):
            """Return unknown if null."""
            value = data.get(key)
            return value if value is not None else default

        operationMode = None

        for entry in self.coordinator.data.dhw_circuits or []:
            if entry.get("id") == "/dhwCircuits/" + self.field:
                operationMode = safe_get(entry.get("operationMode") or {}, "value")

        self._attr_current_option = operationMode
        self.async_write_ha_state()


class BoschComK40PoolAdditionalHeaterSelect(CoordinatorEntity, SelectEntity):
    """Representation of the swimming pool additional-heater mode select."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        allowedValues: list[str],
    ) -> None:
        """Initialize pool additional-heater select."""
        super().__init__(coordinator)
        self._coordinator = coordinator
        self._attr_translation_key = "pool_additional_heater_mode"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-pool_additional_heater_mode"
        self._attr_suggested_object_id = "pool_additional_heater_mode"
        self._attr_options = allowedValues

    def _current(self) -> str | None:
        pool = self._coordinator.data.pool
        if not pool:
            return None
        mode = pool.get("additionalHeaterMode")
        if not mode:
            return None
        return mode.get("value")

    @property
    def current_option(self) -> str | None:
        """Return the current additional-heater mode."""
        return self._current()

    async def async_select_option(self, option: str) -> None:
        """Set the additional-heater mode."""
        await self._coordinator.bhc.async_put_pool_additional_heater_mode(
            self._coordinator.data.device["deviceId"], option
        )
        await self._coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_current_option = self._current()
        self.async_write_ha_state()


class BoschComSelectDhwCurrentTemp(CoordinatorEntity, SelectEntity):
    """Representation of dhw current temp select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
        allowedValues: list[str],
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "dhw_current_temp"
        self._attr_translation_placeholders = {"circuit": field}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}-temp"
        self._attr_suggested_object_id = field + "_temp"
        self._coordinator = coordinator
        self._attr_should_poll = False
        self._attr_options = allowedValues
        self.field = field

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await self._coordinator.bhc.async_put_dhw_current_temp_level(
            self._coordinator.data.device["deviceId"], self.field, option
        )

        await self._coordinator.async_request_refresh()

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""

        def safe_get(data, key, default="unknown"):
            """Return unknown if null."""
            value = data.get(key)
            return value if value is not None else default

        currentTemperatureLevel = None

        for entry in self.coordinator.data.dhw_circuits or []:
            if entry.get("id") == "/dhwCircuits/" + self.field:
                currentTemperatureLevel = safe_get(
                    entry.get("currentTemperatureLevel") or {}, "value"
                )

        return currentTemperatureLevel

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""

        def safe_get(data, key, default="unknown"):
            """Return unknown if null."""
            value = data.get(key)
            return value if value is not None else default

        currentTemperatureLevel = None

        for entry in self.coordinator.data.dhw_circuits or []:
            if entry.get("id") == "/dhwCircuits/" + self.field:
                currentTemperatureLevel = safe_get(
                    entry.get("currentTemperatureLevel") or {}, "value"
                )

        self._attr_current_option = currentTemperatureLevel
        self.async_write_ha_state()


class BoschComSelectHcOperationMode(CoordinatorEntity, SelectEntity):
    """Representation of hc operation mode select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
        allowedValues: list[str],
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "hc_operation_mode"
        self._attr_translation_placeholders = {"circuit": field}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field
        self._coordinator = coordinator
        self._attr_should_poll = False
        self._attr_options = allowedValues
        self.field = field

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await self._coordinator.bhc.async_put_hc_operation_mode(
            self._coordinator.data.device["deviceId"], self.field, option
        )

        await self._coordinator.async_request_refresh()

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""

        def safe_get(data, key, default="unknown"):
            """Return unknown if null."""
            value = data.get(key)
            return value if value is not None else default

        operationMode = None

        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                operationMode = safe_get(entry.get("operationMode") or {}, "value")

        return operationMode

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""

        def safe_get(data, key, default="unknown"):
            """Return unknown if null."""
            value = data.get(key)
            return value if value is not None else default

        operationMode = None

        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                operationMode = safe_get(entry.get("operationMode") or {}, "value")

        self._attr_current_option = operationMode
        self.async_write_ha_state()


def _suwi_source(entry: dict) -> str | None:
    """Pick the heating-circuit resource the summer/winter select reads and writes.

    ``suWiSwitchMode`` is the setting; ``currentSuWiMode`` only reports the mode
    the controller is in and the cloud refuses writes to it (#170). A writable
    setting wins. Otherwise the select is still created from ``currentSuWiMode``
    so the mode stays visible, and a write is rejected with a clear error
    instead of being silently dropped: v1.4.5 dropped the entity on any gateway
    that flags it read-only, which took the select away from every K30 (#186).
    """
    setting = entry.get("suWiSwitchMode")
    if (
        isinstance(setting, dict)
        and setting.get("allowedValues")
        and setting.get("writeable", 1)
    ):
        return "suWiSwitchMode"
    status = entry.get("currentSuWiMode")
    if isinstance(status, dict) and status.get("allowedValues"):
        return "currentSuWiMode"
    return None


class BoschComSelectHcSuwiMode(CoordinatorEntity, SelectEntity):
    """Representation of hc summer winter mode select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
        allowedValues: list[str],
        source: str = "currentSuWiMode",
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "hc_suwi_mode"
        self._attr_translation_placeholders = {"circuit": field}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}-suwi"
        self._attr_suggested_object_id = field + "_suwi"
        self._coordinator = coordinator
        self._attr_should_poll = False
        self._attr_options = allowedValues
        self.field = field
        self._source = source

    def _node(self) -> dict:
        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                return entry.get(self._source) or {}
        return {}

    @property
    def _writable(self) -> bool:
        """Whether the gateway accepts writes to the resource this select uses."""
        return bool(self._node().get("writeable", 1))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the resource and whether it can be written."""
        return {"source": self._source, "writable": self._writable}

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        if not self._writable:
            raise HomeAssistantError(
                f"{self.field} summer/winter mode is read-only on this gateway: "
                f"the cloud does not accept writes to {self._source}"
            )
        bhc = self._coordinator.bhc
        put = (
            bhc.async_put_hc_suwi_switch_mode
            if self._source == "suWiSwitchMode"
            else bhc.async_put_hc_suwi_mode
        )
        await put(self._coordinator.data.device["deviceId"], self.field, option)

        await self._coordinator.async_request_refresh()

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""
        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                value = (entry.get(self._source) or {}).get("value")
                return value if value is not None else "unknown"
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_current_option = self.current_option
        self.async_write_ha_state()


class BoschComSelectHcHeatcoolMode(CoordinatorEntity, SelectEntity):
    """Representation of hc heat cool mode select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
        allowedValues: list[str],
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "hc_heatcool_mode"
        self._attr_translation_placeholders = {"circuit": field}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}-heatcool"
        self._attr_suggested_object_id = field + "_heatcool"
        self._coordinator = coordinator
        self._attr_should_poll = False
        self._attr_options = allowedValues
        self.field = field

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await self._coordinator.bhc.async_put_hc_heatcool_mode(
            self._coordinator.data.device["deviceId"], self.field, option
        )

        await self._coordinator.async_request_refresh()

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""

        def safe_get(data, key, default="unknown"):
            """Return unknown if null."""
            value = data.get(key)
            return value if value is not None else default

        heatCoolMode = None

        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                heatCoolMode = safe_get(entry.get("heatCoolMode") or {}, "value")

        return heatCoolMode

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""

        def safe_get(data, key, default="unknown"):
            """Return unknown if null."""
            value = data.get(key)
            return value if value is not None else default

        heatCoolMode = None

        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                heatCoolMode = safe_get(entry.get("heatCoolMode") or {}, "value")

        self._attr_current_option = heatCoolMode
        self.async_write_ha_state()


class BoschComSelectHcCoolingOperationMode(CoordinatorEntity, SelectEntity):
    """Representation of hc cooling operation mode select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
        allowedValues: list[str],
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "hc_cooling_operation_mode"
        self._attr_translation_placeholders = {"circuit": field}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}-cooling"
        self._attr_suggested_object_id = field + "_cooling"
        self._coordinator = coordinator
        self._attr_should_poll = False
        self._attr_options = allowedValues
        self.field = field

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await self._coordinator.bhc.async_put_hc_cooling_operation_mode(
            self._coordinator.data.device["deviceId"], self.field, option
        )

        await self._coordinator.async_request_refresh()

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""

        def safe_get(data, key, default="unknown"):
            """Return unknown if null."""
            value = data.get(key)
            return value if value is not None else default

        coolingOperationMode = None

        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                coolingOperationMode = safe_get(
                    entry.get("coolingOperationMode") or {}, "value"
                )

        return coolingOperationMode

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""

        def safe_get(data, key, default="unknown"):
            """Return unknown if null."""
            value = data.get(key)
            return value if value is not None else default

        coolingOperationMode = None

        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                coolingOperationMode = safe_get(
                    entry.get("coolingOperationMode") or {}, "value"
                )

        self._attr_current_option = coolingOperationMode
        self.async_write_ha_state()


class BoschComSelectHolidayMode(CoordinatorEntity, SelectEntity):
    """Representation of holiday mode select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
        allowedValues: list[str],
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "holiday_mode"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field
        self._coordinator = coordinator
        self._attr_should_poll = False
        self._attr_options = allowedValues

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await self._coordinator.bhc.async_put_holiday_mode(
            self._coordinator.data.device["deviceId"], option
        )

        await self._coordinator.async_request_refresh()

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""

        # A bulk response that misses the endpoint leaves holiday_mode None;
        # an unguarded .get() here froze the entity permanently (#176). The
        # isinstance check also covers the library's list|None annotation.
        holiday_mode = self.coordinator.data.holiday_mode
        if not isinstance(holiday_mode, dict):
            return None
        values = holiday_mode.get("values") or []
        return values[0] if values else None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_current_option = self.current_option
        self.async_write_ha_state()


class BoschComSelectAwayMode(CoordinatorEntity, SelectEntity):
    """Representation of away mode select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
        allowedValues: list[str],
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "away_mode"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field
        self._coordinator = coordinator
        self._attr_should_poll = False
        self._attr_options = allowedValues

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await self._coordinator.bhc.async_put_away_mode(
            self._coordinator.data.device["deviceId"], option
        )

        await self._coordinator.async_request_refresh()

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""
        away_mode = self.coordinator.data.away_mode
        if away_mode is None:
            return None
        return away_mode.get("value")

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()


class BoschComSelectHcNightSwitchMode(CoordinatorEntity, SelectEntity):
    """Representation of hc night switch mode select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
        allowedValues: list[str],
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "hc_night_switch_mode"
        self._attr_translation_placeholders = {"circuit": field}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}-nightswitch"
        self._attr_suggested_object_id = field + "_nightswitch"
        self._coordinator = coordinator
        self._attr_should_poll = False
        self._attr_options = allowedValues
        self.field = field

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await self._coordinator.bhc.async_set_hc_night_switch_mode(
            self._coordinator.data.device["deviceId"], self.field, option
        )

        await self._coordinator.async_request_refresh()

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""
        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                return (entry.get("nightSwitchMode") or {}).get("value")
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                self._attr_current_option = (entry.get("nightSwitchMode") or {}).get(
                    "value"
                )
        self.async_write_ha_state()


class BoschComSelectHcControl(CoordinatorEntity, SelectEntity):
    """Representation of hc control select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
        allowedValues: list[str],
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "hc_control"
        self._attr_translation_placeholders = {"circuit": field}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}-control"
        self._attr_suggested_object_id = field + "_control"
        self._coordinator = coordinator
        self._attr_should_poll = False
        self._attr_options = allowedValues
        self.field = field

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await self._coordinator.bhc.async_set_hc_control(
            self._coordinator.data.device["deviceId"], self.field, option
        )

        await self._coordinator.async_request_refresh()

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""
        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                return (entry.get("control") or {}).get("value")
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                self._attr_current_option = (entry.get("control") or {}).get("value")
        self.async_write_ha_state()


class BoschComSelectVentilationSummerEnable(CoordinatorEntity, SelectEntity):
    """Representation of ventilation summer-bypass manual enable select."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
        allowedValues: list[str],
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "ventilation_summer_enable"
        self._attr_translation_placeholders = {"zone": field}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}-summerbypass-enable"
        self._attr_suggested_object_id = field + "_summerbypass_enable"
        self._coordinator = coordinator
        self._attr_should_poll = False
        self._attr_options = allowedValues
        self.field = field

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await self._coordinator.bhc.async_set_ventilation_summer_enable(
            self._coordinator.data.device["deviceId"], self.field, option
        )

        await self._coordinator.async_request_refresh()

    @property
    def current_option(self) -> str | None:
        """Get the current status of the select entity from device_status."""
        for entry in self.coordinator.data.ventilation or []:
            if entry.get("id") == "/ventilation/" + self.field:
                return (entry.get("summerBypassEnable") or {}).get("value")
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        for entry in self.coordinator.data.ventilation or []:
            if entry.get("id") == "/ventilation/" + self.field:
                self._attr_current_option = (entry.get("summerBypassEnable") or {}).get(
                    "value"
                )
        self.async_write_ha_state()


# ---- RRC2 selects -----------------------------------------------------------
#
# RRC2 endpoints never return `allowedValues`, so option lists are hard-coded.
# Values that the device rejects on PUT surface as a failed write rather than
# be filtered out client-side.
#
# DHW `operationMode` on a CT200/RRC2 takes the raw device strings `Off`,
# `high` (app "On": keep the exchanger at the high level) and `ownprogram`
# (app "Auto": follow the DHW time program); `eco` is reported by CT200
# systems with a tank. The earlier `Auto`/`High` guesses taken from the
# issue #78 dumps are rejected by the cloud with HTTP 400, and a device in
# `high` or `ownprogram` rendered as `unknown` because its value was not in
# the option list. Vocabulary confirmed on a live CT200 (Off / high /
# ownprogram round-trips in both directions) and matched by two independent
# sources: https://github.com/CaseyRo/ha_bosch (`_API_TO_OP`) and the
# EasyControl definition `db/easycontrol/050200.json` of
# bosch-thermostat-client.


class BoschComRrc2CircuitSelect(CoordinatorEntity, SelectEntity):
    """Writable enum field on an RRC2 HC or DHW circuit."""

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
        options: list[str],
        name_suffix: str,
        unique_suffix: str,
    ) -> None:
        """Initialize one circuit-scoped select."""
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"
        self._attr_name = name_suffix
        self._attr_options = options
        self._scope = scope
        self._circuit_id = circuit_id
        self._field = field
        self._setter = setter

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
    def current_option(self) -> str | None:
        """Return the current value."""
        ref = self._find_circuit()
        if not ref:
            return None
        node = ref.get(self._field)
        if not isinstance(node, dict):
            return None
        value = node.get("value")
        return None if value is None else str(value)

    async def async_select_option(self, option: str) -> None:
        """Push a new value to the device."""
        setter = getattr(self.coordinator.bhc, self._setter)
        await setter(self.coordinator.data.device["deviceId"], self._circuit_id, option)
        await self.coordinator.async_request_refresh()


def _build_rrc2_selects(
    coordinator: BoschComModuleCoordinatorRrc2,
) -> list[SelectEntity]:
    """Build the standard RRC2 select set for one device."""
    entities: list[SelectEntity] = []

    for ref in coordinator.data.heating_circuits or []:
        hc_id = ref["id"].split("/")[-1]
        if isinstance(ref.get("control"), dict):
            entities.append(
                BoschComRrc2CircuitSelect(
                    coordinator,
                    scope="hc",
                    circuit_id=hc_id,
                    field="control",
                    setter="async_set_hc_control",
                    options=["weather", "room"],
                    name_suffix=f"{hc_id}_control",
                    unique_suffix=f"{hc_id}-control",
                )
            )

    for ref in coordinator.data.dhw_circuits or []:
        dhw_id = ref["id"].split("/")[-1]
        if isinstance(ref.get("operationMode"), dict):
            entities.append(
                BoschComRrc2CircuitSelect(
                    coordinator,
                    scope="dhw",
                    circuit_id=dhw_id,
                    field="operationMode",
                    setter="async_put_dhw_operation_mode",
                    options=["Off", "high", "ownprogram", "eco"],
                    name_suffix=f"{dhw_id}_operation_mode",
                    unique_suffix=f"{dhw_id}-operation-mode",
                )
            )
        if isinstance(ref.get("thermalDisinfectWeekDay"), dict):
            entities.append(
                BoschComRrc2CircuitSelect(
                    coordinator,
                    scope="dhw",
                    circuit_id=dhw_id,
                    field="thermalDisinfectWeekDay",
                    setter="async_set_dhw_thermal_disinfect_weekday",
                    options=["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"],
                    name_suffix=f"{dhw_id}_thermal_disinfect_weekday",
                    unique_suffix=f"{dhw_id}-thermal-disinfect-weekday",
                )
            )

    return entities


class BoschComCommoduleChargingStrategySelect(CoordinatorEntity, SelectEntity):
    """Representation of a commodule charge point charging strategy select."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorCommodule,
        cp_id: str,
        allowed_values: list[str],
    ) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "wb_charging_strategy"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{cp_id}-charging-strategy"
        self._attr_suggested_object_id = cp_id + "_charging_strategy"
        self._coordinator = coordinator
        self._cp_id = cp_id
        self._attr_options = allowed_values

    def _get_cp_data(self) -> dict | None:
        """Get charge point data."""
        for cp in self._coordinator.data.charge_points or []:
            if cp["id"].split("/")[-1] == self._cp_id:
                return cp
        return None

    def _read_value(self) -> str | None:
        """Return the current charging strategy value, or None."""
        cp = self._get_cp_data()
        if cp is None:
            return None
        strategy = cp.get("chargingStrategy")
        if not isinstance(strategy, dict):
            return None
        return strategy.get("value")

    async def async_select_option(self, option: str) -> None:
        """Set the charging strategy."""
        await self._coordinator.bhc.async_put_cp_conf_charging_strategy(
            self._coordinator.data.device["deviceId"], self._cp_id, option
        )
        await self._coordinator.async_request_refresh()

    @property
    def current_option(self) -> str | None:
        """Return the current charging strategy."""
        return self._read_value()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_current_option = self._read_value()
        self.async_write_ha_state()


# ===================================================================
# Extra K40 selects (endpoints not yet in homecom_alt library)
# ===================================================================


class BoschComK40ExtraSelect(CoordinatorEntity, SelectEntity):
    """Select entity backed by coordinator.extra_data with allowedValues."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        key: str,
        translation_key: str,
        unique_suffix: str,
        allowed_values: list[str],
        putter: str,
    ) -> None:
        """Initialize extra select entity."""
        super().__init__(coordinator)
        self._key = key
        self._putter = putter
        self._attr_translation_key = translation_key
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"
        self._attr_suggested_object_id = unique_suffix
        self._attr_options = allowed_values

    @property
    def current_option(self) -> str | None:
        """Return current value from extra_data."""
        data = self.coordinator.extra_data.get(self._key)
        if data and isinstance(data, dict):
            return data.get("value")
        return None

    async def async_select_option(self, option: str) -> None:
        """Set the option."""
        await getattr(self.coordinator.bhc, self._putter)(
            self.coordinator.unique_id, option
        )
        await self.coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data."""
        data = self.coordinator.extra_data.get(self._key)
        if data and isinstance(data, dict):
            self._attr_current_option = data.get("value")
        self.async_write_ha_state()


def _build_k40_hc_control_type_selects(
    coordinator: BoschComModuleCoordinatorK40,
) -> list:
    """The controlType select of each circuit the device reports as writable."""
    entities = []
    for key, data in coordinator.extra_data.items():
        hc_id, _, setting = key.partition("_")
        if not hc_id.startswith("hc") or setting != "control_type":
            continue
        if not (
            isinstance(data, dict)
            and data.get("writeable")
            and data.get("allowedValues")
        ):
            continue
        entities.append(
            BoschComK40HcControlTypeSelect(
                coordinator,
                hc_id=hc_id,
                allowed_values=list(data["allowedValues"]),
            )
        )
    return entities


class BoschComK40HcControlTypeSelect(CoordinatorEntity, SelectEntity):
    """Select for K40 heating-circuit controlType (wdcsimplified / wdcoptimized)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        *,
        hc_id: str,
        allowed_values: list[str],
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._hc_id = hc_id
        self._key = f"{hc_id}_control_type"
        self._attr_translation_key = "hc_tune_control_type"
        self._attr_translation_placeholders = {"number": hc_id.removeprefix("hc")}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{self._key}"
        self._attr_options = allowed_values

    @property
    def current_option(self) -> str | None:
        """Return current control type."""
        data = self.coordinator.extra_data.get(self._key)
        if isinstance(data, dict):
            return data.get("value")
        return None

    async def async_select_option(self, option: str) -> None:
        """Write control type."""
        await self.coordinator.async_set_hc_tune(self._key, option)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data."""
        self.async_write_ha_state()


class BoschComSelectHcSwitchProgram(CoordinatorEntity, SelectEntity):
    """Which switch program (A or B) an icom heating circuit follows.

    Read from ``activeSwitchProgram``, written with the same path; the
    program's mode (``switchProgramMode``) rides along as an attribute.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator: BoschComModuleCoordinatorIcom, field: str) -> None:
        """Initialize for one heating circuit."""
        super().__init__(coordinator)
        self._attr_translation_key = "hc_switch_program"
        self._attr_translation_placeholders = {"circuit": field}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}-switch_program"
        self.field = field

    def _circuit(self) -> dict:
        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == f"/heatingCircuits/{self.field}":
                return entry
        return {}

    @property
    def options(self) -> list[str]:
        """Return the programs the device lists, A and B by default."""
        node = self._circuit().get("activeSwitchProgram") or {}
        allowed = node.get("allowedValues")
        return list(allowed) if isinstance(allowed, list) and allowed else ["A", "B"]

    @property
    def current_option(self) -> str | None:
        """Return the active program."""
        return (self._circuit().get("activeSwitchProgram") or {}).get("value")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the schedule mode the device reports alongside."""
        mode = (self._circuit().get("switchProgramMode") or {}).get("value")
        return {"switch_program_mode": mode} if mode is not None else {}

    async def async_select_option(self, option: str) -> None:
        """Write the program choice."""
        await self.coordinator.bhc.async_set_hc_active_switch_program(
            self.coordinator.unique_id, self.field, option
        )
        await self.coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()
