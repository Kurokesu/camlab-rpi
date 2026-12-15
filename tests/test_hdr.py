# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later

"""Sensor subdev lookup over fake sysfs under tmp_path."""

from __future__ import annotations

from pathlib import Path

import pytest

hdr = pytest.importorskip("camlab.hdr")

SENSOR_ID = "/base/axi/pcie@1000120000/rp1/i2c@88000/sensor@10"
CSI_ID = "/base/axi/pcie@1000120000/rp1/csi@110000"


@pytest.fixture
def subdevs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Builder linking {subdev name: device tree path} under a fake sysfs."""
    root = tmp_path / "video4linux"
    tree = tmp_path / "devicetree"
    monkeypatch.setattr(hdr, "V4L_ROOT", root)
    monkeypatch.setattr(hdr, "DEV_ROOT", tmp_path / "dev")

    def build(nodes: dict[str, str]) -> None:
        for name, dt_path in nodes.items():
            target = tree / dt_path.lstrip("/")
            target.mkdir(parents=True, exist_ok=True)
            device = root / name / "device"
            device.mkdir(parents=True)
            (device / "of_node").symlink_to(target)

    return build


def test_subdev_matches_sensor_node_not_csi_receiver(subdevs, tmp_path):
    subdevs({"v4l-subdev0": CSI_ID, "v4l-subdev1": CSI_ID, "v4l-subdev2": SENSOR_ID})
    assert hdr.subdev(SENSOR_ID) == tmp_path / "dev" / "v4l-subdev2"


def test_camera_without_subdev_has_no_switch(subdevs):
    subdevs({"v4l-subdev0": CSI_ID})
    assert hdr.subdev(SENSOR_ID) is None
    assert hdr.subdev("") is None


def test_node_without_control_reads_as_no_switch(tmp_path):
    node = tmp_path / "v4l-subdev2"
    node.write_bytes(b"")
    assert hdr.read(node) is None
    assert hdr.read(tmp_path / "missing") is None
