# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later

"""CameraEngine - Picamera2 wrapper for viewfinder.

Owns Picamera2 instance, mode enumeration, control state, software grey world
AWB and coalesced pipeline flush. raw carries sensor mode, main is full-res ISP,
lores (YUV420) feeds GL viewfinder. Fixed FPS pins FrameDurationLimits min ==
max, exposure driven widens max toward 1 s.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from libcamera import Transform, controls
from picamera2 import Picamera2

from . import hdr as sensor_hdr
from . import stack
from .gl_viewfinder import GlViewfinder
from .modes import (
    SensorMode,
    enumerate_modes,
    fps_to_frame_duration,
    plan_lores_size,
    plan_main_size,
)
from .qt import QtCore

log = logging.getLogger(__name__)

# Widest ct_curve across supported sensors runs 2220 to 9400 K
# Travel past a sensor's own curve is clamped by IPA
_CT_UI_RANGE = (2000, 10000)

# Sentinel so set_control_state can tell "not passed" from "None = auto"
_UNSET = object()

# PispStatsOutput blob layout, packed struct pisp_statistics from
# pisp_fe_statistics.h: AWB zones, AGC, CDAF focus grid
_AWB_ZONES = 32 * 32
_AWB_BYTES = (_AWB_ZONES + 4) * 16  # zones + floating, 16 B each
_AGC_ROW_SUMS_BYTES = 512 * 4
_AGC_HIST_BINS = 1024
_AGC_HIST_OFFSET = _AWB_BYTES + _AGC_ROW_SUMS_BYTES
_AGC_BYTES = _AGC_ROW_SUMS_BYTES + _AGC_HIST_BINS * 4 + 4 * 16
_CDAF_OFFSET = _AWB_BYTES + _AGC_BYTES
_CDAF_SIZE = 8  # 8x8 grid of focus figures of merit

# Frame duration ceiling when FPS is exposure driven
_MAX_FRAME_US = 1_000_000

# Flush controls when queued frames would add visible latency
_SLOW_FRAME_US = 100_000

_MISSED_FRAME_GAP = 1.5  # frames
_CALLBACK_SPACING_WINDOW = 16  # frames

# Grey world AWB. Frontend sums zones before white balance gains apply, so G/R
# and G/B give the gains outright. Zone thresholds are libcamera's defaults
_GREY_WORLD_OWNER = "grey_world"
_AWB_ZONE_MIN_PIXELS = 16
_AWB_ZONE_MIN_G = 32  # 16-bit scale
_AWB_MIN_ZONES = 10
_AWB_TRIM_FRACTION = 0.25
_WB_GAIN_RANGE = (0.5, 4.0)
_WB_SPEED = 0.25  # per stats frame
_WB_EPSILON = 0.005


def grey_world_gains(zones: np.ndarray) -> tuple[float, float] | None:
    """(red, blue) gains equalizing lit AWB zones, middle half by G/R and by G/B."""
    zones = zones.astype(np.float64)
    counted = zones[:, 3]
    lit = counted >= _AWB_ZONE_MIN_PIXELS
    means = zones[lit, :3] / counted[lit, None]
    means = means[means[:, 1] >= _AWB_ZONE_MIN_G]
    if len(means) <= _AWB_MIN_ZONES:
        return None
    r, g, b = means.T
    trim = int(len(means) * _AWB_TRIM_FRACTION)
    middle = slice(trim, len(means) - trim)
    by_r = np.argsort(g / (r + 1))[middle]
    by_b = np.argsort(g / (b + 1))[middle]
    gain_r = g[by_r].sum() / (r[by_r].sum() + 1)
    gain_b = g[by_b].sum() / (b[by_b].sum() + 1)
    lo, hi = _WB_GAIN_RANGE
    return float(np.clip(gain_r, lo, hi)), float(np.clip(gain_b, lo, hi))


@dataclass
class ControlState:
    """Manual control overrides. None means auto. Values clamp to mode range."""

    exposure_us: int | None = None
    gain: float | None = None
    colour_temp: int | None = None


@dataclass(frozen=True)
class Telemetry:
    """Atomic per-frame snapshot for GUI readers."""

    frame: int | None = None  # None until the first frame
    fps: float = 0.0  # rate actually delivered, as rpicam-apps preview shows
    metadata: dict = field(default_factory=dict)


class CameraEngine:
    def __init__(self, size=(1280, 720), pixel_format="XBGR8888"):
        self.size = tuple(size)  # lores / display size (set on configure)
        self.pixel_format = pixel_format
        self.picam2 = None
        self.viewfinder: GlViewfinder | None = None
        self.info: dict = {}  # global_camera_info entry: Model, Id, Location, Num
        self.modes: list[SensorMode] = []
        self.hdr: bool | None = None  # sensor HDR switch, None when sensor has none
        self._hdr_dev: Path | None = None
        self._camera_num = 0
        self.main_config: dict = {}
        self.lores_config: dict = {}
        self.current_mode: SensorMode | None = None
        self.fps_current: float | None = None
        self.fps_fixed = True  # False lets exposure extend frame duration to 1 s
        self.hflip = False
        self._main_size: tuple[int, int] | None = None
        self._raw = False
        self.control_state = ControlState()
        self.grey_world = False  # software AWB in place of libcamera's while auto
        self._grey_world_on = False  # grey_world in effect: auto WB on a color sensor
        self._wb_gains: tuple[float, ...] | None = None  # smoothed (red, blue)
        self._wb_applied: tuple[float, ...] | None = None
        self.stats_output = False  # ISP statistics in metadata
        self._stats_owners: set[str] = set()
        # Latch histogram because stats arrive below frame rate
        self.latest_histogram: np.ndarray | None = None
        self.telemetry = Telemetry()  # latest per-frame snapshot
        self._last_ts = 0  # previous SensorTimestamp (ns), for fps
        # Wall clock between callbacks, to tell a stalled GUI from a stack skip
        self._last_cb = 0.0
        self._cb_gaps: deque[float] = deque(maxlen=_CALLBACK_SPACING_WINDOW)
        self._seq_base = 0  # frame counter offset, continuous across flushes
        self._frame_since_start = False
        self._start_ts = 0.0
        self._started = False
        self._first_frame_cb = None
        self._first_frame_seen = False
        self._flush_pending = False
        # Drain timer, created on first use (needs QApplication)
        self._flush_timer: QtCore.QTimer | None = None

    def open(self, camera_num: int = 0, hdr: bool | None = False) -> None:
        """Open camera with sensor HDR as asked and enumerate its modes.

        Does not configure a stream. HDR switch outlives the app and resets at
        power-up, so open brings it to the asked state either way. None leaves
        the switch untouched and offers no HDR.

        Configuration is deferred to configure_mode() so boot mode resolves
        against the persisted selection and actual display size, both needing
        QApplication. Reading sensor_modes probes every raw mode with
        configure() as a side effect and leaves the camera on the last probed
        (640x480) mode, so the next configure() must be the real one.
        """
        infos = Picamera2.global_camera_info()
        if not infos:
            raise RuntimeError("no camera enumerated by libcamera")
        # Negative camera_num would index from the end and open another camera
        if not 0 <= camera_num < len(infos):
            raise RuntimeError(f"no camera {camera_num}, libcamera enumerated {len(infos)}")
        self.info = dict(infos[camera_num])
        self._camera_num = camera_num
        self._hdr_dev = sensor_hdr.subdev(str(self.info.get("Id", ""))) if hdr is not None else None
        self.hdr = sensor_hdr.read(self._hdr_dev) if self._hdr_dev else None
        if hdr is not None and self.hdr not in (None, hdr):
            try:
                self._write_hdr(hdr)
            except OSError as exc:
                log.warning("sensor HDR stays %s: %s", "on" if self.hdr else "off", exc)
        picam2 = self._open_camera()
        for note in stack.mismatches(picam2.camera_manager.version):
            log.warning("%s", note)
        log.info(
            "camera opened: %s (%s) with %d modes",
            self.info.get("Model", ""),
            self.info.get("Id", ""),
            len(self.modes),
        )

    def set_hdr(self, on: bool) -> None:
        """Switch sensor HDR and reopen on its mode list, unconfigured like open().

        Failure switches back and reopens before raising.
        """
        if self.hdr is None:
            raise RuntimeError("sensor has no HDR switch")
        previous = self.hdr
        self.stop()
        if self.viewfinder is not None:
            self.viewfinder.release_camera()
        self.current_mode = None
        try:
            self._reopen(on)
        except Exception:
            self._reopen(previous)
            raise
        finally:
            if self.viewfinder is not None and self.picam2 is not None:
                self.viewfinder.bind_camera(self.picam2)
        log.info("sensor HDR %s with %d modes", "on" if on else "off", len(self.modes))

    def _reopen(self, hdr: bool) -> None:
        self.close()
        self._write_hdr(hdr)
        self._open_camera()

    def _write_hdr(self, on: bool) -> None:
        if self._hdr_dev is None:
            raise RuntimeError("sensor has no HDR switch")
        sensor_hdr.write(self._hdr_dev, on)
        self.hdr = on
        # Camera manager caches sensor formats when it starts
        Picamera2._cm.reset()

    def _open_camera(self) -> Picamera2:
        self.picam2 = Picamera2(self._camera_num)
        self.modes = enumerate_modes(self.picam2.sensor_modes)
        return self.picam2

    @staticmethod
    def _buffer_count(fps: float) -> int:
        """Use eight buffers above 60 fps to absorb GUI pauses, four otherwise."""
        return 8 if fps > 60.5 else 4

    def configure_mode(
        self,
        mode: SensorMode,
        fps: float,
        avail_size,
        fps_fixed: bool = True,
        main_size=None,
        raw: bool = False,
        hflip: bool = False,
    ) -> None:
        """Configure mode streams and fit lores within avail_size.

        FPS fixed or exposure-driven ceiling. main_size shrinks main below sensor
        readout. raw adds raw stream at mode size for still capture.
        """
        if self.picam2 is None:
            raise RuntimeError("camera not opened")
        self.fps_fixed = bool(fps_fixed)
        sensor_size = mode.size
        main_size = plan_main_size(sensor_size) if main_size is None else tuple(main_size)
        self._main_size = main_size
        self._raw = bool(raw)
        lores_size = plan_lores_size(main_size, tuple(avail_size))
        dur = fps_to_frame_duration(fps)
        extra = {"raw": {"size": sensor_size}} if raw else {}
        cfg = self.picam2.create_preview_configuration(
            main={"size": main_size, "format": self.pixel_format},
            lores={"size": lores_size, "format": "YUV420"},
            sensor={"output_size": sensor_size, "bit_depth": int(mode.bit_depth)},
            transform=Transform(hflip=int(hflip)),
            display="lores",
            buffer_count=self._buffer_count(fps),
            controls={"FrameDurationLimits": (dur, dur)},
            **extra,
        )
        self.picam2.configure(cfg)
        self._flush_pending = False  # reconfigure restarts the pipeline anyway
        if not self.fps_fixed:
            if self._sensor_max_frame_us() is None:
                log.warning("no usable FrameDurationLimits from sensor, FPS lock degrades to fixed")
                self.fps_fixed = True
            else:
                limits = self._frame_duration_limits(fps, fixed=False)
                self.picam2.set_controls({"FrameDurationLimits": limits})
        full = self.picam2.camera_configuration()
        self.hflip = bool(full["transform"].hflip)
        if hflip and not self.hflip:
            log.info("sensor offers no horizontal flip, mirror dropped")
        self.main_config = dict(full["main"])
        self.lores_config = dict(full.get("lores") or {})
        self.current_mode = mode
        self.fps_current = float(fps)
        self.size = tuple(self.lores_config.get("size", lores_size))
        # configure() resets picam2.controls
        self._clamp_control_state()
        self._apply_controls()
        log.info(
            "configured: sensor_mode=%s fps=%.2f main=%s lores=%s hflip=%s",
            mode.label(),
            fps,
            self.main_config.get("size"),
            self.size,
            self.hflip,
        )

    def apply_mode(
        self,
        mode: SensorMode,
        fps: float,
        avail_size,
        fps_fixed: bool = True,
        main_size=None,
        raw: bool = False,
        reset_telemetry: bool = True,
        hflip: bool = False,
    ) -> None:
        """Reconfigure to a new mode/fps while running (stop, configure, start)."""
        was_started = self._started
        if was_started:
            self.stop()
        self.configure_mode(
            mode, fps, avail_size, fps_fixed, main_size=main_size, raw=raw, hflip=hflip
        )
        if was_started:
            self.start(reset_telemetry=reset_telemetry)

    def refit_lores(self, avail_size) -> bool:
        """Refit lores stream to new screen size. No-op if unchanged."""
        if (
            self.picam2 is None
            or self.current_mode is None
            or self._main_size is None
            or self.fps_current is None
        ):
            return False
        planned = plan_lores_size(self._main_size, tuple(avail_size))
        if planned == tuple(self.size):
            return False
        # Same run at a new preview size, so keep the snapshot
        self.apply_mode(
            self.current_mode,
            self.fps_current,
            avail_size,
            self.fps_fixed,
            main_size=self._main_size,
            raw=self._raw,
            reset_telemetry=False,
            hflip=self.hflip,
        )
        return True

    def _sensor_max_frame_us(self) -> int | None:
        """Sensor's advertised max frame duration, None when it advertises none."""
        limits = self._camera_controls.get("FrameDurationLimits")
        return int(limits[1]) if limits else None

    def _frame_duration_limits(self, fps: float, fixed: bool) -> tuple[int, int]:
        """(min, max) FrameDurationLimits for the FPS lock policy.

        Fixed pins both ends, exposure driven widens max toward 1 s. Raises
        ValueError on an over-cap fps duration or missing sensor limit.
        """
        dur = fps_to_frame_duration(fps)
        if dur > _MAX_FRAME_US:
            raise ValueError(f"frame duration {dur} exceeds {_MAX_FRAME_US}")
        if fixed:
            return dur, dur
        sensor_hi = self._sensor_max_frame_us()
        if sensor_hi is None:
            raise ValueError("sensor advertises no usable FrameDurationLimits")
        hi = min(_MAX_FRAME_US, sensor_hi)
        if dur > hi:
            raise ValueError(f"frame duration {dur} exceeds sensor limit {hi}")
        return dur, hi

    # camera controls (exposure / gain / white balance)
    @property
    def _camera_controls(self) -> dict:
        """(min, max, default) per control libcamera advertises, empty without a camera."""
        return {} if self.picam2 is None else self.picam2.camera_controls

    def control_ranges(self) -> dict[str, tuple]:
        """(min, max) per manual control for the current configuration.

        Keys mirror ControlState fields. A missing key means the camera does not
        offer that control (no ColourTemperature on mono sensors), so GUI hides
        it. Ranges come from camera_controls, except exposure max, capped at one
        frame duration of the locked fps (1 s when FPS is exposure driven).
        HDR drops exposure and gain, IPA applies manual values to the normal
        AGC channel only and HDR runs on another.
        """
        if self.picam2 is None:
            return {}
        cc = self._camera_controls
        ranges: dict[str, tuple] = {}
        if "ExposureTime" in cc and not self.hdr:
            lo, hi, _ = cc["ExposureTime"]
            if self.fps_current:
                _, cap = self._frame_duration_limits(self.fps_current, self.fps_fixed)
                hi = min(hi, cap)
            ranges["exposure_us"] = (int(lo), int(hi))
        if "AnalogueGain" in cc and not self.hdr:
            lo, hi, _ = cc["AnalogueGain"]
            ranges["gain"] = (float(lo), float(hi))
        if "ColourTemperature" in cc and "AwbEnable" in cc:
            lo, hi, _ = cc["ColourTemperature"]
            ranges["colour_temp"] = (max(int(lo), _CT_UI_RANGE[0]), min(int(hi), _CT_UI_RANGE[1]))
        return ranges

    def set_control_state(
        self, exposure_us=_UNSET, gain=_UNSET, colour_temp=_UNSET
    ) -> ControlState:
        """Update controls (None = auto) and push to libcamera. Coalesced flush on slow pipeline."""
        # Sample before applying: slowness must reflect already queued requests,
        # not the control being set now
        flush_worthwhile = self._slow_pipeline
        st = self.control_state
        if exposure_us is not _UNSET:
            v = self._clamped("exposure_us", exposure_us)
            st.exposure_us = int(v) if v is not None else None
        if gain is not _UNSET:
            v = self._clamped("gain", gain)
            st.gain = float(v) if v is not None else None
        if colour_temp is not _UNSET:
            v = self._clamped("colour_temp", colour_temp)
            st.colour_temp = int(v) if v is not None else None
        self._apply_controls()
        if flush_worthwhile:
            self._flush_pending = True
            self._schedule_flush(0)
        return st

    def _clamped(self, key: str, value):
        if value is None:
            return None
        rng = self.control_ranges().get(key)
        if rng is None:
            return None  # control not offered, stay auto
        return min(max(value, rng[0]), rng[1])

    def _clamp_control_state(self) -> None:
        """Re-clamp manual values against the new mode's ranges."""
        st = self.control_state
        for key in ("exposure_us", "gain", "colour_temp"):
            v = getattr(st, key)
            if v is not None:
                c = self._clamped(key, v)
                setattr(st, key, type(v)(c) if c is not None else None)

    def set_grey_world(self, enabled: bool) -> None:
        """Pick software grey world over libcamera AWB while white balance is auto."""
        self.grey_world = bool(enabled)
        self._apply_controls()

    def _sync_grey_world(self) -> None:
        """Hold the stats blob only while grey world drives white balance."""
        on = (
            self.grey_world
            and self.control_state.colour_temp is None
            and "colour_temp" in self.control_ranges()
        )
        if on == self._grey_world_on:
            return
        self._grey_world_on = on
        self._wb_gains = None
        self._wb_applied = None
        self.set_stats_output(on, owner=_GREY_WORLD_OWNER)

    def _apply_controls(self) -> None:
        if self.picam2 is None:
            return
        self._sync_grey_world()
        st = self.control_state
        ctrls: dict = {}
        # 0 = auto, 1 = manual (libcamera split AE API, always present on the fork)
        ctrls["ExposureTimeMode"] = 0 if st.exposure_us is None else 1
        if st.exposure_us is not None:
            ctrls["ExposureTime"] = int(st.exposure_us)
        ctrls["AnalogueGainMode"] = 0 if st.gain is None else 1
        if st.gain is not None:
            ctrls["AnalogueGain"] = float(st.gain)
        if self._grey_world_on:
            ctrls["AwbEnable"] = False
            # A restart wipes pending controls, so the last gains go again
            if self._wb_applied is not None:
                ctrls["ColourGains"] = self._wb_applied
        elif "colour_temp" in self.control_ranges():
            ctrls["AwbEnable"] = st.colour_temp is None
            if st.colour_temp is not None:
                ctrls["ColourTemperature"] = int(st.colour_temp)
        if "StatsOutputEnable" in self._camera_controls:
            ctrls["StatsOutputEnable"] = self.stats_output
        # Sensor HDR output wants ISP tonemapping to hold highlights
        if self.hdr is not None and "HdrMode" in self._camera_controls:
            hdr_mode = controls.HdrModeEnum.SingleExposure if self.hdr else controls.HdrModeEnum.Off
            ctrls["HdrMode"] = hdr_mode
        if ctrls:
            self.picam2.set_controls(ctrls)

    # pipeline flush (coalesced restart for slow pipelines)
    @property
    def _flush_ready(self) -> bool:
        """True once a frame arrived since last start, or after a 10 s timeout.

        Gates back-to-back flushes. Timeout only unjams a dead pipeline.
        """
        if self._frame_since_start:
            return True
        return time.monotonic() - self._start_ts > 10.0

    @property
    def _slow_pipeline(self) -> bool:
        """True when frame duration makes queued controls visibly laggy.

        Checks programmed exposure as well as live metadata, covering a fresh
        start with a long manual exposure and no frame yet.
        """
        if not self._started or self.fps_fixed:
            return False
        dur = self.telemetry.metadata.get("FrameDuration") or 0
        exp = self.control_state.exposure_us or 0
        return max(dur, exp) > _SLOW_FRAME_US

    def _schedule_flush(self, delay_ms: int) -> None:
        """(Re)arm flush drain on the event loop.

        One single-shot timer coalesces all triggers: control changes, frame
        arrivals and the not-ready retry.
        """
        if self._flush_timer is None:
            self._flush_timer = QtCore.QTimer()
            self._flush_timer.setSingleShot(True)
            self._flush_timer.timeout.connect(self._drain_flush)
        self._flush_timer.start(delay_ms)

    def _drain_flush(self) -> None:
        if not self._flush_pending:
            return
        if not self._flush_ready:
            # No frame since last restart. Next frame re-arms at 0, this retry
            # only covers a pipeline that stopped delivering
            self._schedule_flush(500)
            return
        self._flush_pending = False
        try:
            self._flush_controls()
        except Exception:
            log.exception("pipeline flush failed")

    def _flush_controls(self) -> None:
        """Restart capture so current controls reach the sensor now.

        Drops the in-flight request queue. Telemetry, histogram and frame
        counter carry across.
        """
        if not self._started:
            return
        st = self.control_state
        log.debug("flush: restart with exposure=%s gain=%s", st.exposure_us, st.gain)
        self.stop()
        # Re-apply after stop: picamera2 controls are a pending delta wiped by
        # start, and queued requests that held them are gone
        self._apply_controls()
        self.start(reset_telemetry=False)

    def set_stats_output(self, enabled: bool, owner: str = "histogram") -> None:
        """Deliver ISP statistics (PispStatsOutput) with each frame's metadata."""
        if enabled:
            self._stats_owners.add(owner)
        else:
            self._stats_owners.discard(owner)
        self.stats_output = bool(self._stats_owners)
        if not self.stats_output:
            self.latest_histogram = None
        if self.picam2 is not None and "StatsOutputEnable" in self._camera_controls:
            self.picam2.set_controls({"StatsOutputEnable": self.stats_output})

    @staticmethod
    def agc_histogram(metadata: dict) -> np.ndarray | None:
        """1024-bin luma histogram from the ISP frontend stats, else None.

        The PiSP frontend counts these bins for AGC on every frame, so the
        histogram costs no per-pixel CPU work. Above ~30 fps libcamera skips the
        blob on some frames, so callers keep the previous one.
        """
        blob = metadata.get("PispStatsOutput")
        if not blob:
            return None
        raw = bytes(blob)
        if len(raw) < _AGC_HIST_OFFSET + _AGC_HIST_BINS * 4:
            return None
        return np.frombuffer(raw, dtype=np.uint32, count=_AGC_HIST_BINS, offset=_AGC_HIST_OFFSET)

    @staticmethod
    def awb_zones(metadata: dict) -> np.ndarray | None:
        """32x32 AWB zones as rows of R sum, G sum, B sum and pixel count."""
        blob = metadata.get("PispStatsOutput")
        if not blob:
            return None
        raw = bytes(blob)
        if len(raw) < _AWB_ZONES * 16:
            return None
        return np.frombuffer(raw, dtype=np.uint32, count=_AWB_ZONES * 4).reshape(-1, 4)

    def _grey_world_step(self, metadata: dict) -> None:
        """Ease gains toward the grey world target, push once they moved past epsilon."""
        zones = self.awb_zones(metadata)
        target = grey_world_gains(zones) if zones is not None else None
        if target is None or self.picam2 is None:
            return
        cur = self._wb_gains
        gains = (
            target
            if cur is None
            else tuple(c + (t - c) * _WB_SPEED for c, t in zip(cur, target, strict=True))
        )
        self._wb_gains = gains
        applied = self._wb_applied
        if applied is not None and all(
            abs(g - a) <= _WB_EPSILON for g, a in zip(gains, applied, strict=True)
        ):
            return
        self._wb_applied = gains
        try:
            self.picam2.set_controls({"ColourGains": gains})
        except Exception:
            log.exception("grey world ColourGains update failed")

    @staticmethod
    def cdaf_focus(metadata: dict) -> np.ndarray | None:
        """8x8 grid of CDAF focus figures of merit."""
        blob = metadata.get("PispStatsOutput")
        if not blob:
            return None
        raw = bytes(blob)
        count = _CDAF_SIZE * _CDAF_SIZE
        if len(raw) < _CDAF_OFFSET + count * 8:
            return None
        grid = np.frombuffer(raw, dtype=np.uint64, count=count, offset=_CDAF_OFFSET)
        return grid.reshape(_CDAF_SIZE, _CDAF_SIZE)

    def make_viewfinder(self, transform: int = 0, mirror: bool = False):
        self.viewfinder = GlViewfinder(self.picam2, transform=transform, mirror=mirror)
        return self.viewfinder

    def make_mirror(self, transform: int = 0, mirror: bool = False):
        """Display-only twin of main viewfinder, None before one exists."""
        if self.viewfinder is None:
            return None
        return self.viewfinder.make_mirror(transform=transform, mirror=mirror)

    def on_first_frame(self, callback) -> None:
        """Register a one-shot callback(boot_time_s) fired on the first frame."""
        self._first_frame_cb = callback

    def _pre_callback(self, request) -> None:
        # Picamera2 calls this from Qt's event loop. Sensor timestamps yield fps
        prev = self.telemetry
        lib_req = getattr(request, "request", None)
        frame = lib_req.sequence + self._seq_base if lib_req is not None else prev.frame
        try:
            md = request.get_metadata()
        except Exception:  # noqa: BLE001 keep last metadata on parse failure
            md = prev.metadata
        fps = prev.fps
        ts = md.get("SensorTimestamp")
        now = time.monotonic()
        if self._last_cb:
            self._cb_gaps.append(now - self._last_cb)
        self._last_cb = now
        if ts is not None:
            if self._last_ts and ts != self._last_ts:
                fps = 1e9 / (ts - self._last_ts)
                self._note_gap(ts - self._last_ts, md.get("FrameDuration"))
            self._last_ts = ts
        # Publish as one snapshot so readers get a consistent set
        self.telemetry = Telemetry(frame=frame, fps=fps, metadata=md)
        if not self._frame_since_start:
            self._frame_since_start = True
            log.debug(
                "first frame %.2f s after start (exp=%s)",
                time.monotonic() - self._start_ts,
                md.get("ExposureTime"),
            )
        if self._flush_pending:
            # Restart is off limits inside request processing, so drain on the
            # event loop
            self._schedule_flush(0)
        # Latch off any frame carrying stats (~30 Hz), so GUI sampling never
        # lands on a blob-less frame
        if self.stats_output:
            hist = self.agc_histogram(md)
            if hist is not None:
                self.latest_histogram = hist
        if self._grey_world_on:
            self._grey_world_step(md)
        if not self._first_frame_seen:
            self._first_frame_seen = True
            boot_time = time.clock_gettime(time.CLOCK_BOOTTIME)
            if self._first_frame_cb:
                try:
                    self._first_frame_cb(boot_time)
                except Exception:  # never let UI timing break capture
                    log.exception("first-frame callback failed")

    def _note_gap(self, delta_ns: int, frame_us: int | None) -> None:
        """Log a missed frame with the worst recent callback spacing.

        Spacing near one frame means the stack skipped, several frames means
        the GUI thread stalled and starved the sensor of buffers.
        """
        if not frame_us or not log.isEnabledFor(logging.DEBUG):
            return
        frames = delta_ns / (frame_us * 1000)
        if frames < _MISSED_FRAME_GAP:
            return
        worst = max(self._cb_gaps, default=0.0)
        log.debug(
            "frame gap %.1f frames, worst callback spacing %.0f ms over last %d",
            frames,
            worst * 1e3,
            len(self._cb_gaps),
        )

    def start(self, *, reset_telemetry: bool = True) -> None:
        """Start capture. reset_telemetry=False keeps the snapshot and frame
        numbering for the mid-run flush restart."""
        if self.picam2 is None:
            raise RuntimeError("camera not opened")
        if self.current_mode is None:
            raise RuntimeError("camera not configured (call configure_mode first)")
        if reset_telemetry:
            # Fresh run: clear last snapshot so a mode switch reads as new
            self.telemetry = Telemetry()
            self.latest_histogram = None
            self._seq_base = 0
        else:
            # libcamera restarts the request sequence at 0, so offset to
            # continue the frame counter
            self._seq_base = self.telemetry.frame + 1 if self.telemetry.frame is not None else 0
        self._last_ts = 0
        self._last_cb = 0.0
        self._cb_gaps.clear()
        self._frame_since_start = False
        self._start_ts = time.monotonic()
        self.picam2.pre_callback = self._pre_callback
        self.picam2.start()
        self._started = True

    def stop(self) -> None:
        if self.picam2 is not None:
            try:
                self.picam2.stop()
            except Exception:
                log.exception("camera stop failed")
            finally:
                self._started = False

    def close(self) -> None:
        if self.picam2 is not None:
            try:
                self.picam2.close()
            except Exception:
                log.exception("camera close failed")
            self.picam2 = None
