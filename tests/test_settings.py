# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later

"""SettingsStore round trips and defaults."""

from __future__ import annotations

import json
from pathlib import Path

from camlab.settings import AwbMode, DisplayMode, SettingsStore


def _store(tmp_path: Path) -> SettingsStore:
    return SettingsStore(tmp_path / "state.json")


def test_display_defaults_without_file(tmp_path: Path):
    assert _store(tmp_path).get_display() is DisplayMode.EXTERNAL


def test_display_roundtrip(tmp_path: Path):
    store = _store(tmp_path)
    assert store.set_display(DisplayMode.BOTH) is True
    assert store.get_display() is DisplayMode.BOTH


def test_display_persists_as_plain_string(tmp_path: Path):
    # state.json outlives the code
    store = _store(tmp_path)
    store.set_display(DisplayMode.BOTH)
    assert json.loads(store.path.read_text())["ui"]["display"] == "both"


def test_unknown_display_mode_rejected(tmp_path: Path):
    store = _store(tmp_path)
    store.set_display(DisplayMode.BUILTIN)
    assert store.set_display("sideways") is False
    assert store.get_display() is DisplayMode.BUILTIN


def test_display_survives_other_ui_writes(tmp_path: Path):
    store = _store(tmp_path)
    store.set_display(DisplayMode.BUILTIN)
    store.set_backlight(40)
    assert store.get_display() is DisplayMode.BUILTIN
    assert store.get_backlight() == 40


def test_awb_defaults_to_grey_world(tmp_path: Path):
    assert _store(tmp_path).get_awb() is AwbMode.GREY


def test_awb_roundtrip(tmp_path: Path):
    store = _store(tmp_path)
    assert store.set_awb(AwbMode.LIBCAMERA) is True
    assert store.get_awb() is AwbMode.LIBCAMERA


def test_awb_persists_as_plain_string(tmp_path: Path):
    store = _store(tmp_path)
    store.set_awb(AwbMode.LIBCAMERA)
    assert json.loads(store.path.read_text())["ui"]["awb"] == "libcamera"


def test_unknown_awb_mode_rejected(tmp_path: Path):
    store = _store(tmp_path)
    store.set_awb(AwbMode.LIBCAMERA)
    assert store.set_awb("bayes") is False
    assert store.get_awb() is AwbMode.LIBCAMERA


def test_mode_keeps_hflip(tmp_path: Path):
    store = _store(tmp_path)
    store.set_mode("imx477", (2028, 1520), 12, 30.0, hflip=True)
    assert store.get_mode("imx477")["hflip"] is True


def test_mode_saved_before_hflip_reads_unmirrored(tmp_path: Path):
    store = _store(tmp_path)
    store.set_mode("imx477", (2028, 1520), 12, 30.0, hflip=True)
    data = json.loads(store.path.read_text())
    del data["modes"]["imx477"]["hflip"]
    store.path.write_text(json.dumps(data))
    assert store.get_mode("imx477")["hflip"] is False


def test_mode_keeps_hdr(tmp_path: Path):
    store = _store(tmp_path)
    store.set_mode("imx585", (3840, 2160), 12, 30.0, hdr=True)
    assert store.get_mode("imx585")["hdr"] is True


def test_mode_saved_before_hdr_reads_off(tmp_path: Path):
    store = _store(tmp_path)
    store.set_mode("imx585", (3840, 2160), 12, 30.0, hdr=True)
    data = json.loads(store.path.read_text())
    del data["modes"]["imx585"]["hdr"]
    store.path.write_text(json.dumps(data))
    assert store.get_mode("imx585")["hdr"] is False
