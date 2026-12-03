"""Merge the per-signal DBCs of one application into a single DBC.

Scans decoding-output/<app>/*/*.dbc (one level down, so the combined file at
the app root is never fed back in). Signals sharing a frame ID go into one
message; a signal with the same name replaces the earlier one (re-running is
idempotent). Overlapping bit ranges inside one message are warned about.

  python combine_dbc.py --app my-car            # -> decoding-output/my-car/my-car.dbc
  python combine_dbc.py --app-dir path/to/app --out combined.dbc
"""
from __future__ import annotations

import argparse
from pathlib import Path

import canlib as cl


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--app")
    ap.add_argument("--base", default="decoding-output")
    ap.add_argument("--app-dir")
    ap.add_argument("--inputs", nargs="*")
    ap.add_argument("--out")
    a = ap.parse_args()
    if not (a.app or a.app_dir):
        cl.die("give --app or --app-dir")
    app_dir = Path(a.app_dir) if a.app_dir else Path(a.base) / a.app
    app = a.app or app_dir.name
    inputs = [app_dir / p for p in a.inputs] if a.inputs else sorted(app_dir.glob("*/*.dbc"))
    if not inputs:
        cl.die(f"no DBCs found under {app_dir}/*/")

    import cantools
    merged: dict[int, cl.MsgDef] = {}
    for p in inputs:
        for m in cl.dbc_from_cantools(cantools.database.load_file(str(p), strict=False)):
            tgt = merged.setdefault(m.can_id, cl.MsgDef(m.can_id, m.ext, m.name, m.length, []))
            tgt.length = max(tgt.length, m.length)
            for s in m.signals:
                tgt.signals = [x for x in tgt.signals if x.name != s.name] + [s]
        print(f"  + {p}")

    for m in merged.values():
        used, keep = {}, []
        for s in m.signals:
            bits = cl.field_bits(s.order, s.start, s.length, m.length * 8) or []
            clash = next((b for b in bits if b in used), None)
            if clash is not None:
                print(f"  [!] {cl.fmt_id(m.can_id)}: {s.name} overlaps {used[clash]} at bit {clash} - "
                      f"SKIPPED (a DBC can't hold overlapping signals; delete the wrong one and re-run)")
                continue
            used.update({b: s.name for b in bits})
            keep.append(s)
        m.signals = keep
    out = a.out or str(app_dir / f"{app}.dbc")
    cl.write_dbc(out, list(merged.values()))
    cantools.database.load_file(out)
    print(f"\nwrote {out}")
    for m in sorted(merged.values(), key=lambda m: m.can_id):
        print(f"  {cl.fmt_id(m.can_id)} {m.name}: {', '.join(s.name for s in m.signals)}")


if __name__ == "__main__":
    main()
