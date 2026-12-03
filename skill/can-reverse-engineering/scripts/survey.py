"""Survey a CAN trace: what is on the bus, and which bits move?

Per ID: frame count, cycle time, payload length, latest payload, per-bit flip
rate, rolling counters, checksum-like bytes and constant bytes. Writes a JSON
summary and a bit-activity heatmap (ID x bit).

With --baseline <older survey JSON> it also prints which IDs/bits became
active compared with a calm baseline: the target usually shows up there.

  python survey.py --trace log.csv [--exclude-ids 0x7DF,0x7E8] \
      [--baseline temp-output/survey_baseline.json] [--plots-dir DIR] [--suffix steady]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

import canlib as cl


def ranges(bits: list[int]) -> str:
    out, s = [], None
    for i, b in enumerate(bits):
        if s is None:
            s = b
        if i == len(bits) - 1 or bits[i + 1] != b + 1:
            out.append(f"{s}-{b}" if b != s else f"{s}")
            s = None
    return ",".join(out)


def byte_entropy(col: np.ndarray) -> float:
    _, cnt = np.unique(col, return_counts=True)
    p = cnt / cnt.sum()
    return float(-(p * np.log2(p)).sum())


def checksum_like(g: cl.IdGroup, rates: np.ndarray, counters: set[int]) -> list[int]:
    out = []
    for b in range(g.length):
        bits = range(b * 8, b * 8 + 8)
        if any(x in counters for x in bits):
            continue
        r = rates[b * 8:b * 8 + 8]
        if g.n > 50 and (r > 0.3).all() and byte_entropy(g.payload[:, b]) > min(6.5, np.log2(g.n) - 1):
            out.append(b)
    return out


def survey(tr: cl.Trace, exclude: set[int]):
    groups = cl.group_by_id(tr, exclude, min_frames=2)
    rows = []
    for cid, g in sorted(groups.items()):
        rates = cl.bit_flip_rates(g)
        ctr = cl.counter_bits(g)
        cks = checksum_like(g, rates, ctr)
        period = float(np.median(np.diff(g.t))) if g.n > 1 else float("nan")
        const_bytes = [b for b in range(g.length) if np.ptp(g.payload[:, b]) == 0]
        active = [int(i) for i in np.flatnonzero(rates > 0)]
        rows.append({
            "id": cl.fmt_id(cid), "id_int": cid, "count": g.n, "period_ms": round(period * 1000, 2),
            "length": g.length, "last": g.payload[-1].tobytes().hex().upper(),
            "active_bits": active, "n_active_bits": len(active),
            "flip_rates": [round(float(x), 4) for x in rates],
            "counter_bits": sorted(ctr), "checksum_bytes": cks, "constant_bytes": const_bytes,
        })
    return rows


def plot_heatmap(rows, path, title):
    plt = cl.mpl()
    if not rows:
        return
    nb = max(r["length"] for r in rows) * 8
    M = np.full((len(rows), nb), np.nan)
    for i, r in enumerate(rows):
        fr = r["flip_rates"]
        M[i, :len(fr)] = fr
    fig, ax = plt.subplots(figsize=(min(16, 2 + nb * 0.18), 1.5 + 0.28 * len(rows)))
    show = np.where(np.isnan(M), np.nan, np.log10(np.clip(M, 1e-4, 1)))
    im = ax.imshow(show, aspect="auto", cmap="viridis", vmin=-4, vmax=0, interpolation="nearest")
    ax.set_yticks(range(len(rows)))
    ax.set_yticklabels([f'{r["id"]}  {r["period_ms"]:.0f}ms' for r in rows], fontsize=7)
    ax.set_xticks(range(0, nb, 8))
    ax.set_xticklabels([f"B{b}" for b in range(nb // 8)], fontsize=7)
    for x in range(8, nb, 8):
        ax.axvline(x - 0.5, color="white", lw=0.6)
    for i, r in enumerate(rows):
        for b in r["counter_bits"]:
            ax.text(b, i, "c", ha="center", va="center", fontsize=6, color="red")
        for B in r["checksum_bytes"]:
            ax.text(B * 8 + 3.5, i, "checksum?", ha="center", va="center", fontsize=6, color="orange")
    ax.grid(False)
    ax.set_title(title + "  (colour = log10 bit flip-rate, c = counter)")
    fig.colorbar(im, ax=ax, fraction=0.02, pad=0.01)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trace", required=True)
    ap.add_argument("--exclude-ids", default="")
    ap.add_argument("--baseline", help="survey JSON of a calm/baseline trace to diff against")
    ap.add_argument("--out", help="survey JSON path (default temp-output/survey_<trace stem>.json)")
    ap.add_argument("--plots-dir", default=None)
    ap.add_argument("--suffix", default="", help="appended to the plot name, e.g. steady / sweep")
    ap.add_argument("--no-plots", action="store_true")
    a = ap.parse_args()

    tr = cl.load_trace(a.trace)
    rows = survey(tr, cl.parse_ids(a.exclude_ids))
    dur = tr.t[-1] - tr.t[0] if len(tr) else 0
    print(f"{a.trace}: {len(tr)} frames over {dur:.1f} s\n")
    print(f"{'ID':>10} {'count':>7} {'period':>8} {'len':>3}  {'active':>6}  notes")
    for r in rows:
        notes = []
        if r["counter_bits"]:
            notes.append(f"counter bits {ranges(r['counter_bits'])}")
        if r["checksum_bytes"]:
            notes.append(f"checksum-like byte(s) {r['checksum_bytes']}")
        if r["n_active_bits"] == 0:
            notes.append("static")
        print(f"{r['id']:>10} {r['count']:7d} {r['period_ms']:7.1f}ms {r['length']:3d}  "
              f"{r['n_active_bits']:6d}  {'; '.join(notes)}")

    static = [r["id"] for r in rows if r["n_active_bits"] == 0]
    if static:
        print(f"\nstatic IDs ({len(static)}): {', '.join(static)}  "
              "(static in THIS trace only; a parked target looks static too)")

    if a.baseline:
        base = {r["id"]: r for r in json.loads(Path(a.baseline).read_text())["ids"]}
        print("\nDelta vs baseline (bits active now but not before):")
        any_delta = False
        for r in rows:
            before = set(base.get(r["id"], {}).get("active_bits", []))
            new = sorted(set(r["active_bits"]) - before)
            if r["id"] not in base:
                print(f"  {r['id']}: NEW ID")
                any_delta = True
            elif new:
                print(f"  {r['id']}: newly active bits {new}")
                any_delta = True
        if not any_delta:
            print("  (none)")

    out = a.out or f"temp-output/survey_{Path(a.trace).stem}.json"
    cl.save_json(out, {"trace": a.trace, "frames": len(tr), "duration_s": dur, "ids": rows})
    print(f"\nsurvey JSON: {out}")
    if not a.no_plots:
        name = "1-survey-bus-activity" + (f"-{a.suffix}" if a.suffix else "") + ".png"
        p = cl.plots_dir(a.plots_dir) / name
        plot_heatmap(rows, p, f"Bus bit activity - {Path(a.trace).name}")
        print(f"plot: {p}")
    print(f"== {len(rows)} unique IDs surveyed ==")


if __name__ == "__main__":
    main()
