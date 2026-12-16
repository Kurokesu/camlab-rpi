# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later

"""Sensor selection card: camera and display wiring for next boot.

Rendered inside ModalOverlay.
"""

from __future__ import annotations

from collections.abc import Callable

from ..dsi_panels import PanelRegistry
from ..qt import Qt, QtCore, QtWidgets
from ..sensors import SensorRegistry
from .widgets import SegmentedSelector, hline, kinetic_scroll


class SensorList(QtWidgets.QScrollArea):
    """Sensor column, name and tagline per item."""

    BAR_GAP = 8

    def __init__(
        self,
        selector: SegmentedSelector,
        sensors: SensorRegistry,
        current: str | None,
        parent=None,
    ):
        super().__init__(parent)
        self._selector = selector
        self._captions: list[QtWidgets.QLayout] = []
        for s in sensors:
            if (btn := selector.button(s.name)) is not None:
                self._captions.append(self._caption(btn, s.name, s.tagline, s.name == current))
        self.setWidget(selector)
        self.setWidgetResizable(True)
        self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setViewportMargins(0, 0, self.BAR_GAP, 0)
        kinetic_scroll(self)

    @staticmethod
    def _caption(
        btn: QtWidgets.QAbstractButton, name: str, tagline: str, current: bool
    ) -> QtWidgets.QLayout:
        btn.setText("")
        btn.setProperty("current", current)
        row = QtWidgets.QHBoxLayout(btn)
        row.setContentsMargins(14, 0, 14, 0)
        row.setSpacing(16)
        for text, role in ((name, "listName"), (tagline, "dialogNote")):
            lbl = QtWidgets.QLabel(text)
            lbl.setObjectName(role)
            lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            row.addWidget(lbl)
        row.insertStretch(1)
        return row

    def minimumSizeHint(self) -> QtCore.QSize:
        # Button size hint ignores caption layout, so captions set column width
        width = max((row.sizeHint().width() for row in self._captions), default=0)
        bar = self.verticalScrollBar().sizeHint().width()
        return QtCore.QSize(width + self.BAR_GAP + bar, 0)

    def sizeHint(self) -> QtCore.QSize:
        # Base hint caps at 24 text lines, so a monitor with room would still scroll
        return QtCore.QSize(self.minimumSizeHint().width(), self.widget().sizeHint().height())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # Buttons reach final places only once selector layout settles
        QtCore.QTimer.singleShot(0, self._reveal_checked)

    def _reveal_checked(self) -> None:
        btn = self._selector.checked_button()
        if btn is not None:
            self.ensureWidgetVisible(btn, 0, 0)


class SensorCard(QtWidgets.QFrame):
    def __init__(
        self,
        registry: SensorRegistry,
        panels: PanelRegistry,
        current_name: str | None,
        current_port: str,
        current_mono: bool,
        current_four_lane: bool,
        current_display: str | None,
        display_auto_detected: bool,
        blocked_ports: set[str],
        overlay_exists: Callable[[str], bool],
        on_apply: Callable[[str, str, bool, bool, str | None, bool], None],
        on_cancel: Callable[[], None],
    ):
        super().__init__()
        self.setObjectName("modalCard")
        self.setMinimumWidth(420)
        self._registry = registry
        self._overlay_exists = overlay_exists
        self._on_apply = on_apply
        self._display_auto_detected = bool(display_auto_detected)
        self._blocked_ports = set(blocked_ports)
        # Off-catalog display blocks kept as-is on apply, port they claim locks while selected
        self._offcat_name = (
            current_display
            if current_display is not None and panels.by_name(current_display) is None
            else None
        )
        # Remember the initially-selected sensor + its picks so re-selecting it
        # restores them (other sensors default to color on 4 lanes)
        self._init_name = current_name
        self._init_mono = bool(current_mono)
        self._init_four_lane = bool(current_four_lane)

        title = QtWidgets.QLabel("Select sensor")
        title.setObjectName("modalTitle")
        self.name_lbl = QtWidgets.QLabel()
        self.name_lbl.setObjectName("modalTitle")
        self.notes_lbl = QtWidgets.QLabel()
        self.notes_lbl.setObjectName("modalText")
        self.missing_lbl = QtWidgets.QLabel()
        self.missing_lbl.setObjectName("dialogNote")

        form = QtWidgets.QFormLayout()
        self.sensor_sel = SegmentedSelector(vertical=True)
        self.sensor_sel.set_options([(s.name, s.name) for s in registry], current=current_name)
        self.sensor_sel.changed.connect(self._on_sensor_changed)

        self.display_sel = SegmentedSelector()
        if self._display_auto_detected:
            # Pi 5 firmware owns the panel, nothing to choose here
            self.display_sel.set_options([("Auto-detected", None)], current=None, enabled=False)
        else:
            options: list[tuple[str, str | None]] = [("None", None)]
            options += [(name, name) for name in panels.names]
            if self._offcat_name is not None:
                # Keep off-catalog overlays selectable so Apply does not clobber them
                options.append((self._offcat_name, self._offcat_name))
            self.display_sel.set_options(options, current=current_display)
        self.display_sel.changed.connect(self._on_wiring_changed)
        self._init_display = current_display

        self.port_sel = SegmentedSelector()
        port = current_port if current_port in ("cam0", "cam1") else "cam1"
        self._port_locks_applied = self._port_locks()
        self.port_sel.set_options(
            [("cam0", "cam0"), ("cam1", "cam1")],
            current=port,
            disabled_values=self._port_locks_applied,
        )
        self.port_sel.changed.connect(self._on_wiring_changed)
        # Persisted port not selector state: forced shift off locked port registers pending change
        self._init_port = port

        self.wiring_note = QtWidgets.QLabel()
        self.wiring_note.setObjectName("dialogNote")
        self.wiring_note.setWordWrap(True)

        self.variant_lbl = QtWidgets.QLabel("Variant:")
        self.variant_sel = SegmentedSelector()
        self.variant_sel.changed.connect(self._refresh_apply)
        self.lanes_lbl = QtWidgets.QLabel("Lanes:")
        self.lanes_sel = SegmentedSelector()
        self.lanes_sel.changed.connect(self._refresh_apply)

        form.addRow(self.variant_lbl, self.variant_sel)
        form.addRow(self.lanes_lbl, self.lanes_sel)
        form.addRow("CSI port:", self.port_sel)
        form.addRow("Touch display:", self.display_sel)
        form.addRow(self.wiring_note)
        form.addRow(self.missing_lbl)
        heading = QtWidgets.QHBoxLayout()
        heading.setSpacing(12)
        heading.addWidget(self.name_lbl)
        heading.addWidget(self.notes_lbl, 1)
        details = QtWidgets.QVBoxLayout()
        details.addLayout(heading)
        details.addLayout(form)
        details.addStretch(1)
        body = QtWidgets.QHBoxLayout()
        body.setSpacing(16)
        body.addWidget(SensorList(self.sensor_sel, registry, current_name))
        body.addLayout(details, 1)

        self._rebuild_picks(current_name, self._init_mono, self._init_four_lane)
        self._update_notes(current_name)
        self._sync_wiring_note()

        hint = QtWidgets.QLabel("Shutdown and unplug RPi before rewiring")
        hint.setObjectName("modalHint")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)

        buttons = QtWidgets.QHBoxLayout()
        cancel_btn = QtWidgets.QPushButton("Cancel")
        cancel_btn.clicked.connect(on_cancel)
        self.reboot_btn = QtWidgets.QPushButton("Apply && Reboot")
        self.reboot_btn.setProperty("sev", "warning")
        self.reboot_btn.clicked.connect(lambda: self._apply(then_reboot=True))
        self.apply_btn = QtWidgets.QPushButton("Apply && Shutdown")
        self.apply_btn.setObjectName("danger")
        self.apply_btn.clicked.connect(lambda: self._apply(then_reboot=False))
        self.primary_button = cancel_btn

        buttons.addWidget(cancel_btn)
        buttons.addStretch(1)
        buttons.addWidget(hint)
        buttons.addStretch(1)
        buttons.addWidget(self.reboot_btn)
        buttons.addWidget(self.apply_btn)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 18)
        lay.setSpacing(14)
        lay.addWidget(title)
        lay.addLayout(body, 1)
        lay.addWidget(hline())
        lay.addLayout(buttons)

        self._refresh_apply()

    def _on_sensor_changed(self) -> None:
        name = self.sensor_sel.current_value()
        # Restore picks only for the sensor we opened on. Others start color on 4 lanes
        reopened = name == self._init_name
        mono = self._init_mono if reopened else False
        four_lane = self._init_four_lane if reopened else True
        self._rebuild_picks(name, mono, four_lane)
        self._update_notes(name)
        self._refresh_apply()

    def _port_locks(self) -> set[str]:
        """Ports the camera cannot take under the current display selection."""
        selected = self.display_sel.current_value()
        offcat_kept = self._offcat_name is not None and selected == self._offcat_name
        if self._display_auto_detected or offcat_kept:
            return set(self._blocked_ports)
        # Catalog panel moves off the port the camera takes
        return set()

    def _on_wiring_changed(self) -> None:
        locks = self._port_locks()
        if locks != self._port_locks_applied:
            self._port_locks_applied = locks
            self.port_sel.set_options(
                [("cam0", "cam0"), ("cam1", "cam1")],
                current=self.port_sel.current_value(),
                disabled_values=locks,
            )
        self._sync_wiring_note()
        self._refresh_apply()

    def _sync_wiring_note(self) -> None:
        """State the wiring map, derived from the camera port."""
        if self._display_auto_detected:
            ports = ", ".join(sorted(self._blocked_ports))
            text = f"{ports} is used by the auto-detected touch display" if ports else ""
        elif self.display_sel.current_value() is not None:
            cam, disp = ("0", "1") if self.port_sel.current_value() == "cam0" else ("1", "0")
            text = f"Camera on CAM/DISP{cam}, touch display on CAM/DISP{disp}"
        else:
            text = ""
        self.wiring_note.setText(text)
        self.wiring_note.setVisible(bool(text))

    def _refresh_apply(self) -> None:
        """Both apply buttons go live only on selection change to a sensor this unit can boot."""
        selected = (
            self.sensor_sel.current_value(),
            self.port_sel.current_value(),
            bool(self.variant_sel.current_value()),
            bool(self.lanes_sel.current_value()),
            self.display_sel.current_value(),
        )
        initial = (
            self._init_name,
            self._init_port,
            self._init_mono,
            self._init_four_lane,
            self._init_display,
        )
        live = selected != initial and not self.missing_lbl.text()
        self.reboot_btn.setEnabled(live)
        self.apply_btn.setEnabled(live)

    def _update_notes(self, sensor_name: str | None) -> None:
        sensor = self._registry.by_name(sensor_name) if sensor_name else None
        self.name_lbl.setText(sensor_name or "")
        self.notes_lbl.setText(sensor.notes if sensor else "")
        self.notes_lbl.setVisible(bool(self.notes_lbl.text()))
        missing = ""
        if sensor and not self._overlay_exists(sensor.overlay):
            # Mainline overlays arrive with a newer kernel
            missing = "Driver not installed" if sensor.driver_package else "Needs System update"
        self.missing_lbl.setText(missing)
        self.missing_lbl.setVisible(bool(missing))

    def _rebuild_picks(self, sensor_name: str | None, mono: bool, four_lane: bool) -> None:
        sensor = self._registry.by_name(sensor_name) if sensor_name else None
        # Hidden row holds False, so Apply writes no param the overlay lacks
        mono_capable = bool(sensor and sensor.mono_capable)
        self.variant_sel.set_options(
            [("Color", False), ("Mono", True)], current=mono_capable and mono
        )
        self.variant_lbl.setVisible(mono_capable)
        self.variant_sel.setVisible(mono_capable)
        lanes_selectable = bool(sensor and sensor.lane_option)
        self.lanes_sel.set_options(
            [("2", False), ("4", True)], current=lanes_selectable and four_lane
        )
        self.lanes_lbl.setVisible(lanes_selectable)
        self.lanes_sel.setVisible(lanes_selectable)

    def _apply(self, then_reboot: bool) -> None:
        self._on_apply(
            self.sensor_sel.current_value(),
            self.port_sel.current_value(),
            bool(self.variant_sel.current_value()),
            bool(self.lanes_sel.current_value()),
            self.display_sel.current_value(),
            then_reboot,
        )
