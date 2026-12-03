"""Capture live CAN traffic to a webCAN-format CSV with ANY python-can interface.

Works with socketcan (Linux), pcan, kvaser, vector, slcan (CANable / ESP32 slcan
firmware), gs_usb (candleLight), cansub (CSS Electronics, via python-can-cansub),
virtual, ... The script is receive-only: it never sends a frame.

  # find the bit-rate (listen for frames at each candidate rate)
  python capture.py --interface pcan --channel PCAN_USBBUS1 --probe
  # record 60 s
  python capture.py --interface socketcan --channel can0 --duration 60 --label run1
  python capture.py --interface slcan --channel /dev/tty.usbmodem1 --bitrate 500000 --duration 30

Extra driver options: --opt key=value (repeatable), e.g. --opt listen_only=true
(supported by some drivers: use it on a live vehicle so the adapter stays silent).
Output: temp-output/trace_<label>.csv (timestamps = host epoch, so a reference
logged on the same PC with annotate.py lines up automatically).
"""
from __future__ import annotations

import argparse
import time
from pathlib import Path

HEADER = "TimestampEpoch;BusChannel;ID;IDE;DLC;DataLength;Dir;EDL;BRS;ESI;RTR;DataBytes\n"
PROBE_RATES = [500000, 250000, 125000, 1000000, 100000, 83333, 50000, 33333]


def _val(v: str):
    low = v.lower()
    if low in ("true", "false"):
        return low == "true"
    try:
        return int(v)
    except ValueError:
        try:
            return float(v)
        except ValueError:
            return v


def open_bus(a, bitrate=None):
    import can
    kw = {k: _val(v) for k, v in (o.split("=", 1) for o in a.opt)}
    if bitrate or a.bitrate:
        kw["bitrate"] = bitrate or a.bitrate
    if a.fd:
        kw["fd"] = True
        if a.data_bitrate:
            kw["data_bitrate"] = a.data_bitrate
    return can.Bus(interface=a.interface, channel=a.channel, **kw)


def record(bus, duration: float, path: str, channel_no: int = 1) -> int:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    n = 0
    t_end = time.time() + duration
    with open(path, "w") as fh:
        fh.write(HEADER)
        while time.time() < t_end:
            msg = bus.recv(timeout=0.2)
            if msg is None or msg.is_error_frame or msg.is_remote_frame:
                continue
            ts = msg.timestamp if msg.timestamp > 1e9 else time.time()
            data = bytes(msg.data)
            fh.write(f"{ts:.6f};{channel_no};{msg.arbitration_id:03X};{int(msg.is_extended_id)};"
                     f"{msg.dlc};{len(data)};0;{int(msg.is_fd)};{int(msg.bitrate_switch)};"
                     f"{int(msg.error_state_indicator)};0;{data.hex().upper()}\n")
            n += 1
    return n


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--interface", required=True)
    ap.add_argument("--channel", default=None)
    ap.add_argument("--bitrate", type=int, default=None)
    ap.add_argument("--fd", action="store_true")
    ap.add_argument("--data-bitrate", type=int, default=None)
    ap.add_argument("--opt", action="append", default=[], help="extra driver kwarg key=value")
    ap.add_argument("--duration", type=float, default=15)
    ap.add_argument("--label", default="baseline")
    ap.add_argument("--out", default=None)
    ap.add_argument("--probe", action="store_true", help="try common bit-rates, report which one sees traffic")
    a = ap.parse_args()

    if a.probe:
        for br in PROBE_RATES:
            try:
                bus = open_bus(a, br)
            except Exception as e:
                print(f"{br:>8}: cannot open ({e})")
                continue
            n, t_end = 0, time.time() + 1.5
            while time.time() < t_end:
                m = bus.recv(timeout=0.2)
                if m is not None and not m.is_error_frame:
                    n += 1
            bus.shutdown()
            print(f"{br:>8}: {n} frames")
            if n > 5:
                print(f"\nbit-rate {br} sees traffic -> use --bitrate {br}")
                return
        print("\nno traffic at any candidate rate: check wiring/termination/ignition, or the bus is CAN FD.")
        return

    out = a.out or f"temp-output/trace_{a.label}.csv"
    bus = open_bus(a)
    print(f"recording {a.duration:.0f} s from {a.interface}:{a.channel} -> {out}")
    try:
        n = record(bus, a.duration, out)
    finally:
        bus.shutdown()
    print(f"wrote {n} frames to {out}")
    if n == 0:
        print("[!] no frames: wrong bit-rate? adapter needs to ACK (bench with a single node)? ignition off?")


if __name__ == "__main__":
    main()
