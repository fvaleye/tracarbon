import logging
import os
import subprocess

import pytest
from kubernetes import config
from typer import Exit
from typer.testing import CliRunner

from tracarbon import CarbonEmission
from tracarbon import CarbonUsage
from tracarbon import Country
from tracarbon import EnergyConsumption
from tracarbon import EnergyUsage
from tracarbon import Kubernetes
from tracarbon import MacEnergyConsumption
from tracarbon.cli import app
from tracarbon.cli import get_exporter
from tracarbon.cli import main
from tracarbon.cli import run_metrics
from tracarbon.exporters import DatadogExporter
from tracarbon.exporters import StdoutExporter
from tracarbon.hardwares import Container
from tracarbon.hardwares import Pod
from tracarbon.hardwares import Processes
from tracarbon.hardwares import ProcessUsage
from tracarbon.hardwares import WindowsEnergyConsumption
from tracarbon.hardwares import WindowsPowerInfo
from tracarbon.hardwares.gpu import NvidiaGPU


def test_get_exporter_by_name(monkeypatch):
    monkeypatch.setenv("DATADOG_API_KEY", "DATADOG_API_KEY")
    monkeypatch.setenv("DATADOG_APP_KEY", "DATADOG_APP_KEY")
    stdout_exporter = get_exporter(exporter_name="Stdout", metric_generators=[])
    datadadog_exporter = get_exporter(exporter_name="Datadog", metric_generators=[])

    assert isinstance(stdout_exporter, StdoutExporter) is True
    assert isinstance(datadadog_exporter, DatadogExporter) is True


def test_get_exporter_by_name_should_raise_error():
    with pytest.raises(ValueError) as exception:
        get_exporter(exporter_name="unknown", metric_generators=[])

    assert "This exporter is not available in the list:" in exception.value.args[0]


def test_run_metrics_reports_gpu_carbon_when_host_measurement_is_unavailable(mocker, capsys):
    mocker.patch.object(Country, "get_location", return_value=Country(name="fr", co2g_kwh=50.0))
    mocker.patch.object(EnergyConsumption, "from_platform", return_value=WindowsEnergyConsumption())
    mocker.patch.object(WindowsPowerInfo, "get_energy_meter_joules", return_value=None)
    mocker.patch.object(WindowsPowerInfo, "get_battery_discharge_watts", return_value=None)
    mocker.patch.object(NvidiaGPU, "get_gpu_power_usage", return_value=50.0)
    clock = mocker.patch("tracarbon.emissions.carbon_emissions.time")
    clock.monotonic.side_effect = [0.0, 1.0]
    run_metrics(exporter_name="Stdout", running=False)

    totals = capsys.readouterr().err
    assert "host: unavailable" in totals
    assert "0.000694 g CO2e" in totals


@pytest.mark.darwin
def test_run_metrics_should_be_ok(mocker, monkeypatch, caplog, capsys):
    monkeypatch.setenv("TRACARBON_METRIC_PREFIX_NAME", "test")
    exporter = "Stdout"
    mocker.patch.object(
        Country,
        "get_location",
        return_value=Country(name="fr", co2g_kwh=50.0),
    )
    energy_usage = EnergyUsage(host_energy_usage=60.0)
    mocker.patch.object(config, "load_kube_config", return_value=None)
    mocker.patch.object(MacEnergyConsumption, "get_energy_usage", return_value=energy_usage)
    mocker.patch.object(
        CarbonEmission,
        "get_co2_usage",
        side_effect=lambda: CarbonUsage(
            host_carbon_usage=0.02, cpu_carbon_usage=0.01, memory_carbon_usage=0.005, gpu_carbon_usage=0.005
        ),
    )

    run_metrics(exporter_name=exporter, running=False)

    assert "Metric name[test.carbon_emission_host]" in caplog.text
    assert "Metric name[test.energy_consumption_host]" in caplog.text
    assert "0.040000 g CO2e" in capsys.readouterr().err
    assert "units:co2g" in caplog.text
    assert "units:watts" in caplog.text

    energy_usage = EnergyUsage(cpu_energy_usage=15.0, memory_energy_usage=12.0)
    mocker.patch.object(MacEnergyConsumption, "get_energy_usage", return_value=energy_usage)
    mocker.patch.object(
        Kubernetes,
        "get_pods_usage",
        return_value=[
            Pod(
                name="pod_name",
                namespace="default",
                containers=[Container(name="container_name", cpu_usage="1", memory_usage=2)],
            )
        ],
    )

    run_metrics(exporter_name=exporter, running=False, containers=True)

    assert "Metric name[test.carbon_emission_kubernetes_total]" in caplog.text
    assert "Metric name[test.energy_consumption_kubernetes_total]" in caplog.text
    assert "units:co2mg" in caplog.text
    assert "units:milliwatts" in caplog.text


def test_run_metrics_explains_a_failed_start_once_without_a_traceback(mocker, caplog):
    def fail_to_read():
        raise OSError("sensor unavailable")

    mocker.patch.object(Country, "get_location", return_value=Country(name="fr", co2g_kwh=50.0))
    mocker.patch.object(EnergyConsumption, "from_platform", return_value=WindowsEnergyConsumption())
    mocker.patch.object(WindowsEnergyConsumption, "get_energy_usage", side_effect=fail_to_read)

    with pytest.raises(Exit) as failed_start:
        run_metrics(exporter_name="Stdout", running=False)

    [error] = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert failed_start.value.exit_code == 1
    assert "OSError: sensor unavailable" in error.getMessage()
    assert error.exc_info is None
    assert "Traceback" in caplog.text


@pytest.mark.parametrize(
    ("variable", "value"), [("TRACARBON_LOG_LEVEL", "info"), ("TRACARBON_INTERVAL_IN_SECONDS", "0")]
)
def test_main_explains_an_invalid_setting_without_a_traceback(monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)

    with pytest.raises(SystemExit, match="Invalid TRACARBON_"):
        main()


@pytest.mark.darwin
def test_run_metrics_warns_when_containers_collect_no_kubernetes_metrics(mocker, caplog):
    exporter = "Stdout"
    mocker.patch.object(
        Country,
        "get_location",
        return_value=Country(name="fr", co2g_kwh=50.0),
    )
    mocker.patch.object(config, "load_kube_config", return_value=None)
    mocker.patch.object(
        MacEnergyConsumption,
        "get_energy_usage",
        return_value=EnergyUsage(cpu_energy_usage=15.0, memory_energy_usage=12.0),
    )
    mocker.patch.object(Kubernetes, "get_pods_usage", return_value=[])

    run_metrics(exporter_name=exporter, running=False, containers=True)

    assert "No Kubernetes container metrics were collected." in caplog.text


def test_run_attributes_cpu_energy_and_carbon_to_the_selected_processes(mocker, caplog):
    pid = os.getpid()
    mocker.patch.object(Country, "get_location", return_value=Country(name="fr", co2g_kwh=50.0))
    mocker.patch.object(EnergyConsumption, "from_platform", return_value=WindowsEnergyConsumption())
    mocker.patch.object(
        WindowsEnergyConsumption, "get_energy_usage", side_effect=lambda: EnergyUsage(cpu_energy_usage=20.0)
    )
    mocker.patch.object(CarbonEmission, "get_co2_usage", side_effect=lambda: CarbonUsage(cpu_carbon_usage=0.01))
    mocker.patch.object(
        Processes, "get_processes_usage", return_value=[ProcessUsage(pid=pid, name="worker", cpu_usage=0.5)]
    )
    mocker.patch("tracarbon.cli.signal")
    mocker.patch("tracarbon.cli.time", **{"sleep.side_effect": KeyboardInterrupt})

    result = CliRunner().invoke(app, ["run", "--pid", str(pid)])

    assert result.exit_code == 0
    assert f"energy_consumption_process_cpu], value[10.0], tags['pid:{pid}'" in caplog.text
    assert f"carbon_emission_process_cpu], value[0.005], tags['pid:{pid}'" in caplog.text
    assert "0.010000 g CO2e" in result.output


def test_cli_respects_log_level(run_python):
    assert "Available Exporters:" in run_python("-m", "tracarbon", "list-exporters", TRACARBON_LOG_LEVEL="INFO")
    assert run_python("-m", "tracarbon", "list-exporters", TRACARBON_LOG_LEVEL="ERROR") == ""


def test_cli_loads_working_directory_env_file(run_python, tmp_path):
    (tmp_path / ".env").write_text("TRACARBON_LOG_LEVEL=ERROR\n")

    assert run_python("-m", "tracarbon", "list-exporters") == ""


def test_cli_traceback_hides_secrets(run_python):
    script = """
from tracarbon.cli import app

@app.command()
def fail():
    api_key = "SECRET_API_KEY"
    raise RuntimeError("CLI failed")

app(["fail"])
"""
    with pytest.raises(subprocess.CalledProcessError) as error:
        run_python("-c", script)

    assert "RuntimeError" in error.value.stderr
    assert "CLI failed" in error.value.stderr
    assert "SECRET_API_KEY" not in error.value.stderr
