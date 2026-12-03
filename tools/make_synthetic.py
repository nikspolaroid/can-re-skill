"""Generate a synthetic vehicle CAN log (webCAN CSV) with a known ground truth.

Lets you exercise and regression-test the whole reverse-engineering pipeline
without a car. The log contains hidden proprietary signals plus OBD2 mode-01
request/response traffic that serves as the decodable reference.

Ground truth (what the skill should recover):
  0x0C9  EngineRPM   big-endian   start 15 | 16 bits, scale 0.25 rpm   (+ counter nibble, xor checksum)
  0x1A0  WheelSpeed  4x little-endian 16 bit at 0/16/32/48, scale 0.01 km/h
  0x3E9  VehSpeed    little-endian start 1 | 13 bits, scale 1/64 km/h, bit 0 = valid flag,
                     raw 0x1FFF sentinel while the engine is starting
  0x2F0  Coolant     byte 4, scale 1, offset -40 degC
  0x420  DoorLock    bit 3 (0 = unlocked, 1 = locked)
  + noise / counter / constant IDs
  0x7DF -> 0x7E8     OBD2 PID 0x0D speed (1 km/h) and 0x0C RPM (0.25 rpm), ~5 Hz each

Usage:
  python tools/make_synthetic.py --out samples/synthetic-car.csv --seed 1 --duration 300
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np


def drive_profile(t: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Smooth speed trace (km/h): idle, accelerate, cruise, brake, repeat."""
    v = np.zeros_like(t)
    knots_t, knots_v = [0.0, 8.0], [0.0, 0.0]
    while knots_t[-1] < t[-1]:
        target = float(rng.choice([0, 30, 50, 70, 90, 110], p=[.15, .15, .2, .2, .15, .15]))
        dt_ramp = abs(target - knots_v[-1]) / rng.uniform(2.0, 4.0) + 2
        knots_t.append(knots_t[-1] + dt_ramp)
        knots_v.append(target)
        knots_t.append(knots_t[-1] + rng.uniform(5, 20))
        knots_v.append(target + rng.uniform(-2, 2) if target else 0.0)
    v = np.interp(t, knots_t, knots_v)
    # smooth corners
    k = np.ones(200) / 200
    v = np.convolve(np.pad(v, 100, mode="edge"), k, mode="same")[100:-100][: len(t)]
    return np.clip(v, 0, None)


def rpm_from_speed(v: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    ratios = [(0, 0), (1, 110), (15, 70), (30, 48), (50, 36), (70, 29), (90, 25)]
    rpm = np.full_like(v, 780.0)
    for lo, r in ratios[1:]:
        m = v >= lo
        rpm[m] = np.maximum(900, v[m] * r)
    rpm[v < 1] = 780
    return rpm + rng.normal(0, 6, len(v))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="samples/synthetic-car.csv")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--duration", type=float, default=300.0)
    ap.add_argument("--t0", type=float, default=1764750000.0, help="epoch of the first frame")
    ap.add_argument("--no-obd", action="store_true", help="omit OBD2 traffic")
    a = ap.parse_args()

    rng = np.random.default_rng(a.seed)
    dt = 0.01
    tg = np.arange(0, a.duration, dt)
    speed = drive_profile(tg, rng)
    rpm = rpm_from_speed(speed, rng)
    coolant = 20 + 70 * (1 - np.exp(-tg / 120))
    lock_times = sorted(rng.uniform(20, a.duration - 10, 6))
    engine_start = 3.0

    def at(arr, t):
        return arr[min(int(t / dt), len(arr) - 1)]

    frames: list[tuple[float, int, bytes]] = []

    def periodic(period, can_id, fn, jitter=0.0005, phase=None):
        t = rng.uniform(0, period) if phase is None else phase
        n = 0
        while t < a.duration:
            frames.append((t + rng.normal(0, jitter), can_id, fn(t, n)))
            t += period
            n += 1

    def eng(t, n):
        r = int(round(at(rpm, t) / 0.25)) if t > engine_start else 0
        b = bytearray(8)
        b[0] = (n & 0x0F) | 0x20
        b[1], b[2] = (r >> 8) & 0xFF, r & 0xFF
        b[3] = int(np.clip(at(speed, t) * 0.8 + rng.normal(0, 1), 0, 255))
        b[4] = 0x5A
        b[5] = rng.integers(0, 4)
        b[7] = 0
        for x in b[:7]:
            b[7] ^= x
        return bytes(b)

    def wheels(t, n):
        v = at(speed, t)
        out = bytearray()
        for k in range(4):
            w = max(0.0, v * (1 + 0.004 * (k - 1.5)) + rng.normal(0, 0.03))
            out += int(round(w / 0.01)).to_bytes(2, "little")
        return bytes(out)

    def vspeed(t, n):
        if t < engine_start:
            raw, valid = 0x1FFF, 0
        else:
            raw, valid = int(round(at(speed, t) * 64)), 1
        word = (raw << 1) | valid | (0b101 << 14)
        b = word.to_bytes(3, "little") + bytes([n & 0xFF, 0, 0, 0x10, 0x00])
        return b

    def cool(t, n):
        b = bytearray(8)
        b[0] = 0x01
        b[4] = int(round(at(coolant, t) + 40))
        b[6] = n & 0xFF
        return bytes(b)

    def door(t, n):
        locked = sum(1 for x in lock_times if x <= t) % 2
        return bytes([(locked << 3) | 0x01, 0x00, 0x80, 0x00])

    def noise_fast(t, n):
        return bytes(rng.integers(0, 256, 8, dtype=np.uint8))

    def const(t, n):
        return bytes([0x00, 0x12, 0x00, 0x80, 0x80, 0x80, 0x80, 0xFF])

    def mixed(t, n):
        return bytes([n & 0xFF, (n >> 8) & 0xFF, 0x40, int(rng.integers(0, 3)), 0xAA, 0x00])

    periodic(0.020, 0x0C9, eng)
    periodic(0.010, 0x1A0, wheels)
    periodic(0.100, 0x3E9, vspeed)
    periodic(0.100, 0x2F0, cool)
    periodic(0.500, 0x420, door)
    periodic(0.050, 0x130, noise_fast)
    periodic(0.200, 0x180, const)
    periodic(0.040, 0x260, mixed)
    periodic(1.000, 0x5F0, const)
    periodic(0.025, 0x0A5, lambda t, n: bytes([n & 0xFF, 0, 0, 0, (n * 7) & 0xFF, 0x33, 0x00, 0x01]))

    if not a.no_obd:
        t, k = 1.0, 0
        while t < a.duration:
            pid = 0x0D if k % 2 == 0 else 0x0C
            frames.append((t, 0x7DF, bytes([0x02, 0x01, pid, 0x55, 0x55, 0x55, 0x55, 0x55])))
            tr = t + rng.uniform(0.008, 0.02)
            if pid == 0x0D:
                pl = bytes([0x03, 0x41, 0x0D, int(at(speed, tr)), 0xAA, 0xAA, 0xAA, 0xAA])
            else:
                r = int(round(at(rpm, tr) / 0.25)) if tr > engine_start else 0
                pl = bytes([0x04, 0x41, 0x0C, r >> 8, r & 0xFF, 0xAA, 0xAA, 0xAA])
            frames.append((tr, 0x7E8, pl))
            t += 0.1
            k += 1

    frames.sort(key=lambda f: f[0])
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w") as fh:
        fh.write("TimestampEpoch;BusChannel;ID;IDE;DLC;DataLength;Dir;EDL;BRS;ESI;RTR;DataBytes\n")
        for t, cid, data in frames:
            if t < 0:
                continue
            fh.write(f"{a.t0 + t:.6f};1;{cid:03X};0;{len(data)};{len(data)};0;0;0;0;0;{data.hex().upper()}\n")
    truth = {
        "EngineRPM": {"id": "0x0C9", "order": "big", "start": 15, "length": 16, "scale": 0.25, "offset": 0},
        "WheelSpeedFL": {"id": "0x1A0", "order": "little", "start": 0, "length": 16, "scale": 0.01, "offset": 0},
        "VehSpeed": {"id": "0x3E9", "order": "little", "start": 1, "length": 13, "scale": 0.015625,
                     "offset": 0, "sentinel": "0x1FFF while engine starting"},
        "Coolant": {"id": "0x2F0", "order": "little", "start": 32, "length": 8, "scale": 1, "offset": -40},
        "DoorLock": {"id": "0x420", "order": "little", "start": 3, "length": 1, "scale": 1, "offset": 0},
    }
    out.with_suffix(".truth.json").write_text(json.dumps(truth, indent=2))
    print(f"wrote {out} ({len(frames)} frames, {a.duration:.0f} s) + {out.with_suffix('.truth.json').name}")


if __name__ == "__main__":
    main()
