"""Device Tracker for Uconnect integration."""

from __future__ import annotations

from typing import Any

from .pyuconnect.client import Vehicle

from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import UconnectDataUpdateCoordinator
from .entity import UconnectEntity, was_added


PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: UconnectDataUpdateCoordinator = config_entry.runtime_data
    entities = []
    for vehicle in coordinator.client.vehicles.values():
        if vehicle.location is not None or was_added(
            hass, "device_tracker", vehicle.vin, "location"
        ):
            entities.append(UconnectTracker(coordinator, vehicle))

    async_add_entities(entities)


class UconnectTracker(TrackerEntity, UconnectEntity):
    def __init__(
        self,
        coordinator: UconnectDataUpdateCoordinator,
        vehicle: Vehicle,
    ):
        UconnectEntity.__init__(self, coordinator, vehicle)
        self._attr_unique_id = f"{DOMAIN}_{vehicle.vin}_location"
        self._attr_name = f"{vehicle.make} {vehicle.nickname or vehicle.model} Location"
        self._attr_icon = "mdi:map-marker-outline"

    @property
    def latitude(self):
        if self.vehicle.location is None:
            return None
        return self.vehicle.location.latitude

    @property
    def longitude(self):
        if self.vehicle.location is None:
            return None
        return self.vehicle.location.longitude

    @property
    def source_type(self):
        return SourceType.GPS

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Whether the cloud only estimated the position, and its altitude.

        An estimated position can be far off, so an automation acting on a
        zone, e.g. locking at home, can leave it out. Not given as a location
        accuracy: Home Assistant counts a less accurate position as inside
        any zone it overlaps, which would make a zone more likely, not less.
        """
        location = self.vehicle.location
        if location is None:
            return None
        altitude = location.altitude
        # An estimated position comes with altitude 0, which is no altitude
        if location.is_approximate and altitude == 0:
            altitude = None
        return {
            "location_approximate": location.is_approximate,
            "altitude": altitude,
        }
