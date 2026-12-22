import asyncio
import os
import signal
import sys
from threading import Event
from threading import Thread
from threading import Timer
from threading import current_thread
from types import SimpleNamespace

import psutil
import pytest

import tracarbon.exporters.exporter as exporter_module
from tracarbon import Country
from tracarbon import MetricGenerator
from tracarbon.exporters import JSONExporter
from tracarbon.exporters import Metric
from tracarbon.exporters import MetricReport
from tracarbon.exporters import StdoutExporter
from tracarbon.exporters import Tag
from tracarbon.hardwares import EnergyUsageUnit


def test_exporter_rejects_a_nonpositive_interval_without_disturbing_collection():
    async def sample() -> float:
        return 1.0

    exporter = StdoutExporter(metric_generators=[MetricGenerator(metrics=[Metric(name="sample", value=sample)])])
    try:
        exporter.start(interval_in_seconds=3600)
        event, report = exporter.event, exporter.metric_report

        with pytest.raises(ValueError, match="interval_in_seconds"):
            exporter.start(interval_in_seconds=0)

        assert exporter.event is event
        assert not event.is_set()
        assert exporter.metric_report is report
        assert report["sample"].call_count == 1
    finally:
        exporter.stop()


def test_exporter_restarts_periodic_collection_and_can_stop_from_a_callback(instant_timer):
    collected = Event()
    readings = []
    sampling_threads = []

    async def sample() -> float:
        readings.append(1.0)
        if len(readings) == 2:
            sampling_threads.append(current_thread())
            exporter.stop()
            collected.set()
        return 1.0

    exporter = StdoutExporter(metric_generators=[MetricGenerator(metrics=[Metric(name="sample", value=sample)])])
    for _ in range(2):
        readings.clear()
        collected.clear()
        try:
            exporter.start(interval_in_seconds=1)
            assert collected.wait(timeout=2)
        finally:
            exporter.stop()
        sampling_threads[-1].join(timeout=2)
        assert exporter.metric_report["sample"].call_count == 2


@pytest.mark.parametrize("restart", [False, True])
def test_exporter_settles_an_active_sample_before_stopping_or_restarting(mocker, restart):
    sampling = Event()
    release_sample = Event()
    stop_requested = Event()
    stopped = Event()
    readings = []

    async def sample() -> float:
        if readings:
            sampling.set()
            release_sample.wait(timeout=2)
        readings.append(1.0)
        return 1.0

    exporter = StdoutExporter(metric_generators=[MetricGenerator(metrics=[Metric(name="sample", value=sample)])])
    exporter.start(interval_in_seconds=1)
    assert sampling.wait(timeout=2)
    previous_report = exporter.metric_report
    timer = exporter._timer
    set_stop_event = exporter.event.set

    def request_stop() -> None:
        set_stop_event()
        stop_requested.set()

    mocker.patch.object(exporter.event, "set", side_effect=request_stop)

    def stop() -> None:
        if restart:
            exporter.start(interval_in_seconds=3600)
        else:
            exporter.stop()
        stopped.set()

    stopping = Thread(target=stop)
    stopping.start()
    try:
        assert stop_requested.wait(timeout=2)
        assert not stopped.wait(timeout=0.05)
    finally:
        release_sample.set()
        stopping.join(timeout=2)
        timer.join(timeout=2)
        exporter.stop()

    assert stopped.is_set()
    assert previous_report["sample"].call_count == 2
    assert exporter.metric_report["sample"].call_count == (1 if restart else 2)
    assert not timer.is_alive()


@pytest.mark.parametrize("exporter_type", [JSONExporter, StdoutExporter])
def test_exporter_start_raises_when_its_first_collection_fails(tmp_path, exporter_type):
    async def sample() -> float:
        raise OSError("sensor unavailable")

    exporter = exporter_type(
        path=str(tmp_path / "metrics.json"),
        metric_generators=[MetricGenerator(metrics=[Metric(name="sample", value=sample)])],
    )
    try:
        with pytest.raises(OSError, match="sensor unavailable"):
            exporter.start(interval_in_seconds=1)
        assert exporter._timer is None
    finally:
        exporter.stop()


def test_exporter_logs_the_other_failures_of_its_final_collection(mocker, caplog):
    mocker.patch.object(
        StdoutExporter, "launch", side_effect=[None, None, OSError("first failure"), OSError("second failure")]
    )
    exporter = StdoutExporter(metric_generators=[MetricGenerator(metrics=[]), MetricGenerator(metrics=[])])
    exporter.start(interval_in_seconds=60)

    with pytest.raises(OSError, match="first failure"):
        exporter.finish()

    assert "second failure" in caplog.text


def test_exporter_keeps_collecting_after_a_failed_periodic_cycle(tmp_path, caplog, instant_timer):
    collected_after_the_failure = Event()
    readings = []

    async def sample() -> float:
        readings.append(1.0)
        if len(readings) == 2:
            raise OSError("transient sensor read failure")
        if len(readings) == 3:
            collected_after_the_failure.set()
        return 1.0

    exporter = JSONExporter(
        path=str(tmp_path / "metrics.json"),
        metric_generators=[MetricGenerator(metrics=[Metric(name="sample", value=sample)])],
    )
    try:
        exporter.start(interval_in_seconds=1)
        assert collected_after_the_failure.wait(timeout=2)
    finally:
        exporter.stop()

    assert "transient sensor read failure" in caplog.text


def test_exporter_keeps_collecting_the_other_generators_while_one_keeps_failing(tmp_path, instant_timer):
    healthy_collected_while_the_other_failed = Event()
    failing_readings = []
    healthy_readings = []

    async def failing_sample() -> float:
        failing_readings.append(1.0)
        if len(failing_readings) > 1:
            raise OSError("sensor unavailable")
        return 1.0

    async def healthy_sample() -> float:
        healthy_readings.append(1.0)
        if len(healthy_readings) == 3:
            healthy_collected_while_the_other_failed.set()
        return 1.0

    exporter = JSONExporter(
        path=str(tmp_path / "metrics.json"),
        metric_generators=[
            MetricGenerator(metrics=[Metric(name="failing", value=failing_sample)]),
            MetricGenerator(metrics=[Metric(name="healthy", value=healthy_sample)]),
        ],
    )
    try:
        exporter.start(interval_in_seconds=1)
        assert healthy_collected_while_the_other_failed.wait(timeout=2)
    finally:
        exporter.stop()


@pytest.mark.parametrize("inside_an_event_loop", [False, True])
def test_exporter_starts_and_finishes_with_or_without_a_running_event_loop(inside_an_event_loop):
    async def sample() -> float:
        return 1.0

    exporter = StdoutExporter(metric_generators=[MetricGenerator(metrics=[Metric(name="sample", value=sample)])])

    def measure() -> None:
        exporter.start(interval_in_seconds=3600)
        exporter.finish()

    async def measure_inside_an_event_loop() -> None:
        measure()

    try:
        if inside_an_event_loop:
            asyncio.run(measure_inside_an_event_loop())
        else:
            measure()
    finally:
        exporter.stop()

    assert exporter.metric_report["sample"].call_count == 2


@pytest.mark.darwin
@pytest.mark.linux
def test_exporter_stops_when_start_is_interrupted_inside_an_event_loop():
    interrupted = Event()

    async def sample() -> float:
        os.kill(os.getpid(), signal.SIGINT)
        assert interrupted.wait(timeout=2)
        return 1.0

    def interrupt(signum, frame):
        interrupted.set()
        signal.default_int_handler(signum, frame)

    exporter = StdoutExporter(metric_generators=[MetricGenerator(metrics=[Metric(name="sample", value=sample)])])

    async def start() -> None:
        previous_handler = signal.signal(signal.SIGINT, interrupt)
        try:
            with pytest.raises(KeyboardInterrupt):
                exporter.start(interval_in_seconds=3600)
        finally:
            signal.signal(signal.SIGINT, previous_handler)

    try:
        asyncio.run(start())
        assert exporter.stopped
        assert exporter._timer is None
    finally:
        exporter.stop()


def test_exporter_rejects_restarting_from_a_collection_callback():
    async def sample() -> float:
        with pytest.raises(RuntimeError, match="collection callback"):
            exporter.start(interval_in_seconds=1)
        return 1.0

    exporter = StdoutExporter(metric_generators=[MetricGenerator(metrics=[Metric(name="sample", value=sample)])])
    try:
        exporter.start(interval_in_seconds=3600)
    finally:
        exporter.stop()

    assert exporter.metric_report["sample"].call_count == 1


def test_exporter_serializes_concurrent_starts(mocker):
    first_start_stopped = Event()
    second_start_stopped = Event()
    publish_first_start = Event()
    timers = []
    exporter = StdoutExporter(metric_generators=[])
    original_stop = StdoutExporter.stop

    def stop_before_start() -> None:
        original_stop(exporter)
        if first_start_stopped.is_set():
            second_start_stopped.set()
        else:
            first_start_stopped.set()
            publish_first_start.wait(timeout=2)

    def create_timer(*args):
        timer = Timer(*args)
        timers.append(timer)
        return timer

    mocker.patch.object(StdoutExporter, "stop", side_effect=stop_before_start)
    mocker.patch("tracarbon.exporters.exporter.Timer", side_effect=create_timer)
    first_start = Thread(target=exporter.start, args=(3600,))
    second_start = Thread(target=exporter.start, args=(3600,))
    first_start.start()
    try:
        assert first_start_stopped.wait(timeout=2)
        second_start.start()
        assert not second_start_stopped.wait(timeout=0.05)
        publish_first_start.set()
        first_start.join(timeout=2)
        second_start.join(timeout=2)
        original_stop(exporter)
        assert len(timers) == 2
        assert all(not timer.is_alive() for timer in timers)
    finally:
        publish_first_start.set()
        first_start.join(timeout=2)
        if second_start.ident is not None:
            second_start.join(timeout=2)
        for timer in timers:
            timer.cancel()
            timer.join(timeout=2)


def test_exporters_should_run_and_print_the_metrics(mocker, caplog):
    async def get_memory_usage() -> float:
        return psutil.virtual_memory()[2]

    interval_in_seconds = 1
    mocker.patch.object(
        Country,
        "get_location",
        return_value=Country(name="fr", co2g_kwh=50.0),
    )
    memory_metric = Metric(
        name="test_metric_1",
        value=get_memory_usage,
        tags=[Tag(key="test", value="tags")],
    )
    metric_generator = MetricGenerator(metrics=[memory_metric])

    metric_generators = [metric_generator]
    exporter = StdoutExporter(quit=True, metric_generators=metric_generators)
    exporter.start(interval_in_seconds=interval_in_seconds)
    exporter.stop()

    assert memory_metric.name in caplog.text
    assert str(memory_metric.value) in caplog.text
    assert str(memory_metric.tags) in caplog.text
    assert exporter.metric_report["test_metric_1"].exporter_name == StdoutExporter.get_name()
    assert exporter.metric_report["test_metric_1"].metric == memory_metric
    assert exporter.metric_report["test_metric_1"].total > 0
    assert exporter.metric_report["test_metric_1"].average > 0
    assert exporter.metric_report["test_metric_1"].minimum < sys.float_info.max
    assert exporter.metric_report["test_metric_1"].maximum > 0
    assert exporter.metric_report["test_metric_1"].call_count == 1
    assert exporter.metric_report["test_metric_1"].last_report_time is not None
    assert exporter.metric_report["test_metric_1"].average_interval_in_seconds is None


def test_metric_name_and_tags_format():
    async def get_memory_usage() -> float:
        return psutil.virtual_memory()[2]

    metric = Metric(
        name="test_metric_2",
        value=get_memory_usage,
        tags=[Tag(key="test", value="tags")],
    )
    expected_name = "tracarbon_test_metric_2"
    expected_name_without_prefix = "test_metric_2"
    expected_tags = ["test:tags"]

    metric_name = metric.format_name(metric_prefix_name="tracarbon", separator="_")
    metric_name_without_prefix = metric.format_name(separator="_")
    metric_tags = metric.format_tags(separator=":")

    assert metric_name == expected_name
    assert expected_name_without_prefix == metric_name_without_prefix
    assert metric_tags == expected_tags


async def test_metric_generator_generate():
    async def get_memory_usage() -> float:
        return psutil.virtual_memory()[2]

    metric = Metric(
        name="test_metric_2",
        value=get_memory_usage,
        tags=[Tag(key="test", value="tags")],
    )
    metrics = [metric]

    metric_generated = await MetricGenerator(metrics=metrics).generate().__anext__()

    assert metric_generated.name == "test_metric_2"


def _metric(units: str = EnergyUsageUnit.WATT.value, **tags) -> Metric:
    async def a_reading() -> float:
        return 60.0

    return Metric(
        name="test_power_metric",
        value=a_reading,
        tags=[Tag(key="units", value=units)] + [Tag(key=k, value=v) for k, v in tags.items()],
    )


def test_metric_report_totals_power_as_the_energy_it_delivered():
    power_metric = _metric()
    report = MetricReport(exporter_name=StdoutExporter.get_name(), metric=power_metric)

    report.accumulate(metric=power_metric, value=60.0, measured_at=0.0)

    assert report.total == 0.0
    assert report.total_unit == "watt-hours"

    report.accumulate(metric=power_metric, value=60.0, measured_at=60.0)

    assert report.total == 1.0
    assert report.average == 60.0


def test_metric_report_totals_power_reported_in_milliwatts():
    milliwatt_metric = _metric(units=EnergyUsageUnit.MILLIWATT.value)
    report = MetricReport(exporter_name=StdoutExporter.get_name(), metric=milliwatt_metric)
    sixty_watts_in_milliwatts = 60000.0
    a_minute_of_sixty_watts_in_watt_hours = 1.0

    report.accumulate(metric=milliwatt_metric, value=sixty_watts_in_milliwatts, measured_at=0.0)
    report.accumulate(metric=milliwatt_metric, value=sixty_watts_in_milliwatts, measured_at=60.0)

    assert report.total == a_minute_of_sixty_watts_in_watt_hours


def test_metric_report_totals_every_series_that_shares_a_metric_name():
    first_container = _metric(container_name="first")
    second_container = _metric(container_name="second")
    report = MetricReport(exporter_name=StdoutExporter.get_name(), metric=first_container)
    a_watt_hour_from_each_of_the_two_series = 2.0

    report.accumulate(metric=first_container, value=60.0, measured_at=0.0)
    report.accumulate(metric=second_container, value=60.0, measured_at=0.0)
    report.accumulate(metric=first_container, value=60.0, measured_at=60.0)
    report.accumulate(metric=second_container, value=60.0, measured_at=60.0)

    assert report.total == a_watt_hour_from_each_of_the_two_series


def test_metric_report_keeps_distinct_series_when_formatted_tags_collide():
    first_series = _metric(a="b,c:d")
    second_series = _metric(a="b", c="d")
    report = MetricReport(exporter_name=StdoutExporter.get_name(), metric=first_series)

    report.accumulate(metric=first_series, value=60.0, measured_at=0.0)
    report.accumulate(metric=second_series, value=60.0, measured_at=60.0)

    assert report.total == 0.0


async def test_exporter_totals_established_series_when_a_new_series_reports_first(mocker):
    first_container = _metric(container_name="first")
    second_container = _metric(container_name="second")
    new_container = _metric(container_name="new")
    report = MetricReport(exporter_name=StdoutExporter.get_name(), metric=first_container)
    two_hours = 7200.0
    two_one_minute_windows_from_each_series = 4.0
    two_hours_of_sixty_watts_from_each_series = 240.0

    for measured_at in (0.0, 60.0, 120.0):
        report.accumulate(metric=first_container, value=60.0, measured_at=measured_at)
        report.accumulate(metric=second_container, value=60.0, measured_at=measured_at)

    exporter = StdoutExporter(
        metric_generators=[MetricGenerator(metrics=[new_container, first_container, second_container])],
        metric_report={first_container.name: report},
    )
    mocker.patch("tracarbon.exporters.exporter.time.monotonic", return_value=120.0 + two_hours)

    await exporter._launch_all()

    assert report.total == two_one_minute_windows_from_each_series + two_hours_of_sixty_watts_from_each_series


async def test_exporter_forgets_a_series_absent_from_the_current_cycle(mocker):
    gone_container = _metric(container_name="gone")
    report = MetricReport(exporter_name=StdoutExporter.get_name(), metric=gone_container)
    report.accumulate(metric=gone_container, value=60.0, measured_at=0.0)
    report.accumulate(metric=gone_container, value=60.0, measured_at=60.0)
    exporter = StdoutExporter(metric_generators=[], metric_report={gone_container.name: report})
    mocker.patch("tracarbon.exporters.exporter.time.monotonic", return_value=7200.0)
    the_one_minute_window_before_it_went_away = 1.0

    await exporter._launch_all()
    report.accumulate(metric=gone_container, value=60.0, measured_at=7200.0)

    assert report.total == the_one_minute_window_before_it_went_away


def test_metric_report_averages_every_interval():
    power_metric = _metric()
    report = MetricReport(exporter_name=StdoutExporter.get_name(), metric=power_metric)

    for measured_at in (0.0, 10.0, 30.0, 60.0):
        report.accumulate(metric=power_metric, value=60.0, measured_at=measured_at)

    assert report.average_interval_in_seconds == 20.0


async def test_metric_report_totals_a_metric_that_is_not_power_as_itself():
    carbon_metric = _metric(units="co2g")
    exporter = StdoutExporter(metric_generators=[])

    await exporter.add_metric_to_report(metric=carbon_metric, value=1.5)
    report = await exporter.add_metric_to_report(metric=carbon_metric, value=2.5)

    assert report.total == 4.0
    assert report.total_unit == "co2g"
    assert report.average == 2.0


def test_stdout_keeps_reporting_the_metrics_that_work_while_another_metric_fails(instant_timer):
    reported_after_the_failures = Event()
    energy_readings = []

    async def failing_carbon() -> float:
        if energy_readings:
            raise OSError("carbon intensity unavailable")
        return 1.0

    async def energy() -> float:
        energy_readings.append(1.0)
        if len(energy_readings) == 3:
            reported_after_the_failures.set()
        return 1.0

    exporter = StdoutExporter(
        metric_generators=[
            MetricGenerator(metrics=[Metric(name="carbon", value=failing_carbon), Metric(name="energy", value=energy)])
        ]
    )
    try:
        exporter.start(interval_in_seconds=1)
        assert reported_after_the_failures.wait(timeout=2)
    finally:
        exporter.stop()

    assert exporter.metric_report["energy"].call_count >= 3


def test_exporter_forgets_series_that_stopped_reporting_while_another_generator_keeps_failing(
    tmp_path, monkeypatch, instant_timer
):
    pod_names = iter(range(1000))
    carbon_calls = []
    cycles_after_the_outage = Event()
    monkeypatch.setattr(exporter_module, "time", SimpleNamespace(monotonic=lambda: len(carbon_calls) * 7200.0))

    async def pod_energy() -> float:
        return 1.0

    async def carbon() -> float:
        carbon_calls.append(1.0)
        if len(carbon_calls) == 5:
            cycles_after_the_outage.set()
        if len(carbon_calls) > 1:
            raise OSError("carbon intensity unavailable")
        return 1.0

    class RestartingPods(MetricGenerator):
        async def generate(self):
            yield Metric(
                name="pod_energy", value=pod_energy, tags=[Tag(key="pod_name", value=f"pod-{next(pod_names)}")]
            )

    exporter = JSONExporter(
        path=str(tmp_path / "metrics.json"),
        metric_generators=[RestartingPods(metrics=[]), MetricGenerator(metrics=[Metric(name="carbon", value=carbon)])],
    )
    try:
        exporter.start(interval_in_seconds=1)
        assert cycles_after_the_outage.wait(timeout=2)
    finally:
        exporter.stop()

    assert len(exporter.metric_report["pod_energy"]._measured_at_by_series) == 1


async def test_exporter_never_holds_a_sampled_reading_across_a_missed_collection(mocker):
    sampled_watts = iter([10.0, 10.0, None, 20.0, 20.0])

    async def a_sample() -> float | None:
        return next(sampled_watts)

    power = Metric(name="power", value=a_sample, tags=[Tag(key="units", value=EnergyUsageUnit.WATT.value)])
    exporter = StdoutExporter(metric_generators=[MetricGenerator(metrics=[power])])
    clock = mocker.patch.object(exporter_module, "time")

    for collected_at in range(5):
        clock.monotonic.return_value = float(collected_at)
        await exporter._launch_all()

    assert exporter.metric_report["power"].total == pytest.approx(30 / 3600)
