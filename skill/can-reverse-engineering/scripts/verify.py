"""Verify a DBC signal against a reference - a GATE, not a formality.

Decodes the signal with cantools (an independent code path from our own bit
extraction), aligns it to the reference over a lag window and checks:
  * overall R^2 and |Spearman|
  * MOVING segments (reference changing) vs PARKED segments separately - a wrong
    field can match at a few held values and still diverge in motion
  * self-consistency: the decode must not wrap (jump > half its span)
  * absolute agreement (no refit): slope of decode vs reference and mean bias -
    flagged, not failed, because a biased reference (indicated speed) is legit
Exit code 0 = PASS, 2 = UNCONFIRMED.

  python verify.py --trace log.csv --dbc decoding-output/app/sig/sig.dbc \
      --sidecar ref.csv [--signal name] [--max-lag 0.5] [--ref-window 2] --png out.png
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

import canlib as cl


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trace", required=True)
    ap.add_argument("--dbc", required=True)
    ap.add_argument("--sidecar", required=True)
    ap.add_argument("--signal", default=None, help="signal name in the DBC (default: the first)")
    ap.add_argument("--lag", type=float, default=0.0)
    ap.add_argument("--max-lag", type=float, default=0.5)
    ap.add_argument("--ref-window", type=float, default=None)
    ap.add_argument("--drop-extreme", action="store_true", help="also hide sentinels on the plot")
    ap.add_argument("--min-r2", type=float, default=0.95)
    ap.add_argument("--png", default=None)
    a = ap.parse_args()

    import cantools
    db = cantools.database.load_file(a.dbc)
    pairs = [(m, s) for m in db.messages for s in m.signals]
    if a.signal:
        pairs = [(m, s) for m, s in pairs if s.name.lower() == a.signal.lower()]
    if not pairs:
        cl.die("signal not found in DBC")
    msg, sig = pairs[0]

    tr = cl.load_trace(a.trace)
    idx = np.flatnonzero(tr.id == msg.frame_id)
    if len(idx) == 0:
        cl.die(f"{cl.fmt_id(msg.frame_id)} not in {a.trace}")
    t = tr.t[idx]
    dec = np.empty(len(idx))
    rawv = np.empty(len(idx))
    for k, i in enumerate(idx):
        d = tr.data[i].ljust(msg.length, b"\x00")
        dec[k] = msg.decode(d, decode_choices=False)[sig.name]
        rawv[k] = msg.decode(d, decode_choices=False, scaling=False)[sig.name]

    bad, info = cl.sentinel_mask(rawv, sig.length, sig.is_signed)
    gate_bad = bad if info["confidence"] == "high" or a.drop_extreme else np.zeros_like(bad)

    ref = cl.Reference(cl.load_sidecar(a.sidecar), window=a.ref_window)
    best = None
    for lag in cl.lag_grid(a.lag, a.max_lag):
        y = ref(t, lag)
        m = np.isfinite(y) & ~gate_bad
        if m.sum() < 10 or np.ptp(dec[m]) == 0 or np.ptp(y[m]) == 0:
            continue
        r2 = np.corrcoef(dec[m], y[m])[0, 1] ** 2
        if best is None or r2 > best[0]:
            best = (float(r2), float(lag))
    if best is None:
        cl.die("decode and reference do not overlap (or one is constant)")
    r2, lag = best
    y = ref(t, lag)
    m = np.isfinite(y) & ~gate_bad
    rho = abs(cl.spearman(dec[m], y[m]))
    yr = max(float(np.ptp(y[m])), 1e-9)
    err = dec[m] - y[m]
    mae = float(np.mean(np.abs(err)))
    bias = float(np.mean(err))
    slope = float(np.polyfit(y[m], dec[m], 1)[0])
    wrap = cl.wrap_fraction(dec[m])

    # moving vs parked: reference slope over ~0.5 s
    yy = y.copy()
    dt = 0.5
    y_ahead = ref(t + dt, lag)
    moving = m & np.isfinite(y_ahead) & (np.abs(y_ahead - yy) > 0.01 * yr)
    parked = m & ~moving
    mov_r2 = (np.corrcoef(dec[moving], y[moving])[0, 1] ** 2
              if moving.sum() >= 30 and np.ptp(y[moving]) > 0 and np.ptp(dec[moving]) > 0 else float("nan"))
    park_mae = float(np.mean(np.abs(dec[parked] - y[parked]))) if parked.sum() >= 10 else float("nan")

    checks = [
        (f"R2 {r2:.4f} >= {a.min_r2}", r2 >= a.min_r2),
        (f"|Spearman| {rho:.4f} >= 0.95", rho >= 0.95),
        (f"no wrap-arounds (wrap fraction {wrap:.4f})", wrap < 0.005),
    ]
    if np.isfinite(mov_r2):
        checks.append((f"moving-segment R2 {mov_r2:.4f} >= 0.90 ({moving.sum()} samples)", mov_r2 >= 0.90))
    if np.isfinite(park_mae):
        checks.append((f"parked-segment MAE {park_mae:.4g} <= 5% of range ({parked.sum()} samples)",
                       park_mae <= 0.05 * yr))
    ok = all(c[1] for c in checks)

    print(f"verify {sig.name} ({cl.fmt_id(msg.frame_id)} {sig.start}|{sig.length}@"
          f"{'1' if sig.byte_order == 'little_endian' else '0'}{'-' if sig.is_signed else '+'} "
          f"x{sig.scale:g} {sig.offset:+g}) vs {Path(a.sidecar).name}, lag {lag:+.2f}s, {m.sum()} samples")
    if info["count"]:
        print(f"  sentinel: {info['count']} frame(s) raw={info['values']} ({info['confidence']} confidence) "
              f"{'excluded from the gate' if gate_bad.any() else 'KEPT - ask the user'}")
    for text, passed in checks:
        print(f"  [{'ok' if passed else 'FAIL'}] {text}")
    flag = abs(slope - 1) > 0.03 or abs(bias) > 0.02 * yr
    print(f"  abs. agreement: slope {slope:.4f} (ideal 1), mean bias {bias:+.4g} {sig.unit or ''}, "
          f"MAE {mae:.4g}{'  [!] systematic disagreement - report it' if flag else ''}")
    if ok:
        print("RESULT: PASS")
    else:
        print("RESULT: UNCONFIRMED - do not accept this field. Try the next bitsearch candidate / other "
              "endianness, capture another excitation run, or check the reference timing.")

    if a.png:
        plt = cl.mpl()
        fig, (a1, a2) = plt.subplots(2, 1, figsize=(11, 5.5), sharex=True,
                                     gridspec_kw={"height_ratios": [3, 1]})
        t0 = t[0]
        show = ~bad if a.drop_extreme else np.ones_like(bad)
        yt = ref(t, lag)
        a1.plot(t[show] - t0, yt[show], color="#2f6fb0", lw=1.2, label="reference")
        a1.plot(t[show] - t0, dec[show], color="#e08a2c", lw=0.9, alpha=0.9, label=f"decoded {sig.name}")
        if bad.any() and not a.drop_extreme:
            a1.plot(t[bad] - t0, dec[bad], "x", color="red", ms=3, label="sentinel")
        a1.set_ylabel(sig.unit or "value")
        a1.legend(fontsize=8, loc="upper right")
        a1.set_title(f"{sig.name}: {'PASS' if ok else 'UNCONFIRMED'}  (R² {r2:.4f}, lag {lag:+.2f}s)")
        a2.plot(t[m] - t0, err, lw=0.6, color="#7a4fb5")
        a2.axhline(0, color="k", lw=0.8)
        a2.set_ylabel("decode − ref")
        a2.set_xlabel("time [s]")
        fig.tight_layout()
        Path(a.png).parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(a.png)
        plt.close(fig)
        print(f"plot: {a.png}")
    sys.exit(0 if ok else 2)


if __name__ == "__main__":
    main()
