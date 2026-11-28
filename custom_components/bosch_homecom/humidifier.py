"""Bosch HomeCom dehumidifier (Matter/Bacon Dry 4000i/6000i/8000i, #248)."""

from __future__ import annotations

from typing import Any

from homeassistant import config_entries
from homeassistant.components.humidifier import (
    HumidifierAction,
    HumidifierDeviceClass,
    HumidifierEntity,
    HumidifierEntityFeature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .bacon import (
    BACON_DH_HUMIDITY_DEFAULTS,
    BACON_DH_MODES,
    bacon_meta_state,
    bacon_number,
)
from .const import BACON_DH_TYPE
from .coordinator import BoschComModuleCoordinatorBaconRac

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the dehumidifier entities."""
    entities = [
        BoschComBaconDehumidifier(coordinator=coordinator)
        for coordinator in config_entry.runtime_data
        if coordinator.data.device.get("deviceType") == BACON_DH_TYPE
    ]
    if entities:
        async_add_entities(entities)


class BoschComBaconDehumidifier(
    CoordinatorEntity[BoschComModuleCoordinatorBaconRac], HumidifierEntity
):
    """The main control of a Matter/Bacon dehumidifier.

    Power, target humidity (``humiditySetpoint``) and the operating mode
    (``opMode``: auto/laundry/night) live in the state shadow; the current
    humidity and whether the target is reached (``idleState``) arrive on the
    push-only ``topics/sensor`` channel. Each control writes the single field the
    HomeCom app writes for it.
    """

    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = False
    _attr_translation_key = "bacon_dehumidifier"
    _attr_device_class = HumidifierDeviceClass.DEHUMIDIFIER
    _attr_supported_features = HumidifierEntityFeature.MODES

    def __init__(self, coordinator: BoschComModuleCoordinatorBaconRac) -> None:
        """Initialize the dehumidifier entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.unique_id}-dehumidifier"
        self._attr_device_info = coordinator.device_info

    @property
    def _reported(self) -> dict:
        data = self.coordinator.data
        return (getattr(data, "reported", None) if data else None) or {}

    @property
    def _sensor(self) -> dict:
        data = self.coordinator.data
        return (getattr(data, "sensor", None) if data else None) or {}

    @property
    def _meta(self) -> dict:
        data = self.coordinator.data
        return bacon_meta_state(getattr(data, "metadata", None) if data else None)

    def _bound(self, name: str) -> float:
        """A humiditySetpoint bound from topics/meta, else the fallback."""
        field_meta = self._meta.get("humiditySetpoint")
        value = bacon_number(
            field_meta.get(name) if isinstance(field_meta, dict) else None
        )
        if value is None or (name == "step" and value <= 0):
            return float(BACON_DH_HUMIDITY_DEFAULTS[name])
        return float(value)

    @property
    def is_on(self) -> bool | None:
        """Return whether the unit is powered on, or None before the first shadow."""
        value = self._reported.get("powerEnabled")
        return value if isinstance(value, bool) else None

    @property
    def target_humidity(self) -> float | None:
        """Return the humidity the unit dries to."""
        return bacon_number(self._reported.get("humiditySetpoint"))

    @property
    def current_humidity(self) -> float | None:
        """Return the last relative humidity the unit reported."""
        return bacon_number(self._sensor.get("relHumidity"))

    @property
    def min_humidity(self) -> float:
        """Return the lowest target humidity."""
        return self._bound("min")

    @property
    def max_humidity(self) -> float:
        """Return the highest target humidity."""
        return self._bound("max")

    @property
    def target_humidity_step(self) -> float:
        """Return the target humidity step."""
        return self._bound("step")

    @property
    def available_modes(self) -> list[str]:
        """Return the operating modes topics/meta advertises, or the app's set."""
        meta = self._meta.get("opMode")
        enum = meta.get("enum") if isinstance(meta, dict) else None
        if isinstance(enum, list) and enum:
            return [str(mode) for mode in enum]
        return list(BACON_DH_MODES)

    @property
    def mode(self) -> str | None:
        """Return the active operating mode."""
        mode = self._reported.get("opMode")
        return mode if mode in self.available_modes else None

    @property
    def action(self) -> HumidifierAction | None:
        """Off, idle once the target is reached (as the app says), else drying."""
        if self.is_on is None:
            return None
        if not self.is_on:
            return HumidifierAction.OFF
        if self._sensor.get("idleState") is True:
            return HumidifierAction.IDLE
        return HumidifierAction.DRYING

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the tank and defrost flags for cards (the binary sensors are primary)."""
        attrs: dict[str, Any] = {}
        for field, name in (
            ("waterTankFull", "water_tank_full"),
            ("defrostingActive", "defrosting"),
        ):
            value = self._sensor.get(field)
            if isinstance(value, bool):
                attrs[name] = value
        return attrs

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the unit on."""
        await self.coordinator.bhc.async_set_power(True)
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the unit off."""
        await self.coordinator.bhc.async_set_power(False)
        await self.coordinator.async_request_refresh()

    async def async_set_humidity(self, humidity: int) -> None:
        """Set the target humidity, snapped to the unit's step."""
        low, high, step = (
            self.min_humidity,
            self.max_humidity,
            self.target_humidity_step,
        )
        if not low <= humidity <= high:
            raise ServiceValidationError(
                f"Target humidity {humidity} % is outside {low:g}..{high:g} %"
            )
        snapped = low + round((humidity - low) / step) * step
        value = int(min(high, max(low, snapped)))
        await self.coordinator.bhc.async_set_humidity(value)
        await self.coordinator.async_request_refresh()

    async def async_set_mode(self, mode: str) -> None:
        """Select an operating mode."""
        if mode not in self.available_modes:
            raise ServiceValidationError(
                f"Mode {mode} is not one of {', '.join(self.available_modes)}"
            )
        await self.coordinator.bhc.async_set_mode(mode)
        await self.coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()
