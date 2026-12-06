# CLAUDE.md - Bosch HomeCom Home Assistant Integration

## Project Overview

Home Assistant custom component for Bosch HomeCom Easy-connected appliances. Cloud-polling integration (`iot_class: cloud_polling`) using the `homecom_alt` library for API communication via Bosch SingleKey ID OAuth2 authentication.

**Domain:** `bosch_homecom`
**Source:** `custom_components/bosch_homecom/`

## Supported Device Types

| Type | Model | Coordinator | API Client |
|------|-------|-------------|------------|
| `rac` | Residential Air Conditioning | `BoschComModuleCoordinatorRac` | `HomeComRac` |
| `k30`, `k40` | Bosch boiler | `BoschComModuleCoordinatorK40` | `HomeComK40` |
| `icom` | Bosch Heat Pump | `BoschComModuleCoordinatorIcom` | `HomeComIcom` |
| `rrc2` | Bosch Thermostat | `BoschComModuleCoordinatorRrc2` | `HomeComRrc2` |
| `wddw2` | Bosch Water Heater | `BoschComModuleCoordinatorWddw2` | `HomeComWddw2` |
| `bacon_rac` | Matter-commissioned AC (MQTT shadow) | `BoschComModuleCoordinatorBaconRac` | `HomeComBaconRac` |
| `bacon_ap` | Matter-commissioned air purifier (Air 4000i) | `BoschComModuleCoordinatorBaconRac` | `HomeComBaconAp` |
| `bacon_dh` | Matter-commissioned dehumidifier (Dry 4000i/6000i/8000i) | `BoschComModuleCoordinatorBaconRac` | `HomeComBaconDh` |

## Architecture

### Data Flow

1. `config_flow.py` — Multi-step auth: username -> browser OAuth code -> device selection
2. `__init__.py` — Creates one coordinator per selected device, registers custom services
3. `coordinator.py` — `DataUpdateCoordinator` subclasses poll the API (default 60s, configurable 15-3600s via options flow)
4. Entity files — `CoordinatorEntity` subclasses read from `coordinator.data` and write via `coordinator.bhc`

### Platforms

Entity platforms in `PLATFORMS`: `binary_sensor`, `button`, `climate`, `fan`, `humidifier`, `number`, `select`, `sensor`, `switch`, `water_heater`.

Each platform's `async_setup_entry` iterates coordinators, checks `deviceType`, and creates entities accordingly.

### Coordinator Pattern

The REST coordinator classes (`Generic`, `Rac`, `K40`, `Wddw2`, `Icom`, `Rrc2`, `Commodule`) in `coordinator.py` follow identical structure:
- Inherit `DataUpdateCoordinator[BHCDevice*]`
- Store `self.bhc` (API client), `self.unique_id`, `self.device`, `self.entry`, `self.auth_provider`
- `_async_update_data()` refreshes tokens (if `auth_provider`), calls `self.bhc.async_update()`, returns typed data object
- Token refresh persists to config entry via `hass.config_entries.async_update_entry()`
- The config entry is the source of truth for the OAuth pair (`_EntryTokenSync`, #247): the auth provider (pointt `bhc` or bacon `token_manager`) adopts a pair another writer stored before refreshing, saves only its own rotation, and parks a rejected refresh token until the entry changes (no resend; the reauth is re-offered each poll). All pointt clients share the setup client's `ConnectionOptions`, so the bacon heartbeat and AC history see every rotation. Scenario tests against a fake SingleKey: `tests/test_auth_tokens.py`
- Catches `ApiError`, `InvalidSensorDataError`, `RetryError`, `NotRespondingError` -> `UpdateFailed`; `AuthFailedError` triggers reauth
- Up to `MAX_CLOUD_FAILURES_HELD` consecutive failed refreshes are served from the last good data (`_hold_last_data`) before entities go unavailable; never on the first refresh
- K40 with local access: a failed token refresh starts the reauth but still reads the gateway (`_overlay_local` merges its payloads over the cloud data); cloud-only values are held for `MAX_CLOUD_FAILURES_WITH_LOCAL` polls. Without the cloud at startup, `_local_only_devices` builds the gateways from the entry
- K40 with local access also reads the gateway's module inventory (`_fetch_local_modules`, `/system/basicInfo`) at setup and then daily; the first named non-gateway module becomes the device registry model, and the inventory goes into diagnostics with serials redacted. Local payload shapes are documented in the official K 40 RF OpenAPI spec (github.com/bosch-home-comfort/api-docs)
- K40/ICOM `extra_data` is a read-only view of `data`, not a cache: additional heater, silent mode, DHW charge duration and the `HC_TUNE_FIELDS` of every heating circuit (keys `{hcN}_{setting}`, settings per coordinator in `HC_TUNE_SETTINGS`). homecom_alt reads them all in its bulk update, so add a missing resource to the library's bulk rather than a separate GET here

### Entity Pattern

All entities:
- Inherit `CoordinatorEntity` + platform entity (e.g., `ClimateEntity`)
- Set `_attr_has_entity_name = True`, `_attr_should_poll = False`
- Use `_attr_unique_id = f"{coordinator.unique_id}-{field}-{suffix}"`
- Use `_attr_translation_key` for names
- Implement `_handle_coordinator_update()` -> `self.set_attr()` + `self.async_write_ha_state()`
- Control methods call `self.coordinator.bhc.async_*()` then `self.coordinator.async_request_refresh()`
- Bacon devices are discovered as bare serials typed `bacon_rac` (entry keys stay `{serial}_bacon_rac`); `__init__.py` resolves the real type after the MQTT connect via `async_classify_bacon_device` (topics/info appliance type → `$package` → state fields) and picks the facade from `_BACON_FACADES`; `_async_remove_misfiled_bacon_entities` drops the AC entities (climate, and on a purifier room-temperature) a purifier or dehumidifier got before it was recognised. Shared helpers for bacon entities live in `bacon.py`
- Bacon ACs also read energy totals and the newest extended record from the history service (GraphQL, `homecom_alt.async_get_rac_history`) in a background task every `BACON_HISTORY_INTERVAL`, with the token the MQTT session uses. That read is best effort and must never trigger a token refresh or reauth (#202)
- Sensors whose data may be absent at setup use the pending pattern in `sensor.py` (`_add_or_defer`, `_add_pending_sensors_later`): built when their data is present, otherwise added by a coordinator listener on the first update that carries it

### Services (registered in `async_setup`)

- `set_dhw_tempreture` — Set DHW temperature for a level
- `set_dhw_extrahot_water` — Control extra hot water charge mode/duration
- `set_date_time` — Write the gateway clock (`/gateway/DateTime`), HA local time by default
- `get_custom_path_service` — Query arbitrary API paths (returns response)

## Key Files

| File | Purpose |
|------|---------|
| `__init__.py` | Entry point: coordinator creation, service registration, options listener |
| `coordinator.py` | Coordinator classes (Generic, Rac, K40, Wddw2, Icom, Rrc2, Commodule, BaconRac) |
| `config_flow.py` | ConfigFlow (user/browser/devices steps), OptionsFlow, reauth/reconfigure |
| `const.py` | Constants, device model map, attribute names, sensor descriptors, login URL |
| `climate.py` | `BoschComRacClimate` (AC), `BoschComK40Climate` (heating circuits) |
| `sensor.py` | Notification, DHW, HC, heat source, ventilation, outdoor temp sensors |
| `select.py` | Airflow, program, DHW mode, HC mode, away/holiday selects |
| `switch.py` | Plasmacluster air purification (RAC only) |
| `fan.py` | Ventilation fan (K30/K40/ICOM), bacon air purifier fan |
| `humidifier.py` | Bacon dehumidifier (`bacon_dh`, #248) |
| `water_heater.py` | K40 and WDDW2 water heater entities |
| `diagnostics.py` | Config entry diagnostics |
| `statistics.py` | K30/K40 `emon/*` energy counters as external long-term statistics (`bosch_homecom:<device id>_<counter>`): backfill from the cloud's hourly/daily/monthly recordings, then hourly appends from the recordings poll, in a background task; zero-only counters are remembered per device in `helpers.storage` (#236) |
| `strings.json` | UI strings (config flow, options, errors, entity translations) |

## Code Conventions

- `from __future__ import annotations` in all files
- Type hints use Python 3.10+ union syntax (`str | None`)
- Async throughout; all HA-facing methods are `async def`
- `@callback` decorator on synchronous coordinator update handlers
- `_LOGGER = logging.getLogger(__name__)` per module
- `PARALLEL_UPDATES = 1` in entity platform files
- Private attributes prefixed with `_` (e.g., `self._operationMode`)
- Data extraction uses `entry.get("key", {}).get("value")` pattern with nested dicts from API
- Import order: `__future__` -> stdlib -> third-party (`homecom_alt`, `homeassistant`) -> local (`.const`, `.coordinator`)

## Build and Test

### Virtual Environment (REQUIRED)

**Always use the project venv for all commands.** Create it once, then activate before running anything:

```bash
# Create venv (first time only)
python3 -m venv venv

# Activate venv (every session)
source venv/bin/activate

# Install dependencies
pip install -r requirements_test.txt
# or if no requirements file:
pip install pytest pytest-cov pytest-homeassistant-custom-component coverage ruff black isort homecom_alt tenacity
```

### Dependencies

- Runtime: `homecom_alt>=1.11.0`
- Test: `pytest`, `pytest-cov`, `pytest-homeassistant-custom-component`, `coverage`, `ruff`, `black`, `isort`

### Running Tests

**All tox environments must pass before any change is considered complete.** Always run `tox` after making changes and fix any failures before finishing.

```bash
# Activate venv first
source venv/bin/activate

# Run ALL checks (REQUIRED after every change)
tox

# Individual environments (for targeted debugging only)
tox -e py312    # tests
tox -e lint     # flake8 + isort + black
tox -e type     # mypy
```

### Test Workflow

1. Activate the venv (`source venv/bin/activate`)
2. Make code changes
3. Run `tox` — all environments (py312, lint, type) must pass
4. If any environment fails, fix the issues and re-run until green
5. Never consider a task done with failing tox

### Test Structure

- `tests/conftest.py` — Fixtures: `auto_enable_custom_integrations`, `mock_config_flow`, `whitelist_pycares_shutdown_thread`
- `tests/test_config_flow.py` — Config flow step tests
- `tests/test_coordinator.py` — Coordinator update and error handling tests
- `tests/test_init.py` — Integration setup tests
- Tests use `pytest-homeassistant-custom-component` for HA test infrastructure
- `asyncio_mode = auto` in setup.cfg (no need for `@pytest.mark.asyncio`)

### Linting Config (setup.cfg)

- **flake8:** max line length 88, ignores E501/W503/E203/D202/W504
- **isort:** 88 char lines, `force_sort_within_sections`, skips `__init__.py`
- **mypy:** Python 3.13, `ignore_errors = true`, `ignore_missing_imports = true`
- **black:** 88 char line length (implicit from isort config)

## Config Entry Data Shape

```python
{
    "username": str,          # SingleKey ID username
    "code": str,              # OAuth authorization code
    "token": str,             # Access token (refreshed automatically)
    "refresh": str,           # Refresh token (persisted on change)
    "devices": {              # Selected devices
        "{deviceId}_{deviceType}": bool,
    }
}
```

Options: `{"update_seconds": int}` (default 60)

## Common Pitfalls

- API responses may contain `None` for nested fields (e.g., `entry["operationMode"]` can be `None`). Always guard with null checks before calling `.get()`.
- The first coordinator in the list is the `auth_provider` responsible for token refresh. Others reuse the shared session.
- `k30` and `k40` share the `K40` coordinator and client; `icom` and `rrc2` have their own (`HomeComIcom` subclasses `HomeComK40` with a smaller endpoint set, `HomeComRrc2` is separate), so the data they carry differs.
- Entity unique IDs embed the device ID and zone/circuit field — changing these breaks existing entities.
- `CONF_DEVICES` key format is `{deviceId}_{deviceType}` (underscore-separated).
