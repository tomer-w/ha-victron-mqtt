"""Test the victron GX config flow."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_SSDP, SOURCE_USER
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SSL,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.ssdp import SsdpServiceInfo
from pytest_homeassistant.common import MockConfigEntry

from custom_components.victron_mqtt._vendor.victron_mqtt import (
    AuthenticationError,
    CannotConnectError,
    OperationMode,
)
from custom_components.victron_mqtt._vendor.victron_mqtt.pairing import (
    PairingError,
    PairingToken,
)
from custom_components.victron_mqtt.config_flow import DEFAULT_SSL_PORT
from custom_components.victron_mqtt.const import (
    CONF_EXCLUDED_DEVICES,
    CONF_FAST_ENTITIES,
    CONF_FAST_UPDATE_FREQUENCY_SECONDS,
    CONF_INSTALLATION_ID,
    CONF_OPERATION_MODE,
    CONF_ROOT_TOPIC_PREFIX,
    CONF_SIMPLE_NAMING,
    CONF_UPDATE_FREQUENCY_MODE,
    CONF_UPDATE_FREQUENCY_SECONDS,
    DEFAULT_FAST_UPDATE_FREQUENCY_SECONDS,
    DEFAULT_PORT,
    DEFAULT_SIMPLE_NAMING,
    DEFAULT_UPDATE_FREQUENCY_SECONDS,
    DOMAIN,
    UPDATE_FREQUENCY_MODE_AUTO,
    UPDATE_FREQUENCY_MODE_MANUAL,
)

pytestmark = pytest.mark.usefixtures("mock_setup_entry", "enable_custom_integrations")
MOCK_INSTALLATION_ID = "d41243d9b9c6"
MOCK_SERIAL = "HQ2234ABCDE"
MOCK_MODEL = "Cerbo GX"
MOCK_FRIENDLY_NAME = "Venus GX"
MOCK_HOST = "192.168.1.100"


@pytest.fixture
def mock_victron_hub():
    """Mock the Victron Hub."""
    with patch(
        "custom_components.victron_mqtt.config_flow.VictronVenusHub"
    ) as mock_hub:
        hub_instance = MagicMock()
        hub_instance.connect = AsyncMock()
        hub_instance.installation_id = MOCK_INSTALLATION_ID
        mock_hub.return_value = hub_instance
        yield mock_hub


@pytest.mark.usefixtures("mock_victron_hub")
async def test_user_flow_full_config(hass: HomeAssistant) -> None:
    """Test the full user flow with all configuration options."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_OPERATION_MODE: OperationMode.FULL.value,
            CONF_USERNAME: "test-username",
            CONF_PASSWORD: "test-password",
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: True,
            CONF_ROOT_TOPIC_PREFIX: "N/test",
            CONF_UPDATE_FREQUENCY_MODE: UPDATE_FREQUENCY_MODE_MANUAL,
            CONF_UPDATE_FREQUENCY_SECONDS: 60,
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert (
        result["title"]
        == f"Victron OS {MOCK_INSTALLATION_ID} ({MOCK_HOST}:{DEFAULT_PORT})"
    )
    assert result["data"] == {
        CONF_HOST: MOCK_HOST,
        CONF_PORT: DEFAULT_PORT,
        CONF_OPERATION_MODE: OperationMode.FULL.value,
        CONF_USERNAME: "test-username",
        CONF_PASSWORD: "test-password",
        CONF_SSL: False,
        CONF_SIMPLE_NAMING: True,
        CONF_ROOT_TOPIC_PREFIX: "N/test",
        CONF_UPDATE_FREQUENCY_MODE: UPDATE_FREQUENCY_MODE_MANUAL,
        CONF_UPDATE_FREQUENCY_SECONDS: 60,
        CONF_EXCLUDED_DEVICES: [],
        CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
    }


@pytest.mark.usefixtures("mock_victron_hub")
async def test_user_flow_minimal_config(hass: HomeAssistant) -> None:
    """Test the user flow with minimal configuration."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert (
        result["title"]
        == f"Victron OS {MOCK_INSTALLATION_ID} ({MOCK_HOST}:{DEFAULT_PORT})"
    )
    assert result["data"] == {
        CONF_HOST: MOCK_HOST,
        CONF_PORT: DEFAULT_PORT,
        CONF_SSL: False,
        CONF_SIMPLE_NAMING: False,
        CONF_UPDATE_FREQUENCY_MODE: UPDATE_FREQUENCY_MODE_AUTO,
        CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        CONF_OPERATION_MODE: OperationMode.FULL.value,
        CONF_EXCLUDED_DEVICES: [],
        CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
    }


async def test_user_flow_cannot_connect(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test we handle cannot connect error."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    mock_victron_hub.return_value.connect.side_effect = CannotConnectError

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_user_flow_unknown_error(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test we handle unknown errors."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    mock_victron_hub.return_value.connect.side_effect = Exception("Unexpected error")

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}

    # Recover from error
    mock_victron_hub.return_value.connect.side_effect = None
    mock_victron_hub.return_value.installation_id = MOCK_INSTALLATION_ID

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.usefixtures("mock_victron_hub")
async def test_user_flow_already_configured(hass: HomeAssistant) -> None:
    """Test configuration flow aborts when device is already configured."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
        },
    )
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.usefixtures("mock_victron_hub")
async def test_ssdp_flow_success(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test SSDP discovery flow with successful connection."""
    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_confirm"
    mock_victron_hub.return_value.connect.assert_not_awaited()

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == MOCK_FRIENDLY_NAME
    assert result["data"] == {
        CONF_HOST: MOCK_HOST,
        CONF_PORT: DEFAULT_SSL_PORT,
        CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
        CONF_SSL: True,
        CONF_SIMPLE_NAMING: DEFAULT_SIMPLE_NAMING,
    }


async def test_ssdp_flow_cannot_connect(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test SSDP confirmation aborts when connection fails."""
    mock_victron_hub.return_value.connect.side_effect = CannotConnectError

    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


@pytest.mark.usefixtures("mock_victron_hub")
async def test_ssdp_flow_already_configured(hass: HomeAssistant) -> None:
    """Test SSDP discovery flow aborts when device is already configured."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
        },
    )
    mock_config_entry.add_to_hass(hass)

    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.usefixtures("mock_victron_hub")
async def test_options_flow_without_entities_keeps_fast_lane(
    hass: HomeAssistant,
) -> None:
    """Before an entry has entities, the fast lane picker is hidden and the saved choice stays."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
            CONF_FAST_ENTITIES: ["saved-registry-id"],
        },
    )
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert CONF_FAST_ENTITIES not in {str(key) for key in result["data_schema"].schema}

    with patch("homeassistant.config_entries.ConfigEntries.async_reload"):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_HOST: MOCK_HOST,
                CONF_PORT: DEFAULT_PORT,
                CONF_SSL: False,
                CONF_SIMPLE_NAMING: False,
                CONF_UPDATE_FREQUENCY_MODE: UPDATE_FREQUENCY_MODE_MANUAL,
                CONF_UPDATE_FREQUENCY_SECONDS: 30,
            },
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_config_entry.data[CONF_FAST_ENTITIES] == ["saved-registry-id"]


@pytest.mark.usefixtures("mock_victron_hub")
async def test_options_flow_success(hass: HomeAssistant) -> None:
    """Test options flow allows updating configuration."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_reload"
    ) as mock_reload:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_HOST: "192.168.1.200",
                CONF_PORT: 1883,
                CONF_USERNAME: "new-user",
                CONF_PASSWORD: "new-pass",
                CONF_SSL: True,
                CONF_SIMPLE_NAMING: True,
                CONF_ROOT_TOPIC_PREFIX: "N/updated",
                CONF_UPDATE_FREQUENCY_MODE: UPDATE_FREQUENCY_MODE_MANUAL,
                CONF_UPDATE_FREQUENCY_SECONDS: 45,
            },
        )

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert mock_config_entry.data == {
            CONF_HOST: "192.168.1.200",
            CONF_PORT: 1883,
            CONF_USERNAME: "new-user",
            CONF_PASSWORD: "new-pass",
            CONF_SSL: True,
            CONF_SIMPLE_NAMING: True,
            CONF_ROOT_TOPIC_PREFIX: "N/updated",
            CONF_UPDATE_FREQUENCY_MODE: UPDATE_FREQUENCY_MODE_MANUAL,
            CONF_UPDATE_FREQUENCY_SECONDS: 45,
            CONF_OPERATION_MODE: OperationMode.FULL.value,
            CONF_EXCLUDED_DEVICES: [],
            CONF_FAST_ENTITIES: [],
            CONF_FAST_UPDATE_FREQUENCY_SECONDS: DEFAULT_FAST_UPDATE_FREQUENCY_SECONDS,
        }
        assert len(mock_reload.mock_calls) == 1


async def test_options_flow_cannot_connect(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test options flow handles connection errors."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)

    mock_victron_hub.return_value.connect.side_effect = CannotConnectError

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_HOST: "192.168.1.200",
            CONF_PORT: 1883,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.usefixtures("mock_victron_hub")
async def test_reauth_flow_success(hass: HomeAssistant) -> None:
    """Test successful reauthentication flow."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_USERNAME: "old-username",
            CONF_PASSWORD: "old-password",
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_UPDATE_FREQUENCY_SECONDS: 42,
        },
    )
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": mock_config_entry.entry_id},
        data=mock_config_entry.data,
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_USERNAME: "new-username",
            CONF_PASSWORD: "new-password",
        },
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.data[CONF_USERNAME] == "new-username"
    assert mock_config_entry.data[CONF_PASSWORD] == "new-password"
    assert mock_config_entry.data[CONF_UPDATE_FREQUENCY_SECONDS] == 42


async def test_reauth_flow_cannot_connect(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test reauthentication flow handles connection errors."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_USERNAME: "old-username",
            CONF_PASSWORD: "old-password",
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": mock_config_entry.entry_id},
        data=mock_config_entry.data,
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    mock_victron_hub.return_value.connect.side_effect = CannotConnectError

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_USERNAME: "new-username",
            CONF_PASSWORD: "new-password",
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}

    # Test recovery from error
    mock_victron_hub.return_value.connect.side_effect = None
    mock_victron_hub.return_value.installation_id = MOCK_INSTALLATION_ID

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_USERNAME: "new-username",
            CONF_PASSWORD: "new-password",
        },
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"


async def test_reauth_flow_unknown_error(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test reauthentication flow handles unknown errors."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_USERNAME: "old-username",
            CONF_PASSWORD: "old-password",
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": mock_config_entry.entry_id},
        data=mock_config_entry.data,
    )

    mock_victron_hub.return_value.connect.side_effect = Exception("Test error")

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_USERNAME: "new-username",
            CONF_PASSWORD: "new-password",
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}


async def test_reauth_flow_invalid_auth(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test reauthentication flow handles authentication errors."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_USERNAME: "old-username",
            CONF_PASSWORD: "old-password",
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": mock_config_entry.entry_id},
        data=mock_config_entry.data,
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    mock_victron_hub.return_value.connect.side_effect = AuthenticationError(
        "Invalid credentials"
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_USERNAME: "new-username",
            CONF_PASSWORD: "wrong-password",
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}

    # Test recovery with correct credentials
    mock_victron_hub.return_value.connect.side_effect = None
    mock_victron_hub.return_value.installation_id = MOCK_INSTALLATION_ID

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_USERNAME: "new-username",
            CONF_PASSWORD: "correct-password",
        },
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"


async def test_user_flow_auth_error(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test the user flow handles authentication errors."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    mock_victron_hub.return_value.connect.side_effect = AuthenticationError(
        "Invalid credentials"
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_ssdp_flow_auth_error(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test SSDP confirmation routes to auth step on authentication error."""
    mock_victron_hub.return_value.connect.side_effect = AuthenticationError(
        "Invalid credentials"
    )

    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_auth"


async def test_ssdp_auth_ssl_uses_ssl_port(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test SSDP auth flow uses SSL default port when SSL is enabled."""
    mock_victron_hub.return_value.connect.side_effect = AuthenticationError(
        "Authentication required"
    )

    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_auth"

    mock_victron_hub.return_value.connect.side_effect = None
    mock_victron_hub.return_value.installation_id = MOCK_INSTALLATION_ID

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_PASSWORD: "test-password",
            CONF_SSL: True,
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == MOCK_FRIENDLY_NAME
    assert result["data"] == {
        CONF_HOST: MOCK_HOST,
        CONF_PORT: DEFAULT_SSL_PORT,
        CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
        CONF_USERNAME: "remoteconsole",
        CONF_PASSWORD: "test-password",
        CONF_SSL: True,
        CONF_SIMPLE_NAMING: DEFAULT_SIMPLE_NAMING,
    }


async def test_options_flow_auth_error(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test options flow handles authentication errors."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)

    mock_victron_hub.return_value.connect.side_effect = AuthenticationError(
        "Invalid credentials"
    )

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_HOST: "192.168.1.200",
            CONF_PORT: 1883,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_migration_v1_to_v2_without_simple_naming(hass: HomeAssistant) -> None:
    """Test migration from v1 to v2 adds simple_naming=False when missing."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        version=1,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )
    mock_config_entry.add_to_hass(hass)

    from custom_components.victron_mqtt import async_migrate_entry

    result = await async_migrate_entry(hass, mock_config_entry)
    assert result is True
    assert mock_config_entry.data[CONF_SIMPLE_NAMING] is False
    assert (
        mock_config_entry.data[CONF_UPDATE_FREQUENCY_MODE] == UPDATE_FREQUENCY_MODE_AUTO
    )
    assert mock_config_entry.version == 3


async def test_migration_v1_to_v2_with_simple_naming_true(hass: HomeAssistant) -> None:
    """Test migration from v1 to v2 preserves existing simple_naming=True."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        version=1,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: True,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )
    mock_config_entry.add_to_hass(hass)

    from custom_components.victron_mqtt import async_migrate_entry

    result = await async_migrate_entry(hass, mock_config_entry)
    assert result is True
    assert mock_config_entry.data[CONF_SIMPLE_NAMING] is True
    assert (
        mock_config_entry.data[CONF_UPDATE_FREQUENCY_MODE] == UPDATE_FREQUENCY_MODE_AUTO
    )
    assert mock_config_entry.version == 3


async def test_migration_v1_to_v2_with_simple_naming_false(hass: HomeAssistant) -> None:
    """Test migration from v1 to v2 preserves existing simple_naming=False."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        version=1,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )
    mock_config_entry.add_to_hass(hass)

    from custom_components.victron_mqtt import async_migrate_entry

    result = await async_migrate_entry(hass, mock_config_entry)
    assert result is True
    assert mock_config_entry.data[CONF_SIMPLE_NAMING] is False
    assert (
        mock_config_entry.data[CONF_UPDATE_FREQUENCY_MODE] == UPDATE_FREQUENCY_MODE_AUTO
    )
    assert mock_config_entry.version == 3


async def test_migration_v2_to_v3_custom_frequency_becomes_manual(
    hass: HomeAssistant,
) -> None:
    """Test v2->v3 migration marks a non-default interval as manual mode."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        version=2,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: 45,
        },
    )
    mock_config_entry.add_to_hass(hass)

    from custom_components.victron_mqtt import async_migrate_entry

    result = await async_migrate_entry(hass, mock_config_entry)
    assert result is True
    assert (
        mock_config_entry.data[CONF_UPDATE_FREQUENCY_MODE]
        == UPDATE_FREQUENCY_MODE_MANUAL
    )
    assert mock_config_entry.data[CONF_UPDATE_FREQUENCY_SECONDS] == 45
    assert mock_config_entry.version == 3


async def test_migration_v2_to_v3_default_frequency_becomes_auto(
    hass: HomeAssistant,
) -> None:
    """Test v2->v3 migration moves the old default interval to auto mode."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        version=2,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
            CONF_UPDATE_FREQUENCY_SECONDS: DEFAULT_UPDATE_FREQUENCY_SECONDS,
        },
    )
    mock_config_entry.add_to_hass(hass)

    from custom_components.victron_mqtt import async_migrate_entry

    result = await async_migrate_entry(hass, mock_config_entry)
    assert result is True
    assert (
        mock_config_entry.data[CONF_UPDATE_FREQUENCY_MODE] == UPDATE_FREQUENCY_MODE_AUTO
    )
    assert mock_config_entry.version == 3


async def test_migration_v2_to_v3_missing_frequency_becomes_auto(
    hass: HomeAssistant,
) -> None:
    """Test v2->v3 migration defaults to auto mode when no interval is set."""
    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_INSTALLATION_ID,
        version=2,
        data={
            CONF_HOST: MOCK_HOST,
            CONF_PORT: DEFAULT_PORT,
            CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
            CONF_SSL: False,
            CONF_SIMPLE_NAMING: False,
        },
    )
    mock_config_entry.add_to_hass(hass)

    from custom_components.victron_mqtt import async_migrate_entry

    result = await async_migrate_entry(hass, mock_config_entry)
    assert result is True
    assert (
        mock_config_entry.data[CONF_UPDATE_FREQUENCY_MODE] == UPDATE_FREQUENCY_MODE_AUTO
    )
    assert mock_config_entry.version == 3


@pytest.mark.usefixtures("mock_victron_hub")
async def test_ssdp_flow_with_mqtt_token_pairing(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test SSDP discovery with X_MqttTokenPairing=1 stores mqtt_token_pairing."""
    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "X_MqttTokenPairing": "1",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.usefixtures("mock_victron_hub")
async def test_ssdp_flow_without_mqtt_token_pairing(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test SSDP discovery without X_MqttTokenPairing does not set the key."""
    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.usefixtures("mock_victron_hub")
async def test_ssdp_flow_mqtt_token_pairing_not_one(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test SSDP discovery with X_MqttTokenPairing != '1' does not set the key."""
    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "X_MqttTokenPairing": "0",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_ssdp_auth_flow_without_mqtt_token_pairing(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test SSDP auth flow without X_MqttTokenPairing omits mqtt_token_pairing from data."""
    mock_victron_hub.return_value.connect.side_effect = AuthenticationError(
        "Authentication required"
    )

    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_auth"

    mock_victron_hub.return_value.connect.side_effect = None
    mock_victron_hub.return_value.installation_id = MOCK_INSTALLATION_ID

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_PASSWORD: "test-password",
            CONF_SSL: False,
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_ssdp_token_pairing_success(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test SSDP flow routes to token pairing and creates entry on success."""
    mock_victron_hub.return_value.connect.side_effect = [
        AuthenticationError("auth required"),
        None,
    ]

    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "X_MqttTokenPairing": "1",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_token_pairing"

    with patch(
        "custom_components.victron_mqtt.config_flow.request_pairing_token",
        return_value=PairingToken(
            token_name="token/homeassistant/homeassistant_abc123",
            password="generatedSecretPassword",
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_HOST: MOCK_HOST,
        CONF_PORT: DEFAULT_SSL_PORT,
        CONF_INSTALLATION_ID: MOCK_INSTALLATION_ID,
        CONF_USERNAME: "token/homeassistant/homeassistant_abc123",
        CONF_PASSWORD: "generatedSecretPassword",
        CONF_SSL: True,
        CONF_SIMPLE_NAMING: DEFAULT_SIMPLE_NAMING,
    }


async def test_ssdp_token_pairing_http_error(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test token pairing shows error when GX returns non-200 (pairing not active)."""
    mock_victron_hub.return_value.connect.side_effect = AuthenticationError(
        "auth required"
    )

    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "X_MqttTokenPairing": "1",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    assert result["step_id"] == "ssdp_token_pairing"

    with patch(
        "custom_components.victron_mqtt.config_flow.request_pairing_token",
        side_effect=PairingError("HTTP 403: Pairing mode not active"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_token_pairing"
    assert result["errors"] == {"base": "pairing_failed"}


async def test_ssdp_token_pairing_connection_error(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test token pairing shows error when HTTPS connection fails."""
    mock_victron_hub.return_value.connect.side_effect = AuthenticationError(
        "auth required"
    )

    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "X_MqttTokenPairing": "1",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    assert result["step_id"] == "ssdp_token_pairing"

    with patch(
        "custom_components.victron_mqtt.config_flow.request_pairing_token",
        side_effect=ConnectionError("Connection refused"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_token_pairing"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_ssdp_token_pairing_mqtt_connection_fails(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test token pairing shows error when credentials work but MQTT connect fails."""
    mock_victron_hub.return_value.connect.side_effect = [
        AuthenticationError("auth required"),
        CannotConnectError("mqtt down"),
    ]

    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "X_MqttTokenPairing": "1",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    assert result["step_id"] == "ssdp_token_pairing"

    with patch(
        "custom_components.victron_mqtt.config_flow.request_pairing_token",
        return_value=PairingToken(
            token_name="token/homeassistant/ha_abc",
            password="secret",
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_token_pairing"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_ssdp_no_token_pairing_falls_back_to_manual_auth(
    hass: HomeAssistant, mock_victron_hub: MagicMock
) -> None:
    """Test SSDP without X_MqttTokenPairing routes to manual auth on auth error."""
    mock_victron_hub.return_value.connect.side_effect = AuthenticationError(
        "auth required"
    )

    discovery_info = SsdpServiceInfo(
        ssdp_usn="mock_usn",
        ssdp_st="upnp:rootdevice",
        ssdp_location="http://192.168.1.100:80/",
        upnp={
            "serialNumber": MOCK_SERIAL,
            "X_VrmPortalId": MOCK_INSTALLATION_ID,
            "modelName": MOCK_MODEL,
            "friendlyName": MOCK_FRIENDLY_NAME,
            "X_MqttOnLan": "1",
            "manufacturer": "Victron Energy",
        },
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_SSDP},
        data=discovery_info,
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ssdp_auth"
