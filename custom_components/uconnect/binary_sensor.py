"""Sensor for Uconnect integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .pyuconnect.client import Vehicle, _bool

from .const import DOMAIN
from .coordinator import UconnectDataUpdateCoordinator
from .entity import UconnectEntity, was_added


@dataclass(frozen=True, kw_only=True)
class UconnectBinarySensorEntityDescription(BinarySensorEntityDescription):
    """A class that describes custom binary sensor entities."""

    is_on: Callable[[Vehicle], bool] | None = None
    postprocess: Callable[[bool], bool] | None = None
    on_icon: str | None = None
    off_icon: str | None = None


SENSOR_DESCRIPTIONS: Final[tuple[UconnectBinarySensorEntityDescription, ...]] = (
    UconnectBinarySensorEntityDescription(
        key="ignition_on",
        name="Ignition",
        on_icon="mdi:engine",
        off_icon="mdi:engine-off",
        device_class=BinarySensorDeviceClass.POWER,
    ),
    UconnectBinarySensorEntityDescription(
        key="ev_running",
        name="EV Running",
        on_icon="mdi:engine",
        off_icon="mdi:engine-off",
        device_class=BinarySensorDeviceClass.POWER,
    ),
    # As in upstream 1.0.x, so its entity carries over in both directions
    UconnectBinarySensorEntityDescription(
        key="hvac_on",
        name="HVAC Active",
        on_icon="mdi:hvac",
        off_icon="mdi:hvac-off",
        device_class=BinarySensorDeviceClass.RUNNING,
    ),
    # The lock sensors are on when unlocked, as the LOCK device class has it,
    # so the open lock is their on icon. Unknown shows neither, see
    # UconnectBinarySensor.icon.
    UconnectBinarySensorEntityDescription(
        key="door_driver_locked",
        name="Door Driver",
        postprocess=lambda x: not x,
        on_icon="mdi:car-door-lock-open",
        off_icon="mdi:car-door-lock",
        device_class=BinarySensorDeviceClass.LOCK,
    ),
    UconnectBinarySensorEntityDescription(
        key="door_passenger_locked",
        name="Door Passenger",
        postprocess=lambda x: not x,
        on_icon="mdi:car-door-lock-open",
        off_icon="mdi:car-door-lock",
        device_class=BinarySensorDeviceClass.LOCK,
    ),
    UconnectBinarySensorEntityDescription(
        key="door_rear_left_locked",
        name="Door Rear Left",
        postprocess=lambda x: not x,
        on_icon="mdi:car-door-lock-open",
        off_icon="mdi:car-door-lock",
        device_class=BinarySensorDeviceClass.LOCK,
    ),
    UconnectBinarySensorEntityDescription(
        key="door_rear_right_locked",
        name="Door Rear Right",
        postprocess=lambda x: not x,
        on_icon="mdi:car-door-lock-open",
        off_icon="mdi:car-door-lock",
        device_class=BinarySensorDeviceClass.LOCK,
    ),
    UconnectBinarySensorEntityDescription(
        key="trunk_locked",
        name="Trunk",
        postprocess=lambda x: not x,
        on_icon="mdi:lock-open",
        off_icon="mdi:lock",
        device_class=BinarySensorDeviceClass.LOCK,
    ),
    # As in upstream 1.0.2, so its entity carries over in both directions
    UconnectBinarySensorEntityDescription(
        key="liftgate_locked",
        name="Liftgate",
        postprocess=lambda x: not x,
        on_icon="mdi:lock-open",
        off_icon="mdi:lock",
        device_class=BinarySensorDeviceClass.LOCK,
    ),
    UconnectBinarySensorEntityDescription(
        key="window_driver_closed",
        name="Window Driver",
        postprocess=lambda x: not x,
        on_icon="mdi:window-open",
        off_icon="mdi:window-closed",
        device_class=BinarySensorDeviceClass.WINDOW,
    ),
    UconnectBinarySensorEntityDescription(
        key="window_passenger_closed",
        name="Window Passenger",
        postprocess=lambda x: not x,
        on_icon="mdi:window-open",
        off_icon="mdi:window-closed",
        device_class=BinarySensorDeviceClass.WINDOW,
    ),
    UconnectBinarySensorEntityDescription(
        key="plugged_in",
        name="EV Charger",
        on_icon="mdi:power-plug",
        off_icon="mdi:power-plug-off",
        device_class=BinarySensorDeviceClass.PLUG,
    ),
    UconnectBinarySensorEntityDescription(
        key="charging",
        name="Charging",
        on_icon="mdi:battery-charging",
        off_icon="mdi:battery-alert",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
    ),
    UconnectBinarySensorEntityDescription(
        key="wheel_front_left_pressure_warning",
        name="Tire Pressure Front Left Warning",
        on_icon="mdi:car-tire-alert",
        off_icon="mdi:car-tire-alert",
        device_class=BinarySensorDeviceClass.PROBLEM,
    ),
    UconnectBinarySensorEntityDescription(
        key="wheel_front_right_pressure_warning",
        name="Tire Pressure Front Right Warning",
        on_icon="mdi:car-tire-alert",
        off_icon="mdi:car-tire-alert",
        device_class=BinarySensorDeviceClass.PROBLEM,
    ),
    UconnectBinarySensorEntityDescription(
        key="wheel_rear_right_pressure_warning",
        name="Tire Pressure Rear Right Warning",
        on_icon="mdi:car-tire-alert",
        off_icon="mdi:car-tire-alert",
        device_class=BinarySensorDeviceClass.PROBLEM,
    ),
    UconnectBinarySensorEntityDescription(
        key="wheel_rear_left_pressure_warning",
        name="Tire Pressure Rear Left Warning",
        on_icon="mdi:car-tire-alert",
        off_icon="mdi:car-tire-alert",
        device_class=BinarySensorDeviceClass.PROBLEM,
    ),
    UconnectBinarySensorEntityDescription(
        key="fuel_low",
        name="Low Fuel",
        on_icon="mdi:gas-station",
        off_icon="mdi:fuel",
        device_class=BinarySensorDeviceClass.PROBLEM,
    ),
    UconnectBinarySensorEntityDescription(
        key="ev_head_seat",
        name="Heated Seat",
        on_icon="mdi:car-seat-heater",
        off_icon="mdi:car-seat",
    ),
    UconnectBinarySensorEntityDescription(
        key="ev_cabin_cond",
        name="Cabin Conditioning",
        on_icon="mdi:air-conditioner",
        off_icon="mdi:air-conditioner",
    ),
)


PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up binary_sensor platform."""

    coordinator: UconnectDataUpdateCoordinator = config_entry.runtime_data
    entities: list[BinarySensorEntity] = []

    for vehicle in coordinator.client.vehicles.values():
        # Also the states the vehicle reports that are unknown right now, for
        # example since it was switched off without reporting them again
        reported = coordinator.client.reported_parts(vehicle.vin)
        for description in SENSOR_DESCRIPTIONS:
            if (
                getattr(vehicle, description.key, None) is not None
                or description.key in reported
                or was_added(hass, "binary_sensor", vehicle.vin, description.key)
            ):
                entities.append(UconnectBinarySensor(coordinator, description, vehicle))

        if vehicle.vin in coordinator.svla_data or was_added(
            hass, "binary_sensor", vehicle.vin, "svla"
        ):
            entities.append(UconnectStolenVehicleSensor(coordinator, vehicle))

        for key, sensor_class in (
            ("vhr_warning", UconnectVhrWarningSensor),
            ("vhr_service_needed", UconnectVhrServiceSensor),
        ):
            if vehicle.vin in coordinator.vhr_data or was_added(
                hass, "binary_sensor", vehicle.vin, key
            ):
                entities.append(sensor_class(coordinator, vehicle))

    async_add_entities(entities)


class UconnectBinarySensor(BinarySensorEntity, UconnectEntity):
    """Uconnect binary sensor class."""

    def __init__(
        self,
        coordinator: UconnectDataUpdateCoordinator,
        description: UconnectBinarySensorEntityDescription,
        vehicle: Vehicle,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, vehicle)
        self.key = description.key
        self.postprocess = description.postprocess
        self.entity_description: UconnectBinarySensorEntityDescription = description
        self._attr_unique_id = f"{DOMAIN}_{vehicle.vin}_{description.key}"
        self._attr_name = (
            f"{vehicle.make} {vehicle.nickname or vehicle.model} {description.name}"
        )

    @property
    def is_on(self) -> bool | None:
        """Return true if the binary sensor is on."""

        if self.entity_description.is_on is not None:
            v = self.entity_description.is_on(self.vehicle)
        else:
            v = getattr(self.vehicle, self.key)

        if v is not None and self.postprocess is not None:
            v = self.postprocess(v)

        return v

    @property
    def icon(self):
        """Return the icon to use in the frontend, if any."""

        if self.entity_description.on_icon is None:
            return None

        is_on = self.is_on
        # Not known: the off icon, a closed lock or window, would suggest it
        # is locked or closed
        if is_on is None:
            if self.entity_description.device_class == BinarySensorDeviceClass.LOCK:
                return "mdi:lock-question"
            return "mdi:help-circle-outline"

        return (
            self.entity_description.on_icon
            if is_on
            else self.entity_description.off_icon or self.entity_description.on_icon
        )


class UconnectStolenVehicleSensor(BinarySensorEntity, UconnectEntity):
    """Uconnect Stolen Vehicle Locator sensor."""

    def __init__(
        self,
        coordinator: UconnectDataUpdateCoordinator,
        vehicle: Vehicle,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, vehicle)

        self._attr_unique_id = f"{DOMAIN}_{vehicle.vin}_svla"
        self._attr_name = (
            f"{vehicle.make} {vehicle.nickname or vehicle.model} Stolen Vehicle Status"
        )
        self._attr_device_class = BinarySensorDeviceClass.SAFETY

    @property
    def is_on(self) -> bool | None:
        """Return true if the vehicle is reported stolen."""

        data = self.coordinator.svla_data.get(self._vin)
        if not isinstance(data, dict):
            return None

        # A flag sent as the string "false" must not report the car stolen
        return _bool(data.get("svlaStatus"))

    @property
    def icon(self) -> str:
        """Return the icon to use in the frontend."""

        return "mdi:shield-alert" if self.is_on else "mdi:shield-check"

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the activation timestamp if available."""

        data = self.coordinator.svla_data.get(self._vin)
        if not isinstance(data, dict):
            return None

        ts = data.get("activationTimestamp")
        if isinstance(ts, int | float) and not isinstance(ts, bool) and ts > 0:
            return {
                "activation_timestamp": datetime.fromtimestamp(ts / 1000).astimezone()
            }

        return None


# The warning lamps of the health report: a value above 0 means the lamp is
# on. Status values whose meaning is not known, e.g. the high voltage
# contactor, are left out, as they need not be 0 in normal use, and so is
# the reduced power mode, normal with a nearly empty or cold battery.
VHR_WARNING_LAMPS: Final[tuple[str, ...]] = (
    "ABSIndLampStatus",
    "airbagIndLamp",
    "brakeFluid",
    "milLampStat",
    "MIL_OnRq_BPCM",
    "HEV_LMP_RQ",
    "TPMServiceWarningStatus",
    "CHRGSystemFail",
)


def _vhr_number(value: Any) -> float | None:
    """A health report value, sent as text like "0.0", "null" or "N/A"."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None  # Not NaN


def _vhr_items(coordinator: UconnectDataUpdateCoordinator, vin: str):
    """The report time and the items of the health report, by key."""
    data = coordinator.vhr_data.get(vin)
    report_card = data.get("reportCard") if isinstance(data, dict) else None
    if not isinstance(report_card, dict):
        return None, {}
    items: dict[str, Any] = {}
    for category in report_card.get("items") or []:
        if not isinstance(category, dict):
            continue
        items[category.get("itemKey")] = category.get("value")
        for item in category.get("items") or []:
            if isinstance(item, dict):
                items[item.get("itemKey")] = item.get("value")
    ts = report_card.get("timestamp")
    reported = (
        datetime.fromtimestamp(ts / 1000).astimezone()
        if isinstance(ts, int | float) and not isinstance(ts, bool)
        else None
    )
    return reported, items


class UconnectVhrWarningSensor(BinarySensorEntity, UconnectEntity):
    """On while the last health report shows a warning lamp on."""

    def __init__(
        self, coordinator: UconnectDataUpdateCoordinator, vehicle: Vehicle
    ) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{DOMAIN}_{vehicle.vin}_vhr_warning"
        self._attr_name = (
            f"{vehicle.make} {vehicle.nickname or vehicle.model} Vehicle Warning"
        )
        self._attr_device_class = BinarySensorDeviceClass.PROBLEM
        self._attr_icon = "mdi:car-light-alert"

    def _lamps(self) -> dict[str, float]:
        _, items = _vhr_items(self.coordinator, self._vin)
        lamps = {}
        for key in VHR_WARNING_LAMPS:
            if (value := _vhr_number(items.get(key))) is not None:
                lamps[key] = value
        return lamps

    @property
    def is_on(self) -> bool | None:
        lamps = self._lamps()
        # None of them reported: unknown rather than "no warning"
        if not lamps:
            return None
        return any(value > 0 for value in lamps.values())

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        reported, _ = _vhr_items(self.coordinator, self._vin)
        lamps = self._lamps()
        _, items = _vhr_items(self.coordinator, self._vin)
        turtle = _vhr_number(items.get("TurtleModeSts"))
        return {
            "warnings": [key for key, value in lamps.items() if value > 0],
            "reduced_power": None if turtle is None else turtle > 0,
            "report_time": reported,
        }


class UconnectVhrServiceSensor(BinarySensorEntity, UconnectEntity):
    """On while the last health report says a service is needed."""

    def __init__(
        self, coordinator: UconnectDataUpdateCoordinator, vehicle: Vehicle
    ) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{DOMAIN}_{vehicle.vin}_vhr_service_needed"
        self._attr_name = (
            f"{vehicle.make} {vehicle.nickname or vehicle.model} Service Needed"
        )
        self._attr_device_class = BinarySensorDeviceClass.PROBLEM
        self._attr_icon = "mdi:car-wrench"

    @property
    def is_on(self) -> bool | None:
        _, items = _vhr_items(self.coordinator, self._vin)
        value = _vhr_number(items.get("isServiceNeeded"))
        return None if value is None else value > 0

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        reported, _ = _vhr_items(self.coordinator, self._vin)
        return {"report_time": reported}
