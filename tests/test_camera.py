# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later

"""CameraEngine over faked picamera2, no camera needed."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("picamera2")

from libcamera import Transform, controls

from camlab import camera
from camlab.camera import CameraEngine, grey_world_gains
from camlab.modes import SensorMode

MODE = SensorMode("SRGGB12_CSI2P", (1920, 1080), 12, 60.0)
PIXELS = 1000
GREY = 4000  # 16-bit channel mean well above the lit threshold

COLOR_CONTROLS = {
    "ColourTemperature": (100, 100000, 4500),
    "AwbEnable": (False, True, True),
    "StatsOutputEnable": (False, True, False),
}


def zones(count: int, r: float, g: float, b: float, pixels: int = PIXELS) -> np.ndarray:
    """count zones of the same color, per-channel means times pixel count."""
    row = np.array([r * pixels, g * pixels, b * pixels, pixels], dtype=np.uint32)
    return np.tile(row, (count, 1))


def blob(*parts: np.ndarray) -> dict:
    """Metadata carrying a stats blob whose AWB grid is these zones."""
    grid = np.zeros((camera._AWB_ZONES, 4), dtype=np.uint32)
    stacked = np.vstack(parts)
    grid[: len(stacked)] = stacked
    return {"PispStatsOutput": grid.tobytes()}


class FakePicam2:
    def __init__(self, controls: dict):
        self.camera_controls = controls
        self.pushed: list[dict] = []

    def set_controls(self, ctrls: dict) -> None:
        self.pushed.append(dict(ctrls))


class ConfiguringPicam2(FakePicam2):
    def __init__(self, flips: bool):
        super().__init__(COLOR_CONTROLS)
        self.flips = flips
        self.requested: Transform | None = None

    def create_preview_configuration(self, **cfg) -> dict:
        return cfg

    def configure(self, cfg: dict) -> None:
        self.requested = cfg["transform"]
        kept = cfg["transform"] if self.flips else Transform()
        self.config = {"transform": kept, "main": dict(cfg["main"]), "lores": dict(cfg["lores"])}

    def camera_configuration(self) -> dict:
        return self.config


def _configured(flips: bool, hflip: bool) -> tuple[CameraEngine, ConfiguringPicam2]:
    engine = CameraEngine()
    engine.picam2 = ConfiguringPicam2(flips)
    engine.configure_mode(MODE, 30.0, (800, 480), hflip=hflip)
    return engine, engine.picam2


def _engine(controls: dict = COLOR_CONTROLS) -> tuple[CameraEngine, FakePicam2]:
    engine = CameraEngine()
    engine.picam2 = FakePicam2(controls)
    return engine, engine.picam2


def _gains(picam2: FakePicam2) -> list[tuple[float, float]]:
    return [c["ColourGains"] for c in picam2.pushed if "ColourGains" in c]


def _frame(engine: CameraEngine, metadata: dict) -> None:
    """Deliver one frame the way picamera2 does, through the pre-callback."""
    engine._pre_callback(SimpleNamespace(request=None, get_metadata=lambda: metadata))


def _cameras(monkeypatch, count: int) -> None:
    """Enumerate count cameras and fail the test if open() reaches picamera2."""

    class FakePicamera2:
        def __init__(self, camera_num):
            raise AssertionError(f"opened camera {camera_num}")

        @staticmethod
        def global_camera_info() -> list[dict]:
            return [{"Num": n} for n in range(count)]

    monkeypatch.setattr(camera, "Picamera2", FakePicamera2)


SDR_MODE = {"format": "SRGGB10_CSI2P", "size": (3840, 2160), "bit_depth": 10, "fps": 45.0}
HDR_MODE = {"format": "SRGGB12_CSI2P", "size": (3840, 2160), "bit_depth": 12, "fps": 30.0}
EXPOSURE_CONTROLS = {
    "ExposureTime": (10, 1_000_000, 20000),
    "AnalogueGain": (1.0, 16.0, 1.0),
    "HdrMode": (0, 4, 0),
}


class FakeSensor:
    """HDR switch on the subdev, and whether the camera opens while it is on.

    listed is the switch as the camera manager saw it when it started.
    """

    def __init__(self, on: bool = False, has_switch: bool = True):
        self.on = on
        self.has_switch = has_switch
        self.opens_with_hdr = True
        self.listed: bool | None = None

    def start_manager(self) -> None:
        self.listed = self.on


class FakeViewfinder:
    def __init__(self):
        self.bound = None

    def release_camera(self) -> None:
        self.bound = None

    def bind_camera(self, picam2) -> None:
        self.bound = picam2


def _sensor(monkeypatch, sensor: FakeSensor) -> None:
    """Camera whose mode list follows the sensor HDR switch."""

    class HdrPicamera2(FakePicam2):
        camera_manager = SimpleNamespace(version="")
        _cm = SimpleNamespace(reset=sensor.start_manager)

        def __init__(self, camera_num):
            if sensor.on and not sensor.opens_with_hdr:
                raise RuntimeError("camera failed to open")
            super().__init__(EXPOSURE_CONTROLS)
            if sensor.listed is None:
                sensor.start_manager()
            self.sensor_modes = [HDR_MODE if sensor.listed else SDR_MODE]

        def stop(self) -> None:
            pass

        def close(self) -> None:
            # Last camera closing stops the manager
            sensor.listed = None

        @staticmethod
        def global_camera_info() -> list[dict]:
            if sensor.listed is None:
                sensor.start_manager()
            return [{"Num": 0, "Id": "/base/sensor@10"}]

    def write(dev: Path, on: bool) -> None:
        sensor.on = on

    monkeypatch.setattr(camera, "Picamera2", HdrPicamera2)
    subdev = Path("/dev/v4l-subdev2") if sensor.has_switch else None
    monkeypatch.setattr(camera.sensor_hdr, "subdev", lambda camera_id: subdev)
    monkeypatch.setattr(camera.sensor_hdr, "read", lambda dev: sensor.on)
    monkeypatch.setattr(camera.sensor_hdr, "write", write)


def _opened(monkeypatch, sensor: FakeSensor, hdr: bool | None = False) -> CameraEngine:
    _sensor(monkeypatch, sensor)
    engine = CameraEngine()
    engine.viewfinder = FakeViewfinder()  # type: ignore[assignment]
    engine.open(hdr=hdr)
    return engine


class TestEstimator:
    def test_grey_scene_gives_unit_gains(self):
        assert grey_world_gains(zones(64, GREY, GREY, GREY)) == pytest.approx((1.0, 1.0), abs=1e-3)

    def test_tinted_scene_equalizes_channels(self):
        got = grey_world_gains(zones(64, GREY / 2, GREY, GREY / 3))
        assert got == pytest.approx((2.0, 3.0), abs=1e-2)

    def test_outer_quarters_drop_colored_object(self):
        red_object = zones(20, GREY * 3, GREY, GREY)
        got = grey_world_gains(np.vstack([zones(80, GREY, GREY, GREY), red_object]))
        assert got == pytest.approx((1.0, 1.0), abs=1e-3)

    def test_outliers_beyond_trim_leak_in(self):
        red_object = zones(40, GREY * 3, GREY, GREY)
        got = grey_world_gains(np.vstack([zones(60, GREY, GREY, GREY), red_object]))
        assert got[0] < 0.9

    def test_sparse_and_dark_zones_are_skipped(self):
        sparse = zones(30, GREY * 8, GREY, GREY, pixels=camera._AWB_ZONE_MIN_PIXELS - 1)
        dark = zones(30, GREY, camera._AWB_ZONE_MIN_G - 1, GREY / 8)
        got = grey_world_gains(np.vstack([zones(40, GREY, GREY, GREY), sparse, dark]))
        assert got == pytest.approx((1.0, 1.0), abs=1e-3)

    def test_too_few_lit_zones_gives_none(self):
        assert grey_world_gains(zones(camera._AWB_MIN_ZONES, GREY, GREY, GREY)) is None
        assert grey_world_gains(zones(camera._AWB_MIN_ZONES + 1, GREY, GREY, GREY)) is not None

    def test_gains_clamp_to_practical_range(self):
        lo, hi = camera._WB_GAIN_RANGE
        assert grey_world_gains(zones(64, GREY / 20, GREY, GREY * 20)) == (hi, lo)


class TestEngine:
    def test_awb_zones_read_head_of_blob(self):
        got = CameraEngine.awb_zones(blob(zones(3, 1, 2, 3, pixels=4)))
        assert got.shape == (camera._AWB_ZONES, 4)
        assert got[2].tolist() == [4, 8, 12, 4]
        assert CameraEngine.awb_zones({}) is None
        assert CameraEngine.awb_zones({"PispStatsOutput": b"\0" * 16}) is None

    def test_grey_world_freezes_libcamera_awb_and_takes_stats(self):
        engine, picam2 = _engine()
        engine.set_grey_world(True)
        assert picam2.pushed[-1]["AwbEnable"] is False
        assert "ColourTemperature" not in picam2.pushed[-1]
        assert engine.stats_output

    def test_libcamera_awb_is_default_and_releases_stats(self):
        engine, picam2 = _engine()
        engine._apply_controls()
        assert picam2.pushed[-1]["AwbEnable"] is True
        engine.set_grey_world(True)
        engine.set_grey_world(False)
        assert picam2.pushed[-1]["AwbEnable"] is True
        assert not engine.stats_output

    def test_manual_kelvin_wins_over_grey_world(self):
        engine, picam2 = _engine()
        engine.set_grey_world(True)
        engine.set_control_state(colour_temp=5000)
        assert picam2.pushed[-1]["AwbEnable"] is False
        assert picam2.pushed[-1]["ColourTemperature"] == 5000
        assert not engine.stats_output
        engine.set_control_state(colour_temp=None)
        assert engine.stats_output
        assert "ColourTemperature" not in picam2.pushed[-1]

    def test_mono_sensor_is_noop(self):
        engine, picam2 = _engine({"StatsOutputEnable": (False, True, False)})
        engine.set_grey_world(True)
        assert "AwbEnable" not in picam2.pushed[-1]
        assert not engine.stats_output
        _frame(engine, blob(zones(64, GREY, GREY, GREY)))
        assert _gains(picam2) == []

    def test_first_sample_jumps_then_eases(self):
        engine, picam2 = _engine()
        engine.set_grey_world(True)
        _frame(engine, blob(zones(64, GREY / 2, GREY, GREY / 2)))
        _frame(engine, blob(zones(64, GREY, GREY, GREY)))
        first, second = _gains(picam2)
        assert first == pytest.approx((2.0, 2.0), abs=1e-3)
        expected = 2.0 - (2.0 - 1.0) * camera._WB_SPEED
        assert second == pytest.approx((expected, expected), abs=1e-3)

    def test_settled_gains_stop_pushing(self):
        engine, picam2 = _engine()
        engine.set_grey_world(True)
        for _ in range(5):
            _frame(engine, blob(zones(64, GREY, GREY, GREY)))
        assert len(_gains(picam2)) == 1

    def test_blobless_frame_is_skipped(self):
        engine, picam2 = _engine()
        engine.set_grey_world(True)
        _frame(engine, {})
        _frame(engine, blob(zones(3, GREY, GREY, GREY)))
        assert _gains(picam2) == []

    def test_restart_reasserts_last_gains(self):
        engine, picam2 = _engine()
        engine.set_grey_world(True)
        _frame(engine, blob(zones(64, GREY / 2, GREY, GREY)))
        engine._apply_controls()
        assert picam2.pushed[-1]["ColourGains"] == _gains(picam2)[0]
        assert picam2.pushed[-1]["AwbEnable"] is False


class TestConfigure:
    def test_configure_requests_hflip(self):
        engine, picam2 = _configured(flips=True, hflip=True)
        assert picam2.requested.hflip
        assert engine.hflip is True

    def test_sensor_without_flip_reads_back_unmirrored(self):
        engine, picam2 = _configured(flips=False, hflip=True)
        assert picam2.requested.hflip
        assert engine.hflip is False

    def test_lores_refit_keeps_hflip(self):
        engine, picam2 = _configured(flips=True, hflip=True)
        picam2.requested = Transform()
        assert engine.refit_lores((400, 240)) is True
        assert picam2.requested.hflip


class TestOpen:
    def test_camera_num_past_enumeration_names_count(self, monkeypatch):
        _cameras(monkeypatch, 1)
        with pytest.raises(RuntimeError, match="no camera 2, libcamera enumerated 1"):
            CameraEngine().open(camera_num=2)

    def test_negative_camera_num_is_refused(self, monkeypatch):
        _cameras(monkeypatch, 2)
        with pytest.raises(RuntimeError, match="no camera -1"):
            CameraEngine().open(camera_num=-1)

    def test_empty_enumeration_reads_as_no_camera(self, monkeypatch):
        _cameras(monkeypatch, 0)
        with pytest.raises(RuntimeError, match="no camera enumerated by libcamera"):
            CameraEngine().open()


class TestHdr:
    def test_open_writes_asked_state_and_lists_its_modes(self, monkeypatch):
        sensor = FakeSensor(on=True)
        engine = _opened(monkeypatch, sensor, hdr=False)
        assert sensor.on is False
        assert engine.hdr is False
        assert [m.bit_depth for m in engine.modes] == [10]

    def test_toggle_reopens_on_hdr_mode_list_and_rebinds_viewfinder(self, monkeypatch):
        engine = _opened(monkeypatch, FakeSensor())
        old = engine.picam2
        engine.set_hdr(True)
        assert engine.hdr is True
        assert [(m.bit_depth, m.max_fps) for m in engine.modes] == [(12, 30.0)]
        assert engine.picam2 is not old
        assert engine.viewfinder.bound is engine.picam2

    def test_hdr_hides_exposure_and_gain(self, monkeypatch):
        engine = _opened(monkeypatch, FakeSensor())
        assert {"exposure_us", "gain"} <= engine.control_ranges().keys()
        engine.set_hdr(True)
        assert not {"exposure_us", "gain"} & engine.control_ranges().keys()

    def test_tonemapping_follows_switch(self, monkeypatch):
        engine = _opened(monkeypatch, FakeSensor())
        engine._apply_controls()
        assert engine.picam2.pushed[-1]["HdrMode"] == controls.HdrModeEnum.Off
        engine.set_hdr(True)
        engine._apply_controls()
        assert engine.picam2.pushed[-1]["HdrMode"] == controls.HdrModeEnum.SingleExposure

    def test_sensor_without_switch_leaves_tonemapping_alone(self, monkeypatch):
        engine = _opened(monkeypatch, FakeSensor(has_switch=False), hdr=True)
        assert engine.hdr is None
        engine._apply_controls()
        assert "HdrMode" not in engine.picam2.pushed[-1]
        with pytest.raises(RuntimeError, match="no HDR switch"):
            engine.set_hdr(True)

    def test_open_without_hdr_leaves_switch_alone_and_offers_none(self, monkeypatch):
        sensor = FakeSensor(on=True)
        engine = _opened(monkeypatch, sensor, hdr=None)
        assert sensor.on is True
        assert engine.hdr is None
        with pytest.raises(RuntimeError, match="no HDR switch"):
            engine.set_hdr(False)

    def test_failed_toggle_restores_previous_state(self, monkeypatch):
        sensor = FakeSensor()
        engine = _opened(monkeypatch, sensor)
        sensor.opens_with_hdr = False
        with pytest.raises(RuntimeError, match="failed to open"):
            engine.set_hdr(True)
        assert sensor.on is False
        assert engine.hdr is False
        assert [m.bit_depth for m in engine.modes] == [10]
        assert engine.viewfinder.bound is engine.picam2
