# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later

"""Sensor HDR switch, V4L2 wide_dynamic_range on the sensor subdev."""

from __future__ import annotations

import fcntl
from pathlib import Path

from videodev2 import VIDIOC_G_CTRL, VIDIOC_S_CTRL, v4l2_control

V4L_ROOT = Path("/sys/class/video4linux")
DEV_ROOT = Path("/dev")

_WIDE_DYNAMIC_RANGE = 0x009A0915


def subdev(camera_id: str) -> Path | None:
    """Subdev node of the sensor libcamera names camera_id, matched by device tree node."""
    if not camera_id:
        return None
    for node in sorted(V4L_ROOT.glob("v4l-subdev*")):
        of_node = node / "device" / "of_node"
        if of_node.is_symlink() and str(of_node.resolve()).endswith(camera_id):
            return DEV_ROOT / node.name
    return None


def read(dev: Path) -> bool | None:
    """Switch state, None when the sensor has no switch."""
    ctrl = v4l2_control(id=_WIDE_DYNAMIC_RANGE)
    try:
        with open(dev, "rb+", buffering=0) as fd:
            fcntl.ioctl(fd, VIDIOC_G_CTRL, ctrl)
    except OSError:
        return None
    return bool(ctrl.value)


def write(dev: Path, on: bool) -> None:
    """Set the switch. Sensor refuses while streaming."""
    ctrl = v4l2_control(id=_WIDE_DYNAMIC_RANGE, value=int(on))
    with open(dev, "rb+", buffering=0) as fd:
        fcntl.ioctl(fd, VIDIOC_S_CTRL, ctrl)
