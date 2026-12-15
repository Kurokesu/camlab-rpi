# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later

"""Sensor mode card, built offscreen without camera or compositor."""

from __future__ import annotations

import pytest

pytest.importorskip("PyQt6")

from camlab.gui.mode_dialog import ModeCard
from camlab.modes import SensorMode

MODE = SensorMode("SRGGB12_CSI2P", (1920, 1080), 12, 60.0)
MODE_4K = SensorMode("SRGGB12_CSI2P", (3840, 2160), 12, 30.0)


def _card(applied: list, hdr: bool | None = None) -> ModeCard:
    return ModeCard(
        [MODE, MODE_4K],
        MODE,
        30.0,
        fps_fixed=True,
        hflip=False,
        hdr=hdr,
        on_apply=lambda *sel: applied.append(sel),
        on_cancel=lambda: None,
    )


def test_mirror_toggle_enables_apply(qapp):
    card = _card([])
    assert not card.apply_btn.isEnabled()
    card.mirror_sel.button(True).click()
    assert card.apply_btn.isEnabled()
    card.mirror_sel.button(False).click()
    assert not card.apply_btn.isEnabled()


def test_apply_passes_hflip(qapp):
    applied: list = []
    card = _card(applied)
    card.mirror_sel.button(True).click()
    card.apply_btn.click()
    assert applied == [((1920, 1080), 12, 30.0, True, True, None)]


def test_hdr_row_shows_only_for_sensor_with_switch(qapp):
    card = _card([])
    assert not card.hdr_sel.isVisibleTo(card)
    card = _card([], hdr=False)
    assert card.hdr_sel.isVisibleTo(card)


def test_pending_hdr_switch_locks_mode_rows_at_running_mode(qapp):
    applied: list = []
    card = _card(applied, hdr=False)
    card.res_sel.button((3840, 2160)).click()
    card.hdr_sel.button(True).click()
    assert card.res_sel.current_value() == (1920, 1080)
    assert not card.res_sel.isEnabled()
    card.hdr_sel.button(False).click()
    assert card.res_sel.isEnabled()
    assert not card.apply_btn.isEnabled()
    card.hdr_sel.button(True).click()
    card.apply_btn.click()
    assert applied == [((1920, 1080), 12, 30.0, True, False, True)]
