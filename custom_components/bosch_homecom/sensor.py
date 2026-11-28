"""Bosch HomeCom Custom Component."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
import json
import logging
import re
from typing import Any, Final, Optional

from homeassistant import config_entries, core
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.diagnostics import async_redact_data
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from .bacon import BACON_AIR_QUALITY_OPTIONS, bacon_air_quality_level, bacon_pm25_level

try:
    from homeassistant.const import UnitOfDensity

    MICROGRAMS_PER_CUBIC_METER: str = UnitOfDensity.MICROGRAMS_PER_CUBIC_METER
except ImportError:  # Home Assistant cores before UnitOfDensity existed (#203)
    MICROGRAMS_PER_CUBIC_METER = "µg/m³"
from .const import (
    BACON_AP_TYPE,
    BACON_DEVICE_TYPES,
    BACON_DH_TYPE,
    BACON_RAC_TYPE,
    BOSCH_SENSOR_DESCRIPTORS,
    DOMAIN,
    WDDW2_NOTIFICATION_CODES,
    WDDW2_WATER_TODAY_KEY,
    api_value_to_state_key,
)
from .coordinator import (
    BoschComModuleCoordinatorBaconRac,
    BoschComModuleCoordinatorCommodule,
    BoschComModuleCoordinatorIcom,
    BoschComModuleCoordinatorK40,
    BoschComModuleCoordinatorRac,
    BoschComModuleCoordinatorRrc2,
    BoschComModuleCoordinatorWddw2,
)
from .diagnostics import TO_REDACT_RAW, _mask_serial
from .local_sensor import (
    LOCAL_OPTIONAL_SENSORS,
    LOCAL_SENSORS,
    BoschComLocalSensor,
    BoschComLocalSourceSensor,
    _state_values,
)

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(minutes=1440)
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: core.HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the K40/RAC/WDDW2 sensors."""
    coordinators = config_entry.runtime_data
    entities: list[SensorEntity] = []

    def _resolve_path(path: list[str], dhw_id: str) -> list[str]:
        """Return a path with {dhw_id} placeholders replaced, if any."""
        resolved = []
        for p in path:
            resolved.append(p.format(dhw_id=dhw_id) if "{" in p else p)
        return resolved

    for coordinator in coordinators:
        device_type = coordinator.data.device.get("deviceType")

        # ---- Local API sensors (only when local access is configured) ----
        # Read coordinator.local_data, so they survive a cloud outage. Absent
        # local config -> local_first is None -> no entities created at all.
        # Only the K40 coordinator has a local transport.
        if (
            isinstance(coordinator, BoschComModuleCoordinatorK40)
            and coordinator.local_first is not None
        ):
            entities.extend(
                BoschComLocalSensor(
                    coordinator=coordinator,
                    config_entry=config_entry,
                    description=description,
                )
                for description in LOCAL_SENSORS
            )
            entities.append(
                BoschComLocalSourceSensor(
                    coordinator=coordinator, config_entry=config_entry
                )
            )
            local_pending: list[_PendingSensor] = []
            for candidate in _local_optional_candidates(coordinator, config_entry):
                _add_or_defer(candidate, entities, local_pending)
            if local_pending:
                _add_pending_sensors_later(
                    coordinator, config_entry, local_pending, async_add_entities
                )

        # ---- Notifications per device type (existing) ----
        if device_type == "rac":
            entities.append(
                BoschComSensorNotificationsRac(
                    coordinator=coordinator, config_entry=config_entry
                )
            )
        elif device_type in ("k40", "k30", "icom", "rrc2"):
            entities.append(
                BoschComSensorNotificationsK40(
                    coordinator=coordinator, config_entry=config_entry
                )
            )
        elif device_type in BACON_DEVICE_TYPES and isinstance(
            coordinator, BoschComModuleCoordinatorBaconRac
        ):
            # Created unconditionally: the topics/sensor and topics/info payloads
            # they read are push-only and may not have arrived yet, so gating on
            # presence would skip the entity for the first half hour.
            entities.append(
                BoschComBaconSignalQuality(
                    coordinator=coordinator, config_entry=config_entry
                )
            )
            if device_type == BACON_RAC_TYPE:
                entities.append(
                    BoschComBaconRoomTemperature(
                        coordinator=coordinator, config_entry=config_entry
                    )
                )
                # Read from the history service in the background, so none of
                # these is there at setup; each is added on the first update
                # that carries its field, and never on a unit without them.
                history_pending: list[_PendingSensor] = []
                for history_description in BACON_HISTORY_SENSORS:
                    _add_or_defer(
                        _bacon_history_sensor_candidate(
                            coordinator, config_entry, history_description
                        ),
                        entities,
                        history_pending,
                    )
                if history_pending:
                    _add_pending_sensors_later(
                        coordinator, config_entry, history_pending, async_add_entities
                    )
            if device_type == BACON_AP_TYPE:
                # The purifier's readings: whichever of the known fields this
                # model publishes (an Air 4000i sends airQuality, pm2_5 and
                # filterCapacity; the app's schema also knows humidity, room
                # temperature and tvoc). topics/sensor is retained, so it is
                # normally there at setup; a field that first shows up later is
                # added by the pending mechanism.
                ap_pending: list[_PendingSensor] = []
                for description in BACON_AP_SENSORS:
                    _add_or_defer(
                        _bacon_ap_sensor_candidate(
                            coordinator, config_entry, description
                        ),
                        entities,
                        ap_pending,
                    )
                if ap_pending:
                    _add_pending_sensors_later(
                        coordinator, config_entry, ap_pending, async_add_entities
                    )
            if device_type == BACON_DH_TYPE:
                # The dehumidifier's humidity and room temperature use the
                # purifier's descriptions; room-temperature keeps the unique id
                # of the sensor the unit got while it was set up as an AC (#248).
                dh_pending: list[_PendingSensor] = []
                for description in BACON_DH_SENSORS:
                    _add_or_defer(
                        _bacon_ap_sensor_candidate(
                            coordinator, config_entry, description
                        ),
                        entities,
                        dh_pending,
                    )
                _add_or_defer(
                    _bacon_laundry_end_candidate(coordinator, config_entry),
                    entities,
                    dh_pending,
                )
                if dh_pending:
                    _add_pending_sensors_later(
                        coordinator, config_entry, dh_pending, async_add_entities
                    )
        elif device_type == "wddw2":
            entities.append(
                BoschComSensorNotificationsWddw2(
                    coordinator=coordinator, config_entry=config_entry
                )
            )

        # ---- K40/K30/ICOM (shared subset: dhw, ventilation, heating, hs) ----
        if device_type in ("k40", "k30", "icom"):
            # DHW circuits
            for ref in coordinator.data.dhw_circuits or []:
                dhw_id = ref["id"].split("/")[-1]
                entities.append(
                    BoschComSensorDhw(
                        coordinator=coordinator, config_entry=config_entry, field=dhw_id
                    )
                )
            # Ventilation
            for ref in coordinator.data.ventilation or []:
                zone_id = ref["id"].split("/")[-1]
                entities.append(
                    BoschComSensorVentilation(
                        coordinator=coordinator,
                        config_entry=config_entry,
                        field=zone_id,
                    )
                )
                if (ref.get("filterRemainingTime") or {}).get("value") is not None:
                    entities.append(
                        BoschComSensorVentilationFilter(
                            coordinator=coordinator,
                            config_entry=config_entry,
                            zone_id=zone_id,
                        )
                    )
            # Heating circuits
            for ref in coordinator.data.heating_circuits or []:
                hc_id = ref["id"].split("/")[-1]
                entities.append(
                    BoschComSensorHc(
                        coordinator=coordinator, config_entry=config_entry, field=hc_id
                    )
                )
                # Per-circuit temperatures as real sensors (#207). Only for the
                # fields this circuit serves: a mixed circuit without a flow
                # sensor, or a setpoint the device does not publish, gets no
                # entity rather than a permanent "unknown".
                entities.extend(
                    BoschComSensorHcTemperature(
                        coordinator=coordinator,
                        config_entry=config_entry,
                        hc_id=hc_id,
                        description=description,
                    )
                    for description in HC_TEMPERATURE_SENSORS
                    if _hc_has_value(ref, description.field)
                )
            # Solar thermal circuits (only present with a collector installed)
            for ref in getattr(coordinator.data, "solar_circuits", None) or []:
                solar_id = ref["id"].split("/")[-1]
                entities.extend(
                    BoschComSensorSolarCircuit(
                        coordinator=coordinator,
                        config_entry=config_entry,
                        circuit_id=solar_id,
                        key=key,
                    )
                    for key in SOLAR_CIRCUIT_SENSORS
                    # homecom_alt always sets every key and leaves None for a
                    # reading the device does not serve, so test the node
                    # itself rather than key presence.
                    if isinstance(ref.get(key), dict)
                )
            # Heat source
            entities.append(
                BoschComSensorHs(
                    coordinator=coordinator,
                    config_entry=config_entry,
                    field="heat_source",
                )
            )

        # ---- K40/K30 only (icom does not expose these fields) ----
        if device_type in ("k40", "k30"):
            entities.append(
                BoschComSensorOutdoorTemp(
                    coordinator=coordinator,
                    config_entry=config_entry,
                    field="outdoor_temp",
                )
            )
            # Brine circuit collector temperatures (ground-source heat pumps).
            # A unit without a brine circuit answers 404, which the library
            # stores as None, so gate on the node so nothing dead is onboarded.
            heat_sources = coordinator.data.heat_sources or {}
            for field in BRINE_TEMP_FIELDS:
                if isinstance(heat_sources.get(field), dict):
                    entities.append(
                        BoschComSensorHsBrineTemp(
                            coordinator=coordinator,
                            config_entry=config_entry,
                            field=field,
                        )
                    )
            # Swimming pool current temperature
            if coordinator.data.pool:
                entities.append(
                    BoschComSensorPoolTemp(
                        coordinator=coordinator,
                        config_entry=config_entry,
                        field="pool_current_temp",
                    )
                )
            # Indoor humidity
            if coordinator.data.indoor_humidity:
                entities.append(
                    BoschComSensorIndoorHumidity(
                        coordinator=coordinator,
                        config_entry=config_entry,
                        field="indoor_humidity",
                    )
                )
            # Flame indication
            if coordinator.data.flame_indication:
                entities.append(
                    BoschComSensorFlameIndication(
                        coordinator=coordinator,
                        config_entry=config_entry,
                        field="flame_indication",
                    )
                )
            # Energy history
            if coordinator.data.energy_history:
                entities.append(
                    BoschComSensorEnergyHistory(
                        coordinator=coordinator,
                        config_entry=config_entry,
                        field="energy_history",
                    )
                )
            # Hourly energy history
            if coordinator.data.hourly_energy_history:
                entities.append(
                    BoschComSensorEnergyHistoryHourly(
                        coordinator=coordinator,
                        config_entry=config_entry,
                        field="energy_history_hourly",
                    )
                )

            # Thermostat device sensors
            for dev in coordinator.data.devices or []:
                dev_id = dev["id"].split("/")[-1]
                if dev.get("roomtemperature"):
                    entities.append(
                        BoschComThermostatRoomTempSensor(
                            coordinator, config_entry, dev_id
                        )
                    )
                if dev.get("actualHumidity"):
                    entities.append(
                        BoschComThermostatHumiditySensor(
                            coordinator, config_entry, dev_id
                        )
                    )
                if dev.get("currentRoomSetpoint"):
                    entities.append(
                        BoschComThermostatSetpointSensor(
                            coordinator, config_entry, dev_id
                        )
                    )
                if dev.get("battery"):
                    entities.append(
                        BoschComThermostatBatterySensor(
                            coordinator, config_entry, dev_id
                        )
                    )
                if dev.get("signal"):
                    entities.append(
                        BoschComThermostatSignalSensor(
                            coordinator, config_entry, dev_id
                        )
                    )

        # ---- ICOM diagnostic extras (healthStatus, brand, hs return/starts) ----
        if device_type == "icom":
            entities.extend(_build_icom_extra_sensors(coordinator))

        # ---- RRC2 (zone / hc / dhw / heat sources / system / gateway) ----
        if device_type == "rrc2":
            for sensor in _build_rrc2_sensors(coordinator, config_entry):
                entities.append(sensor)
            # Not every RRC2 gateway serves the pressure: create it once it is
            # reported, so a missing resource leaves no unavailable entity.
            rrc2_pending: list[_PendingSensor] = []
            _add_or_defer(_rrc2_pressure_candidate(coordinator), entities, rrc2_pending)
            for candidate in _rrc2_energy_candidates(coordinator, config_entry):
                _add_or_defer(candidate, entities, rrc2_pending)
            if rrc2_pending:
                _add_pending_sensors_later(
                    coordinator, config_entry, rrc2_pending, async_add_entities
                )

        # ---- WDDW2 (existing DHW sensor + NEW generic + NEW derived) ----
        elif device_type == "wddw2":
            # Existing per-circuit DHW sensor
            for ref in coordinator.data.dhw_circuits or []:
                dhw_id = ref["id"].split("/")[-1]
                if re.fullmatch(r"dhw\d", dhw_id):
                    entities.append(
                        BoschComSensorDhwWddw2(
                            coordinator=coordinator,
                            config_entry=config_entry,
                            field=dhw_id,
                        )
                    )

            # A sensor whose value is missing at setup is not created. Absent
            # is not the same as missing, though: the library turns a 502/504
            # into the same empty value as a 404, so a cloud hiccup during
            # setup would drop a sensor the device does have. Such sensors
            # stay pending and are added by the first update that carries
            # their value; one the device really lacks simply never is.
            wddw2_pending: list[_Wddw2Candidate] = []

            # Health status and today's water come from the coordinator's
            # slower recordings fetch, the heating-only power from fields a
            # Tronic gas heater lacks: all three go through the same pending
            # mechanism, so none sits unknown for the life of the install.
            for candidate in _wddw2_extra_candidates(coordinator):
                _add_or_defer(candidate, entities, wddw2_pending)

            # Issue #129: surface heat-source + water totals (top-level paths).
            for candidate in _wddw2_totals_candidates(coordinator):
                _add_or_defer(candidate, entities, wddw2_pending)

            # NEW: generic sensors from descriptors (BOSCH_SENSOR_DESCRIPTORS["wddw2"])
            wddw2_desc = BOSCH_SENSOR_DESCRIPTORS.get("wddw2", [])
            if wddw2_desc:
                # Per-circuit only. The former "or [None]" fallback minted an
                # alternate "-dhw-" unique-id namespace whenever a transient
                # cloud failure left dhw_circuits empty at setup, duplicating
                # every descriptor sensor (issue #175). The wddw2 coordinator
                # now fails the refresh instead of publishing empty circuits.
                dhw_ids = [
                    ref["id"].split("/")[-1]
                    for ref in coordinator.data.dhw_circuits
                    if re.fullmatch(r"dhw\d", ref["id"].split("/")[-1])
                ]

                # Remove registry orphans minted by the removed fallback so
                # affected installs don't keep permanently-unavailable
                # duplicates. Real circuits never produce a bare "dhw" id
                # (the regex requires a digit), so this only matches them.
                if dhw_ids:
                    entity_registry = er.async_get(hass)
                    for desc in wddw2_desc:
                        stale_entity_id = entity_registry.async_get_entity_id(
                            "sensor",
                            DOMAIN,
                            f"{coordinator.unique_id}-dhw-{desc['key']}",
                        )
                        if stale_entity_id:
                            entity_registry.async_remove(stale_entity_id)

                # Not every wddw2 carries every field. A Tronic TR4001 has
                # no air box, so creating its descriptor anyway onboards an
                # Air Box Temperature sensor that stays unknown for the life
                # of the install. Skip a descriptor whose field the circuit
                # does not report.
                #
                # A skipped descriptor stays pending, see wddw2_pending above.
                for desc in wddw2_desc:
                    for dhw_id in dhw_ids:
                        _add_or_defer(
                            (
                                partial(
                                    _wddw2_circuit_has_field, coordinator, desc, dhw_id
                                ),
                                partial(
                                    _build_wddw2_descriptor_sensor,
                                    coordinator,
                                    desc,
                                    dhw_id,
                                    _resolve_path(desc.get("path", []), dhw_id),
                                ),
                            ),
                            entities,
                            wddw2_pending,
                        )

            # NEW: derived sensors (single set; adjust to per-circuit if precisares)
            try:
                entities.append(
                    BoschComDerivedDeltaTSensor(
                        coordinator=coordinator,
                        unique_suffix="dhw1-delta_t",
                    )
                )
            except Exception:
                _LOGGER.debug("Failed to add DHW Delta T derived sensor")

            try:
                entities.append(
                    BoschComHeatingActiveBinarySensor(
                        coordinator=coordinator,
                        unique_suffix="dhw1-heating_active",
                        delta_t_threshold=3.0,
                    )
                )
            except Exception:
                _LOGGER.debug("Failed to add DHW Heating Active binary sensor")

            if wddw2_pending:
                _add_pending_sensors_later(
                    coordinator, config_entry, wddw2_pending, async_add_entities
                )

        # ---- Commodule (EV Charger) ----
        elif device_type == "commodule":
            for cp in coordinator.data.charge_points or []:
                cp_id = cp["id"].split("/")[-1]
                raw_telemetry = cp.get("telemetry") or {}
                telemetry = raw_telemetry.get("values", raw_telemetry)
                if not isinstance(telemetry, dict):
                    telemetry = {}
                entities.append(
                    BoschComCommoduleStateSensor(
                        coordinator=coordinator,
                        config_entry=config_entry,
                        cp_id=cp_id,
                    )
                )
                if telemetry.get("actualPower") is not None:
                    entities.append(
                        BoschComCommodulePowerSensor(
                            coordinator=coordinator,
                            config_entry=config_entry,
                            cp_id=cp_id,
                        )
                    )
                if telemetry.get("energyTotal") is not None:
                    entities.append(
                        BoschComCommoduleEnergySensor(
                            coordinator=coordinator,
                            config_entry=config_entry,
                            cp_id=cp_id,
                        )
                    )
                if telemetry.get("temp") is not None:
                    entities.append(
                        BoschComCommoduleTempSensor(
                            coordinator=coordinator,
                            config_entry=config_entry,
                            cp_id=cp_id,
                        )
                    )
                if telemetry.get("phases") is not None:
                    entities.append(
                        BoschComCommodulePhasesSensor(
                            coordinator=coordinator,
                            config_entry=config_entry,
                            cp_id=cp_id,
                        )
                    )
                # Per-phase sensors from telemetry.sensor
                sensor_data = telemetry.get("sensor")
                if not isinstance(sensor_data, dict):
                    sensor_data = {}
                for phase_key in sensor_data:
                    entities.append(
                        BoschComCommodulePhaseSensor(
                            coordinator=coordinator,
                            config_entry=config_entry,
                            cp_id=cp_id,
                            phase_key=phase_key,
                        )
                    )
                if cp.get("chargelog") is not None:
                    entities.append(
                        BoschComCommoduleChargelogSensor(
                            coordinator=coordinator,
                            config_entry=config_entry,
                            cp_id=cp_id,
                        )
                    )

    for coordinator in coordinators:
        devtype = (coordinator.data.device or {}).get("deviceType")
        try:
            _LOGGER.debug(
                "BOSCH DATA SNAPSHOT (%s):\n%s",
                devtype,
                json.dumps(
                    _redacted_snapshot(coordinator.data), indent=2, ensure_ascii=False
                ),
            )
        except Exception:
            _LOGGER.exception("Failed to dump coordinator data for %s", devtype)

    # K40/ICOM sensors from heat_sources (already fetched by homecom_alt bulk API)
    for coordinator in coordinators:
        if isinstance(
            coordinator,
            (BoschComModuleCoordinatorK40, BoschComModuleCoordinatorIcom),
        ):
            hs = coordinator.data.heat_sources or {}
            if hs.get("actualModulation"):
                entities.append(
                    BoschComK40ExtraSensor(
                        coordinator,
                        "actualModulation",
                        "compressor_modulation",
                        "compressor_modulation",
                        native_unit="%",
                    )
                )
            if hs.get("actualSupplyTemperature"):
                entities.append(
                    BoschComK40ExtraSensor(
                        coordinator,
                        "actualSupplyTemperature",
                        "supply_temperature",
                        "supply_temperature",
                        device_class=SensorDeviceClass.TEMPERATURE,
                        native_unit="°C",
                    )
                )
            if hs.get("returnTemperature"):
                entities.append(
                    BoschComK40ExtraSensor(
                        coordinator,
                        "returnTemperature",
                        "return_temperature",
                        "return_temperature",
                        device_class=SensorDeviceClass.TEMPERATURE,
                        native_unit="°C",
                    )
                )
            if hs.get("systemPressure"):
                entities.append(
                    BoschComK40ExtraSensor(
                        coordinator,
                        "systemPressure",
                        "system_pressure",
                        "system_pressure",
                        device_class=SensorDeviceClass.PRESSURE,
                        native_unit="bar",
                    )
                )
            if hs.get("totalWorkingTime"):
                entities.append(
                    BoschComK40ExtraSensor(
                        coordinator,
                        "totalWorkingTime",
                        "compressor_working_time",
                        "compressor_working_time",
                        device_class=SensorDeviceClass.DURATION,
                        state_class=SensorStateClass.TOTAL_INCREASING,
                        native_unit="s",
                    )
                )
            if hs.get("actualHeatDemand"):
                entities.append(BoschComK40HeatDemandSensor(coordinator))
            if hs.get("compressorStatus"):
                entities.append(BoschComK40CompressorStatusSensor(coordinator))
            if hs.get("eHeaterStatus"):
                entities.append(BoschComK40EHeaterStatusSensor(coordinator))
            # Lifetime energy split per mode (#58, #206): the device's own
            # counters, so no bucket rounding and no lag. A mode the system
            # lacks (cooling, pool) answers 404 and gets no sensor; one hidden
            # by a transient failure at setup is added by a later update.
            lifetime_pending: list[_PendingSensor] = []
            for candidate in _lifetime_energy_candidates(coordinator):
                _add_or_defer(candidate, entities, lifetime_pending)
            if lifetime_pending:
                _add_pending_sensors_later(
                    coordinator, config_entry, lifetime_pending, async_add_entities
                )
            if hs.get("starts"):
                entities.append(BoschComK40StartCountsSensor(coordinator))

            # Recording sensors from /recordings/heatSources/*.
            # Enabled-by-default policy:
            #   - Top-level totals (6) + supply temperature avg (1) = main use.
            #   - Per-mode breakdowns (8) = diagnostics, users enable per entity.
            defaults_on = {
                "energy_compressor_total",
                "energy_eheater_total",
                "energy_ventilation_total",
                "energy_consumed_total",
                "heat_produced_total",
                "heat_recovered_ventilation",
                "supply_temp_avg_today",
            }
            energy_keys = {
                "energy_compressor_total",
                "energy_eheater_total",
                "energy_ventilation_total",
                "energy_consumed_total",
                "heat_produced_total",
                "heat_recovered_ventilation",
                "energy_compressor_ch",
                "energy_eheater_ch",
                "heat_produced_ch",
                "energy_compressor_dhw",
                "energy_eheater_dhw",
                "heat_produced_dhw",
                "energy_compressor_cooling",
                "heat_produced_cooling",
                "energy_compressor_pool",
                "energy_eheater_pool",
                "heat_produced_pool",
            }
            recording_keys = [
                "energy_compressor_total",
                "energy_eheater_total",
                "energy_ventilation_total",
                "energy_consumed_total",
                "heat_produced_total",
                "heat_recovered_ventilation",
                "energy_compressor_ch",
                "energy_eheater_ch",
                "heat_produced_ch",
                "energy_compressor_dhw",
                "energy_eheater_dhw",
                "heat_produced_dhw",
                "energy_compressor_cooling",
                "heat_produced_cooling",
                "supply_temp_avg_today",
            ]
            if getattr(coordinator.data, "pool", None):
                pool_keys = (
                    "energy_compressor_pool",
                    "energy_eheater_pool",
                    "heat_produced_pool",
                )
                recording_keys.extend(pool_keys)
                defaults_on.update(pool_keys)
            # A recording sensor is created only once its key has been
            # served. A K40 has the emon/* branch and an icom the
            # total/energyMonitoring/* branch, never both, so creating every
            # key left icom users with permanently unknown sensors (#178). A
            # key missing at setup, because the device lacks it or the hourly
            # fetch failed, stays pending and is added by the first update
            # that carries it.
            recording_pending: list[_PendingSensor] = []
            for key in recording_keys:
                _add_or_defer(
                    (
                        partial(_recording_present, coordinator, key),
                        partial(
                            _build_recording_sensor,
                            coordinator,
                            key,
                            energy=key in energy_keys,
                            enabled_default=key in defaults_on,
                        ),
                    ),
                    entities,
                    recording_pending,
                )
            if recording_pending:
                _add_pending_sensors_later(
                    coordinator, config_entry, recording_pending, async_add_entities
                )

    if entities:
        async_add_entities(entities)


class BoschComSensorBase(CoordinatorEntity, SensorEntity):
    """Boshcom sensor base class."""

    def __init__(self, coordinator, config_entry, unique_id, icon=None) -> None:
        """Init base class."""
        super().__init__(coordinator)
        self.config_entry = config_entry
        self._attr_unique_id = unique_id
        self._attr_icon = icon
        self._attr_device_info = coordinator.device_info


def _notification_code(item: Any) -> str | None:
    """Return a notification's ``dcd-ccd`` code, or None for a malformed entry."""
    if not isinstance(item, dict) or "dcd" not in item:
        return None
    if "ccd" in item:
        return f"{item['dcd']}-{item['ccd']}"
    return str(item["dcd"])


def _notification_is_active(item: dict) -> bool:
    """Return whether a notification is current rather than history.

    The gateway keeps cleared faults in the list with ``act`` set to ``H``;
    the app hides those from the active list (ErrorClassProviderImpl).
    """
    return item.get("act") != "H"


def _notifications_state(notifications: Any) -> str:
    """Return the active notification codes, one per line, or an empty string."""
    return "\n".join(
        code
        for item in (notifications if isinstance(notifications, list) else [])
        if (code := _notification_code(item)) is not None
        and _notification_is_active(item)
    )


def _notifications_attributes(notifications: Any) -> dict[str, Any]:
    """Return the full list, history included, with language-neutral fields.

    ``dlv`` is the error class the app reads (``8`` = fatal), ``t`` the
    gateway's timestamp; both are passed through as the API sends them.
    """
    history = [
        {
            "code": code,
            "active": _notification_is_active(item),
            "fatal": item.get("dlv") == "8",
            "timestamp": item.get("t"),
        }
        for item in (notifications if isinstance(notifications, list) else [])
        if (code := _notification_code(item)) is not None
    ]
    return {"history": history} if history else {}


class BoschComSensorNotificationsRac(BoschComSensorBase):
    """BoschComSensor notifications."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorRac,
        config_entry: config_entries.ConfigEntry,
    ) -> None:
        """Initialize select entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-notifications",
            icon="mdi:bell",
        )
        self._attr_translation_key = "notifications"
        self._attr_unique_id = f"{coordinator.unique_id}-notifications"
        self._attr_suggested_object_id = "notifications"
        self._attr_should_poll = False

        _LOGGER.debug(
            "Init BoschComSensorNotificationsRac: translation_key=%s, unique_id=%s",
            self._attr_translation_key,
            self._attr_unique_id,
        )

    @property
    def state(self):
        """Return the active notification codes."""
        return _notifications_state(self.coordinator.data.notifications)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return every notification, cleared ones included."""
        return _notifications_attributes(self.coordinator.data.notifications)


class BoschComSensorNotificationsK40(BoschComSensorBase):
    """BoschComSensor notifications."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
    ) -> None:
        """Initialize select entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-notifications",
            icon="mdi:bell",
        )
        self._attr_translation_key = "notifications"
        self._attr_unique_id = f"{coordinator.unique_id}-notifications"
        self._attr_suggested_object_id = "notifications"
        self._attr_should_poll = False

        _LOGGER.debug(
            "Init BoschComSensorNotificationsK40: translation_key=%s, unique_id=%s",
            self._attr_translation_key,
            self._attr_unique_id,
        )

    @property
    def state(self):
        """Return the active notification codes, cleared faults left out."""
        return _notifications_state(self.coordinator.data.notifications)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return every notification, cleared ones included."""
        return _notifications_attributes(self.coordinator.data.notifications)


class BoschComSensorNotificationsWddw2(BoschComSensorBase):
    """BoschComSensor notifications for wddw2 devices.

    Active (non-historical, ``act != 'H'``) fault codes drive the state; the
    full history is exposed via ``extra_state_attributes`` with language-neutral
    fields. Known codes are described via ``WDDW2_NOTIFICATION_CODES``.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorWddw2,
        config_entry: config_entries.ConfigEntry,
    ) -> None:
        """Initialize select entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-notifications",
            icon="mdi:bell",
        )
        self._attr_translation_key = "notifications"
        self._attr_unique_id = f"{coordinator.unique_id}-notifications"
        self._attr_suggested_object_id = "notifications"
        self._attr_should_poll = False
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @staticmethod
    def _code(item: dict) -> str:
        return str(item.get("dcd", "")).strip()

    @property
    def state(self):
        """Return active (non-historical) notification codes, or 'none'."""
        active = [
            self._code(item)
            for item in (self.coordinator.data.notifications or [])
            if "dcd" in item and item.get("act") != "H"
        ]
        if not active:
            return "none"
        return "\n".join(WDDW2_NOTIFICATION_CODES.get(code, code) for code in active)

    @property
    def extra_state_attributes(self) -> dict:
        """Expose the full notification history with language-neutral fields."""
        history = [
            {
                "code": self._code(item),
                "description": WDDW2_NOTIFICATION_CODES.get(
                    self._code(item), self._code(item)
                ),
                # TODO(#73): act/fc semantics are inferred from observed
                # TR4001 behaviour; confirm against homecom_alt issue #73.
                "active": item.get("act") != "H",
                "severity": "fault" if item.get("fc") == "8" else "warning",
            }
            for item in (self.coordinator.data.notifications or [])
            if "dcd" in item
        ]
        return {"history": history} if history else {}


class BoschComSensorDhw(BoschComSensorBase):
    """BoschComSensorDhw sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        field: str,
    ) -> None:
        """Initialize select entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{field}-sensor",
            icon="mdi:water-boiler",
        )
        self._attr_translation_key = "dhw"
        self._attr_translation_placeholders = {"circuit": field}
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_should_poll = False
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_suggested_object_id = field + "_sensor"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self.field = field

        _LOGGER.debug(
            "Init BoschComSensorDhw: translation_key=%s, unique_id=%s",
            self._attr_translation_key,
            self._attr_unique_id,
        )

    @property
    def state(self):
        """Return BoschComSensorDhw operationMode."""
        for entry in self.coordinator.data.dhw_circuits or []:
            if entry.get("id") == "/dhwCircuits/" + self.field:
                actual_temp = entry.get("actualTemp") or {}
                unit_str = actual_temp.get("unitOfMeasure")
                if unit_str == "F":
                    self._attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
                else:
                    self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
                value = actual_temp.get("value")
                if value is None:
                    return None
                try:
                    return float(value)
                except (ValueError, TypeError):
                    return None
        return "unknown"

    @property
    def extra_state_attributes(self):
        """Return attributes."""

        for entry in self.coordinator.data.dhw_circuits or []:
            if entry.get("id") == "/dhwCircuits/" + self.field:
                operationMode_value = (entry.get("operationMode") or {}).get(
                    "value", "unknown"
                )
                charge_value = (entry.get("charge") or {}).get("value", "unknown")
                chargeRemainingTime_value = (
                    entry.get("chargeRemainingTime") or {}
                ).get("value", "unknown")
                singleChargeSetpoint_value = (
                    entry.get("singleChargeSetpoint") or {}
                ).get("value", "unknown")
                currentTemperatureLevel_value = (
                    entry.get("currentTemperatureLevel") or {}
                ).get("value", "unknown")

                result = {
                    "operationMode": operationMode_value,
                    "currentTemperatureLevel": currentTemperatureLevel_value,
                    "charge": charge_value,
                    "chargeRemainingTime": chargeRemainingTime_value,
                    "singleChargeSetpoint": singleChargeSetpoint_value,
                }

                for item, temp_item in (entry.get("tempLevel") or {}).items():
                    result[item] = (
                        temp_item.get("value", "unknown") if temp_item else "unknown"
                    )

                return result
        # extra_state_attributes must return a mapping. Home Assistant merges
        # it with `attr |= extra_state_attributes`; returning a string iterates
        # it as a char sequence and raises
        # "dictionary update sequence element #0 has length 1; 2 is required".
        return {}


class BoschComSensorHc(BoschComSensorBase):
    """BoschComSensorHc sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        field: str,
    ) -> None:
        """Initialize select entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{field}-sensor",
            icon="mdi:heating-coil",
        )
        self._attr_translation_key = "hc"
        self._attr_translation_placeholders = {"circuit": field}
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field + "_sensor"
        self._attr_should_poll = False
        self._attr_device_class = SensorDeviceClass.ENUM
        self._attr_options = ["off", "manual", "auto"]
        self.field = field

        _LOGGER.debug(
            "Init BoschComSensorHc: translation_key=%s, unique_id=%s",
            self._attr_translation_key,
            self._attr_unique_id,
        )

    @property
    def state(self):
        """Return BoschComSensorHc operationMode."""

        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                return (entry.get("operationMode") or {}).get("value")

        return None

    @property
    def extra_state_attributes(self):
        """Return attributes."""

        for entry in self.coordinator.data.heating_circuits or []:
            if entry.get("id") == "/heatingCircuits/" + self.field:
                currentSuWiMode_value = (entry.get("currentSuWiMode") or {}).get(
                    "value", "unknown"
                )
                heatCoolMode_value = (entry.get("heatCoolMode") or {}).get(
                    "value", "unknown"
                )
                # K40 circuits carry roomTemp, icom circuits the raw
                # roomtemperature (#194).
                roomTemp_value = (
                    entry.get("roomTemp") or entry.get("roomtemperature") or {}
                ).get("value", "unknown")
                actualHumidity_value = (entry.get("actualHumidity") or {}).get(
                    "value", "unknown"
                )
                manualRoomSetpoint_value = (entry.get("manualRoomSetpoint") or {}).get(
                    "value", "unknown"
                )
                currentRoomSetpoint_value = (
                    entry.get("currentRoomSetpoint") or {}
                ).get("value", "unknown")
                coolingRoomTempSetpoint_value = (
                    entry.get("coolingRoomTempSetpoint") or {}
                ).get("value", "unknown")
                heatingType_value = (entry.get("heatingType") or {}).get(
                    "value", "unknown"
                )

                return {
                    "heatingType": heatingType_value,
                    "currentSuWiMode": currentSuWiMode_value,
                    "heatCoolMode": heatCoolMode_value,
                    "roomTemp": roomTemp_value,
                    "actualHumidity": actualHumidity_value,
                    "manualRoomSetpoint": manualRoomSetpoint_value,
                    "currentRoomSetpoint": currentRoomSetpoint_value,
                    "coolingRoomTempSetpoint": coolingRoomTempSetpoint_value,
                    "maxSupply": (entry.get("maxSupply") or {}).get("value", "unknown"),
                    "minSupply": (entry.get("minSupply") or {}).get("value", "unknown"),
                    "heatCurveMax": (entry.get("heatCurveMax") or {}).get(
                        "value", "unknown"
                    ),
                    "heatCurveMin": (entry.get("heatCurveMin") or {}).get(
                        "value", "unknown"
                    ),
                    "supplyTemperatureSetpoint": (
                        entry.get("supplyTemperatureSetpoint") or {}
                    ).get("value", "unknown"),
                    "actualSupplyTemp": (entry.get("actualSupplyTemp") or {}).get(
                        "value", "unknown"
                    ),
                    "nightSwitchMode": (entry.get("nightSwitchMode") or {}).get(
                        "value", "unknown"
                    ),
                    "control": (entry.get("control") or {}).get("value", "unknown"),
                    "nightThreshold": (entry.get("nightThreshold") or {}).get(
                        "value", "unknown"
                    ),
                    "roomInfluence": (entry.get("roomInfluence") or {}).get(
                        "value", "unknown"
                    ),
                }

        return {
            "currentSuWiMode": "unknown",
            "heatCoolMode": "unknown",
            "roomTemp": "unknown",
            "actualHumidity": "unknown",
            "manualRoomSetpoint": "unknown",
            "currentRoomSetpoint": "unknown",
            "coolingRoomTempSetpoint": "unknown",
            "maxSupply": "unknown",
            "minSupply": "unknown",
            "heatCurveMax": "unknown",
            "heatCurveMin": "unknown",
            "supplyTemperatureSetpoint": "unknown",
            "actualSupplyTemp": "unknown",
            "nightSwitchMode": "unknown",
            "control": "unknown",
            "nightThreshold": "unknown",
            "roomInfluence": "unknown",
        }


@dataclass(frozen=True)
class HcTemperatureSensorDescription:
    """A per-heating-circuit temperature node exposed as its own sensor."""

    field: str
    translation_key: str
    unique_suffix: str
    icon: str | None = None


HC_TEMPERATURE_SENSORS: tuple[HcTemperatureSensorDescription, ...] = (
    # The circuit's actual flow temperature — on a mixed underfloor circuit
    # distinct from the heat generator's supply temperature (#207).
    HcTemperatureSensorDescription(
        field="actualSupplyTemp",
        translation_key="hc_actual_supply_temp",
        unique_suffix="actual-supply-temp",
        icon="mdi:thermometer-water",
    ),
    HcTemperatureSensorDescription(
        field="supplyTemperatureSetpoint",
        translation_key="hc_supply_temp_setpoint",
        unique_suffix="supply-temp-setpoint",
        icon="mdi:thermometer-auto",
    ),
)

# Bosch unitOfMeasure strings -> Home Assistant units.
_HC_TEMPERATURE_UNITS: dict[str, str] = {
    "C": UnitOfTemperature.CELSIUS,
    "°C": UnitOfTemperature.CELSIUS,
    "F": UnitOfTemperature.FAHRENHEIT,
    "°F": UnitOfTemperature.FAHRENHEIT,
}


def _hc_has_value(ref: dict, field: str) -> bool:
    """Whether a heating-circuit reference serves ``field`` with a value."""
    node = ref.get(field)
    return isinstance(node, dict) and node.get("value") is not None


class BoschComSensorHcTemperature(BoschComSensorBase):
    """A temperature of one heating circuit, e.g. its actual flow temperature.

    Reads one node of the circuit's reference in ``heating_circuits``; the unit
    follows the node's ``unitOfMeasure`` so a Fahrenheit installation is not
    mislabelled.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        hc_id: str,
        description: HcTemperatureSensorDescription,
    ) -> None:
        """Initialize the entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{hc_id}-{description.unique_suffix}",
            icon=description.icon,
        )
        self._hc_id = hc_id
        self._field = description.field
        self._attr_translation_key = description.translation_key
        self._attr_translation_placeholders = {"circuit": hc_id}
        self._attr_suggested_object_id = (
            f"{hc_id}_{description.unique_suffix.replace('-', '_')}"
        )
        self._attr_should_poll = False

    def _node(self) -> dict:
        for ref in self.coordinator.data.heating_circuits or []:
            if ref.get("id") == "/heatingCircuits/" + self._hc_id:
                node = ref.get(self._field)
                return node if isinstance(node, dict) else {}
        return {}

    @property
    def native_value(self) -> float | None:
        """Return the temperature, or None while the device does not serve it."""
        value = self._node().get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return value

    @property
    def native_unit_of_measurement(self) -> str:
        """Return the unit the device reports, Celsius when it does not say."""
        unit = self._node().get("unitOfMeasure")
        return _HC_TEMPERATURE_UNITS.get(str(unit), UnitOfTemperature.CELSIUS)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()


class BoschComSensorVentilation(BoschComSensorBase):
    """BoschComSensorVentilation sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        field: str,
    ) -> None:
        """Initialize select entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{field}-sensor",
            icon="mdi:fan",
        )
        self._attr_translation_key = "ventilation"
        self._attr_translation_placeholders = {"zone": field}
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field + "_sensor"
        self._attr_should_poll = False
        self._attr_device_class = SensorDeviceClass.ENUM
        self._attr_options = ["off", "min", "red", "nom", "max", "dem"]
        self.field = field

        _LOGGER.debug(
            "Init BoschComSensorVentilation: translation_key=%s, unique_id=%s",
            self._attr_translation_key,
            self._attr_unique_id,
        )

    @property
    def state(self):
        """Return BoschComSensorVentilation fan level."""
        for entry in self.coordinator.data.ventilation or []:
            if entry.get("id") == "/ventilation/" + self.field:
                return (entry.get("exhaustFanLevel") or {}).get("value")
        return None

    @property
    def extra_state_attributes(self):
        """Return attributes."""

        for entry in self.coordinator.data.ventilation or []:
            if entry.get("id") == "/ventilation/" + self.field:
                maxIndoorAirQuality_value = (
                    entry.get("maxIndoorAirQuality") or {}
                ).get("value", "unknown")
                maxRelativeHumidity_value = (
                    entry.get("maxRelativeHumidity") or {}
                ).get("value", "unknown")
                exhaustTemp_value = (entry.get("exhaustTemp") or {}).get(
                    "value", "unknown"
                )
                extractTemp_value = (entry.get("extractTemp") or {}).get(
                    "value", "unknown"
                )
                internalAirQuality_value = (entry.get("internalAirQuality") or {}).get(
                    "value", "unknown"
                )
                supplyTemp_value = (entry.get("supplyTemp") or {}).get(
                    "value", "unknown"
                )
                internalHumidity_value = (entry.get("internalHumidity") or {}).get(
                    "value", "unknown"
                )
                outdoorTemp_value = (entry.get("outdoorTemp") or {}).get(
                    "value", "unknown"
                )
                summerBypassEnable_value = (entry.get("summerBypassEnable") or {}).get(
                    "value", "unknown"
                )
                summerBypassDuration_value = (
                    entry.get("summerBypassDuration") or {}
                ).get("value", "unknown")
                summerBypassFlapPower_value = (
                    entry.get("summerBypassFlapPower") or {}
                ).get("value", "unknown")
                summerBypassMinSupply_value = (
                    entry.get("summerBypassMinSupply") or {}
                ).get("value", "unknown")
                summerBypassPassiveCooling_value = (
                    entry.get("summerBypassPassiveCooling") or {}
                ).get("value", "unknown")
                demandindoorAirQuality_value = (
                    entry.get("demandindoorAirQuality") or {}
                ).get("value", "unknown")
                demandrelativeHumidity_value = (
                    entry.get("demandrelativeHumidity") or {}
                ).get("value", "unknown")

                return {
                    "maxIndoorAirQuality": maxIndoorAirQuality_value,
                    "maxRelativeHumidity": maxRelativeHumidity_value,
                    "exhaustTemp": exhaustTemp_value,
                    "extractTemp": extractTemp_value,
                    "internalAirQuality": internalAirQuality_value,
                    "supplyTemp": supplyTemp_value,
                    "internalHumidity": internalHumidity_value,
                    "outdoorTemp": outdoorTemp_value,
                    "summerBypassEnable": summerBypassEnable_value,
                    "summerBypassDuration": summerBypassDuration_value,
                    "summerBypassFlapPower": summerBypassFlapPower_value,
                    "summerBypassMinSupply": summerBypassMinSupply_value,
                    "summerBypassPassiveCooling": summerBypassPassiveCooling_value,
                    "demandindoorAirQuality": demandindoorAirQuality_value,
                    "demandrelativeHumidity": demandrelativeHumidity_value,
                }
        # See BoschComSensorDhw.extra_state_attributes — must return a mapping.
        return {}


class BoschComSensorVentilationFilter(BoschComSensorBase):
    """Time left until the ventilation unit's filter needs changing.

    Read from /ventilation/{zone}/filter/remainingTime, which the gateway
    reports in minutes. Created only for zones that serve it.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_suggested_unit_of_measurement = UnitOfTime.DAYS
    _attr_suggested_display_precision = 0

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        zone_id: str,
    ) -> None:
        """Initialize the entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{zone_id}-filter_remaining_time",
            icon="mdi:air-filter",
        )
        self._zone_id = zone_id
        self._attr_translation_key = "ventilation_filter_remaining_time"
        self._attr_translation_placeholders = {"zone": zone_id}
        self._attr_suggested_object_id = f"{zone_id}_filter_remaining_time"
        self._attr_should_poll = False

    @property
    def native_value(self) -> float | None:
        """Return the remaining filter time in minutes."""
        for entry in self.coordinator.data.ventilation or []:
            if entry.get("id") == "/ventilation/" + self._zone_id:
                value = (entry.get("filterRemainingTime") or {}).get("value")
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return None
                return value
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()


# heat_sources node -> translation key. Read from
# /heatSources/hs1/brineCircuit/collector{In,Out}flowTemp by homecom_alt.
BRINE_TEMP_FIELDS: Final[dict[str, str]] = {
    "collectorInflowTemp": "hs_brine_inflow_temp",
    "collectorOutflowTemp": "hs_brine_outflow_temp",
}


class BoschComSensorHsBrineTemp(BoschComSensorBase):
    """Brine circuit collector inflow or outflow temperature of a heat pump.

    The heat-source sensor already carries both as string attributes; this
    gives each a numeric, unit-aware entity that can be graphed and recorded.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        field: str,
    ) -> None:
        """Initialize the sensor."""
        key = BRINE_TEMP_FIELDS[field]
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{key}",
            icon="mdi:thermometer-water",
        )
        self._attr_translation_key = key
        self._attr_suggested_object_id = key
        self._attr_should_poll = False
        self.field = field

    def _reading(self) -> dict:
        node = (self.coordinator.data.heat_sources or {}).get(self.field)
        return node if isinstance(node, dict) else {}

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Follow unitOfMeasure on a Fahrenheit system."""
        if self._reading().get("unitOfMeasure") == "F":
            return UnitOfTemperature.FAHRENHEIT
        return self._attr_native_unit_of_measurement

    @property
    def native_value(self) -> float | None:
        """Return the collector temperature."""
        value = self._reading().get("value")
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None


class BoschComSensorOutdoorTemp(BoschComSensorBase):
    """BoschComSensorOutdoorTemp sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        field: str,
    ) -> None:
        """Initialize select entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{field}-sensor",
            icon="mdi:sun-thermometer",
        )
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_translation_key = "outdoor_temp"
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field + "_sensor"
        self._attr_should_poll = False
        self.field = field

        _LOGGER.debug(
            "Init BoschComSensorOutdoorTemp: translation_key=%s, unique_id=%s",
            self._attr_translation_key,
            self._attr_unique_id,
        )

    @property
    def state(self):
        """Return BoschComSensorHc outdoorTemp."""
        outdoor = self.coordinator.data.outdoor_temp
        if not outdoor:
            return None
        unit_str = outdoor.get("unitOfMeasure")
        if unit_str == "F":
            self._attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
        else:
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        value = outdoor.get("value")
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None


class BoschComSensorPoolTemp(BoschComSensorBase):
    """Swimming pool current-temperature sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        field: str,
    ) -> None:
        """Initialize pool temperature sensor."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{field}-sensor",
            icon="mdi:pool-thermometer",
        )
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_translation_key = "pool_current_temp"
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field + "_sensor"
        self._attr_should_poll = False
        self.field = field

    @property
    def state(self):
        """Return the pool current temperature."""
        pool = self.coordinator.data.pool
        if not pool:
            return None
        current = pool.get("currentTemp")
        if not current:
            return None
        value = current.get("value")
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None


SOLAR_CIRCUIT_SENSORS: Final[dict[str, dict[str, Any]]] = {
    "collectorTemperature": {
        "translation_key": "solar_collector_temperature",
        "icon": "mdi:solar-panel",
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": UnitOfTemperature.CELSIUS,
    },
    "solarYield": {
        "translation_key": "solar_yield",
        "icon": "mdi:solar-power-variant",
        "device_class": SensorDeviceClass.ENERGY,
        "state_class": SensorStateClass.TOTAL_INCREASING,
        "unit": UnitOfEnergy.KILO_WATT_HOUR,
    },
    "dhwTankTemperature": {
        "translation_key": "solar_tank_temperature",
        "icon": "mdi:water-thermometer",
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": UnitOfTemperature.CELSIUS,
    },
    "dhwTankBottomTemperature": {
        "translation_key": "solar_tank_bottom_temperature",
        "icon": "mdi:water-thermometer",
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": UnitOfTemperature.CELSIUS,
    },
    "maxCylinderTemperature": {
        "translation_key": "solar_max_cylinder_temperature",
        "icon": "mdi:thermometer-alert",
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": UnitOfTemperature.CELSIUS,
    },
}


class BoschComSensorSolarCircuit(BoschComSensorBase):
    """A single value of a solar thermal circuit."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        circuit_id: str,
        key: str,
    ) -> None:
        """Initialize a solar circuit sensor."""
        spec = SOLAR_CIRCUIT_SENSORS[key]
        field = f"{circuit_id}_{key}"
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{field}-sensor",
            icon=spec["icon"],
        )
        self._attr_device_class = spec["device_class"]
        self._attr_state_class = spec["state_class"]
        self._attr_native_unit_of_measurement = spec["unit"]
        self._attr_translation_key = spec["translation_key"]
        self._attr_translation_placeholders = {"circuit": circuit_id}
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field + "_sensor"
        self._attr_should_poll = False
        self.circuit_id = circuit_id
        self.key = key

    def _reading(self) -> dict[str, Any]:
        """Return this sensor's reading node, or an empty dict when missing."""
        for entry in getattr(self.coordinator.data, "solar_circuits", None) or []:
            if entry.get("id") == "/solarCircuits/" + self.circuit_id:
                reading = entry.get(self.key)
                return reading if isinstance(reading, dict) else {}
        return {}

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Follow unitOfMeasure for temperature readings on Fahrenheit systems."""
        if (
            self._attr_device_class == SensorDeviceClass.TEMPERATURE
            and self._reading().get("unitOfMeasure") == "F"
        ):
            return UnitOfTemperature.FAHRENHEIT
        return self._attr_native_unit_of_measurement

    @property
    def native_value(self) -> float | None:
        """Return the value of this solar circuit reading."""
        value = self._reading().get("value")
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None


def _value_with_unit(node) -> str:
    """Return a reading as "<value><unit>", or "unknown" when it has no value.

    Concatenating the two defaults gave "unknownunknown" for every reading the
    device does not report (#178).
    """
    if not isinstance(node, dict) or node.get("value") is None:
        return "unknown"
    return f"{node['value']}{node.get('unitOfMeasure') or ''}"


class BoschComSensorHs(BoschComSensorBase):
    """BoschComSensorHs sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        field: str,
    ) -> None:
        """Initialize select entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{field}",
            icon="mdi:heat-wave",
        )
        self._attr_translation_key = "hs"
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field
        self._attr_should_poll = False

        _LOGGER.debug(
            "Init BoschComSensorHS: translation_key=%s, unique_id=%s",
            self._attr_translation_key,
            self._attr_unique_id,
        )

    def seconds_to_readable(self, seconds):
        units = [
            ("year", 365 * 24 * 3600),
            ("month", 30 * 24 * 3600),
            ("week", 7 * 24 * 3600),
            ("day", 24 * 3600),
            ("hour", 3600),
        ]

        parts = []
        for name, length in units:
            value = seconds // length
            if value:
                parts.append(f"{value} {name}{'s' if value > 1 else ''}")
                seconds %= length

        return " ".join(parts) if parts else "0 hours"

    @property
    def state(self):
        """Return BoschComSensorHS type."""
        # heat_sources is None when the bulk response misses the endpoint; an
        # unguarded access here froze the entity permanently (#176).
        hs = self.coordinator.data.heat_sources or {}
        pump_type = (hs.get("pumpType") or {}).get("value")
        if pump_type is not None:
            return pump_type
        # icom devices don't expose pumpType; fall back to hs1/type
        return (hs.get("type") or {}).get("value")

    @property
    def extra_state_attributes(self):
        """Return attributes."""
        hs = self.coordinator.data.heat_sources or {}
        consumption = (hs.get("consumption") or {}).get("values", "unknown")

        # The pointt-api occasionally returns 500 for
        # heatSources/.../numberOfStarts; the upstream lib may then pass a
        # non-list or a list of non-dict items. Treat anything unexpected as
        # missing so the entity does not crash during state update.
        starts_node = hs.get("starts")
        if not isinstance(starts_node, dict):
            starts_node = {}
        numberOfStarts = starts_node.get("values")
        if not isinstance(numberOfStarts, list):
            numberOfStarts = []
        numberOfStarts_dict = {
            k: v for d in numberOfStarts if isinstance(d, dict) for k, v in d.items()
        }

        # An icom names these supplyTemperature, modulation and workingTime
        # (icom.py); fall back to those so its status sensor is not all unknown.
        returnTemperature = _value_with_unit(hs.get("returnTemperature"))
        actualSupplyTemperature = _value_with_unit(
            hs.get("actualSupplyTemperature") or hs.get("supplyTemperature")
        )
        actualModulation = _value_with_unit(
            hs.get("actualModulation") or hs.get("modulation")
        )
        collectorInflowTemp = _value_with_unit(hs.get("collectorInflowTemp"))
        collectorOutflowTemp = _value_with_unit(hs.get("collectorOutflowTemp"))

        actualHeatDemand = (hs.get("actualHeatDemand") or {}).get("values", ["unknown"])

        working_time = hs.get("totalWorkingTime") or hs.get("workingTime") or {}
        totalWorkingTime = _value_with_unit(working_time)

        systemPressure = (hs.get("systemPressure") or {}).get("value", "unknown")

        totalWorkingTimeReadable = self.seconds_to_readable(
            int(working_time.get("value", 0) or 0)
        )

        result = {
            "numberOfStartsCh": numberOfStarts_dict.get("ch", "unknown"),
            "numberOfStartsDhw": numberOfStarts_dict.get("dhw", "unknown"),
            "numberOfStartsTotal": numberOfStarts_dict.get("total", "unknown"),
            "returnTemperature": returnTemperature,
            "actualSupplyTemperature": actualSupplyTemperature,
            "actualModulation": actualModulation,
            "collectorInflowTemp": collectorInflowTemp,
            "collectorOutflowTemp": collectorOutflowTemp,
            "actualHeatDemandCh": "ch" in actualHeatDemand,
            "actualHeatDemandDhw": "dhw" in actualHeatDemand,
            "actualHeatDemandFrost": "frost" in actualHeatDemand,
            "totalWorkingTime": totalWorkingTime,
            "totalWorkingTimeReadable": totalWorkingTimeReadable,
            "systemPressure": systemPressure,
        }

        consumption = (hs.get("consumption") or {}).get("values") or []
        # The API can return missing/unknown values; ensure we always work with a list
        if not isinstance(consumption, list):
            consumption = []

        def _cons(idx: int, key: str):
            try:
                item = consumption[idx]
            except IndexError:
                return "unknown"
            return item.get(key, "unknown") if isinstance(item, dict) else "unknown"

        if not consumption:
            result.update(
                {
                    "totalConsumptionOutputProduced": consumption,
                    "totalConsumptionEheater": consumption,
                    "totalConsumptionCompressor": consumption,
                }
            )
        else:
            result.update(
                {
                    "totalConsumptionOutputProduced": _cons(0, "outputProduced"),
                    "totalConsumptionEheater": _cons(1, "eheater"),
                    "totalConsumptionCompressor": _cons(2, "compressor"),
                }
            )
        return result


class BoschComSensorDhwWddw2(BoschComSensorBase):
    """BoschComSensorDhw sensor."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorWddw2,
        config_entry: config_entries.ConfigEntry,
        field: str,
    ) -> None:
        """Initialize select entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{field}-sensor",
            icon="mdi:water-boiler",
        )
        # A wddw2 has exactly one circuit, always called dhw1, so the shared
        # "{circuit} temperature" name renders as "dhw1 temperature" and shows
        # an internal id to the user. The K40 sensor above keeps the
        # placeholder, where several circuits do exist.
        self._attr_translation_key = "dhw_wddw2_temperature"
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field + "_sensor"
        self._attr_should_poll = False
        self.field = field

        _LOGGER.debug(
            "Init BoschComSensorDhwWddw2: translation_key=%s, unique_id=%s",
            self._attr_translation_key,
            self._attr_unique_id,
        )

    @property
    def native_value(self):
        """Return numeric setpoint for the current DHW operationMode."""
        for entry in self.coordinator.data.dhw_circuits or []:
            if entry.get("id") == f"/dhwCircuits/{self.field}":
                mode = (entry.get("operationMode") or {}).get("value")
                node = (entry.get("tempLevel") or {}).get(mode) or {}
                unit_str = node.get("unitOfMeasure")
                if unit_str == "F":
                    self._attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
                else:
                    self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
                val = node.get("value")
                try:
                    return float(val)  # -> 45.0
                except (TypeError, ValueError):
                    return None
        return None  # Home Assistant mostra "unknown" se None

    @property
    def extra_state_attributes(self):
        """Keep the other temperatures as attributes, como já tinhas."""
        for entry in self.coordinator.data.dhw_circuits or []:
            if entry.get("id") == f"/dhwCircuits/{self.field}":
                mode = (entry.get("operationMode") or {}).get("value", "unknown")
                result = {"operationMode": mode}
                for item, temp_item in (entry.get("tempLevel") or {}).items():
                    result[item] = (temp_item or {}).get("value", "unknown")
                # sensores adicionais
                result["airBoxTemperature"] = (
                    entry.get("airBoxTemperature") or {}
                ).get("value", "unknown")
                result["inletTemperature"] = (entry.get("inletTemperature") or {}).get(
                    "value", "unknown"
                )
                result["outletTemperature"] = (
                    entry.get("outletTemperature") or {}
                ).get("value", "unknown")
                result["waterFlow"] = (entry.get("waterFlow") or {}).get(
                    "value", "unknown"
                )
                result["nbStarts"] = (entry.get("nbStarts") or {}).get(
                    "value", "unknown"
                )
                return result
        return {}


@dataclass
class DynamicPathResolver:
    """Resolve a nested value by following a path of keys.
    Suporta listas de objetos Bosch com campo 'id' tipo '/dhwCircuits/dhw1/...'
    quando o passo anterior é 'dhw_circuits' e o passo atual é 'dhw1'."""

    path: list[str]

    def _resolve(self, data: dict[str, Any]) -> Any:
        """Walk the path and return the raw node (dict or scalar)."""
        cur: Any = data
        prev_key: Optional[str] = None

        for part in self.path:
            # Se estamos numa lista e o passo anterior era 'dhw_circuits',
            # o 'part' deverá ser 'dhw1', 'dhw2', etc. Fazemos lookup pelo sufixo no 'id'.
            if isinstance(cur, list) and prev_key == "dhw_circuits":
                wanted = part
                matched = None
                for item in cur:
                    if isinstance(item, dict) and item.get("id", "").endswith(
                        "/" + wanted
                    ):
                        matched = item
                        break
                cur = matched
            elif isinstance(cur, dict):
                cur = cur.get(part)
            else:
                return None

            if cur is None:
                return None
            prev_key = part

        return cur

    def get_node(self, data: dict[str, Any]) -> Any:
        """Return the raw resolved node without extracting 'value'."""
        return self._resolve(data)

    def get(self, data: dict[str, Any]) -> Any:
        cur = self._resolve(data)

        # Muitos nós Bosch têm {"value": X, "unitOfMeasure": "..."}
        if isinstance(cur, dict) and "value" in cur:
            return cur.get("value")

        return cur


_UNIT_NORMALISE: dict[str, str] = {
    # Volume flow
    "l/min": "L/min",
    "l/h": "L/h",
    # Volume
    "l": "L",
    # Energy
    "kwh": "kWh",
    "wh": "Wh",
    # Power
    "w": "W",
    "kw": "kW",
    # Pressure
    "bar": "bar",
    # Electrical (EV charger)
    "v": "V",
    "a": "A",
    "hz": "Hz",
}


class BoschComGenericSensor(CoordinatorEntity, SensorEntity):
    """Generic read-only sensor for Bosch HomeCom values."""

    def __init__(
        self,
        coordinator,
        name: str,
        unique_suffix: str,
        path: list[str],
        *,
        unit,
        device_class,
        state_class: Optional[str],
        translation_key: Optional[str] = None,
        entity_category: Optional[str] = None,
        state_key: bool = False,
    ):
        super().__init__(coordinator)
        self._attr_has_entity_name = True
        self._state_key = state_key
        if translation_key:
            self._attr_translation_key = translation_key
        else:
            self._attr_name = name
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"
        self._declared_unit = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._resolver = DynamicPathResolver(path)
        self._attr_device_info = coordinator.device_info
        self._attr_entity_category = (
            EntityCategory(entity_category) if entity_category else None
        )

    def _coordinator_data_as_dict(self) -> dict:
        data = getattr(self.coordinator, "data", {}) or {}
        if hasattr(data, "asdict"):
            return data.asdict()
        if hasattr(data, "__dict__"):
            return data.__dict__
        return data

    @property
    def native_unit_of_measurement(self) -> Optional[str]:
        """Resolve the live unit from the API's unitOfMeasure node, falling
        back to the descriptor-declared unit when the API doesn't expose one.
        """
        node = self._resolver.get_node(self._coordinator_data_as_dict())
        if isinstance(node, dict):
            unit_str = node.get("unitOfMeasure")
            if unit_str:
                if self._attr_device_class != SensorDeviceClass.TEMPERATURE:
                    return _UNIT_NORMALISE.get(unit_str, unit_str)
                if unit_str == "F":
                    return UnitOfTemperature.FAHRENHEIT
                if unit_str == "C":
                    return UnitOfTemperature.CELSIUS
        return self._declared_unit

    @property
    def native_value(self) -> Any:
        value = self._resolver.get(self._coordinator_data_as_dict())
        if self._state_key and isinstance(value, str):
            return api_value_to_state_key(value)
        return value


class BoschComDerivedDeltaTSensor(CoordinatorEntity, SensorEntity):
    """Derived sensor: delta T = outlet - inlet."""

    def __init__(self, coordinator, unique_suffix: str):
        super().__init__(coordinator)
        self._attr_has_entity_name = True
        self._attr_translation_key = "dhw_delta_t"
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"
        self._attr_device_info = coordinator.device_info
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = "measurement"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> Any:
        data = getattr(self.coordinator, "data", {}) or {}
        if hasattr(data, "asdict"):
            data = data.asdict()
        elif hasattr(data, "__dict__"):
            data = data.__dict__

        def _get(path: list[str]):
            cur = data
            prev = None
            for p in path:
                if isinstance(cur, list) and prev == "dhw_circuits":
                    cur = next(
                        (
                            it
                            for it in cur
                            if isinstance(it, dict)
                            and it.get("id", "").endswith("/" + p)
                        ),
                        None,
                    )
                elif isinstance(cur, dict):
                    cur = cur.get(p)
                else:
                    return None
                if cur is None:
                    return None
                prev = p
            if isinstance(cur, dict) and "value" in cur:
                return cur.get("value")
            return cur

        def _get_node(path: list[str]):
            cur = data
            prev = None
            for p in path:
                if isinstance(cur, list) and prev == "dhw_circuits":
                    cur = next(
                        (
                            it
                            for it in cur
                            if isinstance(it, dict)
                            and it.get("id", "").endswith("/" + p)
                        ),
                        None,
                    )
                elif isinstance(cur, dict):
                    cur = cur.get(p)
                else:
                    return None
                if cur is None:
                    return None
                prev = p
            return cur

        inlet = _get(["dhw_circuits", "dhw1", "inletTemperature"])
        outlet = _get(["dhw_circuits", "dhw1", "outletTemperature"])

        outlet_node = _get_node(["dhw_circuits", "dhw1", "outletTemperature"])
        if isinstance(outlet_node, dict):
            unit_str = outlet_node.get("unitOfMeasure")
            if unit_str == "F":
                self._attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
            else:
                self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

        if inlet is None or outlet is None:
            return None
        try:
            return float(outlet) - float(inlet)
        except (TypeError, ValueError):
            return None


class BoschComHeatingActiveBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Binary derived sensor: heating active heuristic."""

    def __init__(
        self,
        coordinator,
        unique_suffix: str,
        *,
        delta_t_threshold: float = 3.0,
    ):
        super().__init__(coordinator)
        self._attr_has_entity_name = True
        self._attr_translation_key = "dhw_heating_active"
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"
        self._attr_device_info = coordinator.device_info
        self._delta_t_threshold = delta_t_threshold
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self) -> bool:
        """Return whether water is flowing and being heated right now."""
        return _wddw2_heating_active(
            _wddw2_dhw1(self.coordinator.data), self._delta_t_threshold
        )


class BoschComSensorIndoorHumidity(BoschComSensorBase):
    """BoschCom indoor humidity sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        field: str,
    ) -> None:
        """Initialize indoor humidity sensor."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{field}",
            icon="mdi:water-percent",
        )
        self._attr_translation_key = "indoor_humidity"
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field
        self._attr_should_poll = False
        self._attr_device_class = SensorDeviceClass.HUMIDITY
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = "%"

    @property
    def state(self):
        """Return indoor humidity value."""
        humidity = self.coordinator.data.indoor_humidity
        if isinstance(humidity, dict):
            return humidity.get("value")
        return humidity


class BoschComSensorFlameIndication(BoschComSensorBase):
    """BoschCom flame indication sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        field: str,
    ) -> None:
        """Initialize flame indication sensor."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{field}",
            icon="mdi:fire",
        )
        self._attr_translation_key = "flame_indication"
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field
        self._attr_should_poll = False

    @property
    def state(self):
        """Return flame indication value."""
        flame = self.coordinator.data.flame_indication
        if isinstance(flame, dict):
            return flame.get("value")
        return flame


class BoschComSensorEnergyHistory(BoschComSensorBase):
    """BoschCom energy history sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        field: str,
    ) -> None:
        """Initialize energy history sensor."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{field}",
            icon="mdi:lightning-bolt",
        )
        self._attr_translation_key = "energy_history"
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field
        self._attr_should_poll = False
        self._attr_state_class = SensorStateClass.TOTAL
        self._attr_native_unit_of_measurement = "kWh"
        # The boiler's gas input in kWh. ENERGY, not GAS: GAS only allows
        # volume units, and the Energy dashboard takes an ENERGY sensor in kWh
        # as a gas source.
        self._attr_device_class = SensorDeviceClass.ENERGY

    @property
    def state(self):
        """Return latest day total gas consumption."""
        energy = self.coordinator.data.energy_history
        if not isinstance(energy, dict):
            return None
        values = energy.get("value")
        if not isinstance(values, list) or not values:
            return None
        latest = values[-1]
        if not isinstance(latest, dict):
            return None
        g_ch = latest.get("gCh", 0) or 0
        g_hw = latest.get("gHw", 0) or 0
        return round(g_ch + g_hw, 2)

    @property
    def last_reset(self) -> datetime | None:
        """Return the start of the latest recorded day."""
        energy = self.coordinator.data.energy_history
        if not isinstance(energy, dict):
            return None
        values = energy.get("value")
        if not isinstance(values, list) or not values:
            return None
        latest = values[-1]
        if not isinstance(latest, dict):
            return None
        date_str = latest.get("d")
        if not date_str:
            return None
        try:
            return datetime.strptime(date_str, "%d-%m-%Y").replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    @property
    def extra_state_attributes(self):
        """Return energy history details as attributes."""
        energy = self.coordinator.data.energy_history
        if not isinstance(energy, dict):
            return {}
        values = energy.get("value")
        if not isinstance(values, list):
            return {}
        return {"history": values}


class BoschComSensorEnergyHistoryHourly(BoschComSensorBase):
    """BoschCom hourly energy history sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        field: str,
    ) -> None:
        """Initialize hourly energy history sensor."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{field}",
        )
        self._attr_translation_key = "energy_history_hourly"
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field
        self._attr_should_poll = False
        self._attr_state_class = SensorStateClass.TOTAL
        self._attr_native_unit_of_measurement = "kWh"
        # The boiler's gas input in kWh. ENERGY, not GAS: GAS only allows
        # volume units, and the Energy dashboard takes an ENERGY sensor in kWh
        # as a gas source.
        self._attr_device_class = SensorDeviceClass.ENERGY

    @property
    def state(self):
        """Return latest hour total gas consumption."""
        energy = self.coordinator.data.hourly_energy_history
        if not isinstance(energy, dict):
            return None
        values = energy.get("value")
        if not isinstance(values, list) or not values:
            return None
        first = values[0]
        if not isinstance(first, dict):
            return None
        entries = first.get("entries")
        if not isinstance(entries, list) or not entries:
            return None
        latest = entries[-1]
        if not isinstance(latest, dict):
            return None
        g_ch = latest.get("gCh", 0) or 0
        g_hw = latest.get("gHw", 0) or 0
        return round(g_ch + g_hw, 2)

    @property
    def last_reset(self) -> datetime | None:
        """Return the start of the latest recorded hour."""
        energy = self.coordinator.data.hourly_energy_history
        if not isinstance(energy, dict):
            return None
        values = energy.get("value")
        if not isinstance(values, list) or not values:
            return None
        first = values[0]
        if not isinstance(first, dict):
            return None
        entries = first.get("entries")
        if not isinstance(entries, list) or not entries:
            return None
        latest = entries[-1]
        if not isinstance(latest, dict):
            return None
        date_str = latest.get("d")
        hour_str = latest.get("h")
        if not date_str or hour_str is None:
            return None
        try:
            datetime_str = f"{date_str} {hour_str}:00:00"
            return datetime.strptime(datetime_str, "%d-%m-%Y %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            return None

    @property
    def extra_state_attributes(self):
        """Return hourly energy history details as attributes."""
        energy = self.coordinator.data.hourly_energy_history
        if not isinstance(energy, dict):
            return {}
        values = energy.get("value")
        if not isinstance(values, list):
            return {}
        entries = []
        for val in values:
            if isinstance(val, dict):
                val_entries = val.get("entries")
                if isinstance(val_entries, list):
                    entries.extend(val_entries)
        return {"history": entries}


# ---- Thermostat device sensors (K40/K30/icom/rrc2) ----


class _ThermostatDeviceSensorBase(CoordinatorEntity, SensorEntity):
    """Base class for thermostat device sensors."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        config_entry: config_entries.ConfigEntry,
        dev_id: str,
        unique_suffix: str,
        icon: str | None = None,
    ) -> None:
        """Initialize thermostat device sensor."""
        super().__init__(coordinator)
        self.config_entry = config_entry
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{dev_id}-{unique_suffix}"
        self._attr_icon = icon
        self._dev_id = dev_id

    def _get_device(self) -> dict | None:
        """Get device ref data."""
        for dev in self.coordinator.data.devices or []:
            if dev.get("id", "").endswith(f"/{self._dev_id}"):
                return dev
        return None

    def _get_property(self, key: str):
        """Get a property value from the device ref."""
        dev = self._get_device()
        if dev is None:
            return None
        return (dev.get(key) or {}).get("value")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Say which zone and heating circuit the room unit belongs to.

        ``zoneId`` and ``assignedHC`` are read with the device but were never
        shown; they are what lets a room unit be matched to its circuit.
        """
        attributes: dict[str, Any] = {}
        zone = self._get_property("zoneId")
        if zone is not None:
            attributes["zone_id"] = zone
        circuit = self._get_property("assignedHC")
        if circuit is not None:
            attributes["heating_circuit"] = circuit
        return attributes


class BoschComThermostatRoomTempSensor(_ThermostatDeviceSensorBase):
    """Thermostat room temperature sensor."""

    def __init__(self, coordinator, config_entry, dev_id) -> None:
        """Initialize room temperature sensor."""
        super().__init__(
            coordinator,
            config_entry,
            dev_id,
            "thermostat_room_temp",
            icon="mdi:thermometer",
        )
        self._attr_translation_key = "thermostat_room_temp"
        self._attr_suggested_object_id = f"{dev_id}_room_temp"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self):
        """Return room temperature."""
        val = self._get_property("roomtemperature")
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                return None
        return None


class BoschComThermostatHumiditySensor(_ThermostatDeviceSensorBase):
    """Thermostat humidity sensor."""

    def __init__(self, coordinator, config_entry, dev_id) -> None:
        """Initialize humidity sensor."""
        super().__init__(
            coordinator,
            config_entry,
            dev_id,
            "thermostat_humidity",
            icon="mdi:water-percent",
        )
        self._attr_translation_key = "thermostat_humidity"
        self._attr_suggested_object_id = f"{dev_id}_humidity"
        self._attr_device_class = SensorDeviceClass.HUMIDITY
        self._attr_native_unit_of_measurement = "%"
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self):
        """Return humidity."""
        val = self._get_property("actualHumidity")
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                return None
        return None


class BoschComThermostatSetpointSensor(_ThermostatDeviceSensorBase):
    """Thermostat room setpoint sensor."""

    def __init__(self, coordinator, config_entry, dev_id) -> None:
        """Initialize setpoint sensor."""
        super().__init__(
            coordinator,
            config_entry,
            dev_id,
            "thermostat_setpoint",
            icon="mdi:thermostat",
        )
        self._attr_translation_key = "thermostat_setpoint"
        self._attr_suggested_object_id = f"{dev_id}_setpoint"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self):
        """Return room setpoint."""
        val = self._get_property("currentRoomSetpoint")
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                return None
        return None


# /devices/{id}/battery is a stringValue, not a percentage.
THERMOSTAT_BATTERY_STATES: dict[str, str] = {
    "BAT_NORMAL": "normal",
    "BAT_LOW": "low",
    "BAT_TOO_LOW": "too_low",
    "BAT_FOTA_FORBIDDEN": "fota_forbidden",
    "NO_BAT": "no_battery",
}


class BoschComThermostatBatterySensor(_ThermostatDeviceSensorBase):
    """Thermostat battery state.

    The gateway reports a battery state (``BAT_NORMAL``, ``BAT_LOW``, ...), not
    a level. Read as a percentage, the sensor stayed unknown on every device.
    """

    def __init__(self, coordinator, config_entry, dev_id) -> None:
        """Initialize battery sensor."""
        super().__init__(
            coordinator,
            config_entry,
            dev_id,
            "thermostat_battery",
            icon="mdi:battery",
        )
        self._attr_translation_key = "thermostat_battery"
        self._attr_suggested_object_id = f"{dev_id}_battery"
        self._attr_device_class = SensorDeviceClass.ENUM
        self._attr_options = list(THERMOSTAT_BATTERY_STATES.values())
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> str | None:
        """Return the battery state, or None for a value we do not know."""
        return THERMOSTAT_BATTERY_STATES.get(self._get_property("battery"))


class BoschComThermostatSignalSensor(_ThermostatDeviceSensorBase):
    """Thermostat signal strength sensor."""

    def __init__(self, coordinator, config_entry, dev_id) -> None:
        """Initialize signal sensor."""
        super().__init__(
            coordinator,
            config_entry,
            dev_id,
            "thermostat_signal",
            icon="mdi:signal",
        )
        self._attr_translation_key = "thermostat_signal"
        self._attr_suggested_object_id = f"{dev_id}_signal"
        self._attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
        self._attr_native_unit_of_measurement = "dBm"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        """Return signal strength."""
        val = self._get_property("signal")
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                return None
        return None


# ---- Commodule (EV Charger) sensors ----


class _CommoduleSensorBase(CoordinatorEntity, SensorEntity):
    """Base class for commodule charge point sensors."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorCommodule,
        config_entry: config_entries.ConfigEntry,
        cp_id: str,
        unique_suffix: str,
        icon: str | None = None,
    ) -> None:
        """Initialize commodule sensor."""
        super().__init__(coordinator)
        self.config_entry = config_entry
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{cp_id}-{unique_suffix}"
        self._attr_icon = icon
        self._cp_id = cp_id

    def _get_cp(self) -> dict | None:
        """Get charge point data."""
        for cp in self.coordinator.data.charge_points or []:
            if cp["id"].split("/")[-1] == self._cp_id:
                return cp
        return None

    def _get_telemetry(self) -> dict:
        """Get telemetry data for charge point."""
        cp = self._get_cp()
        if cp is None:
            return {}
        raw = cp.get("telemetry") or {}
        telemetry = raw.get("values", raw)
        if not isinstance(telemetry, dict):
            return {}
        return telemetry


class BoschComCommoduleStateSensor(_CommoduleSensorBase):
    """Commodule wallbox state sensor."""

    _WB_STATE_OPTIONS = [
        "available",
        "authenticated",
        "preparing",
        "locked",
        "charging",
        "suspendedev",
        "suspendedevse",
        "init",
        "faulted",
        "limited",
        "phaseswitch",
    ]

    def __init__(self, coordinator, config_entry, cp_id) -> None:
        """Initialize state sensor."""
        super().__init__(
            coordinator, config_entry, cp_id, "wb_state", icon="mdi:ev-station"
        )
        self._attr_translation_key = "wb_state"
        self._attr_suggested_object_id = f"{cp_id}_state"
        self._attr_device_class = SensorDeviceClass.ENUM
        self._attr_options = self._WB_STATE_OPTIONS

    @property
    def state(self):
        """Return wallbox state."""
        telemetry = self._get_telemetry()
        raw = telemetry.get("wbState")
        if raw is None:
            return None
        key = raw.lower()
        if key in self._WB_STATE_OPTIONS:
            return key
        return None


class BoschComCommodulePowerSensor(_CommoduleSensorBase):
    """Commodule actual power sensor."""

    def __init__(self, coordinator, config_entry, cp_id) -> None:
        """Initialize power sensor."""
        super().__init__(coordinator, config_entry, cp_id, "wb_power")
        self._attr_translation_key = "wb_power"
        self._attr_suggested_object_id = f"{cp_id}_power"
        self._attr_device_class = SensorDeviceClass.POWER
        self._attr_native_unit_of_measurement = "W"
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self):
        """Return actual power."""
        telemetry = self._get_telemetry()
        val = telemetry.get("actualPower")
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                return None
        return None


class BoschComCommoduleEnergySensor(_CommoduleSensorBase):
    """Commodule total energy sensor."""

    def __init__(self, coordinator, config_entry, cp_id) -> None:
        """Initialize energy sensor."""
        super().__init__(coordinator, config_entry, cp_id, "wb_energy_total")
        self._attr_translation_key = "wb_energy_total"
        self._attr_suggested_object_id = f"{cp_id}_energy_total"
        self._attr_device_class = SensorDeviceClass.ENERGY
        self._attr_native_unit_of_measurement = "kWh"
        self._attr_state_class = SensorStateClass.TOTAL_INCREASING

    @property
    def native_value(self):
        """Return total energy."""
        telemetry = self._get_telemetry()
        val = telemetry.get("energyTotal")
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                return None
        return None


class BoschComCommoduleTempSensor(_CommoduleSensorBase):
    """Commodule temperature sensor."""

    def __init__(self, coordinator, config_entry, cp_id) -> None:
        """Initialize temperature sensor."""
        super().__init__(coordinator, config_entry, cp_id, "wb_temperature")
        self._attr_translation_key = "wb_temperature"
        self._attr_suggested_object_id = f"{cp_id}_temperature"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self):
        """Return temperature."""
        telemetry = self._get_telemetry()
        val = telemetry.get("temp")
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                return None
        return None


class BoschComCommodulePhasesSensor(_CommoduleSensorBase):
    """Commodule phases sensor."""

    def __init__(self, coordinator, config_entry, cp_id) -> None:
        """Initialize phases sensor."""
        super().__init__(
            coordinator, config_entry, cp_id, "wb_phases", icon="mdi:sine-wave"
        )
        self._attr_translation_key = "wb_phases"
        self._attr_suggested_object_id = f"{cp_id}_phases"

    @property
    def state(self):
        """Return number of phases."""
        telemetry = self._get_telemetry()
        return telemetry.get("phases")


class BoschComCommodulePhaseSensor(_CommoduleSensorBase):
    """Commodule per-phase sensor (voltage/current)."""

    def __init__(self, coordinator, config_entry, cp_id, phase_key) -> None:
        """Initialize per-phase sensor."""
        super().__init__(
            coordinator,
            config_entry,
            cp_id,
            f"wb_phase_{phase_key}",
            icon="mdi:sine-wave",
        )
        self._attr_translation_key = "wb_phase_sensor"
        self._attr_suggested_object_id = f"{cp_id}_{phase_key}"
        self._phase_key = phase_key

    @property
    def state(self):
        """Return phase value."""
        telemetry = self._get_telemetry()
        sensor_data = telemetry.get("sensor") or {}
        phase = sensor_data.get(self._phase_key)
        if isinstance(phase, dict):
            return phase.get("value")
        return phase

    @property
    def extra_state_attributes(self):
        """Return phase details."""
        telemetry = self._get_telemetry()
        sensor_data = telemetry.get("sensor") or {}
        phase = sensor_data.get(self._phase_key)
        if isinstance(phase, dict):
            return {k: v for k, v in phase.items() if k != "value"}
        return {}


class BoschComCommoduleChargelogSensor(_CommoduleSensorBase):
    """Commodule charge log sensor."""

    def __init__(self, coordinator, config_entry, cp_id) -> None:
        """Initialize chargelog sensor."""
        super().__init__(
            coordinator, config_entry, cp_id, "wb_chargelog", icon="mdi:history"
        )
        self._attr_translation_key = "wb_chargelog"
        self._attr_suggested_object_id = f"{cp_id}_chargelog"
        self._attr_device_class = SensorDeviceClass.TIMESTAMP

    def _get_sessions(self):
        """Get charge sessions list (newest first)."""
        cp = self._get_cp()
        if cp is None:
            return []
        chargelog = cp.get("chargelog")
        if isinstance(chargelog, list):
            return chargelog
        if isinstance(chargelog, dict):
            sessions = chargelog.get("sessions") or chargelog.get("values") or []
            if isinstance(sessions, list):
                return sessions
        return []

    @property
    def native_value(self):
        """Return start timestamp of the last charge session.

        Using the session begin time as the state guarantees a state change
        whenever a new session is logged, even if two consecutive sessions
        deliver the same amount of energy.
        """
        sessions = self._get_sessions()
        if not sessions:
            return None
        last = sessions[0]
        if not isinstance(last, dict):
            return None
        begin = last.get("begin")
        if not begin:
            return None
        try:
            return datetime.fromisoformat(begin)
        except (ValueError, TypeError):
            return None

    @property
    def extra_state_attributes(self):
        """Return last session details as flat attributes."""
        sessions = self._get_sessions()
        if not sessions:
            return {}
        last = sessions[0]
        if not isinstance(last, dict):
            return {}
        attrs = {}
        energy = last.get("energy")
        if energy is not None:
            try:
                attrs["energy"] = float(energy)
            except (ValueError, TypeError):
                attrs["energy"] = None
        attrs["begin"] = last.get("begin")
        attrs["end"] = last.get("end")
        attrs["plugged"] = last.get("plugged")
        attrs["unplugged"] = last.get("unplugged")
        attrs["session_duration"] = last.get("sessionDuration")
        attrs["charging_duration"] = last.get("chargingDuration")
        cost = last.get("cost")
        if isinstance(cost, dict):
            attrs["cost_total"] = cost.get("total")
            attrs["cost_unit"] = cost.get("unit")
            attrs["cost_currency"] = cost.get("currency")
        meter = last.get("meter")
        if isinstance(meter, dict):
            attrs["meter_begin"] = meter.get("posBegin")
            attrs["meter_end"] = meter.get("posEnd")
        solar = last.get("solar")
        if isinstance(solar, dict):
            attrs["solar_energy"] = solar.get("solarEnergy")
            attrs["grid_energy"] = solar.get("gridEnergy")
            attrs["solar_saving"] = solar.get("solarSaving")
        auth = last.get("authentication")
        if isinstance(auth, dict):
            attrs["auth_source"] = auth.get("source")
            attrs["auth_label"] = auth.get("label")
        attrs["session_count"] = len(sessions)
        return attrs


# ---- RRC2 sensors -----------------------------------------------------------


class BoschComRrc2Sensor(CoordinatorEntity, SensorEntity):
    """Read-only sensor for one field of an RRC2 circuit, system or gateway block."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorRrc2,
        *,
        scope: str,
        circuit_id: str | None,
        field: str,
        name_suffix: str,
        unique_suffix: str,
        device_class: SensorDeviceClass | None = None,
        state_class: SensorStateClass | None = None,
        unit: str | None = None,
        icon: str | None = None,
        diagnostic: bool = False,
        translation_key: str | None = None,
        hide_markers: bool = False,
    ) -> None:
        """Initialize one RRC2 sensor.

        With ``translation_key`` the entity takes its name from the translations
        instead of ``name_suffix``. With ``hide_markers`` a value the payload
        declares as a named state (e.g. ``{"invalid": 255}``) is no reading.
        """
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"
        if translation_key is not None:
            self._attr_translation_key = translation_key
        else:
            self._attr_name = name_suffix
        self._hide_markers = hide_markers
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_native_unit_of_measurement = unit
        if icon:
            self._attr_icon = icon
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._scope = scope
        self._circuit_id = circuit_id
        self._field = field

    def _find_circuit(self, refs: list) -> dict | None:
        if refs is None:
            return None
        suffix = f"/{self._circuit_id}"
        for ref in refs:
            if ref.get("id", "").endswith(suffix):
                return ref
        return None

    def _read_value(self) -> Any:
        data = self.coordinator.data
        if not data:
            return None

        node: dict | None = None
        if self._scope == "zone":
            ref = self._find_circuit(data.zones or [])
            node = (ref or {}).get(self._field)
        elif self._scope == "hc":
            ref = self._find_circuit(data.heating_circuits or [])
            node = (ref or {}).get(self._field)
        elif self._scope == "dhw":
            ref = self._find_circuit(data.dhw_circuits or [])
            node = (ref or {}).get(self._field)
        elif self._scope == "heat_sources":
            node = (data.heat_sources or {}).get(self._field)
        elif self._scope == "system":
            if self._field == "outdoor_temp":
                node = data.outdoor_temp
            elif self._field == "indoor_humidity":
                node = data.indoor_humidity
        elif self._scope == "gateway":
            node = (data.gateway_info or {}).get(self._field)

        if not isinstance(node, dict):
            return None
        value = node.get("value")
        if self._hide_markers and value in _state_values(node.get("state")):
            return None
        return value

    @property
    def native_value(self) -> Any:
        """Return sensor value."""
        return self._read_value()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """On the gateway sensor, the rest of gateway_info the app shows."""
        if self._scope != "gateway":
            return {}
        data = self.coordinator.data
        info = (getattr(data, "gateway_info", None) if data else None) or {}
        attributes: dict[str, Any] = {}
        for key, name in (("uuid", "uuid"), ("time", "time"), ("timezone", "timezone")):
            node = info.get(key)
            if isinstance(node, dict) and node.get("value") is not None:
                attributes[name] = node["value"]
        return attributes


def _redacted_snapshot(obj: Any) -> Any:
    """Return coordinator data for the debug log, redacted like diagnostics.

    Debug logs end up pasted into public issues just like a diagnostics dump.
    A Matter device's shadow and topics/info carry its pairing secrets, MAC,
    SSID and serials, and its serial is its identity on Bosch's backend, so
    the same fields are redacted and the serial is masked.
    """
    if hasattr(obj, "asdict"):
        snapshot = obj.asdict()
    elif hasattr(obj, "__dict__"):
        snapshot = dict(obj.__dict__)
    else:
        snapshot = obj
    if isinstance(snapshot, dict):
        device = snapshot.get("device")
        if isinstance(device, dict) and device.get("deviceType") in BACON_DEVICE_TYPES:
            snapshot = {
                **snapshot,
                "device": {
                    **device,
                    "deviceId": _mask_serial(str(device.get("deviceId", ""))),
                },
            }
    return async_redact_data(snapshot, TO_REDACT_RAW)


def _rrc2_pressure_candidate(
    coordinator: BoschComModuleCoordinatorRrc2,
) -> _PendingSensor:
    """Return the boiler water pressure sensor as a pending candidate (#230)."""

    def has_pressure() -> bool:
        data = coordinator.data
        node = (getattr(data, "heat_sources", None) or {}).get("systemPressure")
        return isinstance(node, dict) and node.get("value") is not None

    return (
        has_pressure,
        partial(
            BoschComRrc2Sensor,
            coordinator,
            scope="heat_sources",
            circuit_id=None,
            field="systemPressure",
            name_suffix="hs_system_pressure",
            unique_suffix="hs-system-pressure",
            device_class=SensorDeviceClass.PRESSURE,
            state_class=SensorStateClass.MEASUREMENT,
            unit=UnitOfPressure.BAR,
            translation_key="system_pressure",
            # A failed pressure sensor reports a marker such as 255, which
            # must not read as 255 bar (#222).
            hide_markers=True,
        ),
    )


def _rrc2_energy_candidates(
    coordinator: BoschComModuleCoordinatorRrc2,
    config_entry: config_entries.ConfigEntry,
) -> list[_PendingSensor]:
    """Return the daily and hourly gas sensors as pending candidates (#242).

    The same entities as a K40's, with the same unique ids, so the ones an
    RRC2 had before it got its own client come back with their history.
    Created once the gateway serves the history: not every one does.
    """

    def served(field: str) -> Callable[[], bool]:
        def has_history() -> bool:
            node = getattr(coordinator.data, field, None)
            return isinstance(node, dict) and bool(node.get("value"))

        return has_history

    return [
        (
            served("energy_history"),
            partial(
                BoschComSensorEnergyHistory,
                coordinator,
                config_entry,
                field="energy_history",
            ),
        ),
        (
            served("hourly_energy_history"),
            partial(
                BoschComSensorEnergyHistoryHourly,
                coordinator,
                config_entry,
                field="energy_history_hourly",
            ),
        ),
    ]


def _build_rrc2_sensors(
    coordinator: BoschComModuleCoordinatorRrc2,
    config_entry: config_entries.ConfigEntry,
) -> list[SensorEntity]:
    """Build the standard RRC2 sensor set for one device."""
    entities: list[SensorEntity] = []

    for ref in coordinator.data.zones or []:
        zone_id = ref["id"].split("/")[-1]
        entities.append(
            BoschComRrc2Sensor(
                coordinator,
                scope="zone",
                circuit_id=zone_id,
                field="temperatureActual",
                name_suffix=f"{zone_id}_temperature_actual",
                unique_suffix=f"{zone_id}-temperature-actual",
                device_class=SensorDeviceClass.TEMPERATURE,
                state_class=SensorStateClass.MEASUREMENT,
                unit=UnitOfTemperature.CELSIUS,
            )
        )
        entities.append(
            BoschComRrc2Sensor(
                coordinator,
                scope="zone",
                circuit_id=zone_id,
                field="temperatureHeatingSetpoint",
                name_suffix=f"{zone_id}_heating_setpoint",
                unique_suffix=f"{zone_id}-heating-setpoint",
                device_class=SensorDeviceClass.TEMPERATURE,
                state_class=SensorStateClass.MEASUREMENT,
                unit=UnitOfTemperature.CELSIUS,
                diagnostic=True,
            )
        )

    for ref in coordinator.data.heating_circuits or []:
        hc_id = ref["id"].split("/")[-1]
        entities.append(
            BoschComRrc2Sensor(
                coordinator,
                scope="hc",
                circuit_id=hc_id,
                field="supplyTemperatureSetpoint",
                name_suffix=f"{hc_id}_supply_temperature_setpoint",
                unique_suffix=f"{hc_id}-supply-temperature-setpoint",
                device_class=SensorDeviceClass.TEMPERATURE,
                state_class=SensorStateClass.MEASUREMENT,
                unit=UnitOfTemperature.CELSIUS,
            )
        )
        entities.append(
            BoschComRrc2Sensor(
                coordinator,
                scope="hc",
                circuit_id=hc_id,
                field="operatingSeason",
                name_suffix=f"{hc_id}_operating_season",
                unique_suffix=f"{hc_id}-operating-season",
                diagnostic=True,
            )
        )

    for ref in coordinator.data.dhw_circuits or []:
        dhw_id = ref["id"].split("/")[-1]
        entities.append(
            BoschComRrc2Sensor(
                coordinator,
                scope="dhw",
                circuit_id=dhw_id,
                field="actualTemp",
                name_suffix=f"{dhw_id}_actual_temp",
                unique_suffix=f"{dhw_id}-actual-temp",
                device_class=SensorDeviceClass.TEMPERATURE,
                state_class=SensorStateClass.MEASUREMENT,
                unit=UnitOfTemperature.CELSIUS,
            )
        )
        entities.append(
            BoschComRrc2Sensor(
                coordinator,
                scope="dhw",
                circuit_id=dhw_id,
                field="state",
                name_suffix=f"{dhw_id}_state",
                unique_suffix=f"{dhw_id}-state",
                diagnostic=True,
            )
        )
        entities.append(
            BoschComRrc2Sensor(
                coordinator,
                scope="dhw",
                circuit_id=dhw_id,
                field="hotWaterSystem",
                name_suffix=f"{dhw_id}_hot_water_system",
                unique_suffix=f"{dhw_id}-hot-water-system",
                diagnostic=True,
            )
        )
        entities.append(
            BoschComRrc2Sensor(
                coordinator,
                scope="dhw",
                circuit_id=dhw_id,
                field="thermalDisinfectLastResult",
                name_suffix=f"{dhw_id}_thermal_disinfect_last_result",
                unique_suffix=f"{dhw_id}-thermal-disinfect-last-result",
                diagnostic=True,
            )
        )

    entities.extend(
        [
            BoschComRrc2Sensor(
                coordinator,
                scope="heat_sources",
                circuit_id=None,
                field="supplyTemperature",
                name_suffix="hs_supply_temperature",
                unique_suffix="hs-supply-temperature",
                device_class=SensorDeviceClass.TEMPERATURE,
                state_class=SensorStateClass.MEASUREMENT,
                unit=UnitOfTemperature.CELSIUS,
            ),
            BoschComRrc2Sensor(
                coordinator,
                scope="heat_sources",
                circuit_id=None,
                field="returnTemperature",
                name_suffix="hs_return_temperature",
                unique_suffix="hs-return-temperature",
                device_class=SensorDeviceClass.TEMPERATURE,
                state_class=SensorStateClass.MEASUREMENT,
                unit=UnitOfTemperature.CELSIUS,
            ),
            BoschComRrc2Sensor(
                coordinator,
                scope="heat_sources",
                circuit_id=None,
                field="modulation",
                name_suffix="hs_modulation",
                unique_suffix="hs-modulation",
                state_class=SensorStateClass.MEASUREMENT,
                unit="%",
            ),
            BoschComRrc2Sensor(
                coordinator,
                scope="heat_sources",
                circuit_id=None,
                field="flameIndication",
                name_suffix="hs_flame_indication",
                unique_suffix="hs-flame-indication",
                icon="mdi:fire",
                diagnostic=True,
            ),
            BoschComRrc2Sensor(
                coordinator,
                scope="heat_sources",
                circuit_id=None,
                field="type",
                name_suffix="hs_type",
                unique_suffix="hs-type",
                diagnostic=True,
            ),
        ]
    )

    entities.append(
        BoschComRrc2Sensor(
            coordinator,
            scope="system",
            circuit_id=None,
            field="outdoor_temp",
            name_suffix="outdoor_temperature",
            unique_suffix="outdoor-temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            unit=UnitOfTemperature.CELSIUS,
        )
    )
    if coordinator.data.indoor_humidity:
        entities.append(
            BoschComRrc2Sensor(
                coordinator,
                scope="system",
                circuit_id=None,
                field="indoor_humidity",
                name_suffix="indoor_humidity",
                unique_suffix="indoor-humidity",
                device_class=SensorDeviceClass.HUMIDITY,
                state_class=SensorStateClass.MEASUREMENT,
                unit="%",
            )
        )

    entities.append(
        BoschComRrc2Sensor(
            coordinator,
            scope="gateway",
            circuit_id=None,
            field="wifiRssi",
            name_suffix="wifi_rssi",
            unique_suffix="wifi-rssi",
            device_class=SensorDeviceClass.SIGNAL_STRENGTH,
            state_class=SensorStateClass.MEASUREMENT,
            unit="dBm",
            diagnostic=True,
        )
    )

    for dev in coordinator.data.devices or []:
        dev_id = dev["id"].split("/")[-1]
        if dev.get("roomtemperature"):
            entities.append(
                BoschComThermostatRoomTempSensor(coordinator, config_entry, dev_id)
            )
        if dev.get("actualHumidity"):
            entities.append(
                BoschComThermostatHumiditySensor(coordinator, config_entry, dev_id)
            )
        if dev.get("currentRoomSetpoint"):
            entities.append(
                BoschComThermostatSetpointSensor(coordinator, config_entry, dev_id)
            )
        if dev.get("battery"):
            entities.append(
                BoschComThermostatBatterySensor(coordinator, config_entry, dev_id)
            )
        if dev.get("signal"):
            entities.append(
                BoschComThermostatSignalSensor(coordinator, config_entry, dev_id)
            )

    return entities


# ---- ICOM extra diagnostic sensors -----------------------------------------


class BoschComIcomExtraSensor(CoordinatorEntity, SensorEntity):
    """Diagnostic sensor for an icom top-level or heat-sources field."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorIcom,
        *,
        attr: str,
        sub_key: str | None,
        name_suffix: str,
        unique_suffix: str,
        device_class: SensorDeviceClass | None = None,
        state_class: SensorStateClass | None = None,
        unit: str | None = None,
        diagnostic: bool = True,
        icon: str | None = None,
        value_divisor: float = 1.0,
    ) -> None:
        """Initialize an icom extra sensor.

        Args:
            coordinator:   The icom coordinator supplying ``BHCDeviceIcom`` data.
            attr:          Top-level ``BHCDeviceIcom`` field name to read from
                           (e.g. ``"heat_sources"`` or ``"health_status"``).
            sub_key:       Optional key to look up inside the field dict. Used
                           to reach nested heat-source entries such as
                           ``"returnTemperature"`` or ``"modulation"``.
            name_suffix:   Human-readable entity name shown in the UI.
            unique_suffix: Suffix appended to the coordinator unique ID to
                           form this entity's ``unique_id``.
            device_class:  HA sensor device class (temperature, energy, …).
            state_class:   HA state class (measurement, total_increasing, …).
            unit:          Native unit of measurement.
            diagnostic:    When ``True`` the entity is placed in the
                           ``DIAGNOSTIC`` category. Defaults to ``True``.
            icon:          Optional MDI icon override.
            value_divisor: Divide the raw API value by this factor before
                           returning it. Use ``3600`` to convert seconds to
                           hours (e.g. ``workingTime/totalSystem``).
        """
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"
        self._attr_name = name_suffix
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_native_unit_of_measurement = unit
        if icon:
            self._attr_icon = icon
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        # _attr_path stores the BHCDeviceIcom field name, not an HA attribute.
        self._attr_path = attr
        self._sub_key = sub_key
        self._value_divisor = value_divisor

    @property
    def native_value(self) -> Any:
        """Return the sensor value, applying value_divisor when set."""
        data = self.coordinator.data
        if data is None:
            return None
        node = getattr(data, self._attr_path, None)
        if self._sub_key is not None:
            if not isinstance(node, dict):
                return None
            node = node.get(self._sub_key)
        if not isinstance(node, dict):
            return None
        value = node.get("value")
        if self._value_divisor != 1.0 and value is not None:
            try:
                return round(float(value) / self._value_divisor, 2)
            except (ValueError, TypeError):
                _LOGGER.debug(
                    "Could not apply divisor %s to value %r for %s",
                    self._value_divisor,
                    value,
                    self.unique_id,
                )
                return value
        return value


class BoschComIcomDhwFieldSensor(CoordinatorEntity, SensorEntity):
    """Sensor for a single field inside a specific icom DHW circuit reference.

    Unlike ``BoschComIcomExtraSensor`` (which reads top-level or heat-source
    dict fields), this class handles ``dhw_circuits``, which is a list.  It
    locates the correct circuit by ``dhw_id`` and returns the ``{"value": …}``
    contained in ``field``.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorIcom,
        *,
        dhw_id: str,
        field: str,
        name_suffix: str,
        unique_suffix: str,
        device_class: SensorDeviceClass | None = None,
        state_class: SensorStateClass | None = None,
        unit: str | None = None,
        diagnostic: bool = False,
        icon: str | None = None,
    ) -> None:
        """Initialize a DHW circuit field sensor.

        Args:
            coordinator:   The icom coordinator supplying ``BHCDeviceIcom`` data.
            dhw_id:        DHW circuit identifier (e.g. ``"dhw1"``).
            field:         Key to read from the circuit reference dict
                           (e.g. ``"currentSetpoint"``).
            name_suffix:   Human-readable entity name shown in the UI.
            unique_suffix: Suffix appended to the coordinator unique ID.
            device_class:  HA sensor device class.
            state_class:   HA state class.
            unit:          Native unit of measurement.
            diagnostic:    When ``True`` the entity is placed in DIAGNOSTIC
                           category.
            icon:          Optional MDI icon override.
        """
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"
        self._attr_name = name_suffix
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_native_unit_of_measurement = unit
        if icon:
            self._attr_icon = icon
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._dhw_id = dhw_id
        self._field = field

    def _get_value(self) -> Any:
        """Return the field value for the configured DHW circuit, or None."""
        for ref in self.coordinator.data.dhw_circuits or []:
            if ref.get("id", "").split("/")[-1] == self._dhw_id:
                node = ref.get(self._field)
                if isinstance(node, dict):
                    return node.get("value")
        return None

    @property
    def native_value(self) -> Any:
        """Return the sensor value."""
        return self._get_value()

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_native_value = self._get_value()
        self.async_write_ha_state()


def _build_icom_extra_sensors(
    coordinator: BoschComModuleCoordinatorIcom,
) -> list[SensorEntity]:
    """Build icom-only diagnostic sensors that don't fit the K40 entities."""
    entities: list[SensorEntity] = []

    data = coordinator.data
    if data is None:
        return entities

    if isinstance(data.health_status, dict) and "value" in data.health_status:
        entities.append(
            BoschComIcomExtraSensor(
                coordinator,
                attr="health_status",
                sub_key=None,
                name_suffix="health_status",
                unique_suffix="health-status",
                icon="mdi:heart-pulse",
            )
        )
    if isinstance(data.brand, dict) and data.brand.get("value") is not None:
        entities.append(
            BoschComIcomExtraSensor(
                coordinator,
                attr="brand",
                sub_key=None,
                name_suffix="brand",
                unique_suffix="brand",
                icon="mdi:tag",
            )
        )
    system_bus = getattr(data, "system_bus", None)
    if isinstance(system_bus, dict) and system_bus.get("value") is not None:
        # The app supports EMS2_0 only and refuses CAN/EMS1_0 gateways, so
        # this says why an icom behaves oddly before anyone reads a log.
        entities.append(
            BoschComIcomExtraSensor(
                coordinator,
                attr="system_bus",
                sub_key=None,
                name_suffix="system_bus",
                unique_suffix="system-bus",
                icon="mdi:lan",
            )
        )

    hs = data.heat_sources or {}
    if isinstance(hs.get("returnTemperature"), dict):
        entities.append(
            BoschComIcomExtraSensor(
                coordinator,
                attr="heat_sources",
                sub_key="returnTemperature",
                name_suffix="hs_return_temperature",
                unique_suffix="hs-return-temperature",
                device_class=SensorDeviceClass.TEMPERATURE,
                state_class=SensorStateClass.MEASUREMENT,
                unit=UnitOfTemperature.CELSIUS,
                diagnostic=False,
            )
        )
    if isinstance(hs.get("numberOfStarts"), dict):
        entities.append(
            BoschComIcomExtraSensor(
                coordinator,
                attr="heat_sources",
                sub_key="numberOfStarts",
                name_suffix="hs_number_of_starts",
                unique_suffix="hs-number-of-starts",
                state_class=SensorStateClass.TOTAL_INCREASING,
            )
        )
    if (
        isinstance(hs.get("supplyTemperature"), dict)
        and "value" in hs["supplyTemperature"]
    ):
        entities.append(
            BoschComIcomExtraSensor(
                coordinator,
                attr="heat_sources",
                sub_key="supplyTemperature",
                name_suffix="hs_supply_temperature",
                unique_suffix="hs-supply-temperature",
                device_class=SensorDeviceClass.TEMPERATURE,
                state_class=SensorStateClass.MEASUREMENT,
                unit=UnitOfTemperature.CELSIUS,
                diagnostic=False,
            )
        )
    if isinstance(hs.get("modulation"), dict) and "value" in hs["modulation"]:
        entities.append(
            BoschComIcomExtraSensor(
                coordinator,
                attr="heat_sources",
                sub_key="modulation",
                name_suffix="hs_modulation",
                unique_suffix="hs-modulation",
                state_class=SensorStateClass.MEASUREMENT,
                unit=PERCENTAGE,
                diagnostic=False,
                icon="mdi:sine-wave",
            )
        )
    if (
        isinstance(hs.get("totalConsumption"), dict)
        and "value" in hs["totalConsumption"]
    ):
        entities.append(
            BoschComIcomExtraSensor(
                coordinator,
                attr="heat_sources",
                sub_key="totalConsumption",
                name_suffix="hs_total_consumption",
                unique_suffix="hs-total-consumption",
                device_class=SensorDeviceClass.ENERGY,
                state_class=SensorStateClass.TOTAL_INCREASING,
                unit=UnitOfEnergy.KILO_WATT_HOUR,
                diagnostic=False,
            )
        )
    if isinstance(hs.get("workingTime"), dict) and "value" in hs["workingTime"]:
        entities.append(
            BoschComIcomExtraSensor(
                coordinator,
                attr="heat_sources",
                sub_key="workingTime",
                name_suffix="hs_working_time",
                unique_suffix="hs-working-time",
                device_class=SensorDeviceClass.DURATION,
                state_class=SensorStateClass.TOTAL_INCREASING,
                unit=UnitOfTime.HOURS,
                diagnostic=False,
                icon="mdi:timer-outline",
                value_divisor=3600,
            )
        )
    if isinstance(hs.get("systemPressure"), dict) and "value" in hs["systemPressure"]:
        entities.append(
            BoschComIcomExtraSensor(
                coordinator,
                attr="heat_sources",
                sub_key="systemPressure",
                name_suffix="hs_system_pressure",
                unique_suffix="hs-system-pressure",
                device_class=SensorDeviceClass.PRESSURE,
                state_class=SensorStateClass.MEASUREMENT,
                unit=UnitOfPressure.BAR,
                diagnostic=False,
            )
        )
    if (
        isinstance(hs.get("actualHeatDemand"), dict)
        and "value" in hs["actualHeatDemand"]
    ):
        entities.append(
            BoschComIcomExtraSensor(
                coordinator,
                attr="heat_sources",
                sub_key="actualHeatDemand",
                name_suffix="hs_heat_demand",
                unique_suffix="hs-heat-demand",
                state_class=SensorStateClass.MEASUREMENT,
                unit=PERCENTAGE,
                diagnostic=False,
                icon="mdi:thermometer-chevron-up",
            )
        )
    if isinstance(hs.get("outdoorTemp"), dict) and "value" in hs["outdoorTemp"]:
        entities.append(
            BoschComIcomExtraSensor(
                coordinator,
                attr="heat_sources",
                sub_key="outdoorTemp",
                name_suffix="outdoor_temperature",
                unique_suffix="outdoor-temperature",
                device_class=SensorDeviceClass.TEMPERATURE,
                state_class=SensorStateClass.MEASUREMENT,
                unit=UnitOfTemperature.CELSIUS,
                diagnostic=False,
            )
        )

    # DHW currentSetpoint — needed to detect when the DHW circuit is being
    # heated (actual temp below setpoint).  The library fetches singleCharge
    # Setpoint only; the coordinator augments each DHW ref with this field.
    for ref in data.dhw_circuits or []:
        dhw_id = ref.get("id", "").split("/")[-1]
        if not dhw_id:
            continue
        if isinstance(ref.get("currentSetpoint"), dict) and "value" in ref.get(
            "currentSetpoint", {}
        ):
            entities.append(
                BoschComIcomDhwFieldSensor(
                    coordinator,
                    dhw_id=dhw_id,
                    field="currentSetpoint",
                    name_suffix=f"{dhw_id}_current_setpoint",
                    unique_suffix=f"{dhw_id}-current-setpoint",
                    device_class=SensorDeviceClass.TEMPERATURE,
                    state_class=SensorStateClass.MEASUREMENT,
                    unit=UnitOfTemperature.CELSIUS,
                    icon="mdi:thermometer-water",
                )
            )

    return entities


# ---- WDDW2 heating heuristic, shared by the binary and the power sensor ----

# Outlet warmer than inlet by at least this much, with water flowing, counts
# as heating. Shared so the power sensor cannot drift from the binary sensor.
WDDW2_HEATING_DELTA_T: Final = 3.0


def _wddw2_dhw1(data: Any) -> dict | None:
    """Return the /dhwCircuits/dhw1 circuit of a wddw2 payload, if present."""
    for circuit in getattr(data, "dhw_circuits", None) or []:
        if isinstance(circuit, dict) and circuit.get("id") == "/dhwCircuits/dhw1":
            return circuit
    return None


def _wddw2_number(node: Any) -> float | None:
    """Return a node's value as a float, or None when it has none."""
    raw = node.get("value") if isinstance(node, dict) else node
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _wddw2_heating_active(dhw: dict | None, delta_t_threshold: float) -> bool:
    """Return whether the circuit shows water flowing and warming up."""
    if not isinstance(dhw, dict):
        return False
    flow = _wddw2_number(dhw.get("waterFlow"))
    inlet = _wddw2_number(dhw.get("inletTemperature"))
    outlet = _wddw2_number(dhw.get("outletTemperature"))
    if flow is None or inlet is None or outlet is None:
        return False
    return flow > 0 and outlet - inlet >= delta_t_threshold


# ---- WDDW2 optional sensors (#220) -----------------------------------------


class BoschComWddw2HeatingActivePowerSensor(CoordinatorEntity, SensorEntity):
    """The heat source's power percentage, but only while heating water.

    The plain power percentage averages idle time into its statistics; this
    one is unknown unless the same coordinator snapshot shows water flowing
    and warming, so its long-term mean describes the heating runs.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:fire"

    def __init__(self, coordinator: BoschComModuleCoordinatorWddw2) -> None:
        """Initialize the conditional power sensor."""
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-heating-active-power"
        self._attr_translation_key = "heating_active_power"
        self._attr_suggested_object_id = "heating_active_power"

    @property
    def native_value(self) -> float | None:
        """Return the power percentage while heating, otherwise None."""
        data = self.coordinator.data
        if data is None or not _wddw2_heating_active(
            _wddw2_dhw1(data), WDDW2_HEATING_DELTA_T
        ):
            return None
        percentage = _wddw2_number(
            (getattr(data, "heat_sources", None) or {}).get("powerPercentage")
        )
        if percentage is None:
            return None
        return percentage if 0 < percentage <= 100 else None


class BoschComWddw2WaterTodaySensor(CoordinatorEntity, SensorEntity):
    """Today's DHW water consumption in litres, as the app reports it.

    Summed from the hourly buckets of today's water recording (see
    coordinator._fetch_recordings). It grows through the day and the
    coordinator drops it at midnight, which is the ``total_increasing``
    reset; a failed fetch keeps the last value, so no false reset is logged.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.WATER
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfVolume.LITERS
    _attr_icon = "mdi:water"

    def __init__(self, coordinator: BoschComModuleCoordinatorWddw2) -> None:
        """Initialize the daily consumption sensor."""
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-dhw-water-today"
        self._attr_translation_key = "dhw_water_consumption_today"
        self._attr_suggested_object_id = "dhw_water_consumption_today"

    @property
    def native_value(self) -> float | None:
        """Return today's litres so far, None before today's first read."""
        return self.coordinator.recordings.get(WDDW2_WATER_TODAY_KEY)


class BoschComWddw2HealthStatusSensor(CoordinatorEntity, SensorEntity):
    """Read-only diagnostic health status reported by the Bosch API."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:heart-pulse"

    def __init__(self, coordinator: BoschComModuleCoordinatorWddw2) -> None:
        """Initialize the health status sensor."""
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-system-health-status"
        self._attr_translation_key = "system_health_status"
        self._attr_suggested_object_id = "system_health_status"

    @property
    def native_value(self) -> str | None:
        """Return the health state, or None until the endpoint has served one."""
        node = self.coordinator.health_status
        if isinstance(node, dict) and node.get("value") is not None:
            return str(node["value"])
        return None


def _wddw2_has_health_status(coordinator: BoschComModuleCoordinatorWddw2) -> bool:
    """Return whether the health status endpoint has answered."""
    return isinstance(getattr(coordinator, "health_status", None), dict)


def _wddw2_has_water_today(coordinator: BoschComModuleCoordinatorWddw2) -> bool:
    """Return whether today's water recording has been read."""
    return WDDW2_WATER_TODAY_KEY in (getattr(coordinator, "recordings", None) or {})


def _wddw2_has_power_fields(coordinator: BoschComModuleCoordinatorWddw2) -> bool:
    """Return whether the device reports the fields the power sensor needs.

    A Tronic gas heater has no power percentage, so it gets no such sensor.
    """
    data = coordinator.data
    dhw = _wddw2_dhw1(data)
    if dhw is None:
        return False
    node = (getattr(data, "heat_sources", None) or {}).get("powerPercentage")
    return (
        isinstance(node, dict)
        and "value" in node
        and all(
            dhw.get(field) is not None
            for field in ("waterFlow", "inletTemperature", "outletTemperature")
        )
    )


def _wddw2_extra_candidates(
    coordinator: BoschComModuleCoordinatorWddw2,
) -> list[_Wddw2Candidate]:
    """Return the optional wddw2 sensors as pending candidates."""
    return [
        (
            partial(_wddw2_has_health_status, coordinator),
            partial(BoschComWddw2HealthStatusSensor, coordinator),
        ),
        (
            partial(_wddw2_has_water_today, coordinator),
            partial(BoschComWddw2WaterTodaySensor, coordinator),
        ),
        (
            partial(_wddw2_has_power_fields, coordinator),
            partial(BoschComWddw2HeatingActivePowerSensor, coordinator),
        ),
    ]


# ---- WDDW2 heat-source + water totals (issue #129) -------------------------


class BoschComWddw2TotalsSensor(CoordinatorEntity, SensorEntity):
    """Diagnostic / totals sensor for a top-level WDDW2 field.

    Reads either coordinator.data.water_total_consumption directly, or a key
    inside coordinator.data.heat_sources.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorWddw2,
        *,
        source: str,
        sub_key: str | None,
        name_suffix: str,
        unique_suffix: str,
        device_class: SensorDeviceClass | None,
        state_class: SensorStateClass | None,
        unit: str | None,
        icon: str | None = None,
        translation_key: str | None = None,
        entity_category: str | None = None,
    ) -> None:
        """Initialize one WDDW2 totals sensor."""
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"
        if translation_key:
            self._attr_translation_key = translation_key
        else:
            self._attr_name = name_suffix
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_native_unit_of_measurement = unit
        if entity_category:
            self._attr_entity_category = EntityCategory(entity_category)
        if icon:
            self._attr_icon = icon
        self._source = source
        self._sub_key = sub_key

    def _node(self) -> dict | None:
        data = self.coordinator.data
        if data is None:
            return None
        if self._source == "water_total_consumption":
            node = data.water_total_consumption
        elif self._source == "heat_sources":
            hs = data.heat_sources or {}
            node = hs.get(self._sub_key) if self._sub_key else None
        else:
            return None
        return node if isinstance(node, dict) else None

    @property
    def native_value(self) -> Any:
        """Return the field value."""
        node = self._node()
        if node is None:
            return None
        return node.get("value")


# A sensor created only once its data is present: (has_data, build). Setup
# builds the ones whose data is there and keeps the rest pending; a coordinator
# listener adds those on the first update that carries their data, so a
# transient gap at setup does not drop a sensor for good and a device that
# never serves the data never gets one. Used by the wddw2 descriptor/totals
# sensors (#192) and the K40/icom recording sensors (#178).
_PendingSensor = tuple[Callable[[], bool], Callable[[], "SensorEntity | None"]]
_Wddw2Candidate = _PendingSensor

# The 5 priority WDDW2 totals sensors from issue #129, as keyword arguments to
# BoschComWddw2TotalsSensor.
_WDDW2_TOTALS: Final[tuple[dict[str, Any], ...]] = (
    {
        "source": "water_total_consumption",
        "sub_key": None,
        "name_suffix": "water_total_consumption",
        "unique_suffix": "water-total-consumption",
        "device_class": SensorDeviceClass.WATER,
        "state_class": SensorStateClass.TOTAL_INCREASING,
        "unit": UnitOfVolume.LITERS,
        "icon": "mdi:water",
        "translation_key": "water_total_consumption",
    },
    {
        "source": "heat_sources",
        "sub_key": "electricityTotalConsumption",
        "name_suffix": "electricity_total_consumption",
        "unique_suffix": "electricity-total-consumption",
        "device_class": SensorDeviceClass.ENERGY,
        "state_class": SensorStateClass.TOTAL_INCREASING,
        "unit": UnitOfEnergy.KILO_WATT_HOUR,
        "translation_key": "hs_electricity_total",
    },
    {
        "source": "heat_sources",
        "sub_key": "operationHours",
        "name_suffix": "hs_operation_hours",
        "unique_suffix": "hs-operation-hours",
        "device_class": SensorDeviceClass.DURATION,
        "state_class": SensorStateClass.TOTAL_INCREASING,
        "unit": UnitOfTime.HOURS,
        "translation_key": "hs_operation_hours",
        "entity_category": "diagnostic",
    },
    {
        "source": "heat_sources",
        "sub_key": "actualPower",
        "name_suffix": "hs_actual_power",
        "unique_suffix": "hs-actual-power",
        "device_class": SensorDeviceClass.POWER,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": UnitOfPower.KILO_WATT,
        "translation_key": "hs_actual_power",
    },
    {
        "source": "heat_sources",
        "sub_key": "powerPercentage",
        "name_suffix": "hs_power_percentage",
        "unique_suffix": "hs-power-percentage",
        "device_class": None,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit": PERCENTAGE,
        "icon": "mdi:gauge",
        "translation_key": "hs_power_percentage",
        "entity_category": "diagnostic",
    },
)


def _wddw2_totals_has_value(
    coordinator: BoschComModuleCoordinatorWddw2, spec: dict[str, Any]
) -> bool:
    """Return whether the current data carries a value for a totals sensor."""
    data = coordinator.data
    if data is None:
        return False
    node = getattr(data, spec["source"], None)
    if spec["sub_key"] is not None:
        node = (node or {}).get(spec["sub_key"])
    return isinstance(node, dict) and "value" in node


def _wddw2_totals_candidates(
    coordinator: BoschComModuleCoordinatorWddw2,
) -> list[_Wddw2Candidate]:
    """Return the totals sensors from issue #129 as candidates."""
    return [
        (
            partial(_wddw2_totals_has_value, coordinator, spec),
            partial(BoschComWddw2TotalsSensor, coordinator, **spec),
        )
        for spec in _WDDW2_TOTALS
    ]


def _wddw2_circuit_has_field(
    coordinator: BoschComModuleCoordinatorWddw2,
    desc: dict[str, Any],
    dhw_id: str,
) -> bool:
    """Return whether the circuit reports the field a descriptor reads."""
    path = desc.get("path", [])
    field = path[-1] if path else None
    for ref in coordinator.data.dhw_circuits or []:
        if ref["id"].split("/")[-1] == dhw_id:
            return ref.get(field) is not None
    return False


def _build_wddw2_descriptor_sensor(
    coordinator: BoschComModuleCoordinatorWddw2,
    desc: dict[str, Any],
    dhw_id: str,
    path: list[str],
) -> SensorEntity | None:
    """Build the generic sensor for one wddw2 descriptor and circuit."""
    unique_suffix = f"{dhw_id}-{desc['key']}"
    try:
        return BoschComGenericSensor(
            coordinator=coordinator,
            name=desc["name"],
            unique_suffix=unique_suffix,
            path=path,
            unit=desc.get("unit"),
            device_class=desc.get("device_class"),
            state_class=desc.get("state_class"),
            translation_key=desc.get("translation_key"),
            entity_category=desc.get("entity_category"),
            state_key=desc.get("state_key", False),
        )
    except Exception:  # keep onboarding even if one fails
        _LOGGER.debug("Failed to add generic sensor %s", unique_suffix)
        return None


def _add_or_defer(
    candidate: _PendingSensor,
    entities: list[SensorEntity],
    pending: list[_PendingSensor],
) -> None:
    """Build a candidate whose data is present, otherwise keep it pending."""
    has_data, build = candidate
    if not has_data():
        pending.append(candidate)
        return
    if (sensor := build()) is not None:
        entities.append(sensor)


def _add_pending_sensors_later(
    coordinator: DataUpdateCoordinator,
    config_entry: config_entries.ConfigEntry,
    pending: list[_PendingSensor],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the pending sensors on the first update that carries their data."""

    @callback
    def _async_add_present() -> None:
        new: list[SensorEntity] = []
        for candidate in [c for c in pending if c[0]()]:
            pending.remove(candidate)
            if (sensor := candidate[1]()) is not None:
                new.append(sensor)
        if new:
            async_add_entities(new)

    config_entry.async_on_unload(coordinator.async_add_listener(_async_add_present))


def _local_optional_candidates(coordinator, config_entry) -> list[_PendingSensor]:
    """Return the gateway-only sensors as candidates, built once served."""

    def served(resource: str) -> bool:
        resources = getattr(getattr(coordinator, "local_data", None), "resources", None)
        return isinstance(resources, dict) and resource in resources

    return [
        (
            partial(served, description.resource),
            partial(BoschComLocalSensor, coordinator, config_entry, description),
        )
        for description in LOCAL_OPTIONAL_SENSORS
    ]


# ===================================================================
# Extra K40 sensors (endpoints not yet in homecom_alt library)
# ===================================================================


class BoschComK40ExtraSensor(CoordinatorEntity, SensorEntity):
    """Sensor reading a float value from coordinator.extra_data."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        key: str,
        translation_key: str,
        unique_suffix: str,
        device_class: SensorDeviceClass | None = None,
        state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT,
        native_unit: str | None = None,
        convert_seconds_to_hours: bool = False,
    ) -> None:
        """Initialize extra sensor."""
        super().__init__(coordinator)
        self._key = key
        self._attr_translation_key = translation_key
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"
        self._attr_suggested_object_id = unique_suffix
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_native_unit_of_measurement = native_unit
        self._convert_s_to_h = convert_seconds_to_hours

    @property
    def native_value(self) -> float | int | None:
        """Return current value."""
        hs = self.coordinator.data.heat_sources or {}
        data = hs.get(self._key)
        if data and isinstance(data, dict):
            val = data.get("value")
            if val is not None and self._convert_s_to_h:
                return round(val / 3600, 1)
            # Return int for whole numbers (removes .0 display)
            if val is not None and val == int(val):
                return int(val)
            return val
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data."""
        hs = self.coordinator.data.heat_sources or {}
        data = hs.get(self._key)
        if data and isinstance(data, dict):
            val = data.get("value")
            if val is not None and self._convert_s_to_h:
                self._attr_native_value = round(val / 3600, 1)
            elif val is not None and val == int(val):
                self._attr_native_value = int(val)
            else:
                self._attr_native_value = val
        else:
            self._attr_native_value = None
        self.async_write_ha_state()


class BoschComK40HeatDemandSensor(CoordinatorEntity, SensorEntity):
    """Sensor for actualHeatDemand (what the compressor is doing)."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: BoschComModuleCoordinatorK40) -> None:
        """Initialize heat demand sensor."""
        super().__init__(coordinator)
        self._attr_translation_key = "heat_demand"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-heat_demand"
        self._attr_suggested_object_id = "heat_demand"
        self._attr_device_class = SensorDeviceClass.ENUM
        self._attr_options = ["idle", "ch", "dhw", "frost"]

    @property
    def native_value(self) -> str | None:
        """Return current demand (first active or 'idle')."""
        hs = self.coordinator.data.heat_sources or {}
        data = hs.get("actualHeatDemand")
        if data and isinstance(data, dict):
            values = data.get("values", [])
            active = [v for v in values if v]
            return active[0] if active else "idle"
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data."""
        hs = self.coordinator.data.heat_sources or {}
        data = hs.get("actualHeatDemand")
        if data and isinstance(data, dict):
            values = data.get("values", [])
            active = [v for v in values if v]
            self._attr_native_value = active[0] if active else "idle"
        else:
            self._attr_native_value = None
        self.async_write_ha_state()


# allowedValues of /heatSources/compressor/status, as the cloud reports them.
COMPRESSOR_STATUS_OPTIONS = [
    "off",
    "heating",
    "cooling",
    "dhw",
    "pool",
    "pool_heat",
    "defrost",
    "alarm",
]


class BoschComK40CompressorStatusSensor(CoordinatorEntity, SensorEntity):
    """What the compressor is doing, including defrost.

    Unlike actualHeatDemand, which is the demand, this is the compressor's
    operating state from /heatSources/compressor/status (cloud only).
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = COMPRESSOR_STATUS_OPTIONS
    _attr_icon = "mdi:heat-pump"

    def __init__(self, coordinator: BoschComModuleCoordinatorK40) -> None:
        """Initialize compressor status sensor."""
        super().__init__(coordinator)
        self._attr_translation_key = "compressor_status"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-compressor_status"
        self._attr_suggested_object_id = "compressor_status"

    @property
    def native_value(self) -> str | None:
        """Return the compressor state, or None for a value we do not know."""
        hs = self.coordinator.data.heat_sources or {}
        data = hs.get("compressorStatus")
        value = data.get("value") if isinstance(data, dict) else None
        return value if value in COMPRESSOR_STATUS_OPTIONS else None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data."""
        self.async_write_ha_state()


class BoschComK40EHeaterStatusSensor(CoordinatorEntity, SensorEntity):
    """What the auxiliary electric heater is doing.

    /heatSources/Source/eHeater/status, the app's "auxiliary heater" tile; the
    vocabulary is the compressor's (off, heating, dhw, pool, pool_heat,
    defrost, alarm). Options come from allowedValues when the device sends
    them, so an unlisted value never becomes an invalid state.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_icon = "mdi:radiator"

    def __init__(self, coordinator: BoschComModuleCoordinatorK40) -> None:
        """Initialize the electric heater status sensor."""
        super().__init__(coordinator)
        self._attr_translation_key = "eheater_status"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-eheater_status"
        self._attr_suggested_object_id = "eheater_status"

    def _node(self) -> dict:
        node = (self.coordinator.data.heat_sources or {}).get("eHeaterStatus")
        return node if isinstance(node, dict) else {}

    @property
    def options(self) -> list[str]:
        """Return the device's allowed values, else the compressor vocabulary."""
        allowed = self._node().get("allowedValues")
        if isinstance(allowed, list) and allowed:
            return [str(v) for v in allowed]
        return COMPRESSOR_STATUS_OPTIONS

    @property
    def native_value(self) -> str | None:
        """Return the heater state, or None for a value we do not know."""
        value = self._node().get("value")
        return value if value in self.options else None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data."""
        self.async_write_ha_state()


# Lifetime energy counters: heat_sources key -> mode name used in the keys.
_LIFETIME_ENERGY_NODES: Final[dict[str, str]] = {
    "consumption": "total",
    "chConsumption": "ch",
    "dhwConsumption": "dhw",
    "coolingConsumption": "cooling",
    "poolConsumption": "pool",
}
# emonValue part -> translation key prefix.
_LIFETIME_ENERGY_PARTS: Final[dict[str, str]] = {
    "compressor": "lifetime_compressor",
    "eheater": "lifetime_eheater",
    "outputProduced": "lifetime_heat_produced",
    # Gas boilers (e.g. Condens 8700i W on a K30) report the burner's
    # energy input under this key instead of the heat pump parts. It stays
    # device_class ENERGY: GAS only allows volume units, and the Energy
    # dashboard accepts an ENERGY sensor in kWh as a gas source anyway.
    "burner": "lifetime_burner",
}


def _emon_part(node: Any, part: str) -> float | None:
    """Return one part of an emonValue's ``values`` list, or None."""
    if not isinstance(node, dict):
        return None
    for item in node.get("values") or []:
        if isinstance(item, dict) and part in item:
            value = item[part]
            return float(value) if isinstance(value, (int, float)) else None
    return None


class BoschComK40LifetimeEnergySensor(CoordinatorEntity, SensorEntity):
    """One part (compressor, electric heater, heat produced, burner) of a lifetime counter.

    /heatSources/emon/{total,ch,dhw,cooling,pool}Consumption are the device's
    own lifetime kWh totals, split into compressor and electric heater input
    and heat output (#58). Unlike the hourly recordings they are not rounded
    into whole-kWh buckets and do not lag, so they suit the Energy dashboard.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        node_key: str,
        part: str,
        *,
        enabled_default: bool,
    ) -> None:
        """Initialize one part of one mode's counter."""
        super().__init__(coordinator)
        mode = _LIFETIME_ENERGY_NODES[node_key]
        key = f"{_LIFETIME_ENERGY_PARTS[part]}_{mode}"
        self._node_key = node_key
        self._part = part
        self._attr_translation_key = key
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{key}"
        self._attr_suggested_object_id = key
        self._attr_entity_registry_enabled_default = enabled_default

    @property
    def native_value(self) -> float | None:
        """Return the counter."""
        hs = self.coordinator.data.heat_sources or {}
        return _emon_part(hs.get(self._node_key), self._part)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data."""
        self.async_write_ha_state()


def _lifetime_energy_candidates(
    coordinator: BoschComModuleCoordinatorK40,
) -> list[_PendingSensor]:
    """Return the lifetime energy sensors as pending candidates.

    The totals are on by default; the per-mode split is diagnostics most
    users enable per entity, as with the daily recordings.
    """

    def has_part(node_key: str, part: str) -> bool:
        hs = getattr(coordinator.data, "heat_sources", None) or {}
        return _emon_part(hs.get(node_key), part) is not None

    return [
        (
            partial(has_part, node_key, part),
            partial(
                BoschComK40LifetimeEnergySensor,
                coordinator,
                node_key,
                part,
                enabled_default=node_key == "consumption",
            ),
        )
        for node_key in _LIFETIME_ENERGY_NODES
        for part in _LIFETIME_ENERGY_PARTS
    ]


class BoschComK40StartCountsSensor(CoordinatorEntity, SensorEntity):
    """Sensor for numberOfStarts (total with per-domain breakdown)."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: BoschComModuleCoordinatorK40) -> None:
        """Initialize start counts sensor."""
        super().__init__(coordinator)
        self._attr_translation_key = "compressor_starts"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-compressor_starts"
        self._attr_suggested_object_id = "compressor_starts"
        self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        self._attr_native_unit_of_measurement = "starts"

    @property
    def native_value(self) -> float | None:
        """Return total starts."""
        hs = self.coordinator.data.heat_sources or {}
        data = hs.get("starts")
        if data and isinstance(data, dict):
            for entry in data.get("values", []):
                if isinstance(entry, dict) and "total" in entry:
                    return int(entry["total"])
        return None

    @property
    def extra_state_attributes(self) -> dict | None:
        """Return per-domain breakdown."""
        hs = self.coordinator.data.heat_sources or {}
        data = hs.get("starts")
        if data and isinstance(data, dict):
            attrs = {}
            for entry in data.get("values", []):
                if isinstance(entry, dict):
                    attrs.update(entry)
            return attrs if attrs else None
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data."""
        self.async_write_ha_state()


def _recording_present(
    coordinator: BoschComModuleCoordinatorK40 | BoschComModuleCoordinatorIcom,
    key: str,
) -> bool:
    """Return whether the recordings fetch has served this key."""
    return key in coordinator.recordings


def _build_recording_sensor(
    coordinator: BoschComModuleCoordinatorK40 | BoschComModuleCoordinatorIcom,
    key: str,
    *,
    energy: bool,
    enabled_default: bool,
) -> SensorEntity:
    """Build the recording sensor for one RECORDING_PATHS key."""
    if energy:
        dev_class = SensorDeviceClass.ENERGY
        state_class = SensorStateClass.TOTAL_INCREASING
        unit = "kWh"
    else:  # supply_temp_avg_today
        dev_class = SensorDeviceClass.TEMPERATURE
        state_class = SensorStateClass.MEASUREMENT
        unit = "°C"
    return BoschComK40RecordingSensor(
        coordinator,
        key,
        key,
        device_class=dev_class,
        state_class=state_class,
        native_unit=unit,
        enabled_default=enabled_default,
    )


class BoschComK40RecordingSensor(CoordinatorEntity, SensorEntity):
    """Today's-so-far value derived from a /recordings/heatSources/* time-series.

    For energy endpoints (``sum`` aggregation in RECORDING_PATHS), the state is
    the cumulative kWh for today so far. Bosch adds a new hourly bucket every
    ~1h with a 1-2h lag; the value is monotonically increasing within the day
    and resets once today's values are read, matching HA's ``total_increasing``
    reset semantic. Because of the lag that happens only after the previous
    day's last hour has arrived (#178), usually one to two hours after midnight,
    so the day's final total reaches HA first. On fetch failure the previous
    value is kept (see coordinator._fetch_recordings), so no spurious reset is
    reported to HA statistics.

    For sensor endpoints (``avg`` aggregation), the state is today's running
    average across all hourly buckets so far — with ``state_class: measurement``
    (not total_increasing) since it is not cumulative.

    The icom ``total/energyMonitoring/*`` paths (``minute_sum`` aggregation)
    feed the same energy keys, so the entity is identical on both device
    families; only the coordinator's aggregation differs.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        key: str,
        translation_key: str,
        device_class: SensorDeviceClass,
        state_class: SensorStateClass,
        native_unit: str,
        enabled_default: bool,
    ) -> None:
        """Initialize recording sensor."""
        super().__init__(coordinator)
        self._key = key
        self._attr_translation_key = translation_key
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{key}"
        self._attr_suggested_object_id = key
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_native_unit_of_measurement = native_unit
        self._attr_entity_registry_enabled_default = enabled_default

    @property
    def native_value(self) -> float | None:
        """Return today's-so-far value from the coordinator cache."""
        return self.coordinator.recordings.get(self._key)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data."""
        self._attr_native_value = self.coordinator.recordings.get(self._key)
        self.async_write_ha_state()


# --- Bacon (Matter-commissioned) RAC: topics/sensor and topics/info ----------


class BoschComBaconRoomTemperature(BoschComSensorBase):
    """Last room temperature a bacon device reported, with its own timestamp.

    The same reading the climate entity shows as ``current_temperature``. It
    arrives on the push-only ``topics/sensor`` channel and, on some firmware, has
    been observed unchanged for days: it did not follow ``powerEnabled`` and did
    not refresh while the unit ran. The climate entity reports it regardless of
    age (see #162/#164), so this sensor exists to carry ``measured_at`` alongside
    the value and make a stale reading recognisable as one.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize the entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-room-temperature",
            icon="mdi:home-thermometer",
        )
        self._attr_translation_key = "bacon_room_temperature"
        self._attr_should_poll = False

    @property
    def _sensor(self) -> dict:
        data = self.coordinator.data
        return (getattr(data, "sensor", None) if data else None) or {}

    @property
    def native_value(self) -> float | None:
        """Return the reported room temperature."""
        value = self._sensor.get("roomTemperature")
        return value if isinstance(value, (int, float)) else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose when the reading was taken, so its age is visible."""
        timestamp = self._sensor.get("timestamp")
        if not isinstance(timestamp, (int, float)):
            return {}
        return {
            "measured_at": datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
        }


class BoschComBaconSignalQuality(BoschComSensorBase):
    """Wi-Fi signal quality a bacon device reports on topics/info.

    The device sends a qualitative word (``excellent``/``good``/…), not a numeric
    dBm value, so this is a plain text sensor rather than a ``signal_strength``
    measurement (see #162).
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["excellent", "good", "fair", "poor"]
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize the entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-signal-quality",
            icon="mdi:wifi",
        )
        self._attr_translation_key = "bacon_signal_quality"
        self._attr_should_poll = False

    @property
    def native_value(self) -> str | None:
        """Return the reported signal quality word, if one of the known values."""
        data = self.coordinator.data
        info = (getattr(data, "info", None) if data else None) or {}
        quality = (info.get("network") or {}).get("signalQuality")
        return quality if quality in self._attr_options else None


@dataclass(frozen=True)
class BaconApSensorDescription:
    """A reading on an air purifier's push-only ``topics/sensor`` channel."""

    field: str
    translation_key: str
    unique_suffix: str
    icon: str | None = None
    device_class: SensorDeviceClass | None = None
    native_unit: str | None = None
    state_class: SensorStateClass | None = None
    options: list[str] | None = None
    # Converts the raw reading into the state (e.g. airQuality 1..4 -> words).
    value_fn: Callable[[Any], Any] | None = None
    # Adds a derived attribute (e.g. the app's PM2.5 level) alongside the value.
    level_fn: Callable[[Any], str | None] | None = None
    entity_category: EntityCategory | None = None


BACON_AP_SENSORS: tuple[BaconApSensorDescription, ...] = (
    BaconApSensorDescription(
        field="airQuality",
        translation_key="bacon_air_quality",
        unique_suffix="air-quality",
        icon="mdi:leaf",
        device_class=SensorDeviceClass.ENUM,
        options=BACON_AIR_QUALITY_OPTIONS,
        value_fn=bacon_air_quality_level,
    ),
    BaconApSensorDescription(
        field="pm2_5",
        translation_key="bacon_pm2_5",
        unique_suffix="pm2-5",
        device_class=SensorDeviceClass.PM25,
        native_unit=MICROGRAMS_PER_CUBIC_METER,
        state_class=SensorStateClass.MEASUREMENT,
        level_fn=bacon_pm25_level,
    ),
    BaconApSensorDescription(
        field="filterCapacity",
        translation_key="bacon_filter_capacity",
        unique_suffix="filter-capacity",
        icon="mdi:air-filter",
        native_unit=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    BaconApSensorDescription(
        field="relHumidity",
        translation_key="bacon_humidity",
        unique_suffix="humidity",
        device_class=SensorDeviceClass.HUMIDITY,
        native_unit=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    BaconApSensorDescription(
        field="roomTemperature",
        translation_key="bacon_room_temperature",
        unique_suffix="room-temperature",
        icon="mdi:home-thermometer",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
)


def _bacon_ap_sensor_candidate(
    coordinator: BoschComModuleCoordinatorBaconRac,
    config_entry: config_entries.ConfigEntry,
    description: BaconApSensorDescription,
) -> _PendingSensor:
    """Pair a purifier reading's presence check with its builder."""

    def _has_data() -> bool:
        data = coordinator.data
        sensor = (getattr(data, "sensor", None) if data else None) or {}
        return description.field in sensor

    return (
        _has_data,
        lambda: BoschComBaconApSensor(
            coordinator=coordinator,
            config_entry=config_entry,
            description=description,
        ),
    )


class BoschComBaconApSensor(BoschComSensorBase):
    """One reading from an air purifier's ``topics/sensor`` item (#203).

    ``measured_at`` carries the item's own timestamp: the channel is push-only
    and the device publishes on its own cadence, so a reading's age matters as
    much as its value. The ``airQuality`` level is the light-ring colour, mapped
    the way the HomeCom app does (1 good, 2 ok, 3 poor, 4 bad); PM2.5 gets the
    app's classification of the same scale as a ``level`` attribute.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorBaconRac,
        config_entry: config_entries.ConfigEntry,
        description: BaconApSensorDescription,
    ) -> None:
        """Initialize the entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{description.unique_suffix}",
            icon=description.icon,
        )
        self._description = description
        self._attr_translation_key = description.translation_key
        self._attr_should_poll = False
        self._attr_device_class = description.device_class
        self._attr_native_unit_of_measurement = description.native_unit
        self._attr_state_class = description.state_class
        self._attr_options = description.options
        if description.entity_category is not None:
            self._attr_entity_category = description.entity_category

    @property
    def _sensor(self) -> dict:
        data = self.coordinator.data
        return (getattr(data, "sensor", None) if data else None) or {}

    @property
    def native_value(self) -> Any:
        """Return the reading, converted if the description says so."""
        value = self._sensor.get(self._description.field)
        if self._description.value_fn is not None:
            return self._description.value_fn(value)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose when the reading was taken and, where known, its level."""
        attrs: dict[str, Any] = {}
        timestamp = self._sensor.get("timestamp")
        if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
            attrs["measured_at"] = datetime.fromtimestamp(
                timestamp, timezone.utc
            ).isoformat()
        if self._description.level_fn is not None:
            level = self._description.level_fn(
                self._sensor.get(self._description.field)
            )
            if level is not None:
                attrs["level"] = level
        return attrs


# Dehumidifier readings on topics/sensor (#248): the same fields as a purifier's.
BACON_DH_SENSORS: tuple[BaconApSensorDescription, ...] = tuple(
    description
    for description in BACON_AP_SENSORS
    if description.field in ("relHumidity", "roomTemperature")
)


def _bacon_laundry_end_candidate(
    coordinator: BoschComModuleCoordinatorBaconRac,
    config_entry: config_entries.ConfigEntry,
) -> _PendingSensor:
    """Pair the laundry timer's presence in the state shadow with its builder."""

    def _has_data() -> bool:
        data = coordinator.data
        reported = (getattr(data, "reported", None) if data else None) or {}
        return "laundryModeTimestamp" in reported

    return (
        _has_data,
        lambda: BoschComBaconLaundryEndSensor(
            coordinator=coordinator, config_entry=config_entry
        ),
    )


class BoschComBaconLaundryEndSensor(BoschComSensorBase):
    """When a dehumidifier's laundry timer ends (``laundryModeTimestamp``).

    The app sets it to now + the chosen hours and to 0 for constant drying;
    unknown while no timer is armed.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize the entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-laundry-end",
            icon="mdi:timer-sand",
        )
        self._attr_translation_key = "bacon_laundry_end"
        self._attr_should_poll = False

    @property
    def native_value(self) -> datetime | None:
        """Return the end of the armed laundry timer."""
        data = self.coordinator.data
        reported = (getattr(data, "reported", None) if data else None) or {}
        value = reported.get("laundryModeTimestamp")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            return None
        return datetime.fromtimestamp(value, timezone.utc)


# --- Bacon AC: energy totals and extended readings (history service, #202) ---


@dataclass(frozen=True)
class BaconHistorySensorDescription:
    """A field of a bacon AC's history record (``emon`` or ``extended``)."""

    record: str
    field: str
    translation_key: str
    unique_suffix: str
    device_class: SensorDeviceClass
    native_unit: str
    state_class: SensorStateClass
    icon: str | None = None


def _bacon_energy(field: str, key: str, suffix: str) -> BaconHistorySensorDescription:
    return BaconHistorySensorDescription(
        record="emon",
        field=field,
        translation_key=key,
        unique_suffix=suffix,
        device_class=SensorDeviceClass.ENERGY,
        native_unit=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    )


BACON_HISTORY_SENSORS: tuple[BaconHistorySensorDescription, ...] = (
    # Lifetime counters (the app's "Energiemonitoring"), usable on the Energy
    # dashboard. Electrical = consumed, thermal = heat moved.
    _bacon_energy(
        "totalElectricalEnergyConsumptionHeat",
        "bacon_energy_heat",
        "energy-consumption-heat",
    ),
    _bacon_energy(
        "totalElectricalEnergyConsumptionCool",
        "bacon_energy_cool",
        "energy-consumption-cool",
    ),
    _bacon_energy(
        "totalElectricalEnergyConsumptionDry",
        "bacon_energy_dry",
        "energy-consumption-dry",
    ),
    _bacon_energy(
        "totalElectricalEnergyConsumptionFan",
        "bacon_energy_fan",
        "energy-consumption-fan",
    ),
    _bacon_energy(
        "totalThermalEnergyOutputHeat",
        "bacon_thermal_energy_heat",
        "thermal-energy-heat",
    ),
    _bacon_energy(
        "totalThermalEnergyOutputCool",
        "bacon_thermal_energy_cool",
        "thermal-energy-cool",
    ),
    # The newest row the unit wrote (every 30 minutes): measured_at says when.
    BaconHistorySensorDescription(
        record="extended",
        field="currentRealTimePower",
        translation_key="bacon_power",
        unique_suffix="power",
        device_class=SensorDeviceClass.POWER,
        native_unit=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    BaconHistorySensorDescription(
        record="extended",
        field="outdoorTemp",
        translation_key="bacon_outdoor_temperature",
        unique_suffix="outdoor-temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    BaconHistorySensorDescription(
        record="extended",
        field="compFreq",
        translation_key="bacon_compressor_frequency",
        unique_suffix="compressor-frequency",
        device_class=SensorDeviceClass.FREQUENCY,
        native_unit=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:sine-wave",
    ),
)


def _bacon_history_value(
    coordinator: BoschComModuleCoordinatorBaconRac,
    description: BaconHistorySensorDescription,
) -> tuple[float | None, dict]:
    """Return a history field and its record (empty when absent)."""
    data = coordinator.data
    history = (getattr(data, "history", None) if data else None) or {}
    record = history.get(description.record) or {}
    value = record.get(description.field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, record
    return value, record


def _bacon_history_sensor_candidate(
    coordinator: BoschComModuleCoordinatorBaconRac,
    config_entry: config_entries.ConfigEntry,
    description: BaconHistorySensorDescription,
) -> _PendingSensor:
    """Add the sensor once the history service has served its field."""
    return (
        lambda: _bacon_history_value(coordinator, description)[0] is not None,
        lambda: BoschComBaconHistorySensor(
            coordinator=coordinator,
            config_entry=config_entry,
            description=description,
        ),
    )


class BoschComBaconHistorySensor(BoschComSensorBase):
    """A bacon AC reading read back from Bosch's history service (#202).

    The unit's data-lake records never reach MQTT; the HomeCom app reads them
    from the history service, and so does this. They are written every 30
    minutes, so even ``currentRealTimePower`` is up to that old: the extended
    readings carry the row's own time as ``measured_at``, and go unknown when
    the unit wrote none in the last two hours. The energy counters are lifetime
    totals and keep their last value.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorBaconRac,
        config_entry: config_entries.ConfigEntry,
        description: BaconHistorySensorDescription,
    ) -> None:
        """Initialize the entity."""
        super().__init__(
            coordinator=coordinator,
            config_entry=config_entry,
            unique_id=f"{coordinator.unique_id}-{description.unique_suffix}",
            icon=description.icon,
        )
        self._description = description
        self._attr_translation_key = description.translation_key
        self._attr_should_poll = False
        self._attr_device_class = description.device_class
        self._attr_native_unit_of_measurement = description.native_unit
        self._attr_state_class = description.state_class

    @property
    def native_value(self) -> float | None:
        """Return the field from the latest history read."""
        return _bacon_history_value(self.coordinator, self._description)[0]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose when an extended reading was taken."""
        if self._description.record != "extended":
            return {}
        timestamp = _bacon_history_value(self.coordinator, self._description)[1].get(
            "timestamp"
        )
        if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
            return {}
        return {
            "measured_at": datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
        }
