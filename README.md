# SENTRY-TUI (JARVIS Room Sentry)

Transparent terminal HUD (`Textual`) + ESP32 MicroPython acoustic/BLE node with CUDA `faster-whisper` transcription, WebGL 3D audio orb, Wi-Fi OTA deployment, and standalone Away Mode `ntfy.sh` push alerts.

## Structure

- `esp32/main.py` — ESP32 MicroPython firmware (I2S 16 kHz audio streaming, BLE `gap_scan`, phone presence check, Away Mode `ntfy.sh` alerts, TCP Wi-Fi OTA `:8266`, UDP control `:5007`)
- `esp32/secrets.example.py` — Template for `esp32/secrets.py`
- `pc/engine.py` — Telemetry/audio engine, RSSI EMA+median smoothing, BLE MAC clustering, CUDA `faster-whisper`, WebSocket/HTTP orb server, Wi-Fi OTA & serial flasher
- `pc/tui.py` — Transparent Textual TUI (`[1] HUD` & `[2] Settings`) with 3D Braille orb & YASB-style header visualizer
- `pc/orb_window.py` & `web/orb.html` — Chromeless `320x320` WebGL 3D particle orb companion window (`[V]`)

## Setup

1. Copy `esp32/secrets.example.py` to `esp32/secrets.py` and `pc/config.example.json` to `pc/config.json`, then fill in your Wi-Fi credentials, LAN IPs, and `NTFY_TOPIC`.
2. Install the PC package:
   ```bash
   pip install -e .
   ```
3. Flash `esp32/secrets.py` and `esp32/main.py` to the ESP32 via `mpremote` (subsequent updates can be pushed over Wi-Fi OTA from `[2] Settings`).
4. Launch the HUD:
   ```bash
   sentry-tui
   ```
