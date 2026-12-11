"""Persistence for cumulative formula energy totals."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, cast

from .constants import MetricNature
from .formula_common import LRSLastReading

if TYPE_CHECKING:
    from .formula_metric import FormulaMetric

_LOGGER = logging.getLogger(__name__)
_INTERVAL_SECONDS = 60 * 5  # 5 minutes between flushes. This is the maximum interval we will go back in case of crash
_VERSION = 1
# Every cumulative formula integrates power with LRSLastReading state.
_TOTALS = {MetricNature.TOTAL, MetricNature.TOTAL_INCREASING}


class _NewerVersionError(ValueError):
    """Written by a newer library; keep it for when that version returns."""


class Checkpoint:
    """One writer per Hub; the MQTT thread only registers new formula metrics."""

    def __init__(self, path: str) -> None:
        self._path = Path(path)
        self._saved: dict[str, float] = {}
        self._metrics: dict[str, FormulaMetric] = {}
        self._stopping = asyncio.Event()
        self._writer: asyncio.Task[None] | None = None
        # Rewrite damaged content on the next save even if no total changes.
        self._repair = False

    async def start(self) -> None:
        """Read before MQTT starts, even if the installation ID is not yet known."""
        if self._writer is not None:
            return
        try:
            self._saved = await asyncio.to_thread(self._read)
        except FileNotFoundError:
            self._saved = {}
        except (OSError, _NewerVersionError) as exc:
            _LOGGER.warning("Cannot read energy checkpoint %s; leaving it untouched: %s", self._path, exc)
            return
        except (ValueError, RecursionError) as exc:
            _LOGGER.warning(
                "Ignoring damaged energy checkpoint %s; it will be replaced on the next save: %s", self._path, exc
            )
            self._saved = {}
            self._repair = True
        self._stopping.clear()
        self._writer = asyncio.create_task(self._run())

    def _read(self) -> dict[str, float]:
        data: object = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("expected a checkpoint object")
        document = cast("dict[str, object]", data)
        version = document.get("version")
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise ValueError("invalid checkpoint version")
        if version > _VERSION:
            raise _NewerVersionError(f"unsupported checkpoint version {version}")
        totals = document.get("totals")
        if not isinstance(totals, dict):
            raise ValueError("expected a mapping of energy totals")
        result: dict[str, float] = {}
        for key, value in cast("dict[str, object]", totals).items():
            if isinstance(value, bool) or not isinstance(value, float | int) or not 0 <= value <= sys.float_info.max:
                _LOGGER.warning("Ignoring invalid energy total for %s in %s", key, self._path)
                self._repair = True
                continue
            result[key] = float(value)
        return result

    def track(self, metric: FormulaMetric) -> None:
        """Seed once, before the metric's first evaluation or notification."""
        if self._writer is None or metric.metric_nature not in _TOTALS:
            return
        key = f"{metric._device._installation_id}/{metric.unique_id}"
        if key in self._saved:
            metric.transient_state = LRSLastReading(timestamp=None, value=None, accumulated_value=self._saved[key])
        self._metrics[key] = metric

    async def stop(self) -> None:
        """After MQTT stops, let the same writer take one final snapshot."""
        if self._writer is not None:
            self._stopping.set()
            await asyncio.shield(self._writer)
            self._writer = None

    async def _run(self) -> None:
        while True:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), timeout=_INTERVAL_SECONDS)
            # If stop arrives during a write, take a fresh snapshot on the next pass.
            stopping = self._stopping.is_set()
            await asyncio.to_thread(self._flush)
            if stopping:
                return

    def _flush(self) -> None:
        totals = self._saved.copy()
        # Discovery can register a metric while the writer is running. Each formula
        # update replaces its reading as a unit, independently of display rounding.
        for key, metric in self._metrics.copy().items():
            reading = metric.transient_state
            if isinstance(reading, LRSLastReading) and math.isfinite(reading.accumulated_value):
                totals[key] = reading.accumulated_value
        if totals == self._saved and not self._repair:
            return
        try:
            self._write(totals)
        except OSError as exc:
            _LOGGER.warning("Cannot write energy checkpoint %s: %s", self._path, exc)
        else:
            self._saved = totals
            self._repair = False

    def _write(self, totals: dict[str, float]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self._path.parent, delete=False) as temp:
                temp_path = Path(temp.name)
                json.dump({"version": _VERSION, "totals": totals}, temp, allow_nan=False)
                temp.flush()
                os.fsync(temp.fileno())
            temp_path.replace(self._path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
