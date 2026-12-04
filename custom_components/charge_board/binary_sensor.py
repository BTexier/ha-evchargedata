from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .hub import VehicleEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    for vid in hub.vehicles:
        async_add_entities([ToPlugSensor(hub, vid)], config_subentry_id=vid)


class ToPlugSensor(VehicleEntity, BinarySensorEntity):
    """On when the battery is below the vehicle's threshold and it is not plugged in."""

    platform_domain = "binary_sensor"
    _attr_translation_key = "to_plug"
    _attr_icon = "mdi:power-plug-battery"

    def __init__(self, hub, vehicle_id: str) -> None:
        super().__init__(hub, vehicle_id, "to_plug", "a_brancher")

    @property
    def is_on(self) -> bool | None:
        return self.hub.readiness(self.vehicle_id)["to_plug"]

    @property
    def available(self) -> bool:
        return self.is_on is not None

    @property
    def extra_state_attributes(self) -> dict:
        r = self.hub.readiness(self.vehicle_id)
        return {"soc": r["soc"], "threshold": r["threshold"]}
