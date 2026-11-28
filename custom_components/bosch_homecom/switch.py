"""Bosch HomeCom Custom Component."""

from typing import Any

from homeassistant import config_entries, core
from homeassistant.components.switch import SwitchEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .bacon import (
    BACON_CONFIG_FIELDS,
    BACON_FEATURE_KEYS,
    bacon_feature_fields,
    bacon_meta_state,
    humanize_feature,
)
from .const import BACON_DEVICE_TYPES, BACON_DH_TYPE, DOMAIN
from .coordinator import (
    BoschComModuleCoordinatorBaconRac,
    BoschComModuleCoordinatorCommodule,
    BoschComModuleCoordinatorK40,
    BoschComModuleCoordinatorRac,
    BoschComModuleCoordinatorRrc2,
    BoschComModuleCoordinatorWddw2,
)

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: core.HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the BoschCom switches."""
    coordinators = config_entry.runtime_data
    entities: list[SwitchEntity] = []
    for coordinator in coordinators:
        if coordinator.data.device["deviceType"] != "rac":
            continue
        # Each RAC advanced function becomes a switch only when the unit
        # lists it; models differ in what they offer.
        if _rac_advanced_function(coordinator, "airPurificationMode"):
            entities.append(
                BoschComSwitchAirPurification(
                    coordinator=coordinator, field="plasmacluster"
                )
            )
        if _rac_advanced_function(coordinator, "setbackMode"):
            entities.append(BoschComSwitchSetbackMode(coordinator=coordinator))
    for coordinator in coordinators:
        if coordinator.data.device["deviceType"] in ("k30", "k40"):
            for dev in coordinator.data.devices or []:
                if dev.get("childLock") and dev["childLock"].get("value") is not None:
                    dev_id = dev["id"].split("/")[-1]
                    entities.append(
                        BoschComChildLockSwitch(coordinator=coordinator, field=dev_id)
                    )
            pool = coordinator.data.pool
            if pool and (pool.get("enabled") or {}).get("writeable"):
                entities.append(BoschComK40PoolEnabledSwitch(coordinator=coordinator))
    for coordinator in coordinators:
        if coordinator.data.device["deviceType"] == "commodule":
            for cp in coordinator.data.charge_points or []:
                cp_id = cp["id"].split("/")[-1]
                entities.append(
                    BoschComCommoduleLockSwitch(coordinator=coordinator, cp_id=cp_id)
                )
                entities.append(
                    BoschComCommoduleAuthSwitch(coordinator=coordinator, cp_id=cp_id)
                )
                entities.append(
                    BoschComCommoduleRfidSecureSwitch(
                        coordinator=coordinator, cp_id=cp_id
                    )
                )
    for coordinator in coordinators:
        if coordinator.data.device["deviceType"] == "rrc2":
            entities.extend(_build_rrc2_switches(coordinator))
    for coordinator in coordinators:
        if coordinator.data.device["deviceType"] == "wddw2":
            for ref in coordinator.data.dhw_circuits or []:
                dhw_id = ref["id"].split("/")[-1]
                if _value(ref.get("safetyTemperature")) is not None:
                    entities.append(
                        BoschComWddw2SafetyTempSwitch(
                            coordinator=coordinator, field=dhw_id
                        )
                    )
            if _value(coordinator.data.holiday_mode) is not None:
                entities.append(BoschComWddw2HolidayModeSwitch(coordinator=coordinator))
    entity_registry = er.async_get(hass)
    for coordinator in coordinators:
        if coordinator.data.device["deviceType"] in BACON_DEVICE_TYPES:
            # Comfort-feature fields vary per device/firmware (see #162), so
            # enumerate whatever *Enabled flags the shadow actually reports.
            # On an air purifier these are its settings: child lock, light
            # ring and display (#203).
            reported = getattr(coordinator.data, "reported", None) or {}
            fields = set(bacon_feature_fields(reported))
            _migrate_bacon_switch_unique_ids(entity_registry, coordinator.unique_id)
            # A v1-firmware unit deletes the mode-locked *Enabled fields from
            # its shadow while off, so a load-while-off would create no
            # switches and leave the previous session's entities permanently
            # unavailable (#164). Re-create any feature switch this device has
            # ever registered; is_on stays unknown until the field reappears
            # in reported.
            for field, key in BACON_FEATURE_KEYS.items():
                if entity_registry.async_get_entity_id(
                    "switch", DOMAIN, f"{coordinator.unique_id}-{key}"
                ):
                    fields.add(field)
            entities.extend(
                BoschComBaconFeatureSwitch(coordinator=coordinator, field=field)
                for field in sorted(fields)
            )
            _add_bacon_feature_switches_later(
                coordinator, config_entry, fields, async_add_entities
            )
    async_add_entities(entities)


@callback
def _migrate_bacon_switch_unique_ids(
    entity_registry: er.EntityRegistry, device_unique_id: str
) -> None:
    """Rename switches registered under a raw field name to their known key.

    A field this integration did not know yet got ``{serial}-{field}`` as its
    unique id and a humanized name. Once the field is named after the app (as
    the purifier's childLockEnabled/lightEnabled/displayEnabled were in #203)
    the suffix becomes the translation key; rename the registry entry so the
    entity, its history and the user's customisations are kept.
    """
    for field, key in BACON_FEATURE_KEYS.items():
        old_id = entity_registry.async_get_entity_id(
            "switch", DOMAIN, f"{device_unique_id}-{field}"
        )
        if old_id is None or entity_registry.async_get_entity_id(
            "switch", DOMAIN, f"{device_unique_id}-{key}"
        ):
            continue
        entity_registry.async_update_entity(
            old_id, new_unique_id=f"{device_unique_id}-{key}"
        )


def _add_bacon_feature_switches_later(
    coordinator: BoschComModuleCoordinatorBaconRac,
    config_entry: config_entries.ConfigEntry,
    known: set[str],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create a switch for each feature field that first appears in a later shadow.

    A unit loaded while off that was never seen on reports no feature fields and
    has nothing in the registry, so setup creates no switches at all and the
    user had to reload once the unit was running (#164). Watch the shadow instead
    and add the switch the first time a new ``*Enabled`` field shows up.
    """

    @callback
    def _async_add_new() -> None:
        reported = getattr(coordinator.data, "reported", None) or {}
        new = [field for field in bacon_feature_fields(reported) if field not in known]
        if not new:
            return
        known.update(new)
        async_add_entities(
            [
                BoschComBaconFeatureSwitch(coordinator=coordinator, field=field)
                for field in sorted(new)
            ]
        )

    config_entry.async_on_unload(coordinator.async_add_listener(_async_add_new))


def _value(node: Any) -> Any:
    """Return the ``value`` of a Bosch resource node, or None."""
    if isinstance(node, dict):
        return node.get("value")
    return None


def _rac_advanced_function(
    coordinator: BoschComModuleCoordinatorRac, function_id: str
) -> dict | None:
    """Return the RAC advanced-function node whose id ends in ``function_id``."""
    return next(
        (
            ref
            for ref in (coordinator.data.advanced_functions or [])
            if function_id in ref["id"]
        ),
        None,
    )


class _BoschComRacFunctionSwitch(CoordinatorEntity, SwitchEntity):
    """An on/off RAC advanced function (/airConditioning/<function>).

    Subclasses name the function, the homecom_alt setter that writes it and
    the translation key. ``is_on`` follows the function's reported value.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _function_id: str
    _setter: str

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorRac,
        field: str,
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}"
        self._attr_suggested_object_id = field
        self._coordinator = coordinator

    async def _async_write(self, on: bool) -> None:
        await getattr(self._coordinator.bhc, self._setter)(
            self._coordinator.data.device["deviceId"], on
        )
        await self._coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the function off."""
        await self._async_write(False)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the function on."""
        await self._async_write(True)

    @property
    def is_on(self) -> bool | None:
        """Return the function's reported state."""
        node = _rac_advanced_function(self._coordinator, self._function_id)
        if node is None:
            return None
        return node.get("value") == "on"

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()


class BoschComSwitchAirPurification(_BoschComRacFunctionSwitch):
    """Representation of a BoschCom plasmacluster switch."""

    _attr_translation_key = "plasmacluster"
    _function_id = "airPurificationMode"
    _setter = "async_set_plasmacluster"


class BoschComSwitchSetbackMode(_BoschComRacFunctionSwitch):
    """Frost-protection heating: the unit holds 10 °C (8 °C on Midea-built units).

    The HomeCom app shows it among the advanced functions. The cloud reports
    the setpoint as 10 while it is on and drops it again when the operation
    mode is written, so it is a switch of its own rather than a preset (#196).
    Requires homecom_alt>=1.8.3.
    """

    _attr_translation_key = "setback_mode"
    _function_id = "setbackMode"
    _setter = "async_set_setback_mode"

    def __init__(self, coordinator: BoschComModuleCoordinatorRac) -> None:
        """Initialize the setback switch."""
        super().__init__(coordinator, field="setback_mode")


class BoschComChildLockSwitch(CoordinatorEntity, SwitchEntity):
    """Representation of a BoschCom child lock switch."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorK40,
        field: str,
    ) -> None:
        """Initialize child lock switch entity."""
        super().__init__(coordinator)
        self._attr_translation_key = "child_lock"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{field}-childlock"
        self._attr_suggested_object_id = field + "_childlock"
        self._coordinator = coordinator
        self._attr_should_poll = False
        self.field = field

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off child lock."""
        await self._coordinator.bhc.async_set_child_lock(
            self._coordinator.data.device["deviceId"], self.field, "false"
        )

        await self._coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on child lock."""
        await self._coordinator.bhc.async_set_child_lock(
            self._coordinator.data.device["deviceId"], self.field, "true"
        )

        await self._coordinator.async_request_refresh()

    @property
    def is_on(self) -> bool | None:
        """Get child lock status."""
        for dev in self._coordinator.data.devices or []:
            if dev.get("id", "").endswith(f"/{self.field}"):
                child_lock = dev.get("childLock") or {}
                value = child_lock.get("value")
                if value is not None:
                    return (
                        bool(value)
                        if isinstance(value, bool)
                        else value in ("on", "true")
                    )
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        for dev in self._coordinator.data.devices or []:
            if dev.get("id", "").endswith(f"/{self.field}"):
                child_lock = dev.get("childLock") or {}
                value = child_lock.get("value")
                if value is not None:
                    self._attr_is_on = (
                        bool(value)
                        if isinstance(value, bool)
                        else value in ("on", "true")
                    )
        self.async_write_ha_state()


class _BoschComCommoduleSwitchBase(CoordinatorEntity, SwitchEntity):
    """Base class for commodule charge point switches."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    # Subclasses must set these
    _data_key: str = ""
    _setter_method: str = ""

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorCommodule,
        cp_id: str,
        translation_key: str,
        unique_suffix: str,
    ) -> None:
        """Initialize switch entity."""
        super().__init__(coordinator)
        self._attr_translation_key = translation_key
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{cp_id}-{unique_suffix}"
        self._coordinator = coordinator
        self._cp_id = cp_id

    def _get_cp_data(self) -> dict | None:
        """Get charge point data."""
        for cp in self._coordinator.data.charge_points or []:
            if cp["id"].split("/")[-1] == self._cp_id:
                return cp
        return None

    @property
    def is_on(self) -> bool | None:
        """Get switch status."""
        cp = self._get_cp_data()
        if cp is None:
            return None
        data = cp.get(self._data_key)
        if data is None:
            return None
        return data.get("value") == "on"

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on switch."""
        device_id = self._coordinator.data.device["deviceId"]
        setter = getattr(self._coordinator.bhc, self._setter_method)
        await setter(device_id, self._cp_id, "on")
        await self._coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off switch."""
        device_id = self._coordinator.data.device["deviceId"]
        setter = getattr(self._coordinator.bhc, self._setter_method)
        await setter(device_id, self._cp_id, "off")
        await self._coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        cp = self._get_cp_data()
        if cp is not None:
            data = cp.get(self._data_key)
            if data is not None:
                self._attr_is_on = data.get("value") == "on"
            else:
                self._attr_is_on = None
        else:
            self._attr_is_on = None
        self.async_write_ha_state()


class BoschComCommoduleLockSwitch(_BoschComCommoduleSwitchBase):
    """Representation of a commodule lock switch."""

    _data_key = "locked"
    _setter_method = "async_put_cp_conf_locked"

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorCommodule,
        cp_id: str,
    ) -> None:
        """Initialize lock switch."""
        super().__init__(coordinator, cp_id, "wb_locked", "locked")


class BoschComCommoduleAuthSwitch(_BoschComCommoduleSwitchBase):
    """Representation of a commodule auth switch."""

    _data_key = "auth"
    _setter_method = "async_put_cp_conf_auth"

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorCommodule,
        cp_id: str,
    ) -> None:
        """Initialize auth switch."""
        super().__init__(coordinator, cp_id, "wb_auth", "auth")


class BoschComCommoduleRfidSecureSwitch(_BoschComCommoduleSwitchBase):
    """Representation of a commodule RFID secure switch."""

    _data_key = "rfidSecure"
    _setter_method = "async_put_cp_conf_rfid_secure"

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorCommodule,
        cp_id: str,
    ) -> None:
        """Initialize RFID secure switch."""
        super().__init__(coordinator, cp_id, "wb_rfid_secure", "rfid_secure")


# ---- RRC2 switches ----------------------------------------------------------


def _coerce_bool(value: Any) -> bool | None:
    """Coerce stringy boolean values to a bool."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    return str(value).lower() in ("true", "on", "1")


class BoschComRrc2AwayModeSwitch(CoordinatorEntity, SwitchEntity):
    """System-level away/holiday mode (writes /system/awayMode/enabled)."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:home-export-outline"

    def __init__(self, coordinator: BoschComModuleCoordinatorRrc2) -> None:
        """Initialize away mode switch."""
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-away-mode"
        self._attr_name = "away_mode"
        self._attr_should_poll = False

    @property
    def is_on(self) -> bool | None:
        """Return away-mode state."""
        return _coerce_bool((self.coordinator.data.away_mode or {}).get("value"))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable away mode."""
        await self.coordinator.bhc.async_put_away_mode(
            self.coordinator.data.device["deviceId"], "true"
        )
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable away mode."""
        await self.coordinator.bhc.async_put_away_mode(
            self.coordinator.data.device["deviceId"], "false"
        )
        await self.coordinator.async_request_refresh()


class BoschComRrc2CircuitFieldSwitch(CoordinatorEntity, SwitchEntity):
    """Boolean field on an RRC2 HC or DHW circuit."""

    _attr_has_entity_name = True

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
        icon: str | None = None,
    ) -> None:
        """Initialize one circuit-scoped switch."""
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"
        self._attr_name = name_suffix
        self._attr_should_poll = False
        if icon:
            self._attr_icon = icon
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
    def is_on(self) -> bool | None:
        """Return current state of the field."""
        ref = self._find_circuit()
        if not ref:
            return None
        node = ref.get(self._field)
        if not isinstance(node, dict):
            return None
        return _coerce_bool(node.get("value"))

    async def _put(self, value: str) -> None:
        setter = getattr(self.coordinator.bhc, self._setter)
        await setter(self.coordinator.data.device["deviceId"], self._circuit_id, value)
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the field on."""
        await self._put("true")

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the field off."""
        await self._put("false")


def _build_rrc2_switches(
    coordinator: BoschComModuleCoordinatorRrc2,
) -> list[SwitchEntity]:
    """Build the standard RRC2 switch set for one device."""
    entities: list[SwitchEntity] = [BoschComRrc2AwayModeSwitch(coordinator)]

    for dev in coordinator.data.devices or []:
        child_lock = dev.get("childLockEnabled") or {}
        if child_lock.get("value") is None:
            continue
        dev_id = dev["id"].split("/")[-1]
        entities.append(BoschComChildLockSwitch(coordinator=coordinator, field=dev_id))

    for ref in coordinator.data.heating_circuits or []:
        hc_id = ref["id"].split("/")[-1]
        if isinstance(ref.get("nightSwitchMode"), dict):
            entities.append(
                BoschComRrc2CircuitFieldSwitch(
                    coordinator,
                    scope="hc",
                    circuit_id=hc_id,
                    field="nightSwitchMode",
                    setter="async_set_hc_night_switch_mode",
                    name_suffix=f"{hc_id}_night_switch_mode",
                    unique_suffix=f"{hc_id}-night-switch-mode",
                )
            )

    for ref in coordinator.data.dhw_circuits or []:
        dhw_id = ref["id"].split("/")[-1]
        if isinstance(ref.get("extraDhw"), dict):
            entities.append(
                BoschComRrc2CircuitFieldSwitch(
                    coordinator,
                    scope="dhw",
                    circuit_id=dhw_id,
                    field="extraDhw",
                    setter="async_set_dhw_extra_dhw",
                    name_suffix=f"{dhw_id}_extra_dhw",
                    unique_suffix=f"{dhw_id}-extra-dhw",
                    icon="mdi:water-boiler",
                )
            )
        if isinstance(ref.get("thermalDisinfectState"), dict):
            entities.append(
                BoschComRrc2CircuitFieldSwitch(
                    coordinator,
                    scope="dhw",
                    circuit_id=dhw_id,
                    field="thermalDisinfectState",
                    setter="async_set_dhw_thermal_disinfect_state",
                    name_suffix=f"{dhw_id}_thermal_disinfect",
                    unique_suffix=f"{dhw_id}-thermal-disinfect",
                )
            )

    return entities


class _BoschComWddw2SwitchBase(CoordinatorEntity, SwitchEntity):
    """Base for wddw2 on/off switches backed by a Bosch resource value."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorWddw2,
        unique_suffix: str,
        translation_key: str,
    ) -> None:
        """Initialize wddw2 switch."""
        super().__init__(coordinator)
        self._coordinator = coordinator
        self._attr_translation_key = translation_key
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{unique_suffix}"

    def _current_value(self) -> str | None:
        """Return the cached resource value; subclasses override."""
        raise NotImplementedError

    async def _async_put(self, value: str) -> None:
        """Send the new value to the device; subclasses override."""
        raise NotImplementedError

    @property
    def is_on(self) -> bool | None:
        """Return True when the resource value is 'on'."""
        value = self._current_value()
        if value is None:
            return None
        return value == "on"

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on."""
        await self._async_put("on")
        await self._coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off."""
        await self._async_put("off")
        await self._coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()


class BoschComWddw2SafetyTempSwitch(_BoschComWddw2SwitchBase):
    """Switch for the wddw2 dhw safety temperature (bath) mode."""

    def __init__(self, coordinator: BoschComModuleCoordinatorWddw2, field: str) -> None:
        """Initialize safety temperature switch."""
        super().__init__(
            coordinator, f"{field}-safety-temperature", "dhw_safety_temperature"
        )
        self.field = field

    def _current_value(self) -> str | None:
        for ref in self._coordinator.data.dhw_circuits or []:
            if ref["id"].split("/")[-1] == self.field:
                return _value(ref.get("safetyTemperature"))
        return None

    async def _async_put(self, value: str) -> None:
        await self._coordinator.bhc.async_put_dhw_safety_temperature(
            self._coordinator.unique_id, self.field, value
        )


class BoschComWddw2HolidayModeSwitch(_BoschComWddw2SwitchBase):
    """Switch for the wddw2 system holiday mode."""

    def __init__(self, coordinator: BoschComModuleCoordinatorWddw2) -> None:
        """Initialize holiday mode switch."""
        super().__init__(coordinator, "holiday-mode", "dhw_holiday_mode")

    def _current_value(self) -> str | None:
        return _value(self._coordinator.data.holiday_mode)

    async def _async_put(self, value: str) -> None:
        await self._coordinator.bhc.async_put_holiday_mode(
            self._coordinator.unique_id, value
        )


class BoschComK40PoolEnabledSwitch(CoordinatorEntity, SwitchEntity):
    """Switch for the swimming pool circuit on/off state."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: BoschComModuleCoordinatorK40) -> None:
        """Initialize pool enabled switch."""
        super().__init__(coordinator)
        self._coordinator = coordinator
        self._attr_translation_key = "pool_enabled"
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-pool_enabled"

    @property
    def is_on(self) -> bool | None:
        """Return True when the pool circuit is enabled."""
        pool = self._coordinator.data.pool
        if not pool:
            return None
        return _value(pool.get("enabled")) == "on"

    async def _async_put(self, value: str) -> None:
        await self._coordinator.bhc.async_put_pool_enabled(
            self._coordinator.data.device["deviceId"], value
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the pool circuit."""
        await self._async_put("on")
        await self._coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the pool circuit."""
        await self._async_put("off")
        await self._coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()


# --- Bacon (Matter-commissioned) RAC ------------------------------------------


# Dehumidifier fields the HomeCom app shows but never writes.
BACON_DH_UNVERIFIED_FIELDS = frozenset({"displayEnabled"})


class BoschComBaconFeatureSwitch(CoordinatorEntity, SwitchEntity):
    """A togglable ``*Enabled`` field of a bacon device.

    Comfort features on a RAC (Ionizer, Boost …); settings on an air purifier
    (child lock, light ring, display) or a dehumidifier (child lock, display),
    which sit in the configuration section.

    Which features a unit accepts is mode-dependent: topics/meta marks each field
    ``ro`` (read-only) or not for the current mode (see #162). The switch stays
    available so its state is always visible; toggling it while the device has it
    locked raises a clear error instead of silently doing nothing. That guard only
    trusts a meta the device published since its last mode change: right after a
    mode change the cached meta still describes the previous mode (#164).
    """

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: BoschComModuleCoordinatorBaconRac,
        field: str,
    ) -> None:
        """Initialize the switch entity."""
        super().__init__(coordinator)
        self._field = field
        key = BACON_FEATURE_KEYS.get(field)
        if field in BACON_CONFIG_FIELDS:
            self._attr_entity_category = BACON_CONFIG_FIELDS[field]
        device = getattr(coordinator.data, "device", None) or {}
        if (
            field in BACON_DH_UNVERIFIED_FIELDS
            and device.get("deviceType") == BACON_DH_TYPE
        ):
            # The app never writes it on a dehumidifier, so whether the unit
            # accepts it is unconfirmed (#248).
            self._attr_entity_registry_enabled_default = False
        if key is not None:
            self._attr_translation_key = key
            suffix = key
        else:
            # Unknown feature on some firmware — show a humanized name so it is
            # not silently dropped.
            self._attr_name = humanize_feature(field)
            suffix = field
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{coordinator.unique_id}-{suffix}"

    @property
    def _reported(self) -> dict:
        data = self.coordinator.data
        return (getattr(data, "reported", None) if data else None) or {}

    @property
    def is_on(self) -> bool | None:
        """Return whether the feature is active, or None if not reported."""
        value = self._reported.get(self._field)
        return bool(value) if isinstance(value, bool) else None

    @property
    def _writable_now(self) -> bool | None:
        """Whether the device currently accepts writes, or None if unknown."""
        data = self.coordinator.data
        state = bacon_meta_state(getattr(data, "metadata", None) if data else None)
        field_meta = state.get(self._field)
        if isinstance(field_meta, dict) and "ro" in field_meta:
            return not field_meta["ro"]
        return None

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        """Expose the live writability so the mode-dependent locking is visible."""
        writable = self._writable_now
        return {} if writable is None else {"writable_now": writable}

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the feature on."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the feature off."""
        await self._async_set(False)

    async def _async_set(self, enabled: bool) -> None:
        # Only a confirmed, current read-only flag blocks the write. When meta has
        # not arrived (None), or predates the last mode change (stale), we let
        # the device decide rather than refuse on the previous mode's flags.
        if self._writable_now is False and not self.coordinator.meta_stale:
            raise HomeAssistantError(f"{self._field} is read-only in the current mode")
        await self.coordinator.bhc.async_set_feature(self._field, enabled)
        await self.coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()
