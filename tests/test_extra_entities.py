"""Tests for extra K40 endpoint entities (sensor, select, button, number)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from homecom_alt import ApiError, BHCDeviceK40
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bosch_homecom.button import BoschComK40DhwChargeButton
from custom_components.bosch_homecom.const import (
    CONF_DEVICES,
    CONF_REFRESH,
    DOMAIN,
    HC_TUNE_ENDPOINTS,
    HC_TUNE_POLL_INTERVAL,
    ICOM_HC_TUNE_KEYS,
    K40_HC_TUNE_KEYS,
    RECORDINGS_PREVIOUS_DAY_TRIES,
)
from custom_components.bosch_homecom.coordinator import (
    BoschComModuleCoordinatorIcom,
    BoschComModuleCoordinatorK40,
)
from custom_components.bosch_homecom.number import (
    BoschComK40DhwChargeDurationNumber,
    BoschComK40HcTuneNumber,
    _build_k40_hc_tune_numbers,
)
from custom_components.bosch_homecom.select import (
    BoschComK40ExtraSelect,
    BoschComK40HcControlTypeSelect,
    _build_k40_hc_control_type_selects,
)
from custom_components.bosch_homecom.sensor import (
    COMPRESSOR_STATUS_OPTIONS,
    BoschComK40CompressorStatusSensor,
    BoschComK40ExtraSensor,
    BoschComK40HeatDemandSensor,
    BoschComK40RecordingSensor,
    BoschComK40StartCountsSensor,
    async_setup_entry as sensor_async_setup_entry,
)


@pytest.fixture
def device():
    """Fixture for K40 device data."""
    return {"deviceId": "102128202", "deviceType": "k40"}


@pytest.fixture
def firmware():
    """Fixture for firmware data."""
    return {"value": "14.00.03"}


@pytest.fixture
def entry():
    """Fixture for config entry."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="test-user",
        unique_id="test-user",
        data={
            CONF_DEVICES: {"102128202_k40": True},
            CONF_REFRESH: "mock_refresh",
            "token": "mock_token",
            "username": "test-user",
            "code": "valid_code",
        },
    )


def _make_k40_data():
    """Create a minimal BHCDeviceK40."""
    fields = BHCDeviceK40.__dataclass_fields__
    kwargs = {
        "device": "102128202",
        "firmware": [],
        "notifications": [],
        "holiday_mode": {},
        "away_mode": {},
        "power_limitation": {},
        "outdoor_temp": {},
        "heat_sources": {},
        "dhw_circuits": {},
        "heating_circuits": {},
        "ventilation": {},
        "zones": {},
        "flame_indication": {},
        "energy_history": {},
        "indoor_humidity": {},
        "devices": {},
    }
    for optional in ("hourly_energy_history", "energy_gas_unit", "pool"):
        if optional in fields:
            kwargs[optional] = {}
    return BHCDeviceK40(**kwargs)


SAMPLE_EXTRA_DATA = {
    "additional_heater": {
        "id": "/heatSources/additionalHeater/operationMode",
        "type": "stringValue",
        "writeable": 1,
        "value": "auto",
        "allowedValues": ["off", "manual", "auto"],
    },
    "silent_mode": {
        "id": "/system/silentMode/enabled",
        "type": "stringValue",
        "writeable": 1,
        "value": "off",
        "allowedValues": ["off", "auto", "on"],
    },
    "dhw_charge": {
        "id": "/dhwCircuits/dhw1/charge",
        "type": "stringValue",
        "writeable": 1,
        "value": "stop",
        "allowedValues": ["start", "stop"],
    },
    "dhw_charge_duration": {
        "id": "/dhwCircuits/dhw1/chargeDuration",
        "type": "floatValue",
        "writeable": 1,
        "value": 60.0,
        "unitOfMeasure": "mins",
        "minValue": 60.0,
        "maxValue": 2880.0,
    },
    "heat_demand": {
        "id": "/heatSources/actualHeatDemand",
        "type": "arrayData",
        "writeable": 0,
        "allowedValues": ["", "ch", "dhw", "frost"],
        "values": ["dhw"],
    },
    "modulation": {
        "id": "/heatSources/actualModulation",
        "type": "floatValue",
        "writeable": 0,
        "value": 45.0,
        "unitOfMeasure": "%",
    },
    "supply_temp": {
        "id": "/heatSources/actualSupplyTemperature",
        "type": "floatValue",
        "writeable": 0,
        "value": 41.8,
        "unitOfMeasure": "C",
    },
    "return_temp": {
        "id": "/heatSources/returnTemperature",
        "type": "floatValue",
        "writeable": 0,
        "value": 40.0,
        "unitOfMeasure": "C",
    },
    "system_pressure": {
        "id": "/heatSources/systemPressure",
        "type": "floatValue",
        "writeable": 0,
        "value": 1.8,
        "unitOfMeasure": "bar",
    },
    "working_time": {
        "id": "/heatSources/workingTime/totalSystem",
        "type": "floatValue",
        "writeable": 0,
        "value": 6677759.0,
        "unitOfMeasure": "s",
    },
    "number_of_starts": {
        "id": "/heatSources/hs1/numberOfStarts",
        "type": "emonValue",
        "writeable": 0,
        "values": [{"ch": 149.0}, {"dhw": 47.0}, {"cooling": 0.0}, {"total": 196.0}],
    },
}


SAMPLE_HEAT_SOURCES = {
    "actualModulation": {"value": 45.0, "unitOfMeasure": "%"},
    "actualSupplyTemperature": {"value": 41.8, "unitOfMeasure": "C"},
    "returnTemperature": {"value": 40.0, "unitOfMeasure": "C"},
    "systemPressure": {"value": 1.8, "unitOfMeasure": "bar"},
    "totalWorkingTime": {"value": 6677759.0, "unitOfMeasure": "s"},
    "actualHeatDemand": {
        "allowedValues": ["", "ch", "dhw", "frost"],
        "values": ["dhw"],
    },
    "starts": {
        "values": [{"ch": 149.0}, {"dhw": 47.0}, {"cooling": 0.0}, {"total": 196.0}],
    },
}


def _mock_coordinator(extra_data=None, heat_sources=None):
    """Create a mock K40 coordinator with heat_sources and extra_data."""

    class _Data:
        def __init__(self, hs, dhw):
            self.heat_sources = hs
            self.device = {"deviceId": "102128202", "deviceType": "k40"}
            self.dhw_circuits = dhw

    coordinator = MagicMock()
    coordinator.unique_id = "102128202"
    coordinator.device_info = {"identifiers": {("bosch_homecom", "102128202")}}
    coordinator.extra_data = extra_data if extra_data is not None else SAMPLE_EXTRA_DATA
    coordinator.data = _Data(
        hs=heat_sources if heat_sources is not None else SAMPLE_HEAT_SOURCES,
        dhw=[{"id": "/dhwCircuits/dhw1", "chargeDuration": {"value": 60.0}}],
    )
    coordinator.bhc = MagicMock()
    coordinator.bhc.async_set_dhw_charge = AsyncMock()
    coordinator.bhc.async_set_dhw_charge_duration = AsyncMock()
    coordinator.bhc.async_put_additional_heater_mode = AsyncMock()
    coordinator.bhc.async_put_silent_mode = AsyncMock()
    coordinator.async_request_refresh = AsyncMock()
    coordinator.async_set_hc_tune = AsyncMock()
    return coordinator


def _mock_hc_tune(bhc, **kwargs):
    """Give ``bhc`` awaitable HC tune getters; a plain MagicMock is not."""
    kwargs.setdefault("return_value", None)
    for getter, _setter in HC_TUNE_ENDPOINTS.values():
        setattr(bhc, getter, AsyncMock(**kwargs))


# ===================================================================
# Coordinator tests
# ===================================================================


@pytest.mark.asyncio
async def test_k40_coordinator_fetches_extra_endpoints(hass, entry, device, firmware):
    """K40 coordinator fetches all extra endpoints via public library getters."""
    entry.add_to_hass(hass)
    bhc = MagicMock()
    bhc.get_token = AsyncMock()
    bhc.async_update = AsyncMock(return_value=_make_k40_data())
    bhc.async_get_additional_heater_mode = AsyncMock(return_value={"value": "auto"})
    bhc.async_get_silent_mode = AsyncMock(return_value={"value": "off"})
    bhc.async_get_dhw_charge_duration = AsyncMock(return_value={"value": 60.0})
    bhc.async_request_bulk = AsyncMock(return_value={})
    _mock_hc_tune(bhc)

    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )
    await coordinator._async_update_data()

    bhc.async_get_additional_heater_mode.assert_awaited_once()
    bhc.async_get_silent_mode.assert_awaited_once()
    bhc.async_get_dhw_charge_duration.assert_awaited_once()
    for key in BoschComModuleCoordinatorK40.EXTRA_KEYS:
        assert coordinator.extra_data.get(key) is not None


@pytest.mark.asyncio
async def test_k40_coordinator_extra_endpoint_failure_graceful(
    hass, entry, device, firmware
):
    """A failing endpoint doesn't crash the update; its value becomes None."""
    from homecom_alt import ApiError

    entry.add_to_hass(hass)
    bhc = MagicMock()
    bhc.get_token = AsyncMock()
    bhc.async_update = AsyncMock(return_value=_make_k40_data())
    bhc.async_get_additional_heater_mode = AsyncMock(side_effect=ApiError("boom"))
    bhc.async_get_silent_mode = AsyncMock(side_effect=ApiError("boom"))
    bhc.async_get_dhw_charge_duration = AsyncMock(side_effect=ApiError("boom"))
    bhc.async_request_bulk = AsyncMock(side_effect=ApiError("boom"))
    _mock_hc_tune(bhc, side_effect=ApiError("boom"))

    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )
    data = await coordinator._async_update_data()

    assert data is not None
    for key in BoschComModuleCoordinatorK40.EXTRA_KEYS:
        assert coordinator.extra_data[key] is None


@pytest.mark.asyncio
async def test_icom_coordinator_shares_extra_endpoints(hass, entry, firmware):
    """ICOM coordinator shares the extra-endpoint mixin, so ICOM is supported."""
    entry.add_to_hass(hass)
    icom_device = {"deviceId": "102128202", "deviceType": "icom"}
    bhc = MagicMock()
    bhc.get_token = AsyncMock()
    bhc.async_get_additional_heater_mode = AsyncMock(
        return_value={"value": "auto", "allowedValues": ["off", "auto"]}
    )
    bhc.async_get_silent_mode = AsyncMock(return_value={"value": "off"})
    bhc.async_get_dhw_charge_duration = AsyncMock(return_value={"value": 60.0})

    coordinator = BoschComModuleCoordinatorIcom(
        hass, bhc, icom_device, firmware, entry, auth_provider=False
    )
    assert hasattr(coordinator, "extra_data")
    await coordinator._fetch_extra_endpoints()

    for key in BoschComModuleCoordinatorIcom.EXTRA_KEYS:
        assert coordinator.extra_data.get(key) is not None


# ===================================================================
# Energy recordings tests (_fetch_recordings)
# ===================================================================


def _make_recording_payload(hourly_kwh: list[float]) -> dict:
    """Build a Bosch yRecording payload with the given hourly buckets."""
    return {
        "type": "yRecording",
        "unitOfMeasure": "kWh",
        "recording": [{"y": v, "c": 1} for v in hourly_kwh],
    }


@pytest.mark.asyncio
async def test_k40_coordinator_fetches_recordings(hass, entry, device, firmware):
    """K40 coordinator sums hourly buckets from /recordings/emon/* endpoints."""
    entry.add_to_hass(hass)

    # Distinguishable payloads: sum for kWh, avg (y/c) for supply temperature
    def _bulk_response(dev_id, paths):
        assert dev_id == "102128202"
        # 16 emon + 1 actualSupplyTemperature + 4 icom total/energyMonitoring
        assert len(paths) == 21
        result = {}
        for p in paths:
            if "emon/total/ventilation" in p:
                result[p] = _make_recording_payload([0.04, 0.04, 0.04, 0.05])  # 0.17
            elif "emon/total/compressor" in p:
                result[p] = _make_recording_payload([1.5, 2.0, 0.5])  # 4.0
            elif "actualSupplyTemperature" in p:
                # Avg aggregation: y/c per bucket, then overall sum(y)/sum(c)
                # 2700/100 = 27.0, 4500/150 = 30.0. Overall 7200/250 = 28.80
                result[p] = {
                    "type": "yRecording",
                    "unitOfMeasure": "C",
                    "recording": [
                        {"y": 2700.0, "c": 100},
                        {"y": 4500.0, "c": 150},
                    ],
                }
        return result

    bhc = MagicMock()
    bhc.get_token = AsyncMock()
    bhc.async_update = AsyncMock(return_value=_make_k40_data())
    bhc.async_get_additional_heater_mode = AsyncMock(return_value={"value": "auto"})
    bhc.async_get_silent_mode = AsyncMock(return_value={"value": "off"})
    bhc.async_get_dhw_charge_duration = AsyncMock(return_value={"value": 60.0})
    _mock_hc_tune(bhc)
    bhc.async_request_bulk = AsyncMock(side_effect=_bulk_response)

    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )
    await coordinator._async_update_data()

    # Successful fetches produced expected values
    assert coordinator.recordings["energy_ventilation_total"] == 0.17
    assert coordinator.recordings["energy_compressor_total"] == 4.0
    # Avg-aggregation: sum(y)=7200 / sum(c)=250 = 28.80
    assert coordinator.recordings["supply_temp_avg_today"] == 28.80
    # Endpoints not in the response keep no value at all (dict absence)
    assert "heat_produced_total" not in coordinator.recordings


@pytest.mark.asyncio
async def test_k40_coordinator_recordings_rate_limited(hass, entry, device, firmware):
    """Second update within the interval must not re-fetch energy recordings."""
    entry.add_to_hass(hass)
    bhc = MagicMock()
    bhc.get_token = AsyncMock()
    bhc.async_update = AsyncMock(return_value=_make_k40_data())
    bhc.async_get_additional_heater_mode = AsyncMock(return_value={"value": "auto"})
    bhc.async_get_silent_mode = AsyncMock(return_value={"value": "off"})
    bhc.async_get_dhw_charge_duration = AsyncMock(return_value={"value": 60.0})
    _mock_hc_tune(bhc)
    bhc.async_request_bulk = AsyncMock(return_value={})

    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )
    await coordinator._async_update_data()
    await coordinator._async_update_data()
    await coordinator._async_update_data()

    # First call fetches; subsequent calls within the 1h interval don't.
    assert bhc.async_request_bulk.await_count == 1


@pytest.mark.asyncio
async def test_k40_coordinator_recordings_failure_keeps_last_good(
    hass, entry, device, firmware
):
    """On API failure, previous good values are retained (no reset to zero/None)."""
    from homecom_alt import ApiError

    entry.add_to_hass(hass)
    bhc = MagicMock()
    bhc.get_token = AsyncMock()
    bhc.async_update = AsyncMock(return_value=_make_k40_data())
    bhc.async_get_additional_heater_mode = AsyncMock(return_value={"value": "auto"})
    bhc.async_get_silent_mode = AsyncMock(return_value={"value": "off"})
    bhc.async_get_dhw_charge_duration = AsyncMock(return_value={"value": 60.0})
    _mock_hc_tune(bhc)
    bhc.async_request_bulk = AsyncMock(side_effect=ApiError("network dead"))

    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )
    # Seed a known-good value that should survive the failure
    coordinator.recordings["energy_compressor_total"] = 42.0

    data = await coordinator._async_update_data()

    assert data is not None
    # Value preserved through the failed fetch — no reset
    assert coordinator.recordings["energy_compressor_total"] == 42.0


@pytest.mark.asyncio
async def test_k40_coordinator_recordings_skips_future_slots(
    hass, entry, device, firmware
):
    """Placeholders with c<=0 (future / unpopulated hours) must not be counted.

    Regression for the bug reported by @ombuyse in PR #155: the Buderus
    Logatherm WLW166i returns ``{"c": 0, "y": 1.0}`` for every hour of the
    current day that is not yet populated. Both ``sum`` and ``avg``
    aggregations must skip those entries.
    """
    entry.add_to_hass(hass)

    def _bulk_response(dev_id, paths):
        result = {}
        for p in paths:
            if "emon/total/compressor" in p:
                # 3 real hours totalling 9 kWh, followed by 11 c=0 y=1 slots.
                # Bug: 9 + 11 = 20. Fixed: 9.
                real = [{"y": 3.0, "c": 1}, {"y": 2.0, "c": 1}, {"y": 4.0, "c": 1}]
                future = [{"y": 1.0, "c": 0}] * 11
                result[p] = {
                    "type": "yRecording",
                    "unitOfMeasure": "kWh",
                    "recording": real + future,
                }
            elif "actualSupplyTemperature" in p:
                # 2 real buckets averaging to 28.0, one c=0 y=999 placeholder.
                # Bug: (2700+4500+999)/(100+150) = 32.796. Fixed: 7200/250 = 28.80.
                result[p] = {
                    "type": "yRecording",
                    "unitOfMeasure": "C",
                    "recording": [
                        {"y": 2700.0, "c": 100},
                        {"y": 4500.0, "c": 150},
                        {"y": 999.0, "c": 0},
                    ],
                }
        return result

    bhc = MagicMock()
    bhc.get_token = AsyncMock()
    bhc.async_update = AsyncMock(return_value=_make_k40_data())
    bhc.async_get_additional_heater_mode = AsyncMock(return_value={"value": "auto"})
    bhc.async_get_silent_mode = AsyncMock(return_value={"value": "off"})
    bhc.async_get_dhw_charge_duration = AsyncMock(return_value={"value": 60.0})
    _mock_hc_tune(bhc)
    bhc.async_request_bulk = AsyncMock(side_effect=_bulk_response)

    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )
    await coordinator._async_update_data()

    # Sum aggregation: only the 3 real hours count.
    assert coordinator.recordings["energy_compressor_total"] == 9.0
    # Avg aggregation: only the 2 real buckets count, placeholder ignored.
    assert coordinator.recordings["supply_temp_avg_today"] == 28.80


# ---------------------------------------------------------------------------
# Issue #178: icom serves its energy under total/energyMonitoring/*, not emon/*
# ---------------------------------------------------------------------------


def _minute_sum_payload(hourly_y: list[tuple[float, int]]) -> dict:
    """An icom yRecording: y is a sum of per-minute samples, c their count."""
    return {
        "type": "yRecording",
        "sampleRate": "P1H",
        "recording": [{"y": y, "c": c} for y, c in hourly_y],
    }


@pytest.mark.asyncio
async def test_icom_coordinator_aggregates_energy_monitoring_per_minute(
    hass, entry, firmware
):
    """The icom branch is summed as y/60 per hour, the emon keys stay absent.

    Modelled on the capture in #178: y is a multiple of 60 even for an hour
    with 59 samples, so y/60 is the hour's kWh (y/c would give 2.03).
    """
    entry.add_to_hass(hass)

    def _bulk_response(dev_id, paths):
        result = {}
        for p in paths:
            if "total/energyMonitoring/compressor" in p:
                result[p] = _minute_sum_payload([(0, 60), (60, 60), (120, 59)])
            elif "total/energyMonitoring/consumedEnergy" in p:
                result[p] = _minute_sum_payload([(0, 60), (60, 60), (120, 59)])
            elif "total/energyMonitoring/outputProduced" in p:
                result[p] = _minute_sum_payload([(120, 60), (240, 60), (120, 59)])
            elif "total/energyMonitoring/eheater" in p:
                result[p] = _minute_sum_payload([(0, 60), (0, 60), (0, 59)])
            # emon/* and actualSupplyTemperature: this device has no such paths.
        return result

    bhc = MagicMock()
    bhc.async_request_bulk = AsyncMock(side_effect=_bulk_response)
    coordinator = BoschComModuleCoordinatorIcom(
        hass,
        bhc,
        {"deviceId": "102128202", "deviceType": "icom"},
        firmware,
        entry,
        auth_provider=False,
    )

    await coordinator._fetch_recordings()

    assert coordinator.recordings == {
        "energy_compressor_total": 3.0,
        "energy_consumed_total": 3.0,
        "heat_produced_total": 8.0,
        "energy_eheater_total": 0.0,
    }


# ---------------------------------------------------------------------------
# Issue #178: the day's last hour arrives after midnight
# ---------------------------------------------------------------------------


def _recordings_by_day(filled: dict[str, int], requested: list[str]):
    """Bulk answers with ``filled[day]`` hourly compressor buckets of 0.5 kWh."""

    def _bulk(dev_id, paths):
        day = paths[0].rsplit("interval=", 1)[1]
        requested.append(day)
        return {
            p: _make_recording_payload([0.5] * filled[day])
            for p in paths
            if "emon/total/compressor" in p
        }

    return _bulk


def _recordings_coordinator(hass, entry, device, firmware, bulk):
    bhc = MagicMock()
    bhc.async_request_bulk = AsyncMock(side_effect=bulk)
    return BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )


@pytest.mark.asyncio
async def test_recordings_finish_the_previous_day_after_midnight(
    hass, entry, device, firmware, freezer
):
    """The day's last hour arrives after midnight and still reaches HA."""
    entry.add_to_hass(hass)
    filled = {"2026-10-15": 23, "2026-10-16": 1}
    requested: list[str] = []
    coordinator = _recordings_coordinator(
        hass, entry, device, firmware, _recordings_by_day(filled, requested)
    )
    midnight = dt_util.start_of_local_day(date(2026, 10, 16))

    freezer.move_to(midnight - timedelta(minutes=20))
    await coordinator._fetch_recordings()
    assert coordinator.recordings["energy_compressor_total"] == 11.5

    # 00:40: the 23:00 bucket is still missing, so the sensor keeps yesterday.
    freezer.move_to(midnight + timedelta(minutes=40))
    await coordinator._fetch_recordings()
    assert requested[-1] == "2026-10-15"
    assert coordinator.recordings["energy_compressor_total"] == 11.5

    # 01:40: it has arrived, so the full day reaches HA ...
    filled["2026-10-15"] = 24
    freezer.move_to(midnight + timedelta(hours=1, minutes=40))
    await coordinator._fetch_recordings()
    assert requested[-1] == "2026-10-15"
    assert coordinator.recordings["energy_compressor_total"] == 12.0

    # ... and today's values follow on the next poll, not an hour later.
    freezer.tick(timedelta(minutes=1))
    await coordinator._fetch_recordings()
    assert requested[-1] == "2026-10-16"
    assert coordinator.recordings["energy_compressor_total"] == 0.5


@pytest.mark.asyncio
async def test_recordings_give_up_on_a_previous_day_that_never_completes(
    hass, entry, device, firmware, freezer
):
    """A last hour that never fills holds yesterday's total only for a while."""
    entry.add_to_hass(hass)
    filled = {"2026-10-15": 23, "2026-10-16": 2}
    requested: list[str] = []
    coordinator = _recordings_coordinator(
        hass, entry, device, firmware, _recordings_by_day(filled, requested)
    )
    midnight = dt_util.start_of_local_day(date(2026, 10, 16))

    freezer.move_to(midnight - timedelta(minutes=20))
    await coordinator._fetch_recordings()
    for hour in range(RECORDINGS_PREVIOUS_DAY_TRIES):
        freezer.move_to(midnight + timedelta(hours=hour, minutes=40))
        await coordinator._fetch_recordings()
        assert requested[-1] == "2026-10-15"

    freezer.tick(timedelta(minutes=1))
    await coordinator._fetch_recordings()
    assert requested[-1] == "2026-10-16"
    assert coordinator.recordings["energy_compressor_total"] == 1.0


@pytest.mark.asyncio
async def test_recordings_read_today_after_a_longer_gap(
    hass, entry, device, firmware, freezer
):
    """Only the day right before is finished; an older one is left alone."""
    entry.add_to_hass(hass)
    requested: list[str] = []
    coordinator = _recordings_coordinator(
        hass,
        entry,
        device,
        firmware,
        _recordings_by_day({"2026-10-16": 1}, requested),
    )
    coordinator._recordings_day = date(2026, 10, 14)

    freezer.move_to(dt_util.start_of_local_day(date(2026, 10, 16)))
    await coordinator._fetch_recordings()

    assert requested == ["2026-10-16"]


@pytest.mark.asyncio
async def test_recordings_day_needs_samples_in_its_last_hour(
    hass, entry, device, firmware
):
    """A placeholder (``c: 0``) or a missing bucket leaves the day incomplete."""
    entry.add_to_hass(hass)
    coordinator = _recordings_coordinator(hass, entry, device, firmware, None)
    day = date(2026, 10, 15)
    path = f"/recordings/heatSources/emon/total/compressor?interval={day}"
    placeholder = {
        "type": "yRecording",
        "recording": [{"y": 0.5, "c": 1}] * 23 + [{"y": 1.0, "c": 0}],
    }

    assert coordinator._store_recordings({path: placeholder}, day) is False
    assert coordinator.recordings["energy_compressor_total"] == 11.5
    assert (
        coordinator._store_recordings({path: _make_recording_payload([0.5] * 23)}, day)
        is False
    )
    assert (
        coordinator._store_recordings({path: _make_recording_payload([0.5] * 24)}, day)
        is True
    )
    assert coordinator._store_recordings({}, day) is False


@pytest.mark.asyncio
async def test_recordings_day_length_follows_dst(hass, entry, device, firmware):
    """A DST day has 23 or 25 buckets; the test harness runs in US/Pacific."""
    entry.add_to_hass(hass)
    coordinator = _recordings_coordinator(hass, entry, device, firmware, None)

    long_day = date(2026, 11, 1)  # clocks go back: 25 hours
    path = f"/recordings/heatSources/emon/total/compressor?interval={long_day}"
    assert (
        coordinator._store_recordings(
            {path: _make_recording_payload([0.5] * 24)}, long_day
        )
        is False
    )
    assert (
        coordinator._store_recordings(
            {path: _make_recording_payload([0.5] * 25)}, long_day
        )
        is True
    )

    short_day = date(2026, 3, 8)  # clocks go forward: 23 hours
    path = f"/recordings/heatSources/emon/total/compressor?interval={short_day}"
    assert (
        coordinator._store_recordings(
            {path: _make_recording_payload([0.5] * 23)}, short_day
        )
        is True
    )


async def _k40_platform(hass, entry, device, firmware, recordings):
    """Run the sensor platform for a K40 whose recordings fetch served ``recordings``.

    Returns the added entities (the list keeps growing when the pending
    listener adds more) and the coordinator.
    """
    entry.add_to_hass(hass)
    bhc = MagicMock()
    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )
    # Shape the data as a refresh would: the coordinator swaps in its device dict.
    coordinator.async_set_updated_data(coordinator._build_device_data(_make_k40_data()))
    coordinator.recordings.update(recordings)
    entry.runtime_data = [coordinator]
    entities: list = []
    await sensor_async_setup_entry(hass, entry, entities.extend)
    return entities, coordinator


def _recording_ids(entities) -> set[str]:
    return {e.unique_id for e in entities if isinstance(e, BoschComK40RecordingSensor)}


@pytest.mark.asyncio
async def test_recording_sensors_only_for_served_keys(hass, entry, device, firmware):
    """Only recordings the device actually served get a sensor at setup."""
    entities, coordinator = await _k40_platform(
        hass,
        entry,
        device,
        firmware,
        {"energy_compressor_total": 4.0, "heat_produced_total": 8.0},
    )

    assert _recording_ids(entities) == {
        "102128202-energy_compressor_total",
        "102128202-heat_produced_total",
    }
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_recording_sensor_missing_at_setup_is_added_later(
    hass, entry, device, firmware
):
    """A key that shows up on a later fetch gets its sensor then, exactly once."""
    entities, coordinator = await _k40_platform(
        hass, entry, device, firmware, {"energy_compressor_total": 4.0}
    )
    assert "102128202-energy_consumed_total" not in _recording_ids(entities)

    coordinator.recordings["energy_consumed_total"] = 3.0
    coordinator.async_update_listeners()
    assert "102128202-energy_consumed_total" in _recording_ids(entities)

    # Still pending keys do not appear, and an added one is not added twice.
    count = len(entities)
    coordinator.async_update_listeners()
    assert len(entities) == count
    assert "102128202-heat_produced_dhw" not in _recording_ids(entities)
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_no_recording_sensors_when_nothing_served(hass, entry, device, firmware):
    """A device without recordings gets none, instead of 14 unknown ones."""
    entities, coordinator = await _k40_platform(hass, entry, device, firmware, {})

    assert _recording_ids(entities) == set()
    await coordinator.async_shutdown()


# ===================================================================
# Sensor entity tests
# ===================================================================


def test_float_sensor_value():
    """Test BoschComK40ExtraSensor returns correct value."""
    coordinator = _mock_coordinator()
    sensor = BoschComK40ExtraSensor(
        coordinator,
        "actualModulation",
        "compressor_modulation",
        "compressor_modulation",
    )
    assert sensor.native_value == 45.0


def test_float_sensor_none_when_no_data():
    """Test BoschComK40ExtraSensor returns None when no data."""
    coordinator = _mock_coordinator(heat_sources={"actualModulation": None})
    sensor = BoschComK40ExtraSensor(
        coordinator,
        "actualModulation",
        "compressor_modulation",
        "compressor_modulation",
    )
    assert sensor.native_value is None


def test_heat_demand_sensor_active():
    """Test heat demand sensor shows active demand."""
    coordinator = _mock_coordinator()
    sensor = BoschComK40HeatDemandSensor(coordinator)
    assert sensor.native_value == "dhw"


def test_heat_demand_sensor_idle():
    """Test heat demand sensor shows idle when no demand."""
    hs = dict(SAMPLE_HEAT_SOURCES)
    hs["actualHeatDemand"] = {"values": [""]}
    coordinator = _mock_coordinator(heat_sources=hs)
    sensor = BoschComK40HeatDemandSensor(coordinator)
    assert sensor.native_value == "idle"


@pytest.mark.parametrize("value", COMPRESSOR_STATUS_OPTIONS)
def test_compressor_status_sensor_states(value):
    """Every value the cloud lists in allowedValues is a valid enum state."""
    coordinator = _mock_coordinator(
        heat_sources={
            "compressorStatus": {
                "id": "/heatSources/compressor/status",
                "type": "stringValue",
                "value": value,
                "allowedValues": COMPRESSOR_STATUS_OPTIONS,
            }
        }
    )
    sensor = BoschComK40CompressorStatusSensor(coordinator)
    assert sensor.native_value == value
    assert sensor.unique_id == "102128202-compressor_status"


@pytest.mark.parametrize(
    "heat_sources",
    [
        {},
        {"compressorStatus": {}},
        {"compressorStatus": {"value": "standby"}},
        {"compressorStatus": ["off"]},
    ],
)
def test_compressor_status_sensor_unknown(heat_sources):
    """A missing or unlisted value is None, not an invalid enum state."""
    coordinator = _mock_coordinator(heat_sources=heat_sources)
    assert BoschComK40CompressorStatusSensor(coordinator).native_value is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("heat_sources", "created"),
    [({"compressorStatus": {"value": "defrost"}}, True), ({}, False)],
)
async def test_compressor_status_sensor_only_when_served(
    hass, entry, device, firmware, heat_sources, created
):
    """The sensor is created only when the cloud serves the resource."""
    entry.add_to_hass(hass)
    coordinator = BoschComModuleCoordinatorK40(
        hass, MagicMock(), device, firmware, entry, auth_provider=False
    )
    coordinator.async_set_updated_data(
        coordinator._build_device_data(
            replace(_make_k40_data(), heat_sources=heat_sources)
        )
    )
    entry.runtime_data = [coordinator]
    entities: list = []
    await sensor_async_setup_entry(hass, entry, entities.extend)

    sensors = [e for e in entities if isinstance(e, BoschComK40CompressorStatusSensor)]
    assert len(sensors) == (1 if created else 0)
    await coordinator.async_shutdown()


def test_start_counts_sensor():
    """Test start counts sensor returns total."""
    coordinator = _mock_coordinator()
    sensor = BoschComK40StartCountsSensor(coordinator)
    assert sensor.native_value == 196.0


def test_start_counts_attributes():
    """Test start counts sensor has per-domain attributes."""
    coordinator = _mock_coordinator()
    sensor = BoschComK40StartCountsSensor(coordinator)
    attrs = sensor.extra_state_attributes
    assert attrs["ch"] == 149.0
    assert attrs["dhw"] == 47.0
    assert attrs["total"] == 196.0


# ===================================================================
# Select entity tests
# ===================================================================


def test_extra_select_current_option():
    """Test BoschComK40ExtraSelect returns current value."""
    coordinator = _mock_coordinator()
    select = BoschComK40ExtraSelect(
        coordinator,
        "silent_mode",
        "silent_mode",
        "silent_mode",
        ["off", "auto", "on"],
        "async_put_silent_mode",
    )
    assert select.current_option == "off"


@pytest.mark.asyncio
async def test_extra_select_set_option():
    """BoschComK40ExtraSelect writes via the public library setter."""
    coordinator = _mock_coordinator()
    select = BoschComK40ExtraSelect(
        coordinator,
        "silent_mode",
        "silent_mode",
        "silent_mode",
        ["off", "auto", "on"],
        "async_put_silent_mode",
    )
    await select.async_select_option("on")

    coordinator.bhc.async_put_silent_mode.assert_awaited_once_with("102128202", "on")
    coordinator.async_request_refresh.assert_awaited_once()


# ===================================================================
# Button entity tests
# ===================================================================


@pytest.mark.asyncio
async def test_dhw_charge_button_press():
    """Test DHW charge button sends start command."""
    coordinator = _mock_coordinator()
    button = BoschComK40DhwChargeButton(coordinator)
    await button.async_press()

    coordinator.bhc.async_set_dhw_charge.assert_awaited_once_with(
        "102128202", "dhw1", "start"
    )
    coordinator.async_request_refresh.assert_awaited_once()


# ===================================================================
# Number entity tests
# ===================================================================


def test_dhw_charge_duration_value():
    """Test DHW charge duration number returns correct value."""
    coordinator = _mock_coordinator()
    number = BoschComK40DhwChargeDurationNumber(coordinator)
    assert number.native_value == 60.0


@pytest.mark.asyncio
async def test_dhw_charge_duration_set_value():
    """Test DHW charge duration number sets value via library method."""
    coordinator = _mock_coordinator()
    number = BoschComK40DhwChargeDurationNumber(coordinator)
    await number.async_set_native_value(120.0)

    coordinator.bhc.async_set_dhw_charge_duration.assert_awaited_once_with(
        "102128202", "dhw1", 120
    )
    coordinator.async_request_refresh.assert_awaited_once()


def test_dhw_charge_duration_limits():
    """Test DHW charge duration has correct min/max."""
    coordinator = _mock_coordinator()
    number = BoschComK40DhwChargeDurationNumber(coordinator)
    assert number._attr_native_min_value == 60
    assert number._attr_native_max_value == 2880


# ===================================================================
# Heating-circuit tune settings (HC_TUNE_ENDPOINTS)
# ===================================================================

MAX_FLOW = {
    "value": 35.0,
    "writeable": 1,
    "minValue": 25.0,
    "maxValue": 45.0,
    "stepSize": 1.0,
}
CONTROL_TYPE = {
    "value": "wdcsimplified",
    "writeable": 1,
    "allowedValues": ["wdcsimplified", "wdcoptimized"],
}


def _k40_bhc():
    """A K40 client mock whose HC tune getters report nothing."""
    bhc = MagicMock()
    bhc.get_token = AsyncMock()
    bhc.async_update = AsyncMock(return_value=_make_k40_data())
    bhc.async_get_additional_heater_mode = AsyncMock(return_value=None)
    bhc.async_get_silent_mode = AsyncMock(return_value=None)
    bhc.async_get_dhw_charge_duration = AsyncMock(return_value=None)
    bhc.async_request_bulk = AsyncMock(return_value={})
    _mock_hc_tune(bhc)
    return bhc


@pytest.mark.asyncio
async def test_k40_coordinator_fetches_hc_tune(hass, entry, device, firmware):
    """Each setting is read for hc1; one the device lacks is stored as None."""
    entry.add_to_hass(hass)
    bhc = _k40_bhc()
    bhc.async_get_hc_max_flow_temp = AsyncMock(return_value=MAX_FLOW)
    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )

    await coordinator._async_update_data()

    for key in K40_HC_TUNE_KEYS:
        getattr(bhc, HC_TUNE_ENDPOINTS[key][0]).assert_awaited_once_with(
            "102128202", "hc1"
        )
    bhc.async_get_hc_heat_curve_min.assert_not_awaited()
    bhc.async_get_hc_heat_curve_max.assert_not_awaited()
    assert coordinator.extra_data["hc1_max_flow_temp"] == MAX_FLOW
    assert coordinator.extra_data["hc1_eco"] is None


@pytest.mark.asyncio
async def test_k40_coordinator_hc_tune_rate_limited(
    hass, entry, device, firmware, freezer
):
    """The settings are re-read only once HC_TUNE_POLL_INTERVAL has passed."""
    entry.add_to_hass(hass)
    bhc = _k40_bhc()
    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )

    await coordinator._async_update_data()
    freezer.tick(HC_TUNE_POLL_INTERVAL - timedelta(seconds=1))
    await coordinator._async_update_data()
    assert bhc.async_get_hc_max_flow_temp.await_count == 1

    freezer.tick(timedelta(seconds=2))
    await coordinator._async_update_data()
    assert bhc.async_get_hc_max_flow_temp.await_count == 2


@pytest.mark.asyncio
async def test_k40_coordinator_hc_tune_failure_keeps_last_value(
    hass, entry, device, firmware
):
    """A failing read keeps the last good value and retries on the next tick."""
    entry.add_to_hass(hass)
    bhc = _k40_bhc()
    bhc.async_get_hc_max_flow_temp = AsyncMock(return_value=MAX_FLOW)
    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )
    await coordinator._async_update_data()

    _mock_hc_tune(bhc, side_effect=ApiError("boom"))
    coordinator._last_hc_tune_fetch = None
    await coordinator._async_update_data()
    assert coordinator.extra_data["hc1_max_flow_temp"] == MAX_FLOW

    # Every read failed, so the next tick tries again instead of waiting.
    await coordinator._async_update_data()
    assert bhc.async_get_hc_max_flow_temp.await_count == 2


HEAT_CURVE_MIN = {"value": 22.0, "writeable": 1, "minValue": 20.0, "maxValue": 50.0}
HEAT_CURVE_MAX = {"value": 50.0, "writeable": 1, "minValue": 20.0, "maxValue": 60.0}


def _icom_coordinator(hass, bhc, firmware, entry):
    """An icom coordinator on the shared HC tune client mock."""
    return BoschComModuleCoordinatorIcom(
        hass,
        bhc,
        {"deviceId": "102128202", "deviceType": "icom"},
        firmware,
        entry,
        auth_provider=False,
    )


@pytest.mark.asyncio
async def test_icom_coordinator_fetches_only_heat_curve_and_suwi(hass, entry, firmware):
    """ICOM reads its three settings and spends no requests on the K40 rest."""
    entry.add_to_hass(hass)
    bhc = _k40_bhc()
    bhc.async_get_hc_heat_curve_min = AsyncMock(return_value=HEAT_CURVE_MIN)
    coordinator = _icom_coordinator(hass, bhc, firmware, entry)

    await coordinator._fetch_hc_tune()

    for key in ICOM_HC_TUNE_KEYS:
        getattr(bhc, HC_TUNE_ENDPOINTS[key][0]).assert_awaited_once_with(
            "102128202", "hc1"
        )
    for key in set(K40_HC_TUNE_KEYS) - set(ICOM_HC_TUNE_KEYS):
        getattr(bhc, HC_TUNE_ENDPOINTS[key][0]).assert_not_awaited()
        assert key not in coordinator.extra_data
    assert coordinator.extra_data["hc1_heat_curve_min"] == HEAT_CURVE_MIN


@pytest.mark.asyncio
async def test_icom_coordinator_set_heat_curve(hass, entry, firmware):
    """A heat-curve write on ICOM goes through the typed library setter."""
    entry.add_to_hass(hass)
    bhc = _k40_bhc()
    bhc.async_set_hc_heat_curve_min = AsyncMock()
    coordinator = _icom_coordinator(hass, bhc, firmware, entry)
    coordinator.async_request_refresh = AsyncMock()

    await coordinator.async_set_hc_tune("hc1_heat_curve_min", 21.0)

    bhc.async_set_hc_heat_curve_min.assert_awaited_once_with("102128202", "hc1", 21.0)
    coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_k40_coordinator_set_hc_tune(hass, entry, device, firmware):
    """A write uses the typed setter and forces a re-read on the refresh."""
    entry.add_to_hass(hass)
    bhc = _k40_bhc()
    bhc.async_set_hc_max_flow_temp = AsyncMock()
    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )
    await coordinator._async_update_data()
    coordinator.async_request_refresh = AsyncMock()

    await coordinator.async_set_hc_tune("hc1_max_flow_temp", 40.0)

    bhc.async_set_hc_max_flow_temp.assert_awaited_once_with("102128202", "hc1", 40.0)
    assert coordinator._last_hc_tune_fetch is None
    coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_k40_coordinator_set_hc_tune_error(hass, entry, device, firmware):
    """A refused write surfaces as HomeAssistantError and refreshes nothing."""
    entry.add_to_hass(hass)
    bhc = _k40_bhc()
    bhc.async_put_hc_control_type = AsyncMock(side_effect=ApiError("refused"))
    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )
    coordinator.async_request_refresh = AsyncMock()

    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_hc_tune("hc1_control_type", "wdcoptimized")

    coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.parametrize(
    "data",
    [
        None,
        {**MAX_FLOW, "writeable": 0},
        {**MAX_FLOW, "value": None},
        {k: v for k, v in MAX_FLOW.items() if k != "minValue"},
        {k: v for k, v in MAX_FLOW.items() if k != "maxValue"},
    ],
    ids=["unsupported", "read_only", "no_value", "no_min", "no_max"],
)
def test_hc_tune_number_needs_device_limits(data):
    """No entity unless the device reports a writable value and its range."""
    coordinator = _mock_coordinator(extra_data={"hc1_max_flow_temp": data})
    assert _build_k40_hc_tune_numbers(coordinator) == []


def test_hc_tune_number_uses_device_limits():
    """The range comes from the device; the step falls back when it is absent."""
    eco = {"value": 17.0, "writeable": 1, "minValue": 12.0, "maxValue": 19.0}
    coordinator = _mock_coordinator(
        extra_data={"hc1_max_flow_temp": MAX_FLOW, "hc1_eco": eco}
    )

    numbers = {n.translation_key: n for n in _build_k40_hc_tune_numbers(coordinator)}

    assert set(numbers) == {"hc1_max_flow_temp", "hc1_eco"}
    max_flow = numbers["hc1_max_flow_temp"]
    assert max_flow.unique_id == "102128202-hc1_max_flow_temp"
    assert (max_flow.native_min_value, max_flow.native_max_value) == (25.0, 45.0)
    assert max_flow.native_value == 35.0
    assert numbers["hc1_eco"].native_step == 0.5


def test_hc_tune_number_heat_curve():
    """Heat-curve points become numbers with the device's range and a 1° step."""
    coordinator = _mock_coordinator(
        extra_data={
            "hc1_heat_curve_min": HEAT_CURVE_MIN,
            "hc1_heat_curve_max": HEAT_CURVE_MAX,
        }
    )

    numbers = {n.translation_key: n for n in _build_k40_hc_tune_numbers(coordinator)}

    assert set(numbers) == {"hc1_heat_curve_min", "hc1_heat_curve_max"}
    base = numbers["hc1_heat_curve_min"]
    assert base.unique_id == "102128202-hc1_heat_curve_min"
    assert (base.native_min_value, base.native_max_value) == (20.0, 50.0)
    assert base.native_step == 1.0
    assert base.native_value == 22.0
    assert numbers["hc1_heat_curve_max"].native_max_value == 60.0


@pytest.mark.asyncio
async def test_hc_tune_number_set_value():
    """Setting the number writes through the coordinator."""
    coordinator = _mock_coordinator(extra_data={"hc1_max_flow_temp": MAX_FLOW})
    number = BoschComK40HcTuneNumber(
        coordinator, key="hc1_max_flow_temp", min_value=25, max_value=45, step=1
    )

    await number.async_set_native_value(40)

    coordinator.async_set_hc_tune.assert_awaited_once_with("hc1_max_flow_temp", 40.0)


@pytest.mark.parametrize(
    "data",
    [
        None,
        {**CONTROL_TYPE, "writeable": 0},
        {k: v for k, v in CONTROL_TYPE.items() if k != "allowedValues"},
    ],
    ids=["unsupported", "read_only", "no_options"],
)
def test_hc_control_type_select_needs_device_options(data):
    """No select unless the device lists the control types it accepts."""
    coordinator = _mock_coordinator(extra_data={"hc1_control_type": data})
    assert _build_k40_hc_control_type_selects(coordinator) == []


@pytest.mark.asyncio
async def test_hc_control_type_select():
    """The options are the device's own and a choice writes through."""
    coordinator = _mock_coordinator(extra_data={"hc1_control_type": CONTROL_TYPE})
    [select] = _build_k40_hc_control_type_selects(coordinator)
    assert isinstance(select, BoschComK40HcControlTypeSelect)

    assert select.options == ["wdcsimplified", "wdcoptimized"]
    assert select.current_option == "wdcsimplified"
    await select.async_select_option("wdcoptimized")

    coordinator.async_set_hc_tune.assert_awaited_once_with(
        "hc1_control_type", "wdcoptimized"
    )


@pytest.mark.asyncio
async def test_hc_control_type_select_for_hc2():
    """A second circuit gets its own control-type select."""
    coordinator = _mock_coordinator(
        extra_data={
            "hc1_control_type": CONTROL_TYPE,
            "hc2_control_type": {**CONTROL_TYPE, "value": "wdcoptimized"},
        }
    )
    selects = {
        s.translation_key: s for s in _build_k40_hc_control_type_selects(coordinator)
    }

    assert set(selects) == {"hc1_control_type", "hc2_control_type"}
    hc2 = selects["hc2_control_type"]
    assert hc2.unique_id == "102128202-hc2_control_type"
    assert hc2.current_option == "wdcoptimized"
    await hc2.async_select_option("wdcsimplified")

    coordinator.async_set_hc_tune.assert_awaited_once_with(
        "hc2_control_type", "wdcsimplified"
    )


def test_hc_tune_number_for_hc2():
    """The hc2 curve parameter becomes its own number."""
    coordinator = _mock_coordinator(extra_data={"hc2_max_flow_temp": MAX_FLOW})
    numbers = {n.translation_key: n for n in _build_k40_hc_tune_numbers(coordinator)}

    assert set(numbers) == {"hc2_max_flow_temp"}
    assert numbers["hc2_max_flow_temp"].unique_id == "102128202-hc2_max_flow_temp"
    assert numbers["hc2_max_flow_temp"].native_value == 35.0


def _k40_data_with_circuits(*circuits):
    """A K40 payload reporting the given heating circuits."""
    return replace(
        _make_k40_data(),
        heating_circuits=[{"id": f"/heatingCircuits/{c}"} for c in circuits],
    )


def _k40_coordinator_for_circuits(hass, entry, device, firmware, *circuits):
    """A K40 coordinator whose gateway reports ``circuits``."""
    bhc = MagicMock()
    bhc.get_token = AsyncMock()
    bhc.async_update = AsyncMock(return_value=_k40_data_with_circuits(*circuits))
    bhc.async_get_additional_heater_mode = AsyncMock(return_value=None)
    bhc.async_get_silent_mode = AsyncMock(return_value=None)
    bhc.async_get_dhw_charge_duration = AsyncMock(return_value=None)
    bhc.async_request_bulk = AsyncMock(return_value={})
    _mock_hc_tune(bhc)
    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, auth_provider=False
    )
    return coordinator, bhc


@pytest.mark.asyncio
async def test_k40_coordinator_skips_circuits_the_gateway_does_not_report(
    hass, entry, device, firmware
):
    """Tune keys are only fetched for the circuits the gateway lists."""
    entry.add_to_hass(hass)
    coordinator, bhc = _k40_coordinator_for_circuits(
        hass, entry, device, firmware, "hc1"
    )

    await coordinator._async_update_data()

    assert [
        call.args[1] for call in bhc.async_get_hc_max_flow_temp.await_args_list
    ] == ["hc1"]
    assert [call.args[1] for call in bhc.async_get_hc_control_type.await_args_list] == [
        "hc1"
    ]


@pytest.mark.asyncio
async def test_k40_coordinator_fetches_hc2_when_reported(hass, entry, device, firmware):
    """A gateway with a radiator circuit gets the hc2 tune keys too."""
    entry.add_to_hass(hass)
    coordinator, bhc = _k40_coordinator_for_circuits(
        hass, entry, device, firmware, "hc1", "hc2"
    )

    await coordinator._async_update_data()

    assert [
        call.args[1] for call in bhc.async_get_hc_max_flow_temp.await_args_list
    ] == ["hc1", "hc2"]
    assert [call.args[1] for call in bhc.async_get_hc_control_type.await_args_list] == [
        "hc1",
        "hc2",
    ]
