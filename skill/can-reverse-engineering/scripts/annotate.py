"""Log a human reference from the terminal while capture.py records the bus.

Run it in a second terminal at the same time as capture.py (same PC -> same
clock). Two modes:

  sweep  - type the value you are currently seeing (e.g. the speedometer) and
           press Enter, as often as you can while the value changes. The last
           value is repeated every 0.1 s, so the reference is a dense step series.
           Analyse WITHOUT --ref-window. Good for FINDING the field.
  holds  - settle the signal at a known value FIRST, then type it + Enter. Each
           entry tags a hold window. Analyse WITH --ref-window <seconds the value
           was held>. Good for CALIBRATING scale/offset (and for discrete states:
           door 0/1, gear 1..6).

  python annotate.py --mode sweep --label run1
  python annotate.py --mode holds --label run2
Type q + Enter to stop. Output: temp-output/sidecar_<label>.csv
"""
from __future__ import annotations

import argparse
import csv
import threading
import time
from pathlib import Path


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=["sweep", "holds"], required=True)
    ap.add_argument("--label", default="run")
    ap.add_argument("--out", default=None)
    ap.add_argument("--heartbeat", type=float, default=0.1)
    a = ap.parse_args()
    out = Path(a.out or f"temp-output/sidecar_{a.label}.csv")
    out.parent.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    state = {"v": None, "stop": False}
    fh = out.open("w", newline="")
    w = csv.writer(fh, delimiter=";")
    w.writerow(["epoch", "kind", "label", "value"])

    def heartbeat():
        while not state["stop"]:
            with lock:
                if state["v"] is not None:
                    w.writerow([f"{time.time():.6f}", "value", a.label, state["v"]])
            time.sleep(a.heartbeat)

    if a.mode == "sweep":
        threading.Thread(target=heartbeat, daemon=True).start()
    print(f"[{a.mode}] type a number + Enter (q to quit). Writing {out}")
    try:
        while True:
            s = input("> ").strip()
            if s.lower() in ("q", "quit", "exit"):
                break
            try:
                v = float(s)
            except ValueError:
                print("  not a number")
                continue
            now = time.time()
            with lock:
                if a.mode == "sweep":
                    state["v"] = v
                    w.writerow([f"{now:.6f}", "value", a.label, v])
                else:
                    w.writerow([f"{now:.6f}", "anchor", a.label, v])
                fh.flush()
            if a.mode == "holds":
                print(f"  anchored {v} at {time.strftime('%H:%M:%S')} - keep it steady for the window")
    except (EOFError, KeyboardInterrupt):
        pass
    state["stop"] = True
    time.sleep(a.heartbeat * 2)
    fh.close()
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
