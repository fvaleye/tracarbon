import asyncio
import sys
import time
from abc import ABCMeta
from abc import abstractmethod
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import partial
from threading import Event
from threading import RLock
from threading import Thread
from threading import Timer
from threading import current_thread
from typing import AsyncGenerator
from typing import Awaitable
from typing import Callable
from typing import Dict
from typing import List

from loguru import logger
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field
from pydantic import PrivateAttr

from tracarbon._sampling import collection_samples
from tracarbon.hardwares.energy import EnergyUsageUnit
from tracarbon.hardwares.energy import Power
from tracarbon.hardwares.hardware import HardwareInfo
from tracarbon.locations import Location

_UNITS_OF_POWER = frozenset({EnergyUsageUnit.WATT.value, EnergyUsageUnit.MILLIWATT.value})
_WATT_HOURS = "watt-hours"


class Tag(BaseModel):
    """
    Tag for a metric.
    """

    key: str
    value: str


class Metric(BaseModel):
    """
    Global metric to use for the exporters.
    """

    name: str
    value: Callable[[], Awaitable[float | None]]
    tags: List[Tag] = Field(default_factory=list)
    interval_joules: float | None = None

    def format_name(self, metric_prefix_name: str | None = None, separator: str = ".") -> str:
        """
        Format the name of the metric with a prefix and separator.

        :param metric_prefix_name: the prefix to insert before the separator and the name.
        :param separator: the separator to use between the prefix and the name.
        """
        if metric_prefix_name:
            return f"{metric_prefix_name}{separator}{self.name}"
        return self.name

    def unit(self) -> str | None:
        """
        Get the unit the values of this metric are reported in.

        :return: the unit, or None if the metric declares none
        """
        return next((tag.value for tag in self.tags if tag.key == "units"), None)

    def format_tags(self, separator: str = ":") -> List[str]:
        """
        Format tags with a separator.

        :param separator: the separator to insert between the key and value.
        """
        return [f"{tag.key}{separator}{tag.value}" for tag in self.tags]


class MetricReport(BaseModel):
    """
    MetricReport is a report of the generated metrics.

    A metric reported in watts is power, totalled as the watt-hours total_unit carries. A reading
    with a sensor's energy increment contributes that increment. A sampled reading is held over the time
    since the previous collection reported its series, so a gap is never bridged. Every series
    sharing a metric name is integrated on its own interval.
    """

    exporter_name: str
    metric: "Metric"
    average_interval_in_seconds: float | None = None
    last_report_time: datetime | None = None
    total: float = 0.0
    total_unit: str | None = None
    average: float = 0.0
    minimum: float = sys.float_info.max
    maximum: float = 0.0
    call_count: int = 0

    model_config = ConfigDict(arbitrary_types_allowed=True)

    _measured_at_by_series: Dict[tuple[tuple[str, str], ...], float] = PrivateAttr(default_factory=dict)
    _interval_count: int = PrivateAttr(default=0)

    def _record_the_interval_of(self, series: tuple[tuple[str, str], ...], measured_at: float) -> None:
        """
        Add the interval this series just spanned to the average of the intervals seen, measured
        on the series rather than on the name it shares.

        :param series: the series being reported
        :param measured_at: the time of the reading being recorded
        """
        measured_before = self._measured_at_by_series.get(series)
        if measured_before is None:
            return
        interval = measured_at - measured_before
        self._interval_count += 1
        average = self.average_interval_in_seconds or 0.0
        self.average_interval_in_seconds = average + (interval - average) / self._interval_count

    def _forget_the_series_that_stopped_reporting(self, measured_at: float) -> None:
        """
        Drop the series this collection did not report, so one that comes back opens a new window
        rather than measuring its absence, and the keys of containers that have gone do not pile up.

        :param measured_at: when this collection started
        """
        for series, last_measured_at in list(self._measured_at_by_series.items()):
            if last_measured_at < measured_at:
                del self._measured_at_by_series[series]

    def accumulate(self, metric: "Metric", value: float, measured_at: float) -> None:
        """
        Add one reported value to the running total, the average and the bounds.

        :param metric: the metric the value was reported for
        :param value: the reported value
        :param measured_at: when it was reported, on a clock that only moves forward
        """
        series = tuple(sorted((tag.key, tag.value) for tag in metric.tags))
        unit = metric.unit()
        if unit in _UNITS_OF_POWER:
            measured_before = self._measured_at_by_series.get(series)
            if metric.interval_joules is not None:
                self.total += metric.interval_joules / Power.SECONDS_TO_HOURS_FACTOR
            elif measured_before is not None:
                watts = value / Power.MILLIWATTS_TO_WATT_FACTOR if unit == EnergyUsageUnit.MILLIWATT.value else value
                self.total += Power.watt_hours_from_watts_over(watts=watts, seconds=measured_at - measured_before)
            self.total_unit = _WATT_HOURS
        else:
            self.total += value
            self.total_unit = unit
        self._record_the_interval_of(series=series, measured_at=measured_at)
        self._measured_at_by_series[series] = measured_at

        self.call_count += 1
        self.average += (value - self.average) / self.call_count
        if value < self.minimum:
            self.minimum = value
        if value > self.maximum:
            self.maximum = value


class MetricGenerator(BaseModel):
    """
    MetricGenerator generates metrics for the Exporter.
    """

    metrics: List[Metric]
    platform: str = HardwareInfo.get_platform()
    location: Location | None = None

    def reset(self) -> None:
        """Reset measurement state before a new exporter run."""

    async def generate(self) -> AsyncGenerator[Metric, None]:
        """
        Generate a metric.
        """
        for metric in self.metrics:
            yield metric


def _called_off_the_running_event_loop(function: Callable[[], None]) -> bool:
    """
    Call the function on a worker thread when this thread runs an event loop, since asyncio.run cannot be
    called from a running event loop.

    :param function: the function to call
    :return: whether the function was called, which only happens when this thread runs an event loop
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(function).result()
    return True


class Exporter(BaseModel, metaclass=ABCMeta):
    """The Exporter interface."""

    metric_generators: List[MetricGenerator]
    event: Event | None = None
    stopped: bool = False
    metric_prefix_name: str | None = None
    metric_report: Dict[str, MetricReport] = Field(default_factory=dict)
    _timer: Timer | None = PrivateAttr(default=None)
    _start_lock: RLock = PrivateAttr(default_factory=RLock)
    _run_lock: RLock = PrivateAttr(default_factory=RLock)
    _collection_thread: Thread | None = PrivateAttr(default=None)
    _final_collection_pending: bool = PrivateAttr(default=False)
    _starting: bool = PrivateAttr(default=False)

    model_config = ConfigDict(arbitrary_types_allowed=True)

    @abstractmethod
    async def launch(self, metric_generator: "MetricGenerator") -> None:
        """
        Launch the exporter.
        Add the metric generator to the metric reporter.

        :param metric_generator: the metric generator
        """
        pass

    def _check_start(self, interval_in_seconds: int) -> None:
        if interval_in_seconds <= 0:
            raise ValueError("interval_in_seconds must be greater than zero")
        if self._collection_thread is current_thread():
            raise RuntimeError("Cannot start an exporter from its collection callback")

    def start(self, interval_in_seconds: int) -> None:
        """
        Start the exporter and a dedicated timer configured with the configured timeout.

        :param: interval_in_seconds: the interval for the timer
        """
        self._check_start(interval_in_seconds)
        try:
            if _called_off_the_running_event_loop(partial(self.start, interval_in_seconds)):
                return
        except BaseException:
            self.stop()
            raise
        with self._start_lock:
            self.stop()
            stop_event = Event()

            def _run(scheduled: bool = False) -> None:
                with self._run_lock:
                    if stop_event.is_set():
                        return
                    self._collection_thread = current_thread()
                    self._starting = not scheduled
                    try:
                        asyncio.run(self._launch_all())
                    except Exception:
                        if not scheduled:
                            raise
                        logger.exception(f"The {self.get_name()} exporter failed to collect the metrics.")
                    finally:
                        self._collection_thread = None
                        self._starting = False
                    if not stop_event.is_set():
                        timer = Timer(interval_in_seconds, _run, [True])
                        timer.daemon = True
                        self._timer = timer
                        timer.start()

            with self._run_lock:
                self.stopped = False
                self.event = stop_event
                self.metric_report = dict()
                for metric_generator in self.metric_generators:
                    metric_generator.reset()
                _run()

    def stop(self) -> None:
        """
        Stop scheduling and wait for collection, except when called by that collection.

        :return:
        """
        self.stopped = True
        if self.event:
            self.event.set()
        with self._run_lock:
            timer = self._timer
            if timer is not None:
                timer.cancel()
        if timer is not None and timer is not current_thread():
            timer.join()
            with self._run_lock:
                if self._timer is timer:
                    self._timer = None

    def finish(self) -> None:
        """Stop periodic collection and collect the last interval once."""
        if self._collection_thread is current_thread():
            self.stop()
            return
        if _called_off_the_running_event_loop(self.finish):
            return
        with self._start_lock:
            self._final_collection_pending = self.event is not None and not self.event.is_set() and not self.stopped
            try:
                self.stop()
                if self._final_collection_pending:
                    with self._run_lock:
                        self._collection_thread = current_thread()
                        try:
                            asyncio.run(self._launch_all())
                        finally:
                            self._collection_thread = None
            finally:
                self._final_collection_pending = False

    async def _launch_all(self) -> None:
        """
        Launch the exporter with all the metric generators, then raise the first failure, so a failing generator
        does not keep the others from reporting.
        """
        with collection_samples():
            cycle_started_at = time.monotonic()
            first_failure: Exception | None = None
            for metric_generator in self.metric_generators:
                logger.debug(f"Running MetricGenerator[{metric_generator}].")
                try:
                    await self.launch(metric_generator=metric_generator)
                except Exception as failure:
                    if first_failure is None:
                        first_failure = failure
                    elif not self._starting:
                        logger.exception(
                            f"The {self.get_name()} exporter failed to collect the {type(metric_generator).__name__} "
                            "metrics."
                        )
            for metric_report in self.metric_report.values():
                metric_report._forget_the_series_that_stopped_reporting(measured_at=cycle_started_at)
            if first_failure is not None:
                raise first_failure

    async def add_metric_to_report(self, metric: "Metric", value: float) -> "MetricReport":
        """
        Add the generated metric to the report asynchronously.

        :param metric: the metric to add
        :param value: the metric value to add
        :return:
        """

        if metric.name not in self.metric_report:
            self.metric_report[metric.name] = MetricReport(exporter_name=self.get_name(), metric=metric)
        metric_report = self.metric_report[metric.name]
        now = datetime.now()
        metric_report.accumulate(metric=metric, value=value, measured_at=time.monotonic())
        metric_report.last_report_time = now
        return metric_report

    @classmethod
    @abstractmethod
    def get_name(cls) -> str:
        """
        Get the name of the exporter.

        :return: the Exporter's name
        """
        pass
