***********
Methodology
***********

Tracarbon multiplies the electricity a machine uses by the carbon intensity of that electricity:

.. code-block:: text

   g CO2 eq = kWh x g CO2 eq per kWh

A machine that draws 20 W for one hour, on a grid at 50 g CO2 eq per kWh, emits 1 g.

Use the totals to compare runs on the same machine, not as a full carbon footprint.

Energy
======

``host`` is the total for the machine. What it covers depends on where Tracarbon runs:

===================  ===============================================  =====================================
Machine              Source                                           ``host`` covers
===================  ===============================================  =====================================
Apple Silicon        IOReport energy counters                         CPU, GPU, memory and Neural Engine
Mac, first fallback  ``powermetrics``, as root                        CPU, GPU and Neural Engine
Mac, last fallback   ``ioreg``                                        The whole machine
Linux                RAPL energy counters and ``nvidia-smi``          CPU, memory if exposed and NVIDIA GPUs
Windows              ``nvidia-smi``                                   Unavailable: only the GPU is read
AWS                  CPU load, published watts and GPU tools          CPU, memory, GPU and rest of the server
GCP and Azure        CPU load, published watts and GPU tools          Share of the server, and GPU
===================  ===============================================  =====================================

Energy counters record everything between two readings. The other tools give power, which
Tracarbon applies to the whole interval: a shorter interval follows a changing load better.

Cloud figures are estimates. Tracarbon applies the average CPU load to the watts published for the
instance type by `Cloud Carbon Footprint <https://www.cloudcarbonfootprint.org/docs/methodology>`_.

Carbon intensity
================

With an Electricity Maps key, Tracarbon uses the latest value for the location. Without one, it uses
a yearly average, which hides the changes within a day. See :ref:`carbon-intensity`.

Bundled factors do not all count the same emissions:

- Country factors are `lifecycle <https://ourworldindata.org/grapher/carbon-intensity-electricity>`_:
  they include building power plants and supplying their fuel.
- Most cloud region factors only count the operation of power plants, as
  `Google's do <https://cloud.google.com/sustainability/region-carbon>`_. They can be several times
  lower than the factor of the same country.

Compare only runs that use the same kind of factor.

Processes and containers
========================

No sensor measures one process. Tracarbon gives each process its share of the machine's CPU
capacity, and each container its share of CPU and memory.

- Idle capacity is not attributed, so the shares add up to less than ``host``.
- GPU energy is not attributed. On Linux, CPU power can include an integrated GPU, as
  :doc:`this decision <decisions/0002-report-rapl-package-energy-as-cpu-power>` explains.
- When a process ends, its work since the last reading is lost. Use a short interval for short
  processes.

What is left out
================

- Screen, disks, network and power supply losses, when ``host`` comes from the chip's counters.
- AMD GPUs on Linux, which are reported as ``gpu`` but not added to ``host``.
- Cooling and other overhead of data centers.
- Manufacturing and disposal of the hardware.
- Remote services that your code calls, such as a hosted model.
