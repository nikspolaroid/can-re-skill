"""Coarse search: which (ID, byte-aligned field) moves with the reference?

Scores every byte-aligned candidate on every ID against the reference:
  * 8-bit bytes, 16-bit little- and big-endian words, and single bits
  * over a lag window (the reference may lag the bus: human reaction, OCR, ...)
Ranking: |Spearman| (scale-free, catches any monotonic relation) first, then
the linear-fit R^2 to break ties (a coarse/wrong slice can rank-match but fits
worse). Rolling-counter bits are skipped. Treat the result as a SHORTLIST of
IDs - bitsearch.py finds the exact field.

  python correlate.py --trace log.csv --sidecar temp-output/sidecar_speed_ref.csv \
      [--exclude-ids 0x7DF,0x7E8] [--max-lag 1.0] [--ref-window 2] [--top 15]
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np

import canlib as cl


def candidates(g: cl.IdGroup, skip_bits: set[int], with_bits: bool):
    nb = g.length * 8
    out = []
    for b in range(g.length):
        out.append(("little", b * 8, 8))
        if b + 1 < g.length:
            out.append(("little", b * 8, 16))
            out.append(("big", b * 8 + 7, 16))
    if with_bits:
        out += [("little", k, 1) for k in range(nb)]
    keep = []
    for order, start, length in out:
        pos = cl.field_bits(order, start, length, nb)
        if pos is None or any(p in skip_bits for p in pos):
            continue
        keep.append((order, start, length))
    return keep


def score_id(g: cl.IdGroup, ref: cl.Reference, lags: np.ndarray, with_bits: bool):
    ctr = cl.counter_bits(g)
    cands = candidates(g, ctr, with_bits)
    if not cands:
        return []
    X = np.stack([cl.extract(g, o, s, L).astype(np.float64) for o, s, L in cands], axis=1)
    varying = np.ptp(X, axis=0) > 0
    if not varying.any():
        return []
    X = X[:, varying]
    cands = [c for c, v in zip(cands, varying) if v]
    best_rho = np.zeros(len(cands))
    best_lag = np.zeros(len(cands))
    best_r2 = np.zeros(len(cands))
    for lag in lags:
        y = ref(g.t, lag)
        m = np.isfinite(y)
        if m.sum() < 20 or np.ptp(y[m]) == 0:
            continue
        Xm = X[m]
        rho = np.abs(cl.colcorr(cl.rankdata(Xm), cl.rankdata(y[m])))
        r = cl.colcorr(Xm, y[m])
        better = rho > best_rho + 1e-9
        best_rho[better] = rho[better]
        best_lag[better] = lag
        best_r2[better] = (r ** 2)[better]
    res = []
    for i, (o, s, L) in enumerate(cands):
        res.append({"id": cl.fmt_id(g.can_id), "id_int": g.can_id, "order": o, "start": s, "length": L,
                    "byte": (s if o == "little" else s - 7) // 8,
                    "rho": round(float(best_rho[i]), 4), "r2": round(float(best_r2[i]), 4),
                    "lag": float(best_lag[i]), "wrap": round(cl.wrap_fraction(X[:, i]), 4)})
    return res


def plot(results, path, title):
    plt = cl.mpl()
    top = results[:15][::-1]
    if not top:
        return
    labels = [f'{r["id"]} {r["order"][0].upper()} {r["start"]}|{r["length"]}' for r in top]
    fig, ax = plt.subplots(figsize=(9, 0.6 + 0.32 * len(top)))
    y = np.arange(len(top))
    ax.barh(y + 0.2, [r["rho"] for r in top], height=0.38, color="#2f6fb0", label="|Spearman|")
    ax.barh(y - 0.2, [r["r2"] for r in top], height=0.38, color="#e08a2c", label="linear R²")
    ax.set_yticks(y)
    ax.set_yticklabels(labels, fontsize=8)
    ax.set_xlim(0, 1.02)
    ax.legend(loc="lower right", fontsize=8)
    ax.set_title(title)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trace", required=True)
    ap.add_argument("--sidecar", required=True)
    ap.add_argument("--exclude-ids", default="")
    ap.add_argument("--max-lag", type=float, default=1.0, help="search lags in +/- this many seconds")
    ap.add_argument("--lag", type=float, default=0.0, help="centre of the lag window")
    ap.add_argument("--ref-window", type=float, default=None,
                    help="holds run: only score the N s after each anchor")
    ap.add_argument("--no-bits", action="store_true", help="skip single-bit candidates")
    ap.add_argument("--max-frames", type=int, default=4000)
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--plots-dir", default=None)
    ap.add_argument("--no-plots", action="store_true")
    a = ap.parse_args()

    tr = cl.load_trace(a.trace)
    ref = cl.Reference(cl.load_sidecar(a.sidecar), window=a.ref_window)
    t0, t1 = ref.span
    groups = cl.group_by_id(tr, cl.parse_ids(a.exclude_ids))
    lags = cl.lag_grid(a.lag, a.max_lag)
    results = []
    for cid, g in groups.items():
        m = (g.t >= t0 - a.max_lag - 1) & (g.t <= t1 + a.max_lag + 1)
        if m.sum() < 20:
            continue
        gg = cl.IdGroup(g.can_id, g.ext, g.t[m], g.payload[m], g.bits[m]).subsample(a.max_frames)
        results += score_id(gg, ref, lags, not a.no_bits)
    if not results:
        cl.die("no candidate overlaps the reference in time - check the sidecar/trace timestamps")
    results.sort(key=lambda r: (-r["rho"], -r["r2"], r["wrap"]))

    # keep only the best few per ID for display, but rank globally
    print(f"Reference: {a.sidecar} ({ref.mode}), lag window {lags[0]:+.2f}..{lags[-1]:+.2f} s, "
          f"{len(groups)} IDs, {len(results)} candidates\n")
    print(f"{'#':>2} {'ID':>10} {'order':>6} {'start|len':>9} {'|rho|':>6} {'R2':>6} {'lag':>6} {'wrap':>5}")
    for i, r in enumerate(results[:a.top], 1):
        print(f"{i:2d} {r['id']:>10} {r['order']:>6} {r['start']:>5}|{r['length']:<3} {r['rho']:6.3f} "
              f"{r['r2']:6.3f} {r['lag']:+6.2f} {r['wrap']:5.3f}")

    top = results[0]
    ties = [r for r in results if r["rho"] >= top["rho"] - 0.01]
    tie_ids = sorted({r["id"] for r in ties})
    if len(tie_ids) > 1:
        print(f"\nNote: {len(ties)} fields across {len(tie_ids)} IDs tie at |rho|~{top['rho']:.3f}: "
              f"{', '.join(tie_ids)}. Compare their R2; run bitsearch on the top-R2 IDs.")
        if ref.mode == "holds" or len(np.unique(ref.av if ref.mode == 'holds' else ref.vv)) < 6:
            print("[!] sparse reference (few distinct levels): many fields can tie. Identify on a "
                  "continuous/sweep reference instead.")
    if top["rho"] < 0.6:
        print("\n[!] weak correlation everywhere - the bus may not carry this signal, the reference "
              "may be mis-timed (try a wider --max-lag), or the field is not byte-aligned (try bitsearch).")

    best_by_id = {}
    for r in results:
        best_by_id.setdefault(r["id"], r)
    shortlist = sorted(best_by_id.values(), key=lambda r: (-r["rho"], -r["r2"]))[:5]
    print("\nShortlist (best field per ID):")
    for r in shortlist:
        print(f"  {r['id']}  rho={r['rho']:.3f} R2={r['r2']:.3f} lag={r['lag']:+.2f}s")
    r = shortlist[0]
    print(f"\nnext: bitsearch.py --trace {a.trace} --sidecar {a.sidecar} --id {r['id']} --lag {r['lag']:g}"
          + (f" --ref-window {a.ref_window:g}" if a.ref_window else ""))

    out = f"temp-output/candidates_{Path(a.sidecar).stem}.json"
    cl.save_json(out, {"trace": a.trace, "sidecar": a.sidecar, "results": results[:200]})
    print(f"candidates JSON: {out}")
    if not a.no_plots:
        p = cl.plots_dir(a.plots_dir) / "2-correlation.png"
        plot(results, p, f"Top candidates vs {Path(a.sidecar).stem}")
        print(f"plot: {p}")


if __name__ == "__main__":
    main()
