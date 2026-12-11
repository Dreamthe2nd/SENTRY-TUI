"""JARVIS Room Sentry - True-Transparent Catppuccin HUD ('Sentry') with Dynamic 3D Particle Orb."""

from __future__ import annotations

import argparse
from datetime import datetime
import math
from pathlib import Path
import threading
from typing import Any

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, ScrollableContainer, Vertical
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import (
    Button,
    ContentSwitcher,
    DataTable,
    Footer,
    Input,
    RichLog,
    Select,
    Static,
)

from pc.engine import (
    SentryEngine,
    detect_local_ip,
    scan_com_ports,
)
from pc.orb_window import launch_orb_window

SENTRY_GRAFFITI = [
    r"  _________              __                ",
    r" /   _____/ ____   _____/  |________ ___.__.",
    r" \_____  \_/ __ \ /    \   __\_  __ <   |  |",
    r" /        \  ___/|   |  \  |  |  | \/\___  |",
    r"/_______  /\___  >___|  /__|  |__|   / ____|",
    r"        \/     \/     \/             \/     ",
]

_BRAILLE_MAP = (
    (0x01, 0x02, 0x04, 0x40),
    (0x08, 0x10, 0x20, 0x80),
)

# Precompute 300 Fibonacci sphere unit vertices with spherical coords for harmonic ripples
_ORB_POINTS: list[tuple[float, float, float, float, float, int]] = []
_N_POINTS = 300
_GOLDEN_ANGLE = math.pi * (3.0 - math.sqrt(5.0))
for _i in range(_N_POINTS):
    _y = 1.0 - (_i / float(_N_POINTS - 1)) * 2.0
    _r = math.sqrt(max(0.0, 1.0 - _y * _y))
    _theta = _GOLDEN_ANGLE * _i
    _x = math.cos(_theta) * _r
    _z = math.sin(_theta) * _r
    _lat = math.asin(max(-1.0, min(1.0, _y)))
    _band = int(((_y + 1.0) * 0.5) * 15.99)
    _ORB_POINTS.append((_x, _y, _z, _lat, _theta, _band))


def _lerp_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> str:
    t = max(0.0, min(1.0, t))
    r = int(c1[0] + (c2[0] - c1[0]) * t)
    g = int(c1[1] + (c2[1] - c1[1]) * t)
    b = int(c1[2] + (c2[2] - c1[2]) * t)
    return f"#{r:02x}{g:02x}{b:02x}"


def _gradient_text(
    text: str,
    c_start: tuple[int, int, int],
    c_mid: tuple[int, int, int],
    c_end: tuple[int, int, int],
    bold: bool = False,
) -> Text:
    out = Text()
    n = max(1, len(text) - 1)
    for idx, ch in enumerate(text):
        t = idx / n
        if t < 0.5:
            col = _lerp_rgb(c_start, c_mid, t * 2.0)
        else:
            col = _lerp_rgb(c_mid, c_end, (t - 0.5) * 2.0)
        out.append(ch, style=f"bold {col}" if bold else col)
    return out


# Catppuccin Graffiti Banner Palette (#B4BEFE -> #89DCEB -> #94E2D5)
_C_LAVENDER = (180, 190, 254)
_C_SKY_CAT = (137, 220, 235)
_C_TEAL_CAT = (148, 226, 213)

# JARVIS Ice-Blue Palette for Audio Visualizers (#E0F2FE -> #38BDF8 -> #0284C7)
_C_ICE = (224, 242, 254)
_C_SKY = (56, 189, 248)
_C_DEEP = (2, 132, 199)
_C_BACK = (3, 105, 161)


class ParticleOrbWidget(Widget):
    """Kons Spicetify-style 3D Braille Particle Sphere with spherical harmonic audio ripples."""

    def __init__(self, id: str | None = None) -> None:
        super().__init__(id=id)
        self._spectrum: list[float] = [0.0] * 16
        self._env: float = 0.0
        self._muted: bool = False
        self._angle_y: float = 0.0
        self._angle_x: float = 0.25
        self._phase: float = 0.0

    def update_audio(self, spectrum: list[float], rms: int, muted: bool) -> None:
        if len(spectrum) == 32:
            self._spectrum = [(spectrum[i] + spectrum[i + 1]) * 0.5 for i in range(0, 32, 2)]
        elif len(spectrum) == 16:
            self._spectrum = spectrum
        else:
            self._spectrum = [0.0] * 16
        self._muted = muted
        # Fast-attack / slow-decay envelope tuned for normal speech (RMS 20-200)
        target_env = min(1.0, max(0.0, (rms - 12) / 150.0))
        if target_env > self._env:
            self._env = 0.65 * target_env + 0.35 * self._env
        else:
            self._env = 0.12 * target_env + 0.88 * self._env

        self._angle_y += 0.045 + self._env * 0.11
        self._angle_x = 0.28 * math.sin(self._angle_y * 0.45)
        self._phase += 0.16 + self._env * 0.28
        self.refresh()

    def render(self) -> Text:
        w = max(16, self.size.width)
        h = max(6, self.size.height)
        if self._muted:
            txt = Text("\n" * (h // 2))
            txt.append(" " * max(0, (w - 22) // 2) + " MICROPHONE MUTED", style="#F38BA8")
            return txt

        pw = w * 2
        ph = h * 4
        cx, cy = pw / 2.0, ph / 2.0
        base_r = min(pw * 0.33, ph * 0.37)

        grid = [[0] * w for _ in range(h)]
        zbuf = [[-999.0] * w for _ in range(h)]

        cos_y, sin_y = math.cos(self._angle_y), math.sin(self._angle_y)
        cos_x, sin_x = math.cos(self._angle_x), math.sin(self._angle_x)

        bass = sum(self._spectrum[:4]) / 4.0
        mid = sum(self._spectrum[4:10]) / 6.0
        treble = sum(self._spectrum[10:]) / 6.0

        for px, py, pz, lat, lon, band in _ORB_POINTS:
            x1 = px * cos_y + pz * sin_y
            z1 = -px * sin_y + pz * cos_y
            y2 = py * cos_x - z1 * sin_x
            z2 = py * sin_x + z1 * cos_x

            band_e = self._spectrum[band]
            harmonic = math.sin(lat * 4.0 + self._phase) * math.cos(lon * 3.0 - self._phase * 0.8)
            ripple = harmonic * (0.14 + self._env * 0.36 + mid * 0.25 + treble * 0.20)
            disp = 1.0 + self._env * 0.26 + bass * 0.28 + band_e * 0.32 + ripple

            sx = int(cx + x1 * base_r * disp)
            sy = int(cy + y2 * base_r * disp)
            if 0 <= sx < pw and 0 <= sy < ph:
                ci, ri = sx // 2, sy // 4
                grid[ri][ci] |= _BRAILLE_MAP[sx % 2][sy % 4]
                if z2 > zbuf[ri][ci]:
                    zbuf[ri][ci] = z2

        out = Text()
        for r in range(h):
            for c in range(w):
                bits = grid[r][c]
                if bits == 0:
                    out.append(" ")
                else:
                    depth_t = (zbuf[r][c] + 1.0) * 0.5
                    col = _lerp_rgb(_C_BACK, _C_ICE, min(1.0, depth_t + self._env * 0.15))
                    out.append(chr(0x2800 + bits), style=col)
            if r < h - 1:
                out.append("\n")
        return out


class LabelDeviceModal(ModalScreen[tuple[str, str] | None]):
    """Minimal transparent modal to assign a device alias."""

    CSS = """
    LabelDeviceModal {
        align: center middle;
        background: ansi_default;
    }
    #label-dialog {
        width: 56;
        height: auto;
        padding: 1 2;
        background: ansi_default;
        border: round #89B4FA;
    }
    #label-title {
        color: #CBA6F7;
        text-style: bold;
        margin-bottom: 1;
        background: ansi_default;
    }
    #label-actions {
        margin-top: 1;
        height: auto;
        align: right middle;
        background: ansi_default;
    }
    """

    def __init__(self, prefill_ident: str = "") -> None:
        super().__init__()
        self.prefill_ident = prefill_ident

    def compose(self) -> ComposeResult:
        with Container(id="label-dialog"):
            yield Static("◈ Assign Device Alias", id="label-title")
            yield Input(
                value=self.prefill_ident,
                placeholder="MAC, Cluster ID, or IP",
                id="input-ident",
            )
            yield Input(placeholder="Friendly alias (e.g. Owner Phone)", id="input-label")
            with Horizontal(id="label-actions"):
                yield Button("Cancel", id="btn-cancel", classes="pill-btn")
                yield Button("Save", id="btn-save", classes="pill-btn")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-cancel":
            self.dismiss(None)
            return
        ident = self.query_one("#input-ident", Input).value.strip()
        label = self.query_one("#input-label", Input).value.strip()
        if ident and label:
            self.dismiss((ident, label))
        else:
            self.dismiss(None)


class JarvisSentryApp(App[None]):
    """True-Transparent Catppuccin Mocha / Tokyo Night Developer HUD ('Sentry')."""

    TITLE = "Sentry"
    ansi_color = True

    CSS = """
    Screen {
        background: ansi_default;
        color: #CDD6F4;
    }
    Static {
        background: ansi_default;
    }
    #top-bar {
        height: 7;
        background: ansi_default;
        border-bottom: solid #45475A;
        padding: 0 1;
    }
    #ascii-logo {
        width: 48;
        height: 6;
        background: ansi_default;
    }
    #status-strip {
        width: 1fr;
        height: 6;
        background: ansi_default;
        content-align: right middle;
        padding-right: 1;
    }
    #view-switcher {
        height: 1fr;
        background: ansi_default;
    }
    #hud-view {
        height: 1fr;
        padding: 0 1;
        background: ansi_default;
    }
    #left-pane {
        width: 55%;
        height: 1fr;
        margin-right: 1;
        background: ansi_default;
    }
    #right-pane {
        width: 45%;
        height: 1fr;
        background: ansi_default;
    }
    .panel {
        background: ansi_default;
        border: round #45475A;
        border-title-color: #CBA6F7;
        border-title-style: bold;
        border-subtitle-color: #A6ADC8;
        padding: 0 1;
        margin-top: 1;
    }
    .panel:focus-within {
        border: round #89B4FA;
    }
    #radar-panel {
        height: 1fr;
        margin-bottom: 1;
    }
    #orb-panel {
        height: 48%;
    }
    #comms-panel {
        height: 52%;
        margin-bottom: 1;
    }
    ParticleOrbWidget {
        height: 1fr;
        background: ansi_default;
    }
    DataTable {
        height: 1fr;
        background: ansi_default;
    }
    DataTable > .datatable--header {
        background: ansi_default;
        color: #CBA6F7;
        text-style: bold;
    }
    DataTable > .datatable--cursor {
        background: #313244;
        color: #CDD6F4;
    }
    #transcript-log {
        height: 64%;
        background: ansi_default;
        color: #CDD6F4;
        border-bottom: solid #45475A;
    }
    #event-ticker {
        height: 36%;
        background: ansi_default;
        color: #A6ADC8;
    }
    #settings-view {
        height: 1fr;
        padding: 1 2;
        background: ansi_default;
    }
    #settings-cols {
        height: auto;
        background: ansi_default;
    }
    .settings-col {
        width: 1fr;
        height: auto;
        background: ansi_default;
        border: round #45475A;
        border-title-color: #CBA6F7;
        border-title-style: bold;
        padding: 1 2;
        margin-right: 1;
    }
    .row-line {
        height: 3;
        background: ansi_default;
        align: left middle;
    }
    .field-label {
        width: 21;
        color: #A6ADC8;
        background: ansi_default;
    }
    Input {
        width: 1fr;
        background: ansi_default;
        border: none;
        border-bottom: solid #45475A;
        color: #CDD6F4;
    }
    Input:focus {
        border-bottom: solid #89B4FA;
        color: #CDD6F4;
    }
    Select {
        width: 1fr;
        background: ansi_default;
        border: none;
        border-bottom: solid #45475A;
    }
    Select:focus {
        border-bottom: solid #89B4FA;
    }
    .pill-btn {
        background: ansi_default;
        color: #89B4FA;
        border: round #45475A;
        min-width: 12;
        height: 3;
        margin-right: 1;
    }
    .pill-btn:hover, .pill-btn:focus {
        border: round #89B4FA;
        color: #CDD6F4;
        background: ansi_default;
    }
    #settings-actions {
        height: auto;
        margin-top: 1;
        background: ansi_default;
    }
    #settings-status {
        height: auto;
        margin-top: 1;
        padding: 0 1;
        background: ansi_default;
        border: round #45475A;
        color: #A6E3A1;
    }
    Footer {
        background: ansi_default;
        color: #A6ADC8;
        border-top: solid #45475A;
    }
    """

    BINDINGS = [
        Binding("1", "show_hud", "HUD"),
        Binding("2", "show_settings", "Settings"),
        Binding("o", "show_settings", "Settings", show=False),
        Binding("v", "launch_orb", "Orb"),
        Binding("l", "label_device", "Label"),
        Binding("s", "scan_lan", "LAN Scan"),
        Binding("m", "toggle_ping", "Mute Ping"),
        Binding("c", "clear_logs", "Clear"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, engine: SentryEngine, open_orb: bool = False) -> None:
        super().__init__()
        self.engine = engine
        self._open_orb = open_orb
        self._last_event_count = 0
        self._last_transcript_count = 0
        self._pass_masked = True
        self._yasb_env = 0.0

    def compose(self) -> ComposeResult:
        with Horizontal(id="top-bar"):
            yield Static(self._render_ascii_logo(), id="ascii-logo")
            yield Static("", id="status-strip")

        with ContentSwitcher(initial="hud-view", id="view-switcher"):
            with Horizontal(id="hud-view"):
                with Vertical(id="left-pane"):
                    radar = Container(id="radar-panel", classes="panel")
                    radar.border_title = "◉ Device Radar  [L] Label  [S] Scan"
                    radar.border_subtitle = "0 active"
                    with radar:
                        yield DataTable(id="radar-table", cursor_type="row", zebra_stripes=False)

                with Vertical(id="right-pane"):
                    orb = Container(id="orb-panel", classes="panel")
                    orb.border_title = "♫ 3D Acoustic Particle Orb"
                    orb.border_subtitle = "STANDBY"
                    with orb:
                        yield ParticleOrbWidget(id="particle-orb")

                    comms = Container(id="comms-panel", classes="panel")
                    comms.border_title = "▸ Whisper Transcripts & Events  [C] Clear"
                    comms.border_subtitle = "pending"
                    with comms:
                        yield RichLog(id="transcript-log", wrap=True, highlight=False)
                        yield RichLog(id="event-ticker", wrap=True, highlight=False, max_lines=5)

            with ScrollableContainer(id="settings-view"):
                cfg = self.engine.config
                with Horizontal(id="settings-cols"):
                    hw_col = Container(classes="settings-col")
                    hw_col.border_title = "⚡ Hardware & Connection"
                    with hw_col:
                        with Horizontal(classes="row-line"):
                            yield Static("Transport Mode", classes="field-label")
                            yield Select(
                                [
                                    ("Wi-Fi OTA (192.168.1.58:8266)", "ota"),
                                    ("USB Serial (COM14)", "usb"),
                                ],
                                value=str(cfg.get("transport_mode", "ota")),
                                id="set-transport",
                            )
                        with Horizontal(classes="row-line"):
                            yield Static("OTA Host / Port", classes="field-label")
                            yield Input(value=str(cfg.get("ota_host", "192.168.1.58")), id="set-ota-host")
                            yield Input(value=str(cfg.get("ota_port", 8266)), id="set-ota-port")
                        with Horizontal(classes="row-line"):
                            yield Static("OTA Token", classes="field-label")
                            yield Input(value=str(cfg.get("ota_token", "jarvis-sentry-ota")), password=True, id="set-ota-token")
                        with Horizontal(classes="row-line"):
                            yield Static("COM Fallback", classes="field-label")
                            yield Select(
                                [(str(cfg["com_port"]), str(cfg["com_port"]))],
                                value=str(cfg["com_port"]),
                                id="set-com-port",
                            )
                        with Horizontal(classes="row-line"):
                            yield Static("Wi-Fi SSID", classes="field-label")
                            yield Input(value=str(cfg["wifi_ssid"]), id="set-ssid")
                        with Horizontal(classes="row-line"):
                            yield Static("Wi-Fi Password", classes="field-label")
                            yield Input(value=str(cfg["wifi_pass"]), password=True, id="set-pass")
                            yield Button("Eye", id="btn-toggle-pass", classes="pill-btn")
                        with Horizontal(classes="row-line"):
                            yield Static("PC Unicast IP", classes="field-label")
                            yield Input(value=str(cfg["pc_ip"]), id="set-pc-ip")
                        with Horizontal(classes="row-line"):
                            yield Static("UDP Ports", classes="field-label")
                            yield Input(value=str(cfg["telemetry_port"]), id="set-tel-port")
                            yield Input(value=str(cfg["audio_port"]), id="set-aud-port")

                    ai_col = Container(classes="settings-col")
                    ai_col.border_title = "◉ Radar & AI Engine"
                    with ai_col:
                        with Horizontal(classes="row-line"):
                            yield Static("Alert Radius (m)", classes="field-label")
                            yield Input(value=str(cfg["alert_distance_m"]), id="set-alert-dist")
                        with Horizontal(classes="row-line"):
                            yield Static("Noise Floor (dBm)", classes="field-label")
                            yield Input(value=str(cfg["noise_floor_dbm"]), id="set-noise-floor")
                        with Horizontal(classes="row-line"):
                            yield Static("Proximity Ping", classes="field-label")
                            yield Select(
                                [("On", "on"), ("Off", "off")],
                                value="on" if cfg.get("ping_sound", True) else "off",
                                id="set-ping-sound",
                            )
                        with Horizontal(classes="row-line"):
                            yield Static("Whisper Compute", classes="field-label")
                            yield Select(
                                [("CUDA (FP16)", "cuda"), ("CPU (INT8)", "cpu")],
                                value=str(cfg["whisper_device"]),
                                id="set-whisper-dev",
                            )

                with Horizontal(id="settings-actions"):
                    yield Button("[Scan Ports]", id="btn-scan-ports", classes="pill-btn")
                    yield Button("[Test Connection]", id="btn-test-com", classes="pill-btn")
                    yield Button("[Auto-IP]", id="btn-detect-ip", classes="pill-btn")
                    yield Button("[Save Config]", id="btn-save-cfg", classes="pill-btn")
                    yield Button("[Save & Flash ESP32]", id="btn-flash-esp32", classes="pill-btn")
                    yield Button("[Remote Mute]", id="btn-remote-mute", classes="pill-btn")
                    yield Button("[Remote Reboot]", id="btn-remote-reboot", classes="pill-btn")

                yield Static("Ready. Press [1] for HUD or edit configuration above.", id="settings-status")

        yield Footer()

    def _render_ascii_logo(self) -> Text:
        out = Text()
        for idx, line in enumerate(SENTRY_GRAFFITI):
            out.append_text(_gradient_text(line, _C_LAVENDER, _C_SKY_CAT, _C_TEAL_CAT, bold=True))
            if idx < len(SENTRY_GRAFFITI) - 1:
                out.append("\n")
        return out

    def _render_yasb_minibar(self, rms: int, muted: bool) -> Text:
        if muted:
            return Text("· · · · · · ·", style="#F38BA8")
        glyphs = "·╻│┃"
        target = min(1.0, max(0.0, (rms - 10) / 140.0))
        self._yasb_env = (
            0.65 * target + 0.35 * self._yasb_env
            if target > self._yasb_env
            else 0.15 * target + 0.85 * self._yasb_env
        )
        weights = [0.35, 0.6, 0.88, 1.0, 0.88, 0.6, 0.35]
        out = Text()
        for i, w in enumerate(weights):
            v = min(1.0, self._yasb_env * w * 1.3)
            idx = min(3, int(v * 3.99))
            col = _lerp_rgb(_C_DEEP, _C_ICE, v)
            out.append(glyphs[idx], style=f"bold {col}")
            if i < len(weights) - 1:
                out.append(" ")
        return out

    def _render_status_strip(self, health: Any, whisper_dev: str, ping_on: bool) -> Text:
        active = self.query_one("#view-switcher", ContentSwitcher).current
        tab1 = "[bold #CDD6F4][1] HUD[/]" if active == "hud-view" else "[#6C7086][1] HUD[/]"
        tab2 = "[bold #CDD6F4][2] Settings[/]" if active == "settings-view" else "[#6C7086][2] Settings[/]"
        link = "[#A6E3A1]● ONLINE[/]" if health.connected else "[#F38BA8]○ OFFLINE[/]"
        mic = "[#F38BA8] MUTED[/]" if health.muted else "[#89DCEB] LIVE[/]"
        ping_badge = "[#A6E3A1] ON[/]" if ping_on else "[#6C7086] OFF[/]"
        clock = datetime.now().strftime("%H:%M:%S")

        line1 = Text.from_markup(
            f"{tab1}  [#45475A]│[/]  {tab2}  [#45475A]│[/]  {link}  [#FAB387]󰖩 {health.ip} ({health.wifi_rssi}dBm)[/]"
        )
        line2 = Text.from_markup(
            f"[#FAB387] {health.free_ram_kb}KB[/]  [#45475A]│[/]  [#A6E3A1] {whisper_dev}[/]  "
            f"[#45475A]│[/]  {mic}  [#45475A]│[/]  {ping_badge}  [#45475A]│[/]  "
        )
        line2.append_text(self._render_yasb_minibar(health.mic_rms, health.muted))
        line2.append(f"  {clock}", style="bold #CDD6F4")

        combined = Text()
        combined.append_text(line1)
        combined.append("\n")
        combined.append_text(line2)
        return combined

    def on_mount(self) -> None:
        table = self.query_one("#radar-table", DataTable)
        table.add_columns("ALIAS / VENDOR", "SRC", "MAC / IP", "PING", "RSSI", "DIST", "TREND", "AGE")
        self.engine.start()
        self._refresh_com_ports()
        self.set_interval(0.04, self._refresh_ui)
        if self._open_orb:
            self.action_launch_orb()

    def on_unmount(self) -> None:
        self.engine.stop()

    def action_show_hud(self) -> None:
        self.query_one("#view-switcher", ContentSwitcher).current = "hud-view"

    def action_show_settings(self) -> None:
        self.query_one("#view-switcher", ContentSwitcher).current = "settings-view"

    def action_toggle_ping(self) -> None:
        self.engine.toggle_ping_sound()

    def action_launch_orb(self) -> None:
        ok, msg = launch_orb_window()
        self.engine.log_event(f"WebGL Orb: {msg}" if ok else f"WebGL Orb error: {msg}")

    def _refresh_com_ports(self) -> None:
        ports = scan_com_ports()
        select = self.query_one("#set-com-port", Select)
        current = str(self.engine.config.get("com_port", "COM14"))
        if ports:
            opts = [(desc, dev) for dev, desc in ports]
            values = [dev for dev, _ in ports]
            if current not in values:
                opts.insert(0, (f"{current} (saved)", current))
            select.set_options(opts)
            select.value = current
        else:
            select.set_options([(f"{current} (none)", current)])
            select.value = current

    def _collect_settings_form(self) -> dict[str, Any]:
        return {
            "transport_mode": str(self.query_one("#set-transport", Select).value),
            "ota_host": self.query_one("#set-ota-host", Input).value.strip() or "192.168.1.58",
            "ota_port": int(self.query_one("#set-ota-port", Input).value.strip() or 8266),
            "ota_token": self.query_one("#set-ota-token", Input).value.strip() or "jarvis-sentry-ota",
            "com_port": str(self.query_one("#set-com-port", Select).value),
            "wifi_ssid": self.query_one("#set-ssid", Input).value.strip(),
            "wifi_pass": self.query_one("#set-pass", Input).value,
            "pc_ip": self.query_one("#set-pc-ip", Input).value.strip(),
            "telemetry_port": int(self.query_one("#set-tel-port", Input).value.strip() or 5005),
            "audio_port": int(self.query_one("#set-aud-port", Input).value.strip() or 5006),
            "alert_distance_m": float(self.query_one("#set-alert-dist", Input).value.strip() or 2.5),
            "noise_floor_dbm": int(self.query_one("#set-noise-floor", Input).value.strip() or -82),
            "ping_sound": str(self.query_one("#set-ping-sound", Select).value) == "on",
            "whisper_device": str(self.query_one("#set-whisper-dev", Select).value),
        }

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        status = self.query_one("#settings-status", Static)
        if bid == "btn-scan-ports":
            self._refresh_com_ports()
            ports = scan_com_ports()
            status.update(f"Detected {len(ports)} port(s): {[p[0] for p in ports]}")
        elif bid == "btn-toggle-pass":
            self._pass_masked = not self._pass_masked
            self.query_one("#set-pass", Input).password = self._pass_masked
        elif bid == "btn-detect-ip":
            ip = detect_local_ip()
            self.query_one("#set-pc-ip", Input).value = ip
            status.update(f"Auto-detected local Wi-Fi IPv4: {ip}")
        elif bid == "btn-remote-mute":
            ok = self.engine.send_udp_control("TOGGLE_MUTE")
            status.update("Sent wireless TOGGLE_MUTE over UDP :5007" if ok else "Failed to send UDP control")
        elif bid == "btn-remote-reboot":
            ok = self.engine.send_udp_control("REBOOT")
            status.update("Sent wireless REBOOT over UDP :5007" if ok else "Failed to send UDP control")
        elif bid == "btn-test-com":
            mode = str(self.query_one("#set-transport", Select).value)
            if mode == "ota":
                host = self.query_one("#set-ota-host", Input).value.strip()
                port = int(self.query_one("#set-ota-port", Input).value.strip() or 8266)
                token = self.query_one("#set-ota-token", Input).value.strip()
                status.update(f"Pinging Wi-Fi OTA {host}:{port}...")

                def _run_ota_ping() -> None:
                    ok, msg = self.engine.ping_ota(host, port, token)
                    prefix = "OTA OK" if ok else "OTA ERR"
                    self.call_from_thread(status.update, f"[{prefix}] {host}:{port} -> {msg}")

                threading.Thread(target=_run_ota_ping, daemon=True).start()
            else:
                port = str(self.query_one("#set-com-port", Select).value)
                status.update(f"Releasing stale locks & probing {port}...")

                def _run_test() -> None:
                    ok, msg = self.engine.test_esp32_port(port)
                    prefix = "OK" if ok else "ERR"
                    self.call_from_thread(status.update, f"[{prefix}] {port}: {msg}")

                threading.Thread(target=_run_test, daemon=True).start()
        elif bid == "btn-save-cfg":
            try:
                cfg = self._collect_settings_form()
                self.engine.reload_config(cfg)
                status.update("Saved pc/config.json and updated engine tuning.")
            except Exception as exc:
                status.update(f"Invalid setting: {exc}")
        elif bid == "btn-flash-esp32":
            try:
                cfg = self._collect_settings_form()
            except Exception as exc:
                status.update(f"Invalid setting: {exc}")
                return
            target = (
                f"Wi-Fi OTA ({cfg['ota_host']}:{cfg['ota_port']})"
                if cfg["transport_mode"] == "ota"
                else cfg["com_port"]
            )
            status.update(f"Flashing secrets.py & main.py via {target}...")

            def _run_flash() -> None:
                ok, msg = self.engine.flash_esp32_secrets(cfg)
                prefix = "FLASHED OK" if ok else "FLASH ERR"
                self.call_from_thread(status.update, f"[{prefix}] {msg}")

            threading.Thread(target=_run_flash, daemon=True).start()

    def _refresh_ui(self) -> None:
        if not self.is_mounted:
            return
        try:
            strip = self.query_one("#status-strip", Static)
        except Exception:
            return

        snap = self.engine.get_snapshot()
        health = snap["health"]
        strip.update(
            self._render_status_strip(health, snap["whisper_device"], snap["ping_sound"])
        )

        self._update_radar_table(snap["devices"])

        orb_panel = self.query_one("#orb-panel", Container)
        orb_panel.border_subtitle = (
            "MUTED" if health.muted else f"{health.mic_db:5.1f} dB · RMS {health.mic_rms}"
        )
        self.query_one("#particle-orb", ParticleOrbWidget).update_audio(
            snap.get("spectrum", []), health.mic_rms, health.muted
        )

        comms_panel = self.query_one("#comms-panel", Container)
        comms_panel.border_subtitle = snap["whisper_device"]

        tlog = self.query_one("#transcript-log", RichLog)
        transcripts: list[str] = snap["transcripts"]
        if len(transcripts) < self._last_transcript_count:
            tlog.clear()
            self._last_transcript_count = 0
        for line in transcripts[self._last_transcript_count :]:
            tlog.write(Text(line, style="#CDD6F4"))
        self._last_transcript_count = len(transcripts)

        elog = self.query_one("#event-ticker", RichLog)
        events: list[str] = snap["events"]
        if len(events) < self._last_event_count:
            elog.clear()
            self._last_event_count = 0
        for line in events[self._last_event_count :]:
            style = "#F38BA8" if "ALERT" in line else "#A6ADC8"
            elog.write(Text(line, style=style))
        self._last_event_count = len(events)

    def _update_radar_table(self, devices: list[dict[str, Any]]) -> None:
        table = self.query_one("#radar-table", DataTable)
        table.clear()
        for dev in devices:
            dist = dev["distance_m"]
            dist_str = f"{dist:.2f}m" if dist is not None else "-"
            rssi_str = f"{dev['rssi']}" if dev["rssi"] is not None else "-"
            is_close = dev["close"]
            row_style = "bold #F38BA8" if is_close else "#CDD6F4"

            trend = dev["trend"]
            if trend == "▲ CLOSING":
                trend_text = Text(trend, style="#A6E3A1")
            elif trend == "▼ LEAVING":
                trend_text = Text(trend, style="#FAB387")
            elif trend == "AMBIENT / FAR":
                trend_text = Text(trend, style="#585B70")
            else:
                trend_text = Text(trend, style="#A6ADC8")

            mac_or_ip = dev["ip"] if dev["ip"] != "-" else dev["mac"]
            table.add_row(
                Text(dev["name"], style=row_style),
                Text(dev["source"], style="#89B4FA"),
                Text(mac_or_ip, style=row_style),
                Text(dev["ping_ms"], style="#A6ADC8"),
                Text(rssi_str, style=row_style),
                Text(dist_str, style="bold #F38BA8" if is_close else "#CDD6F4"),
                trend_text,
                Text(f"{dev['age_s']}s", style="#6C7086"),
                key=dev["cluster_id"],
            )
        panel = self.query_one("#radar-panel", Container)
        panel.border_subtitle = f"{len(devices)} active"

    def action_label_device(self) -> None:
        table = self.query_one("#radar-table", DataTable)
        prefill = ""
        if table.row_count > 0 and table.cursor_row is not None:
            try:
                row = table.get_row_at(table.cursor_row)
                prefill = str(row[2])
            except Exception:
                prefill = ""

        def _on_dismiss(result: tuple[str, str] | None) -> None:
            if result is not None:
                ident, label = result
                if not self.engine.label_device(ident, label):
                    self.engine.log_event(f"Device not found for alias: {ident}")

        self.push_screen(LabelDeviceModal(prefill_ident=prefill), _on_dismiss)

    def action_scan_lan(self) -> None:
        self.engine.log_event("Starting LAN ARP/ping sweep...")
        threading.Thread(target=self.engine.scan_lan, daemon=True).start()

    def action_clear_logs(self) -> None:
        self.engine.clear_logs()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sentry-tui",
        description="JARVIS Room Sentry - Transparent Catppuccin Developer HUD",
    )
    parser.add_argument("--telemetry-port", type=int, default=None, help="UDP telemetry port")
    parser.add_argument("--audio-port", type=int, default=None, help="UDP PCM audio port")
    parser.add_argument("--model", default="base.en", help="Faster-Whisper model size")
    parser.add_argument(
        "--no-whisper",
        action="store_true",
        help="Disable loading Faster-Whisper model on startup",
    )
    parser.add_argument(
        "--orb",
        action="store_true",
        help="Open the 320x320 chromeless WebGL 3D audio orb window on startup",
    )
    parser.add_argument(
        "--base-dir",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Base directory for pc/config.json, pc/devices.json, and logs/",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    engine = SentryEngine(
        base_dir=args.base_dir,
        telemetry_port=args.telemetry_port,
        audio_port=args.audio_port,
        whisper_model_size=args.model,
        load_whisper=not args.no_whisper,
    )
    app = JarvisSentryApp(engine, open_orb=args.orb)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
