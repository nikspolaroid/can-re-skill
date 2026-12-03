"""Fit scale/offset for a known field geometry and write a single-signal DBC.

Calibration steps (each reported):
  1. sentinels   - a rare, gapped all-ones code is dropped automatically (high
                   confidence); other far outliers are only dropped with --drop-extreme
  2. robust fit  - least squares with iterative outlier rejection
  3. rest anchor - if the reference sits at exactly 0 for a good part of the log
                   (parked, idle), the line is re-fitted THROUGH that point, so the
                   decode reads 0 at rest; skipped (and flagged) if the miss is large
  4. rounding    - snap scale to a neat OEM-style value (0.01, 0.25, 1/64, ...) and
                   tidy the offset, but only if that moves the decode by <= 1% of
                   range; otherwise keep the precise fit and say so
Writes min/max as the field's THEORETICAL range (every raw code), not the
observed one.

  python build_dbc.py --trace log.csv --sidecar ref.csv --id 0x1A0 --order little \
      --start-bit 0 --length-bits 16 [--signed] [--lag 0] --name vehicle_speed --unit km/h \
      --out decoding-output/<app>/<signal>/<signal>.dbc
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np

import canlib as cl


def plot_fit(path, raw, y, t, scale, offset, precise, title, unit):
    plt = cl.mpl()
    m = np.isfinite(raw) & np.isfinite(y)
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(12, 4))
    a1.scatter(raw[m], y[m], s=3, alpha=0.35, color="#2f6fb0", label="reference vs raw")
    xs = np.linspace(np.nanmin(raw[m]), np.nanmax(raw[m]), 50)
    a1.plot(xs, scale * xs + offset, color="#e08a2c", lw=2, label=f"DBC: {scale:g}·raw + {offset:g}")
    if precise and (precise[0] != scale or precise[1] != offset):
        a1.plot(xs, precise[0] * xs + precise[1], "--", color="grey", lw=1, label="precise fit")
    a1.set_xlabel("raw")
    a1.set_ylabel(unit or "reference")
    a1.legend(fontsize=8)
    res = y[m] - (scale * raw[m] + offset)
    a2.plot(t[m] - t[m][0], res, lw=0.6, color="#7a4fb5")
    a2.axhline(0, color="k", lw=0.8)
    a2.set_xlabel("time [s]")
    a2.set_ylabel(f"reference − decode [{unit}]")
    a2.set_title("residual")
    fig.suptitle(title)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trace", required=True)
    ap.add_argument("--sidecar", required=True)
    ap.add_argument("--id", required=True)
    ap.add_argument("--order", choices=["little", "big"], required=True)
    ap.add_argument("--start-bit", type=int, required=True, help="DBC start bit (LSB for little, MSB for big)")
    ap.add_argument("--length-bits", type=int, required=True)
    ap.add_argument("--signed", action="store_true")
    ap.add_argument("--lag", type=float, default=0.0)
    ap.add_argument("--ref-window", type=float, default=None)
    ap.add_argument("--name", required=True, help="signal name (kebab or snake; made DBC-safe)")
    ap.add_argument("--unit", default="")
    ap.add_argument("--out", required=True)
    ap.add_argument("--scale", type=float, help="force scale (skip fitting)")
    ap.add_argument("--offset", type=float, help="force offset")
    ap.add_argument("--anchor", type=float, default=None,
                    help="known value at the reference's rest cluster (default: auto-detect a 0 rest)")
    ap.add_argument("--no-anchor", action="store_true")
    ap.add_argument("--no-round", action="store_true")
    ap.add_argument("--drop-extreme", action="store_true", help="also drop medium-confidence outliers")
    ap.add_argument("--plots-dir", default=None, help="default: <out dir>/analysis-plots")
    ap.add_argument("--no-plots", action="store_true")
    a = ap.parse_args()

    cid = int(a.id, 16)
    tr = cl.load_trace(a.trace)
    groups = cl.group_by_id(tr)
    if cid not in groups:
        cl.die(f"ID {cl.fmt_id(cid)} not in trace")
    g = groups[cid]
    raw = cl.extract(g, a.order, a.start_bit, a.length_bits, a.signed).astype(np.float64)
    ref = cl.Reference(cl.load_sidecar(a.sidecar), window=a.ref_window)
    y = ref(g.t, a.lag)
    notes = []

    bad, info = cl.sentinel_mask(raw, a.length_bits, a.signed)
    if info["confidence"] == "high" or (info["confidence"] == "medium" and a.drop_extreme):
        raw[bad] = np.nan
        notes.append(f"dropped {info['count']} frame(s) with raw {', '.join(hex(v) for v in info['values'])} "
                     f"({info['confidence']}-confidence 'not available' code)")
    elif info["confidence"] == "medium":
        notes.append(f"[!] {info['count']} far-outlier frame(s) raw={info['values']} KEPT (medium confidence). "
                     "Ask the user; re-run with --drop-extreme if they are a sentinel.")

    m = np.isfinite(raw) & np.isfinite(y)
    if m.sum() < 10:
        cl.die("fewer than 10 overlapping samples between field and reference")
    yr = max(float(np.ptp(y[m])), 1e-9)

    if a.scale is not None:
        scale, offset = a.scale, (a.offset if a.offset is not None else float(np.median(y[m] - a.scale * raw[m])))
        precise = None
        notes.append("scale forced by user")
    else:
        scale, offset, r2, nrej = cl.robust_fit(raw, y)
        precise = (scale, offset)
        notes.append(f"robust fit: {scale:.8g}*raw + {offset:.6g}  (R2 {r2:.5f}, {nrej} outlier(s) ignored)")

        # rest anchor
        if not a.no_anchor:
            target = a.anchor if a.anchor is not None else 0.0
            rest = m & (np.abs(y - target) <= 0.005 * yr)
            if a.anchor is not None or rest.sum() >= 0.05 * m.sum():
                if rest.sum() >= 5:
                    r0 = float(np.median(raw[rest]))
                    miss = (scale * r0 + offset) - target
                    if abs(miss) <= 0.06 * yr or a.anchor is not None:
                        x = raw[m] - r0
                        s2 = float((x * (y[m] - target)).sum() / (x * x).sum())
                        scale, offset = s2, target - s2 * r0
                        precise = (scale, offset)
                        notes.append(f"anchor: re-fit through rest point (raw {r0:g} -> {target:g}); "
                                     f"free fit missed it by {miss:+.4g}")
                    else:
                        notes.append(f"[!] anchor NOT applied: decode at rest is off by {miss:+.4g} "
                                     f"({abs(miss)/yr*100:.1f}% of range) - field geometry is suspect")

        if not a.no_round:
            rc = cl.round_calibration(scale, offset, raw, y)
            notes.append(rc["note"])
            if rc["applied"]:
                scale, offset = rc["scale"], rc["offset"]
            else:
                span = max(np.nanmax(np.abs(raw[m])), 1)
                scale = cl.tidy_decimals(scale, 0.001 * yr / span)
                offset = cl.tidy_decimals(offset, 0.001 * yr)
                notes.append(f"decimals tidied: scale {scale:g}, offset {offset:g} (<=0.1% of range)")

    dec = scale * raw + offset
    res = y[m] - dec[m]
    bias = float(np.mean(res))
    lo, hi = cl.theoretical_range(a.length_bits, a.signed, scale, offset)
    sig = cl.safe_ident(a.name)
    msg = cl.MsgDef(cid, g.ext, f"MSG_{cid:03X}", g.length, [cl.SigDef(
        sig, a.start_bit, a.length_bits, a.order, a.signed, scale, offset, lo, hi, a.unit,
        comment=f"reverse engineered from {Path(a.trace).name} vs {Path(a.sidecar).name}")])
    cl.write_dbc(a.out, [msg])

    import cantools
    cantools.database.load_file(a.out)   # sanity: must parse

    print(f"{cl.fmt_id(cid)} {a.order} {a.start_bit}|{a.length_bits} {'signed' if a.signed else 'unsigned'}")
    for n in notes:
        if n:
            print(f"  - {n}")
    print(f"  final: {sig} = {scale:g} * raw + {offset:g} [{a.unit}]   theoretical range {lo:g} .. {hi:g}")
    print(f"  residual: median |err| {np.median(np.abs(res)):.4g}, p95 |err| {np.percentile(np.abs(res), 95):.4g}, "
          f"systematic bias {bias:+.4g} ({abs(bias)/yr*100:.2f}% of range)")
    if a.scale is None and not cl.round_calibration(scale, offset, raw, y)["applied"] and \
            min(abs(np.log(abs(scale) / s)) for s in cl.NEAT_SCALES) > 0.01:
        print("  [!] non-round scale: either a biased reference (e.g. dashboard speed reads a few % high) "
              "or a wrong field geometry - verify before trusting it.")
    print(f"wrote {a.out}")
    if not a.no_plots:
        pdir = Path(a.plots_dir) if a.plots_dir else Path(a.out).parent / "analysis-plots"
        pdir.mkdir(parents=True, exist_ok=True)
        p = pdir / "4-fit-diagnostic.png"
        plot_fit(p, raw, y, g.t, scale, offset, precise, f"{sig}: {cl.fmt_id(cid)} {a.order} "
                 f"{a.start_bit}|{a.length_bits}", a.unit)
        print(f"plot: {p}")
    print(f"\nnext: verify.py --trace {a.trace} --dbc {a.out} --sidecar {a.sidecar}"
          f"{' --ref-window %g' % a.ref_window if a.ref_window else ''} --png {Path(a.out).with_suffix('.png')}")


if __name__ == "__main__":
    main()
