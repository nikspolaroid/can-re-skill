"""Exhaustive field search inside one CAN ID - the field of record.

Enumerates every start-bit x length x byte-order x signedness inside the ID,
scores each against the reference, and picks the winner with three rules:

1. score   = linear R^2 at the best lag, minus a penalty for wrap-arounds
             (a slice missing its top bits jumps from max to 0 - real signals
             don't). Rare all-ones "not available" codes are masked first.
2. parsimony - among near-ties (score within --tie of the best) keep the
             SHORTEST field: reading a constant/co-varying neighbour along with
             the real field fits just as well but is wrong.
3. LSB growth - parsimony alone tends to keep a coarse high-bit slice, so the
             winner is then grown towards its LSB while each extra bit (a) is
             active, (b) flips at least about as often as the current LSB (the
             'flip-rate cascade' of a real number: lower bits flip faster) but
             not wildly faster, and (c) does not lower R^2 or add wraps.
Finally, constant-zero bits directly above the MSB are absorbed up to the next
byte boundary (decode unchanged, matches how OEMs lay fields out).

  python bitsearch.py --trace log.csv --sidecar ref.csv --id 0x1A0 [--lag 0.0 --lag-refine 0.3]
      [--max-lag 2]  [--min-len 1 --max-len 24] [--ref-window 2] [--name vehicle_speed --unit km/h]
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np

import canlib as cl


def enumerate_fields(nb, active, counters, min_len, max_len):
    out = []
    for order in ("little", "big"):
        for start in range(nb):
            for L in range(min_len, max_len + 1):
                pos = cl.field_bits(order, start, L, nb)
                if pos is None:
                    if order == "little":
                        break
                    continue
                if order == "big" and pos[0] // 8 == pos[-1] // 8:
                    continue  # single-byte big-endian == a little-endian field
                if not (active[pos[0]] and active[pos[-1]]):
                    continue
                if any(p in counters for p in pos):
                    continue
                out.append((order, start, L, False))
                if L >= 4:
                    out.append((order, start, L, True))
    return out


def masked_raw(g, f):
    order, start, L, signed = f
    raw = cl.extract(g, order, start, L, signed).astype(np.float64)
    if not signed:
        m = cl.allones_sentinel(raw.astype(np.int64), L)
        if m.any():
            raw = raw.copy()
            raw[m] = np.nan
    return raw


def score_field(g, f, ref, lags):
    raw = masked_raw(g, f)
    best = None
    for lag in lags:
        y = ref(g.t, lag)
        m = np.isfinite(y) & np.isfinite(raw)
        if m.sum() < 20 or np.ptp(raw[m]) == 0:
            continue
        r = np.corrcoef(raw[m], y[m])[0, 1]
        r2 = float(r * r) if np.isfinite(r) else 0.0
        if best is None or r2 > best[0]:
            best = (r2, float(lag), float(np.sign(r)))
    if best is None:
        return None
    r2, lag, sgn = best
    fin = raw[np.isfinite(raw)]
    wrap = cl.wrap_fraction(fin)
    score = r2 - min(1.0, 20 * wrap)
    y = ref(g.t, lag)
    return {"order": f[0], "start": f[1], "length": f[2], "signed": f[3], "r2": round(r2, 5),
            "lag": lag, "wrap": round(wrap, 5), "score": score,
            "rho": round(abs(cl.spearman(raw, y)), 4), "sign": sgn,
            "masked": int(np.isnan(raw).sum())}


def bulk_scores(g, fields, y_mask, y):
    """Fast first pass at one lag: vectorised R^2 + wrap for every field."""
    out = np.zeros(len(fields))
    wraps = np.zeros(len(fields))
    for c0 in range(0, len(fields), 400):
        chunk = fields[c0:c0 + 400]
        X = np.empty((g.n, len(chunk)))
        for j, f in enumerate(chunk):
            col = masked_raw(g, f)
            if np.isnan(col).any():
                mu = np.nanmean(col)
                col = np.where(np.isnan(col), mu, col)
            X[:, j] = col
        r = cl.colcorr(X[y_mask], y[y_mask])
        span = np.ptp(X, axis=0)
        span[span == 0] = np.inf
        w = (np.abs(np.diff(X, axis=0)) > 0.5 * span).mean(axis=0)
        out[c0:c0 + len(chunk)] = r ** 2 - np.minimum(1.0, 20 * w)
        wraps[c0:c0 + len(chunk)] = w
    return out, wraps


def hf_jitter(gfull, f, ref_len):
    """High-frequency jitter of the decoded series, in units of a field of
    length ref_len with the same MSB (so fields of different width compare).
    = std of the 2nd difference, ignoring masked frames."""
    raw = masked_raw(gfull, f) / 2.0 ** (f[2] - ref_len)
    d2 = np.diff(raw, 2)
    d2 = d2[np.isfinite(d2)]
    return float(np.std(d2)) if len(d2) > 10 else float("inf")


def grow_lsb(g, best, ref, rates, active, counters, nb, log, gfull=None):
    """Extend the field LSB-ward. An extra bit is accepted when it
    (a) makes the decode finer/smoother (2nd-difference jitter drops), or
    (b) for noisy signals whose LSBs dither: continues the flip-rate cascade
        without hurting R^2 or adding jitter beyond 10%."""
    gfull = gfull or g
    cur = best
    lags = [cur["lag"]]
    L0 = best["length"]
    while True:
        o, s, L, sg = cur["order"], cur["start"], cur["length"], cur["signed"]
        cur_pos = cl.field_bits(o, s, L, nb)
        cur_lsb = cur_pos[-1]
        options = [(o, s - 1, L + 1, sg) if o == "little" else (o, s, L + 1, sg)]
        # a field inside one byte is both Intel and Motorola: at the byte's bit 0
        # the two conventions continue into different bytes - try both.
        if cur_pos[0] // 8 == cur_lsb // 8:
            alt = ("big", cur_pos[0], L + 1, sg) if o == "little" else ("little", cur_lsb - 1, L + 1, sg)
            if alt not in options:
                options.append(alt)
        accepted, reasons = [], []
        for nxt in options:
            pos = cl.field_bits(nxt[0], nxt[1], nxt[2], nb)
            if pos is None:
                continue
            new_bit = pos[-1]
            if not active[new_bit]:
                reasons.append(f"bit {new_bit} constant (sub-resolution / field LSB)")
                continue
            if new_bit in counters:
                reasons.append(f"bit {new_bit} is a counter bit")
                continue
            cand = score_field(g, nxt, ref, lags)
            if cand is None or cand["r2"] < cur["r2"] - 0.003 or cand["wrap"] > cur["wrap"] + 0.002:
                reasons.append(f"bit {new_bit}: R2/wrap got worse")
                continue
            j_cur = hf_jitter(gfull, (o, s, L, sg), L0)
            j_new = hf_jitter(gfull, nxt, L0)
            rc, rn = rates[cur_lsb], rates[new_bit]
            cascade = (0.7 * rc <= rn <= max(4.0 * rc, 0.02)) or (rc >= 0.35 and rn >= 0.35)
            if j_new <= 0.85 * j_cur or (cascade and j_new <= 1.1 * j_cur):
                accepted.append(cand)
            else:
                reasons.append(f"bit {new_bit}: not finer (jitter {j_cur:.3g} -> {j_new:.3g}) and flip rate "
                               f"{rc:.3f} -> {rn:.3f} breaks the cascade -> another field")
        if not accepted:
            log.append("stop: " + "; ".join(reasons) if reasons else "stop: payload edge")
            break
        cur = max(accepted, key=lambda c: c["r2"])
    return cur


def align_msb(f, active, bits_const_zero, nb):
    """Absorb constant-zero bits above an unsigned numeric field's MSB up to a
    byte boundary. Short fields (flags, small enums) are left as they are."""
    if f["signed"] or f["length"] < 6:
        return f, 0
    o, s, L = f["order"], f["start"], f["length"]
    added = 0
    while True:
        if o == "little":
            if (s + L) % 8 == 0:
                break
            nxt = (o, s, L + 1)
        else:
            if s % 8 == 7:
                break
            nxt = (o, s + 1, L + 1)
        pos = cl.field_bits(nxt[0], nxt[1], nxt[2], nb)
        if pos is None or active[pos[0]] or not bits_const_zero[pos[0]]:
            break
        o, s, L = nxt
        added += 1
    g = dict(f)
    g.update(order=o, start=s, length=L)
    return g, added


def plot_grid(results, nb, max_len, winner, path, title):
    plt = cl.mpl()
    fig, axes = plt.subplots(1, 2, figsize=(13, 4.2), sharey=True)
    for ax, order in zip(axes, ("little", "big")):
        M = np.full((max_len, nb), np.nan)
        for (o, s, L, _), sc in results.items():
            if o == order and L <= max_len:
                M[L - 1, s] = max(np.nan_to_num(M[L - 1, s], nan=-9), sc)
        im = ax.imshow(np.clip(M, 0, 1), origin="lower", aspect="auto", cmap="magma", vmin=0, vmax=1,
                       extent=(-0.5, nb - 0.5, 0.5, max_len + 0.5), interpolation="nearest")
        if winner["order"] == order:
            ax.plot(winner["start"], winner["length"], "s", mfc="none", mec="#38c172", ms=11, mew=2)
        ax.set_title(f"{order}-endian ({'Intel' if order == 'little' else 'Motorola'})")
        ax.set_xlabel("start bit (DBC convention)")
        ax.grid(False)
    axes[0].set_ylabel("length [bits]")
    fig.colorbar(im, ax=axes, fraction=0.02, pad=0.01, label="score (R² − wrap penalty)")
    fig.suptitle(title)
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trace", required=True)
    ap.add_argument("--sidecar", required=True)
    ap.add_argument("--id", required=True, help="CAN ID (hex)")
    ap.add_argument("--lag", type=float, default=0.0, help="seed lag (from correlate)")
    ap.add_argument("--lag-refine", type=float, default=0.3, help="refine lag within +/- this")
    ap.add_argument("--max-lag", type=float, default=None, help="shortcut: --lag 0 --lag-refine X")
    ap.add_argument("--min-len", type=int, default=1)
    ap.add_argument("--max-len", type=int, default=24)
    ap.add_argument("--ref-window", type=float, default=None)
    ap.add_argument("--tie", type=float, default=0.01, help="near-tie tolerance for parsimony")
    ap.add_argument("--no-grow", action="store_true", help="disable LSB growth")
    ap.add_argument("--no-msb-align", action="store_true", help="don't absorb constant-zero MSB bits")
    ap.add_argument("--max-frames", type=int, default=4000)
    ap.add_argument("--name", default="signal")
    ap.add_argument("--unit", default="")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--plots-dir", default=None)
    ap.add_argument("--no-plots", action="store_true")
    a = ap.parse_args()
    if a.max_lag is not None:
        a.lag, a.lag_refine = 0.0, a.max_lag

    cid = int(a.id, 16)
    tr = cl.load_trace(a.trace)
    groups = cl.group_by_id(tr)
    if cid not in groups:
        cl.die(f"ID {cl.fmt_id(cid)} not in trace")
    ref = cl.Reference(cl.load_sidecar(a.sidecar), window=a.ref_window)
    t0, t1 = ref.span
    gfull = groups[cid]
    m = (gfull.t >= t0 - 2) & (gfull.t <= t1 + 2)
    gfull = cl.IdGroup(gfull.can_id, gfull.ext, gfull.t[m], gfull.payload[m], gfull.bits[m])
    if gfull.n < 20:
        cl.die("too few frames of this ID overlap the reference")
    nb = gfull.length * 8
    rates = cl.bit_flip_rates(gfull)
    active = rates > 0
    const_zero = (gfull.bits.max(axis=0) == 0)
    counters = cl.counter_bits(gfull)
    g = gfull.subsample(a.max_frames)

    fields = enumerate_fields(nb, active, counters, a.min_len, min(a.max_len, nb))
    if not fields:
        cl.die("no active bits in this ID")
    y = ref(g.t, a.lag)
    ym = np.isfinite(y)
    bulk, _ = bulk_scores(g, fields, ym, y)
    grid = {f: float(s) for f, s in zip(fields, bulk)}
    order_idx = np.argsort(-bulk)[:200]
    lags = cl.lag_grid(a.lag, a.lag_refine)
    refined = [r for r in (score_field(g, fields[i], ref, lags) for i in order_idx) if r]
    refined.sort(key=lambda r: -r["score"])
    if not refined:
        cl.die("nothing could be scored (reference does not overlap?)")

    best = refined[0]
    near = [r for r in refined if r["score"] >= best["score"] - a.tie]
    near.sort(key=lambda r: (r["length"], r["signed"], -r["score"]))
    pick = near[0]
    why = [f"best score {best['score']:.4f} ({best['order']} {best['start']}|{best['length']}); "
           f"{len(near)} field(s) within {a.tie} -> parsimony keeps the shortest"]

    log: list[str] = []
    if not a.no_grow:
        grown = grow_lsb(g, pick, ref, rates, active, counters, nb, log, gfull)
        if grown["length"] != pick["length"]:
            why.append(f"LSB growth {pick['start']}|{pick['length']} -> {grown['start']}|{grown['length']} "
                       f"(R2 {pick['r2']:.4f} -> {grown['r2']:.4f})")
        pick = grown
    if not a.no_msb_align:
        aligned, added = align_msb(pick, active, const_zero, nb)
        if added:
            why.append(f"absorbed {added} constant-zero bit(s) above the MSB -> {aligned['start']}|{aligned['length']} "
                       "(decode unchanged; the high range just wasn't exercised)")
            pick = aligned
    final = score_field(g, (pick["order"], pick["start"], pick["length"], pick["signed"]), ref, lags) or pick

    # fit for the report
    raw = masked_raw(gfull, (final["order"], final["start"], final["length"], final["signed"]))
    yy = ref(gfull.t, final["lag"])
    scale, offset, r2fit, _ = cl.robust_fit(raw, yy)

    print(f"bitsearch {cl.fmt_id(cid)}: {gfull.n} frames, {gfull.length} bytes, {int(active.sum())} active bits, "
          f"{len(fields)} fields scored, lag {lags[0]:+.2f}..{lags[-1]:+.2f}s\n")
    print(f"{'#':>2} {'order':>6} {'start|len':>9} {'sgn':>3} {'R2':>7} {'rho':>6} {'wrap':>6} {'lag':>6}")
    for i, r in enumerate(refined[:a.top], 1):
        print(f"{i:2d} {r['order']:>6} {r['start']:>5}|{r['length']:<3} {'s' if r['signed'] else 'u':>3} "
              f"{r['r2']:7.4f} {r['rho']:6.3f} {r['wrap']:6.4f} {r['lag']:+6.2f}")
    print()
    for w in why:
        print(f"  - {w}")
    for l in log:
        print(f"    growth: {l}")
    if final.get("masked"):
        print(f"  - masked {final['masked']} frame(s) holding the all-ones code "
              f"0x{(1 << final['length']) - 1:X} ('not available' sentinel) before scoring")
    lsb = cl.lsb_of(final["order"], final["start"], final["length"])
    if lsb % 8 and not active[lsb - 1] if lsb > 0 else False:
        print(f"  - note: bits below the LSB are constant (sub-resolution)")
    print(f"\nDecision: {cl.fmt_id(cid)} {final['order']}-endian start {final['start']} length {final['length']} "
          f"{'signed' if final['signed'] else 'unsigned'}  R2={final['r2']:.4f}  lag={final['lag']:+.2f}s  "
          f"fit: phys = {scale:.6g} * raw + {offset:.6g}")
    if final["r2"] < 0.9:
        print("[!] weak fit - this ID may not carry the signal; try the next correlate candidate.")

    cmd = (f"build_dbc.py --trace {a.trace} --sidecar {a.sidecar} --id {cl.fmt_id(cid)} "
           f"--order {final['order']} --start-bit {final['start']} --length-bits {final['length']}"
           f"{' --signed' if final['signed'] else ''} --lag {final['lag']:g} --name {a.name}"
           f"{' --unit ' + repr(a.unit) if a.unit else ''}"
           f"{' --ref-window %g' % a.ref_window if a.ref_window else ''} --out decoding-output/<app>/<signal>/<signal>.dbc")
    print(f"\nnext: {cmd}")
    out = f"temp-output/bitsearch_{cl.fmt_id(cid)}_{Path(a.sidecar).stem}.json"
    cl.save_json(out, {"id": cl.fmt_id(cid), "decision": final, "scale": scale, "offset": offset,
                       "why": why, "growth_log": log, "top": refined[:30]})
    print(f"bitsearch JSON: {out}")
    if not a.no_plots:
        p = cl.plots_dir(a.plots_dir) / "3-bitsearch-grid.png"
        plot_grid(grid, nb, min(a.max_len, nb), final, p,
                  f"{cl.fmt_id(cid)}: every start-bit × length scored (winner boxed)")
        print(f"plot: {p}")


if __name__ == "__main__":
    main()
