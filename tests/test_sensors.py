# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later

"""Registry fields and driver table it prints for drivers.sh and deb Depends."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from camlab.sensors import Sensor, SensorRegistry

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_model_defaults_to_overlay():
    assert Sensor("AR0822", "ar0822").model == "ar0822"


def test_driver_name_defaults_to_model():
    """One driver covers several chips, so its log lines can name neither overlay nor model."""
    assert Sensor("IMX477", "kurokesu-imx477", model="imx477").driver_name == "imx477"
    assert Sensor("IMX832", "starvis2", model="imx832", driver_name="starvis2").driver_name == (
        "starvis2"
    )


def test_overlay_options_put_lane_first_and_variant_last():
    sensor = Sensor(
        "IMX585", "imx585", options=("always-on",), mono_option="mono", lane_option="4lane"
    )
    assert sensor.overlay_options(mono=True, four_lane=True) == ["4lane", "always-on", "mono"]
    assert sensor.overlay_options(mono=False, four_lane=False) == ["always-on"]


def test_picks_read_back_what_overlay_options_wrote():
    sensor = Sensor("IMX585", "imx585", mono_option="mono", lane_option="4lane")
    for mono in (False, True):
        for four_lane in (False, True):
            assert sensor.picks(sensor.overlay_options(mono, four_lane)) == (mono, four_lane)


def test_sensor_without_picks_ignores_them():
    assert Sensor("IMX283", "imx283").overlay_options(mono=True, four_lane=True) == []


def test_cli_prints_overlay_and_package_for_every_driver_sensor():
    out = subprocess.run(
        [sys.executable, "-m", "camlab.sensors"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    expected = [
        f"{s.overlay}\t{s.driver_package}" for s in SensorRegistry.load() if s.driver_package
    ]
    assert expected
    assert out.splitlines() == expected
