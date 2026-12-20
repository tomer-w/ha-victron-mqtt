"""Support for Victron GX device tracker."""

from __future__ import annotations

from typing import Any

from homeassistant.components.device_tracker.const import SourceType
from homeassistant.components.device_tracker.entity import TrackerEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from ._vendor.victron_mqtt import (
    Device as VictronVenusDevice,
)
from ._vendor.victron_mqtt import (
    GpsLocation,
    MetricKind,
)
from ._vendor.victron_mqtt import (
    Metric as VictronVenusMetric,
)
from .entity import VictronBaseEntity
from .hub import VictronGxConfigEntry

PARALLEL_UPDATES = 0

ATTR_ALTITUDE = "altitude"
ATTR_COURSE = "course"
ATTR_SPEED = "speed"
ATTR_UTC_TIME = "utc_time"


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: VictronGxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Victron GX device trackers from a config entry."""
    hub = config_entry.runtime_data

    def on_new_metric(
        device: VictronVenusDevice,
        metric: VictronVenusMetric,
        device_info: DeviceInfo,
        installation_id: str,
    ) -> None:
        """Handle new device tracker metric discovery."""
        async_add_entities(
            [
                VictronDeviceTracker(
                    device, metric, device_info, hub.simple_naming, installation_id
                )
            ]
        )

    hub.register_new_metric_callback(MetricKind.DEVICE_TRACKER, on_new_metric)


class VictronDeviceTracker(VictronBaseEntity, TrackerEntity):
    """Implementation of a Victron GX device tracker."""

    _attr_source_type = SourceType.GPS

    def __init__(
        self,
        device: VictronVenusDevice,
        metric: VictronVenusMetric,
        device_info: DeviceInfo,
        simple_naming: bool,
        installation_id: str,
    ) -> None:
        """Initialize the device tracker."""
        super().__init__(
            device,
            metric,
            device_info,
            "device_tracker",
            simple_naming,
            installation_id,
        )
        self._update_from_location(metric.value)

    @callback
    def _on_update_cb(self, value: Any) -> None:
        self._update_from_location(value)
        self.async_write_ha_state()

    def _update_from_location(self, value: Any) -> None:
        """Update entity attributes from a GpsLocation value."""
        if isinstance(value, GpsLocation):
            self._attr_latitude = value.latitude
            self._attr_longitude = value.longitude
            self._altitude = value.altitude
            self._course = value.course
            self._speed = value.speed
            self._utc_time = value.utc_time
        else:
            self._attr_latitude = None
            self._attr_longitude = None
            self._altitude = None
            self._course = None
            self._speed = None
            self._utc_time = None

    @property
    def extra_state_attributes(self) -> dict[str, StateType]:
        """Return optional GPS navigation data and receiver time."""
        attrs: dict[str, StateType] = {}
        if self._altitude is not None:
            attrs[ATTR_ALTITUDE] = self._altitude
        if self._course is not None:
            attrs[ATTR_COURSE] = self._course
        if self._speed is not None:
            attrs[ATTR_SPEED] = self._speed
        if self._utc_time is not None:
            attrs[ATTR_UTC_TIME] = self._utc_time
        return attrs
