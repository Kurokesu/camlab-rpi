# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later

"""MainWindow - fullscreen UI: viewfinder + status strip + controls + log."""

from __future__ import annotations

import logging
from collections.abc import Callable

from .. import network, updater
from ..camera import CameraEngine
from ..config_manager import ConfigManager, poweroff, reboot
from ..display import Backlight, DisplayManager, Topology
from ..dsi_panels import PanelRegistry
from ..focus_metric import FocusSampler
from ..integrity import IntegrityMonitor, LineSource, LogClassifier, tint_severity
from ..modes import mode_for, resolve_initial_mode
from ..qt import Qt, QtCore, QtGui, QtWidgets, Slot
from ..sensors import SensorRegistry
from ..settings import SettingsStore
from ..stats import RpiStats
from . import icons
from .about_dialog import AboutCard
from .chips import CTRL_SPEC, chip_sample, chip_text, fmt_ct, fmt_exposure, fmt_gain
from .control_sheet import ControlSheet, MonitorSheet
from .covers import BootCover, SwitchCover
from .log_panel import LogPanel
from .mirror_view import MirrorView
from .mode_dialog import ModeCard
from .overlay import ModalOverlay, message_card
from .power_card import PowerCard
from .rpi_stats import field_texts
from .screen_root import ScreenRoot, chrome_screen, mirror_screen, rect_text
from .sensor_dialog import SensorCard
from .settings_dialog import SettingsCard
from .status_strip import StatusStrip
from .style import (
    SEV_COLOR,
    SHUTDOWN_TINT,
    UiProfile,
    build_stylesheet,
    forced_screen,
    profile_for_rect,
)
from .viewfinder_area import ViewfinderArea
from .widgets import repolish, vline

log = logging.getLogger(__name__)

# Amber = "not showing the plain picture" (manual control, assist overlay)
_ACCENT_ON = "#e5c07b"
_ACCENT_OFF = "#d7dae0"

# Long enough for the card to reach the panel before a blocking call starts
_PAINT_MS = 80


def _pane_avail(rect: QtCore.QRect | None, *rows: QtWidgets.QWidget) -> tuple[int, int]:
    """Viewfinder size screen rect leaves once stacked rows take hint height."""
    if rect is None:
        return (0, 0)
    taken = sum(row.sizeHint().height() for row in rows)
    return rect.width(), max(rect.height() - taken, 0)


class MainWindow(QtWidgets.QMainWindow):
    def __init__(
        self,
        engine: CameraEngine,
        registry: SensorRegistry,
        panels: PanelRegistry,
        config: ConfigManager,
        capture: LineSource,
        classifier: LogClassifier,
        settings: SettingsStore,
        display_manager: DisplayManager | None = None,
        backlight: Backlight | None = None,
    ):
        super().__init__()
        self.engine = engine
        self.registry = registry
        self.panels = panels
        self.config = config
        self.capture = capture
        self.settings = settings
        self.monitor = IntegrityMonitor(classifier)
        self._overlay: ModalOverlay | None = None
        self._mode_avail = (0, 0)  # viewfinder size captured when mode card opens
        self._engine_started = False
        self._backlight = backlight
        # Output layout settled before Qt started, screens are already final
        self._topology = Topology.from_screens(QtWidgets.QApplication.screens())
        self._profile: UiProfile = profile_for_rect(chrome_screen(self._topology))
        self._display_key: Topology | None = None
        self._sev = ""  # severity tinting the log button
        self._log_btn_state: tuple | None = None  # last synced look, skips no-op restyles
        self._chip_values: dict[str, float] = {}  # last metadata reading per chip

        self.setWindowTitle("camlab")
        self.setStyleSheet(build_stylesheet(self._profile))

        self._root = ScreenRoot(self._make_mirror_view, forced_screen())
        central = self._root.chrome_pane
        self.setCentralWidget(self._root)
        # Focus sink: empty chrome click parks focus here, not on button
        central.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.status = StatusStrip()
        self.status.set_compact(self._profile.compact)
        root.addWidget(self.status)

        self.viewfinder_area = ViewfinderArea(engine)
        self.viewfinder_area.apply_profile(self._profile)
        self.viewfinder_area.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding
        )
        root.addWidget(self.viewfinder_area, 1)

        self._build_sheets()
        self._controls = self._build_controls_row()
        root.addWidget(self._controls)

        # Log panel starts collapsed. Equal stretch shrinks viewfinder when open
        self.log_panel = LogPanel(classifier)
        self.log_panel.setVisible(False)
        root.addWidget(self.log_panel, 1)

        self._wire()
        self._populate_static()
        mon = settings.get_monitor()
        self._monitor_sheet.seed(mon)
        if mon.histogram:
            self.engine.set_stats_output(True)
            self.viewfinder_area.set_histogram_enabled(True)
        # CDAF focus map overlay: image statistics, samples only while shown
        self.focus_sampler = FocusSampler(engine, parent=self)
        self.focus_sampler.sample.connect(lambda s: self.viewfinder_area.update_focus_map(s.heat))
        self.viewfinder_area.set_focus_map_enabled(mon.focus_map)
        self.focus_sampler.set_sampling(mon.focus_map, "map")
        self.viewfinder_area.set_assists(mon.peaking, mon.zebra, mon.zebra_threshold)
        # Seeding blocks sheet signals, so refresh the chip explicitly
        self._refresh_monitor_chip()
        # Start on inert sink so nothing highlighted until Tab
        central.setFocus(Qt.FocusReason.OtherFocusReason)

        self._build_shortcuts()
        self._build_timers()
        self._root.set_topology(self._topology)

        # Black covers over chrome: boot until first fullscreen, switch across a hotplug
        self._boot_cover: BootCover | None = BootCover(self._root, self, self._screen_rect)
        self._boot_cover.revealed.connect(self._on_boot_revealed)
        self._switch_cover = SwitchCover(self._root, self, self._screen_rect)

        self._watch_screens()
        if display_manager is not None:
            display_manager.topology_changed.connect(self._on_topology_changed)

    @property
    def profile(self) -> UiProfile:
        """Density chrome pane draws at."""
        return self._profile

    # construction
    def _build_sheets(self) -> None:
        # Sheets dock over viewfinder bottom edge. Exposure and gain span decades, log sliders
        self._control_sheets = {
            "exposure_us": ControlSheet("Exposure", fmt_exposure, log_scale=True, parent=self),
            "gain": ControlSheet("Gain", fmt_gain, log_scale=True, integer=False, parent=self),
            "colour_temp": ControlSheet("White balance", fmt_ct, parent=self),
        }
        self._monitor_sheet = MonitorSheet(parent=self)
        self._sheets: dict[str, ControlSheet | MonitorSheet] = {
            **self._control_sheets,
            "monitor": self._monitor_sheet,
        }
        self._open_sheet: str | None = None
        for sheet in self._sheets.values():
            sheet.setVisible(False)
            sheet.apply_profile(self._profile)
        self._match_sheet_heights()
        for key in CTRL_SPEC:
            self._control_sheets[key].changed.connect(
                lambda v, k=key: self._on_control_changed(k, v)
            )
        monitor = self._monitor_sheet
        monitor.changed.connect(self._on_monitor_changed)
        monitor.histogram_changed.connect(self._apply_histogram)
        monitor.focus_map_changed.connect(self._apply_focus_map)
        # Keep open sheet glued to viewfinder bottom edge on resize
        self.viewfinder_area.installEventFilter(self)

    def _build_controls_row(self) -> QtWidgets.QFrame:
        # Sensor/Mode merge status and chooser. Divider fences Shutdown against mis-clicks
        controls = QtWidgets.QFrame()
        controls.setObjectName("controls")
        crow = QtWidgets.QHBoxLayout(controls)
        self._crow = crow
        self._divider_pads: list[QtWidgets.QSpacerItem] = []
        px = self._profile.icon_px
        self.sensor_btn = QtWidgets.QPushButton()
        self.sensor_btn.clicked.connect(self._choose_sensor)
        self.mode_btn = QtWidgets.QPushButton()
        self.mode_btn.clicked.connect(self._choose_mode)
        self.mode_btn.setEnabled(bool(self.engine.modes))
        # Control chips: live value on button, amber when manual, click opens sheet
        # Born bare, _populate_static renders icon and placeholder before first paint
        self._ctrl_buttons: dict[str, QtWidgets.QPushButton] = {
            key: QtWidgets.QPushButton() for key in CTRL_SPEC
        }
        self.monitor_btn = QtWidgets.QPushButton(icons.icon("stroke_partial", px), " Monitor")
        self._sheet_buttons = dict(self._ctrl_buttons, monitor=self.monitor_btn)
        for key, btn in self._sheet_buttons.items():
            btn.setCheckable(True)
            # Chip styling anchors left so icon and label hold still as value grows
            btn.setObjectName("chip")
            btn.clicked.connect(lambda _=False, k=key: self._toggle_sheet(k))
        self.settings_btn = QtWidgets.QPushButton(icons.icon("settings", px), " Settings")
        self.settings_btn.clicked.connect(self._open_settings)
        self.log_btn = QtWidgets.QPushButton(icons.icon("terminal", px), " Log")
        self.log_btn.setCheckable(True)
        self.log_btn.toggled.connect(self._toggle_log)
        self.shutdown_btn = QtWidgets.QPushButton(
            icons.icon("power_settings_new", px, SHUTDOWN_TINT), " Shutdown"
        )
        self.shutdown_btn.setObjectName("danger")
        self.shutdown_btn.clicked.connect(self._open_power_card)

        self._chrome_btns = (
            self.sensor_btn,
            self.mode_btn,
            *self._ctrl_buttons.values(),
            self.monitor_btn,
            self.settings_btn,
            self.log_btn,
            self.shutdown_btn,
        )
        # QPushButton clamps icon to small default, set size explicitly
        # TabFocus keeps mouse click from leaving focus ring
        for btn in self._chrome_btns:
            btn.setIconSize(QtCore.QSize(px, px))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)

        # Sensor and Mode read as one group, so no divider between
        crow.addWidget(self.sensor_btn)
        crow.addWidget(self.mode_btn)
        self._add_divider(vline())
        for btn in self._ctrl_buttons.values():
            crow.addWidget(btn)
        crow.addWidget(self.monitor_btn)
        # Stretch splits evenly around divider, keeping it centered in gap
        self._mid_divider = vline()
        crow.addStretch(1)
        self._add_divider(self._mid_divider)
        crow.addStretch(1)
        crow.addWidget(self.settings_btn)
        crow.addWidget(self.log_btn)
        self._add_divider(vline())
        crow.addWidget(self.shutdown_btn)
        self._apply_row_metrics()
        return controls

    def _add_divider(self, divider: QtWidgets.QFrame) -> None:
        """Hairline plus its padding, tracked so a profile flip can retune the gap."""
        pads = (self._pad_item(), self._pad_item())
        self._crow.addItem(pads[0])
        self._crow.addWidget(divider)
        self._crow.addItem(pads[1])
        self._divider_pads.extend(pads)

    @staticmethod
    def _pad_item() -> QtWidgets.QSpacerItem:
        return QtWidgets.QSpacerItem(
            0,
            0,
            QtWidgets.QSizePolicy.Policy.Fixed,
            QtWidgets.QSizePolicy.Policy.Minimum,
        )

    def _build_shortcuts(self) -> None:
        # Window shortcuts fire regardless of child focus, cover main screen and modal overlay
        esc = QtGui.QShortcut(QtGui.QKeySequence(Qt.Key.Key_Escape), self)
        esc.setContext(Qt.ShortcutContext.WindowShortcut)
        esc.activated.connect(self._on_escape)
        for seq in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            sc = QtGui.QShortcut(QtGui.QKeySequence(seq), self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(self._on_return)

    def _build_timers(self) -> None:
        # Telemetry at 10 Hz: about the fastest a changing number stays readable
        self._status_timer = QtCore.QTimer(self)
        self._status_timer.setInterval(100)
        self._status_timer.timeout.connect(self._update_status)
        self._status_timer.start()

        # Board stats at 1 Hz. Load percentages are deltas, 10 Hz reads as noise
        self._rpi_stats = RpiStats()
        self._rpi_timer = QtCore.QTimer(self)
        self._rpi_timer.setInterval(1000)
        self._rpi_timer.timeout.connect(self._sample_rpi)
        self._rpi_timer.start()

        # Debounce persistence so slider drag is one write, not one per tick
        self._persist_timer = QtCore.QTimer(self)
        self._persist_timer.setSingleShot(True)
        self._persist_timer.setInterval(500)
        self._persist_timer.timeout.connect(self._persist_controls)

        # Backlight writes are live during drag, persistence is debounced
        self._backlight_pct: int | None = None
        self._backlight_persist = QtCore.QTimer(self)
        self._backlight_persist.setSingleShot(True)
        self._backlight_persist.setInterval(500)
        self._backlight_persist.timeout.connect(self._persist_backlight)

        # Refit lores once geometry stops moving. Display switches arrive as a resize burst
        self._refit_timer = QtCore.QTimer(self)
        self._refit_timer.setSingleShot(True)
        self._refit_timer.setInterval(500)
        self._refit_timer.timeout.connect(self._refit_lores)
        # Same settle as the refit, a profile switch measures mid-resize otherwise
        self._refit_timer.timeout.connect(self._check_chrome_fit)

    def _watch_screens(self) -> None:
        # Re-assert fullscreen whenever screen topology changes
        app = QtWidgets.QApplication.instance()
        app.screenAdded.connect(self._on_screen_added)
        app.screenRemoved.connect(self._on_screen_removed)
        app.primaryScreenChanged.connect(lambda _s: self._resync_fullscreen())
        for scr in app.screens():
            scr.geometryChanged.connect(lambda _g: self._resync_fullscreen())

    def _make_mirror_view(self, parent: QtWidgets.QWidget) -> MirrorView:
        """Called once both displays are lit, mirror needs chrome viewfinder first."""
        sheet = self._monitor_sheet
        rect = mirror_screen(self._topology, self._root.chrome_on_dsi)
        return MirrorView(
            self.engine,
            self.focus_sampler,
            lambda: sheet.state,
            profile_for_rect(rect),
            parent,
            screen_rect=rect,
        )

    @property
    def _live_mirror(self) -> MirrorView | None:
        """Mirror while both displays are lit."""
        mirror = self._root.mirror_view
        return mirror if isinstance(mirror, MirrorView) and not mirror.isHidden() else None

    # wiring
    def _wire(self) -> None:
        self.capture.line_received.connect(self.log_panel.append_line)
        self.capture.line_received.connect(self.monitor.feed)
        self.monitor.stats_changed.connect(self.log_panel.update_integrity)
        self.monitor.stats_changed.connect(self._on_integrity)
        self.status.stats_tapped.connect(self.viewfinder_area.toggle_stats_overlay)
        self.viewfinder_area.tapped.connect(self._on_viewfinder_tapped)
        # Clearing the view resets counts, so the two never disagree
        self.log_panel.cleared.connect(self.monitor.reset)
        # picamera2 delivers requests on the GUI thread, so this lands here directly
        self.engine.on_first_frame(self._on_first_frame)
        # Camera open predates this window, so its lines are still in the backlog
        self.capture.replay()

    def _populate_static(self) -> None:
        self._apply_chrome_texts()
        self._refresh_sensor_status()
        self._refresh_mode_status()
        self._refresh_control_buttons()
        self._render_chips(self.engine.telemetry.metadata or {})
        self._reserve_chip_widths()

    def _apply_chrome_texts(self) -> None:
        """Static button labels: full words on a monitor, icon-only compact."""
        compact = self._profile.compact
        self.monitor_btn.setText("" if compact else " Monitor")
        if self.monitor_btn.property("iconOnly") != compact:
            self.monitor_btn.setProperty("iconOnly", compact)
            repolish(self.monitor_btn)
        self.settings_btn.setText("" if compact else " Settings")
        self.shutdown_btn.setText("" if compact else " Shutdown")
        self._sync_log_button(self.log_btn.isChecked())

    def _apply_row_metrics(self) -> None:
        """Controls-row density: compact packs tighter so 800 px fits."""
        m = self._profile.row_margin
        self._crow.setContentsMargins(m, 6, m, 6)
        self._crow.setSpacing(self._profile.row_spacing)
        pad = self._profile.divider_pad
        for item in self._divider_pads:
            item.changeSize(
                pad, 0, QtWidgets.QSizePolicy.Policy.Fixed, QtWidgets.QSizePolicy.Policy.Minimum
            )
        self._crow.invalidate()
        self._mid_divider.setVisible(self._profile.compact)

    def _refresh_sensor_status(self) -> None:
        """Update the merged Sensor chip: selection text plus a detection glyph."""
        cur = self.config.get_current()
        sensor = self.registry.by_overlay(cur["overlay"]) if cur["overlay"] else None
        name = sensor.name if sensor else (cur["overlay"] or "unknown")
        mono = sensor is not None and sensor.picks(cur["options"])[0]
        variant = ", mono" if mono else ""
        if self._profile.compact:
            # Compact keeps just name. Port and variant live in dialog
            self.sensor_btn.setText(f" {name}")
        else:
            self.sensor_btn.setText(f" Sensor: {name} ({cur['port']}{variant})")

        detected = self.engine.info.get("Model")
        overlay = cur["overlay"]
        model = sensor.model if sensor else overlay
        if not detected:
            glyph, color = "error", "#e06c75"
        elif model and detected.lower() == model.lower():
            glyph, color = "check_circle", "#98c379"
        elif overlay:
            glyph, color = "warning", "#e5c07b"
        else:
            glyph, color = "photo_camera", "#aeb4bf"
        self.sensor_btn.setIcon(icons.icon(glyph, self._profile.icon_px, color))

    def _refresh_mode_status(self) -> None:
        """Update the merged Mode chip. Compact drops the format token."""
        m = self.engine.current_mode
        hdr = " HDR" if self.engine.hdr else ""
        if m is None:
            self.mode_btn.setText(" --" if self._profile.compact else " Mode: --")
        elif self._profile.compact:
            self.mode_btn.setText(f" {m.width}x{m.height}{hdr}")
        else:
            self.mode_btn.setText(f" Mode: {m.label()}{hdr}")
        self.mode_btn.setIcon(icons.icon("tune", self._profile.icon_px))

    def _refresh_control_buttons(self) -> None:
        """Show a control chip only when the camera offers that control."""
        ranges = self.engine.control_ranges()
        for key, btn in self._ctrl_buttons.items():
            btn.setVisible(key in ranges)
        # Monitor shaders draw on live stream, any camera qualifies
        self.monitor_btn.setVisible(self.viewfinder_area.has_camera)

    # slots
    def _sample_rpi(self) -> None:
        """One sample rendered once."""
        texts = field_texts(self._rpi_stats.sample())
        self.status.set_rpi_stats(texts)
        self.viewfinder_area.update_stats(texts)
        if (mirror := self._live_mirror) is not None:
            mirror.status.set_rpi_stats(texts)

    def _on_first_frame(self, boot_time: float) -> None:
        self.log_panel.set_boot_time(boot_time)
        log.info("first frame at boot time=%.1fs", boot_time)

    @Slot(object)
    def _on_integrity(self, stats) -> None:
        self._sev = tint_severity(stats)
        self._sync_log_button(self.log_btn.isChecked())

    def _update_status(self) -> None:
        # One snapshot read, so strip, chips and the mirror sit on the same frame
        t = self.engine.telemetry
        md = t.metadata or {}
        self.status.set_telemetry(
            t.frame,
            t.fps if t.fps > 0 else None,
            md.get("ExposureTime"),
            md.get("AnalogueGain"),
            md.get("DigitalGain"),
        )
        # Not every sensor offers SensorTemperature. None keeps the last reading
        self.status.set_temperature(md.get("SensorTemperature"))
        # Engine latches the ISP histogram, libcamera skips stats blob above 30 fps
        if self.engine.latest_histogram is not None:
            self.viewfinder_area.update_histogram(self.engine.latest_histogram)
        if self.focus_sampler.sampling:
            self.focus_sampler.poll()
        self._render_chips(md)
        if (mirror := self._live_mirror) is not None:
            mirror.update_status(t)

    def _render_chips(self, md: dict) -> None:
        """Chips carry live values, open sheet tracks value in auto.

        Metadata drops keys across a pipeline restart, so a gap keeps the last reading.
        """
        for key, spec in CTRL_SPEC.items():
            value = md.get(spec.md_key)
            if value is None:
                value = self._chip_values.get(key)
            else:
                self._chip_values[key] = value
            self._render_chip(key, value)
            if key == self._open_sheet:
                self._control_sheets[key].set_live(value)

    def _render_chip(self, key: str, value: float | None) -> None:
        """Value text ("--" until metadata) and manual accent. Compact drops label."""
        spec = CTRL_SPEC[key]
        text = chip_text(spec, value, self._profile.compact)
        btn = self._ctrl_buttons[key]
        if btn.text() != text:
            btn.setText(text)
            # Ratchet width so a metadata gap never shrinks a chip and shifts neighbors
            btn.setMinimumWidth(max(btn.minimumWidth(), btn.sizeHint().width()))
        self._set_chip_accent(btn, spec.glyph, getattr(self.engine.control_state, key) is not None)

    def _reserve_chip_widths(self) -> None:
        """Pin each chip to its widest realistic value so live data never moves the row."""
        for key, spec in CTRL_SPEC.items():
            btn = self._ctrl_buttons[key]
            btn.ensurePolished()  # sizeHint must measure with the QSS font
            sample = chip_sample(spec, self._profile.compact)
            current = btn.text()
            btn.setText(sample)
            btn.setMinimumWidth(btn.sizeHint().width())
            btn.setText(current)

    def _set_chip_accent(self, btn: QtWidgets.QPushButton, glyph: str, active: bool) -> None:
        """Amber accent on/off. Re-polish and re-tint only on a flip."""
        if btn.property("manual") == active:
            return
        btn.setProperty("manual", active)
        btn.setIcon(icons.icon(glyph, self._profile.icon_px, _ACCENT_ON if active else _ACCENT_OFF))
        repolish(btn)

    def _toggle_log(self, checked: bool) -> None:
        self.log_panel.setVisible(checked)
        self._sync_log_button(checked)

    def _sync_log_button(self, checked: bool) -> None:
        # One button both ways, pressed and relabeled when open, severity tinted when closed
        # Integrity ticks mostly re-report the same severity, skip those
        compact = self._profile.compact
        state = (checked, self._sev, compact, self._profile.icon_px)
        if state == self._log_btn_state:
            return
        self._log_btn_state = state
        color = SEV_COLOR.get(self._sev, _ACCENT_OFF)
        if checked:
            self.log_btn.setIcon(icons.icon("close", self._profile.icon_px))
            self.log_btn.setText("" if compact else " Close log")
        else:
            self.log_btn.setIcon(icons.icon("terminal", self._profile.icon_px, color))
            self.log_btn.setText("" if compact else " Log")
        self.log_btn.setProperty("sev", self._sev or None)
        repolish(self.log_btn)

    # control sheets (floating, viewfinder stays live)
    def _toggle_sheet(self, key: str) -> None:
        if self._open_sheet == key:
            self._close_sheet()
        else:
            self._show_sheet(key)

    def _show_sheet(self, key: str) -> None:
        self._open_sheet = key
        if key in self._ctrl_buttons:
            self._seed_sheet(key)  # monitor sheet holds its own state
        self._position_sheet(key)
        for k, sheet in self._sheets.items():
            sheet.setVisible(k == key)
        self._sheets[key].raise_()
        for k, btn in self._sheet_buttons.items():
            btn.setChecked(k == key)

    def _position_sheet(self, key: str) -> None:
        """Dock sheet to viewfinder bottom edge, flush with controls bar."""
        sheet = self._sheets[key]
        h = self._sheet_h
        pa = self.viewfinder_area
        origin = pa.mapTo(self, QtCore.QPoint(0, 0))
        sheet.setGeometry(origin.x(), origin.y() + pa.height() - h, pa.width(), h)

    def _match_sheet_heights(self) -> None:
        """Pin all sheets to tallest."""
        sheets = self._sheets.values()
        self._sheet_h = max(sheet.sizeHint().height() for sheet in sheets)
        for sheet in sheets:
            sheet.setFixedHeight(self._sheet_h)

    def eventFilter(self, obj, event) -> bool:
        if (
            obj is self.viewfinder_area
            and event.type() == QtCore.QEvent.Type.Resize
            and self._open_sheet is not None
        ):
            self._position_sheet(self._open_sheet)
        return super().eventFilter(obj, event)

    def _on_viewfinder_tapped(self) -> None:
        if self._open_sheet is not None:
            self._close_sheet()

    def _close_sheet(self) -> None:
        self._open_sheet = None
        for sheet in self._sheets.values():
            sheet.setVisible(False)
        for btn in self._sheet_buttons.values():
            btn.setChecked(False)
        self.centralWidget().setFocus(Qt.FocusReason.OtherFocusReason)

    def _seed_sheet(self, key: str) -> None:
        """Range, state and last live reading, silent (no changed emission)."""
        sheet = self._control_sheets[key]
        rng = self.engine.control_ranges().get(key)
        if rng:
            sheet.set_range(*rng)
        sheet.set_state(getattr(self.engine.control_state, key))
        sheet.set_live(self._chip_values.get(key))

    def _on_monitor_changed(self, peaking: bool, zebra: bool, threshold: float) -> None:
        self.viewfinder_area.set_assists(peaking, zebra, threshold)
        self._refresh_monitor_chip()

    def _refresh_monitor_chip(self) -> None:
        """Amber chip while anything the sheet owns draws, same accent as manual control."""
        s = self._monitor_sheet.state
        drawing = s.peaking or s.zebra or s.histogram or s.focus_map
        self._set_chip_accent(self.monitor_btn, "stroke_partial", drawing)

    def _on_control_changed(self, key: str, value) -> None:
        # Engine clamps, so reflect what was actually set
        st = self.engine.set_control_state(**{key: value})
        actual = getattr(st, key)
        if value is not None and actual is not None and actual != value:
            self._control_sheets[key].set_state(actual)
        self._persist_timer.start()

    def _persist_controls(self) -> None:
        overlay = self.config.get_current().get("overlay") or ""
        st = self.engine.control_state
        self.settings.set_controls(overlay, st.exposure_us, st.gain, st.colour_temp)

    def flush_settings(self) -> None:
        """Write final session state."""
        if self._persist_timer.isActive():
            self._persist_timer.stop()
            self._persist_controls()
        self._persist_ui()

    def _persist_ui(self) -> None:
        """Monitor toggles write once at quit."""
        state = self._monitor_sheet.state
        if state != self.settings.get_monitor():
            self.settings.set_monitor(state)

    @property
    def _modal_active(self) -> bool:
        return self._overlay is not None

    def _on_return(self) -> None:
        # Activate focused button. In modal, fall back to card primary so Enter works before tabbing
        # On inert sink, do nothing
        focused = QtWidgets.QApplication.focusWidget()
        if isinstance(focused, QtWidgets.QPushButton) and focused.isEnabled():
            focused.click()
            return
        if self._overlay is not None:
            primary = getattr(self._overlay.card, "primary_button", None)
            if primary is not None and primary.isEnabled():
                primary.click()

    def _on_escape(self) -> None:
        # Close frontmost open layer, otherwise Escape opens the power card
        if self._modal_active:
            self._close_modal()
        elif self._open_sheet is not None:
            self._close_sheet()
        elif self.log_btn.isChecked():
            self.log_btn.setChecked(False)
        else:
            self._open_power_card()

    # in-window modals: Cage renders separate top-level dialogs as a tiny unusable artifact
    def _open_modal(self, card) -> None:
        if self._modal_active:
            return  # one modal at a time
        # Sheet under backdrop would look interactive, close it. State lives in engine
        self._close_sheet()
        # Frost viewfinder. Without camera hides placeholder text
        self.viewfinder_area.set_frost(True)
        # Overlay traps Tab. Backdrop press cancels, same as Escape. Enter/Escape are shortcuts
        self._overlay = ModalOverlay(
            self._root.chrome_pane,
            card,
            self._profile,
            on_backdrop=self._close_modal,
        )

    def _close_modal(self) -> None:
        if self._overlay is not None:
            self._overlay.dismiss()
            self._overlay = None
        self.viewfinder_area.set_frost(False)
        # Park focus on inert sink, Qt would otherwise restore pre-modal widget
        self.centralWidget().setFocus(Qt.FocusReason.OtherFocusReason)

    def _show_message(self, title: str, message: str) -> None:
        self._close_modal()
        self._open_modal(message_card(title, message, [("OK", "", self._close_modal)]))

    def _choose_mode(self) -> None:
        if not self.engine.modes:
            self._show_message("No modes", "No selectable sensor modes were enumerated")
            return
        self._mode_avail = self._lores_avail()
        card = ModeCard(
            self.engine.modes,
            self.engine.current_mode,
            self.engine.fps_current,
            self.engine.fps_fixed,
            self.engine.hflip,
            self.engine.hdr,
            on_apply=self._apply_mode,
            on_cancel=self._close_modal,
            compact=self._profile.compact,
        )
        self._open_modal(card)

    def _apply_mode(
        self,
        size: tuple[int, int],
        bit_depth: int,
        fps: float,
        fps_fixed: bool,
        hflip: bool,
        hdr: bool | None,
    ) -> None:
        self._close_modal()
        if hdr is not None and hdr != self.engine.hdr:
            self._apply_hdr(hdr, fps_fixed, hflip)
            return
        mode = mode_for(self.engine.modes, size, int(bit_depth))
        if mode is None:
            self._show_message("Mode unavailable", "That mode is no longer available")
            return
        try:
            self.engine.apply_mode(mode, float(fps), self._mode_avail, fps_fixed, hflip=hflip)
        except Exception as exc:
            log.exception("apply mode failed")
            self._show_message("Mode change failed", str(exc))
            return
        overlay = self.config.get_current().get("overlay") or ""
        self.settings.set_mode(
            overlay, size, int(bit_depth), float(fps), fps_fixed, self.engine.hflip, bool(hdr)
        )
        self.monitor.reset()
        self._refresh_mode_status()
        # New mode may re-clamp manual values
        self._persist_timer.start()

    def _apply_hdr(self, hdr: bool, fps_fixed: bool, hflip: bool) -> None:
        """Reopen camera with sensor HDR switched, on the nearest mode it offers."""
        cur = self.engine.current_mode
        pick = (
            {"size": cur.size, "bit_depth": cur.bit_depth, "fps": self.engine.fps_current}
            if cur
            else None
        )
        error: Exception | None = None
        try:
            self.engine.set_hdr(hdr)
        except Exception as exc:
            log.exception("HDR change failed")
            error = exc
        try:
            mode, fps = resolve_initial_mode(self.engine.modes, pick)
            self.engine.configure_mode(mode, fps, self._mode_avail, fps_fixed, hflip=hflip)
            self.engine.start()
        except Exception as exc:
            log.exception("camera restart failed")
            error = error or exc
        else:
            if error is None:
                overlay = self.config.get_current().get("overlay") or ""
                self.settings.set_mode(
                    overlay, mode.size, mode.bit_depth, fps, fps_fixed, self.engine.hflip, hdr
                )
        self.monitor.reset()
        self._refresh_mode_status()
        self._refresh_control_buttons()
        # HDR drops manual exposure and gain
        self._persist_timer.start()
        if error is not None:
            self._show_message("HDR change failed", str(error))

    def _display_name_current(self, disp: dict) -> str | None:
        """Catalog name for the current display block, raw overlay when off-catalog."""
        if not disp["present"] or not disp["overlay"]:
            return None
        panel = self.panels.by_overlay(disp["overlay"].split(",")[0])
        return panel.name if panel else disp["overlay"]

    def _choose_sensor(self) -> None:
        cur = self.config.get_current()
        sensor = self.registry.by_overlay(cur["overlay"]) if cur["overlay"] else None
        mono, four_lane = sensor.picks(cur["options"]) if sensor else (False, False)
        disp = self.config.get_current_display()
        blocked = self.config.blocked_ports_next_boot()
        card = SensorCard(
            self.registry,
            self.panels,
            sensor.name if sensor else None,
            cur["port"],
            mono,
            four_lane,
            self._display_name_current(disp),
            # Blocked with no display block means firmware brought the panel up
            display_auto_detected=bool(blocked) and not disp["present"],
            blocked_ports=blocked,
            overlay_exists=self.config.overlay_exists,
            on_apply=self._apply_sensor,
            on_cancel=self._close_modal,
        )
        self._open_modal(card)

    def _apply_sensor(
        self,
        sensor_name: str,
        port: str,
        mono: bool,
        four_lane: bool,
        display_name: str | None,
        then_reboot: bool,
    ) -> None:
        self._close_modal()
        chosen = self.registry.by_name(sensor_name)
        if chosen is None:
            return
        options = chosen.overlay_options(mono, four_lane)
        # Flush before the rewrite: persisted controls key by overlay, about to change
        self.flush_settings()
        disp = self.config.get_current_display()
        panel = self.panels.by_name(display_name)
        if panel is not None:
            target_raw = ConfigManager.compose_display_overlay(panel.overlay, port)
        elif display_name is not None:  # off-catalog block kept as-is
            target_raw = disp["overlay"]
        else:
            target_raw = None
        display_written = False
        try:
            # Display first, the camera write validates its port against that block
            if target_raw != disp["overlay"]:
                self.config.apply_display(target_raw)
                display_written = True
            self.config.apply(chosen.overlay, port, options)
        except Exception as exc:  # noqa: BLE001 surface the failure, do not power off
            detail = str(exc)
            log.error("apply failed: %s", detail)
            if display_written:
                # Camera write failed after the display one, undo to avoid a half-apply
                try:
                    self.config.apply_display(disp["overlay"])
                except Exception:
                    log.exception("display rollback failed")
                    detail += " The display change stuck, re-apply to undo it."
            self._show_message("Apply failed", detail)
            return
        action, label = (reboot, "Reboot") if then_reboot else (poweroff, "Shutdown")
        self._power_action(action, label)

    def _open_settings(self) -> None:
        # Also the way back from About, so drop that card first. No-op from chrome
        self._close_modal()
        # Brightness only while DSI is lit, as only display with backlight
        backlight_pct = None
        if (
            self._topology.dsi is not None
            and self._backlight is not None
            and self._backlight.available
        ):
            backlight_pct = self._backlight.get_percent()
        card = SettingsCard(
            settings=self.settings,
            backlight_pct=backlight_pct,
            on_apply_network=self._apply_network,
            on_backlight=self._on_backlight,
            on_grey_world=self.engine.set_grey_world,
            on_cancel=self._close_modal,
            on_about=self._open_about,
        )
        self._open_modal(card)

    def _open_about(self) -> None:
        # Drills in from Settings, so the card it came from goes away with it
        self._close_modal()
        self._open_modal(
            AboutCard(
                updater.inventory(),
                updater.update_path(),
                updater.read_state(),
                on_apply=self._confirm_update,
                on_back=self._open_settings,
                compact=self._profile.compact,
            )
        )

    def _confirm_update(self, ids: list[str], labels: list[str]) -> None:
        self._close_modal()
        note = "Installs on reboot, takes a few minutes"
        if len(labels) > 1:
            # Names go in the body, an unwrapped title would stretch the card
            title = f"Update {len(labels)} components?"
            note = f"{', '.join(labels)}. {note}"
        else:
            title = f"Update {labels[0]}?"
        self._open_modal(
            message_card(
                title,
                note,
                [
                    ("Cancel", "", self._close_modal),
                    ("Update", "danger", lambda: self._apply_update(ids)),
                ],
            )
        )

    def _apply_update(self, ids: list[str]) -> None:
        self._close_modal()
        self.flush_settings()
        self._open_modal(message_card("Starting the update", "", []))
        # Painted first: arming surveys apt and then reboots, all of it blocking
        QtCore.QTimer.singleShot(_PAINT_MS, lambda: self._arm_update(ids))

    def _arm_update(self, ids: list[str]) -> None:
        try:
            updater.request_apply(*ids)
        except Exception as exc:  # noqa: BLE001 surface the failure, the app stays up
            log.error("update apply failed: %s", exc)
            self._show_message("Update failed", str(exc))

    def _on_backlight(self, pct: int) -> bool:
        """Live during drag: the panel itself is the feedback."""
        if self._backlight is None:
            return False
        if not self._backlight.set_percent(pct):
            return False
        self._backlight_pct = int(pct)
        self._backlight_persist.start()
        return True

    def _persist_backlight(self) -> None:
        if self._backlight_pct is not None:
            self.settings.set_backlight(self._backlight_pct)

    def _apply_histogram(self, enabled: bool) -> None:
        self.engine.set_stats_output(enabled)
        self.viewfinder_area.set_histogram_enabled(enabled)
        self._refresh_monitor_chip()
        log.info("histogram overlay %s", "on" if enabled else "off")

    def _apply_focus_map(self, enabled: bool) -> None:
        self.viewfinder_area.set_focus_map_enabled(enabled)
        self.focus_sampler.set_sampling(enabled, "map")
        self._refresh_monitor_chip()
        log.info("focus map overlay %s", "on" if enabled else "off")

    def _apply_network(self, enabled: bool) -> None:
        self._close_modal()
        try:
            network.set_enabled(enabled)
        except Exception as exc:  # noqa: BLE001
            log.error("network toggle failed: %s", exc)
            self._show_message("Network toggle failed", str(exc))
            return
        log.info("networking %s", "enabled" if enabled else "disabled")

    def _open_power_card(self) -> None:
        card = PowerCard(
            on_reboot=lambda: self._power_action(reboot, "Reboot"),
            on_shutdown=lambda: self._power_action(poweroff, "Shutdown"),
            on_cancel=self._close_modal,
        )
        self._open_modal(card)

    def _power_action(self, action: Callable[[], None], label: str) -> None:
        self._close_modal()
        self.flush_settings()
        try:
            action()
        except Exception as exc:  # noqa: BLE001
            log.error("%s failed: %s", label.lower(), exc)
            self._show_message(f"{label} failed", str(exc))

    # lifecycle
    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refit_timer.start()
        self._switch_cover.on_resize()
        # Camera's blocking start hides behind the boot cover, so kick it off at fullscreen
        if self._boot_cover is not None and self._boot_cover.on_resize():
            QtCore.QTimer.singleShot(0, self._start_engine)

    @Slot()
    def _on_boot_revealed(self) -> None:
        self._boot_cover.deleteLater()
        self._boot_cover = None
        QtCore.QTimer.singleShot(0, self._start_engine)

    def _on_screen_added(self, screen) -> None:
        self._blank_for_switch()
        screen.geometryChanged.connect(lambda _g: self._resync_fullscreen())
        self._resync_fullscreen()

    def _on_screen_removed(self, _screen) -> None:
        self._blank_for_switch()
        self._resync_fullscreen()

    def _blank_for_switch(self) -> None:
        if self._boot_cover is None:  # boot cover already blanks everything
            self._switch_cover.blank()

    def _on_topology_changed(self, topology) -> None:
        """Outputs settled: place panes, swap profile and fullscreen, refit lores."""
        self._topology = topology
        self._root.set_topology(topology)
        if topology == self._display_key:
            return
        self._display_key = topology
        log.info(
            "display: dsi %s, monitor %s, bounds %s",
            rect_text(topology.dsi),
            rect_text(topology.monitor),
            rect_text(topology.bounds),
        )
        # Hotplug hands chrome back to monitor, as fresh start does
        self._seat_chrome(False)
        self._resync_fullscreen()

    def claim_display(self, on_dsi: bool) -> bool:
        """Move chrome to display behind press, reporting whether it moved. Needs both lit."""
        both_lit = self._topology.dsi is not None and self._topology.monitor is not None
        if not both_lit or on_dsi == self._root.chrome_on_dsi:
            return False
        log.info("chrome claimed by %s", "touch" if on_dsi else "mouse")
        self._seat_chrome(on_dsi)
        return True

    def _seat_chrome(self, on_dsi: bool) -> None:
        """Chrome and mirror each dress for display they now sit on."""
        self._root.set_chrome_on_dsi(on_dsi)
        profile = profile_for_rect(chrome_screen(self._topology, on_dsi))
        if profile != self._profile:
            self._apply_profile(profile)
        if (mirror := self._live_mirror) is not None:
            rect = mirror_screen(self._topology, on_dsi)
            mirror.apply_profile(profile_for_rect(rect), rect)
        self._refit_timer.start()

    def _check_chrome_fit(self) -> None:
        """Chrome wider than the screen clips silently, so say so loudly."""
        pane = self._root.chrome_pane
        hint = pane.minimumSizeHint().width()
        if hint > pane.width():
            log.warning(
                "chrome minimum width %d px exceeds the %d px screen, right edge will clip",
                hint,
                pane.width(),
            )

    def _apply_profile(self, profile: UiProfile) -> None:
        """Re-skin live for a new display class (monitor or touch panel)."""
        self._profile = profile
        self.setStyleSheet(build_stylesheet(profile))
        px = profile.icon_px
        for btn in self._chrome_btns:
            btn.setIconSize(QtCore.QSize(px, px))
        # Accents re-tint only on flips, clear the latch so icons rebuild at the new size
        for btn in self._sheet_buttons.values():
            btn.setProperty("manual", None)
        self.settings_btn.setIcon(icons.icon("settings", px))
        self.shutdown_btn.setIcon(icons.icon("power_settings_new", px, SHUTDOWN_TINT))
        self._apply_row_metrics()
        for sheet in self._sheets.values():
            sheet.apply_profile(profile)
        self._match_sheet_heights()
        if self._open_sheet is not None:
            self._position_sheet(self._open_sheet)
        self.status.set_compact(profile.compact)
        self.viewfinder_area.apply_profile(profile)
        # A monitor already shows the full cluster in the strip
        if not profile.compact:
            self.viewfinder_area.set_stats_overlay(False)
        self._populate_static()
        self._refresh_monitor_chip()
        self._update_status()
        if self._overlay is not None:
            self._overlay.apply_profile(profile)

    def _lores_avail(self) -> tuple[int, int]:
        """Largest viewfinder across both displays.

        Each display peaks carrying mirror.
        """
        forced = forced_screen()  # dev preview shrinks pane below screen
        pane = (
            QtCore.QRect(0, 0, *forced)
            if forced
            else chrome_screen(self._topology, self._root.chrome_on_dsi)
        )
        if (mirror := self._live_mirror) is None:
            return _pane_avail(pane, self.status, self._controls)
        sizes = (_pane_avail(pane, self.status), _pane_avail(mirror.screen_rect, mirror.status))
        return max(sizes, key=lambda s: s[0] * s[1])

    def _refit_lores(self) -> None:
        if not self._engine_started:
            return
        try:
            if self.engine.refit_lores(self._lores_avail()):
                log.info("lores stream refit to %dx%d", *self.engine.size)
        except Exception as exc:  # noqa: BLE001
            log.error("lores refit failed: %s", exc)

    def _resync_fullscreen(self) -> None:
        # Deferred so Qt finishes updating its QScreen state first
        QtCore.QTimer.singleShot(0, self._apply_fullscreen)

    def _screen_rect(self) -> QtCore.QRect | None:
        """Union of lit screens, Qt's placeholder screen when none is lit."""
        if not self._topology.bounds.isEmpty():
            return self._topology.bounds
        screen = self.screen() or QtWidgets.QApplication.primaryScreen()
        return None if screen is None else screen.geometry()

    def _apply_fullscreen(self) -> None:
        g = self._screen_rect()
        if g is None:
            return
        if self._boot_cover is not None:
            self._boot_cover.sync_geometry(g)
        if self.isFullScreen() and abs(self.width() - g.width()) <= 1:
            self._switch_cover.arm_lift()
            return
        log.info(
            "fullscreen resync: window=%dx%d screen=%dx%d",
            self.width(),
            self.height(),
            g.width(),
            g.height(),
        )
        # showFullScreen no-ops while Qt believes fullscreen, drop to normal first
        self.showNormal()
        self.showFullScreen()

    def _start_engine(self) -> None:
        if self._engine_started:
            return
        self._engine_started = True
        if self.engine.picam2 is None or self.engine.current_mode is None:
            return
        # Boot configured lores without viewfinder size, camera not started so refit is free
        self._refit_lores()
        try:
            self.engine.start()
        except Exception as exc:  # noqa: BLE001
            log.error("camera start failed: %s", exc)

    # No quit affordance by design: exiting a kiosk drops to a blank tty
    def closeEvent(self, event) -> None:
        try:
            self.engine.stop()
        finally:
            super().closeEvent(event)
