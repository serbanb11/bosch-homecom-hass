"""Bosch HomeCom Custom Component."""

from __future__ import annotations

from typing import Any, Literal

from homeassistant import config_entries
from homeassistant.components.climate import (
    FAN_AUTO,
    FAN_DIFFUSE,
    FAN_HIGH,
    FAN_LOW,
    FAN_MEDIUM,
    PRESET_AWAY,
    PRESET_BOOST,
    PRESET_ECO,
    PRESET_NONE,
    SWING_OFF,
    SWING_ON,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .bacon import bacon_meta_state
from .coordinator import (
    BoschComModuleCoordinatorBaconRac,
    BoschComModuleCoordinatorIcom,
    BoschComModuleCoordinatorK40,
    BoschComModuleCoordinatorRac,
    BoschComModuleCoordinatorRrc2,
)
from .local_sensor import _state_values
from .temperature_compat import ClimateTemperatureCompat

PARALLEL_UPDATES = 1


def _parse_temp_unit(unit_str: str | None) -> str:
    """Map API unitOfMeasure string to HA temperature unit."""
    if unit_str == "F":
        return UnitOfTemperature.FAHRENHEIT
    return UnitOfTemperature.CELSIUS


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the BoschCom devices."""
    coordinators = config_entry.runtime_data
    entities: list[ClimateEntity] = []

    for coordinator in coordinators:
        device_type = coordinator.data.device.get("deviceType")

        if device_type == "rac":
            entities.append(BoschComRacClimate(coordinator=coordinator, field="clima"))
        elif device_type == "bacon_rac":
            entities.append(BoschComBaconRacClimate(coordinator=coordinator))
        elif device_type in ("k40", "k30", "icom"):
            for ref in coordinator.data.heating_circuits or []:
                hc_id = ref["id"].split("/")[-1]
                entities.append(
                    BoschComK40Climate(coordinator=coordinator, field=hc_id)
                )
        if device_type in ("k40", "k30"):
            for ref in coordinator.data.zones or []:
                zone_id = ref["id"].split("/")[-1]
                entities.append(
                    BoschComZoneClimate(coordinator=coordinator, field=zone_id)
                )
        if device_type == "rrc2":
            for ref in coordinator.data.zones or []:
                zone_id = ref["id"].split("/")[-1]
                entities.append(
                    BoschComRrc2ZoneClimate(coordinator=coordinator, field=zone_id)
                )
    if entities:
        async_add_entities(entities)


class BoschComRacClimate(CoordinatorEntity, ClimateTemperatureCompat, ClimateEntity):
    """Representation of a BoschCom climate entity."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_fan_modes = [FAN_AUTO, FAN_DIFFUSE, FAN_LOW, FAN_MEDIUM, FAN_HIGH]
    _attr_hvac_modes = [
        HVACMode.OFF,
        HVACMode.AUTO,
        HVACMode.HEAT,
        HVACMode.COOL,
        HVACMode.DRY,
        HVACMode.FAN_ONLY,
    ]
    _attr_preset_modes = [PRESET_NONE, PRESET_BOOST, PRESET_ECO]
    _attr_swing_horizontal_modes = [SWING_OFF, SWING_ON]
    _attr_swing_modes = [SWING_OFF, SWING_ON]
    # Defaults so the entity always renders even when the unit does not report a
    # given field. Without these, advertising a feature whose value was never
    # assigned raises AttributeError on the first state write (see #167).
    _attr_fan_mode: str | None = None
    _attr_swing_mode: str | None = None
    _attr_swing_horizontal_mode: str | None = None
    # Only set from an operationMode/acControl entry; a payload without either
    # crashed the entity on its first state write (#180).
    _attr_hvac_mode: HVACMode | None = None
    # Slider bounds, replaced by the setpoint's minValue/maxValue when the unit
    # reports them. These used to land in target_temperature_low/high, which
    # are the heat/cool range endpoints, so the slider kept HA's 7-35 defaults
    # and a 11 °C request reached the cloud only to be refused with 400 (#196).
    _attr_min_temp = 16.0
    _attr_max_temp = 30.0

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Advertise only the airflow axes the unit actually reports.

        Fan speed and the two swing louvers are optional per model; advertising a
        control the unit never reports would both offer a dead control and, for
        swing, crash the entity when its value is read (see #167).
        """
        present = self._present_function_ids()
        features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.PRESET_MODE
            | ClimateEntityFeature.TURN_OFF
            | ClimateEntityFeature.TURN_ON
        )
        if "fanSpeed" in present:
            features |= ClimateEntityFeature.FAN_MODE
        if "airFlowVertical" in present:
            features |= ClimateEntityFeature.SWING_MODE
        if "airFlowHorizontal" in present:
            features |= ClimateEntityFeature.SWING_HORIZONTAL_MODE
        return features

    def _present_function_ids(self) -> set[str]:
        """Normalized ids present in the RAC standard-functions payload."""
        data = self.coordinator.data
        return {
            ref["id"].split("/", 2)[-1]
            for ref in (getattr(data, "stardard_functions", None) or [])
            if isinstance(ref, dict) and "id" in ref
        }

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorRac,
        field: str,
    ) -> None:
        """Initialize climate entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "ac"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}"
        self._attr_suggested_object_id = field
        self._attr_should_poll = False

        # Call this in __init__ so data is populated right away, since it's
        # already available in the coordinator data.
        if not coordinator.data:
            return
        self.set_attr()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.set_attr()
        self.async_write_ha_state()

    async def async_turn_on(self) -> None:
        """Turn on."""
        await self.coordinator.bhc.async_turn_on(self._attr_unique_id)

        await self.coordinator.async_request_refresh()

    async def async_turn_off(self) -> None:
        """Turn off."""
        await self.coordinator.bhc.async_turn_off(self._attr_unique_id)

        await self.coordinator.async_request_refresh()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is None:
            return

        await self.coordinator.bhc.async_set_temperature(
            self._attr_unique_id, temperature
        )

        await self.coordinator.async_request_refresh()

    async def async_set_hvac_mode(self, hvac_mode) -> None:
        """Set new hvac mode."""

        match hvac_mode:
            case HVACMode.AUTO:
                payload = "auto"
            case HVACMode.HEAT:
                payload = "heat"
            case HVACMode.COOL:
                payload = "cool"
            case HVACMode.DRY:
                payload = "dry"
            case HVACMode.FAN_ONLY:
                payload = "fanOnly"
            case HVACMode.OFF:
                await self.coordinator.bhc.async_turn_off(self._attr_unique_id)
                await self.coordinator.async_request_refresh()
                return

        await self.coordinator.bhc.async_turn_on(self._attr_unique_id)
        await self.coordinator.bhc.async_set_hvac_mode(self._attr_unique_id, payload)

        await self.coordinator.async_request_refresh()

    async def async_set_preset_mode(self, preset_mode) -> None:
        """Set preset mode."""
        if preset_mode == PRESET_ECO:
            await self.coordinator.bhc.async_set_eco(self._attr_unique_id, True)
        elif preset_mode == PRESET_BOOST:
            await self.coordinator.bhc.async_set_boost(self._attr_unique_id, True)
        else:
            await self.coordinator.bhc.async_set_eco(self._attr_unique_id, False)
            await self.coordinator.bhc.async_set_boost(self._attr_unique_id, False)

        await self.coordinator.async_request_refresh()

    async def async_set_fan_mode(self, fan_mode) -> None:
        """Set new target fan mode."""
        if fan_mode == FAN_AUTO:
            payload = "auto"
        elif fan_mode == FAN_DIFFUSE:
            payload = "quiet"
        elif fan_mode == FAN_LOW:
            payload = "low"
        elif fan_mode == FAN_MEDIUM:
            payload = "mid"
        elif fan_mode == FAN_HIGH:
            payload = "high"
        else:
            return
        await self.coordinator.bhc.async_set_fan_mode(self._attr_unique_id, payload)

        await self.coordinator.async_request_refresh()

    async def async_set_swing_mode(self, swing_mode) -> None:
        """Set new vertical swing mode."""
        if swing_mode == SWING_ON:
            payload = "swing"
        elif swing_mode == SWING_OFF:
            payload = "angle3"
        else:
            return
        await self.coordinator.bhc.async_set_vertical_swing_mode(
            self._attr_unique_id, payload
        )

        await self.coordinator.async_request_refresh()

    async def async_set_swing_horizontal_mode(self, swing_horizontal_mode) -> None:
        """Set new horizontal swing mode."""
        if swing_horizontal_mode == SWING_ON:
            payload = {"value": "swing"}
        elif swing_horizontal_mode == SWING_OFF:
            payload = {"value": "center"}
        else:
            return
        await self.coordinator.bhc.async_set_horizontal_swing_mode(
            self._attr_unique_id, payload
        )

        await self.coordinator.async_request_refresh()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Tell whether a manual change is overriding the schedule.

        ``switchPrograms/temporarySetting/enabled`` arrives in the program list;
        the app shows it as "until the next switch point". Absent on units that
        do not report it.
        """
        for ref in self.coordinator.data.switch_programs or []:
            if isinstance(ref, dict) and str(ref.get("id", "")).endswith(
                "temporarySetting/enabled"
            ):
                value = ref.get("value")
                return {"schedule_override_active": value in ("on", "true", True)}
        return {}

    def _set_standard_functions(self, standard_functions: list[dict]) -> None:
        """Populate standard functions."""
        saw_setpoint = False

        for ref in standard_functions:
            normalized_id = ref["id"].split("/", 2)[-1]

            match normalized_id:
                case "operationMode":
                    match ref["value"]:
                        case "auto":
                            self._attr_hvac_mode = HVACMode.AUTO
                        case "heat":
                            self._attr_hvac_mode = HVACMode.HEAT
                        case "cool":
                            self._attr_hvac_mode = HVACMode.COOL
                        case "dry":
                            self._attr_hvac_mode = HVACMode.DRY
                        case "fanOnly":
                            self._attr_hvac_mode = HVACMode.FAN_ONLY
                case "acControl":
                    if ref["value"] == "off":
                        self._attr_hvac_mode = HVACMode.OFF
                case "fanSpeed":
                    match ref["value"]:
                        case "auto":
                            self._attr_fan_mode = FAN_AUTO
                        case "quiet":
                            self._attr_fan_mode = FAN_DIFFUSE
                        case "low":
                            self._attr_fan_mode = FAN_LOW
                        case "mid":
                            self._attr_fan_mode = FAN_MEDIUM
                        case "high":
                            self._attr_fan_mode = FAN_HIGH

                case "airFlowHorizontal":
                    if ref["value"] == "swing":
                        self._attr_swing_horizontal_mode = SWING_ON
                    else:
                        self._attr_swing_horizontal_mode = SWING_OFF
                case "airFlowVertical":
                    if ref["value"] == "swing":
                        self._attr_swing_mode = SWING_ON
                    else:
                        self._attr_swing_mode = SWING_OFF
                case "temperatureSetpoint":
                    saw_setpoint = True
                    self._attr_native_target_temperature = ref["value"]
                    # Absent while setback mode holds the unit at 10 °C; the
                    # last known bounds then stay in place.
                    if ref.get("minValue") is not None:
                        self._attr_min_temp = ref["minValue"]
                    if ref.get("maxValue") is not None:
                        self._attr_max_temp = ref["maxValue"]
                    self._attr_native_temperature_unit = _parse_temp_unit(
                        ref.get("unitOfMeasure")
                    )
                case "roomTemperature":
                    self._attr_native_current_temperature = ref["value"]
                case _:
                    pass

        if not saw_setpoint and self._attr_native_target_temperature is None:
            self._attr_native_target_temperature = 22

    def set_attr(self) -> None:
        """Populate attributes with data from the coordinator."""
        self._set_standard_functions(self.coordinator.data.stardard_functions)

        self._attr_preset_mode = PRESET_NONE
        for ref in self.coordinator.data.advanced_functions:
            normalized_id = ref["id"].split("/", 2)[-1]

            match normalized_id:
                case "fullPowerMode":
                    if ref["value"] == "on":
                        self._attr_preset_mode = PRESET_BOOST
                case "ecoMode":
                    if ref["value"] == "on":
                        self._attr_preset_mode = PRESET_ECO
                case _:
                    pass


class BoschComK40Climate(CoordinatorEntity, ClimateTemperatureCompat, ClimateEntity):
    """Representation of a BoschComK40 climate entity."""

    _attr_has_entity_name = True
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [
        HVACMode.OFF,
        HVACMode.AUTO,
    ]
    _attr_preset_modes = [PRESET_NONE, PRESET_AWAY]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
    )

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
    ) -> None:
        """Initialize climate entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "hc"
        self._attr_translation_placeholders = {"circuit": field}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_should_poll = False
        self._attr_hvac_mode = HVACMode.OFF
        self.field = field
        self._attr_suggested_object_id = field
        # Last non-off summer/winter switch value seen, so leaving OFF can
        # restore it (e.g. "forced") instead of always landing on "automatic".
        self._last_suwi_mode: str | None = None

        # Call this in __init__ so data is populated right away, since it's
        # already available in the coordinator data.
        self.set_attr()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.set_attr()
        self.async_write_ha_state()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is None:
            return

        if self._is_cooling():
            # Cooling mode takes priority for all device types — in cooling the
            # manualRoomSetpoint and temporaryRoomSetpoint endpoints return 404;
            # the writable setpoint is coolingRoomTempSetpoint instead.
            await self.coordinator.bhc.async_set_hc_cooling_room_temp_setpoint(
                self.coordinator.unique_id, self.field, temperature
            )
        elif (
            isinstance(
                self.coordinator,
                (BoschComModuleCoordinatorIcom, BoschComModuleCoordinatorK40),
            )
            and not self._is_manual()
        ):
            # icom/K40 in auto: a temporaryRoomSetpoint override preserves the
            # schedule until the next switch point, as in the Bosch app. On a
            # K40 manualRoomSetpoint is ignored or 404s in auto (#250, #252).
            # In manual there is no schedule to override and the endpoint
            # returns 404 (#170, #205), so a manual circuit falls through.
            await self.coordinator.bhc.async_set_hc_temporary_room_setpoint(
                self.coordinator.unique_id, self.field, temperature
            )
        else:
            await self.coordinator.bhc.async_set_hc_manual_room_setpoint(
                self.coordinator.unique_id, self.field, temperature
            )

        # Optimistically reflect the new setpoint immediately — the Bosch cloud
        # API may lag before the updated value appears in GET responses.
        self._attr_native_target_temperature = temperature
        self.async_write_ha_state()

        await self.coordinator.async_request_refresh()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new hvac mode.

        ``operationMode`` only accepts manual/auto, so writing "off" there is
        rejected by the cloud (HTTP 400) and the card did nothing. OFF therefore
        drives the summer/winter switch — the same resource the Bosch app and
        this integration's SuWi select use. AUTO keeps its original meaning
        ("follow the schedule") and only touches the switch to undo an OFF.
        """
        match hvac_mode:
            case HVACMode.AUTO:
                if self._suwi_value("suWiSwitchMode") == "off":
                    await self._write_suwi_switch(self._suwi_restore_value())
                await self.coordinator.bhc.async_put_hc_operation_mode(
                    self.coordinator.unique_id, self.field, "auto"
                )
            case HVACMode.OFF:
                await self._write_suwi_switch("off")
            case _:
                return

        await self.coordinator.async_request_refresh()

    async def async_set_preset_mode(self, preset_mode) -> None:
        """Set preset mode."""
        is_rrc2 = self.coordinator.device.get("deviceType") == "rrc2"
        if preset_mode == PRESET_NONE:
            value = "false" if is_rrc2 else "off"
            await self.coordinator.bhc.async_put_away_mode(
                self.coordinator.unique_id, value
            )
        elif preset_mode == PRESET_AWAY:
            value = "true" if is_rrc2 else "on"
            await self.coordinator.bhc.async_put_away_mode(
                self.coordinator.unique_id, value
            )

        await self.coordinator.async_request_refresh()

    def _set_heating_circuits(self, heating_circuits: dict) -> None:
        """Populate heating circuits."""

        # The switch *setting* is the only resource that expresses OFF;
        # operationMode rejects "off" with HTTP 400 and currentSuWiMode just
        # reports the live mode (off while a summer circuit simply idles), so
        # the setting decides the card's OFF state after the loop.
        switch_setting = (heating_circuits.get("suWiSwitchMode") or {}).get("value")
        for key in heating_circuits:
            val = heating_circuits[key]
            if not isinstance(val, dict):
                continue
            if val.get("value") is None:
                continue
            match key:
                case "operationMode":
                    match heating_circuits[key]["value"]:
                        case "auto":
                            self._attr_hvac_mode = HVACMode.AUTO
                        case "off":
                            self._attr_hvac_mode = HVACMode.OFF
                        case "manual":
                            # Not sure what to do here
                            self._attr_hvac_mode = HVACMode.AUTO
                case "suWiSwitchMode":
                    # Remember the last non-off setting so leaving OFF can
                    # restore it rather than always writing "automatic".
                    if switch_setting != "off":
                        self._last_suwi_mode = switch_setting
                case "currentSuWiMode":
                    match heating_circuits[key]["value"]:
                        case "off":
                            self._attr_hvac_action = HVACAction.IDLE
                        case "forced":
                            self._attr_hvac_action = HVACAction.HEATING
                        case "cooling":
                            self._attr_hvac_action = HVACAction.COOLING
                case "currentRoomSetpoint":
                    setpoint = heating_circuits[key]
                    value = setpoint["value"]
                    # A setback level switched off makes the circuit report
                    # its OFF marker (0.0) here during that period (#252):
                    # no target, rather than 0 °C.
                    self._attr_native_target_temperature = (
                        None if value in _state_values(setpoint.get("state")) else value
                    )
                    self._attr_native_temperature_unit = _parse_temp_unit(
                        setpoint.get("unitOfMeasure")
                    )
                # homecom_alt names the /roomtemperature reading roomTemp on a
                # K40 circuit but keeps the raw name on an icom circuit (#194).
                case "roomTemp" | "roomtemperature":
                    room_temp = heating_circuits[key]["value"]
                    if isinstance(room_temp, (int, float)) and -40 <= room_temp <= 60:
                        self._attr_native_current_temperature = room_temp
                    else:
                        self._attr_native_current_temperature = None
                case "actualHumidity":
                    self._attr_current_humidity = heating_circuits[key]["value"]

        if switch_setting == "off":
            self._attr_hvac_mode = HVACMode.OFF

    def _circuit(self) -> dict:
        """Return this circuit's entry in the coordinator data, or an empty dict."""
        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == f"/heatingCircuits/{self.field}":
                return entry
        return {}

    def _is_manual(self) -> bool:
        """Return True when this circuit's operationMode is manual."""
        return (self._circuit().get("operationMode") or {}).get("value") == "manual"

    def _is_cooling(self) -> bool:
        """Return True when this circuit is cooling.

        In cooling the manualRoomSetpoint endpoint returns 404, so the write
        path must target coolingRoomTempSetpoint instead. Matching either the
        live season (currentSuWiMode) or the configured mode (heatCoolMode)
        also covers cooling season while the compressor is idle.
        """
        entry = self._circuit()
        suwi = (entry.get("currentSuWiMode") or {}).get("value")
        heatcool = (entry.get("heatCoolMode") or {}).get("value")
        return suwi == "cooling" or heatcool == "cooling"

    def _suwi_value(self, key: str) -> str | None:
        """Return a circuit suWi node value (setting or live mode), if any."""
        node = self._circuit().get(key)
        return node.get("value") if isinstance(node, dict) else None

    async def _write_suwi_switch(self, value: str) -> None:
        """Write the summer/winter switch *setting*, if the gateway has one.

        ``currentSuWiMode`` is read-only (#170) and some gateways (e.g. the
        K30, #186) expose no writable ``suWiSwitchMode`` at all. Raise the same
        clear error the SuWi select raises rather than silently sending a write
        the cloud rejects, and never fall back to breaking AUTO.
        """
        node = self._circuit().get("suWiSwitchMode")
        if (
            not isinstance(node, dict)
            or not node.get("allowedValues")
            or not node.get("writeable", 1)
        ):
            raise HomeAssistantError(
                f"{self.field} summer/winter switch is not writable on this "
                "gateway: cannot switch the heating circuit off/on from here"
            )
        await self.coordinator.bhc.async_put_hc_suwi_switch_mode(
            self.coordinator.unique_id, self.field, value
        )

    def _suwi_restore_value(self) -> str:
        """Return the switch value to restore when leaving OFF."""
        return self._last_suwi_mode or "automatic"

    def set_attr(self) -> None:
        """Populate attributes with data from the coordinator."""
        data = self.coordinator.data
        if not data:
            return

        for entry in data.heating_circuits or []:
            if entry.get("id") == f"/heatingCircuits/{self.field}":
                self._set_heating_circuits(entry)
                break

        # away_mode is only on K40/K30 dataclass, not Icom — guard with getattr.
        away = (getattr(data, "away_mode", None) or {}).get("value")
        self._attr_preset_mode = PRESET_AWAY if away in ("on", "true") else PRESET_NONE

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the temporary setpoint an icom holds until the next switch point.

        The icom bulk reads ``temporaryRoomSetpoint``; the app shows it as
        "temporary setpoint until <switch point>" and writes ``-1`` to clear
        it, so a value above 0 means the override is active. K40 circuits do
        not carry the node and get no attributes.
        """
        data = self.coordinator.data
        for entry in (getattr(data, "heating_circuits", None) if data else None) or []:
            if entry.get("id") != f"/heatingCircuits/{self.field}":
                continue
            node = entry.get("temporaryRoomSetpoint")
            if not isinstance(node, dict):
                return {}
            value = node.get("value")
            active = (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and value > 0
            )
            return {
                "temporary_room_setpoint": value if active else None,
                "temporary_setpoint_active": active,
            }
        return {}


class BoschComZoneClimate(CoordinatorEntity, ClimateTemperatureCompat, ClimateEntity):
    """Representation of a BoschCom zone climate entity."""

    _attr_has_entity_name = True
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.HEAT, HVACMode.AUTO]
    _attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
    ) -> None:
        """Initialize zone climate entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "zone"
        self._attr_translation_placeholders = {"zone": field}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_should_poll = False
        self._attr_hvac_mode = HVACMode.HEAT
        self.field = field
        self._manual_temp: float | None = None
        self._clock_temp: float | None = None
        self._attr_suggested_object_id = field

        self.set_attr()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.set_attr()
        self.async_write_ha_state()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is None:
            return

        self._attr_native_target_temperature = temperature
        self.async_write_ha_state()

        await self.coordinator.bhc.async_set_zone_manual_temp_heating(
            self.coordinator.unique_id, self.field, temperature
        )

        await self.coordinator.async_request_refresh()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new hvac mode (zone user mode)."""
        mode: Literal["manual", "clock"] = "manual"

        if hvac_mode == HVACMode.AUTO:
            mode = "clock"

        self._attr_hvac_mode = hvac_mode
        if hvac_mode == HVACMode.HEAT and self._manual_temp is not None:
            self._attr_native_target_temperature = self._manual_temp
        elif hvac_mode == HVACMode.AUTO and self._clock_temp is not None:
            self._attr_native_target_temperature = self._clock_temp
        self.async_write_ha_state()

        await self.coordinator.bhc.async_set_zone_user_mode(
            self.coordinator.unique_id, self.field, mode
        )

        await self.coordinator.async_request_refresh()

    def set_attr(self) -> None:
        """Populate attributes with data from the coordinator."""
        data = self.coordinator.data
        if not data:
            return

        for entry in data.zones or []:
            if entry.get("id", "").endswith(f"/{self.field}"):

                temp_actual_node = entry.get("temperatureActual") or {}
                temp_actual = temp_actual_node.get("value")
                if temp_actual is not None:
                    self._attr_native_current_temperature = temp_actual
                    self._attr_native_temperature_unit = _parse_temp_unit(
                        temp_actual_node.get("unitOfMeasure")
                    )

                hvac_mode = self._get_hvac_mode(entry)
                temp_data = self._get_temperature_data(entry)

                manual_data = entry.get("manualTemperatureHeating") or {}
                clock_data = entry.get("tempSetpoint") or {}
                if manual_data.get("value") is not None:
                    self._manual_temp = manual_data["value"]
                if clock_data.get("value") is not None:
                    self._clock_temp = clock_data["value"]

                self._attr_hvac_mode = hvac_mode
                self._attr_native_target_temperature = temp_data.get("value")
                self._attr_min_temp = temp_data.get("minValue", 5)
                self._attr_max_temp = temp_data.get("maxValue", 30)
                self._attr_target_temperature_step = temp_data.get("stepSize", 0.5)
                break

    def _get_hvac_mode(self, entry: dict) -> HVACMode:
        """Return the correct HVAC mode based on user mode."""
        user_mode = (entry.get("userMode") or {}).get("value")
        if user_mode == "clock":
            return HVACMode.AUTO
        return HVACMode.HEAT

    def _get_temperature_data(self, entry: dict) -> dict:
        """Return the correct temperature object based on user mode."""
        user_mode = (entry.get("userMode") or {}).get("value")

        if user_mode == "manual":
            return entry.get("manualTemperatureHeating") or {}

        return entry.get("tempSetpoint") or {}


class BoschComRrc2ZoneClimate(
    CoordinatorEntity, ClimateTemperatureCompat, ClimateEntity
):
    """Climate entity for an RRC2 zone."""

    _attr_has_entity_name = True
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.HEAT, HVACMode.AUTO, HVACMode.OFF]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorRrc2,
        field: str,
    ) -> None:
        """Initialize RRC2 zone climate entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "zone"
        self._attr_translation_placeholders = {"zone": field}
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_should_poll = False
        self._attr_hvac_mode = HVACMode.HEAT
        self.field = field
        self._manual_temp: float | None = None
        self._clock_temp: float | None = None
        self._clock_override: float | None = None
        self._zone_name: str | None = None
        self._zone_icon: str | None = None
        self._attr_suggested_object_id = field
        self.set_attr()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.set_attr()
        self.async_write_ha_state()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is None:
            return

        self._attr_native_target_temperature = temperature
        self.async_write_ha_state()

        # The device keeps two setpoints. In clock mode it follows the
        # program and only clockOverride/temperatureHeating changes it until
        # the next switch point; manualTemperatureHeating is inert there,
        # which is why a change in AUTO never reached the thermostat (#88).
        # The app branches the same way on userMode.
        if self._get_hvac_mode_from_zone() == HVACMode.AUTO:
            await self.coordinator.bhc.async_set_zone_clock_override_temp_heating(
                self.coordinator.unique_id, self.field, temperature
            )
        else:
            await self.coordinator.bhc.async_set_zone_manual_temp_heating(
                self.coordinator.unique_id, self.field, temperature
            )
        await self.coordinator.async_request_refresh()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set HVAC mode: AUTO=clock, HEAT=manual, OFF=away."""
        self._attr_hvac_mode = hvac_mode

        if hvac_mode == HVACMode.OFF:
            self.async_write_ha_state()
            await self.coordinator.bhc.async_put_away_mode(
                self.coordinator.unique_id, "true"
            )
            await self.coordinator.async_request_refresh()
            return

        if hvac_mode == HVACMode.HEAT and self._manual_temp is not None:
            self._attr_native_target_temperature = self._manual_temp
        elif hvac_mode == HVACMode.AUTO and self._clock_temp is not None:
            self._attr_native_target_temperature = self._clock_temp
        self.async_write_ha_state()

        mode: Literal["manual", "clock"] = "manual"
        if hvac_mode == HVACMode.AUTO:
            mode = "clock"

        await self.coordinator.bhc.async_put_away_mode(
            self.coordinator.unique_id, "false"
        )
        await self.coordinator.bhc.async_set_zone_user_mode(
            self.coordinator.unique_id, self.field, mode
        )
        await self.coordinator.async_request_refresh()

    def set_attr(self) -> None:
        """Populate attributes from coordinator data."""
        data = self.coordinator.data
        if not data:
            return

        away = (data.away_mode or {}).get("value")
        if str(away).lower() == "true":
            self._attr_hvac_mode = HVACMode.OFF
        else:
            self._attr_hvac_mode = self._get_hvac_mode_from_zone()

        for entry in data.zones or []:
            if not entry.get("id", "").endswith(f"/{self.field}"):
                continue

            actual_node = entry.get("temperatureActual") or {}
            actual = actual_node.get("value")
            if actual is not None:
                self._attr_native_current_temperature = actual
                self._attr_native_temperature_unit = _parse_temp_unit(
                    actual_node.get("unitOfMeasure")
                )

            manual = entry.get("manualTemperatureHeating") or {}
            clock = entry.get("temperatureHeatingSetpoint") or {}
            override = entry.get("clockOverrideTemperatureHeating") or {}
            # The room name and icon the user gave the zone in the app. Kept
            # as attributes: the entity name stays "Zone zn1" so existing
            # entity ids and dashboards are untouched.
            self._zone_name = (entry.get("name") or {}).get("value") or None
            self._zone_icon = (entry.get("icon") or {}).get("value") or None
            if manual.get("value") is not None:
                self._manual_temp = manual["value"]
            if clock.get("value") is not None:
                self._clock_temp = clock["value"]
            # 0 means no override, as the app reads it (isPositive).
            override_value = override.get("value")
            self._clock_override = (
                override_value
                if isinstance(override_value, (int, float))
                and not isinstance(override_value, bool)
                and override_value > 0
                else None
            )

            target_node = self._get_temperature_data(entry)
            if target_node.get("value") is not None:
                self._attr_native_target_temperature = target_node["value"]
            self._attr_min_temp = manual.get("minValue", 5)
            self._attr_max_temp = manual.get("maxValue", 30)
            self._attr_target_temperature_step = manual.get("stepSize", 0.5)
            break

    def _get_hvac_mode_from_zone(self) -> HVACMode:
        """Return HVAC mode based on zone userMode."""
        data = self.coordinator.data
        if not data:
            return HVACMode.HEAT
        for entry in data.zones or []:
            if entry.get("id", "").endswith(f"/{self.field}"):
                user_mode = (entry.get("userMode") or {}).get("value")
                if user_mode == "clock":
                    return HVACMode.AUTO
                return HVACMode.HEAT
        return HVACMode.HEAT

    def _get_temperature_data(self, entry: dict) -> dict:
        """Return the correct temperature object based on user mode.

        In clock mode an active override is the setpoint the user asked for,
        so it wins over the program's value until the next switch point.
        """
        user_mode = (entry.get("userMode") or {}).get("value")
        if user_mode == "manual":
            return entry.get("manualTemperatureHeating") or {}
        if self._clock_override is not None:
            return entry.get("clockOverrideTemperatureHeating") or {}
        return entry.get("temperatureHeatingSetpoint") or {}

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the program setpoint and the clock override, as the app does."""
        return {
            "zone_name": self._zone_name,
            "zone_icon": self._zone_icon,
            "scheduled_temperature": self._clock_temp,
            "clock_override_active": self._clock_override is not None,
            "clock_override_temperature": self._clock_override,
        }


# --- Bacon (Matter-commissioned) RAC over MQTT device-shadow -----------------

BACON_OP_MODE_TO_HVAC: dict[str, HVACMode] = {
    "cool": HVACMode.COOL,
    "heat": HVACMode.HEAT,
    "auto": HVACMode.AUTO,
    "dry": HVACMode.DRY,
    "fan": HVACMode.FAN_ONLY,
}
BACON_HVAC_TO_OP_MODE: dict[HVACMode, str] = {
    v: k for k, v in BACON_OP_MODE_TO_HVAC.items()
}
BACON_FAN_MODES: list[str] = ["auto", "quiet", "low", "medium", "high", "turbo"]


def _clean_bacon_title(title: str | None) -> str | None:
    """Strip the ``%|$?*...`` suffix Bosch appends to the shadow customTitle."""
    if not title:
        return None
    return title.split("%|")[0].strip() or None


class BoschComBaconRacClimate(
    CoordinatorEntity[BoschComModuleCoordinatorBaconRac],
    ClimateTemperatureCompat,
    ClimateEntity,
):
    """Climate entity for a Matter/Bacon-commissioned RAC controlled over MQTT."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_swing_modes = [SWING_OFF, SWING_ON]
    _attr_swing_horizontal_modes = [SWING_OFF, SWING_ON]
    _attr_hvac_modes = [
        HVACMode.OFF,
        HVACMode.COOL,
        HVACMode.HEAT,
        HVACMode.AUTO,
        HVACMode.DRY,
        HVACMode.FAN_ONLY,
    ]

    def __init__(self, coordinator: BoschComModuleCoordinatorBaconRac) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.unique_id}-climate"
        title = _clean_bacon_title(self._reported.get("customTitle"))
        if title:
            coordinator.device_info["name"] = title
        self._attr_device_info = coordinator.device_info

    @property
    def _reported(self) -> dict:
        data = self.coordinator.data
        return (data.reported if data else {}) or {}

    @property
    def _meta(self) -> dict:
        """State-field metadata from topics/meta, or {} if not received yet.

        Not static: the device republishes it with different fields and different
        ``ro`` flags as its mode changes — ``tempSetpoint`` disappears entirely in
        fan mode, ``fanSpeed`` is absent while off — so it is read per update
        rather than cached at setup.
        """
        data = self.coordinator.data
        return bacon_meta_state(getattr(data, "metadata", None) if data else None)

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Return the features the device currently accepts.

        Deliberately dynamic. Advertising a setpoint in fan mode, a fan speed
        while off, or a swing axis the device lacks would offer controls it
        rejects. When no metadata has arrived yet the full set is assumed, so
        behaviour is unchanged from before the first topics/meta publish.
        """
        features = ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
        meta = self._meta
        if not meta or "tempSetpoint" in meta:
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        if not meta or "fanSpeed" in meta:
            features |= ClimateEntityFeature.FAN_MODE
        if not meta or "vSwingEnabled" in meta:
            features |= ClimateEntityFeature.SWING_MODE
        if not meta or "hSwingEnabled" in meta:
            features |= ClimateEntityFeature.SWING_HORIZONTAL_MODE
        return features

    @property
    def fan_modes(self) -> list[str]:
        """Return the fan speeds this device declares, else the known defaults."""
        enum = self._meta.get("fanSpeed", {}).get("enum")
        if isinstance(enum, list) and enum:
            return [str(value) for value in enum]
        return BACON_FAN_MODES

    def _setpoint_bound(self, key: str, default: float) -> float:
        """Return a numeric tempSetpoint bound from meta, else ``default``.

        Uses an explicit numeric check rather than ``or`` so a legitimately
        declared ``0`` is not mistaken for "absent" and replaced by the default.
        """
        value = self._meta.get("tempSetpoint", {}).get(key)
        return value if isinstance(value, (int, float)) else default

    @property
    def min_temp(self) -> float:
        """Return the setpoint floor the device declares, else 16 °C."""
        return self._setpoint_bound("min", 16)

    @property
    def max_temp(self) -> float:
        """Return the setpoint ceiling the device declares, else 30 °C."""
        return self._setpoint_bound("max", 30)

    @property
    def target_temperature_step(self) -> float:
        """Return the setpoint step the device declares, else 1 °C."""
        return self._setpoint_bound("step", 1.0)

    @property
    def native_current_temperature(self) -> float | None:
        """Return the room temperature from the push-only topics/sensor channel.

        Reported regardless of age: on current firmware it updates live, and the
        stale-reading behaviour seen on some units is a Bosch firmware issue being
        fixed rather than something to hide here (see #162/#164).
        """
        data = self.coordinator.data
        sensor = (getattr(data, "sensor", None) if data else None) or {}
        value = sensor.get("roomTemperature")
        return value if isinstance(value, (int, float)) else None

    @property
    def hvac_mode(self) -> HVACMode:
        """Return current operation."""
        reported = self._reported
        if not reported.get("powerEnabled"):
            return HVACMode.OFF
        return BACON_OP_MODE_TO_HVAC.get(reported.get("opMode"), HVACMode.AUTO)

    @property
    def native_target_temperature(self) -> float | None:
        """Return the target temperature."""
        return self._reported.get("tempSetpoint")

    @property
    def fan_mode(self) -> str | None:
        """Return the fan setting."""
        return self._reported.get("fanSpeed")

    @property
    def swing_mode(self) -> str:
        """Return the vertical swing setting.

        hSwingEnabled and vSwingEnabled are independent louvers — both writable
        per topics/meta — so they map to HA's two separate swing axes rather than
        being collapsed into one control.
        """
        return SWING_ON if self._reported.get("vSwingEnabled") else SWING_OFF

    @property
    def swing_horizontal_mode(self) -> str:
        """Return the horizontal swing setting."""
        return SWING_ON if self._reported.get("hSwingEnabled") else SWING_OFF

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return
        await self.coordinator.bhc.async_set_temperature(int(temperature))
        await self.coordinator.async_request_refresh()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new operation mode."""
        if hvac_mode == HVACMode.OFF:
            await self.coordinator.bhc.async_set_power(False)
        else:
            await self.coordinator.bhc.async_set_power(
                True, BACON_HVAC_TO_OP_MODE.get(hvac_mode)
            )
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self) -> None:
        """Turn the entity on."""
        await self.coordinator.bhc.async_set_power(True)
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self) -> None:
        """Turn the entity off."""
        await self.coordinator.bhc.async_set_power(False)
        await self.coordinator.async_request_refresh()

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Set new fan mode."""
        await self.coordinator.bhc.async_set_fan(fan_mode)
        await self.coordinator.async_request_refresh()

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        """Set the vertical swing louver."""
        await self.coordinator.bhc.async_set_swing(vertical=swing_mode == SWING_ON)
        await self.coordinator.async_request_refresh()

    async def async_set_swing_horizontal_mode(self, swing_horizontal_mode: str) -> None:
        """Set the horizontal swing louver."""
        await self.coordinator.bhc.async_set_swing(
            horizontal=swing_horizontal_mode == SWING_ON
        )
        await self.coordinator.async_request_refresh()
