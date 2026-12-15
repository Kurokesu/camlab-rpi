# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later

"""Boot-persistent settings (per-sensor mode/fps and control overrides).

Atomic JSON keyed by dtoverlay token. No sudo. Lives on data partition at
/var/lib/camlab (writable under read-only root).

Path, first hit wins:
  1. $CAMLAB_STATE_FILE
  2. $STATE_DIRECTORY/state.json (systemd StateDirectory=camlab)
  3. /var/lib/camlab/state.json

Reads never raise (missing/corrupt = no selection). Writes never raise
(read-only/full logs a warning, GUI keeps working).
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple

log = logging.getLogger(__name__)

_VERSION = 1

_ZEBRA_THR_DEFAULT = 0.95


class DisplayMode(StrEnum):
    EXTERNAL = "external"
    BUILTIN = "builtin"
    BOTH = "both"


class AwbMode(StrEnum):
    GREY = "grey"
    LIBCAMERA = "libcamera"


class MonitorState(NamedTuple):
    """Monitor sheet toggles plus zebra clip threshold."""

    histogram: bool
    focus_map: bool
    peaking: bool
    zebra: bool
    zebra_threshold: float


def default_state_file() -> Path:
    override = os.environ.get("CAMLAB_STATE_FILE")
    if override:
        return Path(override)
    state_dir = os.environ.get("STATE_DIRECTORY")
    if state_dir:
        # systemd may pass a colon-separated list, first entry is camlab's
        return Path(state_dir.split(":")[0]) / "state.json"
    return Path("/var/lib/camlab/state.json")


class SettingsStore:
    def __init__(self, path: str | os.PathLike | None = None):
        self._path = Path(path) if path else default_state_file()

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> dict:
        try:
            with open(self._path) as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.warning("settings unreadable (%s): %s - ignoring", self._path, exc)
            return {}
        if not isinstance(data, dict) or data.get("version") != _VERSION:
            log.warning("settings schema mismatch in %s - ignoring", self._path)
            return {}
        return data

    def get_mode(self, overlay: str) -> dict | None:
        """{'size': [w, h], 'bit_depth': int, 'fps': float, 'fps_fixed': bool, 'hflip': bool,
        'hdr': bool} or None. Missing fps_fixed reads as fixed, missing hflip and hdr as off."""
        if not overlay:
            return None
        entry = (self._load().get("modes") or {}).get(overlay)
        if not isinstance(entry, dict):
            return None
        try:
            size = entry["size"]
            return {
                "size": [int(size[0]), int(size[1])],
                "bit_depth": int(entry["bit_depth"]),
                "fps": float(entry["fps"]),
                "fps_fixed": bool(entry.get("fps_fixed", True)),
                "hflip": bool(entry.get("hflip", False)),
                "hdr": bool(entry.get("hdr", False)),
            }
        except (KeyError, TypeError, ValueError, IndexError):
            log.warning("settings entry for %s is malformed - ignoring", overlay)
            return None

    def set_mode(
        self,
        overlay: str,
        size: tuple[int, int],
        bit_depth: int,
        fps: float,
        fps_fixed: bool = True,
        hflip: bool = False,
        hdr: bool = False,
    ) -> bool:
        """Persist a selection for a sensor. True when written."""
        if not overlay:
            return False
        data = self._load()
        data["version"] = _VERSION
        data.setdefault("modes", {})
        data["modes"][overlay] = {
            "size": [int(size[0]), int(size[1])],
            "bit_depth": int(bit_depth),
            "fps": float(fps),
            "fps_fixed": bool(fps_fixed),
            "hflip": bool(hflip),
            "hdr": bool(hdr),
        }
        return self._atomic_write(data)

    def get_controls(self, overlay: str) -> dict:
        """Per-sensor manual control overrides, None means auto. Always returns all keys."""
        out: dict[str, float | None] = {"exposure_us": None, "gain": None, "colour_temp": None}
        if not overlay:
            return out
        entry = (self._load().get("controls") or {}).get(overlay)
        if not isinstance(entry, dict):
            return out
        try:
            if entry.get("exposure_us") is not None:
                out["exposure_us"] = int(entry["exposure_us"])
            if entry.get("gain") is not None:
                out["gain"] = float(entry["gain"])
            if entry.get("colour_temp") is not None:
                out["colour_temp"] = int(entry["colour_temp"])
        except (TypeError, ValueError):
            log.warning("controls entry for %s is malformed - ignoring", overlay)
            return {"exposure_us": None, "gain": None, "colour_temp": None}
        return out

    def set_controls(
        self, overlay: str, exposure_us: int | None, gain: float | None, colour_temp: int | None
    ) -> bool:
        """Persist control overrides for a sensor. Returns True if written."""
        if not overlay:
            return False
        data = self._load()
        data["version"] = _VERSION
        data.setdefault("controls", {})
        data["controls"][overlay] = {
            "exposure_us": int(exposure_us) if exposure_us is not None else None,
            "gain": float(gain) if gain is not None else None,
            "colour_temp": int(colour_temp) if colour_temp is not None else None,
        }
        return self._atomic_write(data)

    def get_monitor(self) -> MonitorState:
        """Monitor sheet state, defaults off."""
        ui = self._load().get("ui") or {}
        try:
            threshold = float(ui.get("zebra_threshold", _ZEBRA_THR_DEFAULT))
        except (TypeError, ValueError):
            log.warning("zebra threshold in %s is malformed - ignoring", self._path)
            threshold = _ZEBRA_THR_DEFAULT
        return MonitorState(
            histogram=bool(ui.get("histogram", False)),
            focus_map=bool(ui.get("focus_map", False)),
            peaking=bool(ui.get("peaking", False)),
            zebra=bool(ui.get("zebra", False)),
            zebra_threshold=threshold,
        )

    def set_monitor(self, state: MonitorState) -> bool:
        data = self._load()
        data["version"] = _VERSION
        ui = data.setdefault("ui", {})
        ui["histogram"] = bool(state.histogram)
        ui["focus_map"] = bool(state.focus_map)
        ui["peaking"] = bool(state.peaking)
        ui["zebra"] = bool(state.zebra)
        ui["zebra_threshold"] = float(state.zebra_threshold)
        return self._atomic_write(data)

    def get_display(self) -> DisplayMode:
        try:
            return DisplayMode((self._load().get("ui") or {}).get("display", ""))
        except ValueError:
            return DisplayMode.EXTERNAL

    def set_display(self, mode: str) -> bool:
        try:
            value = DisplayMode(mode)
        except ValueError:
            log.warning("unknown display mode %r - ignoring", mode)
            return False
        data = self._load()
        data["version"] = _VERSION
        data.setdefault("ui", {})["display"] = str(value)
        return self._atomic_write(data)

    def get_awb(self) -> AwbMode:
        try:
            return AwbMode((self._load().get("ui") or {}).get("awb", ""))
        except ValueError:
            return AwbMode.GREY

    def set_awb(self, mode: str) -> bool:
        try:
            value = AwbMode(mode)
        except ValueError:
            log.warning("unknown AWB mode %r - ignoring", mode)
            return False
        data = self._load()
        data["version"] = _VERSION
        data.setdefault("ui", {})["awb"] = str(value)
        return self._atomic_write(data)

    def get_backlight(self) -> int | None:
        """Panel backlight percent, None when never set (keep the panel default)."""
        value = (self._load().get("ui") or {}).get("backlight")
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def set_backlight(self, percent: int) -> bool:
        data = self._load()
        data["version"] = _VERSION
        data.setdefault("ui", {})["backlight"] = int(percent)
        return self._atomic_write(data)

    def _atomic_write(self, data: dict) -> bool:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self._path.parent), prefix=".state-", suffix=".json")
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(data, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self._path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            return True
        except OSError as exc:
            log.warning("could not persist settings to %s: %s", self._path, exc)
            return False
