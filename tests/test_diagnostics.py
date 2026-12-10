"""Tests for diagnostics."""

from types import SimpleNamespace

from homeassistant.const import CONF_CODE, CONF_TOKEN, CONF_USERNAME
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bosch_homecom.const import CONF_REFRESH, DOMAIN
from custom_components.bosch_homecom.diagnostics import (
    async_get_config_entry_diagnostics,
)


@pytest.mark.asyncio
async def test_async_get_config_entry_diagnostics_redacts_refresh_token(hass):
    """Test diagnostics redact Bosch auth material, including refresh tokens."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="test-user",
        data={
            CONF_USERNAME: "test-user",
            CONF_CODE: "valid_code",
            CONF_TOKEN: "access_token",
            CONF_REFRESH: "refresh_token",
        },
    )
    entry.add_to_hass(hass)
    entry.runtime_data = [
        SimpleNamespace(
            data=SimpleNamespace(
                device={"deviceId": "123"},
                firmware={"value": "1.0.0"},
                notifications=[],
            )
        )
    ]

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["info"][CONF_USERNAME] == "**REDACTED**"
    assert diagnostics["info"][CONF_CODE] == "**REDACTED**"
    assert diagnostics["info"][CONF_TOKEN] == "**REDACTED**"
    assert diagnostics["info"][CONF_REFRESH] == "**REDACTED**"
    # Non-bacon coordinators dump the pointt fields, not the shadow ones.
    entry_out = diagnostics["data"][0]
    assert "reported" not in entry_out
    assert "firmwares" in entry_out
    assert "stardard_functions" in entry_out


@pytest.mark.asyncio
async def test_async_get_config_entry_diagnostics_dumps_bacon_shadow(hass):
    """Bacon (bacon_rac) devices dump their reported/desired MQTT shadow."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="test-user",
        data={CONF_USERNAME: "test-user", CONF_TOKEN: "access_token"},
    )
    entry.add_to_hass(hass)
    entry.runtime_data = [
        SimpleNamespace(
            data=SimpleNamespace(
                device={"deviceId": "86DM-1", "deviceType": "bacon_rac"},
                firmware="unknown",
                reported={"powerEnabled": True, "opMode": "cool", "tempSetpoint": 23},
                desired={"tempSetpoint": 23},
            )
        )
    ]

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    dumped = diagnostics["data"][0]
    assert dumped["reported"]["opMode"] == "cool"
    assert dumped["reported"]["tempSetpoint"] == 23
    assert dumped["desired"] == {"tempSetpoint": 23}
    # The empty pointt function lists are omitted for bacon devices.
    assert "firmwares" not in dumped
    assert "stardard_functions" not in dumped


@pytest.mark.asyncio
async def test_diagnostics_dump_heating_system_payloads(hass):
    """K30/K40 dumps carry the circuits, so a heating-circuit report is actionable.

    Two reports about a summer/winter field came with dumps that could not show
    it (#170, #186). A RAC payload, which lacks these fields, is unchanged.
    """
    entry = MockConfigEntry(domain=DOMAIN, title="test-user", data={})
    entry.add_to_hass(hass)
    hc = {"id": "/heatingCircuits/hc1", "currentSuWiMode": {"value": "forced"}}
    entry.runtime_data = [
        SimpleNamespace(
            data=SimpleNamespace(
                device={"deviceId": "101912345", "deviceType": "k30"},
                firmware={"value": "1.0.0"},
                notifications=[],
                heat_sources={"pumpType": {"value": "hp"}},
                dhw_circuits=[{"id": "/dhwCircuits/dhw1"}],
                heating_circuits=[hc],
                ventilation=None,
                devices=[{"id": "/devices/thermostat1"}],
            )
        ),
        SimpleNamespace(
            data=SimpleNamespace(
                device={"deviceId": "456", "deviceType": "rac"},
                firmware={},
                notifications=[],
                stardard_functions=[],
            )
        ),
    ]

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    k30, rac = diagnostics["data"]
    assert k30["heating_circuits"] == [hc]
    assert k30["dhw_circuits"] == [{"id": "/dhwCircuits/dhw1"}]
    assert k30["heat_sources"] == {"pumpType": {"value": "hp"}}
    assert k30["ventilation"] is None
    # The thermostat list must not overwrite the device info under "devices",
    # and the gateway id is masked as in the entry info (#252).
    assert k30["devices"] == {"deviceId": "1019***", "deviceType": "k30"}
    assert k30["thermostat_devices"] == [{"id": "/devices/thermostat1"}]
    assert "heating_circuits" not in rac
