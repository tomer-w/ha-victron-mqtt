"""Main Hub class."""

import logging
from collections.abc import Callable, Mapping
from typing import Any, Literal

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SSL,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.redact import async_redact_data

from ._vendor.victron_mqtt import (
    UPDATE_FREQUENCY_AUTO,
    AuthenticationError,
    CannotConnectError,
    DeviceType,
    FirmwareUpdateInfo,
    FirmwareUpdateState,
    MetricKind,
    OperationMode,
    ValueType,
)
from ._vendor.victron_mqtt import (
    Device as VictronVenusDevice,
)
from ._vendor.victron_mqtt import (
    Hub as VictronVenusHub,
)
from ._vendor.victron_mqtt import (
    Metric as VictronVenusMetric,
)
from .const import (
    CONF_ELEVATED_TRACING,
    CONF_EXCLUDED_DEVICES,
    CONF_INSTALLATION_ID,
    CONF_OPERATION_MODE,
    CONF_ROOT_TOPIC_PREFIX,
    CONF_SIMPLE_NAMING,
    CONF_UPDATE_FREQUENCY_MODE,
    CONF_UPDATE_FREQUENCY_SECONDS,
    DEFAULT_UPDATE_FREQUENCY_MODE,
    DEFAULT_UPDATE_FREQUENCY_SECONDS,
    DOMAIN,
    UPDATE_FREQUENCY_MODE_MANUAL,
)

_LOGGER = logging.getLogger(__name__)

TO_REDACT = {CONF_USERNAME, CONF_PASSWORD}

type VictronGxConfigEntry = ConfigEntry[Hub]

NewMetricCallback = Callable[
    [VictronVenusDevice, VictronVenusMetric, dr.DeviceInfo, str], None
]
FirmwareUpdateCallback = Callable[[FirmwareUpdateInfo], None]


def _resolve_update_frequency(
    config: Mapping[str, Any],
) -> int | Literal["auto", "auto_unthrottled"]:
    """Resolve the configured update frequency into the value the library expects.

    In "auto" mode the library picks a per-metric interval; in "manual" mode a
    fixed interval (in seconds) is used.
    """
    mode = config.get(CONF_UPDATE_FREQUENCY_MODE, DEFAULT_UPDATE_FREQUENCY_MODE)
    if mode == UPDATE_FREQUENCY_MODE_MANUAL:
        seconds: int = config.get(
            CONF_UPDATE_FREQUENCY_SECONDS, DEFAULT_UPDATE_FREQUENCY_SECONDS
        )
        return seconds
    auto: Literal["auto"] = UPDATE_FREQUENCY_AUTO
    return auto


class Hub:
    """Victron MQTT Hub for managing communication and sensors."""

    def __init__(self, hass: HomeAssistant, entry: VictronGxConfigEntry) -> None:
        """Initialize Victron MQTT Hub.

        Args:
            hass: Home Assistant instance
            entry: ConfigEntry containing configuration

        """

        _LOGGER.info(
            "Initializing hub. ConfigEntry: %s, data: %s",
            entry,
            async_redact_data(entry.data, TO_REDACT),
        )
        config = entry.data
        self.hass = hass
        self.host = config[CONF_HOST]
        self.id = entry.unique_id
        self._device_registry = dr.async_get(hass)

        op = config.get(CONF_OPERATION_MODE, OperationMode.FULL.value)
        operation_mode: OperationMode = (
            OperationMode(op) if not isinstance(op, OperationMode) else op
        )
        self.simple_naming = config.get(CONF_SIMPLE_NAMING, False)

        # Convert string device type exclusions to DeviceType instances
        excluded_device_strings = config.get(CONF_EXCLUDED_DEVICES, [])
        excluded_device_types: list[DeviceType] = [
            dt
            for device_string in excluded_device_strings
            if (dt := DeviceType.from_code(device_string)) is not None
        ]

        _LOGGER.info(
            "Final excluded device types: %s", [dt.code for dt in excluded_device_types]
        )

        self._hub = VictronVenusHub(
            host=self.host,
            port=config.get(CONF_PORT, 1883),
            username=config.get(CONF_USERNAME) or None,
            password=config.get(CONF_PASSWORD) or None,
            use_ssl=config.get(CONF_SSL, False),
            installation_id=config.get(CONF_INSTALLATION_ID) or None,
            topic_prefix=config.get(CONF_ROOT_TOPIC_PREFIX) or None,
            topic_log_info=config.get(CONF_ELEVATED_TRACING) or None,
            operation_mode=operation_mode,
            device_type_exclude_filter=excluded_device_types,
            update_frequency_seconds=_resolve_update_frequency(config),
            checkpoint_path=hass.config.path(DOMAIN, f"{entry.entry_id}.json"),
        )
        self._hub.on_new_metric = self._on_new_metric
        self._hub.on_firmware_update = self._on_firmware_update
        self._config_entry_id = entry.entry_id
        self.new_metric_callbacks: dict[MetricKind, NewMetricCallback] = {}
        self._firmware_update_callback: FirmwareUpdateCallback | None = None

    async def start(self) -> None:
        """Start the Victron MQTT hub."""
        _LOGGER.info("Starting hub")
        try:
            await self._hub.connect()
            self._hub.check_firmware_update()
        except AuthenticationError as auth_error:
            raise ConfigEntryAuthFailed(
                f"Authentication failed for {self.host}: {auth_error}"
            ) from auth_error
        except CannotConnectError as connect_error:
            raise ConfigEntryNotReady(
                f"Cannot connect to the hub: {connect_error}"
            ) from connect_error

    async def stop(self) -> None:
        """Stop the Victron MQTT hub."""
        _LOGGER.info("Stopping hub")
        await self._hub.disconnect()

    @property
    def firmware_update_info(self) -> FirmwareUpdateInfo | None:
        """Return the library's current firmware update snapshot."""
        return self._hub.firmware_update_info

    async def install_firmware_update(
        self, progress_callback: Callable[[int], None] | None = None
    ) -> None:
        """Install available firmware using the library lifecycle handler."""
        await self._hub.install_firmware_update(progress_callback)

    def register_firmware_update_callback(
        self, firmware_update_callback: FirmwareUpdateCallback
    ) -> Callable[[], None]:
        """Register a callback for aggregate firmware update changes."""
        assert self._firmware_update_callback is None, (
            "A firmware update callback is already registered"
        )
        self._firmware_update_callback = firmware_update_callback

        def unregister() -> None:
            if self._firmware_update_callback is firmware_update_callback:
                self._firmware_update_callback = None

        return unregister

    def _on_firmware_update(
        self, hub: VictronVenusHub, info: FirmwareUpdateInfo
    ) -> None:
        """Forward library firmware notifications to the update entity."""
        if info.state in {
            FirmwareUpdateState.CHECKING,
            FirmwareUpdateState.ERROR_DURING_CHECK,
        }:
            return

        callback = self._firmware_update_callback
        if callback is not None:
            callback(info)

    def _on_new_metric(
        self,
        hub: VictronVenusHub,
        device: VictronVenusDevice,
        metric: VictronVenusMetric,
    ) -> None:
        if metric.value_type is ValueType.JSON:
            _LOGGER.debug(
                "Skipping entity creation for JSON metric: %s", metric.unique_id
            )
            return

        _LOGGER.info("New metric received. Device: %s, Metric: %s", device, metric)
        assert hub.installation_id is not None
        device_info = Hub._map_device_info(device, hub.installation_id)
        if device.parent_device is not None:
            device_info.via_device_id = self._ensure_device_registered(
                device.parent_device, hub.installation_id
            )
        callback = self.new_metric_callbacks.get(metric.metric_kind)
        if callback is not None:
            callback(device, metric, device_info, hub.installation_id)

    def _ensure_device_registered(
        self, device: VictronVenusDevice, installation_id: str
    ) -> str:
        """Register a device and its ancestors, returning its registry ID."""
        device_info = Hub._map_device_info(device, installation_id)
        if device.parent_device is not None:
            device_info.via_device_id = self._ensure_device_registered(
                device.parent_device, installation_id
            )
        device_entry = self._device_registry.async_get_or_create_from_info(
            config_entry_id=self._config_entry_id,
            device_info=device_info,
        )
        return device_entry.id

    @staticmethod
    def _map_device_info(
        device: VictronVenusDevice, installation_id: str
    ) -> dr.DeviceInfo:
        return dr.DeviceInfo(
            identifiers={(DOMAIN, f"{installation_id}_{device.unique_id}")},
            manufacturer=(
                device.manufacturer
                if device.manufacturer is not None
                else "Victron Energy"
            ),
            name=device.name,
            model=device.model,
            serial_number=device.serial_number,
        )

    def register_new_metric_callback(
        self, kind: MetricKind, new_metric_callback: NewMetricCallback
    ) -> None:
        """Register a callback to handle a new specific metric kind."""
        _LOGGER.debug("Registering NewMetricCallback. kind: %s", kind)
        assert kind not in self.new_metric_callbacks, (
            f"NewMetricCallback for kind {kind} is already registered"
        )
        self.new_metric_callbacks[kind] = new_metric_callback

    def unregister_all_new_metric_callbacks(self) -> None:
        """Unregister all callbacks to handle new metrics for all metric kinds."""
        _LOGGER.debug("Unregistering NewMetricCallback")
        self.new_metric_callbacks.clear()

    def publish(
        self, metric_id: str, device_id: str, value: str | float | None
    ) -> None:
        """Publish a message to the Victron MQTT hub."""
        _LOGGER.info(
            "Publish service called with: metric_id=%s, device_id=%s, value=%s",
            metric_id,
            device_id,
            value,
        )
        self._hub.publish(metric_id, device_id, value)
