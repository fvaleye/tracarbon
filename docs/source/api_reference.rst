*************
API Reference
*************

CLI
===

.. automodule:: tracarbon.cli
    :members:

Configuration
=============

.. automodule:: tracarbon.conf
    :members:

Builder
=======

.. automodule:: tracarbon.builder
    :members:

Hardware
========

.. automodule:: tracarbon.hardwares.hardware
    :members:

.. automodule:: tracarbon.hardwares.containers
    :members:

.. automodule:: tracarbon.hardwares.energy
    :members:

.. automodule:: tracarbon.hardwares.gpu
    :members:

.. automodule:: tracarbon.hardwares.ioreport
    :members:

.. automodule:: tracarbon.hardwares.processes
    :members:

.. automodule:: tracarbon.hardwares.rapl
    :members:

.. automodule:: tracarbon.hardwares.amd_rapl
    :members:

.. automodule:: tracarbon.hardwares.sensors
    :members:

Exporters
==========

.. automodule:: tracarbon.exporters.exporter
    :members:

.. automodule:: tracarbon.exporters.stdout
    :members:

.. automodule:: tracarbon.exporters.datadog_exporter
    :members:

.. automodule:: tracarbon.exporters.json_exporter
    :members:

.. automodule:: tracarbon.exporters.prometheus_exporter
    :members:

Emissions
=========

.. automodule:: tracarbon.emissions.carbon_emissions
    :members:

Locations
=========

To provide an initial fallback for a ``Country`` with an API source, set
``co2g_kwh`` without ``carbon_intensity_metadata``. Restoring a previous API
reading from ``model_dump()`` requires a fresh request because the dump omits
the cache key.

.. automodule:: tracarbon.locations.location
    :members:

.. automodule:: tracarbon.locations.country
    :members:

Exceptions
==========

.. automodule:: tracarbon.exceptions
    :members:

General Metrics
===============

.. automodule:: tracarbon.general_metrics
    :members:
