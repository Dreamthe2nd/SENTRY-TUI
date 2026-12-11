"""Standalone I2S Digital Microphone live VU/amplitude test for ESP32 (COM14)."""

from machine import I2S, Pin
import struct
import time

i2s = I2S(
    0,
    sck=Pin(21),
    ws=Pin(5),
    sd=Pin(26),
    mode=I2S.RX,
    bits=16,
    format=I2S.MONO,
    rate=16000,
    ibuf=8192,
)
buf = bytearray(1024)

# Discard initial MEMS mic DC-settling frames
for _ in range(5):
    i2s.readinto(buf)

print("Listening on I2S (SCK=21, WS=5, SD=26) — speak, snap, or clap...")
try:
    for _ in range(25):
        n = i2s.readinto(buf)
        vals = [struct.unpack_from("<h", buf, i)[0] for i in range(0, n, 2)]
        mean = sum(vals) / len(vals)
        peak = int(max(abs(v - mean) for v in vals))
        bar = "#" * min(40, peak // 100)
        print("Amplitude: {:5d} | {}".format(peak, bar))
        time.sleep_ms(100)
finally:
    i2s.deinit()
