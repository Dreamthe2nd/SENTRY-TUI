"""JARVIS Room Sentry v3 - Stabilized BLE Clustering, Sonar Ping, 16-Band AGC FFT & CUDA Whisper."""

from __future__ import annotations

import asyncio
import concurrent.futures
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import socket
import statistics
import struct
import subprocess
import sys
import threading
import time
from typing import Any
import wave

import numpy as np

DEFAULT_TELEMETRY_PORT = 5005
DEFAULT_AUDIO_PORT = 5006
SAMPLE_RATE = 16000
BURST_SILENCE_S = 0.85
BURST_MAX_S = 10.0
MIN_BURST_SAMPLES = int(SAMPLE_RATE * 0.25)
SPECTRUM_BANDS = 32
ORB_HTTP_PORT = 8765
ORB_WS_PORT = 8766

TX_POWER_DBM = -59.0
PATH_LOSS_DIVISOR = 25.0
EMA_ALPHA = 0.12
TREND_HYSTERESIS_M = 1.2
TREND_WINDOW_S = 5.0
BLE_TTL_S = 35.0
PING_COOLDOWN_S = 10.0
CLOSE_STREAK_REQUIRED = 3

# Bluetooth SIG 16-bit Company Identifiers (little-endian 4-hex prefix in AD 0xFF)
BLE_COMPANY_IDS: dict[str, str] = {
    "0600": "Microsoft",
    "4C00": "Apple",
    "7500": "Samsung",
    "E000": "Google",
    "5900": "Nordic",
    "0F00": "Broadcom",
    "0A00": "Qualcomm",
    "8700": "Garmin",
    "D200": "Dialog",
    "5701": "Xiaomi",
    "0001": "Nokia",
    "2D01": "Sony",
    "FE00": "Bose",
    "3101": "Espressif",
}


def decode_ble_company(mfg_hex: str) -> str:
    """Decode Bluetooth SIG 16-bit Company ID from little-endian manufacturer hex."""
    prefix = mfg_hex.strip().upper()[:4]
    return BLE_COMPANY_IDS.get(prefix, "")

# Compact OUI vendor prefix table for clean device naming
OUI_VENDORS: dict[str, str] = {
    "24:0A:C4": "Espressif",
    "30:AE:A4": "Espressif",
    "7C:9E:BD": "Espressif",
    "A4:CF:12": "Espressif",
    "CC:50:E3": "Espressif",
    "EC:62:60": "Espressif",
    "04:D9:F5": "ASUS",
    "10:7B:44": "ASUS",
    "2C:FD:A1": "ASUS",
    "50:46:5D": "ASUS",
    "AC:9E:17": "ASUS",
    "00:1A:2B": "Apple",
    "28:CF:E9": "Apple",
    "3C:22:FB": "Apple",
    "AC:BC:32": "Apple",
    "F0:18:98": "Apple",
    "00:1E:C2": "Apple",
    "00:17:F2": "Apple",
    "D8:3A:DD": "RaspberryPi",
    "B8:27:EB": "RaspberryPi",
    "DC:A6:32": "RaspberryPi",
    "E4:5F:01": "RaspberryPi",
    "00:15:5D": "Microsoft",
    "3C:A9:F4": "Intel",
    "48:51:B7": "Intel",
    "80:86:F2": "Intel",
    "A4:4C:C8": "Dell",
    "50:EB:F6": "ASUSTek",
    "54:04:A6": "ASUSTek",
    "18:D6:C7": "TP-Link",
    "50:C7:BF": "TP-Link",
    "B0:BE:76": "TP-Link",
    "C0:06:C3": "TP-Link",
    "00:1B:63": "Apple",
    "94:E9:79": "Liteon",
    "00:E0:4C": "Realtek",
}


def lookup_oui_vendor(mac: str) -> str:
    prefix = normalize_mac(mac)[:8]
    return OUI_VENDORS.get(prefix, "")


def _build_sonar_wav() -> bytes:
    """Synthesize a soft, pleasant JARVIS dual-tone sonar chime in memory."""
    sr = 22050
    dur_s = 0.48
    n_samples = int(sr * dur_s)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(n_samples):
            t = i / sr
            env = min(1.0, t / 0.015) * math.exp(-t * 7.0)
            sig = 0.65 * math.sin(2.0 * math.pi * 880.0 * t) + 0.35 * math.sin(
                2.0 * math.pi * 1318.5 * t
            )
            sample = int(max(-32767, min(32767, sig * env * 4200)))
            frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


_SONAR_WAV_BYTES = _build_sonar_wav()


def play_sonar_ping() -> None:
    """Play the synthesized JARVIS sonar chime asynchronously on Windows."""
    if sys.platform != "win32":
        return
    try:
        import winsound

        winsound.PlaySound(
            _SONAR_WAV_BYTES, winsound.SND_MEMORY | winsound.SND_ASYNC | winsound.SND_NODEFAULT
        )
    except Exception:
        pass


def register_cuda_dlls() -> list[str]:
    """Register nvidia-cublas-cu12 and nvidia-cudnn-cu12 DLL directories on Windows."""
    added: list[str] = []
    if sys.platform != "win32":
        return added
    for pkg in ("nvidia.cublas", "nvidia.cudnn"):
        spec = importlib.util.find_spec(pkg)
        if spec and spec.submodule_search_locations:
            for loc in spec.submodule_search_locations:
                bin_dir = Path(loc) / "bin"
                if bin_dir.is_dir():
                    try:
                        os.add_dll_directory(str(bin_dir))
                        added.append(str(bin_dir))
                    except OSError:
                        pass
                    if str(bin_dir) not in os.environ.get("PATH", ""):
                        os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    return added


def detect_local_ip() -> str:
    """Auto-detect the active local Wi-Fi/LAN IPv4 address."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return "127.0.0.1"


def rssi_to_distance_m(rssi: float) -> float:
    """Convert smoothed BLE RSSI (dBm) to distance using d = 10 ** ((-59 - rssi) / 25)."""
    if rssi >= 0:
        return 0.1
    dist = 10.0 ** ((TX_POWER_DBM - rssi) / PATH_LOSS_DIVISOR)
    return round(max(0.1, min(50.0, dist)), 2)


def normalize_mac(mac: str) -> str:
    """Normalize MAC address to uppercase colon-separated format."""
    cleaned = re.sub(r"[^0-9A-Fa-f]", "", mac).upper()
    if len(cleaned) == 12:
        return ":".join(cleaned[i : i + 2] for i in range(0, 12, 2))
    return mac.strip().upper()


def resolve_rpa(mac: str, irk_hex: str) -> bool:
    """Check if a BLE Resolvable Private Address (RPA) matches a 128-bit IRK (hex)."""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        mac_bytes = bytes.fromhex(re.sub(r"[^0-9A-Fa-f]", "", mac))
        irk_bytes = bytes.fromhex(re.sub(r"[^0-9A-Fa-f]", "", irk_hex))
        if len(mac_bytes) != 6 or len(irk_bytes) != 16:
            return False
        if (mac_bytes[0] & 0xC0) != 0x40:
            return False
        prand = mac_bytes[:3]
        expected_hash = mac_bytes[3:]
        plaintext = b"\x00" * 13 + prand
        cipher = Cipher(algorithms.AES(irk_bytes), modes.ECB())
        enc = cipher.encryptor()
        ah = enc.update(plaintext) + enc.finalize()
        return ah[13:] == expected_hash
    except Exception:
        return False


def scan_com_ports() -> list[tuple[str, str]]:
    """Return list of (port_device, description) for active serial ports."""
    try:
        import serial.tools.list_ports as lp

        ports = []
        for p in sorted(lp.comports(), key=lambda x: x.device):
            desc = p.description or p.device
            ports.append((p.device, f"{p.device} — {desc}"))
        return ports
    except Exception:
        return []


def _release_stale_mpremote() -> None:
    """Terminate any lingering mpremote processes holding COM ports."""
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/IM", "mpremote.exe"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def default_config() -> dict[str, Any]:
    return {
        "transport_mode": "ota",
        "com_port": "COM14",
        "ota_host": "192.168.1.58",
        "ota_port": 8266,
        "ctrl_port": 5007,
        "ota_token": "jarvis-sentry-ota",
        "wifi_ssid": "YOUR_WIFI_SSID",
        "wifi_pass": "CHANGE_ME",
        "pc_ip": detect_local_ip(),
        "telemetry_port": DEFAULT_TELEMETRY_PORT,
        "audio_port": DEFAULT_AUDIO_PORT,
        "alert_distance_m": 2.5,
        "noise_floor_dbm": -82,
        "ping_sound": True,
        "whisper_device": "cuda",
    }


def load_config(path: Path) -> dict[str, Any]:
    cfg = default_config()
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception:
            pass
    return cfg


def save_config(path: Path, cfg: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


@dataclass
class DeviceRecord:
    cluster_id: str
    mac: str
    label: str = ""
    ble_name: str = ""
    hostname: str = ""
    vendor: str = ""
    svc: str = ""
    mfg: str = ""
    irk: str = ""
    ip: str = ""
    ping_ms: int | None = None
    raw_rssi: int | None = None
    smoothed_rssi: float | None = None
    distance_m: float | None = None
    trend: str = "● STATIC"
    ambient_far: bool = False
    source: str = "BLE"
    last_seen: float = field(default_factory=time.time)
    rssi_window: deque[int] = field(default_factory=lambda: deque(maxlen=7))
    dist_timeline: deque[tuple[float, float]] = field(default_factory=lambda: deque(maxlen=40))
    close_streak: int = 0

    def display_name(self) -> str:
        mfg_vendor = decode_ble_company(self.mfg) if self.mfg else ""
        return (
            self.label
            or self.ble_name
            or self.hostname
            or self.vendor
            or mfg_vendor
            or (f"BLE:{self.svc}" if self.svc else "")
            or self.mac
        )

    def update_rssi(self, rssi: int, now: float, noise_floor_dbm: int) -> float:
        """Update stabilized RSSI and return distance delta over the 5s window."""
        self.raw_rssi = rssi
        self.rssi_window.append(rssi)
        med = float(statistics.median(self.rssi_window))
        if self.smoothed_rssi is None:
            self.smoothed_rssi = med
        else:
            self.smoothed_rssi = EMA_ALPHA * med + (1.0 - EMA_ALPHA) * self.smoothed_rssi

        self.ambient_far = self.smoothed_rssi < float(noise_floor_dbm)
        dist = rssi_to_distance_m(self.smoothed_rssi)
        self.distance_m = dist
        self.dist_timeline.append((now, dist))
        self.last_seen = now

        if self.ambient_far:
            self.trend = "AMBIENT / FAR"
            return 0.0

        anchor: float | None = None
        for ts, d in self.dist_timeline:
            if now - ts >= TREND_WINDOW_S:
                anchor = d
        if anchor is None:
            self.trend = "● STATIC"
            return 0.0

        delta = dist - anchor
        if delta <= -TREND_HYSTERESIS_M:
            self.trend = "▲ CLOSING"
        elif delta >= TREND_HYSTERESIS_M:
            self.trend = "▼ LEAVING"
        else:
            self.trend = "● STATIC"
        return delta

    def to_persisted(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "mac": self.mac,
            "label": self.label,
            "ble_name": self.ble_name,
            "hostname": self.hostname,
            "vendor": self.vendor,
            "svc": self.svc,
            "mfg": self.mfg,
            "ip": self.ip,
            "source": self.source,
            "last_seen": datetime.fromtimestamp(self.last_seen).isoformat(timespec="seconds"),
        }
        if self.irk:
            data["irk"] = self.irk
        return data


@dataclass
class ESP32Health:
    connected: bool = False
    ip: str = "-"
    uptime_s: int = 0
    free_ram_kb: int = 0
    temp_c: float = 0.0
    wifi_rssi: int = 0
    muted: bool = False
    mic_rms: int = 0
    mic_db: float = -90.0
    last_packet_ts: float = 0.0


class SentryEngine:
    """Background UDP listener, stabilized BLE clustering, sonar ping & CUDA Whisper."""

    def __init__(
        self,
        base_dir: Path | None = None,
        telemetry_port: int | None = None,
        audio_port: int | None = None,
        whisper_model_size: str = "base.en",
        load_whisper: bool = True,
    ) -> None:
        self.base_dir = Path(base_dir) if base_dir else Path(__file__).resolve().parent.parent
        self.config_path = self.base_dir / "pc" / "config.json"
        self.devices_path = self.base_dir / "pc" / "devices.json"
        self.logs_dir = self.base_dir / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        self.config = load_config(self.config_path)
        if not self.config_path.exists():
            save_config(self.config_path, self.config)

        self.telemetry_port = (
            telemetry_port if telemetry_port is not None else int(self.config["telemetry_port"])
        )
        self.audio_port = (
            audio_port if audio_port is not None else int(self.config["audio_port"])
        )
        self.whisper_model_size = whisper_model_size
        self.load_whisper = load_whisper

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []

        self._telemetry_sock: socket.socket | None = None
        self._audio_sock: socket.socket | None = None
        self._http_server: ThreadingHTTPServer | None = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None

        self.devices: dict[str, DeviceRecord] = {}
        self.health = ESP32Health()
        self.events: deque[str] = deque(maxlen=150)
        self.transcripts: deque[str] = deque(maxlen=100)

        self._audio_chunks: list[bytes] = []
        self._audio_last_rx: float = 0.0
        self._audio_start_rx: float = 0.0
        self._spectrum: list[float] = [0.0] * SPECTRUM_BANDS
        self._agc_peak: float = 0.015
        self._last_spectrum_ts: float = 0.0
        self._last_ping_ts: float = 0.0

        self._whisper_model: Any = None
        self._whisper_device: str = "pending"
        self._whisper_lock = threading.Lock()

        self._load_devices()

    def log_event(self, message: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self.events.append(f"[{ts}] {message}")

    def _load_devices(self) -> None:
        if not self.devices_path.exists():
            return
        try:
            raw = json.loads(self.devices_path.read_text(encoding="utf-8"))
            for key, info in raw.get("devices", {}).items():
                mac = normalize_mac(info.get("mac", key))
                cid = self._compute_cluster_id(
                    mac=mac,
                    ble_name=info.get("ble_name", ""),
                    svc=info.get("svc", ""),
                    mfg=info.get("mfg", ""),
                    saved_cid=key if ":" in key and key.count(":") != 5 else "",
                )
                self.devices[cid] = DeviceRecord(
                    cluster_id=cid,
                    mac=mac,
                    label=info.get("label", ""),
                    ble_name=info.get("ble_name", ""),
                    hostname=info.get("hostname", ""),
                    vendor=info.get("vendor", "") or lookup_oui_vendor(mac),
                    svc=info.get("svc", ""),
                    mfg=info.get("mfg", ""),
                    irk=info.get("irk", ""),
                    ip=info.get("ip", ""),
                    source=info.get("source", "SAVED"),
                )
        except Exception as exc:
            self.log_event(f"Failed to load devices.json: {exc}")

    def _save_devices(self) -> None:
        self.devices_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            payload = {
                "devices": {
                    rec.mac: rec.to_persisted()
                    for rec in sorted(self.devices.values(), key=lambda r: r.mac)
                    if rec.label or rec.ip or rec.irk
                }
            }
        self.devices_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def reload_config(self, new_cfg: dict[str, Any]) -> None:
        with self._lock:
            self.config.update(new_cfg)
        save_config(self.config_path, self.config)
        self.log_event("Saved pc/config.json & updated engine tuning")

    def toggle_ping_sound(self) -> bool:
        with self._lock:
            enabled = not bool(self.config.get("ping_sound", True))
            self.config["ping_sound"] = enabled
        save_config(self.config_path, self.config)
        self.log_event(f"Proximity sonar ping {'ENABLED' if enabled else 'MUTED'}")
        return enabled

    def start(self) -> None:
        """Bind UDP sockets and start background worker threads."""
        if self._threads:
            return
        self._stop_event.clear()

        self._telemetry_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._telemetry_sock.bind(("0.0.0.0", self.telemetry_port))
        self._telemetry_sock.settimeout(0.5)

        self._audio_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._audio_sock.bind(("0.0.0.0", self.audio_port))
        self._audio_sock.settimeout(0.25)

        self.log_event(
            f"UDP listeners bound on :{self.telemetry_port} (telemetry) and :{self.audio_port} (audio)"
        )

        workers = [
            threading.Thread(target=self._telemetry_loop, name="sentry-telemetry", daemon=True),
            threading.Thread(target=self._audio_loop, name="sentry-audio", daemon=True),
            threading.Thread(target=self._http_loop, name="sentry-orb-http", daemon=True),
            threading.Thread(target=self._ws_thread, name="sentry-orb-ws", daemon=True),
        ]
        if self.load_whisper:
            workers.append(
                threading.Thread(target=self._init_whisper, name="sentry-whisper-init", daemon=True)
            )
        for t in workers:
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        """Stop background threads and close UDP sockets."""
        self._stop_event.set()
        for sock in (self._telemetry_sock, self._audio_sock):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self._telemetry_sock = None
        self._audio_sock = None
        if self._http_server is not None:
            try:
                self._http_server.shutdown()
                self._http_server.server_close()
            except Exception:
                pass
            self._http_server = None
        if self._ws_loop is not None and self._ws_loop.is_running():
            self._ws_loop.call_soon_threadsafe(self._ws_loop.stop)
        for t in self._threads:
            t.join(timeout=1.5)
        self._threads.clear()
        self._save_devices()

    def get_orb_payload(self) -> dict[str, Any]:
        """Return compact 60 Hz JSON payload for the WebGL 3D orb."""
        with self._lock:
            now = time.time()
            alert_dist = float(self.config.get("alert_distance_m", 2.5))
            if now - self._last_spectrum_ts > 0.15:
                self._spectrum = [v * 0.84 for v in self._spectrum]
            rms_norm = 0.0 if self.health.muted else min(1.0, max(0.0, (self.health.mic_rms - 10) / 150.0))
            has_alert = any(
                not d.ambient_far and d.distance_m is not None and d.distance_m <= alert_dist
                for d in self.devices.values()
            )
            return {
                "rms": round(rms_norm, 4),
                "bands": [round(float(v), 4) for v in self._spectrum],
                "alert": has_alert,
            }

    def _http_loop(self) -> None:
        orb_path = self.base_dir / "web" / "orb.html"

        class _OrbHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path in ("/", "/orb.html", "/index.html"):
                    if orb_path.is_file():
                        body = orb_path.read_bytes()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                return

        try:
            self._http_server = ThreadingHTTPServer(("127.0.0.1", ORB_HTTP_PORT), _OrbHandler)
            self._http_server.daemon_threads = True
            self._http_server.serve_forever()
        except OSError as exc:
            self.log_event(f"Orb HTTP server skipped ({exc})")

    def _ws_thread(self) -> None:
        async def _serve() -> None:
            import websockets

            clients: set[Any] = set()

            async def _handler(ws: Any) -> None:
                clients.add(ws)
                try:
                    await ws.wait_closed()
                finally:
                    clients.discard(ws)

            async def _broadcaster() -> None:
                while not self._stop_event.is_set():
                    if clients:
                        msg = json.dumps(self.get_orb_payload())
                        dead: list[Any] = []
                        for c in list(clients):
                            try:
                                await c.send(msg)
                            except Exception:
                                dead.append(c)
                        for d in dead:
                            clients.discard(d)
                    await asyncio.sleep(1.0 / 60.0)

            try:
                async with websockets.serve(_handler, "127.0.0.1", ORB_WS_PORT):
                    await _broadcaster()
            except OSError as exc:
                self.log_event(f"Orb WS server skipped ({exc})")

        loop = asyncio.new_event_loop()
        self._ws_loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(_serve())
        except Exception:
            pass
        finally:
            loop.close()
            self._ws_loop = None

    def _init_whisper(self) -> None:
        try:
            register_cuda_dlls()
            import ctranslate2
            from faster_whisper import WhisperModel

            want_cuda = str(self.config.get("whisper_device", "cuda")).lower() == "cuda"
            cuda_count = 0
            if want_cuda:
                try:
                    cuda_count = ctranslate2.get_cuda_device_count()
                except Exception:
                    cuda_count = 0

            if want_cuda and cuda_count > 0:
                try:
                    model = WhisperModel(
                        self.whisper_model_size, device="cuda", compute_type="float16"
                    )
                    segs, _ = model.transcribe(
                        np.zeros(8000, dtype=np.float32), beam_size=1, vad_filter=False
                    )
                    list(segs)
                    with self._whisper_lock:
                        self._whisper_model = model
                        self._whisper_device = "CUDA FP16"
                    self.log_event(
                        f"Whisper '{self.whisper_model_size}' active on CUDA FP16"
                    )
                    return
                except Exception as cuda_exc:
                    self.log_event(f"CUDA Whisper fallback to CPU INT8 ({cuda_exc})")

            model = WhisperModel(
                self.whisper_model_size, device="cpu", compute_type="int8"
            )
            with self._whisper_lock:
                self._whisper_model = model
                self._whisper_device = "CPU INT8"
            self.log_event(f"Whisper '{self.whisper_model_size}' active on CPU INT8")
        except Exception as exc:
            self._whisper_device = "UNAVAILABLE"
            self.log_event(f"Whisper init failed: {exc}")

    def _compute_cluster_id(
        self, mac: str, ble_name: str, svc: str, mfg: str, saved_cid: str = ""
    ) -> str:
        if saved_cid:
            return saved_cid
        for cid, rec in self.devices.items():
            if rec.irk and resolve_rpa(mac, rec.irk):
                return cid
        if ble_name:
            return f"name:{ble_name.lower()}"
        if svc:
            return f"svc:{svc.upper()}"
        if mfg:
            return f"mfg:{mfg.upper()}"
        return f"mac:{mac}"

    def _telemetry_loop(self) -> None:
        while not self._stop_event.is_set() and self._telemetry_sock is not None:
            try:
                data, addr = self._telemetry_sock.recvfrom(8192)
            except socket.timeout:
                with self._lock:
                    if self.health.last_packet_ts and (time.time() - self.health.last_packet_ts > 5.0):
                        self.health.connected = False
                    self._prune_expired_ble(time.time())
                continue
            except OSError:
                break

            try:
                msg = json.loads(data.decode("utf-8", errors="ignore"))
            except json.JSONDecodeError:
                continue

            if msg.get("type") == "telemetry":
                self._ingest_telemetry(msg, addr[0])

    def _prune_expired_ble(self, now: float) -> None:
        expired = [
            cid
            for cid, rec in self.devices.items()
            if (not rec.label and not rec.ip and not rec.irk)
            and (now - rec.last_seen > BLE_TTL_S)
        ]
        for cid in expired:
            del self.devices[cid]

    def _ingest_telemetry(self, msg: dict[str, Any], sender_ip: str) -> None:
        now = time.time()
        alerts: list[str] = []
        should_ping = False
        with self._lock:
            alert_dist = float(self.config.get("alert_distance_m", 2.5))
            noise_floor = int(self.config.get("noise_floor_dbm", -82))
            ping_enabled = bool(self.config.get("ping_sound", True))

            self.health.connected = True
            self.health.ip = sender_ip
            self.health.uptime_s = int(msg.get("uptime_s", 0))
            self.health.free_ram_kb = int(msg.get("free_ram_kb", 0))
            self.health.temp_c = float(msg.get("temp_c", 0.0))
            self.health.wifi_rssi = int(msg.get("wifi_rssi", 0))
            self.health.muted = bool(msg.get("muted", False))
            self.health.mic_rms = int(msg.get("mic_rms", 0))
            self.health.mic_db = float(msg.get("mic_db", -90.0))
            self.health.last_packet_ts = now

            for item in msg.get("ble", []):
                mac = normalize_mac(str(item.get("mac", "")))
                if not mac:
                    continue
                rssi = int(item.get("rssi", -100))
                ble_name = str(item.get("name", "")).strip()
                svc = str(item.get("svc", "")).strip()
                mfg = str(item.get("mfg", "")).strip()

                cid = self._compute_cluster_id(mac, ble_name, svc, mfg)
                rec = self.devices.get(cid)
                if rec is None:
                    rec = DeviceRecord(
                        cluster_id=cid,
                        mac=mac,
                        ble_name=ble_name,
                        vendor=lookup_oui_vendor(mac) or decode_ble_company(mfg),
                        svc=svc,
                        mfg=mfg,
                        source="BLE",
                    )
                    self.devices[cid] = rec
                else:
                    rec.mac = mac
                    if ble_name and not rec.ble_name:
                        rec.ble_name = ble_name
                    if not rec.vendor:
                        rec.vendor = lookup_oui_vendor(mac) or decode_ble_company(mfg)
                    if svc and not rec.svc:
                        rec.svc = svc
                    if mfg and not rec.mfg:
                        rec.mfg = mfg

                rec.update_rssi(rssi, now, noise_floor)
                rec.source = "BLE+LAN" if rec.ip else "BLE"

                if (
                    not rec.ambient_far
                    and rec.distance_m is not None
                    and rec.distance_m <= alert_dist
                ):
                    rec.close_streak += 1
                else:
                    rec.close_streak = 0

                if rec.close_streak == CLOSE_STREAK_REQUIRED:
                    alerts.append(
                        f"PROXIMITY ALERT: {rec.display_name()} at {rec.distance_m:.2f}m ({rec.trend})"
                    )
                    if ping_enabled and (now - self._last_ping_ts >= PING_COOLDOWN_S):
                        self._last_ping_ts = now
                        should_ping = True

            self._prune_expired_ble(now)

        if should_ping:
            play_sonar_ping()
        for alert in alerts:
            self.log_event(alert)

    def _update_acoustic_viz(self, raw_pcm: bytes) -> None:
        pcm = np.frombuffer(raw_pcm, dtype="<i2")
        if pcm.size < 32:
            return
        sig = pcm.astype(np.float32) / 32768.0
        sig -= float(np.mean(sig))
        windowed = sig * np.hanning(sig.size).astype(np.float32)
        mag = np.abs(np.fft.rfft(windowed))
        bins = np.geomspace(1, max(2, mag.size - 1), SPECTRUM_BANDS + 1, dtype=int)
        raw_bands = [
            float(np.mean(mag[int(bins[i]) : max(int(bins[i]) + 1, int(bins[i + 1]))]))
            for i in range(SPECTRUM_BANDS)
        ]
        peak = max(raw_bands) if raw_bands else 0.0
        with self._lock:
            self._agc_peak = max(0.015, self._agc_peak * 0.990, peak)
            denom = self._agc_peak
            for i in range(SPECTRUM_BANDS):
                norm = min(1.0, max(0.0, raw_bands[i] / denom))
                prev = self._spectrum[i]
                self._spectrum[i] = norm if norm >= prev else prev * 0.68 + norm * 0.32
            self._last_spectrum_ts = time.time()

    def _audio_loop(self) -> None:
        while not self._stop_event.is_set() and self._audio_sock is not None:
            try:
                data, _ = self._audio_sock.recvfrom(4096)
                now = time.time()
                self._update_acoustic_viz(data)
                if not self._audio_chunks:
                    self._audio_start_rx = now
                self._audio_chunks.append(data)
                self._audio_last_rx = now
                if now - self._audio_start_rx >= BURST_MAX_S:
                    self._flush_audio_burst()
            except socket.timeout:
                if self._audio_chunks and (time.time() - self._audio_last_rx >= BURST_SILENCE_S):
                    self._flush_audio_burst()
            except OSError:
                break

    def _flush_audio_burst(self) -> None:
        if not self._audio_chunks:
            return
        raw = b"".join(self._audio_chunks)
        self._audio_chunks.clear()
        pcm = np.frombuffer(raw, dtype="<i2")
        if pcm.size < MIN_BURST_SAMPLES:
            return
        audio_f32 = pcm.astype(np.float32) / 32768.0
        audio_f32 = audio_f32 - float(np.mean(audio_f32))
        peak = float(np.max(np.abs(audio_f32)))
        if peak > 1e-4:
            audio_f32 = audio_f32 * min(14.0, 0.65 / peak)
        dur = pcm.size / float(SAMPLE_RATE)
        self.log_event(f"Audio burst: {dur:.1f}s -> Whisper")
        threading.Thread(
            target=self._transcribe_audio,
            args=(audio_f32,),
            name="sentry-transcribe",
            daemon=True,
        ).start()

    def _transcribe_audio(self, audio_f32: np.ndarray) -> None:
        with self._whisper_lock:
            model = self._whisper_model
        if model is None:
            return
        try:
            segments, _ = model.transcribe(
                audio_f32, beam_size=1, vad_filter=False, no_speech_threshold=0.6
            )
            text = " ".join(
                seg.text.strip()
                for seg in segments
                if getattr(seg, "no_speech_prob", 0.0) < 0.65 and seg.text.strip()
            ).strip()
        except Exception as exc:
            self.log_event(f"Transcription error: {exc}")
            return

        if not text:
            return

        now = datetime.now()
        ts_str = now.strftime("%H:%M:%S")
        line = f"[{ts_str}] {text}"
        with self._lock:
            self.transcripts.append(line)

        md_path = self.logs_dir / f"transcripts_{now.strftime('%Y-%m-%d')}.md"
        if not md_path.exists():
            md_path.write_text(
                f"# JARVIS Room Sentry Transcripts ({now.strftime('%Y-%m-%d')})\n\n",
                encoding="utf-8",
            )
        with md_path.open("a", encoding="utf-8") as fp:
            fp.write(f"- **{ts_str}** — {text}\n")

    def label_device(self, identifier: str, label: str) -> bool:
        """Assign a human-readable label to a device by MAC, cluster ID, or IP."""
        ident = identifier.strip()
        norm_mac = normalize_mac(ident)
        with self._lock:
            target = self.devices.get(ident)
            if target is None:
                for rec in self.devices.values():
                    if rec.mac == norm_mac or rec.ip == ident:
                        target = rec
                        break
            if target is None:
                return False
            target.label = label.strip()
        self._save_devices()
        self.log_event(f"Labeled {target.mac} -> '{target.label}'")
        return True

    def clear_logs(self) -> None:
        with self._lock:
            self.events.clear()
            self.transcripts.clear()
        self.log_event("Logs cleared")

    def _detect_local_subnet(self) -> ipaddress.IPv4Network | None:
        ip = detect_local_ip()
        if ip == "127.0.0.1":
            return None
        return ipaddress.IPv4Network(f"{ip}/24", strict=False)

    def _resolve_hostname(self, ip: str) -> str:
        try:
            host = socket.gethostbyaddr(ip)[0]
            return host.split(".")[0]
        except Exception:
            if ip.endswith(".1"):
                return "Router"
            return ""

    def scan_lan(self) -> int:
        """Sweep local /24 subnet, measure ping ms, resolve hostnames, and merge ARP."""
        net = self._detect_local_subnet()
        ping_times: dict[str, int] = {}
        if net is not None:
            hosts = [str(h) for h in net.hosts()]

            def _ping(ip: str) -> tuple[str, int | None]:
                proc = subprocess.run(
                    ["ping", "-n", "1", "-w", "200", ip],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                m = re.search(r"time[=<](\d+)\s*ms", proc.stdout, re.IGNORECASE)
                return ip, int(m.group(1)) if m else None

            with concurrent.futures.ThreadPoolExecutor(max_workers=48) as pool:
                for ip, ms in pool.map(_ping, hosts):
                    if ms is not None:
                        ping_times[ip] = ms

        arp_out = subprocess.run(
            ["arp", "-a"], capture_output=True, text=True, check=False
        ).stdout

        pattern = re.compile(
            r"(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2}){5})\s+(\w+)"
        )
        merged = 0
        now = time.time()
        candidates: list[tuple[str, str]] = []
        for ip, raw_mac, kind in pattern.findall(arp_out):
            if kind.lower() != "dynamic":
                continue
            mac = normalize_mac(raw_mac)
            if mac.startswith("FF:FF:FF"):
                continue
            candidates.append((ip, mac))

        # Resolve hostnames in parallel for discovered LAN hosts
        hostnames: dict[str, str] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            futs = {pool.submit(self._resolve_hostname, ip): ip for ip, _ in candidates}
            for fut in concurrent.futures.as_completed(futs):
                ip = futs[fut]
                hostnames[ip] = fut.result()

        with self._lock:
            for ip, mac in candidates:
                matched = None
                for rec in self.devices.values():
                    if rec.mac == mac:
                        matched = rec
                        break
                vendor = lookup_oui_vendor(mac)
                hname = hostnames.get(ip, "")
                if matched is None:
                    cid = f"mac:{mac}"
                    matched = DeviceRecord(
                        cluster_id=cid,
                        mac=mac,
                        ip=ip,
                        hostname=hname,
                        vendor=vendor,
                        ping_ms=ping_times.get(ip),
                        source="LAN",
                        last_seen=now,
                    )
                    self.devices[cid] = matched
                else:
                    matched.ip = ip
                    if hname and not matched.hostname:
                        matched.hostname = hname
                    if vendor and not matched.vendor:
                        matched.vendor = vendor
                    if ip in ping_times:
                        matched.ping_ms = ping_times[ip]
                    matched.last_seen = now
                    matched.source = "BLE+LAN" if matched.smoothed_rssi is not None else "LAN"
                merged += 1

        self._save_devices()
        self.log_event(f"LAN ARP/ping sweep merged {merged} hosts")
        return merged

    def test_esp32_port(self, port: str) -> tuple[bool, str]:
        """Release stale mpremote locks and probe MicroPython ESP32 on COM port."""
        _release_stale_mpremote()
        try:
            proc = subprocess.run(
                [
                    "mpremote",
                    "connect",
                    port,
                    "exec",
                    "import os, machine; print(os.uname().machine, os.uname().release, machine.freq()//1000000)",
                ],
                capture_output=True,
                text=True,
                timeout=12,
                check=False,
            )
            out = (proc.stdout or proc.stderr or "").strip()
            return proc.returncode == 0, out or f"Exit {proc.returncode}"
        except Exception as exc:
            return False, str(exc)

    def _write_secrets_file(self, cfg: dict[str, Any]) -> Path:
        secrets_path = self.base_dir / "esp32" / "secrets.py"
        secrets_path.parent.mkdir(parents=True, exist_ok=True)
        content = (
            "# JARVIS Room Sentry - ESP32 Wi-Fi & Network Configuration\n"
            f'WIFI_SSID = {json.dumps(str(cfg["wifi_ssid"]))}\n'
            f'WIFI_PASS = {json.dumps(str(cfg["wifi_pass"]))}\n\n'
            f'PC_IP = {json.dumps(str(cfg["pc_ip"]))}\n'
            f'UDP_TELEMETRY_PORT = {int(cfg["telemetry_port"])}\n'
            f'UDP_AUDIO_PORT = {int(cfg["audio_port"])}\n'
            f'UDP_CTRL_PORT = {int(cfg.get("ctrl_port", 5007))}\n'
            f'OTA_PORT = {int(cfg.get("ota_port", 8266))}\n'
            f'OTA_TOKEN = {json.dumps(str(cfg.get("ota_token", "jarvis-sentry-ota")))}\n\n'
            f'PHONE_IP = {json.dumps(str(cfg.get("phone_ip", "192.168.1.XX")))}\n'
            f'PHONE_BLE_UUID = {json.dumps(str(cfg.get("phone_ble_uuid", "")))}\n'
            f'NTFY_TOPIC = {json.dumps(str(cfg.get("ntfy_topic", "")))}\n'
        )
        secrets_path.write_text(content, encoding="utf-8")
        return secrets_path

    def ping_ota(self, host: str, port: int, token: str) -> tuple[bool, str]:
        """Verify the ESP32 Wi-Fi OTA TCP listener responds with OK."""
        try:
            hdr = json.dumps({"token": token, "cmd": "PING"}).encode("utf-8")
            frame = struct.pack(">I", len(hdr)) + hdr
            with socket.create_connection((host, int(port)), timeout=4.0) as sock:
                sock.sendall(frame)
                resp = sock.recv(256).decode("utf-8", "ignore").strip()
            ok = resp.startswith("OK")
            return ok, resp or "No response"
        except Exception as exc:
            return False, str(exc)

    def send_udp_control(self, cmd: str) -> bool:
        """Send a wireless UDP control command (REBOOT / TOGGLE_MUTE) on port 5007."""
        host = str(self.config.get("ota_host", "192.168.1.58"))
        port = int(self.config.get("ctrl_port", 5007))
        token = str(self.config.get("ota_token", "jarvis-sentry-ota"))
        payload = json.dumps({"token": token, "cmd": cmd}).encode("utf-8")
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.sendto(payload, (host, port))
            self.log_event(f"Sent UDP :{port} control '{cmd}' to {host}")
            return True
        except Exception as exc:
            self.log_event(f"UDP control '{cmd}' failed: {exc}")
            return False

    def flash_esp32_ota(self, cfg: dict[str, Any]) -> tuple[bool, str]:
        """Push secrets.py and main.py over Wi-Fi OTA TCP, verify OK ACK, and confirm reconnect."""
        secrets_path = self._write_secrets_file(cfg)
        main_path = self.base_dir / "esp32" / "main.py"
        secrets_bytes = secrets_path.read_bytes()
        main_bytes = main_path.read_bytes()

        host = str(cfg.get("ota_host", "192.168.1.58"))
        port = int(cfg.get("ota_port", 8266))
        token = str(cfg.get("ota_token", "jarvis-sentry-ota"))

        hdr = json.dumps(
            {
                "token": token,
                "files": [
                    ["secrets.py", len(secrets_bytes)],
                    ["main.py", len(main_bytes)],
                ],
            }
        ).encode("utf-8")
        frame = struct.pack(">I", len(hdr)) + hdr + secrets_bytes + main_bytes

        try:
            with socket.create_connection((host, port), timeout=8.0) as sock:
                sock.settimeout(12.0)
                sock.sendall(frame)
                ack = sock.recv(256).decode("utf-8", "ignore").strip()
            if not ack.startswith("OK"):
                self.log_event(f"Wi-Fi OTA rejected: {ack}")
                return False, ack or "No ACK"
        except Exception as exc:
            self.log_event(f"Wi-Fi OTA failed ({host}:{port}): {exc}")
            return False, str(exc)

        # Wait for ESP32 reboot & Wi-Fi reconnect
        time.sleep(2.5)
        for _ in range(12):
            ok, ping_msg = self.ping_ota(host, port, token)
            if ok:
                self.log_event(f"Wi-Fi OTA flashed & reconnected ({host}:{port})")
                return True, f"OTA OK & reconnected ({host}:{port})"
            time.sleep(1.0)
        self.log_event("Wi-Fi OTA ACK received; ESP32 rebooting")
        return True, "OTA ACK OK (ESP32 rebooting)"

    def flash_esp32_secrets(self, cfg: dict[str, Any]) -> tuple[bool, str]:
        """Flash ESP32 via Wi-Fi OTA (default) or USB Serial mpremote fallback."""
        self.reload_config(cfg)
        if str(cfg.get("transport_mode", "ota")) == "ota":
            return self.flash_esp32_ota(cfg)

        secrets_path = self._write_secrets_file(cfg)
        main_path = self.base_dir / "esp32" / "main.py"
        port = str(cfg["com_port"])
        _release_stale_mpremote()
        try:
            proc = subprocess.run(
                [
                    "mpremote",
                    "connect",
                    port,
                    "fs",
                    "cp",
                    str(secrets_path),
                    ":secrets.py",
                    "+",
                    "fs",
                    "cp",
                    str(main_path),
                    ":main.py",
                    "+",
                    "reset",
                ],
                capture_output=True,
                text=True,
                timeout=25,
                check=False,
            )
            out = (proc.stdout + "\n" + proc.stderr).strip()
            ok = proc.returncode == 0
            self.log_event(
                f"Flashed USB {port} ({'OK' if ok else 'ERR'})"
            )
            return ok, out or ("Flashed & reset OK" if ok else f"Exit {proc.returncode}")
        except Exception as exc:
            self.log_event(f"Flash failed on {port}: {exc}")
            return False, str(exc)

    def get_snapshot(self) -> dict[str, Any]:
        """Return a thread-safe snapshot for the TUI."""
        with self._lock:
            now = time.time()
            alert_dist = float(self.config.get("alert_distance_m", 2.5))
            ping_sound = bool(self.config.get("ping_sound", True))
            if now - self._last_spectrum_ts > 0.15:
                self._spectrum = [v * 0.72 for v in self._spectrum]

            devs = sorted(
                self.devices.values(),
                key=lambda d: (
                    d.distance_m if d.distance_m is not None else 999.0,
                    -d.last_seen,
                ),
            )
            return {
                "devices": [
                    {
                        "cluster_id": d.cluster_id,
                        "mac": d.mac,
                        "name": d.display_name(),
                        "ip": d.ip or "-",
                        "ping_ms": f"{d.ping_ms}ms" if d.ping_ms is not None else "-",
                        "rssi": round(d.smoothed_rssi, 1) if d.smoothed_rssi is not None else None,
                        "distance_m": d.distance_m,
                        "trend": d.trend,
                        "ambient_far": d.ambient_far,
                        "source": d.source,
                        "age_s": int(max(0.0, now - d.last_seen)),
                        "close": (
                            not d.ambient_far
                            and d.distance_m is not None
                            and d.distance_m < alert_dist
                        ),
                    }
                    for d in devs
                ],
                "health": ESP32Health(**self.health.__dict__),
                "whisper_device": self._whisper_device,
                "spectrum": list(self._spectrum),
                "events": list(self.events),
                "transcripts": list(self.transcripts),
                "alert_distance_m": alert_dist,
                "ping_sound": ping_sound,
            }
