"""Module to communicate with the Venus OS MQTT Broker."""

import asyncio
import json
import logging
import random
import re
import ssl
import string
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Literal

import paho.mqtt.client as mqtt
from paho.mqtt.client import Client as MQTTClient
from paho.mqtt.client import ConnectFlags, PayloadType, connack_string
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from . import _firmware
from ._checkpoint import Checkpoint
from ._exceptions import (
    AuthenticationError,
    CannotConnectError,
    InvalidInstallationIdError,
    NotConnectedError,
    PublishError,
    TopicNotFoundError,
)
from ._firmware import FirmwareUpdateError, FirmwareUpdateErrorReason, FirmwareUpdateInfo, get_firmware_update_info
from ._victron_enums import DeviceType
from ._victron_topics import topics
from .constants import AUTO_UPDATE_INTERVALS, TOPIC_INSTALLATION_ID, MetricKind, OperationMode
from .data_classes import MetricValue, ParsedTopic, TopicDescriptor, topic_to_device_type
from .device import Device, FallbackPlaceholder, MetricPlaceholder
from .formula_metric import FormulaMetric
from .id_utils import reraise_same_exception
from .metric import Metric
from .writable_metric import WritableMetric

_LOGGER = logging.getLogger(__name__)
CONNECT_MAX_FAILED_ATTEMPTS = 3
FORCE_INVALIDATE_AFTER_NOT_CONNECTED_SECONDS = 120
FULL_PUBLISH_MIN_INTERVAL_SECONDS = 180
FIRST_FULL_PUBLISH_MIN_INTERVAL_SECONDS = 30
SUBSCRIPTION_ACK_TIMEOUT_SECONDS = 25
SUBSCRIPTION_RETRY_MAX_DELAY_SECONDS = 30
# Venus OS versions use a two-digit minor ("v3.50", "v3.54"), compared as integer tuples
MINIMUM_FULLY_SUPPORTED_VERSION = (3, 50)
# The keepalive loop ticks every 30s. Every Nth tick we send a forced full republish so the
# broker re-sends every current value, refreshing last_seen for otherwise-constant metrics.
FULL_REPUBLISH_STALENESS_INTERVAL_CYCLES = 6
# A metric not seen for this long is considered stale (its source stopped publishing) and is
# marked unavailable. Must be larger than the forced full republish interval
# (FULL_REPUBLISH_STALENESS_INTERVAL_CYCLES * 30s) so healthy but constant metrics are not
# wrongly invalidated between republishes.
STALE_METRIC_TIMEOUT_SECONDS = 360

# Modify the logger to include instance_id without changing the tracing level
# class InstanceIDFilter(logging.Filter):
#     def __init__(self, instance_id):
#         super().__init__()
#         self.instance_id = instance_id

#     def filter(self, record):
#         record.instance_id = self.instance_id
#         return True

# Update the log format to include instance_id with a default value if not present
# for handler in logging.getLogger().handlers:
#     handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - [ID: %(instance_id)s] - %(message)s', defaults={'instance_id': 'N/A'}))

# class TracedTask(asyncio.Task):
#     def __init__(self, coro, *, loop=None, name=None):
#         super().__init__(coro, loop=loop, name=name)
#         print(f"[TASK START] {self.get_name()} - {coro}")
#         self.add_done_callback(self._on_done)

#     def _on_done(self, fut):
#         try:
#             result = fut.result()
#         except Exception as e:
#             print(f"[TASK ERROR] {self.get_name()} - {e}")
#         else:
#             print(f"[TASK DONE] {self.get_name()} - Result: {result}")

_running_client_id = 0

CallbackOnNewMetric = Callable[["Hub", Device, Metric], None]
CallbackOnNewDevice = Callable[["Hub", Device], None]
CallbackOnFirmwareUpdate = Callable[["Hub", FirmwareUpdateInfo], None]


def _parse_firmware_version(version: str) -> tuple[int, int]:
    """Parse major/minor numbers, ignoring trailing components and suffixes."""
    match = re.match(r"v(\d+)\.(\d+)", version)
    if match is None:
        raise ValueError(f"Firmware version format not recognized: {version}")
    return int(match.group(1)), int(match.group(2))


class _RetryableSubscriptionError(CannotConnectError):
    """A transient subscription failure that can be retried at runtime."""


class Hub:
    """Class to communicate with the Venus OS hub."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str | None,
        password: str | None,
        use_ssl: bool,
        installation_id: str | None = None,
        topic_prefix: str | None = None,
        topic_log_info: str | None = None,
        operation_mode: OperationMode = OperationMode.FULL,
        device_type_exclude_filter: list[DeviceType] | None = None,
        update_frequency_seconds: int | Literal["auto", "auto_unthrottled"] | None = None,
        ssl_context: ssl.SSLContext | None = None,
        *,
        checkpoint_path: str | None = None,
    ) -> None:
        """
        Initialize a Hub instance for communicating with a Venus OS MQTT broker.

        Parameters
        ----------
        host: str
            MQTT broker hostname or IP address.
        port: int
            MQTT broker port (1-65535).
        username: str | None
            Username for MQTT authentication, or None for anonymous access.
        password: str | None
            Password for MQTT authentication, or None.
        use_ssl: bool
            If True, an SSL/TLS context will be configured when connecting.
            WARNING: without `ssl_context`, certificates are NOT verified
            (GX devices ship with self-signed certificates).
        installation_id: str | None
            If provided, used to replace `{installation_id}` placeholders in topics.
            If None, the installation id will be discovered from the broker when
            `connect()` is called.
        topic_prefix: str | None
            Optional prefix that is prepended to every subscribe/publish topic.
        topic_log_info: str | None
            Optional substring used to elevate logging level for matching topics.
        operation_mode: OperationMode
            Controls which TopicDescriptor entries are active (e.g. FULL, READ_ONLY,
            EXPERIMENTAL).
        device_type_exclude_filter: list[DeviceType] | None
            Optional list of device types to exclude from subscriptions.
        update_frequency_seconds: int | "auto" | "auto_unthrottled" | None
            Optional update frequency used by metrics.
            if None = Update only when source data change
            if 0 = Update as new mqtt data received
            if > 0 = Update no more than specified interval (in seconds)
            if "auto" = Per-metric interval chosen by the library based on the
            metric type (see AUTO_UPDATE_INTERVALS): fast-changing metrics such
            as power, current and location update more often than the rest.
            if "auto_unthrottled" = Like "auto", but fast-changing metrics update
            on every value change with no time limit.
        ssl_context: ssl.SSLContext | None
            Custom SSL context for the TLS connection. Provide a context with
            your CA loaded (e.g. `ssl.create_default_context(cafile=...)`) to
            enable real certificate verification. When None and `use_ssl` is
            True, a default context without certificate verification is used.
            Only valid together with `use_ssl=True`; otherwise `ValueError`
            is raised.
        checkpoint_path: str | None
            Optional checkpoint file for the calculated system battery charge and
            discharge energy. None (default) disables checkpoint I/O.

        Behavior
        --------
        - Performs strict parameter validation and raises `ValueError` or `TypeError`
          for invalid values or types.
        - Builds internal topic maps and subscription lists from the package-level
          `topics` list, applying operation mode and device type filters.
        - Generates a unique MQTT client id and creates (but does not connect)
          a paho-mqtt Client instance. No network operations occur during
          initialization; call `connect()` to establish the MQTT connection.

        Raises
        ------
        ValueError
            If `host` is empty, `port` is out of the valid range, or
            `ssl_context` is provided without `use_ssl=True`.
        TypeError
            If an argument has an incorrect type.
        """
        global _running_client_id  # noqa: PLW0603
        self._instance_id = _running_client_id
        _running_client_id += 1

        # Add the instance_id filter to the logger only if it doesn't already exist
        # self.logger = logging.getLogger(__name__)
        # self.logger.addFilter(InstanceIDFilter(self._instance_id))
        # if logger_level is not None:
        #     self.logger.setLevel(logger_level)

        # Parameter validation
        if not host:
            raise ValueError("host must be a non-empty string")
        if not 0 < port < 65536:
            raise ValueError("port must be an integer between 1 and 65535")
        if ssl_context is not None and not use_ssl:
            raise ValueError("ssl_context requires use_ssl=True")
        if (
            update_frequency_seconds is not None
            and not isinstance(update_frequency_seconds, int)
            and update_frequency_seconds not in AUTO_UPDATE_INTERVALS
        ):
            raise ValueError(f"update_frequency_seconds must be an int, None or one of {sorted(AUTO_UPDATE_INTERVALS)}")
        _LOGGER.info(
            "Initializing Hub[ID: %d](host=%s, port=%d, username=%s, use_ssl=%s, installation_id=%s, topic_prefix=%s, operation_mode=%s, device_type_exclude_filter=%s, update_frequency_seconds=%s, topic_log_info=%s)",
            self._instance_id,
            host,
            port,
            username,
            use_ssl,
            installation_id,
            topic_prefix,
            operation_mode,
            device_type_exclude_filter,
            update_frequency_seconds,
            topic_log_info,
        )
        self.host = host
        self.username = username
        self.password = password
        self.use_ssl = use_ssl
        self._ssl_context = ssl_context
        self._checkpoint = Checkpoint(checkpoint_path) if checkpoint_path is not None else None
        self.port = port
        self._expected_installation_id = installation_id
        self._topic_prefix = topic_prefix
        self._devices: dict[str, Device] = {}
        self._first_refresh_event: asyncio.Event = asyncio.Event()
        self._installation_id_event: asyncio.Event = asyncio.Event()
        self._snapshot: dict[str, Any] = {}
        self._keepalive_task: asyncio.Task[None] | None = None
        self._subscription_task: asyncio.Task[None] | None = None
        self._disconnecting = False
        self._pending_subscription: tuple[int, asyncio.Future[list[ReasonCode]]] | None = None
        self._connected_event = asyncio.Event()
        self._on_new_metric: CallbackOnNewMetric | None = None
        self._on_new_device: CallbackOnNewDevice | None = None
        self._on_firmware_update: CallbackOnFirmwareUpdate | None = None
        self._last_firmware_update_info: FirmwareUpdateInfo | None = None
        self._firmware_update_info_ready = False
        self._topic_log_info = topic_log_info
        self._operation_mode = operation_mode
        self._device_type_exclude_filter = device_type_exclude_filter
        self._update_frequency_seconds = update_frequency_seconds
        # The client ID is generated using a random string and the instance ID. It has to be unique between all clients connected to the same mqtt server. If not, they may reset each other connection.
        random_string = "".join(random.choices(string.ascii_letters + string.digits, k=8))
        self._client_id = f"victron_mqtt-{random_string}-{self._instance_id}"
        self._keepalive_counter = 0
        self._metrics_placeholders: dict[str, MetricPlaceholder] = {}
        self._fallback_placeholders: dict[str, FallbackPlaceholder] = {}
        self._all_metrics: dict[str, Metric] = {}
        self._first_connect = True
        self._first_full_publish = True
        self._notified_device_ids: set[str] = set()
        self._connect_failed_attempts = 0
        self._connect_failed_reason: Exception | None = None
        # Track when _handle_full_publish_message was last invoked for our client
        # Use monotonic time to avoid issues with system clock changes
        self._last_full_publish_called: float = 0.0
        self._periodic_full_publish_triggered_once = False
        self._firmware_version: tuple[int, ...] = ()
        self._connect_failed_since: float = 0.0
        self._installation_id: str | None = None
        self._firmware_update_lock = asyncio.Lock()
        self._firmware_check_task: asyncio.Task[None] | None = None

        # Filter the active topics
        metrics_active_topics: list[TopicDescriptor] = []
        self._service_active_topics: dict[str, TopicDescriptor] = {}
        for topic in topics:
            if operation_mode != OperationMode.EXPERIMENTAL and topic.experimental:
                continue
            if topic.message_type == MetricKind.SERVICE:
                self._service_active_topics[topic.short_id] = topic
            else:
                metrics_active_topics.append(topic)

        # Replace all {placeholder} patterns with + for MQTT wildcards
        expanded_topics = Hub.expand_topic_list(metrics_active_topics)
        # Apply device type filtering if specified
        if self._device_type_exclude_filter is not None and len(self._device_type_exclude_filter) > 0:
            relevant_topics: list[TopicDescriptor] = []
            for td in expanded_topics:
                if td.message_type == MetricKind.ATTRIBUTE:
                    relevant_topics.append(td)
                    continue
                topic_device_types = topic_to_device_type(td.topic.split("/"))
                assert topic_device_types is not None
                if topic_device_types in self._device_type_exclude_filter:
                    _LOGGER.info("Topic %s is filtered by device type: %s", td.topic, topic_device_types)
                else:
                    relevant_topics.append(td)
            expanded_topics = relevant_topics

        def merge_is_adjustable_suffix(desc: TopicDescriptor) -> str:
            """Merge the topic with its adjustable suffix."""
            assert desc.is_adjustable_suffix is not None
            return desc.topic.rsplit("/", 1)[0] + "/" + desc.is_adjustable_suffix

        # Helper to build a map where duplicate keys accumulate values in a list
        def build_multi_map(
            items: list[TopicDescriptor], key_func: Callable[[TopicDescriptor], str]
        ) -> dict[str, list[TopicDescriptor]]:
            result: dict[str, list[TopicDescriptor]] = {}
            for item in items:
                # No need to index formula topics, they are discovered by _pending_formula_topics
                if item.is_formula:
                    continue
                key = key_func(item)
                if key in result:
                    existing = result[key]
                    existing.append(item)
                else:
                    result[key] = [item]
            return result

        self.topic_map = build_multi_map(expanded_topics, lambda desc: Hub._remove_placeholders_map(desc.topic))
        self.fallback_map = build_multi_map(
            [desc for desc in expanded_topics if desc.is_adjustable_suffix],
            lambda desc: Hub._remove_placeholders_map(merge_is_adjustable_suffix(desc)),
        )
        # Descriptors that create sub-devices may contain arbitrary string identifiers.
        # Build a map keyed by the placeholder's position index and then by (prefix, suffix)
        # around it so that the free-text segment (e.g. "output_1", "ev_connected") is simply
        # skipped during lookup.  Keying on the index avoids scanning every possible split
        # position at message-handling time.
        self.sub_device_topic_patterns: dict[DeviceType, dict[int, dict[tuple[str, str], list[TopicDescriptor]]]] = {}
        for desc in expanded_topics:
            if desc.sub_device_key is None:
                continue
            assert not desc.is_formula, "Formula topics should not have sub-devices"
            topic_device_type = topic_to_device_type(desc.topic.split("/"))
            assert topic_device_type is not None, f"Topic {desc.topic} should have a valid device type"
            sub_device_placeholder = f"{{{desc.sub_device_key}}}"
            desc_topic_parts = desc.topic.split("/")
            assert sub_device_placeholder in desc_topic_parts, (
                f"Topic {desc.topic} should contain the sub-device placeholder {sub_device_placeholder}"
            )
            sub_device_idx = desc_topic_parts.index(sub_device_placeholder)
            prefix = "/".join(desc_topic_parts[:sub_device_idx])
            suffix = "/".join(desc_topic_parts[sub_device_idx + 1 :])
            if topic_device_type not in self.sub_device_topic_patterns:
                self.sub_device_topic_patterns[topic_device_type] = {}
            by_idx = self.sub_device_topic_patterns[topic_device_type]
            if sub_device_idx not in by_idx:
                by_idx[sub_device_idx] = {}
            by_pattern = by_idx[sub_device_idx]
            pattern_key = (prefix, suffix)
            if pattern_key not in by_pattern:
                by_pattern[pattern_key] = []
            by_pattern[pattern_key].append(desc)
        subscription_list1 = [
            Hub._remove_placeholders(topic.topic) for topic in expanded_topics if not topic.is_formula
        ]
        subscription_list2 = [
            Hub._remove_placeholders(merge_is_adjustable_suffix(topic))
            for topic in expanded_topics
            if topic.is_adjustable_suffix and not topic.is_formula
        ]
        self._subscription_list = subscription_list1 + subscription_list2
        # Populated on each connect() with {installation_id} resolved; _subscription_list stays
        # as the unresolved template so the Hub can be reconnected cleanly.
        self._resolved_subscription_list: list[str] = []
        self._pending_formula_topics: list[TopicDescriptor] = [topic for topic in expanded_topics if topic.is_formula]
        for topic in self._pending_formula_topics:
            _LOGGER.info("Formula topic detected: %s", topic.topic)
        self._client = MQTTClient(callback_api_version=CallbackAPIVersion.VERSION2, client_id=self._client_id)
        self._loop: asyncio.AbstractEventLoop | None = None
        _LOGGER.info("Hub initialized. Client ID: %s", self._client_id)

    def _schedule_threadsafe(self, callback: Callable[..., object], *args: object) -> None:
        """Schedule a callback on the event loop from any thread."""
        assert self._loop is not None, "Event loop not set; connect() must be awaited before callbacks fire"
        try:
            self._loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:
            _LOGGER.debug("Event loop closed, callback %s not scheduled", callback.__name__)

    async def connect(self) -> None:
        """Connect to the hub.

        After automatic reconnects, subscription timeouts and transport failures
        are retried with exponential backoff capped at 30 seconds. Explicit
        disconnect cancels retries; rejected subscriptions are not retried.

        Raises
        ------
        AuthenticationError
            If the broker rejects the supplied credentials.
        CannotConnectError
            For any other failure (connection timeout, dropped connection, missing installation
            id, etc.). Every non-authentication error is surfaced as CannotConnectError so callers
            only need to handle these two exception types.
        """
        _LOGGER.info("Connecting to MQTT broker at %s:%d", self.host, self.port)
        assert self._client is not None
        self._loop = asyncio.get_running_loop()

        # Based on https://community.victronenergy.com/t/cerbo-mqtt-webui-network-security-profile-configuration/34112
        # it seems that Cerbos will not allow you to configure username, only passwords.
        # still, you do need to put in some username to get the MQTT client work.
        if self.username is not None or self.password is not None:
            username = "victron_mqtt" if self.username is None else self.username
            _LOGGER.info("Setting auth credentials for user: %s", username)
            self._client.username_pw_set(username, self.password)

        await self._setup_tls()

        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._client.on_subscribe = self._on_subscribe
        self._client.on_connect_fail = self._on_connect_fail
        # self._client.on_log = self._on_log
        self._connect_failed_attempts = 0
        self._connect_failed_since = 0.0
        self._connect_failed_reason = None
        # Reset per-connection state so the Hub can be reconnected cleanly after a failed attempt.
        self._first_connect = True
        self._installation_id = None
        self._disconnecting = False
        self._connected_event.clear()
        self._installation_id_event.clear()
        self._first_refresh_event.clear()
        self._firmware_update_info_ready = False
        self._last_firmware_update_info = None
        # self._loop.set_task_factory(lambda loop, coro: TracedTask(coro, loop=loop, name=name))
        self._last_full_publish_called = time.monotonic()  # Initialize last full publish time
        self._periodic_full_publish_triggered_once = False

        _LOGGER.info("Starting paho mqtt")
        try:
            if self._checkpoint is not None:
                await self._checkpoint.start()
            self._client.loop_start()
            _LOGGER.info("Connecting")
            self._client.connect_async(self.host, self.port)
            _LOGGER.info("Waiting for connection event")
            await self._wait_for_connect()
            if self._connect_failed_reason is not None:
                reraise_same_exception(self._connect_failed_reason)
            _LOGGER.info("Successfully connected to MQTT broker at %s:%d", self.host, self.port)
            await self._wait_for_installation_id(expected_id=self._expected_installation_id)
            assert self._installation_id is not None
            # Resolve the installation ID in the subscription topics. Keep _subscription_list as
            # the unresolved template so the Hub can be reconnected cleanly.
            self._resolved_subscription_list = [
                topic.replace("{installation_id}", self._installation_id) for topic in self._subscription_list
            ]
            # First setup subscriptions will happen here as we need the installation ID.
            # Later we will do it from the connect callback
            await self._setup_subscriptions()
            self._start_keep_alive_loop()
        except asyncio.CancelledError:
            _LOGGER.info("Connection setup cancelled, cleaning up")
            await self._cleanup_connection_setup("Error during cancelled connect() cleanup, ignoring: %s")
            raise
        except Exception as exc:
            # If anything fails after loop_start(), fully clean up (keepalive task, client
            # disconnect, paho thread) so nothing is leaked. On HA retry a new Hub is created.
            _LOGGER.info("Connection setup failed, cleaning up")
            await self._cleanup_connection_setup("Error during connect() cleanup, ignoring: %s")
            # Exception contract: surface every non-authentication failure as CannotConnectError so
            # callers only need to catch AuthenticationError / CannotConnectError. AuthenticationError
            # and InvalidInstallationIdError are CannotConnectError subclasses and pass through as-is.
            if isinstance(exc, CannotConnectError):
                raise
            raise CannotConnectError(f"Failed to connect to MQTT broker at {self.host}:{self.port}: {exc}") from exc
        _LOGGER.info("Connected. Installation ID: %s", self._installation_id)

    async def _cleanup_connection_setup(self, warning_message: str) -> None:
        """Disconnect after connection setup exits unsuccessfully."""
        try:
            await self.disconnect()
        except Exception as cleanup_exc:
            _LOGGER.warning(warning_message, cleanup_exc)

    async def _setup_tls(self) -> None:
        """Configure TLS on the MQTT client if enabled.

        Uses the caller-provided ssl_context when available; otherwise falls
        back to an unverified context, as GX devices ship with self-signed
        certificates.
        """
        if not self.use_ssl:
            assert self._ssl_context is None, "ssl_context without use_ssl should have been rejected in __init__"
            return
        context = self._ssl_context
        if context is None:
            _LOGGER.info(
                "TLS enabled without certificate verification (GX devices use self-signed certificates). "
                "Pass ssl_context to Hub() to enable verification."
            )
            context = await asyncio.to_thread(ssl.create_default_context)
            context.check_hostname = False
            context.verify_mode = ssl.VerifyMode.CERT_NONE
        else:
            _LOGGER.info("TLS enabled with caller-provided SSL context")
        self._client.tls_set_context(context)  # pyright: ignore[reportUnknownMemberType]

    def publish(self, topic_short_id: str, device_id: str, value: MetricValue) -> None:
        """Submit a message to the MQTT client.

        Raises NotConnectedError if disconnected or the installation ID is
        unknown, and PublishError for other unsuccessful MQTT return codes.
        Successful submission does not confirm that the device applied the value.
        """
        _LOGGER.info(
            "Publishing message to topic_short_id: %s, device_id: %s, value: %s", topic_short_id, device_id, value
        )
        if not device_id:
            raise ValueError("device_id must be provided")
        if self._installation_id is None:
            raise NotConnectedError("Cannot publish before connect(): installation ID is not known yet")
        topic_desc = self._service_active_topics.get(topic_short_id)
        if topic_desc is None:
            _LOGGER.error("No active topic found for topic_short_id: %s", topic_short_id)
            raise TopicNotFoundError(f"No active topic found for topic_short_id: {topic_short_id}")
        topic = topic_desc.topic.replace("{installation_id}", self._installation_id).replace("{device_id}", device_id)
        payload = WritableMetric._wrap_payload(topic_desc, value) if value is not None else ""
        self._publish(topic, payload)

    def _on_log(self, _client: MQTTClient, _userdata: Any, level: int, buf: str) -> None:
        _LOGGER.log(level, buf)

    def _on_connect(
        self,
        client: MQTTClient,
        userdata: Any,
        flags: ConnectFlags,
        reason_code: ReasonCode,
        properties: Properties | None = None,
    ) -> None:
        try:
            self._on_connect_internal(client, userdata, flags, reason_code, properties)
        except Exception as exc:
            _LOGGER.exception("_on_connect exception %s: %s", type(exc), exc)
            self._connect_failed_reason = exc
            client.disconnect()

        try:
            self._schedule_threadsafe(self._connected_event.set)
        except Exception as exc:
            _LOGGER.exception("Exception in _on_connect while setting connected event: %s", exc)

    def _on_connect_internal(
        self,
        _client: MQTTClient,
        _userdata: Any,
        flags: ConnectFlags,
        reason_code: ReasonCode,
        _properties: Properties | None = None,
    ) -> None:
        """Handle connection callback."""
        self._connect_failed_since = 0
        self._connect_failed_attempts = 0
        if reason_code.is_failure:
            # Check if this is an authentication failure (value 134 for MQTT v5 or 4/5 for MQTT v3.1.1)
            # ReasonCode value 134 = "Bad user name or password" in MQTT v5
            # ReasonCode value 135 = "Not authorized" in MQTT v5
            # ConnackCode 4 = CONNACK_REFUSED_BAD_USERNAME_PASSWORD in MQTT v3.1.1
            # ConnackCode 5 = CONNACK_REFUSED_NOT_AUTHORIZED in MQTT v3.1.1
            # I am not sure that v3.1.1 will ever be used here, but just in case.
            _LOGGER.warning("Failed to connect with error code: %s. flags: %s", reason_code, flags)
            if reason_code.value in (134, 135, 4, 5):
                raise AuthenticationError(f"Authentication failed: {connack_string(reason_code)}")
            raise CannotConnectError(
                f"Failed to connect to MQTT broker: {self.host}:{self.port}. Error: {connack_string(reason_code)}"
            )

        _LOGGER.info("Connected to MQTT broker successfully")
        if self._first_connect:
            self._first_connect = False
            _LOGGER.info("First connection, deferring subscription setup")
            return
        self._schedule_threadsafe(self._start_subscription_setup)

    def _on_disconnect(
        self,
        _client: MQTTClient,
        _userdata: Any,
        disconnect_flags: mqtt.DisconnectFlags,
        reason_code: ReasonCode,
        _properties: Properties | None = None,
    ) -> None:
        """Handle disconnection callback."""
        # A partial snapshot must not supply readings to the next connection.
        self._metrics_placeholders.clear()
        self._fallback_placeholders.clear()
        self._schedule_threadsafe(self._cancel_subscription_setup)
        if reason_code != 0:
            _LOGGER.warning(
                "Unexpected disconnection from MQTT broker. Error: %s. flags: %s, Reconnecting...",
                reason_code,
                disconnect_flags,
            )
        else:
            _LOGGER.info("Disconnected from MQTT broker.")

    def _on_subscribe(
        self,
        _client: MQTTClient,
        _userdata: Any,
        message_id: int,
        reason_codes: list[ReasonCode],
        _properties: Properties | None = None,
    ) -> None:
        """Handle a subscription acknowledgement."""
        self._schedule_threadsafe(self._handle_subscription_ack, message_id, reason_codes)

    def _handle_subscription_ack(self, message_id: int, reason_codes: list[ReasonCode]) -> None:
        """Resolve the future waiting for a subscription acknowledgement."""
        pending = self._pending_subscription
        if pending is None or pending[0] != message_id:
            return
        subscription_future = pending[1]
        if not subscription_future.done():
            subscription_future.set_result(reason_codes)

    def _on_message(self, client: MQTTClient, userdata: Any, message: mqtt.MQTTMessage) -> None:
        try:
            self._on_message_internal(client, userdata, message)
        except Exception as exc:
            _LOGGER.exception("_on_message exception %s: %s", type(exc), exc)

    def _on_message_internal(self, _client: MQTTClient, _userdata: Any, message: mqtt.MQTTMessage) -> None:
        """Process MQTT message asynchronously."""
        topic = message.topic
        payload = message.payload.decode()

        # Determine log level based on the substring
        is_info_level = self._topic_log_info and self._topic_log_info in topic
        log_debug = _LOGGER.info if is_info_level else _LOGGER.debug

        log_debug("Message received: topic=%s, payload=%s", topic, payload)

        # Remove topic prefix before processing
        topic = self._remove_topic_prefix(topic)

        if topic.endswith("full_publish_completed"):
            self._handle_full_publish_message(payload=payload)
            return

        if self._installation_id is None and not self._installation_id_event.is_set():
            self._handle_installation_id_message(topic)

        self._handle_normal_message(topic, payload, log_debug)

        # Ensure _handle_full_publish_message runs at least once every interval.
        # This is to handle old cerbo versions that do not send full publish completed messages.
        # Issue #139 and #205
        now = time.monotonic()
        min_interval = (
            FIRST_FULL_PUBLISH_MIN_INTERVAL_SECONDS
            if not self._periodic_full_publish_triggered_once
            else FULL_PUBLISH_MIN_INTERVAL_SECONDS
        )
        # If we've never called it or it's been longer than the configured interval,
        # call _handle_full_publish_message with an empty payload to trigger periodic handling.
        if now - self._last_full_publish_called >= min_interval:
            _LOGGER.debug(
                "Periodic trigger: calling _handle_full_publish_message (last %.1fs ago, interval %.1fs)",
                now - self._last_full_publish_called,
                min_interval,
            )
            self._handle_full_publish_message(skip_validation=True)
            self._last_full_publish_called = time.monotonic()
            self._periodic_full_publish_triggered_once = True

    def _is_formula_dependency_met(
        self, topic: TopicDescriptor, relevant_device: Device, key_values: dict[str, str]
    ) -> tuple[bool, list[Metric]]:
        if not topic.depends_on:
            return True, []
        dependencies: list[Metric] = []
        for dependency in topic.depends_on:
            dependency_short_id, required = TopicDescriptor.dependency_parts(dependency)
            metric_unique_id = ParsedTopic.make_unique_id(relevant_device.unique_id, dependency_short_id)
            metric_unique_id = ParsedTopic.replace_ids(metric_unique_id, key_values)
            dependency_metric = self._all_metrics.get(metric_unique_id)
            if dependency_metric is None:
                if not required:
                    continue
                _LOGGER.debug("Formula topic %s is missing dependency metric: %s", topic.topic, metric_unique_id)
                return False, []
            dependencies.append(dependency_metric)
        return True, dependencies

    def _is_regular_dependency_met(self, metric_placeholder: MetricPlaceholder) -> bool:
        if not metric_placeholder.topic_descriptor.depends_on:
            return True
        for dependency in metric_placeholder.topic_descriptor.depends_on:
            dependency_short_id, _required = TopicDescriptor.dependency_parts(dependency)
            metric_id = ParsedTopic.replace_ids(dependency_short_id, metric_placeholder.parsed_topic.key_values)
            dependency_metric = self._all_metrics.get(metric_id)
            dependency_placeholder = self._metrics_placeholders.get(metric_id)
            if dependency_metric is None and dependency_placeholder is None:
                _LOGGER.debug(
                    "Regular topic %s is missing dependency metric: %s",
                    metric_placeholder.parsed_topic.full_topic,
                    metric_id,
                )
                return False
        return True

    def _handle_full_publish_message(self, payload: str | None = None, skip_validation: bool = False) -> None:
        """Handle full publish message."""
        echo: str | None = None
        if not skip_validation:
            assert payload is not None, "Payload must be provided when skip_validation is False"
            echo = self.get_keepalive_echo(payload)
            if not echo:
                if self._first_full_publish:
                    _LOGGER.error("No echo found in keepalive message: %s. Probably old Venus OS version", payload)
                else:
                    _LOGGER.debug("No echo found in keepalive message: %s. Probably old Venus OS version", payload)

            # Check if it matches our client ID so we got full cycle or refresh
            if echo and not echo.startswith(self._client_id):
                _LOGGER.debug("Not our echo: %s", echo)
                return

        _LOGGER.debug("Full publish completed: %s", echo)
        new_metrics: list[tuple[Device, Metric]] = []
        if len(self._metrics_placeholders) > 0:
            fallback_placeholders_list = list(self._fallback_placeholders.values())
            for metric_placeholder in self._metrics_placeholders.values():
                # Check if depedency met, if not, the topic will get ignored
                if not self._is_regular_dependency_met(metric_placeholder):
                    continue
                metric = metric_placeholder.device._resolve_metric_placeholder(
                    metric_placeholder, fallback_placeholders_list, self
                )
                if metric is None:
                    continue
                self._all_metrics[metric.unique_id] = metric
                new_metrics.append((metric_placeholder.device, metric))
        self._metrics_placeholders.clear()
        self._fallback_placeholders.clear()
        # Activate formula entities
        if len(new_metrics) > 0:
            for topic in self._pending_formula_topics:
                _LOGGER.debug("Trying to resolve formula topic: %s", topic)
                relevant_devices: list[Device] = [
                    device for device in self._devices.values() if device.device_type.code == topic.topic.split("/")[1]
                ]
                dependency_short_ids = {TopicDescriptor.dependency_parts(dep)[0] for dep in topic.depends_on}
                if len(dependency_short_ids) == 0:
                    _LOGGER.debug("Skipping formula topic without dependencies: %s", topic)
                    continue
                for device in relevant_devices:
                    # We need all depends_on metric to get the key_values associated with it to be able to generate new metrics per moniker.
                    all_new_dependency_metrics = [
                        t[1]
                        for t in new_metrics
                        if t[1]._device == device and t[1].generic_short_id in dependency_short_ids
                    ]
                    for depends_on_metric in all_new_dependency_metrics:
                        metric_unique_id = ParsedTopic.make_unique_id(device.unique_id, topic.short_id)
                        metric_unique_id = ParsedTopic.replace_ids(metric_unique_id, depends_on_metric.key_values)
                        is_met, dependencies = self._is_formula_dependency_met(
                            topic, device, depends_on_metric.key_values
                        )
                        if not is_met:
                            continue
                        existing_metric = self._all_metrics.get(metric_unique_id)
                        if existing_metric is not None:
                            # Optional dependencies may arrive after the formula metric was created.
                            # If so, attach newly available dependencies and recompute once.
                            if isinstance(existing_metric, FormulaMetric):
                                new_dependency_added = False
                                for dependency_metric in dependencies:
                                    if dependency_metric.unique_id not in existing_metric._depends_on:
                                        dependency_metric.add_dependency(existing_metric)
                                        existing_metric._depends_on[dependency_metric.unique_id] = dependency_metric
                                        new_dependency_added = True
                                if new_dependency_added:
                                    existing_metric._handle_formula(_LOGGER.debug)
                            continue
                        _LOGGER.info("Formula topic resolved: %s", topic)
                        metric = device._add_formula_metric(topic, self, depends_on_metric.key_values)
                        if self._checkpoint is not None:
                            self._checkpoint.track(metric)
                        depends_on: dict[str, Metric] = {}
                        for dependency_metric in dependencies:
                            dependency_metric.add_dependency(metric)
                            depends_on[dependency_metric.unique_id] = dependency_metric
                        metric.init(depends_on, _LOGGER.debug)
                        _LOGGER.info("Formula metric created: %s", metric)
                        self._all_metrics[metric.unique_id] = metric
                        new_metrics.append((device, metric))
        # We are sending the new metrics now as we can be sure that the metric handled all the attribute topics and now ready.
        # Assign parent_device to top-level devices that don't already have one
        system_device = self._devices.get("system_0")
        if system_device is not None:
            for device in self._devices.values():
                if device.parent_device is None and device is not system_device:
                    device._parent_device = system_device

        # Topologically sort: parent devices before their children.
        # Collect devices that have new metrics in this batch.
        # device.parent_device skips empty intermediate parents (e.g. a
        # switch device that only groups SwitchableOutput sub-devices).
        new_device_set: dict[str, Device] = {}
        for device, _metric in new_metrics:
            if device.unique_id not in new_device_set:
                new_device_set[device.unique_id] = device
                # Also include parent chain if not already notified
                parent = device.parent_device
                while parent is not None and parent.unique_id not in new_device_set:
                    new_device_set[parent.unique_id] = parent
                    parent = parent.parent_device

        # Remove devices that have no visible metrics and no children in the set
        def _has_visible_content(dev: Device) -> bool:
            """Check if a device has visible metrics or children with visible metrics."""
            if dev.metrics:  # Has visible (non-hidden) metrics
                return True
            # Check if any device in the set considers this device its parent
            return any(d.parent_device is dev for d in new_device_set.values() if d is not dev)

        new_device_set = {uid: dev for uid, dev in new_device_set.items() if _has_visible_content(dev)}

        # Sort: devices without parents first, then by depth
        def _device_depth(dev: Device) -> tuple[int, int]:
            depth = 0
            current = dev.parent_device
            while current is not None:
                depth += 1
                current = current.parent_device
            # At same depth, system devices come first
            is_system = 0 if dev.device_type == DeviceType.SYSTEM else 1
            return (depth, is_system)

        ordered_devices = sorted(new_device_set.values(), key=_device_depth)

        # Fire on_new_device for devices not yet notified
        notified_devices: set[str] = set()
        for device in ordered_devices:
            if device.unique_id not in self._notified_device_ids:
                self._notified_device_ids.add(device.unique_id)
                notified_devices.add(device.unique_id)
                try:
                    if callable(self._on_new_device):
                        self._schedule_threadsafe(self._on_new_device, self, device)
                except Exception as exc:
                    _LOGGER.exception("Error calling _on_new_device callback %s", exc)

        # Fire on_new_metric in topological order (parent devices' metrics before children)
        ordered_new_metrics: list[tuple[Device, Metric]] = []
        for device in ordered_devices:
            ordered_new_metrics.extend(
                (dev, metric) for dev, metric in new_metrics if dev.unique_id == device.unique_id
            )

        for device, metric in ordered_new_metrics:
            metric.phase2_init(device.unique_id, self._all_metrics)
            if metric._descriptor.hidden:
                _LOGGER.debug("Skipping on_new_metric for hidden metric: %s", metric.unique_id)
                continue
            try:
                if callable(self._on_new_metric):
                    _LOGGER.debug(
                        "Scheduling on_new_metric callback for %s: value=%r, available=%s",
                        metric.unique_id,
                        metric.value,
                        metric.available,
                    )
                    self._schedule_threadsafe(self._on_new_metric, self, device, metric)
                else:
                    _LOGGER.debug(
                        "Skipping on_new_metric callback for %s: callback is not registered, value=%r, available=%s",
                        metric.unique_id,
                        metric.value,
                        metric.available,
                    )
            except Exception as exc:
                _LOGGER.exception("Error calling _on_new_metric callback %s", exc)
        # Retry firmware detection until a valid version is available.
        if not self._firmware_version:
            version_metric_name = "system_0_platform_venus_firmware_installed_version"
            version_metric = self._all_metrics.get(version_metric_name)
            if version_metric and version_metric.value:
                version_value = version_metric.value
                assert isinstance(version_value, str)
                if version_value[0] == "v":
                    try:
                        self._firmware_version = _parse_firmware_version(version_value)
                        if self._firmware_version < MINIMUM_FULLY_SUPPORTED_VERSION:
                            _LOGGER.warning(
                                "Firmware version is below v3.50: %s. Reduced functionality may occur.",
                                version_metric.value,
                            )
                        else:
                            _LOGGER.info("Firmware version is good enough: %s", version_metric.value)
                    except (ValueError, TypeError):
                        _LOGGER.error("Firmware version format not recognized: %s", version_metric.value)
                else:
                    _LOGGER.error("Firmware version format not supported: %s", version_metric.value)
            else:
                _LOGGER.warning("Version metric not found: %s", version_metric_name)
        self._first_full_publish = False
        self._firmware_update_info_ready = True
        self._schedule_threadsafe(self._first_refresh_event.set)
        self._notify_firmware_update()
        _LOGGER.debug("Full publish handling completed")

    def _handle_installation_id_message(self, topic: str) -> None:
        """Handle installation ID message."""
        parsed_topic = ParsedTopic.from_topic(topic)
        if parsed_topic is None:
            _LOGGER.info("Ignoring installation ID handling - could not parse topic: %s", topic)
            return

        self._installation_id = parsed_topic.installation_id
        _LOGGER.info("Installation ID received: %s. Original topic: %s", self._installation_id, topic)
        self._schedule_threadsafe(self._installation_id_event.set)

    def _handle_normal_message(self, topic: str, payload: str, log_debug: Callable[..., None]) -> None:
        """Handle regular MQTT message."""
        parsed_topic = ParsedTopic.from_topic(topic)
        if parsed_topic is None:
            log_debug("Ignoring message - could not parse topic: %s", topic)
            return

        fallback_to_metric_topic: bool = False
        desc_list = self.topic_map.get(parsed_topic.wildcards_with_device_type)
        if desc_list is None:
            desc_list = self.topic_map.get(parsed_topic.wildcards_without_device_type)
        if desc_list is None:
            desc_list = self.fallback_map.get(parsed_topic.wildcards_with_device_type)
            if desc_list is not None:
                fallback_to_metric_topic = True
        if desc_list is None:
            desc_list = self.fallback_map.get(parsed_topic.wildcards_without_device_type)
            if desc_list is not None:
                fallback_to_metric_topic = True
        if desc_list is None:
            # Fallback for sub-device descriptors (e.g., SwitchableOutput/{output}) where
            # the segment right after the sub-device prefix is free text.
            # Try every possible split position in the incoming topic as a (prefix, suffix) key.
            device_pattern_map = self.sub_device_topic_patterns.get(parsed_topic.device_type)
            if device_pattern_map:
                topic_parts = parsed_topic.full_topic.split("/")
                topic_parts[1] = "{installation_id}"
                topic_parts[3] = "{device_id}"
                for sub_device_idx, by_pattern in device_pattern_map.items():
                    if sub_device_idx >= len(topic_parts):
                        continue
                    prefix = "/".join(topic_parts[:sub_device_idx])
                    suffix = "/".join(topic_parts[sub_device_idx + 1 :])
                    candidates = by_pattern.get((prefix, suffix))
                    if candidates is not None:
                        desc_list = candidates
                        break
        if desc_list is None:
            log_debug("Ignoring message - no descriptor found for topic: %s", topic)
            return
        desc = desc_list[0] if len(desc_list) == 1 else parsed_topic.match_from_list(desc_list)
        if desc is None:
            log_debug("Ignoring message - no matching descriptor found for list of topic: %s", topic)
            return

        device = self._get_or_create_device(parsed_topic, desc)
        placeholder = device.handle_message(fallback_to_metric_topic, topic, parsed_topic, desc, payload, log_debug)
        if isinstance(placeholder, MetricPlaceholder):
            existing_placeholder = self._metrics_placeholders.get(placeholder.parsed_topic.unique_id)
            if existing_placeholder:
                log_debug("Replacing existing metric placeholder: %s", existing_placeholder)
            self._metrics_placeholders[placeholder.parsed_topic.unique_id] = placeholder
        elif isinstance(placeholder, FallbackPlaceholder):
            existing_fallback = self._fallback_placeholders.get(placeholder.parsed_topic.unique_id)
            if existing_fallback:
                log_debug("Replacing existing fallback placeholder: %s", existing_fallback)
            self._fallback_placeholders[placeholder.parsed_topic.unique_id] = placeholder

    async def disconnect(self) -> None:
        """Disconnect from the hub."""
        _LOGGER.info("Disconnecting from MQTT broker")
        self._disconnecting = True
        self._stop_keepalive_loop()
        self._stop_firmware_update_checks()
        try:
            task = self._subscription_task
            self._subscription_task = None
            if task is not None:
                task.cancel()
                results = await asyncio.gather(task, return_exceptions=True)
                if isinstance(results[0], Exception):
                    _LOGGER.warning("MQTT subscription setup failed during disconnect: %s", results[0])
        finally:
            try:
                self._client.disconnect()
            finally:
                await asyncio.to_thread(self._client.loop_stop)
                if self._checkpoint is not None:
                    await self._checkpoint.stop()
        _LOGGER.info("Disconnected from MQTT broker")
        # Give a small delay to allow any pending MQTT messages to be processed
        await asyncio.sleep(0.1)

    def _keepalive(self, force: bool = False) -> None:
        """Send a keep alive message to the hub. Updates will only be made to the metrics
        for the 60 seconds following this method call."""
        # Docuementation: https://github.com/victronenergy/dbus-flashmq
        keep_alive_topic = f"R/{self._installation_id}/keepalive"

        if not self._client.is_connected():
            _LOGGER.warning("Cannot send keepalive - client is not connected")
            return
        _LOGGER.debug("Sending keepalive message to topic: %s", keep_alive_topic)
        self._keepalive_counter += 1
        keepalive_value = self.generate_keepalive_options(force)
        self._publish(keep_alive_topic, keepalive_value)

    def _publish(self, topic: str, value: PayloadType) -> None:
        assert self._client is not None
        # Determine log level based on the substring
        is_info_level = self._topic_log_info and self._topic_log_info in topic
        log_debug = _LOGGER.info if is_info_level else _LOGGER.debug

        prefixed_topic = self._add_topic_prefix(topic)
        log_debug("Publishing message to topic: %s, value: %s", prefixed_topic, value)
        result = self._client.publish(prefixed_topic, value)
        if result.rc == mqtt.MQTT_ERR_NO_CONN:
            raise NotConnectedError("Cannot publish: MQTT client is disconnected")
        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            raise PublishError(f"MQTT publish failed: {mqtt.error_string(result.rc)}")

    async def _keepalive_loop(self) -> None:
        """Run keepalive every 30 seconds."""
        _LOGGER.info("Starting keepalive loop")
        count = 0
        while True:
            try:
                # Isolate the keepalive send: a failed publish must not skip the sleep or the
                # periodic metric maintenance below (otherwise stale metrics are never
                # invalidated and the republish schedule desyncs while sends keep failing).
                try:
                    self._keepalive()
                except Exception as exc:
                    _LOGGER.exception("Error sending keepalive: %s", exc)
                await asyncio.sleep(30)
                # Known old firmware cannot reliably refresh constant values, so skip stale detection.
                # Keep the safety net enabled while the version is unknown, even if delivery
                # stalls before firmware detection can succeed (issue #139).
                if not self._firmware_version or self._firmware_version >= MINIMUM_FULLY_SUPPORTED_VERSION:
                    # We should keep alive all metrics every 60 seconds
                    count += 1
                    if count % 2 == 0:
                        # Republish throttled values and mark long-silent sources unavailable (issue #454).
                        try:
                            self._keepalive_metrics(stale_timeout=STALE_METRIC_TIMEOUT_SECONDS)
                        except Exception as exc:
                            _LOGGER.exception("Error keeping alive metrics: %s", exc)
                    # Periodically force a full republish so the broker re-sends every current
                    # value, refreshing last_seen for constant metrics that would otherwise look stale.
                    if count % FULL_REPUBLISH_STALENESS_INTERVAL_CYCLES == 0:
                        try:
                            self._keepalive(force=True)
                        except Exception as exc:
                            _LOGGER.exception("Error sending forced keepalive: %s", exc)
            except asyncio.CancelledError:
                _LOGGER.info("Keepalive loop canceled")
                raise
            except Exception as exc:
                _LOGGER.exception("Error in keepalive loop: %s", exc)
                await asyncio.sleep(5)  # Short delay before retrying

    def _keepalive_metrics(self, force_invalidate: bool = False, stale_timeout: float | None = None) -> None:
        """Keep alive all metrics."""
        _LOGGER.debug("Keeping alive all metrics")
        for metric in self._all_metrics.values():
            # Determine log level based on the substring
            is_info_level = self._topic_log_info and self._topic_log_info in metric._descriptor.topic
            log_debug = _LOGGER.info if is_info_level else _LOGGER.debug

            metric._keepalive(force_invalidate, log_debug, stale_timeout=stale_timeout)

    def _start_keep_alive_loop(self) -> None:
        """Start the keep_alive loop."""
        _LOGGER.info("Creating keepalive task")
        if self._keepalive_task is None or self._keepalive_task.done():
            self._keepalive_task = asyncio.create_task(self._keepalive_loop())
        else:
            _LOGGER.warning("Keepalive task already running")

    def _stop_keepalive_loop(self) -> None:
        """Stop the keepalive loop."""
        if self._keepalive_task is not None:
            _LOGGER.info("Cancelling keepalive task")
            self._keepalive_task.cancel()
            self._keepalive_task = None

    async def create_full_raw_snapshot(self) -> dict[str, Any]:
        """Create a full raw snapshot of the current state of the Venus OS device.
        Should not be used in conjunction with initialize_devices_and_metrics()."""
        _LOGGER.info("Creating full raw snapshot of device state")
        self._snapshot = {}
        await self._wait_for_installation_id(expected_id=self._expected_installation_id)
        assert self._client is not None
        self._first_refresh_event.clear()
        self._client.on_message = self._on_snapshot_message
        self._subscribe("#")
        _LOGGER.info("Subscribed to all topics for snapshot")
        # Snapshot collection needs a full republish, not suppress-republish mode.
        self._keepalive(True)
        await self.wait_for_first_refresh()
        _LOGGER.info("Snapshot complete with %d top-level entries", len(self._snapshot))
        return self._snapshot

    def _set_nested_dict_value(self, d: dict[str, Any], keys: list[str], value: str) -> None:
        for key in keys[:-1]:
            d = d.setdefault(key, {})
        d[keys[-1]] = value

    def _on_snapshot_message(
        self,
        _client: MQTTClient,
        _userdata: Any,
        message: mqtt.MQTTMessage,
    ) -> None:
        """Handle snapshot messages synchronously."""
        try:
            topic = self._remove_topic_prefix(message.topic)
            if "full_publish_completed" in topic:
                _LOGGER.info("Full publish completed, unsubscribing from notification")
                self._unsubscribe("#")
                self._schedule_threadsafe(self._first_refresh_event.set)
                return

            topic_parts = topic.split("/")
            value = json.loads(message.payload.decode())
            self._set_nested_dict_value(self._snapshot, topic_parts, value)
        except Exception as exc:
            _LOGGER.exception("Error processing snapshot message: %s", exc)

    async def _wait_for_installation_id(self, expected_id: str | None) -> None:
        """Read the installation id for the Victron installation.

        Parameters
        ----------
        expected_id : str | None
            If provided, subscribe to the specific topic for this installation ID
            instead of the wildcard. Raises InvalidInstallationIdError on timeout
            if the expected ID is not found on the broker.
        """
        _LOGGER.info("Reading installation ID (expected=%s)", expected_id)
        if not self._client.is_connected():
            _LOGGER.error("Cannot read installation ID - client not connected")
            raise NotConnectedError

        subscribe_topic = (
            TOPIC_INSTALLATION_ID.replace("+", expected_id) if expected_id is not None else TOPIC_INSTALLATION_ID
        )
        message_id = self._subscribe(subscribe_topic)
        await self._wait_for_subscription_ack(message_id, [subscribe_topic])
        try:
            async with asyncio.timeout(60):
                await self._installation_id_event.wait()
        except TimeoutError:
            _LOGGER.error("Installation ID '%s' not found on broker", expected_id)
            if expected_id is not None:
                raise InvalidInstallationIdError(
                    f"Provided installation_id '{expected_id}' was not found on the MQTT broker."
                ) from None
            raise InvalidInstallationIdError("Broker didn't send any installation ID.") from None
        self._unsubscribe(subscribe_topic)
        _LOGGER.info("Installation ID read successfully: %s", self.installation_id)

    @staticmethod
    def _remove_placeholders(topic: str) -> str:
        return re.sub(r"\{(?!installation_id\})[^}]+\}", "+", topic)

    @staticmethod
    def _remove_placeholders_map(topic: str) -> str:
        topic_parts = topic.split("/")
        for i, part in enumerate(topic_parts):
            if i == 1:
                topic_parts[i] = "##installation_id##"
            elif i == 2 and part.startswith("{") and part.endswith("}"):
                topic_parts[i] = "##device_type##"
            elif i == 3:
                topic_parts[i] = "##device_id##"
            elif part == "{phase}":
                topic_parts[i] = "##phase##"
            elif part.isdigit() or (part.startswith("{") and part.endswith("}")):
                topic_parts[i] = "##num##"
        return "/".join(topic_parts)

    def _add_topic_prefix(self, topic: str) -> str:
        """Add the topic prefix to a topic if configured."""
        if self._topic_prefix is None:
            return topic
        return f"{self._topic_prefix}/{topic}"

    def _remove_topic_prefix(self, topic: str) -> str:
        """Remove the topic prefix from a topic if configured."""
        if self._topic_prefix is None:
            return topic
        if topic.startswith(f"{self._topic_prefix}/"):
            return topic[len(self._topic_prefix) + 1 :]
        return topic

    def _subscribe(self, topic: str) -> int:
        """Subscribe to a topic with automatic prefix handling."""
        assert self._client is not None
        prefixed_topic = self._add_topic_prefix(topic)
        _LOGGER.debug("Subscribing to: %s", prefixed_topic)
        try:
            result, message_id = self._client.subscribe(prefixed_topic)
        except Exception as e:
            _LOGGER.error("Failed to subscribe to %s: %s", prefixed_topic, e)
            raise
        if result != mqtt.MQTT_ERR_SUCCESS or message_id is None:
            raise CannotConnectError(f"Failed to request MQTT subscription to {prefixed_topic}: {result}")
        return message_id

    def _subscribe_many(self, topic_filters: list[str]) -> int:
        """Subscribe to multiple topics in one MQTT packet."""
        assert self._client is not None
        prefixed_topics = [(self._add_topic_prefix(topic), 0) for topic in topic_filters]
        _LOGGER.debug("Subscribing to %d topics", len(prefixed_topics))
        try:
            result, message_id = self._client.subscribe(prefixed_topics)
        except Exception as exc:
            _LOGGER.error("Failed to subscribe to topic batch: %s", exc)
            raise
        if result != mqtt.MQTT_ERR_SUCCESS or message_id is None:
            if result in (mqtt.MQTT_ERR_NO_CONN, mqtt.MQTT_ERR_CONN_LOST):
                raise _RetryableSubscriptionError(f"Failed to request MQTT subscription batch: {result}")
            raise CannotConnectError(f"Failed to request MQTT subscription batch: {result}")
        return message_id

    def _unsubscribe(self, topic: str) -> None:
        """Unsubscribe from a topic with automatic prefix handling."""
        assert self._client is not None
        prefixed_topic = self._add_topic_prefix(topic)
        self._client.unsubscribe(prefixed_topic)
        _LOGGER.debug("Unsubscribed from: %s", prefixed_topic)

    async def _wait_for_subscription_ack(self, message_id: int, topic_filters: list[str]) -> None:
        """Wait for and validate the SUBACK for one subscription request."""
        subscription_future: asyncio.Future[list[ReasonCode]] = asyncio.get_running_loop().create_future()
        pending = (message_id, subscription_future)
        self._pending_subscription = pending
        try:
            async with asyncio.timeout(SUBSCRIPTION_ACK_TIMEOUT_SECONDS):
                reason_codes = await subscription_future
        except TimeoutError as exc:
            raise _RetryableSubscriptionError(
                f"Timeout waiting for MQTT subscription acknowledgement for {len(topic_filters)} topics"
            ) from exc
        finally:
            if self._pending_subscription is pending:
                self._pending_subscription = None
        if len(reason_codes) != len(topic_filters):
            raise CannotConnectError(
                "MQTT subscription acknowledgement result count does not match "
                f"the requested topics: {len(reason_codes)} != {len(topic_filters)}"
            )
        failures = [
            (topic, reason_code)
            for topic, reason_code in zip(topic_filters, reason_codes, strict=True)
            if reason_code.is_failure
        ]
        if failures:
            raise CannotConnectError(f"Broker rejected MQTT subscriptions: {failures}")

    async def _setup_subscriptions(self) -> None:
        """Subscribe to all topics and wait for the ordered SUBACK response."""
        _LOGGER.info("Setting up MQTT subscriptions on installation ID: %s", self.installation_id)
        assert self._client is not None
        if not self._client.is_connected():
            raise NotConnectedError
        assert self.installation_id is not None
        subscription_topics = [
            *self._resolved_subscription_list,
            f"N/{self.installation_id}/full_publish_completed",
        ]
        message_id = self._subscribe_many(subscription_topics)
        await self._wait_for_subscription_ack(message_id, subscription_topics)
        _LOGGER.info("All %d MQTT subscriptions acknowledged", len(subscription_topics))
        self._keepalive(True)

    def _start_subscription_setup(self) -> None:
        """Start subscription setup after an automatic reconnect."""
        if self._disconnecting:
            return
        if self._subscription_task is not None and not self._subscription_task.done():
            _LOGGER.info("Replacing stale MQTT subscription setup")
            self._subscription_task.cancel()
        self._subscription_task = asyncio.create_task(self._setup_runtime_subscriptions())

    async def _setup_runtime_subscriptions(self) -> None:
        """Retry transient setup failures without stopping Paho's reconnect loop."""
        delay = 1
        while True:
            try:
                await self._setup_subscriptions()
                return
            except (_RetryableSubscriptionError, NotConnectedError) as exc:
                _LOGGER.warning("MQTT subscription setup temporarily failed: %s; retrying in %s seconds", exc, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, SUBSCRIPTION_RETRY_MAX_DELAY_SECONDS)
            except Exception as exc:
                # Reconnect replaces this task; shutdown clears it. Neither should let an old task disconnect the client.
                if asyncio.current_task() is self._subscription_task:
                    _LOGGER.error("MQTT subscription setup failed: %s", exc)
                    self._client.disconnect()
                return

    def _cancel_subscription_setup(self) -> None:
        """Cancel subscription setup when its MQTT connection is lost."""
        if self._subscription_task is not None and not self._subscription_task.done():
            self._subscription_task.cancel()

    async def _wait_for_connect(self) -> None:
        """Wait for the first connection to complete."""
        try:
            async with asyncio.timeout(25):
                await self._connected_event.wait()
        except TimeoutError as exc:
            _LOGGER.error("Timeout waiting for first connection")
            raise CannotConnectError("Timeout waiting for first connection") from exc

    async def wait_for_first_refresh(self) -> None:
        """Wait for the first full refresh to complete."""
        _LOGGER.info("Waiting for first refresh")
        try:
            async with asyncio.timeout(60):
                await self._first_refresh_event.wait()
            _LOGGER.info("Devices and metrics initialized. Found %d devices", len(self._devices))
        except TimeoutError as exc:
            _LOGGER.error("Timeout waiting for first full refresh")
            raise CannotConnectError("Timeout waiting for first full refresh") from exc

    def _get_or_create_device(self, parsed_topic: ParsedTopic, desc: TopicDescriptor) -> Device:
        """Get or create a device based on topic. When the descriptor has sub_device_key,
        creates a sub-device linked to its parent device."""
        if desc.sub_device_key:
            # Try expanded key_values first (from range expansion), then extract from topic
            sub_key_value = desc.key_values.get(desc.sub_device_key)
            if sub_key_value is None:
                runtime_key_values = parsed_topic.get_key_values(desc)
                sub_key_value = runtime_key_values.get(desc.sub_device_key)
            if sub_key_value is not None:
                parent_unique_id = parsed_topic.get_device_unique_id()
                parent_device = self._devices.get(parent_unique_id)
                if parent_device is None:
                    _LOGGER.info(
                        "Creating parent device: unique_id=%s, parsed_topic=%s", parent_unique_id, parsed_topic
                    )
                    parent_device = Device(parent_unique_id, parsed_topic, desc, hub=self)
                    self._devices[parent_unique_id] = parent_device
                sub_device_unique_id = f"{parent_unique_id}_{desc.sub_device_key}_{sub_key_value}".lower()
                device = self._devices.get(sub_device_unique_id)
                if device is None:
                    _LOGGER.info(
                        "Creating sub-device: unique_id=%s, parent=%s, parsed_topic=%s",
                        sub_device_unique_id,
                        parent_unique_id,
                        parsed_topic,
                    )
                    device = Device(sub_device_unique_id, parsed_topic, desc, parent_device=parent_device, hub=self)
                    self._devices[sub_device_unique_id] = device
                return device

        device_unique_id = parsed_topic.get_device_unique_id()
        device = self._devices.get(device_unique_id)
        if device is None:
            _LOGGER.info("Creating new device: unique_id=%s, parsed_topic=%s", device_unique_id, parsed_topic)
            device = Device(
                device_unique_id,
                parsed_topic,
                desc,
                hub=self,
            )
            self._devices[device_unique_id] = device
        return device

    def get_metric(self, unique_id: str) -> Metric | None:
        """Get a metric from a unique id. Returns None for hidden metrics."""
        metric = self._all_metrics.get(unique_id)
        if metric is not None and metric._descriptor.hidden:
            return None
        return metric

    @property
    def firmware_update_info(self) -> FirmwareUpdateInfo | None:
        """Return the current GX firmware update information.

        The result is a snapshot built from the latest in-memory MQTT values;
        reading this property does not perform network I/O. None is returned
        until the first full MQTT refresh completes. After that, individual
        fields are None when their source metrics are unavailable.
        """
        if not self._firmware_update_info_ready:
            return None
        return get_firmware_update_info(self)

    def _notify_firmware_update(self) -> None:
        """Notify when firmware information changes at a full-publish processing boundary."""
        info = self.firmware_update_info
        if info is None or info == self._last_firmware_update_info:
            return
        self._last_firmware_update_info = info
        if callable(self._on_firmware_update):
            self._schedule_threadsafe(self._on_firmware_update, self, info)

    def check_firmware_update(self, poll_interval: float = 7 * 24 * 60 * 60) -> None:
        """Start periodically asking the GX device to check for firmware updates.

        The first check is published immediately. Subsequent checks are
        published every poll_interval seconds. Calling this method again
        replaces the existing schedule. Transport failures are logged and
        retried at the next scheduled interval.
        """
        if poll_interval <= 0:
            raise ValueError("poll_interval must be greater than zero")
        self._stop_firmware_update_checks()
        self._firmware_check_task = asyncio.create_task(_firmware._check_firmware_updates(self, poll_interval))

    def _stop_firmware_update_checks(self) -> None:
        """Stop periodically checking for GX firmware updates."""
        if self._firmware_check_task is not None:
            self._firmware_check_task.cancel()
            self._firmware_check_task = None

    async def install_firmware_update(
        self,
        progress_callback: Callable[[int], None] | None = None,
        *,
        timeout: float = 2 * 60 * 60,
        poll_interval: float = 1,
    ) -> None:
        """Install available GX firmware and monitor it until completion.

        Parameters
        ----------
        progress_callback: Callable[[int], None] | None
            Optional synchronous callback invoked when normalized installation
            progress changes. Values range from 0 through 100.
        timeout: float
            Maximum seconds to wait for the installed version to reach the
            version offered at invocation time. Defaults to two hours.
        poll_interval: float
            Seconds between checks of in-memory MQTT state. Defaults to one
            second.

        Raises
        ------
        FirmwareUpdateError
            If no update is available, another caller is already monitoring an
            update, the GX reports a failure, or the operation times out.
        ValueError
            If timeout or poll_interval is not greater than zero.
        NotConnectedError
            If the install command cannot be submitted because MQTT is disconnected.
        PublishError
            If the MQTT client rejects the install command for another reason.

        Notes
        -----
        When the GX already reports an active installation, this method resumes
        monitoring without publishing a second install command.
        """
        if self._firmware_update_lock.locked():
            raise FirmwareUpdateError(FirmwareUpdateErrorReason.UPDATE_ALREADY_IN_PROGRESS)
        async with self._firmware_update_lock:
            await _firmware._install_firmware_update(self, progress_callback, timeout, poll_interval)

    @property
    def devices(self) -> dict[str, Device]:
        "Return a list of devices attached to the hub. Requires initialize_devices_and_metrics() to be called first."
        # Return only devices with at least a single metric
        return {k: v for k, v in self._devices.items() if v.metrics}

    @property
    def installation_id(self) -> str | None:
        """Return the installation id."""
        return self._installation_id

    @property
    def model_name(self) -> str | None:
        """Return the model name."""
        system_device = self._devices.get("system_0")
        return system_device.model if system_device is not None else None

    @property
    def topic_prefix(self) -> str | None:
        """Return the topic prefix."""
        return self._topic_prefix

    @property
    def connected(self) -> bool:
        """Return if connected."""
        return self._client.is_connected()

    def _on_connect_fail(self, client: MQTTClient, _userdata: Any) -> None:
        """Handle connection failure callback."""
        try:
            _LOGGER.warning("Connection to MQTT broker failed")
            if self._connect_failed_since == 0:
                self._connect_failed_since = time.monotonic()
            self._connect_failed_attempts += 1
            # Check if we have reached the maximum number of failed attempts BEFORE the first successful connection
            # After the first successful connection, we keep retrying forever
            if self._first_connect:
                if self._connect_failed_attempts >= CONNECT_MAX_FAILED_ATTEMPTS:
                    raise CannotConnectError(
                        f"Failed to connect to MQTT broker: {self.host}:{self.port} after {self._connect_failed_attempts} attempts"
                    )
                return
            # This code is needed as metrics will not get invalidated individually when there is mqtt disconnect
            disconnected_for = time.monotonic() - self._connect_failed_since
            if disconnected_for > FORCE_INVALIDATE_AFTER_NOT_CONNECTED_SECONDS:
                _LOGGER.info("Disconnected for %d seconds. Invalidating all metrics", disconnected_for)
                self._keepalive_metrics(force_invalidate=True)
                self._connect_failed_since = 0  # Reset the timer
        except Exception as exc:
            _LOGGER.exception("_on_connect_fail exception %s: %s", type(exc), exc)
            self._connect_failed_reason = exc
            client.disconnect()
            self._schedule_threadsafe(self._connected_event.set)

    @staticmethod
    def expand_topic_list(topic_list: list[TopicDescriptor]) -> list[TopicDescriptor]:
        """
        Expands TopicDescriptors with placeholders like {output(1-4)} into multiple descriptors.
        """
        expanded: list[TopicDescriptor] = []
        pattern = re.compile(r"\{([a-zA-Z0-9_]+)\((\d+)-(\d+)\)\}")
        for td in topic_list:
            matches = list(pattern.finditer(td.topic))
            if matches:
                # For each placeholder, expand all combinations
                # Only support one placeholder per field for now
                match = matches[0]
                key, start, end = match.group(1), int(match.group(2)), int(match.group(3))
                expanded.extend(
                    replace(td, topic=pattern.sub(str(i), td.topic), key_values={key: str(i)})
                    for i in range(start, end + 1)
                )
            else:
                # Use replace to trigger __post_init__ even for unchanged items
                expanded.append(replace(td))
        return expanded

    @property
    def on_new_metric(self) -> CallbackOnNewMetric | None:
        """Returns the on_new_metric callback."""
        return self._on_new_metric

    @on_new_metric.setter
    def on_new_metric(self, value: CallbackOnNewMetric | None) -> None:
        """Sets the on_new_metric callback."""
        self._on_new_metric = value

    @property
    def on_new_device(self) -> CallbackOnNewDevice | None:
        """Returns the on_new_device callback."""
        return self._on_new_device

    @on_new_device.setter
    def on_new_device(self, value: CallbackOnNewDevice | None) -> None:
        """Sets the on_new_device callback."""
        self._on_new_device = value

    @property
    def on_firmware_update(self) -> CallbackOnFirmwareUpdate | None:
        """Return the callback for coherent firmware snapshots at full-publish processing boundaries."""
        return self._on_firmware_update

    @on_firmware_update.setter
    def on_firmware_update(self, value: CallbackOnFirmwareUpdate | None) -> None:
        """Set the callback for coherent firmware snapshots at full-publish processing boundaries."""
        self._on_firmware_update = value

    def generate_keepalive_options(self, force: bool) -> str:
        """Generate a string for keepalive options with a configurable echo value."""
        echo = f"{self._client_id}-{self._keepalive_counter}"
        if force:
            return f'{{ "keepalive-options" : [{{"full-publish-completed-echo": "{echo}"}}]}}'
        return f'{{ "keepalive-options" : [{{"full-publish-completed-echo": "{echo}"}}, "suppress-republish"] }}'

    @staticmethod
    def get_keepalive_echo(value: str) -> str | None:
        """Extract the keepalive echo value from the published message."""
        try:
            publish_completed_message = json.loads(value)
            echo = publish_completed_message.get("full-publish-completed-echo", None)
            assert echo is None or isinstance(echo, str)
            return echo
        except (json.JSONDecodeError, KeyError, ValueError, TypeError):
            _LOGGER.error("Failed to extract keepalive echo: %s", value)
            return None
