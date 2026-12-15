# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later

"""Sensor registry loader (reads data/sensors.yaml)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_REGISTRY = Path(__file__).parent / "data" / "sensors.yaml"


@dataclass(frozen=True)
class InfoRegister:
    name: str
    addr: int
    len: int = 2


@dataclass(frozen=True)
class Sensor:
    name: str
    overlay: str
    driver_package: str = ""
    options: tuple[str, ...] = ()
    mono_option: str = ""
    lane_option: str = ""
    tagline: str = ""
    notes: str = ""
    info_registers: tuple[InfoRegister, ...] = field(default_factory=tuple)
    model: str = ""
    driver_name: str = ""

    def __post_init__(self) -> None:
        if not self.model:
            object.__setattr__(self, "model", self.overlay)
        if not self.driver_name:
            object.__setattr__(self, "driver_name", self.model)

    @property
    def mono_capable(self) -> bool:
        """True if the sensor has a selectable mono variant (overlay param)."""
        return bool(self.mono_option)

    def overlay_options(self, mono: bool, four_lane: bool) -> list[str]:
        """Overlay params for operator's picks."""
        lane = [self.lane_option] if four_lane and self.lane_option else []
        variant = [self.mono_option] if mono and self.mono_option else []
        return [*lane, *self.options, *variant]

    def picks(self, options: list[str]) -> tuple[bool, bool]:
        """(mono, four_lane) an overlay line carries, inverse of overlay_options."""
        return (
            bool(self.mono_option) and self.mono_option in options,
            bool(self.lane_option) and self.lane_option in options,
        )


def _coerce_sensor(raw: dict) -> Sensor:
    regs = tuple(
        InfoRegister(name=r["name"], addr=int(r["addr"]), len=int(r.get("len", 2)))
        for r in (raw.get("info_registers") or [])
    )
    return Sensor(
        name=str(raw["name"]),
        overlay=str(raw["overlay"]),
        driver_package=str(raw.get("driver_package", "")),
        options=tuple(str(o) for o in (raw.get("options") or [])),
        mono_option=str(raw.get("mono_option", "")),
        lane_option=str(raw.get("lane_option", "")),
        tagline=str(raw.get("tagline", "")),
        notes=str(raw.get("notes", "")),
        info_registers=regs,
        model=str(raw.get("model", "")),
        driver_name=str(raw.get("driver_name", "")),
    )


class SensorRegistry:
    def __init__(self, sensors: list[Sensor]):
        self._sensors = sensors

    @classmethod
    def load(cls, path: str | os.PathLike | None = None) -> SensorRegistry:
        path = Path(path) if path else DEFAULT_REGISTRY
        with open(path) as f:
            data = yaml.safe_load(f) or {}
        sensors = [_coerce_sensor(s) for s in (data.get("sensors") or [])]
        if not sensors:
            raise ValueError(f"no sensors defined in {path}")
        return cls(sensors)

    def __iter__(self):
        return iter(self._sensors)

    def __len__(self):
        return len(self._sensors)

    @property
    def names(self) -> list[str]:
        return [s.name for s in self._sensors]

    def by_name(self, name: str) -> Sensor | None:
        for s in self._sensors:
            if s.name.lower() == name.lower():
                return s
        return None

    def by_overlay(self, overlay: str) -> Sensor | None:
        for s in self._sensors:
            if s.overlay.lower() == overlay.lower():
                return s
        return None


if __name__ == "__main__":
    # drivers.sh and deb Depends read this, one overlay<TAB>package per line
    for sensor in SensorRegistry.load():
        if sensor.driver_package:
            print(f"{sensor.overlay}\t{sensor.driver_package}")
