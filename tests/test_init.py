"""Test component setup."""

from datetime import timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_CODE, CONF_TOKEN, CONF_USERNAME
from homeassistant.core import Context
from homeassistant.exceptions import ConfigEntryNotReady, Unauthorized, UnknownUser
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homecom_alt import BaconMqttClient, BHCDeviceRac, HomeComAlt, NotRespondingError
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.bosch_homecom import PLATFORMS
from custom_components.bosch_homecom.const import (
    CONF_DEVICES,
    CONF_REFRESH,
    DOMAIN,
    MANUFACTURER,
)


@pytest.fixture
def bhc():
    """Fixture for HomeComAlt instance."""
    return Mock()


@pytest.fixture
def entry():
    return MockConfigEntry(
        domain=DOMAIN,
        title="test-user",
        unique_id="test-user",
        data={
            "123_rac": True,
            CONF_DEVICES: {"123_rac": True},
            CONF_REFRESH: "mock_refresh",
            CONF_TOKEN: "mock_token",
            CONF_USERNAME: "test-user",
            CONF_CODE: "valid_code",
        },
    )


@pytest.fixture()
def devices():
    return [{"deviceId": "123", "deviceType": "rac"}]


@pytest.fixture()
def sensor_data():
    """Fixture to load test data from JSON file."""
    file_path = Path(__file__).parent / "fixtures" / "bosch_homecom.json"
    with file_path.open() as f:
        data = json.load(f)
    return data


@pytest.mark.asyncio
async def test_entry_setup_unload(hass, entry, devices, sensor_data):
    """Test config entry setup and unload."""
    entry.add_to_hass(hass)

    rac_data = BHCDeviceRac(
        device={"deviceId": "123", "deviceType": "rac"},
        firmware=sensor_data["firmwares"],
        notifications=sensor_data["notifications"],
        stardard_functions=sensor_data["stardard_functions"],
        advanced_functions=sensor_data["advanced_functions"],
        switch_programs=sensor_data["switch_programs"],
    )

    with (
        patch(
            "custom_components.bosch_homecom.HomeComRac.async_update",
            new_callable=AsyncMock,
            return_value=rac_data,
        ),
        patch(
            "custom_components.bosch_homecom.HomeComRac.get_token",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.bosch_homecom.HomeComAlt.create", new_callable=AsyncMock
        ) as mock_create,
    ):
        # Mock the BHC instance returned by HomeComAlt.create
        mock_bhc = AsyncMock()
        mock_bhc.refresh_token = "mock_refresh"
        mock_bhc.token = "mock_token"
        mock_bhc.async_get_devices.return_value = devices
        mock_bhc.async_get_firmware.return_value = {"value": "1.0.0"}
        mock_create.return_value = mock_bhc
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    dev_reg = dr.async_get(hass)
    dev_entries = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)

    assert dev_entries
    dev_entry = dev_entries[0]
    assert dev_entry.identifiers == {(DOMAIN, devices[0]["deviceId"])}
    assert dev_entry.manufacturer == MANUFACTURER
    assert dev_entry.name == "Boschcom_rac_123"
    assert dev_entry.model == "Residential Air Conditioning"
    # sw_version must be a plain string, not a dict/list (regression for #145)
    assert isinstance(dev_entry.sw_version, str)
    assert dev_entry.sw_version == "1.0.0"

    with patch.object(
        hass.config_entries, "async_forward_entry_unload", return_value=True
    ) as unload:
        await hass.config_entries.async_unload(entry.entry_id)

    await hass.async_block_till_done()
    assert unload.call_count == len(PLATFORMS)


def _two_rac_entry():
    return MockConfigEntry(
        domain=DOMAIN,
        title="test-user",
        unique_id="test-user",
        data={
            CONF_DEVICES: {"123_rac": True, "456_rac": True},
            CONF_REFRESH: "mock_refresh",
            CONF_TOKEN: "mock_token",
            CONF_USERNAME: "test-user",
            CONF_CODE: "valid_code",
        },
    )


def _rac_data(sensor_data, device_id):
    return BHCDeviceRac(
        device={"deviceId": device_id, "deviceType": "rac"},
        firmware=sensor_data["firmwares"],
        notifications=sensor_data["notifications"],
        stardard_functions=sensor_data["stardard_functions"],
        advanced_functions=sensor_data["advanced_functions"],
        switch_programs=sensor_data["switch_programs"],
    )


def _mock_bhc(mock_create):
    mock_bhc = AsyncMock()
    mock_bhc.refresh_token = "mock_refresh"
    mock_bhc.token = "mock_token"
    mock_bhc.async_get_devices.return_value = [
        {"deviceId": "123", "deviceType": "rac"},
        {"deviceId": "456", "deviceType": "rac"},
    ]
    mock_bhc.async_get_firmware.return_value = {"value": "1.0.0"}
    mock_create.return_value = mock_bhc


async def test_setup_survives_one_unreachable_device(hass, sensor_data):
    """An offline unit is skipped, then set up by a reload once it answers (#180)."""
    entry = _two_rac_entry()
    entry.add_to_hass(hass)
    offline = {"456"}

    async def update(device_id):
        if device_id in offline:
            raise NotRespondingError(f"RAC {device_id}: standardFunctions returned 406")
        return _rac_data(sensor_data, device_id)

    with (
        patch(
            "custom_components.bosch_homecom.HomeComRac.async_update",
            new=AsyncMock(side_effect=update),
        ),
        patch(
            "custom_components.bosch_homecom.HomeComRac.get_token",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.bosch_homecom.HomeComAlt.create", new_callable=AsyncMock
        ) as mock_create,
    ):
        _mock_bhc(mock_create)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        assert [c.unique_id for c in entry.runtime_data] == ["123"]
        assert hass.states.get("climate.boschcom_rac_123") is not None
        assert hass.states.get("climate.boschcom_rac_456") is None

        # The skipped device keeps polling; its first good answer reloads the
        # entry, which sets it up alongside the other one.
        offline.clear()
        with patch.object(hass.config_entries, "async_schedule_reload") as reload:
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
            await hass.async_block_till_done()
        reload.assert_called_once_with(entry.entry_id)

        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert sorted(c.unique_id for c in entry.runtime_data) == ["123", "456"]
        assert hass.states.get("climate.boschcom_rac_456") is not None

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_setup_retries_when_every_device_is_unreachable(hass):
    """With nothing reachable the entry retries as a whole."""
    entry = _two_rac_entry()
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.bosch_homecom.HomeComRac.async_update",
            new=AsyncMock(side_effect=NotRespondingError("offline")),
        ),
        patch(
            "custom_components.bosch_homecom.HomeComRac.get_token",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.bosch_homecom.HomeComAlt.create", new_callable=AsyncMock
        ) as mock_create,
    ):
        _mock_bhc(mock_create)
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_async_setup(hass):
    """Test the component gets setup."""
    assert await async_setup_component(hass, DOMAIN, {}) is True


@pytest.mark.asyncio
async def test_get_shadow_service_returns_bacon_shadow(hass):
    """get_shadow_service returns the cached reported/desired for a bacon device."""
    assert await async_setup_component(hass, DOMAIN, {}) is True

    entry = MockConfigEntry(domain=DOMAIN, title="t", data={CONF_USERNAME: "t"})
    entry.add_to_hass(hass)
    entry.runtime_data = [
        SimpleNamespace(
            device={"deviceId": "86DM-1", "deviceType": "bacon_rac"},
            data=SimpleNamespace(
                reported={"powerEnabled": True, "opMode": "cool"},
                desired={"opMode": "cool"},
            ),
        )
    ]

    result = await hass.services.async_call(
        DOMAIN,
        "get_shadow_service",
        {"device_id": "86DM-1"},
        blocking=True,
        return_response=True,
    )

    assert result == {
        "reported": {"powerEnabled": True, "opMode": "cool"},
        "desired": {"opMode": "cool"},
    }


@pytest.mark.asyncio
async def test_get_shadow_service_rejects_non_bacon(hass):
    """get_shadow_service returns {} for a non-bacon device."""
    assert await async_setup_component(hass, DOMAIN, {}) is True

    entry = MockConfigEntry(domain=DOMAIN, title="t", data={CONF_USERNAME: "t"})
    entry.add_to_hass(hass)
    entry.runtime_data = [
        SimpleNamespace(
            device={"deviceId": "123", "deviceType": "rac"},
            data=SimpleNamespace(reported=None, desired=None),
        )
    ]

    result = await hass.services.async_call(
        DOMAIN,
        "get_shadow_service",
        {"device_id": "123"},
        blocking=True,
        return_response=True,
    )

    assert result == {}


def _bacon_entry(hass, client=None, reported=None):
    """Add an entry with one bacon coordinator to hass."""
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={CONF_USERNAME: "t"})
    entry.add_to_hass(hass)
    entry.runtime_data = [
        SimpleNamespace(
            device={"deviceId": "86DM-1", "deviceType": "bacon_rac"},
            data=SimpleNamespace(reported=reported or {}, desired=None),
            client=client,
        )
    ]
    return entry


async def test_get_shadow_service_redacts_pairing_fields(hass):
    """get_shadow_service masks Matter pairing and network fields."""
    assert await async_setup_component(hass, DOMAIN, {}) is True
    _bacon_entry(
        hass,
        reported={
            "opMode": "cool",
            "matterOnboarding": {"manualPairingCode": "1234-567-8901"},
            "ssid": "home-wifi",
        },
    )

    result = await hass.services.async_call(
        DOMAIN,
        "get_shadow_service",
        {"device_id": "86DM-1"},
        blocking=True,
        return_response=True,
    )

    assert result["reported"] == {
        "opMode": "cool",
        "matterOnboarding": "**REDACTED**",
        "ssid": "**REDACTED**",
    }
    assert result["desired"] is None


async def test_capture_raw_service_redacts_payloads(hass):
    """capture_raw_service redacts pairing secrets and masks serials."""
    assert await async_setup_component(hass, DOMAIN, {}) is True
    client = Mock(spec=BaconMqttClient)

    def _publish(listener):
        listener(
            "86DM-1",
            "topics/info",
            {
                "manualPairingCode": "1234-567-8901",
                "qrCodeData": "MT:XYZ",
                "mac": "aa:bb:cc:dd:ee:ff",
                "roomTemperature": 21.5,
            },
        )
        listener("OTHER-9", "topics/info", {"roomTemperature": 19.0})

    client.register_raw_listener.side_effect = _publish
    _bacon_entry(hass, client=client)

    result = await hass.services.async_call(
        DOMAIN,
        "capture_raw_service",
        {"device_id": "86DM-1", "seconds": 0},
        blocking=True,
        return_response=True,
    )

    assert result["device_id"] == "86DM***"
    assert result["topics_seen"] == ["86DM***/topics/info"]
    assert result["captured"]["86DM***/topics/info"]["payload"] == {
        "manualPairingCode": "**REDACTED**",
        "qrCodeData": "**REDACTED**",
        "mac": "**REDACTED**",
        "roomTemperature": 21.5,
    }
    assert "86DM-1" not in json.dumps(result)
    client.remove_raw_listener.assert_called_once()


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("get_custom_path_service", {"device_id": "86DM-1", "path": "/x"}),
        ("get_recordings_service", {"device_id": "86DM-1", "paths": ["/x"]}),
        ("get_shadow_service", {"device_id": "86DM-1"}),
        ("capture_raw_service", {"seconds": 0}),
    ],
)
async def test_debug_services_refuse_non_admin(
    hass, hass_read_only_user, service, data
):
    """A non-admin user cannot call the debug services."""
    assert await async_setup_component(hass, DOMAIN, {}) is True
    _bacon_entry(hass)

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            service,
            data,
            blocking=True,
            return_response=True,
            context=Context(user_id=hass_read_only_user.id),
        )


async def test_debug_services_refuse_unknown_user(hass):
    """A call from a user id that does not exist is refused."""
    assert await async_setup_component(hass, DOMAIN, {}) is True

    with pytest.raises(UnknownUser):
        await hass.services.async_call(
            DOMAIN,
            "get_shadow_service",
            {"device_id": "86DM-1"},
            blocking=True,
            return_response=True,
            context=Context(user_id="no-such-user"),
        )


async def test_debug_services_allow_admin(hass, hass_admin_user):
    """An admin user can call the debug services."""
    assert await async_setup_component(hass, DOMAIN, {}) is True
    _bacon_entry(hass, reported={"opMode": "cool"})

    result = await hass.services.async_call(
        DOMAIN,
        "get_shadow_service",
        {"device_id": "86DM-1"},
        blocking=True,
        return_response=True,
        context=Context(user_id=hass_admin_user.id),
    )

    assert result == {"reported": {"opMode": "cool"}, "desired": None}


async def test_mixed_account_bacon_token_readers_follow_the_rotation(hass, sensor_data):
    """The bacon heartbeat and coordinators read the token the provider rotates.

    On an account with pointt devices the first pointt coordinator owns the
    refresh, through the options its clients share. The bacon heartbeat and the
    bacon coordinators (AC history) read the token of the setup client instead;
    that client had its own copy of the options and kept the setup-time access
    token until it expired.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="test-user",
        unique_id="test-user",
        data={
            CONF_DEVICES: {"123_rac": True, "86DM-1_bacon_rac": True},
            CONF_REFRESH: "mock_refresh",
            CONF_TOKEN: "mock_token",
            CONF_USERNAME: "test-user",
        },
    )
    entry.add_to_hass(hass)
    bacon_client = Mock()
    bacon_client.async_connect = AsyncMock()
    bacon_client.async_disconnect = AsyncMock()

    with (
        patch(
            "custom_components.bosch_homecom.HomeComAlt.async_get_devices",
            new=AsyncMock(return_value=[{"deviceId": "123", "deviceType": "rac"}]),
        ),
        patch(
            "custom_components.bosch_homecom.HomeComAlt.async_get_firmware",
            new=AsyncMock(return_value={"value": "1.0.0"}),
        ),
        patch(
            "custom_components.bosch_homecom.HomeComRac.get_token",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.bosch_homecom.HomeComRac.async_update",
            new=AsyncMock(return_value=_rac_data(sensor_data, "123")),
        ),
        patch(
            "custom_components.bosch_homecom.async_get_bacon_devices",
            new=AsyncMock(
                return_value=[{"deviceId": "86DM-1", "deviceType": "bacon_rac"}]
            ),
        ),
        patch(
            "custom_components.bosch_homecom.BaconMqttClient",
            return_value=bacon_client,
        ),
        patch("custom_components.bosch_homecom.decode_jwt_sub", return_value="sub"),
        patch(
            "custom_components.bosch_homecom._async_bacon_device_type",
            new=AsyncMock(return_value="bacon_rac"),
        ),
        patch(
            "custom_components.bosch_homecom.async_start_bacon_heartbeat"
        ) as heartbeat,
        patch(
            "custom_components.bosch_homecom.BoschComModuleCoordinatorBaconRac"
        ) as bacon_coordinator,
    ):
        # Keep the bacon device out of the platforms: it is skipped as
        # not ready and only its constructor arguments matter here.
        bacon_coordinator.return_value.async_config_entry_first_refresh = AsyncMock(
            side_effect=ConfigEntryNotReady("not under test")
        )
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        provider = entry.runtime_data[0]
        assert provider.auth_provider
        heartbeat_tokens = heartbeat.call_args.args[3]
        bacon_tokens = bacon_coordinator.call_args.args[6]
        assert isinstance(heartbeat_tokens, HomeComAlt)

        # The pointt auth provider rotates the pair, as a refresh does.
        provider.bhc.token = "rotated_token"
        provider.bhc.refresh_token = "rotated_refresh"

        assert heartbeat_tokens.token == "rotated_token"
        assert bacon_tokens.token == "rotated_token"

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
