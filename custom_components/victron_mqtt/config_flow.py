"""Config flow for victron mqtt integration."""

import logging
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

if TYPE_CHECKING:
    import probatio as vol
else:
    import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SSL,
    CONF_USERNAME,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.redact import async_redact_data
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.helpers.service_info.ssdp import SsdpServiceInfo

from ._vendor.victron_mqtt import (
    AuthenticationError,
    CannotConnectError,
    DeviceType,
    OperationMode,
    PairingError,
    PairingToken,
    request_pairing_token,
)
from ._vendor.victron_mqtt import (
    Hub as VictronVenusHub,
)
from .const import (
    CONF_ELEVATED_TRACING,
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
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEFAULT_SIMPLE_NAMING,
    DEFAULT_UPDATE_FREQUENCY_MODE,
    DEFAULT_UPDATE_FREQUENCY_SECONDS,
    DOMAIN,
    UPDATE_FREQUENCY_MODE_AUTO,
    UPDATE_FREQUENCY_MODE_MANUAL,
)

_LOGGER = logging.getLogger(__name__)

TO_REDACT = {CONF_USERNAME, CONF_PASSWORD}


ENTRY_TITLE_FORMAT = "Victron OS {installation_id} ({host}:{port})"
DEFAULT_SSL_PORT = 8883


def build_title(
    installation_id: str,
    host: str,
    port: int,
    friendly_name: str | None = None,
) -> str:
    """Build the title for a config entry."""
    return friendly_name or ENTRY_TITLE_FORMAT.format(
        installation_id=installation_id,
        host=host,
        port=port,
    )


def default_port_for(use_ssl: bool) -> int:
    """Return default MQTT port based on transport."""
    return DEFAULT_SSL_PORT if use_ssl else DEFAULT_PORT


DEVICE_CODES: Sequence[SelectOptionDict] = [
    {"value": str(device_type.code), "label": device_type.string}
    for device_type in DeviceType
    if device_type.string != "<Not used>"
]

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST, default=DEFAULT_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
        vol.Optional(CONF_USERNAME): str,
        vol.Optional(CONF_PASSWORD): str,
        vol.Required(CONF_SSL, default=False): bool,
        vol.Required(
            CONF_OPERATION_MODE, default=OperationMode.FULL.value
        ): SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(
                        value=OperationMode.READ_ONLY.value,
                        label="Read-only (sensors & binary sensors only)",
                    ),
                    SelectOptionDict(
                        value=OperationMode.FULL.value,
                        label="Full (sensors + controllable entities)",
                    ),
                    SelectOptionDict(
                        value=OperationMode.EXPERIMENTAL.value,
                        label="Experimental (may be unstable)",
                    ),
                ]
            )
        ),
        vol.Optional(CONF_SIMPLE_NAMING, default=DEFAULT_SIMPLE_NAMING): bool,
        vol.Optional(CONF_ROOT_TOPIC_PREFIX): str,
        vol.Required(
            CONF_UPDATE_FREQUENCY_MODE, default=DEFAULT_UPDATE_FREQUENCY_MODE
        ): SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(
                        value=UPDATE_FREQUENCY_MODE_AUTO,
                        label="Auto (library decides per metric, recommended)",
                    ),
                    SelectOptionDict(
                        value=UPDATE_FREQUENCY_MODE_MANUAL,
                        label="Manual (fixed interval below)",
                    ),
                ],
                mode=SelectSelectorMode.LIST,
            )
        ),
        vol.Optional(
            CONF_UPDATE_FREQUENCY_SECONDS, default=DEFAULT_UPDATE_FREQUENCY_SECONDS
        ): int,
        vol.Optional(CONF_EXCLUDED_DEVICES, default=[]): SelectSelector(
            SelectSelectorConfig(
                options=DEVICE_CODES,
                multiple=True,
                mode=SelectSelectorMode.DROPDOWN,
            )
        ),
        vol.Optional(CONF_ELEVATED_TRACING): str,
    }
)

STEP_SSDP_AUTH_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_PASSWORD, default=""): str,
        vol.Optional(CONF_SSL, default=True): bool,
    }
)


async def validate_input(data: dict[str, Any]) -> str:
    """Validate the user input allows us to connect.

    Data has the keys from zeroconf values as well as user input.

    Returns the installation id upon success.
    """
    _LOGGER.debug("Validating input: %s", async_redact_data(data, TO_REDACT))
    hub: VictronVenusHub | None = None
    try:
        hub = VictronVenusHub(
            host=data[CONF_HOST],
            port=data.get(CONF_PORT, DEFAULT_PORT),
            username=data.get(CONF_USERNAME) or None,
            password=data.get(CONF_PASSWORD) or None,
            use_ssl=data.get(CONF_SSL, False),
            installation_id=data.get(CONF_INSTALLATION_ID) or None,
            topic_prefix=data.get(CONF_ROOT_TOPIC_PREFIX) or None,
            topic_log_info=data.get(CONF_ELEVATED_TRACING) or None,
        )

        await hub.connect()
        assert hub.installation_id is not None
        return hub.installation_id
    finally:
        if hub is not None:
            try:
                await hub.disconnect()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Ignoring disconnect error during config validation")


class VictronMQTTConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for victronvenus."""

    VERSION = 3

    def __init__(self) -> None:
        """Initialize."""
        self.hostname: str | None = None
        self.installation_id: str | None = None
        self.friendly_name: str | None = None
        self.model_name: str | None = None
        self.mqtt_token_pairing: bool = False

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            _LOGGER.info(
                "User input received: %s", async_redact_data(user_input, TO_REDACT)
            )
            data = {
                k: v for k, v in user_input.items() if v is not None
            }  # remove None values.

            try:
                installation_id = await validate_input(data)
                _LOGGER.info(
                    "Successfully connected to Victron device: %s", installation_id
                )
            except AuthenticationError:
                _LOGGER.exception("Authentication failed during reauthentication")
                errors["base"] = "invalid_auth"
            except CannotConnectError:
                _LOGGER.exception("Cannot connect to Victron device")
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("General error connecting to Victron device")
                errors["base"] = "unknown"
            else:
                data[CONF_INSTALLATION_ID] = installation_id
                unique_id = installation_id
                await self.async_set_unique_id(unique_id)

                self._abort_if_unique_id_configured()

                title = build_title(installation_id, data[CONF_HOST], data[CONF_PORT])
                return self.async_create_entry(title=title, data=data)

        if len(errors) > 0:
            _LOGGER.warning("Showing form with errors: %s", errors)
            # Keep previously entered values when we re-show the form after an error.
            data_schema = self.add_suggested_values_to_schema(
                STEP_USER_DATA_SCHEMA, user_input
            )
        else:
            _LOGGER.info("Showing form without errors")
            data_schema = STEP_USER_DATA_SCHEMA

        return self.async_show_form(
            step_id="user",
            data_schema=data_schema,
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle reauthentication request."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reauthentication confirmation."""
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()

        if user_input is not None:
            _LOGGER.info(
                "Reauth user input received: %s",
                async_redact_data(user_input, TO_REDACT),
            )
            data = {
                **reauth_entry.data,
                CONF_USERNAME: user_input.get(CONF_USERNAME) or None,
                CONF_PASSWORD: user_input.get(CONF_PASSWORD) or None,
            }
            # Remove None values
            data = {k: v for k, v in data.items() if v is not None}

            try:
                await validate_input(data)
                _LOGGER.info("Reauthentication successful")
            except AuthenticationError:
                _LOGGER.exception("Authentication failed during reauthentication")
                errors["base"] = "invalid_auth"
            except CannotConnectError:
                _LOGGER.exception("Cannot connect during reauthentication")
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("General error during reauthentication")
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data_updates=user_input,
                )

        reauth_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_USERNAME, default=reauth_entry.data.get(CONF_USERNAME) or ""
                ): str,
                vol.Optional(
                    CONF_PASSWORD, default=reauth_entry.data.get(CONF_PASSWORD) or ""
                ): str,
            }
        )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=reauth_schema,
            errors=errors,
            description_placeholders={"host": reauth_entry.data[CONF_HOST]},
        )

    @staticmethod
    def async_get_options_flow(config_entry: ConfigEntry) -> "VictronMQTTOptionsFlow":
        """Get the options flow for this handler."""
        _LOGGER.info("Getting options flow handler")
        return VictronMQTTOptionsFlow()

    async def async_step_ssdp(
        self, discovery_info: SsdpServiceInfo
    ) -> ConfigFlowResult:
        """Handle UPnP  discovery."""
        self.hostname = str(urlparse(discovery_info.ssdp_location).hostname)
        self.serial = discovery_info.upnp["serialNumber"]
        self.installation_id = discovery_info.upnp["X_VrmPortalId"]
        self.model_name = discovery_info.upnp["modelName"]
        self.friendly_name = discovery_info.upnp["friendlyName"]
        self.mqtt_token_pairing = discovery_info.upnp.get("X_MqttTokenPairing") == "1"
        _LOGGER.debug(
            "SSDP: hostname=%s, serial=%s, installation_id=%s, model_name=%s, friendly_name=%s, mqtt_token_pairing=%s",
            self.hostname,
            self.serial,
            self.installation_id,
            self.model_name,
            self.friendly_name,
            self.mqtt_token_pairing,
        )

        await self.async_set_unique_id(self.installation_id)
        self._abort_if_unique_id_configured()

        assert self.installation_id is not None
        self.context["title_placeholders"] = {
            "name": build_title(
                self.installation_id,
                self.hostname,
                DEFAULT_PORT,
                self.friendly_name,
            )
        }

        return await self.async_step_ssdp_confirm()

    async def async_step_ssdp_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm SSDP discovered device."""
        assert self.hostname is not None
        assert self.installation_id is not None

        if user_input is not None:
            data: dict[str, Any] = {
                CONF_HOST: self.hostname,
                CONF_PORT: DEFAULT_SSL_PORT,
                CONF_INSTALLATION_ID: self.installation_id,
                CONF_SSL: True,
                CONF_SIMPLE_NAMING: DEFAULT_SIMPLE_NAMING,
            }
            try:
                await validate_input(data)
            except AuthenticationError:
                if self.mqtt_token_pairing:
                    return await self.async_step_ssdp_token_pairing()
                return await self.async_step_ssdp_auth()
            except CannotConnectError:
                # SSL failed, fall back to plain MQTT on port 1883
                data[CONF_PORT] = DEFAULT_PORT
                data[CONF_SSL] = False
                try:
                    await validate_input(data)
                except AuthenticationError:
                    if self.mqtt_token_pairing:
                        return await self.async_step_ssdp_token_pairing()
                    return await self.async_step_ssdp_auth()
                except CannotConnectError:
                    if self.mqtt_token_pairing:
                        return await self.async_step_ssdp_token_pairing()
                    return self.async_abort(reason="cannot_connect")
                except Exception:
                    _LOGGER.exception(
                        "Unexpected error validating SSDP discovery for Victron MQTT"
                    )
                    return self.async_abort(reason="unknown")
            except Exception:
                _LOGGER.exception(
                    "Unexpected error validating SSDP discovery for Victron MQTT"
                )
                return self.async_abort(reason="unknown")

            return self.async_create_entry(
                title=build_title(
                    self.installation_id,
                    self.hostname,
                    data[CONF_PORT],
                    self.friendly_name,
                ),
                data=data,
            )

        self._set_confirm_only()
        return self.async_show_form(
            step_id="ssdp_confirm",
            description_placeholders={
                "name": build_title(
                    self.installation_id,
                    self.hostname,
                    DEFAULT_PORT,
                    self.friendly_name,
                )
            },
        )

    async def async_step_ssdp_token_pairing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle automatic token pairing with the GX device."""
        assert self.hostname is not None
        assert self.installation_id is not None

        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                credentials: PairingToken = await request_pairing_token(
                    self.hostname, self.installation_id
                )
            except PairingError:
                errors["base"] = "pairing_failed"
            except Exception:
                _LOGGER.exception("Failed to connect to GX device for token pairing")
                errors["base"] = "cannot_connect"
            else:
                data: dict[str, Any] = {
                    CONF_HOST: self.hostname,
                    CONF_PORT: DEFAULT_SSL_PORT,
                    CONF_INSTALLATION_ID: self.installation_id,
                    CONF_USERNAME: credentials.token_name,
                    CONF_PASSWORD: credentials.password,
                    CONF_SSL: True,
                    CONF_SIMPLE_NAMING: DEFAULT_SIMPLE_NAMING,
                }
                try:
                    await validate_input(data)
                except AuthenticationError:
                    errors["base"] = "invalid_auth"
                except CannotConnectError:
                    errors["base"] = "cannot_connect"
                except Exception:
                    _LOGGER.exception("Unexpected error validating paired credentials")
                    errors["base"] = "unknown"
                else:
                    return self.async_create_entry(
                        title=build_title(
                            self.installation_id,
                            self.hostname,
                            DEFAULT_SSL_PORT,
                            self.friendly_name,
                        ),
                        data=data,
                    )

        self._set_confirm_only()
        return self.async_show_form(
            step_id="ssdp_token_pairing",
            errors=errors,
            description_placeholders={CONF_HOST: self.hostname},
        )

    async def async_step_ssdp_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle SSDP auth when credentials are required."""
        assert self.hostname is not None
        assert self.installation_id is not None

        errors: dict[str, str] = {}

        if user_input is not None:
            _LOGGER.info(
                "SSDP auth user input received: %s",
                async_redact_data(user_input, TO_REDACT),
            )
            data: dict[str, Any] = {
                CONF_HOST: self.hostname,
                CONF_PORT: default_port_for(user_input.get(CONF_SSL, True)),
                CONF_INSTALLATION_ID: self.installation_id,
                CONF_USERNAME: "remoteconsole",
                CONF_PASSWORD: user_input.get(CONF_PASSWORD) or None,
                CONF_SSL: user_input.get(CONF_SSL, True),
                CONF_SIMPLE_NAMING: DEFAULT_SIMPLE_NAMING,
            }
            try:
                await validate_input(data)
            except AuthenticationError:
                errors["base"] = "invalid_auth"
            except CannotConnectError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during SSDP setup")
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(
                    title=build_title(
                        self.installation_id,
                        self.hostname,
                        data[CONF_PORT],
                        self.friendly_name,
                    ),
                    data=data,
                )

        return self.async_show_form(
            step_id="ssdp_auth",
            data_schema=self.add_suggested_values_to_schema(
                STEP_SSDP_AUTH_DATA_SCHEMA, user_input
            ),
            errors=errors,
            description_placeholders={CONF_HOST: self.hostname},
        )


class VictronMQTTOptionsFlow(OptionsFlow):
    """Handle options flow for Victron MQTT."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle options flow."""
        _LOGGER.info(
            "Initializing options flow. current config: %s", self.config_entry.data
        )
        if user_input is not None:
            _LOGGER.info(
                "User input received: %s", async_redact_data(user_input, TO_REDACT)
            )
            # The picker's choices were fixed when the form was shown; an entity renamed
            # or removed since then would otherwise be dropped from the selection silently.
            if CONF_FAST_ENTITIES in user_input and not set(
                user_input[CONF_FAST_ENTITIES]
            ) <= set(self._own_registry_entries()):
                return self.async_show_form(
                    step_id="init",
                    data_schema=self._get_options_schema(),
                    errors={CONF_FAST_ENTITIES: "fast_entity_not_found"},
                )
            try:
                await validate_input(user_input)
            except AuthenticationError:
                return self.async_show_form(
                    step_id="init",
                    data_schema=self._get_options_schema(),
                    errors={"base": "invalid_auth"},
                )
            except CannotConnectError:
                return self.async_show_form(
                    step_id="init",
                    data_schema=self._get_options_schema(),
                    errors={"base": "cannot_connect"},
                )
            _LOGGER.info(
                "Options flow completed successfully. new config: %s",
                async_redact_data(user_input, TO_REDACT),
            )
            # Store the fast lane selection by entity registry ID, so it survives
            # a rename of the entity ID.
            # Without the field (no entities yet) the saved selection stays.
            if CONF_FAST_ENTITIES in user_input:
                user_input[CONF_FAST_ENTITIES] = self._fast_entities_to_registry_ids(
                    user_input[CONF_FAST_ENTITIES]
                )
            else:
                user_input[CONF_FAST_ENTITIES] = self.config_entry.data.get(
                    CONF_FAST_ENTITIES, []
                )
            # Update the config entry with new data.
            self.hass.config_entries.async_update_entry(
                self.config_entry, data=user_input
            )
            # Reload the entry to apply the new options
            await self.hass.config_entries.async_reload(self.config_entry.entry_id)
            return self.async_create_entry(title="", data={})
        return self.async_show_form(
            step_id="init",
            data_schema=self._get_options_schema(),
        )

    def _own_registry_entries(self) -> dict[str, er.RegistryEntry]:
        """Return this config entry's entities, keyed by entity ID."""
        registry = er.async_get(self.hass)
        return {
            entry.entity_id: entry
            for entry in er.async_entries_for_config_entry(
                registry, self.config_entry.entry_id
            )
        }

    def _fast_entities_to_registry_ids(self, entity_ids: list[str]) -> list[str]:
        """Translate selected entity IDs to registry IDs, ignoring foreign entities."""
        own = self._own_registry_entries()
        return [own[entity_id].id for entity_id in entity_ids if entity_id in own]

    def _get_options_schema(self) -> vol.Schema:
        """Get the options schema with current values as defaults.

        The fast lane only makes sense once entities exist, so it is offered in the
        options flow only, and only with the entities of this config entry.
        """
        own = self._own_registry_entries()
        fields: dict[Any, Any] = {}
        # Only this entry's entities can be picked. Before it has any, the field is
        # left out rather than falling back to every entity of the integration.
        if own:
            fields[vol.Optional(CONF_FAST_ENTITIES, default=[])] = EntitySelector(
                EntitySelectorConfig(
                    integration=DOMAIN, multiple=True, include_entities=list(own)
                )
            )
        fields[
            vol.Optional(
                CONF_FAST_UPDATE_FREQUENCY_SECONDS,
                default=DEFAULT_FAST_UPDATE_FREQUENCY_SECONDS,
            )
        ] = vol.All(int, vol.Range(min=0))
        schema = STEP_USER_DATA_SCHEMA.extend(fields)
        # Show the stored registry IDs as the current entity IDs.
        by_id = {entry.id: entity_id for entity_id, entry in own.items()}
        suggested = {
            **self.config_entry.data,
            CONF_FAST_ENTITIES: [
                by_id[registry_id]
                for registry_id in self.config_entry.data.get(CONF_FAST_ENTITIES, [])
                if registry_id in by_id
            ],
        }
        return self.add_suggested_values_to_schema(schema, suggested)
