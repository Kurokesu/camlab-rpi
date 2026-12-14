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
