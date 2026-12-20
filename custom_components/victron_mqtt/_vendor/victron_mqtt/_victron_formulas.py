"""Victron formula implementations."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._victron_enums import (
    ChargeSchedule,
    DVCCMode,
    ESSModeHub4,
    ESSState,
    ESSUserMode,
    GenericOnOff,
    PreferRenewableEnergyEnum,
)
from .constants import MetricKind, MetricType
from .data_classes import GpsLocation
from .formula_common import left_riemann_sum_internal
from .writable_metric import WritableMetric

if TYPE_CHECKING:
    from .constants import FormulaTransientState
    from .metric import Metric


def system_dc_battery_discharge_power(
    depends_on: dict[str, Metric], transient_state: FormulaTransientState | None
) -> tuple[float, FormulaTransientState] | None:
    """Calculate the system DC battery discharge power in kWh."""

    def adjust_power_for_discharging(current_power: float) -> float:
        return 0.0 if current_power > 0 else current_power * -1 / 1000

    return left_riemann_sum_internal(depends_on, adjust_power_for_discharging, transient_state)


def system_dc_battery_charge_power(
    depends_on: dict[str, Metric], transient_state: FormulaTransientState | None
) -> tuple[float, FormulaTransientState] | None:
    """Calculate the system DC battery charge power in kWh."""

    def adjust_power_for_charging(current_power: float) -> float:
        if current_power < 0:
            current_power = 0.0  # Only consider charging power for energy accumulation
        return current_power / 1000

    return left_riemann_sum_internal(depends_on, adjust_power_for_charging, transient_state)


def left_riemann_sum(
    depends_on: dict[str, Metric], transient_state: FormulaTransientState | None
) -> tuple[float, FormulaTransientState] | None:
    """Calculate the left Riemann sum in kWh."""

    def adjust(val: float) -> float:
        return val / 1000  # Convert to kW

    return left_riemann_sum_internal(depends_on, adjust, transient_state)


def schedule_charge_enabled(
    depends_on: dict[str, Metric], _transient_state: FormulaTransientState | None
) -> tuple[GenericOnOff | None, None]:
    """Determine if schedule charge is enabled."""

    assert len(depends_on) == 1, "Expected exactly one input metric for schedule_charge_enabled"
    metric = next(iter(depends_on.values()))
    value = metric.value
    if value is None:
        return None, None
    assert isinstance(value, ChargeSchedule)
    assert isinstance(value.code, int)

    ret_val = GenericOnOff.ON if value.code >= 0 else GenericOnOff.OFF
    return ret_val, None


def schedule_charge_enabled_set(
    value: str | GenericOnOff, depends_on: dict[str, Metric], _transient_state: FormulaTransientState | None
) -> tuple[GenericOnOff, None]:
    """Set schedule charge enabled state."""

    assert len(depends_on) == 1, "Expected exactly one input metric for schedule_charge_enabled"
    enabled: GenericOnOff | None = (
        value if isinstance(value, GenericOnOff) else GenericOnOff.from_id_or_string(value)
    )  # Support both the int value and the enum itself
    assert enabled is not None, "Failed to determine enabled state"
    metric = next(iter(depends_on.values()))
    assert isinstance(metric, WritableMetric), "Expected WritableMetric for schedule_charge_enabled_set"
    assert isinstance(metric.value, ChargeSchedule), "Expected ChargeSchedule for schedule_charge_enabled_set.value"
    schedule_value = metric.value
    schedule_code = schedule_value.code
    assert isinstance(schedule_code, int), "Expected integer code for ChargeSchedule"
    if enabled == GenericOnOff.ON:
        if schedule_value == ChargeSchedule.DISABLED_SUNDAY:
            metric.set(ChargeSchedule.SUNDAY)  # No idea why they didnt choose non zero for Sunday
        elif schedule_code < 0:
            metric.set(ChargeSchedule.from_code(abs(schedule_code)))
    elif schedule_value == ChargeSchedule.SUNDAY:
        metric.set(ChargeSchedule.DISABLED_SUNDAY)  # No idea why they didnt choose non zero for Sunday
    elif schedule_code >= 0:
        metric.set(ChargeSchedule.from_code(-abs(schedule_code)))

    return enabled, None


def dvcc_enabled(
    depends_on: dict[str, Metric], _transient_state: FormulaTransientState | None
) -> tuple[GenericOnOff | None, None]:
    """Derive DVCC on/off from Settings/Services/Bol (bit 0 = enabled)."""
    metric = next(iter(depends_on.values()))
    metric_value = metric.value
    if metric_value is None:
        return None, None
    assert isinstance(metric_value, DVCCMode | str | float | int)
    code = int(metric_value.code) if isinstance(metric_value, DVCCMode) else int(metric_value)
    return (GenericOnOff.ON if code & 1 else GenericOnOff.OFF), None


def dvcc_enabled_set(
    value: str, depends_on: dict[str, Metric], _transient_state: FormulaTransientState | None
) -> tuple[GenericOnOff, None]:
    """Toggle DVCC by writing 0 or 1 to the hidden Bol SELECT.

    When the system/BMS has forced DVCC (bit 1 set), the write is ignored
    and the current forced state is returned unchanged.
    """
    enabled = value if isinstance(value, GenericOnOff) else GenericOnOff.from_id_or_string(value)
    assert enabled is not None, "Failed to determine DVCC enabled state"
    metric = next(iter(depends_on.values()))
    assert isinstance(metric, WritableMetric), "Expected WritableMetric for dvcc_enabled_set"
    # Do not override BMS/system-forced state (FORCED_OFF=2, FORCED_ON=3)
    metric_value = metric.value
    assert metric_value is None or isinstance(metric_value, DVCCMode | str | float | int)
    current_code = int(metric_value.code) if isinstance(metric_value, DVCCMode) else int(metric_value or 0)
    if current_code & 2:
        # Forced by system — return current state without writing
        return (GenericOnOff.ON if current_code & 1 else GenericOnOff.OFF), None
    metric.set(DVCCMode.ON if enabled == GenericOnOff.ON else DVCCMode.OFF)
    return enabled, None


def dvcc_state(
    depends_on: dict[str, Metric], _transient_state: FormulaTransientState | None
) -> tuple[DVCCMode | None, None]:
    """Pass through the full DVCC state (Off, On, Forced off, Forced on)."""
    metric = next(iter(depends_on.values()))
    metric_value = metric.value
    if metric_value is None:
        return None, None
    if isinstance(metric_value, DVCCMode):
        return metric_value, None
    assert isinstance(metric_value, str | float | int)
    return DVCCMode.from_code(int(metric_value)), None


def ess_batterylife_state(
    depends_on: dict[str, Metric], _transient_state: FormulaTransientState | None
) -> tuple[ESSState | None, None]:
    """Pass through the BatteryLife state from the hidden SELECT as a read-only SENSOR."""
    metric = next(iter(depends_on.values()))
    metric_value = metric.value
    if metric_value is None:
        return None, None
    if isinstance(metric_value, ESSState):
        return metric_value, None
    assert isinstance(metric_value, str | float | int)
    return ESSState.from_code(int(metric_value)), None


def gps_location(
    depends_on: dict[str, Metric],
    _transient_state: FormulaTransientState | None,
) -> tuple[GpsLocation | None, None]:
    """Combine GPS metrics into a single GpsLocation. Returns None when there is no GPS fix.

    Matches dependencies by MetricType so this works generically for any
    device type that provides location sensors (gps, ev, etc.).
    """
    lat_metric = None
    lon_metric = None
    fix_metric = None
    alt_metric = None
    course_metric = None
    speed_metric = None
    utc_time_metric = None
    for metric in depends_on.values():
        mt = metric.metric_type
        if mt == MetricType.LATITUDE:
            lat_metric = metric
        elif mt == MetricType.LONGITUDE:
            lon_metric = metric
        elif mt == MetricType.ALTITUDE:
            alt_metric = metric
        elif mt == MetricType.HEADING:
            course_metric = metric
        elif mt == MetricType.SPEED:
            speed_metric = metric
        elif mt == MetricType.TIME:
            utc_time_metric = metric
        elif metric.metric_kind == MetricKind.BINARY_SENSOR:
            fix_metric = metric

    if lat_metric is None or lon_metric is None:
        return None, None
    if lat_metric.value is None or lon_metric.value is None:
        return None, None

    # No fix means position is unreliable
    if fix_metric is not None and fix_metric.value == GenericOnOff.OFF:
        return None, None

    latitude = lat_metric.value
    longitude = lon_metric.value
    altitude = alt_metric.value if alt_metric else None
    course = course_metric.value if course_metric else None
    speed = speed_metric.value if speed_metric else None
    utc_time = utc_time_metric.value if utc_time_metric else None
    assert isinstance(latitude, float | int)
    assert isinstance(longitude, float | int)
    assert altitude is None or isinstance(altitude, float | int)
    assert course is None or isinstance(course, float | int)
    assert speed is None or isinstance(speed, float | int)
    assert utc_time is None or isinstance(utc_time, int)

    return GpsLocation(
        latitude=latitude,
        longitude=longitude,
        altitude=altitude,
        course=course,
        speed=speed,
        utc_time=utc_time,
    ), None


def ess_user_mode(
    depends_on: dict[str, Metric], _transient_state: FormulaTransientState | None
) -> tuple[ESSUserMode | None, None]:
    """Derive the user-facing ESS mode from BatteryLife/State and Hub4Mode.

    Per Victron docs (https://github.com/victronenergy/venus/wiki/dbus#settings):
    - BatteryLife/State 1..8 = Optimized with BatteryLife
    - BatteryLife/State 9 = Keep batteries charged
    - BatteryLife/State 10..12 = Optimized without BatteryLife
    - Hub4Mode 3 = External control
    """
    state_metric = None
    hub4_metric = None
    for metric in depends_on.values():
        if metric.generic_short_id == "system_ess_batterylife_state_full":
            state_metric = metric
        elif metric.generic_short_id == "system_ess_mode":
            hub4_metric = metric

    # External control is determined by Hub4Mode = 3, independent of BatteryLife/State
    if hub4_metric is not None and hub4_metric.value == ESSModeHub4.EXTERNAL_CONTROL:
        return ESSUserMode.EXTERNAL_CONTROL, None

    if state_metric is None or state_metric.value is None:
        return None, None

    state_value = state_metric.value
    assert isinstance(state_value, ESSState | str | float | int)
    code = int(state_value.code) if isinstance(state_value, ESSState) else int(state_value)

    if code == 0:
        # 0 = BatteryLife disabled; only meaningful together with Hub4Mode 3 (handled above)
        return None, None
    if code == 9:
        return ESSUserMode.KEEP_BATTERIES_CHARGED, None
    if code >= 10:
        return ESSUserMode.OPTIMIZED_NO_BATTERY_LIFE, None
    # Values 1-8 are all sub-states of Optimized with BatteryLife
    return ESSUserMode.OPTIMIZED_BATTERY_LIFE, None


def ess_user_mode_set(
    value: str, depends_on: dict[str, Metric], _transient_state: FormulaTransientState | None
) -> tuple[ESSUserMode, None]:
    """Set the ESS user mode by writing to both BatteryLife/State and Hub4Mode.

    Per Victron docs:
    - Optimized (with BatteryLife): write 1 to BatteryLife/State, keep Hub4Mode at 1 or 2
    - Optimized (without BatteryLife): write 10 to BatteryLife/State, keep Hub4Mode at 1 or 2
    - Keep batteries charged: write 9 to BatteryLife/State, keep Hub4Mode at 1 or 2
    - External control: write 3 to Hub4Mode
    """
    mode: ESSUserMode | None = value if isinstance(value, ESSUserMode) else ESSUserMode.from_id_or_string(value)
    assert mode is not None, "Failed to determine ESS user mode"

    state_metric = None
    hub4_metric = None
    for metric in depends_on.values():
        if metric.generic_short_id == "system_ess_batterylife_state_full":
            state_metric = metric
        elif metric.generic_short_id == "system_ess_mode":
            hub4_metric = metric

    assert hub4_metric is not None, "Hub4Mode metric not found"
    assert isinstance(hub4_metric, WritableMetric), "Hub4Mode must be writable"
    if mode == ESSUserMode.EXTERNAL_CONTROL:
        hub4_metric.set(ESSModeHub4.EXTERNAL_CONTROL)
    else:
        # BatteryLife/State is an optional dependency; only external control can be set without it.
        # Check before any write so Hub4Mode is not changed when the requested mode cannot be applied.
        if not isinstance(state_metric, WritableMetric):
            raise ValueError(f"ESS mode {mode.id} needs BatteryLife/State, which this installation does not publish")
        # Ensure Hub4Mode is not External control; preserve phase compensation setting
        if hub4_metric.value == ESSModeHub4.EXTERNAL_CONTROL:
            hub4_metric.set(ESSModeHub4.PHASE_COMPENSATION_ENABLED)

        if mode == ESSUserMode.OPTIMIZED_BATTERY_LIFE:
            state_metric.set(ESSState.WITH_BATTERY_LIFE)
        elif mode == ESSUserMode.OPTIMIZED_NO_BATTERY_LIFE:
            state_metric.set(ESSState.SELF_CONSUMPTION_SOC_ABOVE_MIN)
        elif mode == ESSUserMode.KEEP_BATTERIES_CHARGED:
            state_metric.set(ESSState.KEEP_BATTERIES_CHARGED)

    return mode, None


def prefer_renewable_energy(
    depends_on: dict[str, Metric], _transient_state: FormulaTransientState | None
) -> tuple[GenericOnOff | None, None]:
    """Derive a binary switch from the PreferRenewableEnergy raw state.

    See https://github.com/victronenergy/venus/issues/1052
    - 0 (Full charge active) → OFF (override in progress, charging fully)
    - 1 (Renewable priority) → ON (solar/wind priority active)
    - 2 (Overridden by generator) → None (unavailable, user cannot control)
    """
    assert len(depends_on) == 1, "Expected exactly one input metric for prefer_renewable_energy"
    metric = next(iter(depends_on.values()))
    if metric.value is None:
        return None, None

    if metric.value == PreferRenewableEnergyEnum.OVERRIDDEN:
        return None, None
    if metric.value == PreferRenewableEnergyEnum.RENEWABLE_PRIORITY:
        return GenericOnOff.ON, None
    return GenericOnOff.OFF, None


def prefer_renewable_energy_set(
    value: str, depends_on: dict[str, Metric], _transient_state: FormulaTransientState | None
) -> tuple[GenericOnOff, None]:
    """Set PreferRenewableEnergy by writing to the raw metric.

    - ON → write RENEWABLE_PRIORITY (1) to cancel full charge / keep renewable priority
    - OFF → write FULL_CHARGE_ACTIVE (0) to trigger a one-time full charge
    """
    assert len(depends_on) == 1, "Expected exactly one input metric for prefer_renewable_energy_set"
    enabled: GenericOnOff | None = value if isinstance(value, GenericOnOff) else GenericOnOff.from_id_or_string(value)
    assert enabled is not None, "Failed to determine enabled state"

    metric = next(iter(depends_on.values()))
    assert isinstance(metric, WritableMetric), "Expected WritableMetric for prefer_renewable_energy_set"

    if enabled == GenericOnOff.ON:
        metric.set(PreferRenewableEnergyEnum.RENEWABLE_PRIORITY)
    else:
        metric.set(PreferRenewableEnergyEnum.FULL_CHARGE_ACTIVE)

    return enabled, None


def pv_current(
    depends_on: dict[str, Metric], _transient_state: FormulaTransientState | None
) -> tuple[float, None] | None:
    """Calculate PV current from power and voltage (I = P / V).

    Since /Pv/x/I topics are deprecated in Venus OS, this formula derives
    PV current by dividing PV power by PV voltage.
    """
    power_metric = None
    voltage_metric = None
    for metric in depends_on.values():
        if metric.metric_type == MetricType.POWER:
            power_metric = metric
        elif metric.metric_type == MetricType.VOLTAGE:
            voltage_metric = metric

    if power_metric is None or voltage_metric is None:
        return None
    power = power_metric.value
    voltage = voltage_metric.value
    if power is None or voltage is None:
        return None
    assert isinstance(power, float | int)
    assert isinstance(voltage, float | int)
    if voltage == 0:
        return None

    return power / voltage, None
