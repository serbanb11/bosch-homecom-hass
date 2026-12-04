"""Tests for the optional K 40 RF Local API support.

Covers the options-flow steps where the user enters the gateway details, the
coordinator's local-first behaviour, and the local-only sensors.
"""

import dataclasses
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_TOKEN, CONF_USERNAME
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from homecom_alt import (
    ApiError,
    AuthFailedError,
    BHCDeviceK40,
    BHCDeviceK40Local,
    BHCLocalModule,
    K40Update,
    NotRespondingError,
    ProximityRequiredError,
    TokenStoreFullError,
)
from homecom_alt.const import LOCAL_POLL_RESOURCES
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
)

from custom_components.bosch_homecom import (
    _local_only_devices,
    async_remove_config_entry_device,
)
from custom_components.bosch_homecom.binary_sensor import (
    BoschComK40LocalOnOffSensor,
    BoschComK40LocalPrimaryLowFlowSensor,
    BoschComK40LocalPumpStatusSensor,
    async_setup_entry as binary_sensor_async_setup_entry,
)
from custom_components.bosch_homecom.const import (
    CLOUD_AUTH_FAILURES_BEFORE_REFRESH,
    CONF_DEVICES,
    CONF_LOCAL,
    CONF_LOCAL_GATEWAY,
    CONF_LOCAL_HOST,
    CONF_LOCAL_LOGIN,
    CONF_LOCAL_PASSWORD,
    CONF_LOCAL_REMOVE,
    CONF_LOCAL_TOKEN,
    CONF_LOCAL_TOKEN_ID,
    CONF_REFRESH,
    DOMAIN,
    HC1_FLOW_TEMP_SETPOINT,
    HC1_PUMP_VOLUME_FLOW,
    HC_TUNE_ENDPOINTS,
    HEAT_CARRIER_PUMP_SPEED,
    HEAT_OUTPUT,
    LOCAL_GATEWAY_HARDWARE,
    MAX_CLOUD_FAILURES_WITH_LOCAL,
    PRIMARY_PUMP_VOLUME_FLOW,
)
from custom_components.bosch_homecom.coordinator import (
    BoschComModuleCoordinatorK40,
    _overlay_local,
    local_module_key,
)
from custom_components.bosch_homecom.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.bosch_homecom.local_sensor import (
    LOCAL_OPTIONAL_SENSORS,
    LOCAL_SENSORS,
    BoschComLocalSensor,
    BoschComLocalSourceSensor,
    _emon_field,
    is_low_flow,
)
from custom_components.bosch_homecom.sensor import (
    _add_or_defer,
    _add_pending_sensors_later,
    _emon_part,
    _local_optional_candidates,
    _notifications_state,
)

_FLOW_CLIENT = "custom_components.bosch_homecom.config_flow.HomeComK40Local"
HOST = "192.0.2.10"
GATEWAY = "102128202"
LOCAL_TOKEN = "local-token"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def entry():
    """Config entry with one k40 gateway selected."""
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "user",
            CONF_TOKEN: "cloud-token",
            CONF_REFRESH: "cloud-refresh",
            CONF_DEVICES: {f"{GATEWAY}_k40": True, "999_rac": True},
        },
    )


@pytest.fixture
def device():
    """K40 device description."""
    return {"deviceId": GATEWAY, "deviceType": "k40"}


@pytest.fixture
def firmware():
    """Firmware payload."""
    return {"value": "15.00.01"}


def _local_device(**overrides):
    """Build a local payload with a couple of representative resources."""
    resources = {
        "/heatSources/compressor/powerElecActual": {
            "type": "floatValue",
            "value": 25.0,
            "unitOfMeasure": "W",
        },
        "/heatSources/hs1/numberOfStarts": {
            "type": "emonValue",
            "values": [{"ch": 149}, {"dhw": 129}, {"cooling": 0}, {"total": 278}],
        },
    }
    resources.update(overrides.pop("resources", {}))
    return BHCDeviceK40Local(
        device=GATEWAY,
        firmware="15.00.01",
        resources=resources,
        **overrides,
    )


def _cloud_device():
    """Minimal cloud payload; the coordinator only re-wraps it."""
    return BHCDeviceK40(
        device={"deviceId": GATEWAY, "deviceType": "k40"},
        firmware="15.00.01",
        notifications=None,
        holiday_mode=None,
        away_mode=None,
        power_limitation=None,
        outdoor_temp=None,
        heat_sources=None,
        dhw_circuits=None,
        heating_circuits=None,
        ventilation=None,
        zones=None,
        flame_indication=None,
        energy_history=None,
        hourly_energy_history=None,
        indoor_humidity=None,
        devices=None,
    )


def _coordinator(hass, entry, device, firmware, *, local=True):
    """Build a K40 coordinator with or without a local transport."""
    bhc = Mock()
    bhc.token = "cloud-token"
    bhc.refresh_token = "cloud-refresh"
    bhc.get_token = AsyncMock()
    bhc.async_update = AsyncMock(return_value=_cloud_device())
    # The K40 coordinator also pulls these standalone endpoints via the
    # _K40ExtraEndpointsMixin.
    bhc.async_get_additional_heater_mode = AsyncMock(return_value={"value": "off"})
    bhc.async_get_silent_mode = AsyncMock(return_value={"value": "off"})
    bhc.async_get_dhw_charge_duration = AsyncMock(return_value={"value": 60})
    for getter, _setter in HC_TUNE_ENDPOINTS.values():
        setattr(bhc, getter, AsyncMock(return_value=None))
    bhc.async_request_bulk = AsyncMock(return_value={})
    local_client = Mock() if local else None
    if local_client is not None:
        local_client.async_get_modules = AsyncMock(return_value=None)
        local_client.async_get_resources = AsyncMock(return_value={})
    coordinator = BoschComModuleCoordinatorK40(
        hass, bhc, device, firmware, entry, False, local_client
    )
    return coordinator, bhc


# ---------------------------------------------------------------------------
# Options flow: entering the gateway details
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_options_menu_offers_general_and_local(hass, entry):
    """The options flow opens on a menu, not straight into the old form."""
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "menu"
    assert set(result["menu_options"]) == {"general", "local"}


@pytest.mark.asyncio
async def test_options_general_still_saves_interval(hass, entry):
    """The pre-existing settings remain reachable and still save."""
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "general"}
    )
    assert result["step_id"] == "general"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"update_seconds": 120, "brand_buderus": False, "wb_label": "Wallbox"},
    )
    assert result["type"] == "create_entry"
    assert result["data"]["update_seconds"] == 120


@pytest.mark.asyncio
async def test_local_single_gateway_skips_selection(hass, entry):
    """With one k40 the gateway picker is skipped and credentials asked directly."""
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "local"}
    )

    assert result["step_id"] == "local_credentials"
    # The gateway id is surfaced so the user knows which appliance this is for.
    assert result["description_placeholders"]["gateway"] == GATEWAY


@pytest.mark.asyncio
async def test_local_multiple_gateways_asks_which(hass):
    """With two k40 gateways the user picks one first."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "user",
            CONF_DEVICES: {f"{GATEWAY}_k40": True, "555_k40": True},
        },
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "local"}
    )
    assert result["step_id"] == "local"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_LOCAL_GATEWAY: "555"}
    )
    assert result["step_id"] == "local_credentials"


@pytest.mark.asyncio
@pytest.mark.parametrize("devices", [{"999_rac": True}, {"888_k30": True}])
async def test_local_aborts_without_a_k40(hass, devices):
    """Only a K 40 RF can be configured locally.

    A K 30 RF has no Local API (no buttons, no token port, not in Bosch's list
    of applicable variants), so offering it only produced "not reachable" (#186).
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: "user", CONF_DEVICES: devices},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "local"}
    )

    assert result["type"] == "abort"
    assert result["reason"] == "no_k40_gateway"


@pytest.mark.asyncio
async def test_local_credentials_success_stores_token(hass, entry):
    """A successful token request persists host and token against the gateway."""
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "local"}
    )

    async def fake_create(self, login, password, client_name):
        self.token = LOCAL_TOKEN
        return {"access_token": LOCAL_TOKEN}

    tokens = [
        {"token_id": "1", "client_name": "eu-dataact", "created_at": "2026-01-01"},
        {"token_id": "4", "client_name": "home-assistant", "created_at": "2026-09-01"},
        {"token_id": "7", "client_name": "home-assistant", "created_at": "2026-09-20"},
    ]
    with (
        patch(f"{_FLOW_CLIENT}.async_create_token", new=fake_create),
        patch(f"{_FLOW_CLIENT}.async_list_tokens", new=AsyncMock(return_value=tokens)),
        patch(f"{_FLOW_CLIENT}.async_revoke_token", new=AsyncMock()) as revoke,
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_LOCAL_HOST: f"  {HOST}  ",
                CONF_LOCAL_LOGIN: "login",
                CONF_LOCAL_PASSWORD: "abcd-efgh",
                CONF_LOCAL_REMOVE: False,
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    stored = entry.data[CONF_LOCAL][GATEWAY]
    # Whitespace trimmed so a copy-pasted address still works.
    assert stored[CONF_LOCAL_HOST] == HOST
    assert stored[CONF_LOCAL_TOKEN] == LOCAL_TOKEN
    # The newest token under our client name is the one just issued.
    assert stored[CONF_LOCAL_TOKEN_ID] == "7"
    # First provisioning: nothing of ours to revoke.
    revoke.assert_not_awaited()
    # The options are unchanged, so OptionsFlowWithReload would not reload and
    # the coordinator would never see the new token.
    reload.assert_called_once_with(entry.entry_id)


async def _configure_local(hass, entry, user_input):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "local"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input
    )
    await hass.async_block_till_done()
    return result


def _with_local(hass, entry, local_conf):
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_LOCAL: {GATEWAY: local_conf}}
    )


@pytest.mark.asyncio
async def test_reprovisioning_revokes_the_replaced_token(hass, entry):
    """A new token replaces the old one on the gateway too, not just in HA."""
    _with_local(
        hass,
        entry,
        {CONF_LOCAL_HOST: HOST, CONF_LOCAL_TOKEN: "old", CONF_LOCAL_TOKEN_ID: "4"},
    )

    async def fake_create(self, login, password, client_name):
        self.token = LOCAL_TOKEN
        return {"access_token": LOCAL_TOKEN}

    tokens = [
        {"token_id": "4", "client_name": "home-assistant", "created_at": 1775134322},
        {"token_id": "9", "client_name": "home-assistant", "created_at": 1790000000},
    ]
    with (
        patch(f"{_FLOW_CLIENT}.async_create_token", new=fake_create),
        patch(f"{_FLOW_CLIENT}.async_list_tokens", new=AsyncMock(return_value=tokens)),
        patch(f"{_FLOW_CLIENT}.async_revoke_token", new=AsyncMock()) as revoke,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        await _configure_local(
            hass,
            entry,
            {
                CONF_LOCAL_HOST: HOST,
                CONF_LOCAL_LOGIN: "login",
                CONF_LOCAL_PASSWORD: "pass",
                CONF_LOCAL_REMOVE: False,
            },
        )

    revoke.assert_awaited_once_with("4")
    stored = entry.data[CONF_LOCAL][GATEWAY]
    assert stored[CONF_LOCAL_TOKEN] == LOCAL_TOKEN
    assert stored[CONF_LOCAL_TOKEN_ID] == "9"


@pytest.mark.asyncio
async def test_token_listing_failure_does_not_block_provisioning(hass, entry):
    """Without an id the token still works; it just cannot be revoked later."""
    entry.add_to_hass(hass)

    async def fake_create(self, login, password, client_name):
        self.token = LOCAL_TOKEN
        return {"access_token": LOCAL_TOKEN}

    with (
        patch(f"{_FLOW_CLIENT}.async_create_token", new=fake_create),
        patch(
            f"{_FLOW_CLIENT}.async_list_tokens",
            new=AsyncMock(side_effect=NotRespondingError("timeout")),
        ),
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        result = await _configure_local(
            hass,
            entry,
            {
                CONF_LOCAL_HOST: HOST,
                CONF_LOCAL_LOGIN: "login",
                CONF_LOCAL_PASSWORD: "pass",
                CONF_LOCAL_REMOVE: False,
            },
        )

    assert result["type"] == "create_entry"
    stored = entry.data[CONF_LOCAL][GATEWAY]
    assert stored[CONF_LOCAL_TOKEN] == LOCAL_TOKEN
    assert CONF_LOCAL_TOKEN_ID not in stored


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke_error", [None, NotRespondingError("gateway gone")])
async def test_removal_revokes_the_token_and_reloads(hass, entry, revoke_error):
    """Removing local access frees the gateway's token slot, best effort."""
    _with_local(
        hass,
        entry,
        {CONF_LOCAL_HOST: HOST, CONF_LOCAL_TOKEN: "old", CONF_LOCAL_TOKEN_ID: "4"},
    )

    with (
        patch(
            f"{_FLOW_CLIENT}.async_revoke_token",
            new=AsyncMock(side_effect=revoke_error),
        ) as revoke,
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        result = await _configure_local(
            hass,
            entry,
            {
                CONF_LOCAL_HOST: HOST,
                CONF_LOCAL_LOGIN: "",
                CONF_LOCAL_PASSWORD: "",
                CONF_LOCAL_REMOVE: True,
            },
        )

    revoke.assert_awaited_once_with("4")
    # An unreachable gateway must not stop the user from removing local access.
    assert result["type"] == "create_entry"
    assert GATEWAY not in entry.data[CONF_LOCAL]
    reload.assert_called_once_with(entry.entry_id)


@pytest.mark.asyncio
async def test_diagnostics_redact_local_credentials(hass, entry):
    """The never-expiring LAN token must not reach a dump pasted into an issue."""
    _with_local(
        hass,
        entry,
        {
            CONF_LOCAL_HOST: HOST,
            CONF_LOCAL_TOKEN: LOCAL_TOKEN,
            CONF_LOCAL_TOKEN_ID: "4",
        },
    )
    entry.runtime_data = []

    dump = await async_get_config_entry_diagnostics(hass, entry)

    local = dump["info"][CONF_LOCAL][GATEWAY]
    assert local[CONF_LOCAL_TOKEN] == "**REDACTED**"
    assert local[CONF_LOCAL_HOST] == "**REDACTED**"
    assert LOCAL_TOKEN not in str(dump)
    assert HOST not in str(dump)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "expected_error"),
    [
        (ProximityRequiredError("412"), "local_proximity_required"),
        (TokenStoreFullError("507"), "local_token_store_full"),
        (AuthFailedError("401"), "local_invalid_auth"),
        (ApiError("400 invalid_grant"), "local_invalid_auth"),
        (NotRespondingError("timeout"), "local_cannot_connect"),
        (RuntimeError("boom"), "unknown"),
    ],
    ids=["proximity", "store_full", "401", "bad_credentials", "unreachable", "other"],
)
async def test_local_credentials_error_mapping(hass, entry, exc, expected_error):
    """Each failure mode gets its own actionable message."""
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "local"}
    )

    with patch(
        "custom_components.bosch_homecom.config_flow.HomeComK40Local.async_create_token",
        new=AsyncMock(side_effect=exc),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_LOCAL_HOST: HOST,
                CONF_LOCAL_LOGIN: "login",
                CONF_LOCAL_PASSWORD: "pass",
                CONF_LOCAL_REMOVE: False,
            },
        )

    assert result["step_id"] == "local_credentials"
    assert result["errors"]["base"] == expected_error
    # Nothing is persisted on failure.
    assert not entry.data.get(CONF_LOCAL)


def _basic_info(gateway_id=GATEWAY):
    return {"id": "/system/basicInfo", "gatewayId": gateway_id, "values": []}


@pytest.mark.asyncio
async def test_pasted_token_is_verified_and_stored(hass, entry):
    """A pasted token skips Login/Pass and the button press entirely."""
    entry.add_to_hass(hass)
    seen = {}

    async def fake_get(self, path):
        seen[path] = self.token
        return _basic_info()

    with (
        patch(f"{_FLOW_CLIENT}.async_get_resource", new=fake_get),
        patch(f"{_FLOW_CLIENT}.async_create_token", new=AsyncMock()) as create,
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        result = await _configure_local(
            hass,
            entry,
            {
                CONF_LOCAL_HOST: f" {HOST} ",
                CONF_LOCAL_LOGIN: "",
                CONF_LOCAL_PASSWORD: "",
                CONF_LOCAL_TOKEN: f"  {LOCAL_TOKEN}\n",
                CONF_LOCAL_REMOVE: False,
            },
        )

    assert result["type"] == "create_entry"
    # Proven against the gateway with the pasted token before it is stored.
    assert seen == {"/system/basicInfo": LOCAL_TOKEN}
    create.assert_not_awaited()
    stored = entry.data[CONF_LOCAL][GATEWAY]
    assert stored == {CONF_LOCAL_HOST: HOST, CONF_LOCAL_TOKEN: LOCAL_TOKEN}
    reload.assert_called_once_with(entry.entry_id)


@pytest.mark.asyncio
async def test_pasted_token_accepted_when_basic_info_is_absent(hass, entry):
    """A 403/404 comes after authentication, so it still proves the token."""
    entry.add_to_hass(hass)
    with (
        patch(f"{_FLOW_CLIENT}.async_get_resource", new=AsyncMock(return_value=None)),
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        result = await _configure_local(
            hass,
            entry,
            {CONF_LOCAL_HOST: HOST, CONF_LOCAL_TOKEN: LOCAL_TOKEN},
        )

    assert result["type"] == "create_entry"
    assert entry.data[CONF_LOCAL][GATEWAY][CONF_LOCAL_TOKEN] == LOCAL_TOKEN


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("get_resource", "expected_error"),
    [
        (AsyncMock(side_effect=AuthFailedError("401")), "local_invalid_token"),
        (AsyncMock(side_effect=NotRespondingError("timeout")), "local_cannot_connect"),
        (AsyncMock(side_effect=RuntimeError("boom")), "unknown"),
        (AsyncMock(return_value=_basic_info("999999999")), "local_wrong_gateway"),
    ],
    ids=["401", "unreachable", "other", "other_gateway"],
)
async def test_pasted_token_error_mapping(hass, entry, get_resource, expected_error):
    """A token that does not open this gateway is never stored."""
    entry.add_to_hass(hass)
    with patch(f"{_FLOW_CLIENT}.async_get_resource", new=get_resource):
        result = await _configure_local(
            hass,
            entry,
            {CONF_LOCAL_HOST: HOST, CONF_LOCAL_TOKEN: LOCAL_TOKEN},
        )

    assert result["step_id"] == "local_credentials"
    assert result["errors"]["base"] == expected_error
    assert not entry.data.get(CONF_LOCAL)


@pytest.mark.asyncio
async def test_pasted_token_replaces_and_revokes_the_old_one(hass, entry):
    """A different pasted token frees the slot of the one it replaces."""
    _with_local(
        hass,
        entry,
        {CONF_LOCAL_HOST: HOST, CONF_LOCAL_TOKEN: "old", CONF_LOCAL_TOKEN_ID: "4"},
    )
    with (
        patch(
            f"{_FLOW_CLIENT}.async_get_resource",
            new=AsyncMock(return_value=_basic_info()),
        ),
        patch(f"{_FLOW_CLIENT}.async_revoke_token", new=AsyncMock()) as revoke,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        await _configure_local(
            hass,
            entry,
            {CONF_LOCAL_HOST: HOST, CONF_LOCAL_TOKEN: LOCAL_TOKEN},
        )

    revoke.assert_awaited_once_with("4")
    stored = entry.data[CONF_LOCAL][GATEWAY]
    assert stored == {CONF_LOCAL_HOST: HOST, CONF_LOCAL_TOKEN: LOCAL_TOKEN}


@pytest.mark.asyncio
async def test_re_entering_the_same_token_keeps_it(hass, entry):
    """Changing only the address must not revoke the token being kept."""
    _with_local(
        hass,
        entry,
        {
            CONF_LOCAL_HOST: HOST,
            CONF_LOCAL_TOKEN: LOCAL_TOKEN,
            CONF_LOCAL_TOKEN_ID: "4",
        },
    )
    with (
        patch(
            f"{_FLOW_CLIENT}.async_get_resource",
            new=AsyncMock(return_value=_basic_info()),
        ),
        patch(f"{_FLOW_CLIENT}.async_revoke_token", new=AsyncMock()) as revoke,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        await _configure_local(
            hass,
            entry,
            {CONF_LOCAL_HOST: "192.0.2.20", CONF_LOCAL_TOKEN: LOCAL_TOKEN},
        )

    revoke.assert_not_awaited()
    stored = entry.data[CONF_LOCAL][GATEWAY]
    assert stored == {
        CONF_LOCAL_HOST: "192.0.2.20",
        CONF_LOCAL_TOKEN: LOCAL_TOKEN,
        CONF_LOCAL_TOKEN_ID: "4",
    }


@pytest.mark.asyncio
async def test_local_removal_clears_config(hass, entry):
    """Ticking the removal box deletes the stored local config."""
    (
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_LOCAL: {GATEWAY: {CONF_LOCAL_HOST: HOST}}}
        )
        if entry.entry_id in hass.config_entries._entries
        else None
    )
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_LOCAL: {GATEWAY: {CONF_LOCAL_HOST: HOST, CONF_LOCAL_TOKEN: "t"}},
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "local"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_LOCAL_HOST: HOST,
            CONF_LOCAL_LOGIN: "",
            CONF_LOCAL_PASSWORD: "",
            CONF_LOCAL_REMOVE: True,
        },
    )
    await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    assert GATEWAY not in entry.data[CONF_LOCAL]


# ---------------------------------------------------------------------------
# Coordinator: local-first behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_coordinator_without_local_uses_cloud_path(hass, entry, device, firmware):
    """No local config -> the original cloud-only code path, unchanged."""
    entry.add_to_hass(hass)
    coordinator, bhc = _coordinator(hass, entry, device, firmware, local=False)

    assert coordinator.local_first is None
    data = await coordinator._async_update_data()

    assert data.device == device
    bhc.async_update.assert_awaited_once()


@pytest.mark.asyncio
async def test_coordinator_both_transports_ok(hass, entry, device, firmware):
    """Cloud data is returned and the local payload is exposed alongside it."""
    entry.add_to_hass(hass)
    coordinator, bhc = _coordinator(hass, entry, device, firmware)
    local = _local_device()
    coordinator.local_first.async_update = AsyncMock(
        return_value=K40Update(
            local=local, cloud=_cloud_device(), source="both", local_healthy=True
        )
    )

    data = await coordinator._async_update_data()

    assert data.device == device
    assert coordinator.local_data is local
    assert coordinator.local_source == "both"
    assert coordinator.local_healthy is True
    # The local path bypasses the mixin, so it must fetch the HC settings too.
    bhc.async_get_hc_max_flow_temp.assert_awaited_once_with(device["deviceId"], "hc1")


@pytest.mark.asyncio
async def test_local_path_fetches_hc2_when_reported(hass, entry, device, firmware):
    """The local-first path fetches hc2 for a gateway that reports it.

    Regression guard: the local path bypasses the mixin's _async_update_data,
    so it must publish the fresh payload before the gated HC-tune fetch or hc2
    is skipped and its entities never get created.
    """
    entry.add_to_hass(hass)
    coordinator, bhc = _coordinator(hass, entry, device, firmware)
    cloud = replace(
        _cloud_device(),
        heating_circuits=[
            {"id": "/heatingCircuits/hc1"},
            {"id": "/heatingCircuits/hc2"},
        ],
    )
    coordinator.local_first.async_update = AsyncMock(
        return_value=K40Update(
            local=_local_device(), cloud=cloud, source="both", local_healthy=True
        )
    )

    await coordinator._async_update_data()

    assert [c.args[1] for c in bhc.async_get_hc_max_flow_temp.await_args_list] == [
        "hc1",
        "hc2",
    ]
    assert [c.args[1] for c in bhc.async_get_hc_control_type.await_args_list] == [
        "hc1",
        "hc2",
    ]


@pytest.mark.asyncio
async def test_cloud_outage_holds_last_data_while_local_alive(
    hass, entry, device, firmware
):
    """A cloud failure with a reachable gateway must not drop every entity."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    previous = _cloud_device()
    coordinator.data = previous

    coordinator.local_first.async_update = AsyncMock(
        return_value=K40Update(
            local=_local_device(),
            cloud=None,
            source="local",
            local_healthy=True,
            cloud_error="504",
        )
    )

    data = await coordinator._async_update_data()

    # The held cloud data, with the gateway's readings laid over it.
    assert data.device == previous.device
    assert data.firmware == previous.firmware
    assert coordinator.local_source == "local"


@pytest.mark.asyncio
async def test_long_cloud_outage_keeps_serving_local_readings(
    hass, entry, device, firmware
):
    """However long the cloud is down, the gateway keeps the shared values live."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.data = _cloud_device()
    for outdoor in (7.0, 6.5, 6.0, 5.5, 5.0, 4.5, 4.0):
        coordinator.local_first.async_update = AsyncMock(
            return_value=K40Update(
                local=_local_device(resources=_resource(OUTDOOR, outdoor)),
                cloud=None,
                source="local",
                local_healthy=True,
                cloud_error="504",
            )
        )
        coordinator.data = await coordinator._async_update_data()

    assert coordinator.data.outdoor_temp["value"] == 4.0


@pytest.mark.asyncio
async def test_listeners_notified_on_every_failed_refresh(
    hass, entry, device, firmware
):
    """Local-only sensors must hear about every failed refresh, not just the first.

    DataUpdateCoordinator notifies listeners only on the first of a run of failed
    refreshes, so the local sensors used to keep presenting a stale reading.
    """
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_first.async_update = AsyncMock(side_effect=ApiError("down"))
    listener = Mock()
    coordinator.async_add_listener(listener)

    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    notified = listener.call_count

    await coordinator.async_refresh()
    await coordinator.async_refresh()

    assert listener.call_count == notified + 2

    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_both_transports_failing_marks_local_unhealthy(
    hass, entry, device, firmware
):
    """With no payload at all the local sensors must stop presenting as live."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.data = _cloud_device()
    coordinator.local_healthy = True
    coordinator.local_first = Mock()
    coordinator.local_first.local_healthy = False
    coordinator.local_first.async_update = AsyncMock(
        side_effect=NotRespondingError("both down")
    )

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator.local_healthy is False


@pytest.mark.asyncio
async def test_cloud_recovery_resets_the_failure_count(hass, entry, device, firmware):
    """One good cloud poll clears the held-data budget."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.data = _cloud_device()

    failing = K40Update(
        local=_local_device(),
        cloud=None,
        source="local",
        local_healthy=True,
        cloud_error="504",
    )
    ok = K40Update(
        local=_local_device(),
        cloud=_cloud_device(),
        source="both",
        local_healthy=True,
    )
    coordinator.local_first.async_update = AsyncMock(side_effect=[failing, ok, failing])

    await coordinator._async_update_data()
    assert coordinator._cloud_failures == 1
    await coordinator._async_update_data()
    assert coordinator._cloud_failures == 0
    await coordinator._async_update_data()
    assert coordinator._cloud_failures == 1


@pytest.mark.asyncio
async def test_no_previous_cloud_data_serves_the_gateway_alone(
    hass, entry, device, firmware
):
    """At startup without the cloud there is nothing to hold: local values only."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_first.async_update = AsyncMock(
        return_value=K40Update(
            local=_local_device(
                resources={
                    **_resource(OUTDOOR, 7.1),
                    **_resource("/dhwCircuits/dhw1/actualTemp", 36.5),
                    **_resource("/heatingCircuits/hc1/currentRoomSetpoint", 21.0),
                }
            ),
            cloud=None,
            source="local",
            local_healthy=True,
            cloud_error="504",
        )
    )

    data = await coordinator._async_update_data()

    assert data.device == device
    assert data.outdoor_temp["value"] == 7.1
    assert data.dhw_circuits[0]["id"] == "/dhwCircuits/dhw1"
    assert data.dhw_circuits[0]["actualTemp"]["value"] == 36.5
    assert data.heating_circuits[0]["id"] == "/heatingCircuits/hc1"
    assert data.notifications is None


@pytest.mark.asyncio
async def test_both_transports_failing_raises_update_failed(
    hass, entry, device, firmware
):
    """Nothing reachable at all is a normal failed refresh."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_first.async_update = AsyncMock(
        side_effect=NotRespondingError("both down")
    )

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


# ---------------------------------------------------------------------------
# Local-only sensors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_circuit_pump_status_distinguishes_off_from_missing(
    hass, entry, device, firmware
):
    """A stopped pump is off; a missing local resource is unavailable."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_data = _local_device(
        resources={
            "/heatingCircuits/hc1/pumpStatus": {"value": "on"},
            "/heatingCircuits/hc2/pumpStatus": {"value": "off"},
        }
    )
    coordinator.local_healthy = True
    hc1 = BoschComK40LocalPumpStatusSensor(coordinator, "hc1")
    hc2 = BoschComK40LocalPumpStatusSensor(coordinator, "hc2")
    hc3 = BoschComK40LocalPumpStatusSensor(coordinator, "hc3")

    assert hc1.is_on is True and hc1.available
    assert hc2.is_on is False and hc2.available
    assert hc3.is_on is None and not hc3.available
    coordinator.local_data = _local_device(
        resources={"/heatingCircuits/hc1/pumpStatus": {"value": 1}}
    )
    hc1 = BoschComK40LocalPumpStatusSensor(coordinator, "hc1")
    assert hc1.is_on is None and not hc1.available
    coordinator.local_healthy = False
    assert not hc1.available


@pytest.mark.asyncio
async def test_local_pump_entities_wait_for_served_circuit(
    hass, entry, device, firmware
):
    """Unsupported circuits stay absent; a later local read can add one."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.async_set_updated_data(
        replace(
            _cloud_device(),
            heating_circuits=[
                {"id": f"/heatingCircuits/hc{number}"} for number in range(1, 4)
            ],
        )
    )
    coordinator.local_data = _local_device(
        resources={"/heatingCircuits/hc1/pumpStatus": {"value": "on"}}
    )
    coordinator.local_healthy = True
    entry.runtime_data = [coordinator]
    entities = []

    await binary_sensor_async_setup_entry(hass, entry, entities.extend)

    def pumps():
        return [
            e._resource
            for e in entities
            if isinstance(e, BoschComK40LocalPumpStatusSensor)
        ]

    assert pumps() == ["/heatingCircuits/hc1/pumpStatus"]

    coordinator.local_data = _local_device(
        resources={
            "/heatingCircuits/hc1/pumpStatus": {"value": "on"},
            "/heatingCircuits/hc2/pumpStatus": {"value": "off"},
        }
    )
    coordinator.async_update_listeners()
    coordinator.async_update_listeners()
    assert pumps() == [
        "/heatingCircuits/hc1/pumpStatus",
        "/heatingCircuits/hc2/pumpStatus",
    ]


@pytest.mark.asyncio
async def test_local_circuit_pump_status_adds_to_platform(
    hass, entry, device, firmware, caplog
):
    """A live local status becomes a running binary sensor in HA."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_data = _local_device(
        resources={"/heatingCircuits/hc1/pumpStatus": {"value": "on"}}
    )
    coordinator.local_healthy = True
    pump = BoschComK40LocalPumpStatusSensor(coordinator, "hc1")

    platform = MockEntityPlatform(hass, domain="binary_sensor", platform_name=DOMAIN)
    await platform.async_add_entities([pump])

    assert "Error adding entity" not in caplog.text
    state = hass.states.get(pump.entity_id)
    assert state.state == "on"
    assert state.attributes["device_class"] == "running"

    coordinator.local_data = _local_device(
        resources={"/heatingCircuits/hc1/pumpStatus": {"value": "off"}}
    )
    coordinator.async_update_listeners()
    assert hass.states.get(pump.entity_id).state == "off"

    coordinator.local_healthy = False
    coordinator.async_update_listeners()
    assert hass.states.get(pump.entity_id).state == "unavailable"


def test_emon_field_extraction() -> None:
    """Named keys are pulled out of the gateway's list-of-dicts shape."""
    values = [{"ch": 149}, {"dhw": 129}, {"total": 278}]
    assert _emon_field(values, "ch") == 149
    assert _emon_field(values, "dhw") == 129
    assert _emon_field(values, "missing") is None
    assert _emon_field(None, "ch") is None
    assert _emon_field("not a list", "ch") is None


@pytest.mark.asyncio
async def test_local_sensor_reads_scalar_and_emon_values(hass, entry, device, firmware):
    """A scalar resource and an emon field both resolve to native values."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_data = _local_device()
    coordinator.local_healthy = True

    by_key = {d.key: d for d in LOCAL_SENSORS}
    power = BoschComLocalSensor(coordinator, entry, by_key["local_compressor_power"])
    starts = BoschComLocalSensor(coordinator, entry, by_key["local_starts_dhw"])

    assert power.native_value == 25.0
    assert starts.native_value == 129
    assert power.available is True


def test_pump_volume_flow_is_litres_per_hour() -> None:
    """The gateway reports the pump volume flow in l/h, not L/min (issue #211)."""
    flow = {d.key: d for d in LOCAL_SENSORS}["local_pump_volume_flow"]
    assert flow.native_unit_of_measurement == "L/h"
    assert flow.device_class == "volume_flow_rate"


@pytest.mark.asyncio
async def test_local_sensors_add_to_the_platform(hass, entry, device, firmware, caplog):
    """Every local sensor survives being added by Home Assistant (issue #184).

    Adding reads fields such as ``suggested_unit_of_measurement`` from the
    entity description, which a plain dataclass description lacks. Building the
    entity directly, as the other tests do, never gets that far.
    """
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_data = _local_device()
    coordinator.local_healthy = True
    sensors = [BoschComLocalSensor(coordinator, entry, d) for d in LOCAL_SENSORS]

    platform = MockEntityPlatform(hass, domain="sensor", platform_name=DOMAIN)
    await platform.async_add_entities(sensors)

    assert "Error adding entity" not in caplog.text
    registry = er.async_get(hass)
    entries = {
        sensor.entity_description.key: registry.async_get(sensor.entity_id)
        for sensor in sensors
    }
    assert all(entries.values())
    disabled = {key for key, reg in entries.items() if reg.disabled_by}
    assert disabled == {
        d.key for d in LOCAL_SENSORS if not d.entity_registry_enabled_default
    }
    assert len(disabled) == 5

    power = hass.states.get(entries["local_compressor_power"].entity_id)
    assert power.state == "25.0"
    assert power.attributes["unit_of_measurement"] == "W"
    assert power.attributes["device_class"] == "power"
    assert power.attributes["state_class"] == "measurement"


@pytest.mark.asyncio
async def test_local_sensor_unavailable_when_local_unhealthy(
    hass, entry, device, firmware
):
    """These entities follow the gateway, not the cloud."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_data = _local_device()
    coordinator.local_healthy = False

    by_key = {d.key: d for d in LOCAL_SENSORS}
    sensor = BoschComLocalSensor(coordinator, entry, by_key["local_compressor_power"])

    assert sensor.available is False


@pytest.mark.asyncio
async def test_local_sensor_missing_resource_is_none(hass, entry, device, firmware):
    """A resource this appliance does not provide yields no value."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_data = _local_device()
    coordinator.local_healthy = True

    by_key = {d.key: d for d in LOCAL_SENSORS}
    sensor = BoschComLocalSensor(coordinator, entry, by_key["local_hot_gas_temp"])

    assert sensor.native_value is None
    assert sensor.available is False


def _flow(value, state):
    return {
        "type": "integerValue",
        "value": value,
        "unitOfMeasure": "l/h",
        "state": state,
    }


@pytest.mark.asyncio
async def test_pump_volume_flow_prefers_the_heating_circuit_signal(
    hass, entry, device, firmware
):
    """The signal carries the measured flow; the heat source only LOW_FLOW."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_data = _local_device(
        resources={
            HC1_PUMP_VOLUME_FLOW: _flow(1065, {"LOW_FLOW": 65535}),
            "/heatSources/hs1/pumpVolumeFlow": _flow(65535, [{"lowflow": 65535}]),
        }
    )
    coordinator.local_healthy = True

    flow = {d.key: d for d in LOCAL_SENSORS}["local_pump_volume_flow"]
    sensor = BoschComLocalSensor(coordinator, entry, flow)

    assert sensor.native_value == 1065


@pytest.mark.asyncio
async def test_pump_volume_flow_falls_back_and_hides_the_low_flow_marker(
    hass, entry, device, firmware
):
    """Without the signal the heat source is read, and 65535 is no reading."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    flow = {d.key: d for d in LOCAL_SENSORS}["local_pump_volume_flow"]

    coordinator.local_data = _local_device(
        resources={"/heatSources/hs1/pumpVolumeFlow": _flow(1980, [{"lowflow": 65535}])}
    )
    assert BoschComLocalSensor(coordinator, entry, flow).native_value == 1980

    coordinator.local_data = _local_device(
        resources={
            "/heatSources/hs1/pumpVolumeFlow": _flow(65535, [{"lowflow": 65535}])
        }
    )
    assert BoschComLocalSensor(coordinator, entry, flow).native_value is None

    coordinator.local_data = _local_device(
        resources={HC1_PUMP_VOLUME_FLOW: _flow(65535, {"LOW_FLOW": 65535})}
    )
    assert BoschComLocalSensor(coordinator, entry, flow).native_value is None


def _temperature(value):
    """A temperature payload as the K 40 RF serves it, with its sensor markers."""
    return {
        "type": "floatValue",
        "writeable": 0,
        "value": value,
        "unitOfMeasure": "C",
        "state": [{"short": 32767.0}, {"open": -32768.0}],
    }


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("local_hot_gas_temp", 20.1, 20.1),
        ("local_hot_gas_temp", 32767.0, None),
        ("local_suction_gas_temp", -32768.0, None),
        ("local_compressor_temp", 32767.0, None),
        ("local_condenser_supply_temp", -32768.0, None),
        ("local_additional_heater_flow_temp", 29.4, 29.4),
        ("local_additional_heater_flow_temp", -32768.0, None),
    ],
)
@pytest.mark.asyncio
async def test_local_sensors_hide_the_markers_their_payload_declares(
    hass, entry, device, firmware, key, value, expected
):
    """A value the payload lists as a named state is no reading (#222)."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_healthy = True
    description = {d.key: d for d in (*LOCAL_SENSORS, *LOCAL_OPTIONAL_SENSORS)}[key]
    coordinator.local_data = _local_device(
        resources={description.resource: _temperature(value)}
    )

    sensor = BoschComLocalSensor(coordinator, entry, description)

    assert sensor.native_value == expected
    assert sensor.available is (expected is not None)


@pytest.mark.asyncio
async def test_primary_pump_volume_flow_reads_the_heat_source_circuit(
    hass, entry, device, firmware
):
    """With a buffer the heat source circuit carries its own flow.

    Values from a CS5800iAW whose buffer separates the circuits: 1224 l/h on
    the heat source side while the heating circuit carried 882 l/h.
    """
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    by_key = {d.key: d for d in (*LOCAL_SENSORS, *LOCAL_OPTIONAL_SENSORS)}
    coordinator.local_data = _local_device(
        resources={
            HC1_PUMP_VOLUME_FLOW: _flow(882, {"LOW_FLOW": 65535}),
            PRIMARY_PUMP_VOLUME_FLOW: _flow(1224, [{"lowflow": 65535}]),
        }
    )
    coordinator.local_healthy = True

    primary = BoschComLocalSensor(
        coordinator, entry, by_key["local_primary_pump_volume_flow"]
    )
    heating = BoschComLocalSensor(coordinator, entry, by_key["local_pump_volume_flow"])
    assert primary.native_value == 1224
    assert heating.native_value == 882
    assert by_key["local_primary_pump_volume_flow"].native_unit_of_measurement == "L/h"

    coordinator.local_data = _local_device(
        resources={PRIMARY_PUMP_VOLUME_FLOW: _flow(65535, [{"lowflow": 65535}])}
    )
    primary.set_attr()
    assert primary.native_value is None
    assert not primary.available

    coordinator.local_data = _local_device(
        resources={PRIMARY_PUMP_VOLUME_FLOW: _flow(0, [{"lowflow": 65535}])}
    )
    primary.set_attr()
    assert primary.native_value == 0
    assert primary.available


def test_is_low_flow() -> None:
    """A marker value is flagged, a reading is not, a missing value is unknown."""
    assert is_low_flow(_flow(65535, [{"lowflow": 65535}])) is True
    assert is_low_flow(_flow(65535, {"LOW_FLOW": 65535})) is True
    assert is_low_flow(_flow(957, [{"lowflow": 65535}])) is False
    assert is_low_flow(_flow(0, [{"lowflow": 65535}])) is False
    assert is_low_flow({"value": 12}) is False
    assert is_low_flow({"value": None}) is None
    assert is_low_flow(None) is None
    # Another declared marker is no reading, not a low flow.
    assert is_low_flow(_flow(32767, [{"lowflow": 65535}, {"short": 32767}])) is None
    assert is_low_flow({"value": "on"}) is None


@pytest.mark.asyncio
async def test_primary_low_flow_binary_sensor(hass, entry, device, firmware, caplog):
    """The LOW_FLOW marker becomes on, a reading off, no resource unavailable."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_healthy = True

    def sensor_for(payload):
        resources = {PRIMARY_PUMP_VOLUME_FLOW: payload} if payload else {}
        coordinator.local_data = _local_device(resources=resources)
        return BoschComK40LocalPrimaryLowFlowSensor(coordinator)

    low = sensor_for(_flow(65535, [{"lowflow": 65535}]))
    assert low.is_on is True and low.available
    measured = sensor_for(_flow(1224, [{"lowflow": 65535}]))
    assert measured.is_on is False and measured.available
    stopped = sensor_for(_flow(0, [{"lowflow": 65535}]))
    assert stopped.is_on is False and stopped.available
    missing = sensor_for(None)
    assert missing.is_on is None and not missing.available
    coordinator.local_healthy = False
    assert not low.available

    platform = MockEntityPlatform(hass, domain="binary_sensor", platform_name=DOMAIN)
    await platform.async_add_entities([low])
    assert "Error adding entity" not in caplog.text
    assert er.async_get(hass).async_get(low.entity_id).disabled_by is not None


@pytest.mark.asyncio
async def test_primary_low_flow_binary_sensor_only_with_local_access(
    hass, entry, device, firmware
):
    """The binary sensor is set up once the gateway serves the heat source flow."""
    entry.add_to_hass(hass)
    served = {PRIMARY_PUMP_VOLUME_FLOW: _flow(1224, [{"lowflow": 65535}])}
    for local, resources, expected in (
        (True, served, 1),
        (True, {}, 0),
        (False, served, 0),
    ):
        coordinator, _ = _coordinator(hass, entry, device, firmware, local=local)
        coordinator.local_data = _local_device(resources=resources)
        coordinator.async_set_updated_data(_cloud_device())
        entry.runtime_data = [coordinator]
        entities: list = []
        await binary_sensor_async_setup_entry(hass, entry, entities.extend)
        found = [
            e for e in entities if isinstance(e, BoschComK40LocalPrimaryLowFlowSensor)
        ]
        assert len(found) == expected


@pytest.mark.asyncio
async def test_heat_carrier_pump_speed(hass, entry, device, firmware):
    """The PC0 pump speed, as the gateway serves it."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_data = _local_device(
        resources={
            HEAT_CARRIER_PUMP_SPEED: {
                "type": "integerValue",
                "value": 25,
                "unitOfMeasure": "%",
            },
        }
    )
    coordinator.local_healthy = True
    by_key = {d.key: d for d in (*LOCAL_SENSORS, *LOCAL_OPTIONAL_SENSORS)}

    speed = BoschComLocalSensor(
        coordinator, entry, by_key["local_heat_carrier_pump_speed"]
    )
    assert speed.native_value == 25

    coordinator.local_data = _local_device()
    speed.set_attr()
    assert speed.native_value is None and not speed.available


@pytest.mark.asyncio
async def test_heat_output_reads_the_calculated_signal(hass, entry, device, firmware):
    """The appliance's calculated heat output, in kW."""
    description = _optional("local_heat_output")
    assert description.native_unit_of_measurement == "kW"
    assert description.device_class == "power"
    assert description.state_class == "measurement"
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_healthy = True

    coordinator.local_data = _local_device(
        resources={
            HEAT_OUTPUT: {"type": "floatValue", "value": 1.5, "unitOfMeasure": "kW"}
        }
    )
    sensor = BoschComLocalSensor(coordinator, entry, description)
    assert sensor.native_value == 1.5 and sensor.available

    coordinator.local_data = _local_device()
    sensor.set_attr()
    assert sensor.native_value is None and not sensor.available


@pytest.mark.asyncio
async def test_hc1_flow_temp_setpoint(hass, entry, device, firmware):
    """The HC1 supply setpoint; its off markers are no setpoint."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_healthy = True
    by_key = {d.key: d for d in (*LOCAL_SENSORS, *LOCAL_OPTIONAL_SENSORS)}
    markers = {"OFF_HEAT": 0, "OFF_COOL": 90}

    def hc1(value):
        return {"type": "integerValue", "value": value, "unitOfMeasure": "C"} | {
            "state": markers
        }

    coordinator.local_data = _local_device(
        resources={
            HC1_FLOW_TEMP_SETPOINT: hc1(28),
        }
    )
    circuit = BoschComLocalSensor(
        coordinator, entry, by_key["local_hc1_flow_temp_setpoint"]
    )
    assert circuit.native_value == 28

    for off in (0, 90):
        coordinator.local_data = _local_device(
            resources={HC1_FLOW_TEMP_SETPOINT: hc1(off)}
        )
        circuit.set_attr()
        assert circuit.native_value is None


def test_heat_source_circuit_resources_come_with_the_poll() -> None:
    """homecom_alt polls every resource these sensors read; nothing extra."""
    for path in (
        PRIMARY_PUMP_VOLUME_FLOW,
        HEAT_CARRIER_PUMP_SPEED,
        HEAT_OUTPUT,
        HC1_FLOW_TEMP_SETPOINT,
    ):
        assert path in LOCAL_POLL_RESOURCES


@pytest.mark.asyncio
async def test_local_source_sensor_reports_transport(hass, entry, device, firmware):
    """The diagnostic sensor exposes which transport served the last update."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_source = "local"

    sensor = BoschComLocalSourceSensor(coordinator, entry)
    assert sensor.native_value == "local"

    coordinator.local_source = "both"
    sensor.set_attr()
    assert sensor.native_value == "both"


@pytest.mark.asyncio
async def test_local_sensors_absent_without_local_config(hass, entry, device, firmware):
    """Cloud-only installs must not gain any new entities."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware, local=False)

    assert getattr(coordinator, "local_first", None) is None


def _optional(key):
    return next(d for d in LOCAL_OPTIONAL_SENSORS if d.key == key)


@pytest.mark.asyncio
async def test_optional_local_sensors_appear_once_the_gateway_serves_them(
    hass, entry, device, firmware
):
    """No permanently unavailable entity for a resource the system lacks."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_data = _local_device(
        resources={"/heatSources/emStatus": {"value": "inactive"}}
    )
    entities, pending = [], []

    for candidate in _local_optional_candidates(coordinator, entry):
        _add_or_defer(candidate, entities, pending)
    assert [e.entity_description.key for e in entities] == ["local_em_status"]

    added = []
    _add_pending_sensors_later(coordinator, entry, pending, added.extend)
    coordinator.local_data = _local_device(
        resources={
            "/heatSources/emStatus": {"value": "inactive"},
            "/heatSources/currentSupplySetpoint": {"value": 23, "unitOfMeasure": "C"},
        }
    )
    coordinator.async_update_listeners()
    coordinator.async_update_listeners()

    assert [e.entity_description.key for e in added] == ["local_supply_setpoint"]


@pytest.mark.parametrize(
    ("key", "raw", "state"),
    [
        ("local_em_status", "activeDHW", "active_dhw"),
        ("local_system_type", "eHybrid", "e_hybrid"),
        ("local_system_bus", "EMS2_0", "ems2_0"),
        ("local_refrigerant_status", "passive_defrost", "passive_defrost"),
        # What a K 40 RF on firmware 15.00.01 answers instead of the spec values.
        ("local_refrigerant_status", "off", "off"),
        ("local_refrigerant_status", "dhw", "dhw"),
        ("local_em_status", "activeDhw", "active_dhw"),
        # A value the spec does not list is no reading, not an invalid enum state.
        ("local_em_status", "somethingNew", None),
    ],
)
@pytest.mark.asyncio
async def test_enum_sensors_map_raw_values_to_state_keys(
    hass, entry, device, firmware, key, raw, state
):
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    description = _optional(key)
    coordinator.local_data = _local_device(
        resources={description.resource: {"type": "stringValue", "value": raw}}
    )

    sensor = BoschComLocalSensor(coordinator, entry, description)

    assert sensor.device_class == SensorDeviceClass.ENUM
    assert set(sensor.options) == set(description.states.values())
    assert sensor.native_value == state


# allowedValues as a K 40 RF (firmware 15.00.01) serves them; both differ from
# the OpenAPI spec.
_GATEWAY_ALLOWED_VALUES = {
    "local_refrigerant_status": [
        "off",
        "heating",
        "cooling",
        "dhw",
        "pool",
        "pool_heat",
        "defrost",
        "alarm",
    ],
    "local_em_status": ["notConnected", "inactive", "activeCh", "activeDhw"],
}


@pytest.mark.parametrize(("key", "allowed"), list(_GATEWAY_ALLOWED_VALUES.items()))
@pytest.mark.asyncio
async def test_enum_sensors_read_every_value_the_gateway_allows(
    hass, entry, device, firmware, key, allowed
):
    """No value the gateway itself lists leaves the entity unavailable."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_healthy = True
    description = _optional(key)

    for raw in allowed:
        coordinator.local_data = _local_device(
            resources={
                description.resource: {
                    "id": description.resource,
                    "type": "stringValue",
                    "writeable": 0,
                    "value": raw,
                    "allowedValues": allowed,
                }
            }
        )
        sensor = BoschComLocalSensor(coordinator, entry, description)

        assert sensor.native_value in sensor.options, raw
        assert sensor.available is True, raw


def test_every_enum_state_and_name_is_translated() -> None:
    """hassfest rejects untranslated enum states; check all three languages."""
    root = Path(__file__).parent.parent / "custom_components" / "bosch_homecom"
    for path in [
        root / "strings.json",
        *sorted((root / "translations").glob("*.json")),
    ]:
        sensors = json.loads(path.read_text())["entity"]["sensor"]
        for description in LOCAL_OPTIONAL_SENSORS:
            entry = sensors[description.translation_key]
            assert entry["name"], (path.name, description.key)
            if description.states:
                assert set(entry["state"]) == set(description.states.values()), (
                    path.name,
                    description.key,
                )


@pytest.mark.parametrize(
    ("resources", "expected"),
    [
        # The aggregate wins when present.
        (
            {
                "/heatSources/compressor/powerElecActual": {"value": 65.0},
                "/heatSources/hs1/refrigerant/compressorElecPowerActual": {
                    "value": 712.0
                },
            },
            65.0,
        ),
        (
            {
                "/heatSources/hs1/refrigerant/compressorElecPowerActual": {
                    "value": 712.0
                }
            },
            712.0,
        ),
        # The spec's sentinel for an absent reading.
        (
            {
                "/heatSources/hs1/refrigerant/compressorElecPowerActual": {
                    "value": -3276.8
                }
            },
            None,
        ),
    ],
)
@pytest.mark.asyncio
async def test_compressor_power_falls_back_without_the_sentinel(
    hass, entry, device, firmware, resources, expected
):
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_data = BHCDeviceK40Local(
        device=GATEWAY, firmware="15.00.01", resources=resources
    )
    description = {d.key: d for d in LOCAL_SENSORS}["local_compressor_power"]

    assert BoschComLocalSensor(coordinator, entry, description).native_value == expected


@pytest.mark.asyncio
async def test_heater_flow_temperature_hides_the_sensor_markers(
    hass, entry, device, firmware
):
    """The spec declares open/short markers on the electric heater flow sensor."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    description = _optional("local_additional_heater_flow_temp")
    payload = {
        "type": "floatValue",
        "unitOfMeasure": "C",
        "state": [{"open": -32768}, {"short": 32768}],
    }

    coordinator.local_data = _local_device(
        resources={description.resource: {**payload, "value": 54.1}}
    )
    assert BoschComLocalSensor(coordinator, entry, description).native_value == 54.1
    coordinator.local_data = _local_device(
        resources={description.resource: {**payload, "value": -32768}}
    )
    assert BoschComLocalSensor(coordinator, entry, description).native_value is None


@pytest.mark.asyncio
async def test_local_on_off_sensors_wait_for_the_resource(
    hass, entry, device, firmware
):
    """Power limitation and thermal disinfection appear once served."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.async_set_updated_data(_cloud_device())
    coordinator.local_data = _local_device(
        resources={"/system/powerLimitation/active": {"value": "on"}}
    )
    coordinator.local_healthy = True
    entry.runtime_data = [coordinator]
    entities = []

    await binary_sensor_async_setup_entry(hass, entry, entities.extend)
    on_off = [e for e in entities if isinstance(e, BoschComK40LocalOnOffSensor)]
    assert [(e.translation_key, e.is_on) for e in on_off] == [
        ("local_power_limitation", True)
    ]

    coordinator.local_data = _local_device(
        resources={
            "/system/powerLimitation/active": {"value": "on"},
            "/dhwCircuits/dhw1/tdrunningStatus": {"value": "off"},
        }
    )
    coordinator.async_update_listeners()
    coordinator.async_update_listeners()
    on_off = [e for e in entities if isinstance(e, BoschComK40LocalOnOffSensor)]
    assert [(e.translation_key, e.is_on) for e in on_off] == [
        ("local_power_limitation", True),
        ("local_thermal_disinfection", False),
    ]
    assert on_off[1].device_class == BinarySensorDeviceClass.RUNNING

    coordinator.local_data = _local_device(
        resources={"/system/powerLimitation/active": {"value": "unexpected"}}
    )
    on_off[0]._attr_is_on = on_off[0]._read()
    assert on_off[0].available is False


def test_every_optional_local_key_is_unique() -> None:
    """New keys must not collide with each other or the always-on sensors."""
    keys = [d.key for d in (*LOCAL_SENSORS, *LOCAL_OPTIONAL_SENSORS)]
    assert len(keys) == len(set(keys))


def _module(**fields):
    base = dict(
        bus_id=None,
        token=None,
        version=None,
        product_name=None,
        hw_ident=None,
        product_serial=None,
        module_serial=None,
    )
    return BHCLocalModule(**{**base, **fields})


# The module inventory of the K 40 RF OpenAPI spec's basicInfo example.
_SPEC_MODULES = (
    _module(
        bus_id="8",
        token="8",
        version="23.06.02-5.33-d510f849",
        product_name="Compress CS6800iAW 12 E",
        hw_ident="XCU_THH",
        product_serial="83703740000878738215205",
    ),
    _module(
        bus_id="65281",
        token="8",
        version="3.06.02-5.33-d510f849",
        product_name="AW 4 OR-S",
        hw_ident="XCU_SRH",
        product_serial="83703740000968738215209",
    ),
    _module(
        bus_id="17",
        token="72",
        version="10.02.00",
        hw_ident="K40RF",
        module_serial="25302791000098738806125",
    ),
)


# The gateway hardware resources read with the inventory, values as in the
# K 40 RF OpenAPI spec. Brand and firmware come with the local poll.
_SPEC_GATEWAY_BRAND = {"/gateway/brand": {"value": "Buderus"}}
_SPEC_GATEWAY_IDENTITY = {
    "/gateway/versionHardware": {"value": "K30RF_v1"},
    "/gateway/eth/mac": {"value": "48:F1:7F:59:E3:36"},
    "/gateway/wifi/mac": {"value": "00:00:00:00:00:00"},
}


@pytest.mark.asyncio
async def test_module_inventory_names_the_appliance_model(
    hass, entry, device, firmware
):
    """The first non-gateway module with a name becomes the device's model."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    registry = dr.async_get(hass)
    registry_device = registry.async_get_or_create(
        config_entry_id=entry.entry_id, **coordinator.device_info
    )
    coordinator.local_client.async_get_modules = AsyncMock(return_value=_SPEC_MODULES)
    coordinator.local_healthy = True

    await coordinator._fetch_local_modules()

    assert coordinator.local_modules == _SPEC_MODULES
    assert coordinator.device_info["model"] == "Compress CS6800iAW 12 E"
    assert registry.async_get(registry_device.id).model == "Compress CS6800iAW 12 E"


@pytest.mark.asyncio
async def test_module_inventory_is_read_daily_and_only_while_local_works(
    hass, entry, device, firmware, freezer
):
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    read = coordinator.local_client.async_get_modules = AsyncMock(
        return_value=_SPEC_MODULES
    )

    coordinator.local_healthy = False
    await coordinator._fetch_local_modules()
    read.assert_not_awaited()

    coordinator.local_healthy = True
    await coordinator._fetch_local_modules()
    freezer.tick(timedelta(hours=23))
    await coordinator._fetch_local_modules()
    assert read.await_count == 1

    freezer.tick(timedelta(hours=2))
    await coordinator._fetch_local_modules()
    assert read.await_count == 2


@pytest.mark.asyncio
async def test_module_inventory_failure_retries_and_absence_does_not(
    hass, entry, device, firmware
):
    """A failed read is retried next poll; a gateway without it is not asked."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_healthy = True

    read = coordinator.local_client.async_get_modules = AsyncMock(
        side_effect=NotRespondingError("timeout")
    )
    await coordinator._fetch_local_modules()
    await coordinator._fetch_local_modules()
    assert read.await_count == 2
    assert coordinator.local_modules is None

    read = coordinator.local_client.async_get_modules = AsyncMock(return_value=None)
    await coordinator._fetch_local_modules()
    await coordinator._fetch_local_modules()
    assert read.await_count == 1
    assert "model" not in coordinator.device_info


@pytest.mark.asyncio
async def test_module_inventory_without_a_named_appliance_leaves_the_model(
    hass, entry, device, firmware
):
    """Only the gateway listed, or no names: nothing to call the appliance."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)

    coordinator._apply_appliance_model(
        (_module(hw_ident="K40RF", product_name="K 40 RF"), _module(bus_id="8"))
    )

    assert "model" not in coordinator.device_info


@pytest.mark.asyncio
async def test_appliance_model_uses_the_entry_scoped_device_lookup(
    hass, entry, device, firmware
):
    """Where the registry has it (HA 2026.8+), async_get_device is not called."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    # spec: an attribute outside the list, such as async_get_device, raises.
    registry = Mock(spec=["async_get_device_by_identifier", "async_update_device"])
    registry.async_get_device_by_identifier.return_value = Mock(id="device-1")

    with patch(
        "custom_components.bosch_homecom.coordinator.dr.async_get",
        return_value=registry,
    ):
        coordinator._apply_appliance_model(_SPEC_MODULES)

    registry.async_get_device_by_identifier.assert_called_once_with(
        (DOMAIN, coordinator.unique_id), entry.entry_id
    )
    registry.async_update_device.assert_called_once_with(
        "device-1", model="Compress CS6800iAW 12 E"
    )


@pytest.mark.asyncio
async def test_diagnostics_list_the_modules_without_serials(
    hass, entry, device, firmware
):
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.async_set_updated_data(_cloud_device())
    coordinator.local_modules = _SPEC_MODULES
    entry.runtime_data = [coordinator]

    dump = await async_get_config_entry_diagnostics(hass, entry)

    modules = dump["data"][0]["local_modules"]
    assert [m["product_name"] for m in modules] == [
        "Compress CS6800iAW 12 E",
        "AW 4 OR-S",
        None,
    ]
    assert modules[0]["version"] == "23.06.02-5.33-d510f849"
    assert modules[0]["product_serial"] == "**REDACTED**"
    assert "83703740000878738215205" not in str(dump)
    assert "25302791000098738806125" not in str(dump)


def test_every_local_sensor_has_a_unique_key() -> None:
    """Duplicate keys would collide in the entity registry."""
    keys = [d.key for d in LOCAL_SENSORS]
    assert len(keys) == len(set(keys))


@pytest.mark.asyncio
async def test_local_path_still_fetches_extra_endpoints(hass, entry, device, firmware):
    """Enabling local access must not silently stop the mixin's endpoints.

    The local path bypasses _K40ExtraEndpointsMixin._async_update_data, so it has
    to invoke the extra-endpoint and recordings fetches itself. Without this the
    additionalHeater / silentMode / dhwChargeDuration entities would quietly
    freeze for anyone who turns local access on.
    """
    entry.add_to_hass(hass)
    coordinator, bhc = _coordinator(hass, entry, device, firmware)
    coordinator.local_first.async_update = AsyncMock(
        return_value=K40Update(
            local=_local_device(),
            cloud=_cloud_device(),
            source="both",
            local_healthy=True,
        )
    )

    await coordinator._async_update_data()

    bhc.async_get_additional_heater_mode.assert_awaited_once()
    bhc.async_get_silent_mode.assert_awaited_once()
    bhc.async_get_dhw_charge_duration.assert_awaited_once()
    assert coordinator.extra_data["additional_heater"] == {"value": "off"}


# ---------------------------------------------------------------------------
# Local readings in the existing (cloud) entities
# ---------------------------------------------------------------------------

OUTDOOR = "/system/sensors/temperatures/outdoor_t1"


def _resource(path, value, **extra):
    return {path: {"id": path, "type": "floatValue", "value": value, **extra}}


def _cloud_with_circuits():
    """Cloud payload with the nodes the overlay touches."""
    return dataclasses.replace(
        _cloud_device(),
        outdoor_temp={"value": 9.0, "unitOfMeasure": "C"},
        heat_sources={
            "actualSupplyTemperature": {"value": 30.0, "unitOfMeasure": "C"},
            "pumpType": {"value": "air_water"},
        },
        dhw_circuits=[
            {
                "id": "/dhwCircuits/dhw1",
                "actualTemp": {"value": 40.0},
                "currentTemperatureLevel": {
                    "value": "eco",
                    "allowedValues": ["off", "eco", "low", "high"],
                },
                "operationMode": {"value": "ownprogram"},
            }
        ],
        heating_circuits=[
            {"id": "/heatingCircuits/hc1", "currentSuWiMode": {"value": "off"}}
        ],
    )


def test_overlay_replaces_shared_values_and_keeps_cloud_only_ones() -> None:
    """Same entities, one value each: the gateway's where it has one."""
    local = _local_device(
        resources={
            **_resource(OUTDOOR, 7.1, unitOfMeasure="C"),
            **_resource("/heatSources/actualSupplyTemperature", 28.8),
            **_resource("/heatSources/systemPressure", 1.7),
            **_resource("/dhwCircuits/dhw1/actualTemp", 36.5),
            "/dhwCircuits/dhw1/currentTemperatureLevel": {"value": "off"},
            "/heatingCircuits/hc1/currentSuWiMode": {"value": "forced"},
        }
    )

    data = _overlay_local(_cloud_with_circuits(), local)

    assert data.outdoor_temp == {
        "id": OUTDOOR,
        "type": "floatValue",
        "value": 7.1,
        "unitOfMeasure": "C",
    }
    assert data.heat_sources["actualSupplyTemperature"]["value"] == 28.8
    # Cloud lacked it, the gateway has it: now available.
    assert data.heat_sources["systemPressure"]["value"] == 1.7
    # Only the cloud has it: untouched.
    assert data.heat_sources["pumpType"] == {"value": "air_water"}
    dhw = data.dhw_circuits[0]
    assert dhw["actualTemp"]["value"] == 36.5
    # Merged, not swapped: the cloud's allowedValues survive.
    assert dhw["currentTemperatureLevel"] == {
        "value": "off",
        "allowedValues": ["off", "eco", "low", "high"],
    }
    assert dhw["operationMode"] == {"value": "ownprogram"}
    assert data.heating_circuits[0]["currentSuWiMode"]["value"] == "forced"


# Example payloads from the official K 40 RF OpenAPI spec
# (github.com/bosch-home-comfort/api-docs, openapi/k-40-rf.yaml).
_SPEC_TOTAL_CONSUMPTION = {
    "id": "/heatSources/emon/totalConsumption",
    "writeable": 0,
    "type": "emonValue",
    "values": [
        {"outputProduced": 30},
        {"eheater": 2},
        {"compressor": 14},
        {"solar": 27.9},
        {"burner": 156.9},
        {"electricity": 236.8},
        {"ventilation": 72.436},
        {"ventilationHeatRecovered": 15.314},
    ],
    "unit": "kWh",
}
_SPEC_EHEATER_STATUS = {
    "id": "/heatSources/Source/eHeater/status",
    "type": "stringValue",
    "writeable": 0,
    "value": "off",
    "allowedValues": ["off", "heating", "dhw", "pool", "pool_heat", "defrost", "alarm"],
}
_SPEC_PUMP_TYPE = {
    "id": "/heatSources/hs1/heatPumpType",
    "type": "stringValue",
    "writeable": 0,
    "value": "air_water",
    "allowedValues": ["air_water", "liquid_water", "exhaustAir_water"],
}
_SPEC_FLAME = {
    "id": "/heatSources/flameStatus",
    "type": "stringValue",
    "writeable": 0,
    "value": "off",
    "allowedValues": ["off", "on"],
}
_SPEC_NOTIFICATIONS = {
    "id": "/notifications",
    "type": "errorList",
    "writeable": 0,
    "values": [{"dcd": "4U", "ccd": 521, "orig": "8", "dlv": "8", "fc": "4"}],
}
_SPEC_CYLINDER_TEMP = {
    "id": "/heatSources/dhw/cylinderTemperature",
    "type": "floatValue",
    "writeable": 0,
    "value": 24.4,
    "unitOfMeasure": "C",
}


def test_overlay_feeds_the_cloud_sensors_from_spec_payloads() -> None:
    """The spec's payloads land where the existing cloud sensors read them."""
    cloud = dataclasses.replace(
        _cloud_with_circuits(),
        flame_indication={"value": "on"},
        heat_sources={
            "pumpType": {"value": "liquid_water"},
            "consumption": {"values": [{"compressor": 1.0}], "unit": "kWh"},
        },
    )
    local = _local_device(
        resources={
            "/heatSources/emon/totalConsumption": _SPEC_TOTAL_CONSUMPTION,
            "/heatSources/Source/eHeater/status": _SPEC_EHEATER_STATUS,
            "/heatSources/hs1/heatPumpType": _SPEC_PUMP_TYPE,
            "/heatSources/flameStatus": _SPEC_FLAME,
        }
    )

    data = _overlay_local(cloud, local)

    hs = data.heat_sources
    assert _emon_part(hs["consumption"], "compressor") == 14.0
    assert _emon_part(hs["consumption"], "burner") == 156.9
    assert hs["eHeaterStatus"]["value"] == "off"
    assert hs["pumpType"]["value"] == "air_water"
    # The flame sensor reads the node's value.
    assert data.flame_indication["value"] == "off"


def test_overlay_adds_no_flame_where_the_cloud_has_none() -> None:
    """A heat pump whose gateway answers flameStatus gains no flame entity."""
    local = _local_device(resources={"/heatSources/flameStatus": _SPEC_FLAME})

    data = _overlay_local(_cloud_with_circuits(), local)

    assert data.flame_indication is None


def test_overlay_notifications_only_replace_a_missing_cloud_list() -> None:
    """The local list has no history, so a cloud list is never replaced."""
    local = _local_device(resources={"/notifications": _SPEC_NOTIFICATIONS})
    cloud_list = [{"dcd": "A01", "ccd": 5, "act": "H"}]

    kept = _overlay_local(
        dataclasses.replace(_cloud_with_circuits(), notifications=cloud_list), local
    )
    filled = _overlay_local(_cloud_with_circuits(), local)

    assert kept.notifications == cloud_list
    assert filled.notifications == _SPEC_NOTIFICATIONS["values"]
    # The notifications sensor shows the display code with its cause code.
    assert _notifications_state(filled.notifications) == "4U-521"


def test_overlay_dhw_temperature_falls_back_to_the_cylinder_sensor() -> None:
    """Without dhw1/actualTemp the storage cylinder sensor stands in."""
    local = _local_device(
        resources={"/heatSources/dhw/cylinderTemperature": _SPEC_CYLINDER_TEMP}
    )

    data = _overlay_local(_cloud_with_circuits(), local)
    assert data.dhw_circuits[0]["actualTemp"]["value"] == 24.4

    local = _local_device(
        resources={
            "/heatSources/dhw/cylinderTemperature": _SPEC_CYLINDER_TEMP,
            **_resource("/dhwCircuits/dhw1/actualTemp", 51.0),
        }
    )
    data = _overlay_local(_cloud_with_circuits(), local)
    assert data.dhw_circuits[0]["actualTemp"]["value"] == 51.0


def test_overlay_does_not_mutate_the_cloud_payload() -> None:
    """The held cloud data is reused each cycle, so it must stay pristine."""
    cloud = _cloud_with_circuits()
    _overlay_local(
        cloud, _local_device(resources=_resource("/dhwCircuits/dhw1/actualTemp", 1.0))
    )
    assert cloud.dhw_circuits[0]["actualTemp"] == {"value": 40.0}


def test_overlay_without_local_data_is_a_no_op() -> None:
    """No gateway payload, no change."""
    cloud = _cloud_with_circuits()
    assert _overlay_local(cloud, None) is cloud


@pytest.mark.asyncio
async def test_both_transports_ok_prefers_the_gateway_values(
    hass, entry, device, firmware
):
    """With both answering, a shared value comes from the gateway."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_first.async_update = AsyncMock(
        return_value=K40Update(
            local=_local_device(resources=_resource(OUTDOOR, 7.1)),
            cloud=_cloud_device(),
            source="both",
            local_healthy=True,
        )
    )

    data = await coordinator._async_update_data()

    assert data.outdoor_temp["value"] == 7.1


def _token_owner(hass, entry, device, firmware, token_error):
    """A local-enabled coordinator that owns the token and fails to refresh it."""
    coordinator, bhc = _coordinator(hass, entry, device, firmware)
    coordinator.auth_provider = True
    coordinator.data = _cloud_with_circuits()
    bhc.get_token = AsyncMock(side_effect=token_error)
    coordinator.local_first.async_update = AsyncMock()
    coordinator.local_client.async_update = AsyncMock(
        return_value=_local_device(resources=_resource(OUTDOOR, 7.1))
    )
    return coordinator, bhc


@pytest.mark.asyncio
async def test_rejected_token_keeps_the_entities_live_and_starts_reauth(
    hass, entry, device, firmware
):
    """A dead refresh token must not take the gateway readings down with it."""
    entry.add_to_hass(hass)
    coordinator, bhc = _token_owner(
        hass, entry, device, firmware, AuthFailedError("Failed to refresh")
    )
    entry.async_start_reauth = Mock()

    data = await coordinator._async_update_data()

    entry.async_start_reauth.assert_called_once()
    assert data.outdoor_temp["value"] == 7.1
    assert data.heat_sources["actualSupplyTemperature"]["value"] == 30.0
    # The cloud is not asked again: its own token check would only fail.
    coordinator.local_first.async_update.assert_not_awaited()
    bhc.async_get_additional_heater_mode.assert_not_awaited()
    assert coordinator.local_source == "local"
    assert coordinator.local_healthy is True


@pytest.mark.asyncio
async def test_unreachable_token_endpoint_serves_local_without_reauth(
    hass, entry, device, firmware
):
    """A DNS timeout on the token endpoint is no reason to bother the user."""
    entry.add_to_hass(hass)
    coordinator, _ = _token_owner(
        hass,
        entry,
        device,
        firmware,
        NotRespondingError("https://singlekey-id.com/auth/connect/token"),
    )
    entry.async_start_reauth = Mock()

    data = await coordinator._async_update_data()

    entry.async_start_reauth.assert_not_called()
    assert data.outdoor_temp["value"] == 7.1


@pytest.mark.asyncio
async def test_unusable_token_and_unreachable_gateway_fails(
    hass, entry, device, firmware
):
    """With both down there is nothing current to show."""
    entry.add_to_hass(hass)
    coordinator, _ = _token_owner(
        hass, entry, device, firmware, AuthFailedError("Failed to refresh")
    )
    coordinator.local_healthy = True
    coordinator.local_client.async_update = AsyncMock(
        side_effect=NotRespondingError("gateway")
    )
    entry.async_start_reauth = Mock()

    with pytest.raises(UpdateFailed, match="No usable cloud token"):
        await coordinator._async_update_data()

    assert coordinator.local_healthy is False


@pytest.mark.asyncio
async def test_unusable_token_skips_a_parked_local_transport(
    hass, entry, device, firmware
):
    """A gateway token that was already rejected is not retried here either."""
    entry.add_to_hass(hass)
    coordinator, _ = _token_owner(
        hass, entry, device, firmware, AuthFailedError("Failed to refresh")
    )
    coordinator.local_first._local_disabled = True
    entry.async_start_reauth = Mock()

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    coordinator.local_client.async_update.assert_not_awaited()


def _cloud_401(hass, entry, device, firmware, *, auth_provider=True):
    """A coordinator whose cloud answers 401 while the gateway is fine (#221)."""
    coordinator, bhc = _coordinator(hass, entry, device, firmware)
    coordinator.auth_provider = auth_provider
    coordinator.data = _cloud_with_circuits()
    coordinator.local_first.async_update = AsyncMock(side_effect=AuthFailedError("401"))
    coordinator.local_client.async_update = AsyncMock(
        return_value=_local_device(resources=_resource(OUTDOOR, 7.1))
    )
    entry.async_start_reauth = Mock()
    return coordinator, bhc


async def _polls(coordinator, count):
    for _ in range(count):
        data = await coordinator._async_update_data()
    return data


@pytest.mark.asyncio
async def test_cloud_401_keeps_the_gateway_live_without_reauth(
    hass, entry, device, firmware
):
    """A 401 from the update serves the gateway; one alone starts no reauth.

    On a multi-device setup a 401 can be the shared token being rotated, so a
    single one must not turn into a reauth flow. The local-only sensors must
    not freeze on their last reading either.
    """
    entry.add_to_hass(hass)
    coordinator, bhc = _cloud_401(hass, entry, device, firmware)
    coordinator.local_healthy = False

    data = await coordinator._async_update_data()

    assert data.outdoor_temp["value"] == 7.1
    assert data.heat_sources["actualSupplyTemperature"]["value"] == 30.0
    assert coordinator.local_source == "local"
    assert coordinator.local_healthy is True
    entry.async_start_reauth.assert_not_called()
    assert call(force=True) not in bhc.get_token.await_args_list


@pytest.mark.asyncio
async def test_cloud_401_run_forces_one_token_refresh(hass, entry, device, firmware):
    """A revoked session is noticed: the token is refreshed by force, once."""
    entry.add_to_hass(hass)
    coordinator, bhc = _cloud_401(hass, entry, device, firmware)

    async def _rotate(*, force=False):
        if force:
            bhc.token = "rotated-token"
            bhc.refresh_token = "rotated-refresh"

    bhc.get_token = AsyncMock(side_effect=_rotate)

    await _polls(coordinator, CLOUD_AUTH_FAILURES_BEFORE_REFRESH - 1)
    assert call(force=True) not in bhc.get_token.await_args_list

    await _polls(coordinator, 2)

    assert bhc.get_token.await_args_list.count(call(force=True)) == 1
    assert entry.data[CONF_TOKEN] == "rotated-token"
    assert entry.data[CONF_REFRESH] == "rotated-refresh"
    entry.async_start_reauth.assert_not_called()


@pytest.mark.asyncio
async def test_rejected_forced_refresh_starts_reauth_and_parks_the_cloud(
    hass, entry, device, firmware
):
    """A dead login starts the reauth; the cloud is not asked until it is done."""
    entry.add_to_hass(hass)
    coordinator, bhc = _cloud_401(hass, entry, device, firmware)

    async def _refresh(*, force=False):
        if force:
            raise AuthFailedError("Failed to refresh")

    bhc.get_token = AsyncMock(side_effect=_refresh)

    await _polls(coordinator, CLOUD_AUTH_FAILURES_BEFORE_REFRESH)
    entry.async_start_reauth.assert_called_once_with(hass)

    coordinator.local_first.async_update.reset_mock()
    data = await _polls(coordinator, 2)

    coordinator.local_first.async_update.assert_not_awaited()
    entry.async_start_reauth.assert_called_once_with(hass)
    assert data.outdoor_temp["value"] == 7.1


@pytest.mark.asyncio
async def test_cloud_401_after_a_good_refresh_is_a_cloud_outage(
    hass, entry, device, firmware, caplog
):
    """A fresh token refused as well is the HomeCom API, not the login.

    No reauth: a browser re-login would only hand back the same kind of
    token, and parking the cloud would stop the retries exactly when they are
    right. The gateway stays live, the cloud keeps being asked, the cloud-only
    values expire through the usual hold, one warning is logged, and the
    refresh is forced again every threshold polls.
    """
    entry.add_to_hass(hass)
    coordinator, bhc = _cloud_401(hass, entry, device, firmware)
    polls = 4 * CLOUD_AUTH_FAILURES_BEFORE_REFRESH
    assert polls > MAX_CLOUD_FAILURES_WITH_LOCAL + 1

    for _ in range(polls):
        data = await coordinator._async_update_data()
        coordinator.data = data

    entry.async_start_reauth.assert_not_called()
    assert coordinator.local_first.async_update.await_count == polls
    assert bhc.get_token.await_args_list.count(call(force=True)) == 4
    assert caplog.text.count("refuses a freshly refreshed token") == 1
    assert data.outdoor_temp["value"] == 7.1
    assert data.heat_sources.get("pumpType") is None


@pytest.mark.asyncio
async def test_refresh_rejected_later_in_a_401_run_starts_reauth(
    hass, entry, device, firmware
):
    """Once SingleKey turns the refresh down, the login is gone after all."""
    entry.add_to_hass(hass)
    coordinator, bhc = _cloud_401(hass, entry, device, firmware)
    forced = 0

    async def _refresh(*, force=False):
        nonlocal forced
        if force:
            forced += 1
            if forced > 1:
                raise AuthFailedError("Failed to refresh")

    bhc.get_token = AsyncMock(side_effect=_refresh)

    await _polls(coordinator, 2 * CLOUD_AUTH_FAILURES_BEFORE_REFRESH - 1)
    entry.async_start_reauth.assert_not_called()

    await _polls(coordinator, 1)
    entry.async_start_reauth.assert_called_once_with(hass)

    coordinator.local_first.async_update.reset_mock()
    await _polls(coordinator, 1)
    coordinator.local_first.async_update.assert_not_awaited()


@pytest.mark.asyncio
async def test_good_cloud_read_resets_the_401_count(hass, entry, device, firmware):
    """Scattered 401s from token rotation never add up to a forced refresh."""
    entry.add_to_hass(hass)
    coordinator, bhc = _cloud_401(hass, entry, device, firmware)
    good = K40Update(
        local=_local_device(),
        cloud=_cloud_with_circuits(),
        source="both",
        local_healthy=True,
        local_error=None,
        cloud_error=None,
    )
    side_effects = [AuthFailedError("401")] * (CLOUD_AUTH_FAILURES_BEFORE_REFRESH - 1)
    coordinator.local_first.async_update = AsyncMock(
        side_effect=[*side_effects, good, *side_effects]
    )

    await _polls(coordinator, 2 * CLOUD_AUTH_FAILURES_BEFORE_REFRESH - 1)

    assert call(force=True) not in bhc.get_token.await_args_list
    entry.async_start_reauth.assert_not_called()


@pytest.mark.asyncio
async def test_cloud_401_on_a_gateway_that_is_not_the_auth_provider(
    hass, entry, device, firmware
):
    """The entry's first device owns the token, e.g. a commodule listed first."""
    entry.add_to_hass(hass)
    coordinator, bhc = _cloud_401(hass, entry, device, firmware, auth_provider=False)
    provider, provider_bhc = _coordinator(hass, entry, device, firmware, local=False)
    provider.auth_provider = True
    entry.runtime_data = [provider, coordinator]

    await _polls(coordinator, CLOUD_AUTH_FAILURES_BEFORE_REFRESH)

    provider_bhc.get_token.assert_awaited_once_with(force=True)
    bhc.get_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_token_refresh_dns_timeout_without_local_is_update_failed(
    hass, entry, device, firmware
):
    """Cloud-only: an unreachable token endpoint is a plain UpdateFailed."""
    entry.add_to_hass(hass)
    coordinator, bhc = _coordinator(hass, entry, device, firmware, local=False)
    coordinator.auth_provider = True
    bhc.get_token = AsyncMock(side_effect=NotRespondingError("token endpoint"))

    with pytest.raises(UpdateFailed, match="Token refresh failed"):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_cloud_only_values_go_empty_after_the_bound(
    hass, entry, device, firmware
):
    """Shared values stay live; cloud-only ones are held briefly, then cleared."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.data = dataclasses.replace(
        _cloud_with_circuits(), notifications=[{"code": "A01"}]
    )
    coordinator.local_first.async_update = AsyncMock(
        return_value=K40Update(
            local=_local_device(resources=_resource(OUTDOOR, 7.1)),
            cloud=None,
            source="local",
            local_healthy=True,
            cloud_error="504",
        )
    )

    for _ in range(MAX_CLOUD_FAILURES_WITH_LOCAL):
        coordinator.data = await coordinator._async_update_data()
    assert coordinator.data.notifications == [{"code": "A01"}]
    assert coordinator.data.dhw_circuits[0]["operationMode"] == {"value": "ownprogram"}

    coordinator.data = await coordinator._async_update_data()

    assert coordinator.data.notifications is None
    assert "operationMode" not in coordinator.data.dhw_circuits[0]
    assert coordinator.data.outdoor_temp["value"] == 7.1


@pytest.mark.asyncio
async def test_cloud_back_reloads_an_entry_set_up_without_it(
    hass, entry, device, firmware
):
    """Cloud-only entities were never created, so reload once the cloud answers."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.cloud_setup_pending = True
    coordinator.local_first.async_update = AsyncMock(
        return_value=K40Update(
            local=_local_device(),
            cloud=_cloud_device(),
            source="both",
            local_healthy=True,
        )
    )

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    reload.assert_called_once_with(entry.entry_id)
    assert coordinator.cloud_setup_pending is False


def _local_only_update() -> K40Update:
    return K40Update(
        local=_local_device(resources=_resource(OUTDOOR, 7.1)),
        cloud=None,
        source="local",
        local_healthy=True,
        cloud_error="504",
    )


@pytest.mark.asyncio
async def test_cloud_down_at_the_first_refresh_reloads_once_it_answers(
    hass, entry, device, firmware
):
    """Token fine, first cloud read failed: only the skeleton reached the
    platforms, so the cloud-only entities are missing until a reload."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    both = K40Update(
        local=_local_device(),
        cloud=_cloud_device(),
        source="both",
        local_healthy=True,
    )
    coordinator.local_first.async_update = AsyncMock(
        side_effect=[_local_only_update(), both, both]
    )

    coordinator.data = await coordinator._async_update_data()
    assert coordinator.cloud_setup_pending is True

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        coordinator.data = await coordinator._async_update_data()
        coordinator.data = await coordinator._async_update_data()

    reload.assert_called_once_with(entry.entry_id)
    assert coordinator.cloud_setup_pending is False


@pytest.mark.asyncio
async def test_cloud_outage_after_setup_does_not_reload(hass, entry, device, firmware):
    """The entities exist already: a later outage, even past the hold, and
    the cloud coming back need no reload."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.data = _cloud_with_circuits()
    coordinator.local_first.async_update = AsyncMock(
        side_effect=[_local_only_update()] * (MAX_CLOUD_FAILURES_WITH_LOCAL + 2)
        + [
            K40Update(
                local=_local_device(),
                cloud=_cloud_device(),
                source="both",
                local_healthy=True,
            )
        ]
    )

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        for _ in range(MAX_CLOUD_FAILURES_WITH_LOCAL + 3):
            coordinator.data = await coordinator._async_update_data()

    assert coordinator.cloud_setup_pending is False
    reload.assert_not_called()


def _local_entry(**data):
    return MockConfigEntry(
        domain=DOMAIN,
        title="test-user",
        unique_id="test-user",
        data={
            CONF_DEVICES: {f"{GATEWAY}_k40": True, "555_rac": True},
            CONF_LOCAL: {
                GATEWAY: {CONF_LOCAL_HOST: "192.0.2.10", CONF_LOCAL_TOKEN: LOCAL_TOKEN}
            },
            CONF_REFRESH: "refresh",
            CONF_TOKEN: "token",
            CONF_USERNAME: "test-user",
            **data,
        },
    )


def test_local_only_devices_come_from_the_entry() -> None:
    """Only selected gateways with local access can be set up without the cloud."""
    assert _local_only_devices(_local_entry()) == [
        {"deviceId": GATEWAY, "deviceType": "k40"}
    ]
    assert _local_only_devices(_local_entry(**{CONF_LOCAL: {}})) == []
    assert (
        _local_only_devices(_local_entry(**{CONF_DEVICES: {f"{GATEWAY}_k40": False}}))
        == []
    )


@pytest.mark.parametrize(
    ("cloud_error", "reauth"),
    [(AuthFailedError("Failed to refresh"), True), (ApiError("504"), False)],
)
async def test_setup_without_the_cloud_uses_the_gateway(hass, cloud_error, reauth):
    """An expired login or a cloud outage at startup still sets up the gateway."""
    entry = _local_entry()
    entry.add_to_hass(hass)
    local = _local_device(
        resources={
            **_resource(OUTDOOR, 7.1, unitOfMeasure="C"),
            **_resource("/heatSources/actualSupplyTemperature", 28.8),
            **_resource("/dhwCircuits/dhw1/actualTemp", 36.5),
        }
    )
    bhc = AsyncMock()
    bhc.token = "token"
    bhc.refresh_token = "refresh"
    bhc.async_get_devices.side_effect = cloud_error

    with (
        patch(
            "custom_components.bosch_homecom.HomeComAlt.create",
            new=AsyncMock(return_value=bhc),
        ),
        patch(
            "custom_components.bosch_homecom.HomeComK40.get_token",
            new=AsyncMock(side_effect=cloud_error),
        ),
        patch(
            "custom_components.bosch_homecom.HomeComK40.async_update",
            new=AsyncMock(side_effect=ApiError("504")),
        ),
        patch(
            "custom_components.bosch_homecom.HomeComK40Local.async_update",
            new=AsyncMock(return_value=local),
        ),
        patch(
            "custom_components.bosch_homecom.HomeComK40Local.async_get_modules",
            new=AsyncMock(return_value=_SPEC_MODULES),
        ),
        patch(
            "custom_components.bosch_homecom.HomeComK40Local.async_get_resources",
            new=AsyncMock(return_value=_SPEC_GATEWAY_IDENTITY),
        ),
        patch.object(entry, "async_start_reauth") as start_reauth,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # The gateway names the appliance even without the cloud.
        device_entries = dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        )
        (device_entry,) = [d for d in device_entries if d.via_device_id is None]
        assert device_entry.model == "Compress CS6800iAW 12 E"
        # ...and setup connects the module sub-devices via the appliance.
        assert sorted(
            d.model_id for d in device_entries if d.via_device_id == device_entry.id
        ) == ["K40RF", "XCU_SRH", "XCU_THH"]

        assert entry.state is ConfigEntryState.LOADED
        assert bool(start_reauth.call_count) is reauth
        (coordinator,) = entry.runtime_data
        assert coordinator.cloud_setup_pending is True
        assert coordinator.data.outdoor_temp["value"] == 7.1

        outdoor = [
            state for state in hass.states.async_all("sensor") if state.state == "7.1"
        ]
        assert outdoor, "outdoor temperature entity not served from the gateway"

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_setup_without_cloud_or_local_access_still_fails(hass):
    """Nothing to read locally: keep the old behaviour (reauth / retry)."""
    entry = _local_entry(**{CONF_LOCAL: {}})
    entry.add_to_hass(hass)
    bhc = AsyncMock()
    bhc.async_get_devices.side_effect = AuthFailedError("Failed to refresh")

    with patch(
        "custom_components.bosch_homecom.HomeComAlt.create",
        new=AsyncMock(return_value=bhc),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR


def test_overlay_derives_the_operation_modes_from_the_status() -> None:
    """No operationMode resource locally: it comes from overallStatus."""
    cloud = dataclasses.replace(
        _cloud_with_circuits(),
        heating_circuits=[
            {
                "id": "/heatingCircuits/hc1",
                "operationMode": {
                    "value": "auto",
                    "allowedValues": ["off", "manual", "auto"],
                },
            }
        ],
    )
    local = _local_device(hc_status="heating_manual_on", dhw_mode="eco")

    data = _overlay_local(cloud, local)

    assert data.heating_circuits[0]["operationMode"] == {
        "value": "manual",
        "allowedValues": ["off", "manual", "auto"],
    }
    assert data.dhw_circuits[0]["operationMode"]["value"] == "eco"


def test_overlay_keeps_the_mode_for_statuses_without_one() -> None:
    """Away, holiday and the like say nothing about the mode."""
    cloud = _cloud_with_circuits()
    data = _overlay_local(cloud, _local_device(hc_status="away", dhw_mode=None))

    assert "operationMode" not in data.heating_circuits[0]
    assert data.dhw_circuits[0]["operationMode"] == {"value": "ownprogram"}


def _module_devices(hass, entry, coordinator):
    """The module sub-devices registered for ``entry``, by model_id."""
    registry = dr.async_get(hass)
    parent = registry.async_get_device(identifiers={(DOMAIN, coordinator.unique_id)})
    return {
        d.model_id: d
        for d in dr.async_entries_for_config_entry(registry, entry.entry_id)
        if d.via_device_id == parent.id
    }


@pytest.mark.asyncio
async def test_modules_become_sub_devices_of_the_appliance(
    hass, entry, device, firmware
):
    """Each module gets a device with its own model, firmware and serial."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **coordinator.device_info
    )
    coordinator.local_client.async_get_modules = AsyncMock(return_value=_SPEC_MODULES)
    coordinator.local_client.async_get_resources = AsyncMock(
        return_value=_SPEC_GATEWAY_IDENTITY
    )
    coordinator.local_data = _local_device(resources=_SPEC_GATEWAY_BRAND)
    coordinator.local_healthy = True

    await coordinator._fetch_local_modules()

    # Only the hardware identity is read again; brand and firmware are polled.
    coordinator.local_client.async_get_resources.assert_awaited_once_with(
        LOCAL_GATEWAY_HARDWARE
    )
    devices = _module_devices(hass, entry, coordinator)
    assert set(devices) == {"XCU_THH", "XCU_SRH", "K40RF"}
    outdoor = devices["XCU_SRH"]
    assert outdoor.name == "AW 4 OR-S"
    assert outdoor.model == "AW 4 OR-S"
    assert outdoor.sw_version == "3.06.02-5.33-d510f849"
    assert outdoor.serial_number == "83703740000968738215209"
    gateway = devices["K40RF"]
    assert gateway.name == "K40RF"
    assert gateway.serial_number == "25302791000098738806125"
    # The gateway's own identity goes on its device only; brand on all.
    assert gateway.hw_version == "K30RF_v1"
    assert gateway.connections == {(dr.CONNECTION_NETWORK_MAC, "48:f1:7f:59:e3:36")}
    assert outdoor.hw_version is None
    assert outdoor.connections == set()
    assert {d.manufacturer for d in devices.values()} == {"Buderus"}
    # Serials are not part of any identifier.
    for d in devices.values():
        assert not any("8370374" in i or "2530279" in i for _, i in d.identifiers)


@pytest.mark.asyncio
async def test_module_sub_devices_follow_the_inventory(hass, entry, device, firmware):
    """Reordering keeps devices; a gone module is detached, a new one added."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **coordinator.device_info
    )
    coordinator.local_modules = _SPEC_MODULES
    coordinator.async_sync_module_devices()
    ids = {k: d.id for k, d in _module_devices(hass, entry, coordinator).items()}

    coordinator.local_modules = tuple(reversed(_SPEC_MODULES))
    coordinator.async_sync_module_devices()
    assert {
        k: d.id for k, d in _module_devices(hass, entry, coordinator).items()
    } == ids

    added = _module(bus_id="48", token="8", product_name="HMC", hw_ident="HMC")
    coordinator.local_modules = (*_SPEC_MODULES[:2], added)
    coordinator.async_sync_module_devices()
    assert set(_module_devices(hass, entry, coordinator)) == {
        "XCU_THH",
        "XCU_SRH",
        "HMC",
    }


@pytest.mark.asyncio
async def test_module_sub_devices_wait_for_the_appliance_device(
    hass, entry, device, firmware
):
    """Before setup registers the appliance there is nothing to connect via."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_modules = _SPEC_MODULES

    coordinator.async_sync_module_devices()
    assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) == []

    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **coordinator.device_info
    )
    coordinator.async_sync_module_devices()
    assert len(_module_devices(hass, entry, coordinator)) == 3


def test_module_key_never_uses_the_serial() -> None:
    """Without a bus address: hardware ident, then position."""
    assert local_module_key(_SPEC_MODULES[1], 1) == "65281-8"
    assert (
        local_module_key(_module(hw_ident="K40RF", module_serial="2530"), 0) == "K40RF"
    )
    assert local_module_key(_module(product_serial="8370"), 4) == "index-4"


# A CS5800iAW's real inventory (serials replaced): the K40RF is listed twice,
# at 15.00 and at the gateway's running 15.00.01, plus an HMI without a name.
_CS5800_MODULES = (
    _module(
        bus_id="8",
        token="8",
        version="12.17.1-fbbde910",
        product_name="Compress CS5800iAW 12 MB",
        hw_ident="XCU_THH",
        product_serial="P1",
        module_serial="M1",
    ),
    _module(
        bus_id="253",
        token="16",
        version="47.12-FIELD",
        hw_ident="HMI_module_02_800-20_GSBS_BO_111x",
        module_serial="M2",
    ),
    _module(
        bus_id="17", token="75", version="15.00", hw_ident="K40RF", module_serial="M3"
    ),
    _module(
        bus_id="65281",
        token="8",
        version="9.17.2-aea82289",
        product_name="AW 7 OR-S",
        hw_ident="XCU_SRH",
        product_serial="P4",
        module_serial="M4",
    ),
    _module(
        bus_id="17",
        token="72",
        version="15.00.01",
        hw_ident="K40RF",
        module_serial="M3",
    ),
)


def _cs5800_identity():
    return {
        "/gateway/versionHardware": "K40RF_v1",
        "/gateway/eth/mac": "f0:4a:3d:00:00:20",
        "/gateway/wifi/mac": "f0:4a:3d:00:00:21",
    }


def _cs5800_poll(firmware="15.00.01"):
    return _local_device(
        resources={
            "/gateway/brand": {"value": "Bosch"},
            "/gateway/versionFirmware": {"value": firmware},
        }
    )


@pytest.mark.asyncio
async def test_duplicate_gateway_entries_become_one_device(
    hass, entry, device, firmware
):
    """Only the K40RF entry on the gateway's firmware is the gateway's device."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=entry.entry_id, **coordinator.device_info
    )
    coordinator.local_modules = _CS5800_MODULES
    coordinator.local_gateway_identity = _cs5800_identity()
    coordinator.local_data = _cs5800_poll()

    coordinator.async_sync_module_devices()
    coordinator.async_sync_module_devices()

    parent = registry.async_get_device(identifiers={(DOMAIN, coordinator.unique_id)})
    modules = [
        d
        for d in dr.async_entries_for_config_entry(registry, entry.entry_id)
        if d.via_device_id == parent.id
    ]
    assert len(modules) == 4
    gateways = [d for d in modules if d.model_id == "K40RF"]
    assert len(gateways) == 1
    gateway = gateways[0]
    assert gateway.sw_version == "15.00.01"
    assert gateway.manufacturer == "Bosch"
    assert gateway.hw_version == "K40RF_v1"
    assert gateway.connections == {
        (dr.CONNECTION_NETWORK_MAC, "f0:4a:3d:00:00:20"),
        (dr.CONNECTION_NETWORK_MAC, "f0:4a:3d:00:00:21"),
    }


@pytest.mark.asyncio
async def test_gateway_device_survives_a_firmware_update(hass, entry, device, firmware):
    """The running K40RF entry moving to another bus slot keeps the device."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=entry.entry_id, **coordinator.device_info
    )
    coordinator.local_modules = _CS5800_MODULES
    coordinator.local_gateway_identity = _cs5800_identity()
    coordinator.local_data = _cs5800_poll("15.00.01")
    coordinator.async_sync_module_devices()
    before = _module_devices(hass, entry, coordinator)["K40RF"]

    # The older slot now runs the gateway's firmware.
    coordinator.local_data = _cs5800_poll("15.00")
    coordinator.async_sync_module_devices()
    after = _module_devices(hass, entry, coordinator)["K40RF"]

    assert after.id == before.id
    assert after.sw_version == "15.00"


@pytest.mark.asyncio
async def test_hardware_read_failure_keeps_the_inventory(hass, entry, device, firmware):
    """The MACs are decoration: failing to read them never drops the modules."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **coordinator.device_info
    )
    coordinator.local_client.async_get_modules = AsyncMock(return_value=_SPEC_MODULES)
    coordinator.local_client.async_get_resources = AsyncMock(
        side_effect=NotRespondingError("timeout")
    )
    coordinator.local_healthy = True

    await coordinator._fetch_local_modules()

    assert coordinator.local_modules == _SPEC_MODULES
    assert coordinator._last_local_modules_fetch is not None
    devices = _module_devices(hass, entry, coordinator)
    assert set(devices) == {"XCU_THH", "XCU_SRH", "K40RF"}
    assert devices["K40RF"].connections == set()


@pytest.mark.asyncio
async def test_module_devices_go_once_local_access_is_off(
    hass, entry, device, firmware
):
    """Without local access nothing would ever update or remove them."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=entry.entry_id, **coordinator.device_info
    )
    coordinator.local_modules = _SPEC_MODULES
    coordinator.async_sync_module_devices()
    assert len(_module_devices(hass, entry, coordinator)) == 3

    cloud_only, _ = _coordinator(hass, entry, device, firmware, local=False)
    cloud_only.async_sync_module_devices()

    assert _module_devices(hass, entry, coordinator) == {}
    assert registry.async_get_device(identifiers={(DOMAIN, coordinator.unique_id)})


@pytest.mark.asyncio
async def test_only_stale_module_devices_can_be_deleted(hass, entry, device, firmware):
    """The appliance and listed modules stay; a module gone from it may go."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    registry = dr.async_get(hass)
    parent = registry.async_get_or_create(
        config_entry_id=entry.entry_id, **coordinator.device_info
    )
    coordinator.local_modules = _SPEC_MODULES
    coordinator.async_sync_module_devices()
    entry.runtime_data = [coordinator]
    listed = _module_devices(hass, entry, coordinator)["XCU_SRH"]
    stale = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, coordinator.module_device_identifier("99-9"))},
    )
    orphan = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "other-gateway-module-8-8")},
    )

    assert await async_remove_config_entry_device(hass, entry, parent) is False
    assert await async_remove_config_entry_device(hass, entry, listed) is False
    assert await async_remove_config_entry_device(hass, entry, stale) is True
    assert await async_remove_config_entry_device(hass, entry, orphan) is True


@pytest.mark.asyncio
async def test_local_silent_status_is_discovered_and_tracks_gateway(
    hass, entry, device, firmware
):
    """The read-only silent status appears only when served, as an enum."""
    entry.add_to_hass(hass)
    coordinator, _ = _coordinator(hass, entry, device, firmware)
    coordinator.local_healthy = True
    entities, pending = [], []
    for candidate in _local_optional_candidates(coordinator, entry):
        _add_or_defer(candidate, entities, pending)
    assert not any(
        e.entity_description.key == "local_silent_mode_status" for e in entities
    )
    added = []
    _add_pending_sensors_later(coordinator, entry, pending, added.extend)
    resource = "/system/powerConstraints/silentMode/status"
    coordinator.local_data = _local_device(resources={resource: {"value": "active"}})
    coordinator.async_update_listeners()
    coordinator.async_update_listeners()
    silent = [
        e for e in added if e.entity_description.key == "local_silent_mode_status"
    ]
    assert len(silent) == 1
    sensor = silent[0]
    assert sensor.device_class == SensorDeviceClass.ENUM
    assert sensor.options == ["active", "inactive"]
    assert sensor.native_value == "active"

    coordinator.local_data = _local_device(resources={resource: {"value": "inactive"}})
    sensor.set_attr()
    assert sensor.native_value == "inactive"
    coordinator.local_healthy = False
    assert not sensor.available
