"""Decode a reference signal out of a recorded log with a DBC you trust.

Typical use: the log contains OBD2 responses (or GPS-to-CAN frames, or any
sensor with a known DBC). Decode that signal into a sidecar; it becomes the
'ground truth' the proprietary bus is searched against.

  # list what the DBC can decode in this log
  python decode_reference.py --trace log.csv --dbc assets/obd2-mode01.dbc
  # decode one signal into a sidecar (+ plot)
  python decode_reference.py --trace log.csv --dbc assets/obd2-mode01.dbc \
      --signal speed --out temp-output/sidecar_speed_ref.csv --png .../0-decode-reference.png

Signal matching is case-insensitive: an exact name wins, otherwise a substring;
if several match, the one with the most samples is used (and reported).
Prints the --exclude-ids to pass to later steps so the search can't just
rediscover the reference frame itself.
"""
from __future__ import annotations

import argparse
from collections import defaultdict

import numpy as np

import canlib as cl


def decode_all(tr: cl.Trace, db):
    known = {m.frame_id for m in db.messages}
    series = defaultdict(lambda: ([], []))   # (msg, sig) -> (t, v)
    src = defaultdict(set)
    for t, cid, ext, data in zip(tr.t, tr.id, tr.ext, tr.data):
        fid = int(cid)
        if fid not in known:
            continue
        msg = db.get_message_by_frame_id(fid)
        try:
            dec = msg.decode(data, decode_choices=False, allow_truncated=True)
        except Exception:
            continue
        for k, v in dec.items():
            sig = msg.get_signal_by_name(k)
            if sig.is_multiplexer or k.lower() in ("length", "service"):
                continue
            try:
                v = float(v)
            except (TypeError, ValueError):
                continue
            ts, vs = series[(msg.name, k)]
            ts.append(float(t))
            vs.append(v)
            src[(msg.name, k)].add(fid)
    return series, src


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trace", required=True)
    ap.add_argument("--dbc", required=True)
    ap.add_argument("--signal", help="signal to export (case-insensitive exact or substring)")
    ap.add_argument("--label", default=None, help="label written in the sidecar (default: signal name)")
    ap.add_argument("--out", default=None, help="sidecar path (default temp-output/sidecar_<label>.csv)")
    ap.add_argument("--png", default=None, help="write a reference plot here")
    a = ap.parse_args()

    import cantools
    db = cantools.database.load_file(a.dbc, strict=False)
    tr = cl.load_trace(a.trace)
    series, src = decode_all(tr, db)
    if not series:
        cl.die("no frame in the log matches a message in the DBC (check the IDs / pick another DBC)")

    if not a.signal:
        print(f"Decodable signals in {a.trace} (via {a.dbc}):")
        for (m, s), (ts, vs) in sorted(series.items(), key=lambda kv: -len(kv[1][0])):
            v = np.array(vs)
            print(f"  {m}.{s:<28} n={len(ts):6d}  range {v.min():.4g} .. {v.max():.4g}  "
                  f"ids {','.join(cl.fmt_id(i) for i in sorted(src[(m, s)]))}")
        print("\nRe-run with --signal <name> to export one as a reference sidecar.")
        return

    q = a.signal.lower()
    exact = [k for k in series if k[1].lower() == q]
    cands = exact or [k for k in series if q in k[1].lower()]
    if not cands:
        cl.die(f"no signal matches '{a.signal}'. Run without --signal to list them.")
    cands.sort(key=lambda k: -len(series[k][0]))
    if len(cands) > 1:
        n0, n1 = len(series[cands[0]][0]), len(series[cands[1]][0])
        if n0 < 3 * n1 and not exact:
            cl.die("ambiguous signal; candidates: " + ", ".join(f"{m}.{s}" for m, s in cands))
        print(f"note: '{a.signal}' matched {len(cands)} signals; using {cands[0][0]}.{cands[0][1]} (most samples)")
    key = cands[0]
    ts, vs = series[key]
    label = a.label or cl.safe_ident(key[1]).lower()
    out = a.out or f"temp-output/sidecar_{label}.csv"
    cl.write_sidecar(out, [(t, "value", label, v) for t, v in zip(ts, vs)])
    sig = db.get_message_by_name(key[0]).get_signal_by_name(key[1])
    unit = sig.unit or ""

    ids = set(src[key])
    if any(0x7E8 <= i <= 0x7EF for i in ids):   # OBD2: also hide the request IDs
        ids |= {0x7DF} | set(range(0x7E0, 0x7E8))
    v = np.array(vs)
    dt = np.diff(ts)
    print(f"reference: {key[0]}.{key[1]} [{unit}]  n={len(ts)}  {v.min():.4g}..{v.max():.4g}  "
          f"median period {np.median(dt)*1000:.0f} ms  span {ts[-1]-ts[0]:.1f} s")
    print(f"wrote {out}")
    print(f"--exclude-ids {','.join(cl.fmt_id(i) for i in sorted(ids))}")

    if a.png:
        plt = cl.mpl()
        fig, ax = plt.subplots(figsize=(10, 3.2))
        ax.plot(np.array(ts) - ts[0], v, lw=1, color="#2f6fb0")
        ax.set_xlabel("time [s]")
        ax.set_ylabel(f"{key[1]} [{unit}]")
        ax.set_title(f"Reference: {key[0]}.{key[1]} decoded from the log")
        fig.tight_layout()
        from pathlib import Path
        Path(a.png).parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(a.png)
        print(f"plot: {a.png}")


if __name__ == "__main__":
    main()
