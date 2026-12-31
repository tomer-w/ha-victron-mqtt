"""
Support for Victron Venus sensors. The sensor itself has no logic,
 it simply receives messages and updates its state.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from ._victron_enums import VolumeUnit
from .constants import (
    AUTO_UPDATE_INTERVAL_DEFAULT,
    AUTO_UPDATE_INTERVALS,
    UNTHROTTLED_METRIC_TYPES,
    WRITABLE_METRIC_KINDS,
    MetricKind,
    MetricNature,
    MetricType,
    ValueType,
)
from .data_classes import MetricValue, ParsedTopic, TopicDescriptor
from .id_utils import replace_complex_ids

if TYPE_CHECKING:
    import re

    from .device import Device
    from .formula_metric import FormulaMetric
    from .hub import Hub

_LOGGER = logging.getLogger(__name__)

CallbackOnUpdate = Callable[["Metric", MetricValue], None]

LITRES_PER_IMPERIAL_GALLON = 4.54609


class Metric:
    """Representation of a Victron Venus sensor."""

    def __init__(
        self,
        *,
        device: Device | None = None,
        name: str | None = None,
        descriptor: TopicDescriptor | None = None,
        unique_id: str | None = None,
        short_id: str | None = None,
        key_values: dict[str, str] | None = None,
        hub: Hub | None = None,
    ) -> None:
        """Initialize the sensor."""
        assert device is not None
        assert name is not None
        assert descriptor is not None
        assert descriptor.name is not None, "name must be set for metric"
        assert unique_id is not None
        assert key_values is not None
        assert short_id is not None
        assert hub is not None
        _LOGGER.debug(
            "Creating new metric: short_id=%s, type=%s, nature=%s",
            short_id,
            descriptor.metric_type,
            descriptor.metric_nature,
        )
        self._device: Device = device
        self._descriptor: TopicDescriptor = descriptor
        self._unique_id: str = unique_id
        self._value: MetricValue = None
        self._available = False
        self._short_id: str = short_id
        self._name: str = name
        self._unit_of_measurement: str | None = descriptor.unit_of_measurement
        self._value_scale: float | None = None
        self._key_values: dict[str, str] = key_values
        self._on_update: CallbackOnUpdate | None = None
        self._depend_on_me: list[FormulaMetric] = []
        self._hub = hub
        self._last_notified: float = 0
        self._last_seen: float = 0
        frequency = hub._update_frequency_seconds
        if descriptor.message_type in WRITABLE_METRIC_KINDS:
            self._update_interval_seconds = 0 if frequency == 0 else None
        elif descriptor.metric_type in UNTHROTTLED_METRIC_TYPES:
            self._update_interval_seconds = None
        elif isinstance(frequency, str):
            # The only string values Hub accepts are the auto profiles.
            self._update_interval_seconds = AUTO_UPDATE_INTERVALS[frequency].get(
                descriptor.metric_type, AUTO_UPDATE_INTERVAL_DEFAULT
            )
        else:
            self._update_interval_seconds = frequency

        _LOGGER.debug("Metric %s initialized", repr(self))

    def __str__(self) -> str:
        """Return the string representation of the metric."""
        key_values_str = ", ".join(f"{k}={v}" for k, v in self._key_values.items())
        key_values_part = f"key_values={{{key_values_str}}}" if key_values_str else "key_values={}"
        return (
            f"Metric(unique_id={self.unique_id}, "
            f"descriptor={self._descriptor}, "
            f"value={self.value}, "
            f"short_id={self._short_id}, "
            f"name={self._name}, "
            f"{key_values_part})"
        )

    def __repr__(self) -> str:
        return self.__str__()

    def phase2_init(self, device_id: str, all_metrics: dict[str, Metric]) -> None:
        """Second phase of initializing the metric."""
        assert self._descriptor.name is not None, f"name must be set for topic: {self._descriptor.topic}"
        assert self._descriptor.description is not None, f"description must be set for topic: {self._descriptor.topic}"
        name_temp = ParsedTopic.replace_ids(self._descriptor.name, self._key_values)
        self._name = self._replace_ids(name_temp, device_id, all_metrics)
        # Units referencing another metric are resolved once, at discovery.
        if self._unit_of_measurement is not None and "{" in self._unit_of_measurement:
            unit = self._replace_ids(self._unit_of_measurement, device_id, all_metrics)
            # Volumes the GX shows in imperial gallons are presented in litres instead.
            imperial_gallon = VolumeUnit.IMPERIAL_GALLON.string
            if unit.startswith(imperial_gallon):
                unit = VolumeUnit.LITRE.string + unit.removeprefix(imperial_gallon)
                self._value_scale = LITRES_PER_IMPERIAL_GALLON
                self._value = self._scale_value(self._value)
            self._unit_of_measurement = unit

    def _scale_value(self, value: MetricValue) -> MetricValue:
        """Convert a raw value to the unit chosen at discovery."""
        if self._value_scale is None or not isinstance(value, float):
            return value
        scaled = value * self._value_scale
        precision = self._descriptor.precision
        return scaled if precision is None else round(scaled, precision)

    def _replace_ids(self, orig_str: str, device_id: str, all_metrics: dict[str, Metric]) -> str:
        def replace_match(match: re.Match[str]) -> str:
            moniker = match.group("moniker")
            key, suffix = moniker.split(":", 1)
            assert key, f"Invalid moniker format: {moniker} in topic: {orig_str}"
            assert suffix, f"Invalid moniker format: {moniker} in topic: {orig_str}"
            # The suffix is relative to this device, or the full unique id of a metric on another device.
            metric = all_metrics.get(f"{device_id}_{suffix}") or all_metrics.get(suffix)
            if metric:
                result = str(metric.value)
                self.key_values[key] = result
                return result
            return self.key_values[key]

        temp = replace_complex_ids(orig_str, replace_match)
        if temp != orig_str:
            _LOGGER.debug("Replaced complex placeholders in topic: %s", orig_str)
            return temp

        return ParsedTopic.replace_ids(orig_str, self.key_values)

    def add_dependency(self, formula_metric: FormulaMetric) -> None:
        """Add a dependency to the metric."""
        self._depend_on_me.append(formula_metric)

    def format_value(self, value: MetricValue) -> str:
        """Returns the formatted value of the metric."""
        if value is None:
            return ""
        if isinstance(value, float) and self._descriptor.precision is not None and self._descriptor.precision == 0:
            value = int(value)
        units = self.unit_of_measurement
        if units is None:
            return str(value)
        return f"{value} {units}"

    @property
    def formatted_value(self) -> str:
        """Returns the value of the metric."""
        return self.format_value(self._value)

    @property
    def value(self) -> MetricValue:
        """Returns the value of the metric."""
        return self._value

    @property
    def value_type(self) -> ValueType:
        """Return the declared value type of the metric."""
        assert self._descriptor.value_type is not None
        return self._descriptor.value_type

    @property
    def available(self) -> bool:
        """Return whether the metric source is available."""
        return self._available

    @property
    def nullable(self) -> bool:
        """Return whether None is a valid metric value."""
        return self._descriptor.nullable

    @property
    def short_id(self) -> str:
        """Returns the short id of the metric."""
        return self._short_id

    @property
    def name(self) -> str:
        """Returns the short id of the metric."""
        assert self._name is not None, f"Metric name is None for metric: {self!r}"
        return self._name

    @property
    def generic_name(self) -> str:
        """Returns the generic name of the metric."""
        generic_name = self._descriptor.generic_name
        assert generic_name is not None, f"Metric generic_name is None for metric: {self!r}"
        return generic_name

    @property
    def description(self) -> str:
        """Return the human-readable metric description."""
        description = self._descriptor.description
        assert description is not None, f"Metric description is None for metric: {self!r}"
        return description

    @property
    def generic_short_id(self) -> str:
        """Returns the generic short id of the metric."""
        return self._descriptor.short_id

    @property
    def unit_of_measurement(self) -> str | None:
        """Returns the unit of measurement of the metric."""
        return self._unit_of_measurement

    @property
    def metric_type(self) -> MetricType:
        """Returns the metric type."""
        return self._descriptor.metric_type

    @property
    def metric_nature(self) -> MetricNature:
        """Returns the metric nature."""
        assert self._descriptor.metric_nature is not None
        return self._descriptor.metric_nature

    @property
    def metric_kind(self) -> MetricKind:
        """Returns the device type."""
        return self._descriptor.message_type

    @property
    def precision(self) -> int | None:
        """Returns the precision of the metric."""
        return self._descriptor.precision

    @property
    def main_topic(self) -> bool:
        """Returns whether the metric is the main topic for the device."""
        return self._descriptor.main_topic

    @property
    def unique_id(self) -> str:
        """Return the unique id of the metric."""
        return self._unique_id

    @property
    def key_values(self) -> dict[str, str]:
        """Return the key_values dictionary as read-only."""
        return self._key_values

    @property
    def enum_values(self) -> list[str] | None:
        """Get the enum string values for this metric, if defined."""
        return [e.id for e in self._descriptor.enum] if self._descriptor.enum else None

    @property
    def update_interval_seconds(self) -> int | None:
        """Effective update interval for this metric, resolved once from the hub setting."""
        return self._update_interval_seconds

    @update_interval_seconds.setter
    def update_interval_seconds(self, value: int | None) -> None:
        """Override the update interval for this metric only.

        Lets a consumer give selected metrics a shorter (or longer) interval than the hub-wide
        setting, e.g. a fast lane for a few power values. None disables throttling, 0 notifies
        on every received message. Writable metrics reject positive intervals to avoid
        delaying write confirmations.
        """
        if value is not None and (not math.isfinite(value) or value < 0):
            raise ValueError("update_interval_seconds must be None or a finite number >= 0")
        if value is not None and value > 0 and self._descriptor.message_type in WRITABLE_METRIC_KINDS:
            raise ValueError("Throttling writable metrics would delay write confirmations; use None or 0")
        self._update_interval_seconds = value

    @property
    def on_update(self) -> CallbackOnUpdate | None:
        """Returns the on_update callback."""
        return self._on_update

    @on_update.setter
    def on_update(self, value: CallbackOnUpdate | None) -> None:
        """Set the on_update callback."""
        self._on_update = value

    def _keepalive(
        self,
        force_invalidate: bool,
        log_debug: Callable[..., None],
        stale_timeout: float | None = None,
    ) -> None:
        """Mark stale metrics unavailable or send values that were skipped.

        stale_timeout, when provided, is a number of seconds: if the metric has not been seen
        for longer than that, its source is considered to have stopped publishing and the
        metric is marked unavailable. This relies on the hub periodically forcing a
        full republish, so the timeout must be larger than that republish interval.
        """
        if force_invalidate and self._available:
            log_debug("Metric %s is being forced reset", self.unique_id)
            self._handle_message(self._value, log_debug, update_last_seen=False, available=False)
            return
        if stale_timeout is not None and self._available:
            elapsed = time.monotonic() - self._last_seen
            if elapsed > stale_timeout:
                log_debug(
                    "Metric %s has been silent for %.2fs (> %.2fs), resetting to unavailable",
                    self.unique_id,
                    elapsed,
                    stale_timeout,
                )
                self._handle_message(self._value, log_debug, update_last_seen=False, available=False)
                return
        if self._last_seen > self._last_notified:
            log_debug(
                "Metric %s was last seen at %.2f but last notified at %.2f, re-publishing",
                self.unique_id,
                self._last_seen,
                self._last_notified,
            )
            self._handle_message(self._value, log_debug, update_last_seen=False, force=True)
            return
        log_debug("Metric is active and up-to-date: %s", self.unique_id)

    def _handle_message(
        self,
        value: MetricValue,
        log_debug: Callable[..., None],
        update_last_seen: bool = True,
        force: bool = False,
        available: bool | None = None,
    ) -> None:
        """Handle a message."""
        now = time.monotonic()
        was_available = self._available
        if update_last_seen:
            # New readings are raw; re-sends reuse the already converted stored value.
            value = self._scale_value(value)
            self._last_seen = now
            self._available = True
        elif available is not None:
            self._available = available
        should_notify = False
        update_interval = self._update_interval_seconds

        # In case of zero update frequency, always consider changed when MQTT message is received
        # also if this is the first time the metric is being notified
        if force or update_interval == 0 or self._last_notified == 0:
            should_notify = True
            force = True
        elif value != self._value or self._available != was_available:
            log_debug(
                "Metric %s value changed: %s -> %s %s",
                self.unique_id,
                self._value,
                value,
                self._descriptor.unit_of_measurement or "",
            )
            should_notify = True
            if not was_available and self._available:
                log_debug("Metric became available. forcing it. metric: %s", self.unique_id)
                force = True
            elif self._value is None:
                log_debug("Metric updated to non-None value. forcing it. metric: %s", self.unique_id)
                force = True
        else:
            log_debug(
                "Metric %s value unchanged: %s %s", self.unique_id, value, self._descriptor.unit_of_measurement or ""
            )
        self._value = value

        # In case of non-zero update frequency, respect the update frequency limit only for numerical values
        if (
            not force
            and update_interval is not None
            and isinstance(value, float | int)
            and not isinstance(value, bool)  # bool is a subclass of int, but we only want real numeric sensor values.
        ):
            elapsed = now - self._last_notified
            if elapsed < update_interval:
                _LOGGER.debug(
                    "Update for %s skipped due to frequency limit (%.2fs < %ds)",
                    self.unique_id,
                    elapsed,
                    update_interval,
                )
                should_notify = False
            else:
                # This happens when the last time was before the update frequency passed so now we do really need to notify on it
                should_notify = True

        if should_notify:
            callback = self._on_update
            loop = self._hub._loop
            skip_reason: str | None = None
            if not callable(callback):
                skip_reason = "on_update callback is not registered"
            elif loop is None:
                skip_reason = "event loop is not set"
            elif not loop.is_running():
                skip_reason = "event loop is not running"
            else:
                log_debug(
                    "Scheduling on_update callback for metric %s "
                    "(value=%r, available=%s, last_seen=%.2f, last_notified=%.2f)",
                    self.unique_id,
                    self.value,
                    self.available,
                    self._last_seen,
                    self._last_notified,
                )
                try:
                    loop.call_soon_threadsafe(callback, self, self.value)
                except RuntimeError as exc:
                    # The loop can close between the is_running() check above and this call during shutdown.
                    _LOGGER.debug("Skipping on_update callback for %s: %s", self.unique_id, exc)
                except Exception as exc:
                    _LOGGER.exception("Error scheduling on_update callback for %s: %s", self.unique_id, exc)
                else:
                    self._last_notified = now
            if skip_reason is not None:
                log_debug(
                    "Metric %s update not scheduled: %s (value=%r, available=%s, last_seen=%.2f, last_notified=%.2f)",
                    self.unique_id,
                    skip_reason,
                    self.value,
                    self.available,
                    self._last_seen,
                    self._last_notified,
                )

        for dependency in self._depend_on_me:
            assert self != dependency, f"Circular dependency detected: {self}"
            dependency._handle_formula(log_debug)
