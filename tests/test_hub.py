"""Test the Victron GX MQTT Hub class."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from homeassistant.components.number import NumberMode
from homeassistant.components.sensor import SensorStateClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SSL,
    CONF_USERNAME,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
    Platform,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)

from custom_components.victron_mqtt import PLATFORMS, async_setup_entry
from custom_components.victron_mqtt._vendor.victron_mqtt import (
    AuthenticationError,
    CannotConnectError,
    FirmwareUpdateInfo,
    FirmwareUpdateState,
    MetricKind,
    ValueType,
)
from custom_components.victron_mqtt._vendor.victron_mqtt import (
    Device as VictronVenusDevice,
)
from custom_components.victron_mqtt._vendor.victron_mqtt import (
    Hub as VictronVenusHub,
)
from custom_components.victron_mqtt._vendor.victron_mqtt import (
    Metric as VictronVenusMetric,
)
from custom_components.victron_mqtt._vendor.victron_mqtt.testing import (
    create_mocked_hub,
    finalize_injection,
    inject_message,
)
from custom_components.victron_mqtt.const import (
    CONF_EXCLUDED_DEVICES,
    CONF_FAST_ENTITIES,
    CONF_FAST_UPDATE_FREQUENCY_SECONDS,
    CONF_INSTALLATION_ID,
    CONF_ROOT_TOPIC_PREFIX,
    CONF_SIMPLE_NAMING,
    CONF_UPDATE_FREQUENCY_SECONDS,
    DOMAIN,
)
from custom_components.victron_mqtt.hub import Hub

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


def _metric_entities(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> list[er.RegistryEntry]:
    """Return non-update entities belonging to a config entry."""
    return [
        entity
        for entity in er.async_entries_for_config_entry(
            er.async_get(hass), config_entry.entry_id
        )
        if entity.domain != Platform.UPDATE
    ]


@pytest.fixture(params=[False, True], ids=["complex_naming", "simple_naming"])
def basic_config(request):
    """Provide basic configuration."""
    return {
        CONF_HOST: "venus.local",
        CONF_PORT: 1883,
        CONF_USERNAME: "test_user",
        CONF_PASSWORD: "test_pass",
        CONF_SSL: False,
        CONF_INSTALLATION_ID: "12345",
        CONF_ROOT_TOPIC_PREFIX: "N/",
        CONF_UPDATE_FREQUENCY_SECONDS: 30,
        CONF_SIMPLE_NAMING: request.param,
        CONF_EXCLUDED_DEVICES: ["battery"],  # Exclude battery devices
    }


@pytest.fixture
def mock_config_entry(basic_config):
    """Create a mock config entry."""
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id="test_unique_id",
        data=basic_config,
    )


@pytest.fixture
def mock_victron_hub():
    """Create a mock VictronVenusHub."""
    with patch("custom_components.victron_mqtt.hub.VictronVenusHub") as mock_hub_class:
        mock_hub = MagicMock(spec=VictronVenusHub)
        mock_hub.connect = AsyncMock()
        mock_hub.disconnect = AsyncMock()
        mock_hub.publish = MagicMock()
        mock_hub.firmware_update_info = FirmwareUpdateInfo(None, None, None, None)
        mock_hub.check_firmware_update = MagicMock()
        mock_hub.install_firmware_update = AsyncMock()
        mock_hub.installation_id = "12345"
        mock_hub_class.return_value = mock_hub
        yield mock_hub


@pytest.fixture
async def init_integration(hass: HomeAssistant, mock_config_entry):
    """Set up the Victron GX MQTT integration for testing."""
    mock_config_entry.add_to_hass(hass)

    # Mock the VictronVenusHub
    victron_hub = await create_mocked_hub()

    with patch("custom_components.victron_mqtt.hub.VictronVenusHub") as mock_hub_class:
        mock_hub_class.return_value = victron_hub

        # Set up the config entry
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    return victron_hub, mock_config_entry


async def test_hub_start_success(hass: HomeAssistant, init_integration) -> None:
    """Test successful hub start."""
    victron_hub, mock_config_entry = init_integration

    # Verify the hub was started (integration was set up successfully)
    assert mock_config_entry.state == ConfigEntryState.LOADED
    assert victron_hub.installation_id == "123"


async def test_firmware_update_info(hass: HomeAssistant, init_integration) -> None:
    """Test firmware update handling is delegated to the library hub."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(
        victron_hub,
        "N/123/platform/0/Firmware/Installed/Version",
        '{"value": "v3.60"}',
    )
    await inject_message(
        victron_hub,
        "N/123/platform/0/Firmware/Online/AvailableVersion",
        '{"value": "v3.70"}',
    )
    await inject_message(
        victron_hub,
        "N/123/platform/0/Firmware/State",
        '{"value": 1002}',
    )
    await inject_message(
        victron_hub,
        "N/123/platform/0/Firmware/Progress",
        '{"value": 42}',
    )
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    info = mock_config_entry.runtime_data.firmware_update_info
    assert info.installed_version == "v3.60"
    assert info.available_version == "v3.70"
    assert info.state is FirmwareUpdateState.DOWNLOADING_AND_INSTALLING
    assert info.progress == 42

    update_entity = next(
        entity
        for entity in er.async_entries_for_config_entry(
            er.async_get(hass), mock_config_entry.entry_id
        )
        if entity.domain == Platform.UPDATE
    )
    state = hass.states.get(update_entity.entity_id)
    assert state is not None
    assert state.attributes["installed_version"] == "v3.60"
    assert state.attributes["latest_version"] == "v3.70"
    assert state.attributes["in_progress"] is True
    assert state.attributes["update_percentage"] == 42

    progress_callback = MagicMock()
    with patch.object(
        victron_hub, "install_firmware_update", new=AsyncMock()
    ) as install:
        await mock_config_entry.runtime_data.install_firmware_update(progress_callback)

    install.assert_awaited_once_with(progress_callback)


@pytest.mark.parametrize(
    "state",
    [
        FirmwareUpdateState.CHECKING,
        FirmwareUpdateState.ERROR_DURING_CHECK,
    ],
)
async def test_firmware_update_ignores_unresolved_online_check(
    hass: HomeAssistant,
    mock_config_entry,
    mock_victron_hub,
    state: FirmwareUpdateState,
) -> None:
    """Test unresolved checks do not replace the last stable snapshot."""
    hub = Hub(hass, mock_config_entry)
    callback = MagicMock()
    hub.register_firmware_update_callback(callback)

    hub._on_firmware_update(
        mock_victron_hub,
        FirmwareUpdateInfo("v3.60", None, state, None),
    )

    callback.assert_not_called()

    settled = FirmwareUpdateInfo("v3.60", "v3.70", FirmwareUpdateState.IDLE, None)
    hub._on_firmware_update(mock_victron_hub, settled)

    callback.assert_called_once_with(settled)


async def test_hub_start_connection_error(
    hass: HomeAssistant, mock_config_entry, mock_victron_hub
) -> None:
    """Test hub startup cleanup after a connection error."""
    mock_config_entry.add_to_hass(hass)
    mock_victron_hub.connect.side_effect = [
        CannotConnectError("Connection failed"),
        None,
    ]

    # Attempt to set up the config entry - should fail and mark as SETUP_RETRY
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    # Verify the failed setup did not leave stale platform registrations
    assert mock_config_entry.state == ConfigEntryState.SETUP_RETRY
    mock_victron_hub.check_firmware_update.assert_not_called()
    for platform in PLATFORMS:
        assert not any(
            loaded_platform.config_entry is mock_config_entry
            for loaded_platform in hass.data["entity_components"][
                platform
            ]._platforms.values()
        )

    # Run the scheduled retry after the broker recovers
    mock_config_entry.async_cancel_retry_setup()
    mock_config_entry._async_setup_again(hass)
    await hass.async_block_till_done()

    assert mock_config_entry.state == ConfigEntryState.LOADED
    assert mock_victron_hub.connect.await_count == 2
    mock_victron_hub.check_firmware_update.assert_called_once_with()


async def test_setup_cancellation_unloads_platforms(
    hass: HomeAssistant, mock_config_entry
) -> None:
    """Test setup cancellation does not leave platforms half-initialized."""
    hub = MagicMock(spec=Hub)
    hub.start = AsyncMock(side_effect=asyncio.CancelledError)

    with (
        patch("custom_components.victron_mqtt.Hub", return_value=hub),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new=AsyncMock(),
        ) as forward_setups,
        patch.object(
            hass.config_entries,
            "async_unload_platforms",
            new=AsyncMock(return_value=True),
        ) as unload_platforms,
        pytest.raises(asyncio.CancelledError),
    ):
        await async_setup_entry(hass, mock_config_entry)
    forward_setups.assert_awaited_once_with(mock_config_entry, PLATFORMS)
    unload_platforms.assert_awaited_once_with(mock_config_entry, PLATFORMS)
    hub.unregister_all_new_metric_callbacks.assert_called_once_with()


async def test_hub_stop(hass: HomeAssistant, init_integration) -> None:
    """Test hub stop."""
    _, mock_config_entry = init_integration

    # Verify it's initially loaded
    assert mock_config_entry.state == ConfigEntryState.LOADED

    # Unload the config entry (which stops the hub)
    unload_ok = await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    # Verify hub is disconnected by checking config entry state
    assert unload_ok is True
    assert mock_config_entry.state == ConfigEntryState.NOT_LOADED


async def test_map_device_info() -> None:
    """Test _map_device_info static method."""
    mock_device = MagicMock(spec=VictronVenusDevice)
    mock_device.unique_id = "device_123"
    mock_device.manufacturer = "Victron Energy"
    mock_device.name = "Battery Monitor"
    mock_device.device_id = "288"
    mock_device.model = "BMV-712"
    mock_device.serial_number = "HQ12345678"

    installation_id = "12345"

    device_info = Hub._map_device_info(mock_device, installation_id)

    assert device_info == dr.DeviceInfo(
        identifiers={(DOMAIN, "12345_device_123")},
        manufacturer="Victron Energy",
        name="Battery Monitor",
        model="BMV-712",
        serial_number="HQ12345678",
    )


async def test_map_device_info_no_manufacturer() -> None:
    """Test _map_device_info with no manufacturer."""
    mock_device = MagicMock(spec=VictronVenusDevice)
    mock_device.unique_id = "device_123"
    mock_device.manufacturer = None
    mock_device.name = "Unknown Device"
    mock_device.device_id = "0"
    mock_device.model = "Unknown"
    mock_device.serial_number = None

    installation_id = "12345"

    device_info = Hub._map_device_info(mock_device, installation_id)

    assert device_info.manufacturer == "Victron Energy"
    assert device_info.name == "Unknown Device"  # device_id == "0" uses name only


async def test_device_via_device_links(
    hass: HomeAssistant, init_integration, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a child device links to its missing parent via via_device_id."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(
        victron_hub,
        "N/123/battery/0/Dc/0/Current",
        '{"value": 10.5}',
    )
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    device_registry = dr.async_get(hass)
    system_device = device_registry.async_get_device_by_identifier(
        (DOMAIN, "123_system_0"), mock_config_entry.entry_id
    )
    battery_device = device_registry.async_get_device_by_identifier(
        (DOMAIN, "123_battery_0"), mock_config_entry.entry_id
    )

    assert system_device is not None
    assert system_device.via_device_id is None
    assert battery_device is not None
    assert battery_device.via_device_id == system_device.id
    # Dict-style use of DeviceInfo is deprecated since HA 2026.12
    assert "device infos are dataclasses" not in caplog.text


async def test_unregister_add_entities_callback(
    hass: HomeAssistant, init_integration
) -> None:
    """Test unregistering add entities callback."""
    victron_hub, mock_config_entry = init_integration

    # Inject a sensor before unloading
    await inject_message(victron_hub, "N/123/battery/0/Soc", '{"value": 75}')
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities_before = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    assert len(entities_before) > 0

    # Unload the config entry (which unregisters callbacks)
    await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    # Entities should still be registered (just unavailable)
    entities_after = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    assert len(entities_after) == len(entities_before)


@pytest.mark.parametrize("metric_kind", list(MetricKind))
async def test_on_new_metric_skips_json(
    hass: HomeAssistant,
    mock_config_entry,
    mock_victron_hub,
    metric_kind: MetricKind,
) -> None:
    """Test JSON metrics are excluded regardless of their entity platform."""
    hub = Hub(hass, mock_config_entry)
    callback = MagicMock()
    hub.register_new_metric_callback(metric_kind, callback)
    device = MagicMock(spec=VictronVenusDevice)
    metric = MagicMock(spec=VictronVenusMetric)
    metric.metric_kind = metric_kind
    metric.value_type = ValueType.JSON

    hub._on_new_metric(mock_victron_hub, device, metric)

    callback.assert_not_called()


async def test_json_metric_does_not_create_entity(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test JSON discovery is skipped while ordinary metrics still create entities."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(
        victron_hub,
        "N/123/platform/0/Network/Services",
        '{"value": {"ethernet": {"Wired": {"State": "online"}}}}',
    )
    await inject_message(victron_hub, "N/123/battery/0/Dc/0/Current", '{"value": 10.5}')
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    entities = _metric_entities(hass, mock_config_entry)
    assert len(entities) == 1
    assert entities[0].translation_key == "battery_current"
    state = hass.states.get(entities[0].entity_id)
    assert state is not None
    assert state.state == "10.5"


async def test_on_new_metric_sensor(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test _on_new_metric callback creates entities and updates values."""
    victron_hub, mock_config_entry = init_integration

    # Inject a sensor metric
    await inject_message(victron_hub, "N/123/battery/0/Dc/0/Voltage", '{"value": 12.6}')
    await finalize_injection(victron_hub, disconnect=False)
    await hass.async_block_till_done()

    # Verify entity was created
    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    assert len(entities) > 0

    # Get the voltage entity
    voltage_entities = [e for e in entities if "voltage" in e.entity_id]
    assert len(voltage_entities) > 0
    entity_id = voltage_entities[0].entity_id
    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.state) == 12.6

    # Update with new value
    await inject_message(victron_hub, "N/123/battery/0/Dc/0/Voltage", '{"value": 13.2}')
    await hass.async_block_till_done()

    # Verify state updated
    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.state) == 13.2

    # Update with same value - state should remain the same
    await inject_message(victron_hub, "N/123/battery/0/Dc/0/Voltage", '{"value": 13.2}')
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.state) == 13.2


async def test_sensor(
    hass: HomeAssistant,
    init_integration,
) -> None:
    victron_hub, mock_config_entry = init_integration

    # Inject a sensor metric (battery current)
    await inject_message(victron_hub, "N/123/battery/0/Dc/0/Current", '{"value": 10.5}')
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    # Verify entity was created by checking entity registry
    entities = _metric_entities(hass, mock_config_entry)

    assert len(entities) == 1
    entity = entities[0]
    assert entity.translation_key == "battery_current"

    state = hass.states.get(entity.entity_id)
    assert state is not None
    assert state.state == "10.5"
    assert state.attributes["device_class"] == "current"
    assert state.attributes["friendly_name"] == "Battery DC bus current"
    assert state.attributes["state_class"] == SensorStateClass.MEASUREMENT
    assert state.attributes["unit_of_measurement"] == "A"


async def _inject_battery_values(victron_hub) -> None:
    await inject_message(victron_hub, "N/123/battery/0/Dc/0/Current", '{"value": 10.5}')
    await inject_message(victron_hub, "N/123/battery/0/Dc/0/Voltage", '{"value": 52.1}')
    await finalize_injection(victron_hub)


async def _reload_with_fresh_hub(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Reload the entry with a new mocked hub at a regular 30 s interval."""
    victron_hub = await create_mocked_hub(update_frequency_seconds=30)
    with patch("custom_components.victron_mqtt.hub.VictronVenusHub") as mock_hub_class:
        mock_hub_class.return_value = victron_hub
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await _inject_battery_values(victron_hub)
        await hass.async_block_till_done()


def _interval(hass: HomeAssistant, entity_id: str) -> int | None:
    entity = hass.data["entity_components"]["sensor"].get_entity(entity_id)
    assert entity is not None
    return entity._metric.update_interval_seconds


async def test_fast_lane_from_options_flow_survives_rename(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """A fast lane picked in the options flow applies after reload and survives a rename."""
    victron_hub, mock_config_entry = init_integration
    await _inject_battery_values(victron_hub)
    await hass.async_block_till_done()

    entities = {e.translation_key: e for e in _metric_entities(hass, mock_config_entry)}
    fast = entities["battery_current"]
    slow = entities["battery_voltage"]

    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    with (
        patch("custom_components.victron_mqtt.config_flow.validate_input", AsyncMock()),
        patch("custom_components.victron_mqtt.hub.VictronVenusHub") as mock_hub_class,
    ):
        mock_hub_class.return_value = await create_mocked_hub(
            update_frequency_seconds=30
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_HOST: mock_config_entry.data[CONF_HOST],
                CONF_PORT: mock_config_entry.data[CONF_PORT],
                CONF_SSL: False,
                CONF_SIMPLE_NAMING: mock_config_entry.data[CONF_SIMPLE_NAMING],
                CONF_ROOT_TOPIC_PREFIX: "N/",
                CONF_UPDATE_FREQUENCY_SECONDS: 30,
                CONF_FAST_ENTITIES: [fast.entity_id],
                CONF_FAST_UPDATE_FREQUENCY_SECONDS: 2,
            },
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Stored by registry ID, not by the (renamable) entity ID.
    assert mock_config_entry.data[CONF_FAST_ENTITIES] == [fast.id]

    await _reload_with_fresh_hub(hass, mock_config_entry)
    assert _interval(hass, fast.entity_id) == 2
    assert _interval(hass, slow.entity_id) == 30

    # Rename the selected entity: it keeps the fast lane, and the form shows the new ID.
    er.async_get(hass).async_update_entity(
        fast.entity_id, new_entity_id="sensor.renamed_fast_lane"
    )
    await _reload_with_fresh_hub(hass, mock_config_entry)
    assert _interval(hass, "sensor.renamed_fast_lane") == 2
    assert _interval(hass, slow.entity_id) == 30

    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    suggested = {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }
    assert suggested[CONF_FAST_ENTITIES] == ["sensor.renamed_fast_lane"]


async def test_fast_lane_rename_while_form_is_open_is_rejected(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """A selection that went stale while the form was open is rejected, not dropped."""
    victron_hub, mock_config_entry = init_integration
    await _inject_battery_values(victron_hub)
    await hass.async_block_till_done()
    fast = {e.translation_key: e for e in _metric_entities(hass, mock_config_entry)}[
        "battery_current"
    ]
    data_before = dict(mock_config_entry.data)

    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    er.async_get(hass).async_update_entity(
        fast.entity_id, new_entity_id="sensor.renamed_while_open"
    )
    with patch(
        "custom_components.victron_mqtt.config_flow.validate_input", AsyncMock()
    ) as mock_validate:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_HOST: mock_config_entry.data[CONF_HOST],
                CONF_PORT: mock_config_entry.data[CONF_PORT],
                CONF_SSL: False,
                CONF_SIMPLE_NAMING: mock_config_entry.data[CONF_SIMPLE_NAMING],
                CONF_ROOT_TOPIC_PREFIX: "N/",
                CONF_UPDATE_FREQUENCY_SECONDS: 30,
                CONF_FAST_ENTITIES: [fast.entity_id],
                CONF_FAST_UPDATE_FREQUENCY_SECONDS: 2,
            },
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_FAST_ENTITIES: "fast_entity_not_found"}
    assert mock_validate.call_count == 0
    assert dict(mock_config_entry.data) == data_before


async def test_fast_lane_only_shortens_the_interval(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """The fast lane never slows a metric down or throttles an unthrottled one."""
    victron_hub, mock_config_entry = init_integration
    await _inject_battery_values(victron_hub)
    await hass.async_block_till_done()

    entities = {e.translation_key: e for e in _metric_entities(hass, mock_config_entry)}
    fast = entities["battery_current"]
    entity = hass.data["entity_components"]["sensor"].get_entity(fast.entity_id)
    # Keep the running entity: the update listener would otherwise reload the entry.
    with patch("homeassistant.config_entries.ConfigEntries.async_reload"):
        hass.config_entries.async_update_entry(
            mock_config_entry,
            data={
                **mock_config_entry.data,
                CONF_FAST_ENTITIES: [fast.id],
                CONF_FAST_UPDATE_FREQUENCY_SECONDS: 2,
            },
        )
        await hass.async_block_till_done()

    entity._metric.update_interval_seconds = 30
    entity._apply_fast_lane()
    assert entity._metric.update_interval_seconds == 2
    entity._metric.update_interval_seconds = 1
    entity._apply_fast_lane()
    assert entity._metric.update_interval_seconds == 1
    entity._metric.update_interval_seconds = None
    entity._apply_fast_lane()
    assert entity._metric.update_interval_seconds is None


async def test_sensor_without_unit_does_not_crash(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test unitless EV sensors are created without native unit errors."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(
        victron_hub, "N/123/ev/40/LastEvContact", '{"value": 1780575127}'
    )
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    entities = _metric_entities(hass, mock_config_entry)
    assert len(entities) == 1

    state = hass.states.get(entities[0].entity_id)
    assert state is not None
    assert state.attributes.get("unit_of_measurement") is None


async def test_sensor_uses_registry_unit(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test sensor unit is available when the entity is registered."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(victron_hub, "N/123/battery/0/Dc/0/Current", '{"value": 10.5}')
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    assert len(entities) > 0

    entity = next(
        entry for entry in entities if entry.translation_key == "battery_current"
    )
    assert entity.unit_of_measurement == "A"


async def test_monetary_sensor_uses_ha_currency(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test EV session cost uses Home Assistant system currency."""
    victron_hub, mock_config_entry = init_integration
    hass.config.currency = "EUR"

    await inject_message(
        victron_hub, "N/123/evcharger/0/Session/Cost", '{"value": 1.23}'
    )
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    entities = _metric_entities(hass, mock_config_entry)
    assert len(entities) == 1
    assert entities[0].unit_of_measurement == "EUR"

    state = hass.states.get(entities[0].entity_id)
    assert state is not None
    assert state.attributes.get("unit_of_measurement") == "EUR"


async def test_native_unit_of_measurement_special_unit(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test special units like % are exposed as native units."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(victron_hub, "N/123/battery/0/Soc", '{"value": 85}')
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    entity = next(
        (entry for entry in entities if entry.unit_of_measurement == "%"), None
    )
    assert entity is not None

    state = hass.states.get(entity.entity_id)
    assert state is not None
    assert state.attributes["unit_of_measurement"] == "%"


async def test_sensor_complex(
    hass: HomeAssistant,
    init_integration,
) -> None:
    victron_hub, mock_config_entry = init_integration

    # Inject the MQTT message
    await inject_message(
        victron_hub,
        "N/123/settings/0/Settings/CGwacs/BatteryLife/Schedule/Charge/2/Day",
        '{"value": -7}',
    )
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    # Verify entity was created by checking entity registry
    entities = _metric_entities(hass, mock_config_entry)

    assert len(entities) == 2
    day_entity_id = "select.victron_venus_ess_batterylife_schedule_charge_2_days"
    enabled_entity_id = "switch.victron_venus_ess_batterylife_schedule_charge_2_enabled"

    day_entity = next(
        entity for entity in entities if entity.entity_id == day_entity_id
    )
    enabled_entity = next(
        entity for entity in entities if entity.entity_id == enabled_entity_id
    )

    assert day_entity.capabilities is not None
    assert day_entity.capabilities["options"] == [
        "disabled_sunday",
        "disabled_weekend",
        "disabled_weekdays",
        "disabled_every_day",
        "disabled_saturday",
        "disabled_friday",
        "disabled_thursday",
        "disabled_wednesday",
        "disabled_tuesday",
        "disabled_monday",
        "sunday",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "every_day",
        "weekdays",
        "weekends",
    ]
    assert day_entity.original_name == "ESS BatteryLife schedule charge 2 days"
    assert enabled_entity.capabilities is None
    assert enabled_entity.original_name == "ESS BatteryLife schedule charge 2 enabled"


async def test_binary_sensor(
    hass: HomeAssistant,
    init_integration,
) -> None:
    victron_hub, mock_config_entry = init_integration

    # Inject a binary sensor metric (evcharger connected state)
    await inject_message(victron_hub, "N/123/evcharger/0/Connected", '{"value": 1}')
    await finalize_injection(victron_hub)

    # Verify entity was created by checking entity registry
    entities = _metric_entities(hass, mock_config_entry)

    assert len(entities) == 1
    entity = entities[0]
    assert entity.translation_key == "evcharger_connected"

    state = hass.states.get(entity.entity_id)
    assert state is not None
    assert state.state == "on"


async def test_number(
    hass: HomeAssistant,
    init_integration,
) -> None:
    victron_hub, mock_config_entry = init_integration

    # Inject a number metric (evcharger set current)
    await inject_message(victron_hub, "N/123/evcharger/0/SetCurrent", '{"value": 16.0}')
    await finalize_injection(victron_hub)

    # Verify entity was created by checking entity registry
    entities = _metric_entities(hass, mock_config_entry)

    assert len(entities) == 1
    entity = entities[0]

    state = hass.states.get(entity.entity_id)
    assert state is not None
    assert state.state == "16"
    assert state.attributes["device_class"] == "current"
    assert (
        state.attributes["friendly_name"]
        == "EV charging station Charge current setpoint"
    )
    assert state.attributes["max"] == 32
    assert state.attributes["min"] == 0
    assert state.attributes["mode"] == NumberMode.AUTO
    assert state.attributes["step"] == 1
    assert state.attributes["unit_of_measurement"] == "A"


async def test_select(
    hass: HomeAssistant,
    init_integration,
) -> None:
    victron_hub, mock_config_entry = init_integration

    # Inject a select metric (evcharger mode) - use numeric enum value
    await inject_message(victron_hub, "N/123/evcharger/0/Mode", '{"value": 1}')
    await finalize_injection(victron_hub)

    entities = _metric_entities(hass, mock_config_entry)

    assert len(entities) == 1
    entity = entities[0]
    assert entity.translation_key == "evcharger_mode"
    assert entity.capabilities is not None
    assert entity.capabilities["options"] == ["manual", "auto", "scheduled_charge"]


async def test_select_main_topic(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test select entity with main_topic=True still gets translation_key."""
    victron_hub, mock_config_entry = init_integration

    # Inject a select metric where main_topic=True (vebus inverter mode)
    await inject_message(victron_hub, "N/123/vebus/289/Mode", '{"value": 3}')
    await finalize_injection(victron_hub)

    entities = _metric_entities(hass, mock_config_entry)

    assert len(entities) == 1
    entity = entities[0]
    assert entity.translation_key == "vebus_inverter_mode"
    assert entity.capabilities is not None
    assert entity.capabilities["options"] == [
        "charger_only",
        "inverter_only",
        "on",
        "off",
    ]
    assert entity.original_name is None


async def test_button(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test the reboot button is registered as a disabled diagnostic entity."""
    victron_hub, mock_config_entry = init_integration

    # Inject a button metric (platform device reboot) - GenericOnOff enum value
    await inject_message(victron_hub, "N/123/platform/0/Device/Reboot", '{"value": 1}')
    await finalize_injection(victron_hub)

    # Verify entity was created by checking entity registry
    entities = _metric_entities(hass, mock_config_entry)

    assert len(entities) == 1
    entity = entities[0]
    assert entity.translation_key == "platform_device_reboot"
    assert entity.original_name == "Device reboot"
    assert entity.entity_category is EntityCategory.DIAGNOSTIC
    assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(entity.entity_id) is None
    assert hass.data["entity_components"]["button"].get_entity(entity.entity_id) is None


async def test_switch(
    hass: HomeAssistant,
    init_integration,
) -> None:
    victron_hub, mock_config_entry = init_integration

    # Inject a switch metric (generator manual start - writable)
    await inject_message(victron_hub, "N/123/generator/0/ManualStart", '{"value": 0}')
    await finalize_injection(victron_hub)

    # Verify entity was created by checking entity registry
    entities = _metric_entities(hass, mock_config_entry)

    assert len(entities) == 1
    entity = entities[0]
    assert entity.translation_key == "generator_manual_start"
    assert entity.original_name == "Manual start"


async def test_time(
    hass: HomeAssistant,
    init_integration,
) -> None:
    victron_hub, mock_config_entry = init_integration

    # Inject a time metric (schedule charge start time in minutes 0-86400)
    await inject_message(
        victron_hub,
        "N/123/settings/0/Settings/CGwacs/BatteryLife/Schedule/Charge/0/Start",
        '{"value": 1380}',
    )
    await finalize_injection(victron_hub)

    # Verify entity was created by checking entity registry
    entities = _metric_entities(hass, mock_config_entry)

    assert len(entities) == 1
    entity = entities[0]
    assert entity.translation_key == "system_ess_schedule_charge_slot_start"
    assert entity.original_name == "ESS BatteryLife schedule charge 0 start"

    state = hass.states.get(entity.entity_id)
    assert state is not None
    assert state.state == "00:23:00"


async def test_device_tracker(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test device tracker entity creation from GPS location."""
    victron_hub, mock_config_entry = init_integration

    # Inject all GPS metrics required by the gps_location formula
    await inject_message(
        victron_hub, "N/123/gps/0/Position/Latitude", '{"value": 52.3676}'
    )
    await inject_message(
        victron_hub, "N/123/gps/0/Position/Longitude", '{"value": 4.9041}'
    )
    await inject_message(victron_hub, "N/123/gps/0/Fix", '{"value": 1}')
    await inject_message(victron_hub, "N/123/gps/0/Altitude", '{"value": 10.0}')
    await inject_message(victron_hub, "N/123/gps/0/Course", '{"value": 0.0}')
    await inject_message(victron_hub, "N/123/gps/0/Speed", '{"value": 0.0}')
    await finalize_injection(victron_hub)

    # Verify entity was created by checking entity registry
    entities = _metric_entities(hass, mock_config_entry)

    assert len(entities) == 1
    entity = entities[0]
    assert entity.translation_key == "gps_location"

    state = hass.states.get(entity.entity_id)
    assert state is not None
    assert float(state.attributes["latitude"]) == 52.3676
    assert float(state.attributes["longitude"]) == 4.9041


async def test_device_tracker_update(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test device tracker state updates via MQTT (_on_update_cb)."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(
        victron_hub, "N/123/gps/0/Position/Latitude", '{"value": 52.3676}'
    )
    await inject_message(
        victron_hub, "N/123/gps/0/Position/Longitude", '{"value": 4.9041}'
    )
    await inject_message(victron_hub, "N/123/gps/0/Fix", '{"value": 1}')
    await inject_message(victron_hub, "N/123/gps/0/Altitude", '{"value": 10.0}')
    await inject_message(victron_hub, "N/123/gps/0/Course", '{"value": 0.0}')
    await inject_message(victron_hub, "N/123/gps/0/Speed", '{"value": 0.0}')
    await finalize_injection(victron_hub, disconnect=False)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    tracker_entities = [e for e in entities if "device_tracker." in e.entity_id]
    assert len(tracker_entities) > 0
    entity_id = tracker_entities[0].entity_id

    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.attributes["latitude"]) == 52.3676
    assert float(state.attributes["longitude"]) == 4.9041

    # Update via MQTT - triggers _on_update_cb with new coordinates
    await inject_message(
        victron_hub, "N/123/gps/0/Position/Latitude", '{"value": 48.8566}'
    )
    await inject_message(
        victron_hub, "N/123/gps/0/Position/Longitude", '{"value": 2.3522}'
    )
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.attributes["latitude"]) == 48.8566
    assert float(state.attributes["longitude"]) == 2.3522


@pytest.mark.parametrize(
    ("source", "watts", "entity"),
    [
        ("Battery", 3600, "dc_battery_charge_energy"),
        ("Battery", -3600, "dc_battery_discharge_energy"),
        ("Pv", 3600, "pv_energy"),
    ],
)
async def test_calculated_energy_restart(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    tmp_path: Path,
    source: str,
    watts: int,
    entity: str,
) -> None:
    """Only the checkpoint carries the calculated total across a restart."""
    hass.config.config_dir = str(tmp_path)
    mock_config_entry.add_to_hass(hass)
    entry_id = mock_config_entry.entry_id
    checkpoint = tmp_path / DOMAIN / f"{entry_id}.json"
    entity_id = f"sensor.victron_venus_{entity}"
    topic = f"N/123/system/0/Dc/{source}/Power"
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(entity_id, "1000.0"),
                {"native_value": 1000.0, "native_unit_of_measurement": "kWh"},
            )
        ],
    )

    # First startup after upgrade, then a fresh hub after an hour offline.
    for start, expected in ((0, 0.0), (3600, 0.015)):
        hub = await create_mocked_hub(checkpoint_path=str(checkpoint))
        with patch(
            "custom_components.victron_mqtt.hub.VictronVenusHub", return_value=hub
        ) as constructor:
            assert await hass.config_entries.async_setup(entry_id)
        assert constructor.call_args.kwargs["checkpoint_path"] == str(checkpoint)
        with patch(
            "custom_components.victron_mqtt._vendor.victron_mqtt.formula_common.time"
        ) as clock:
            clock.monotonic.return_value = start
            await inject_message(hub, topic, f'{{"value": {watts}}}')
            await finalize_injection(hub, disconnect=False)
            await hass.async_block_till_done()
            state = hass.states.get(entity_id)
            assert state is not None
            assert float(state.state) == expected

            clock.monotonic.return_value = start + 15
            await inject_message(hub, topic, f'{{"value": {2 * watts}}}')
            await hass.async_block_till_done()
            state = hass.states.get(entity_id)
            assert state is not None
            assert float(state.state) == expected + 0.015
        assert await hass.config_entries.async_unload(entry_id)


async def test_button_press(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test pressing an enabled button entity calls set on the metric."""
    victron_hub, mock_config_entry = init_integration

    with patch(
        "custom_components.victron_mqtt.button.VictronButton.entity_registry_enabled_default",
        new_callable=PropertyMock,
        return_value=True,
    ):
        await inject_message(
            victron_hub, "N/123/platform/0/Device/Reboot", '{"value": 1}'
        )
        await finalize_injection(victron_hub)
        await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    button_entities = [e for e in entities if "button." in e.entity_id]
    assert len(button_entities) == 1
    assert button_entities[0].disabled_by is None
    entity_id = button_entities[0].entity_id

    # Get the entity object to spy on _metric.set
    entity = hass.data["entity_components"]["button"].get_entity(entity_id)
    assert entity is not None
    with patch.object(entity._metric, "set", wraps=entity._metric.set) as mock_set:
        # Press the button
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id}, blocking=True
        )
        await hass.async_block_till_done()
        mock_set.assert_called_once_with("on")


async def test_switch_turn_on_off(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test turning a switch on and off."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(victron_hub, "N/123/generator/0/ManualStart", '{"value": 0}')
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    switch_entities = [e for e in entities if "switch." in e.entity_id]
    assert len(switch_entities) > 0
    entity_id = switch_entities[0].entity_id

    # Get the entity object to spy on _metric.set
    entity = hass.data["entity_components"]["switch"].get_entity(entity_id)
    assert entity is not None
    with patch.object(entity._metric, "set", wraps=entity._metric.set) as mock_set:
        # Turn on
        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": entity_id}, blocking=True
        )
        await hass.async_block_till_done()
        mock_set.assert_called_once_with("on")

        mock_set.reset_mock()

        # Turn off
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": entity_id}, blocking=True
        )
        await hass.async_block_till_done()
        mock_set.assert_called_once_with("off")


async def test_select_option(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test selecting an option on a select entity."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(victron_hub, "N/123/evcharger/0/Mode", '{"value": 1}')
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    select_entities = [e for e in entities if "select." in e.entity_id]
    assert len(select_entities) > 0
    entity_id = select_entities[0].entity_id

    state = hass.states.get(entity_id)
    assert state is not None

    # Select a valid option
    options = state.attributes.get("options", [])
    assert len(options) > 0

    # Get the entity object to spy on _metric.set
    entity = hass.data["entity_components"]["select"].get_entity(entity_id)
    assert entity is not None
    with patch.object(entity._metric, "set", wraps=entity._metric.set) as mock_set:
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": entity_id, "option": options[0]},
            blocking=True,
        )
        await hass.async_block_till_done()
        mock_set.assert_called_once_with(options[0])


async def test_number_set_value(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test setting a value on a number entity."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(victron_hub, "N/123/evcharger/0/SetCurrent", '{"value": 16.0}')
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    number_entities = [e for e in entities if "number." in e.entity_id]
    assert len(number_entities) > 0
    entity_id = number_entities[0].entity_id

    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.state) == 16.0

    # Update the value via MQTT
    await inject_message(victron_hub, "N/123/evcharger/0/SetCurrent", '{"value": 20.0}')
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.state) == 20.0

    # Set value via service
    entity = hass.data["entity_components"]["number"].get_entity(entity_id)
    assert entity is not None
    with patch.object(entity._metric, "set", wraps=entity._metric.set) as mock_set:
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": entity_id, "value": 10.0},
            blocking=True,
        )
        await hass.async_block_till_done()
        mock_set.assert_called_once_with(10.0)


async def test_time_set_value(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test setting a time value and verifying time conversion."""
    victron_hub, mock_config_entry = init_integration

    # 1380 minutes = 23:00
    await inject_message(
        victron_hub,
        "N/123/settings/0/Settings/CGwacs/BatteryLife/Schedule/Charge/0/Start",
        '{"value": 1380}',
    )
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    time_entities = [e for e in entities if "time." in e.entity_id]
    assert len(time_entities) > 0
    entity_id = time_entities[0].entity_id

    state = hass.states.get(entity_id)
    assert state is not None

    # Update value via MQTT (triggers _on_update_cb)
    await inject_message(
        victron_hub,
        "N/123/settings/0/Settings/CGwacs/BatteryLife/Schedule/Charge/0/Start",
        '{"value": 480}',
    )
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state is not None

    # Set value via service (triggers set_value)
    entity = hass.data["entity_components"]["time"].get_entity(entity_id)
    assert entity is not None
    with patch.object(entity._metric, "set", wraps=entity._metric.set) as mock_set:
        await hass.services.async_call(
            "time",
            "set_value",
            {"entity_id": entity_id, "time": "12:30:00"},
            blocking=True,
        )
        await hass.async_block_till_done()
        mock_set.assert_called_once_with(750)  # 12*60 + 30 = 750 minutes


async def test_hub_auth_error(hass: HomeAssistant, mock_config_entry) -> None:
    """Test hub start with authentication error raises ConfigEntryAuthFailed."""
    mock_config_entry.add_to_hass(hass)

    with patch(
        "custom_components.victron_mqtt.hub.VictronVenusHub.connect",
        side_effect=AuthenticationError("Auth failed"),
    ):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

        # Auth failures put the entry in SETUP_ERROR state
        assert mock_config_entry.state == ConfigEntryState.SETUP_ERROR


async def test_publish_service(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test the publish service calls hub.publish."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(victron_hub, "N/123/battery/0/Dc/0/Voltage", '{"value": 12.6}')
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    # Get the Hub to spy on publish
    hub = mock_config_entry.runtime_data
    with patch.object(hub, "publish", wraps=hub.publish) as mock_publish:
        await hass.services.async_call(
            DOMAIN,
            "publish",
            {
                "metric_id": "generator_service_counter_reset",
                "device_id": "261",
                "value": "1",
            },
            blocking=True,
        )
        await hass.async_block_till_done()
        mock_publish.assert_called_once_with(
            "generator_service_counter_reset", "261", "1"
        )


async def test_publish_service_missing_fields(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test the publish service raises errors for missing fields."""
    from homeassistant.exceptions import HomeAssistantError

    victron_hub, mock_config_entry = init_integration

    await inject_message(victron_hub, "N/123/battery/0/Dc/0/Voltage", '{"value": 12.6}')
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    # Missing metric_id
    with pytest.raises(HomeAssistantError, match="metric_id is required"):
        await hass.services.async_call(
            DOMAIN,
            "publish",
            {"device_id": "261", "value": "1"},
            blocking=True,
        )

    # Missing device_id
    with pytest.raises(HomeAssistantError, match="device_id is required"):
        await hass.services.async_call(
            DOMAIN,
            "publish",
            {"metric_id": "test_metric", "value": "1"},
            blocking=True,
        )


async def test_binary_sensor_update(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test binary sensor state updates via MQTT (_on_update_cb)."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(victron_hub, "N/123/evcharger/0/Connected", '{"value": 1}')
    await finalize_injection(victron_hub, disconnect=False)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    binary_entities = [e for e in entities if "binary_sensor." in e.entity_id]
    assert len(binary_entities) > 0
    entity_id = binary_entities[0].entity_id

    # Update via MQTT - triggers _on_update_cb
    await inject_message(victron_hub, "N/123/evcharger/0/Connected", '{"value": 0}')
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None


async def test_enum_sensor(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test enum sensor creation and update (covers enum options and VictronEnum normalization)."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(
        victron_hub, "N/123/system/0/SystemState/State", '{"value": 1}'
    )
    await finalize_injection(victron_hub, disconnect=False)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    # Find the system state entity (enum sensor)
    state_entities = [e for e in entities if "state" in e.entity_id.lower()]
    assert len(state_entities) > 0
    entity_id = state_entities[0].entity_id

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes.get("options") is not None

    # Update via MQTT to trigger _on_update_cb with VictronEnum
    await inject_message(
        victron_hub, "N/123/system/0/SystemState/State", '{"value": 3}'
    )
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None


async def test_number_update_cb(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test number entity state updates via MQTT (_on_update_cb)."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(victron_hub, "N/123/evcharger/0/SetCurrent", '{"value": 16.0}')
    await finalize_injection(victron_hub, disconnect=False)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    number_entities = [e for e in entities if "number." in e.entity_id]
    assert len(number_entities) > 0
    entity_id = number_entities[0].entity_id

    # Update via MQTT
    await inject_message(victron_hub, "N/123/evcharger/0/SetCurrent", '{"value": 32.0}')
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.state) == 32.0


async def test_nullable_number_remains_available_with_null_value(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test nullable MQTT null and source unavailability remain distinct."""
    victron_hub, mock_config_entry = init_integration
    topic = "N/123/hub4/0/Overrides/MaxChargePower"

    await inject_message(victron_hub, topic, '{"value": 1200.0}')
    await finalize_injection(victron_hub, disconnect=False)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entity = next(
        entity
        for entity in er.async_entries_for_config_entry(
            entity_registry, mock_config_entry.entry_id
        )
        if entity.translation_key == "hub4_max_charge_power"
    )
    state = hass.states.get(entity.entity_id)
    assert state is not None
    assert state.state == "1200.0"

    await inject_message(victron_hub, topic, '{"value": null}')
    await hass.async_block_till_done()

    state = hass.states.get(entity.entity_id)
    assert state is not None
    assert state.state == STATE_UNKNOWN

    metric = victron_hub.devices["hub4_0"].get_metric("hub4_max_charge_power")
    assert metric is not None
    metric._keepalive(force_invalidate=True, log_debug=MagicMock())
    await hass.async_block_till_done()

    state = hass.states.get(entity.entity_id)
    assert state is not None
    assert state.state == STATE_UNAVAILABLE


async def test_select_update_cb(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test select entity state updates via MQTT (_on_update_cb and _map_value_to_state)."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(victron_hub, "N/123/evcharger/0/Mode", '{"value": 1}')
    await finalize_injection(victron_hub, disconnect=False)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    select_entities = [e for e in entities if "select." in e.entity_id]
    assert len(select_entities) > 0
    entity_id = select_entities[0].entity_id

    state = hass.states.get(entity_id)
    assert state is not None

    # Update via MQTT to trigger _on_update_cb
    await inject_message(victron_hub, "N/123/evcharger/0/Mode", '{"value": 0}')
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None


async def test_number_with_step(
    hass: HomeAssistant,
    init_integration,
) -> None:
    """Test number entity with step attribute from metric."""
    victron_hub, mock_config_entry = init_integration

    await inject_message(
        victron_hub,
        "N/123/settings/0/Settings/SystemSetup/MaxChargeVoltage",
        '{"value": 57.6}',
    )
    await finalize_injection(victron_hub)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(
        entity_registry, mock_config_entry.entry_id
    )
    number_entities = [e for e in entities if "number." in e.entity_id]
    assert len(number_entities) > 0
    entity_id = number_entities[0].entity_id

    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.state) == 57.6
    assert state.attributes.get("step") == 0.1
