"""JARVIS Room Sentry - ESP32 MicroPython Firmware.

Streams:
- UDP 5005: JSON telemetry (BLE gap_scan RSSI list, mic RMS/dB, mute state, ESP32 health)
- UDP 5006: 16-bit 16kHz mono PCM audio bursts when unmuted & above VAD threshold
"""

import gc
import json
import machine
import math
import network
import os
import socket
import struct
import time
import bluetooth
from micropython import const
from machine import I2S, Pin

import secrets

_IRQ_SCAN_RESULT = const(5)
_IRQ_SCAN_DONE = const(6)

I2S_SCK_PIN = 21
I2S_WS_PIN = 5
I2S_SD_PIN = 26
SAMPLE_RATE = 16000
SAMPLE_BITS = 16
CHUNK_BYTES = 1024  # 512 samples = 32 ms at 16 kHz

MUTE_PIN = 0
DEBOUNCE_MS = 250

VAD_RMS_THRESHOLD = 120
VAD_HANGOVER_MS = 900
TELEMETRY_INTERVAL_MS = 500
MAX_BLE_DEVICES = 35

PHONE_CHECK_INTERVAL_MS = 20000
AWAY_DELAY_MS = 180000
NTFY_COOLDOWN_MS = 60000
CLOSE_BLE_RSSI_DBM = -69  # ~2.5m with d = 10 ** ((-59 - rssi) / 25)
AWAY_AUDIO_SPIKE_RMS = 450


def _format_mac(addr: bytes) -> str:
    return ":".join("{:02X}".format(b) for b in addr)


def _parse_adv_info(adv_data: bytes):
    name = ""
    svc = ""
    mfg = ""
    i = 0
    n = len(adv_data)
    while i + 1 < n:
        length = adv_data[i]
        if length == 0 or i + length >= n:
            break
        ad_type = adv_data[i + 1]
        payload = adv_data[i + 2 : i + 1 + length]
        if ad_type in (0x08, 0x09) and not name:
            try:
                name = bytes(payload).decode("utf-8", "ignore")
            except Exception:
                pass
        elif ad_type in (0x02, 0x03) and len(payload) >= 2 and not svc:
            svc = "{:02X}{:02X}".format(payload[1], payload[0])
        elif ad_type in (0x06, 0x07) and len(payload) >= 4 and not svc:
            svc = "".join("{:02X}".format(b) for b in payload[:4])
        elif ad_type == 0xFF and len(payload) >= 2 and not mfg:
            mfg = "".join("{:02X}".format(b) for b in payload[:4])
        i += 1 + length
    return name, svc, mfg


def _read_mcu_temp_c() -> float:
    try:
        import esp32
        if hasattr(esp32, "mcu_temperature"):
            return round(float(esp32.mcu_temperature()), 1)
        if hasattr(esp32, "raw_temperature"):
            return round((esp32.raw_temperature() - 32.0) * 5.0 / 9.0, 1)
    except Exception:
        pass
    return 0.0


def _rms_int16(buf: bytearray, nbytes: int) -> int:
    if nbytes < 4:
        return 0
    count = nbytes // 2
    vals = []
    total = 0
    # Step by 2 samples for speed on ESP32 while remaining accurate
    for offset in range(0, count * 2, 4):
        (val,) = struct.unpack_from("<h", buf, offset)
        vals.append(val)
        total += val
    n = len(vals)
    if n == 0:
        return 0
    mean = total / n
    sq_sum = 0.0
    for val in vals:
        diff = val - mean
        sq_sum += diff * diff
    return int(math.sqrt(sq_sum / n))


class SentryNode:
    def __init__(self) -> None:
        self.muted = False
        self._last_btn_ms = 0
        self._btn_prev = 1
        self.mute_pin = Pin(MUTE_PIN, Pin.IN, Pin.PULL_UP)

        self.ble_devices = {}
        self.ble = bluetooth.BLE()
        self.ble.active(True)
        self.ble.irq(self._ble_irq)

        self.wlan = network.WLAN(network.STA_IF)
        self.wlan.active(True)

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.target_ip = getattr(secrets, "PC_IP", "255.255.255.255")
        self.telemetry_port = getattr(secrets, "UDP_TELEMETRY_PORT", 5005)
        self.audio_port = getattr(secrets, "UDP_AUDIO_PORT", 5006)
        self.ctrl_port = getattr(secrets, "UDP_CTRL_PORT", 5007)
        self.ota_port = getattr(secrets, "OTA_PORT", 8266)
        self.ota_token = getattr(secrets, "OTA_TOKEN", "jarvis-sentry-ota")

        self.ctrl_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.ctrl_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.ctrl_sock.bind(("0.0.0.0", self.ctrl_port))
        self.ctrl_sock.setblocking(False)

        self.ota_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.ota_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.ota_srv.bind(("0.0.0.0", self.ota_port))
        self.ota_srv.listen(1)
        self.ota_srv.setblocking(False)

        self.audio_in = I2S(
            0,
            sck=Pin(I2S_SCK_PIN),
            ws=Pin(I2S_WS_PIN),
            sd=Pin(I2S_SD_PIN),
            mode=I2S.RX,
            bits=SAMPLE_BITS,
            format=I2S.MONO,
            rate=SAMPLE_RATE,
            ibuf=16384,
        )
        self.audio_buf = bytearray(CHUNK_BYTES)
        self.start_ms = time.ticks_ms()
        self.last_voice_ms = 0
        self.last_telemetry_ms = 0
        self.last_wifi_try_ms = -10000
        self._wifi_announced = False

        self.phone_ip = getattr(secrets, "PHONE_IP", "192.168.1.XX")
        self.phone_ble_uuid = getattr(secrets, "PHONE_BLE_UUID", "").strip().upper()
        self.ntfy_topic = getattr(secrets, "NTFY_TOPIC", "").strip()
        self.phone_home = False
        self.away_since_ms = self.start_ms
        self.last_phone_check_ms = -PHONE_CHECK_INTERVAL_MS
        self.last_phone_ble_ms = -PHONE_CHECK_INTERVAL_MS
        self.last_ntfy_ms = -NTFY_COOLDOWN_MS
        self.ble_close_streaks = {}

        print("[SENTRY] Init OK, target:", self.target_ip)

    def _ble_irq(self, event: int, data) -> None:
        if event == _IRQ_SCAN_RESULT:
            addr_type, addr, adv_type, rssi, adv_data = data
            mac = _format_mac(bytes(addr))
            name, svc, mfg = _parse_adv_info(adv_data)
            if self.phone_ble_uuid and (
                self.phone_ble_uuid in svc.upper()
                or self.phone_ble_uuid in mfg.upper()
            ):
                self.last_phone_ble_ms = time.ticks_ms()
                self.phone_home = True
            entry = self.ble_devices.get(mac)
            if entry is None:
                if len(self.ble_devices) >= MAX_BLE_DEVICES:
                    # Evict oldest entry
                    oldest_key = min(
                        self.ble_devices, key=lambda k: self.ble_devices[k][2]
                    )
                    del self.ble_devices[oldest_key]
                self.ble_devices[mac] = [rssi, name, time.ticks_ms(), svc, mfg]
            else:
                entry[0] = rssi
                if name:
                    entry[1] = name
                entry[2] = time.ticks_ms()
                if svc:
                    entry[3] = svc
                if mfg:
                    entry[4] = mfg
        elif event == _IRQ_SCAN_DONE:
            self._start_ble_scan()

    def _start_ble_scan(self) -> None:
        try:
            self.ble.gap_scan(0, 50000, 30000, True)
        except Exception:
            pass

    def _ensure_wifi(self, now_ms: int) -> bool:
        if self.wlan.isconnected():
            if not self._wifi_announced:
                self._wifi_announced = True
                print("[SENTRY] Wi-Fi connected:", self.wlan.ifconfig()[0])
            return True
        self._wifi_announced = False
        if secrets.WIFI_PASS == "CHANGE_ME":
            return False
        if time.ticks_diff(now_ms, self.last_wifi_try_ms) > 10000:
            self.last_wifi_try_ms = now_ms
            print("[SENTRY] Connecting Wi-Fi:", secrets.WIFI_SSID)
            try:
                self.wlan.connect(secrets.WIFI_SSID, secrets.WIFI_PASS)
            except OSError as exc:
                print("[SENTRY] Wi-Fi connect err:", exc)
        return self.wlan.isconnected()

    def _poll_mute_button(self, now_ms: int) -> None:
        val = self.mute_pin.value()
        if val == 0 and self._btn_prev == 1:
            if time.ticks_diff(now_ms, self._last_btn_ms) > DEBOUNCE_MS:
                self.muted = not self.muted
                self._last_btn_ms = now_ms
        self._btn_prev = val

    def _send_telemetry(self, now_ms: int, rms: int) -> None:
        gc.collect()
        wifi_rssi = 0
        try:
            if self.wlan.isconnected():
                wifi_rssi = self.wlan.status("rssi")
        except Exception:
            pass

        ble_list = []
        stale_keys = []
        for mac, info in self.ble_devices.items():
            if time.ticks_diff(now_ms, info[2]) > 15000:
                stale_keys.append(mac)
            else:
                ble_list.append(
                    {"mac": mac, "rssi": info[0], "name": info[1], "svc": info[3], "mfg": info[4]}
                )
        for k in stale_keys:
            del self.ble_devices[k]

        db = round(20.0 * math.log10(max(rms, 1) / 32768.0), 1)
        payload = json.dumps(
            {
                "type": "telemetry",
                "uptime_s": time.ticks_diff(now_ms, self.start_ms) // 1000,
                "free_ram_kb": gc.mem_free() // 1024,
                "temp_c": _read_mcu_temp_c(),
                "muted": self.muted,
                "mic_rms": 0 if self.muted else rms,
                "mic_db": -90.0 if self.muted else db,
                "wifi_rssi": wifi_rssi,
                "ble": ble_list,
            }
        )
        try:
            n = self.sock.sendto(payload.encode("utf-8"), (self.target_ip, self.telemetry_port))
            if not getattr(self, "_tx_logged", False):
                self._tx_logged = True
                print("[SENTRY] Telemetry TX bytes:", n, "to", self.target_ip)
        except OSError:
            pass

    def _recv_exact(self, conn, n: int) -> bytes:
        conn.setblocking(True)
        conn.settimeout(8.0)
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(min(2048, n - len(buf)))
            if not chunk:
                raise OSError("EOF")
            buf.extend(chunk)
        return bytes(buf)

    def _poll_ota(self) -> None:
        try:
            conn, addr = self.ota_srv.accept()
        except OSError:
            return
        print("[SENTRY] OTA client:", addr[0])
        try:
            hdr_len_bytes = self._recv_exact(conn, 4)
            (hdr_len,) = struct.unpack(">I", hdr_len_bytes)
            if hdr_len <= 0 or hdr_len > 2048:
                conn.sendall(b"ERR: bad header len\n")
                conn.close()
                return
            hdr = json.loads(self._recv_exact(conn, hdr_len).decode("utf-8"))
            if hdr.get("token") != self.ota_token:
                conn.sendall(b"ERR: bad token\n")
                conn.close()
                return
            if hdr.get("cmd") == "PING":
                conn.sendall(b"OK\n")
                conn.close()
                return
            files = hdr.get("files", [])
            if not isinstance(files, list) or not files:
                conn.sendall(b"ERR: no files\n")
                conn.close()
                return
            for item in files:
                fname, flen = item[0], item[1]
                if fname not in ("secrets.py", "main.py"):
                    conn.sendall(b"ERR: disallowed file\n")
                    conn.close()
                    return
                gc.collect()
                rem = int(flen)
                tmp_name = "." + fname + ".tmp"
                conn.setblocking(True)
                conn.settimeout(8.0)
                with open(tmp_name, "wb") as fp:
                    while rem > 0:
                        chunk = conn.recv(min(1024, rem))
                        if not chunk:
                            raise OSError("EOF")
                        fp.write(chunk)
                        rem -= len(chunk)
                try:
                    os.remove(fname)
                except OSError:
                    pass
                os.rename(tmp_name, fname)
                print("[SENTRY] OTA wrote:", fname, flen)
            conn.sendall(b"OK\n")
            time.sleep_ms(300)
            conn.close()
            time.sleep_ms(200)
            machine.reset()
        except Exception as exc:
            print("[SENTRY] OTA err:", exc)
            try:
                conn.sendall(("ERR: " + str(exc) + "\n").encode("utf-8"))
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

    def _check_phone_presence(self, now_ms: int) -> None:
        if time.ticks_diff(now_ms, self.last_phone_check_ms) < PHONE_CHECK_INTERVAL_MS:
            return
        self.last_phone_check_ms = now_ms

        ble_seen = (
            bool(self.phone_ble_uuid)
            and time.ticks_diff(now_ms, self.last_phone_ble_ms) <= PHONE_CHECK_INTERVAL_MS * 2
        )
        tcp_seen = False
        if self.phone_ip and "XX" not in self.phone_ip:
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                probe.settimeout(0.4)
                probe.connect((self.phone_ip, 62078))
                tcp_seen = True
            except OSError as exc:
                err = exc.args[0] if exc.args else 0
                # ECONNREFUSED (111) or ECONNRESET (104) means host is alive on LAN
                if err in (111, 104, 61):
                    tcp_seen = True
            finally:
                try:
                    probe.close()
                except Exception:
                    pass

        present = tcp_seen or ble_seen
        if present:
            self.phone_home = True
            self.away_since_ms = now_ms
        else:
            if self.phone_home:
                self.away_since_ms = now_ms
            self.phone_home = False

    def _send_ntfy(self, message: str, now_ms: int, force: bool = False) -> bool:
        if not self.ntfy_topic:
            return False
        if not force and time.ticks_diff(now_ms, self.last_ntfy_ms) < NTFY_COOLDOWN_MS:
            return False
        self.last_ntfy_ms = now_ms
        gc.collect()
        url = "http://ntfy.sh/" + self.ntfy_topic
        try:
            import urequests
            resp = urequests.post(
                url,
                data=message.encode("utf-8"),
                headers={"Title": "JARVIS Room Sentry", "Priority": "high"},
            )
            code = getattr(resp, "status_code", 200)
            resp.close()
            print("[SENTRY] ntfy push:", code)
            return 200 <= code < 300
        except ImportError:
            pass
        except Exception as exc:
            print("[SENTRY] urequests err:", exc)

        # Raw socket fallback if urequests is unavailable
        try:
            addr = socket.getaddrinfo("ntfy.sh", 80)[0][-1]
            s = socket.socket()
            s.settimeout(5.0)
            s.connect(addr)
            body = message.encode("utf-8")
            req = (
                "POST /" + self.ntfy_topic + " HTTP/1.1\r\n"
                "Host: ntfy.sh\r\n"
                "Title: JARVIS Room Sentry\r\n"
                "Priority: high\r\n"
                "Content-Length: " + str(len(body)) + "\r\n"
                "Connection: close\r\n\r\n"
            ).encode("utf-8") + body
            s.sendall(req)
            s.recv(128)
            s.close()
            print("[SENTRY] ntfy push (sock): OK")
            return True
        except Exception as exc:
            print("[SENTRY] ntfy sock err:", exc)
            return False

    def _check_away_alerts(self, now_ms: int, rms: int) -> None:
        if self.phone_home:
            self.ble_close_streaks.clear()
            return
        if time.ticks_diff(now_ms, self.away_since_ms) <= AWAY_DELAY_MS:
            return

        if not self.muted and rms >= AWAY_AUDIO_SPIKE_RMS:
            self._send_ntfy("Away Alert: Loud audio spike (RMS {})".format(rms), now_ms)
            return

        for mac, info in self.ble_devices.items():
            if time.ticks_diff(now_ms, info[2]) > 5000:
                self.ble_close_streaks[mac] = 0
                continue
            if info[0] >= CLOSE_BLE_RSSI_DBM:
                cnt = self.ble_close_streaks.get(mac, 0) + 1
                self.ble_close_streaks[mac] = cnt
                if cnt >= 3:
                    label = info[1] or mac
                    self._send_ntfy(
                        "Away Alert: Unknown BLE {} (<2.5m, {} dBm)".format(label, info[0]),
                        now_ms,
                    )
                    self.ble_close_streaks[mac] = 0
                    return
            else:
                self.ble_close_streaks[mac] = 0

    def _poll_ctrl(self, now_ms: int, rms: int) -> None:
        try:
            data, _ = self.ctrl_sock.recvfrom(512)
        except OSError:
            return
        try:
            msg = json.loads(data.decode("utf-8", "ignore"))
        except Exception:
            return
        if msg.get("token") != self.ota_token:
            return
        cmd = msg.get("cmd")
        if cmd == "TOGGLE_MUTE":
            self.muted = not self.muted
            self._send_telemetry(now_ms, 0 if self.muted else rms)
        elif cmd == "REBOOT":
            time.sleep_ms(100)
            machine.reset()
        elif cmd == "TEST_PUSH":
            self._send_ntfy("JARVIS Sentry test push (Away Mode armed)", now_ms, force=True)

    def run(self) -> None:
        self._start_ble_scan()
        while True:
            now_ms = time.ticks_ms()
            self._poll_mute_button(now_ms)
            wifi_ok = self._ensure_wifi(now_ms)

            nread = self.audio_in.readinto(self.audio_buf)
            rms = 0 if self.muted else _rms_int16(self.audio_buf, nread)

            if wifi_ok:
                self._check_phone_presence(now_ms)
                self._poll_ctrl(now_ms, rms)
                self._poll_ota()

            if not self.muted and rms >= VAD_RMS_THRESHOLD:
                self.last_voice_ms = now_ms

            if (
                wifi_ok
                and not self.muted
                and nread > 0
                and time.ticks_diff(now_ms, self.last_voice_ms) <= VAD_HANGOVER_MS
            ):
                try:
                    self.sock.sendto(
                        memoryview(self.audio_buf)[:nread],
                        (self.target_ip, self.audio_port),
                    )
                except OSError:
                    pass

            if wifi_ok and time.ticks_diff(now_ms, self.last_telemetry_ms) >= TELEMETRY_INTERVAL_MS:
                self.last_telemetry_ms = now_ms
                self._send_telemetry(now_ms, rms)
                self._check_away_alerts(now_ms, rms)


def main() -> None:
    node = SentryNode()
    node.run()


if __name__ == "__main__":
    main()
