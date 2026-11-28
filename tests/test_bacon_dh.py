"""Tests for the Matter/Bacon dehumidifier (bacon_dh) support (#248)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.humidifier import HumidifierAction
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homecom_alt import HomeComBaconAp, HomeComBaconDh, HomeComBaconRac
import pytest

from custom_components.bosch_homecom import (
    _BACON_FACADES,
    PLATFORMS,
    _async_remove_misfiled_bacon_entities,
)
from custom_components.bosch_homecom.binary_sensor import (
    BACON_DH_BINARY_SENSORS,
    BoschComBaconDhBinarySensor,
    BoschComBaconOnlineSensor,
    async_setup_entry as binary_sensor_async_setup_entry,
)
from custom_components.bosch_homecom.climate import (
    async_setup_entry as climate_async_setup_entry,
)
from custom_components.bosch_homecom.const import (
    BACON_AP_TYPE,
    BACON_DEVICE_TYPES,
    BACON_DH_TYPE,
    BACON_RAC_TYPE,
    DOMAIN,
    MODEL,
)
from custom_components.bosch_homecom.coordinator import (
    BoschComModuleCoordinatorBaconRac,
)
from custom_components.bosch_homecom.fan import (
    async_setup_entry as fan_async_setup_entry,
)
from custom_components.bosch_homecom.humidifier import (
    BoschComBaconDehumidifier,
    async_setup_entry as humidifier_async_setup_entry,
)
from custom_components.bosch_homecom.number import (
    BoschComBaconLaundryTimerNumber,
    async_setup_entry as number_async_setup_entry,
)
from custom_components.bosch_homecom.sensor import (
    BoschComBaconApSensor,
    BoschComBaconLaundryEndSensor,
    async_setup_entry as sensor_async_setup_entry,
)
from custom_components.bosch_homecom.switch import (
    BoschComBaconFeatureSwitch,
    async_setup_entry as switch_async_setup_entry,
)

SERIAL = "86DM-577-123456-7890123456"
NOW = 1_800_000_000

# A Dry 6000i as the HomeCom Easy 6.0.0 app models it (BaconDehumidifierState /
# BaconDehumidifierSensorData). To be replaced by the reporter's redacted dump.
DH_REPORTED = {
    "powerEnabled": True,
    "opMode": "auto",
    "humiditySetpoint": 50,
    "childLockEnabled": False,
    "onTimestamp": 0,
    "offTimestamp": 0,
    "laundryModeTimestamp": 0,
    "displayEnabled": True,
    "customTitle": "Basement",
}
DH_SENSOR = {
    "timestamp": NOW - 60,
    "roomTemperature": 18.5,
    "relHumidity": 62,
    "waterTankFull": False,
    "defrostingActive": False,
    "idleState": False,
}
DH_META = {
    "shadows": {
        "state": {
            "powerEnabled": {"type": "boolean", "ro": False},
            "opMode": {
                "type": "string",
                "enum": ["auto", "laundry", "night"],
                "ro": False,
            },
            "humiditySetpoint": {
                "type": "int",
                "unit": "%",
                "min": 30,
                "max": 80,
                "step": 5,
                "ro": False,
            },
            "childLockEnabled": {"type": "boolean", "ro": False},
            "displayEnabled": {"type": "boolean", "ro": False},
        }
    }
}


def _coordinator(
    *,
    reported=None,
    metadata=None,
    sensor=None,
    device_type=BACON_DH_TYPE,
):
    """Build a mock bacon_dh coordinator exposing the shadow + topics channels."""
    coordinator = MagicMock()
    coordinator.__class__ = BoschComModuleCoordinatorBaconRac
    coordinator.unique_id = SERIAL
    coordinator.device_info = {"identifiers": {(DOMAIN, SERIAL)}}
    coordinator.device = {"deviceId": SERIAL, "deviceType": device_type}
    coordinator.data = SimpleNamespace(
        device={"deviceId": SERIAL, "deviceType": device_type},
        firmware="unknown",
        reported=dict(DH_REPORTED) if reported is None else reported,
        desired={},
        sensor=dict(DH_SENSOR) if sensor is None else sensor,
        metadata=metadata,
        info=None,
    )
    coordinator.bhc = MagicMock()
    for name in (
        "async_set_power",
        "async_set_mode",
        "async_set_humidity",
        "async_set_laundry_timer",
        "async_set_feature",
    ):
        setattr(coordinator.bhc, name, AsyncMock())
    coordinator.async_request_refresh = AsyncMock()
    coordinator.meta_stale = False
    return coordinator


async def _run_setup(hass, setup, coordinator):
    config_entry = MagicMock()
    config_entry.runtime_data = [coordinator]
    added: list = []
    await setup(hass, config_entry, added.extend)
    return added, config_entry


# --- wiring -------------------------------------------------------------------


def test_dehumidifier_type_is_wired():
    """bacon_dh is a bacon type with its own facade, model name and platform."""
    assert BACON_DH_TYPE in BACON_DEVICE_TYPES
    assert _BACON_FACADES[BACON_DH_TYPE] is HomeComBaconDh
    assert _BACON_FACADES[BACON_AP_TYPE] is HomeComBaconAp
    assert _BACON_FACADES.get(BACON_RAC_TYPE, HomeComBaconRac) is HomeComBaconRac
    assert MODEL[BACON_DH_TYPE] == "Dehumidifier (Matter)"
    assert "humidifier" in PLATFORMS


# --- humidifier ---------------------------------------------------------------


def test_humidifier_state():
    """Power, target and current humidity, mode and the tank/defrost attributes."""
    entity = BoschComBaconDehumidifier(_coordinator(metadata=DH_META))

    assert entity.unique_id == f"{SERIAL}-dehumidifier"
    assert entity.is_on is True
    assert entity.target_humidity == 50
    assert entity.current_humidity == 62
    assert entity.mode == "auto"
    assert entity.action == HumidifierAction.DRYING
    assert entity.extra_state_attributes == {
        "water_tank_full": False,
        "defrosting": False,
    }


def test_humidifier_action():
    """Off when powered off, idle once the target is reached (idleState)."""
    assert (
        BoschComBaconDehumidifier(
            _coordinator(reported={**DH_REPORTED, "powerEnabled": False})
        ).action
        == HumidifierAction.OFF
    )
    assert (
        BoschComBaconDehumidifier(
            _coordinator(sensor={**DH_SENSOR, "idleState": True})
        ).action
        == HumidifierAction.IDLE
    )
    assert BoschComBaconDehumidifier(_coordinator(reported={})).action is None


def test_humidifier_bounds_and_modes_from_meta_or_fallback():
    """Meta's humiditySetpoint bounds and opMode enum win over the fallbacks."""
    entity = BoschComBaconDehumidifier(_coordinator(metadata=DH_META))
    assert (entity.min_humidity, entity.max_humidity) == (30, 80)
    assert entity.target_humidity_step == 5
    assert entity.available_modes == ["auto", "laundry", "night"]

    fallback = BoschComBaconDehumidifier(_coordinator(metadata=None))
    assert (fallback.min_humidity, fallback.max_humidity) == (35, 85)
    assert fallback.target_humidity_step == 5
    assert fallback.available_modes == ["auto", "laundry", "night"]

    narrowed = {"shadows": {"state": {"opMode": {"type": "string", "enum": ["auto"]}}}}
    entity = BoschComBaconDehumidifier(_coordinator(metadata=narrowed))
    assert entity.available_modes == ["auto"]
    assert entity.mode == "auto"


def test_humidifier_unknown_values_are_none():
    """Missing or malformed readings are unknown, not errors."""
    entity = BoschComBaconDehumidifier(
        _coordinator(
            reported={"humiditySetpoint": True, "opMode": "turbo"},
            sensor={"relHumidity": "62"},
        )
    )
    assert entity.is_on is None
    assert entity.target_humidity is None
    assert entity.current_humidity is None
    assert entity.mode is None
    assert entity.extra_state_attributes == {}


async def test_humidifier_controls_write_one_field_each():
    """Each control calls the facade once and requests a refresh."""
    coordinator = _coordinator(metadata=DH_META)
    entity = BoschComBaconDehumidifier(coordinator)

    await entity.async_turn_off()
    coordinator.bhc.async_set_power.assert_awaited_with(False)
    await entity.async_turn_on()
    coordinator.bhc.async_set_power.assert_awaited_with(True)
    await entity.async_set_humidity(55)
    coordinator.bhc.async_set_humidity.assert_awaited_once_with(55)
    await entity.async_set_mode("laundry")
    coordinator.bhc.async_set_mode.assert_awaited_once_with("laundry")
    assert coordinator.async_request_refresh.await_count == 4


async def test_humidifier_set_humidity_snaps_and_validates():
    """A value between steps is snapped; one outside the bounds is refused."""
    coordinator = _coordinator(metadata=DH_META)
    entity = BoschComBaconDehumidifier(coordinator)

    await entity.async_set_humidity(52)
    coordinator.bhc.async_set_humidity.assert_awaited_once_with(50)
    with pytest.raises(ServiceValidationError):
        await entity.async_set_humidity(85)
    with pytest.raises(ServiceValidationError):
        await entity.async_set_mode("turbo")
    coordinator.bhc.async_set_mode.assert_not_awaited()


async def test_humidifier_platform_only_for_dehumidifiers(hass):
    """One humidifier per bacon_dh device, none for an AC or a purifier."""
    added, _ = await _run_setup(hass, humidifier_async_setup_entry, _coordinator())
    assert [type(e) for e in added] == [BoschComBaconDehumidifier]

    for device_type in (BACON_RAC_TYPE, BACON_AP_TYPE):
        added, _ = await _run_setup(
            hass,
            humidifier_async_setup_entry,
            _coordinator(device_type=device_type),
        )
        assert added == []


async def test_no_climate_or_fan_for_a_dehumidifier(hass):
    """The climate entity of #248 is gone, and there is no fan (no fan speed)."""
    added, _ = await _run_setup(hass, climate_async_setup_entry, _coordinator())
    assert added == []
    added, _ = await _run_setup(hass, fan_async_setup_entry, _coordinator())
    assert added == []


# --- binary sensors -----------------------------------------------------------


async def test_binary_sensor_platform_creates_tank_and_defrost(hass):
    """Online, tank full and defrosting at setup; no pump on a unit without one."""
    added, _ = await _run_setup(hass, binary_sensor_async_setup_entry, _coordinator())

    assert isinstance(added[0], BoschComBaconOnlineSensor)
    flags = {e.unique_id: e for e in added[1:]}
    assert set(flags) == {f"{SERIAL}-water-tank-full", f"{SERIAL}-defrosting"}
    tank = flags[f"{SERIAL}-water-tank-full"]
    assert tank.device_class == BinarySensorDeviceClass.PROBLEM
    assert tank.translation_key == "bacon_water_tank_full"
    assert tank.is_on is False
    assert flags[f"{SERIAL}-defrosting"].device_class == (
        BinarySensorDeviceClass.RUNNING
    )


async def test_condensate_pump_is_added_once_reported(hass):
    """The pump sensor appears on the first update that carries the field."""
    coordinator = _coordinator()
    config_entry = MagicMock()
    config_entry.runtime_data = [coordinator]
    added: list = []
    await binary_sensor_async_setup_entry(hass, config_entry, added.extend)
    listener = coordinator.async_add_listener.call_args[0][0]
    count = len(added)

    listener()
    assert len(added) == count

    coordinator.data.sensor["condensatePumpRunning"] = True
    listener()
    pump = added[-1]
    assert isinstance(pump, BoschComBaconDhBinarySensor)
    assert pump.unique_id == f"{SERIAL}-condensate-pump"
    assert pump.is_on is True
    listener()
    assert len(added) == count + 1


def test_dh_binary_sensor_unknown_until_reported():
    """A flag the device has not reported is unknown."""
    coordinator = _coordinator(sensor={})
    sensors = [
        BoschComBaconDhBinarySensor(coordinator, description)
        for description in BACON_DH_BINARY_SENSORS
    ]
    assert all(sensor.is_on is None for sensor in sensors)


# --- sensors ------------------------------------------------------------------


async def test_sensor_platform_creates_humidity_temperature_and_laundry_end(hass):
    """Humidity and temperature reuse the purifier readings; room-temperature
    keeps the unique id the unit's AC-era sensor had."""
    added, _ = await _run_setup(hass, sensor_async_setup_entry, _coordinator())
    by_id = {e.unique_id: e for e in added}

    assert f"{SERIAL}-signal-quality" in by_id
    humidity = by_id[f"{SERIAL}-humidity"]
    temperature = by_id[f"{SERIAL}-room-temperature"]
    assert isinstance(humidity, BoschComBaconApSensor)
    assert isinstance(temperature, BoschComBaconApSensor)
    assert humidity.native_value == 62
    assert temperature.native_value == 18.5
    assert isinstance(by_id[f"{SERIAL}-laundry-end"], BoschComBaconLaundryEndSensor)
    # No AC-only sensors.
    assert not any("energy" in uid for uid in by_id)


def test_laundry_end_sensor():
    """The end time while a timer is armed; unknown for constant or no timer."""
    armed = BoschComBaconLaundryEndSensor(
        _coordinator(reported={**DH_REPORTED, "laundryModeTimestamp": NOW}),
        MagicMock(),
    )
    assert armed.native_value == datetime.fromtimestamp(NOW, timezone.utc)
    constant = BoschComBaconLaundryEndSensor(_coordinator(), MagicMock())
    assert constant.native_value is None
    missing = BoschComBaconLaundryEndSensor(_coordinator(reported={}), MagicMock())
    assert missing.native_value is None


# --- laundry timer --------------------------------------------------------------


def _laundry(end):
    return _coordinator(
        reported={**DH_REPORTED, "opMode": "laundry", "laundryModeTimestamp": end}
    )


async def test_number_platform_adds_the_laundry_timer(hass):
    """Only a dehumidifier gets the laundry timer."""
    added, _ = await _run_setup(hass, number_async_setup_entry, _coordinator())
    assert [type(e) for e in added] == [BoschComBaconLaundryTimerNumber]
    assert added[0].unique_id == f"{SERIAL}-laundry-timer"
    assert (added[0].native_min_value, added[0].native_max_value) == (0, 12)


@pytest.mark.parametrize(
    ("end", "expected"),
    [
        (NOW + 3 * 3600, 3),
        (NOW + 2 * 3600 + 1, 3),  # rounded up: the app shows the end time
        (NOW + 60, 1),
        (NOW - 60, 0),  # expired
        (0, 0),  # constant drying
        (None, None),
    ],
)
def test_laundry_timer_remaining_hours(end, expected):
    """The value is the whole hours left on the armed timer."""
    reported = {**DH_REPORTED, "opMode": "laundry", "laundryModeTimestamp": end}
    if end is None:
        del reported["laundryModeTimestamp"]
    entity = BoschComBaconLaundryTimerNumber(_coordinator(reported=reported))
    with patch("custom_components.bosch_homecom.number.time.time", return_value=NOW):
        assert entity.native_value == expected


async def test_laundry_timer_writes_hours_and_is_laundry_only():
    """Setting hours calls the facade; outside laundry mode it is unavailable."""
    coordinator = _laundry(0)
    entity = BoschComBaconLaundryTimerNumber(coordinator)
    assert entity.available is True

    await entity.async_set_native_value(3.0)
    coordinator.bhc.async_set_laundry_timer.assert_awaited_once_with(3)
    coordinator.async_request_refresh.assert_awaited_once()

    assert BoschComBaconLaundryTimerNumber(_coordinator()).available is False


# --- switches -------------------------------------------------------------------


async def test_switch_platform_child_lock_and_display_disabled(hass):
    """Child lock is a config switch; display is disabled by default on a DH."""
    added, _ = await _run_setup(hass, switch_async_setup_entry, _coordinator())
    by_id = {e.unique_id: e for e in added}

    assert set(by_id) == {f"{SERIAL}-bacon_child_lock", f"{SERIAL}-bacon_display"}
    assert by_id[f"{SERIAL}-bacon_child_lock"].entity_registry_enabled_default
    assert not by_id[f"{SERIAL}-bacon_display"].entity_registry_enabled_default


def test_display_switch_stays_enabled_on_a_purifier():
    """The purifier's display switch is unaffected."""
    switch = BoschComBaconFeatureSwitch(
        _coordinator(device_type=BACON_AP_TYPE), "displayEnabled"
    )
    assert switch.entity_registry_enabled_default


# --- registry cleanup -----------------------------------------------------------


async def test_remove_misfiled_dh_entities(hass):
    """The climate entity goes; room-temperature stays, even before topics/sensor."""
    registry = er.async_get(hass)
    registry.async_get_or_create("climate", DOMAIN, f"{SERIAL}-climate")
    registry.async_get_or_create("sensor", DOMAIN, f"{SERIAL}-room-temperature")
    registry.async_get_or_create("climate", DOMAIN, "86DM-OTHER-climate")

    _async_remove_misfiled_bacon_entities(registry, _coordinator(sensor={}))

    assert registry.async_get_entity_id("climate", DOMAIN, f"{SERIAL}-climate") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{SERIAL}-room-temperature")
    assert registry.async_get_entity_id("climate", DOMAIN, "86DM-OTHER-climate")


async def test_remove_misfiled_entities_leaves_an_ac_alone(hass):
    """An AC's climate entity is its own."""
    registry = er.async_get(hass)
    registry.async_get_or_create("climate", DOMAIN, f"{SERIAL}-climate")

    _async_remove_misfiled_bacon_entities(
        registry, _coordinator(device_type=BACON_RAC_TYPE)
    )

    assert registry.async_get_entity_id("climate", DOMAIN, f"{SERIAL}-climate")
