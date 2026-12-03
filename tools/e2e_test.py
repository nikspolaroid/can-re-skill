"""End-to-end regression test: generate synthetic logs, run the full pipeline,
assert that every ground-truth signal is recovered and verified.

  .venv/bin/python tools/e2e_test.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skill/can-reverse-engineering/scripts"
OBD = ROOT / "skill/can-reverse-engineering/assets/obd2-mode01.dbc"
PY = sys.executable
sys.path.insert(0, str(SCRIPTS))


def run(script, *args, ok=(0,)):
    p = subprocess.run([PY, str(SCRIPTS / script), *map(str, args)], capture_output=True, text=True)
    if p.returncode not in ok:
        print(p.stdout, p.stderr)
        raise SystemExit(f"{script} failed ({p.returncode})")
    return p.stdout


def bitsearch(log, sidecar, cid, extra=()):
    run("bitsearch.py", "--trace", log, "--sidecar", sidecar, "--id", cid, "--no-plots", *extra)
    return json.loads(Path(f"temp-output/bitsearch_{cid}_{Path(sidecar).stem}.json").read_text())["decision"]


def main():
    fails = []

    def check(name, cond, detail=""):
        print(f"  [{'ok' if cond else 'FAIL'}] {name} {detail}")
        if not cond:
            fails.append(name)

    with tempfile.TemporaryDirectory() as d:
        import os
        os.chdir(d)
        print(f"workdir {d}")
        subprocess.run([PY, str(ROOT / "tools/make_synthetic.py"), "--out", "a.csv", "--seed", "1"], check=True,
                       capture_output=True)
        subprocess.run([PY, str(ROOT / "tools/make_synthetic.py"), "--out", "b.csv", "--seed", "7",
                        "--duration", "240"], check=True, capture_output=True)
        print(run(SCRIPTS / "canlib.py" if False else "canlib.py", "--selftest").strip())
        ex = "0x7DF,0x7E0,0x7E8"
        for log in ("a", "b"):
            run("decode_reference.py", "--trace", f"{log}.csv", "--dbc", OBD, "--signal", "VehicleSpeed",
                "--label", f"speed_{log}")
            run("decode_reference.py", "--trace", f"{log}.csv", "--dbc", OBD, "--signal", "EngineRPM",
                "--label", f"rpm_{log}")
        out = run("correlate.py", "--trace", "a.csv", "--sidecar", "temp-output/sidecar_speed_a.csv",
                  "--exclude-ids", ex, "--no-plots")
        check("correlate ranks a wheel-speed field first", "0x1A0" in out.split("Shortlist")[1].splitlines()[1])

        expect = [("speed", "0x1A0", ("little", 0, 16, False), 0.01),
                  ("speed", "0x3E9", ("little", 1, 13, False), 0.015625),
                  ("rpm", "0x0C9", ("big", 15, 16, False), 0.25)]
        for ref, cid, geom, scale in expect:
            dec = bitsearch("a.csv", f"temp-output/sidecar_{ref}_a.csv", cid)
            got = (dec["order"], dec["start"], dec["length"], dec["signed"])
            check(f"bitsearch {cid}", got == geom, f"got {got}, want {geom}")
            dbc = f"decoding-output/synth/{ref}-{cid}/{ref}-{cid}.dbc"
            bout = run("build_dbc.py", "--trace", "a.csv", "--sidecar", f"temp-output/sidecar_{ref}_a.csv",
                       "--id", cid, "--order", geom[0], "--start-bit", geom[1], "--length-bits", geom[2],
                       "--lag", dec["lag"], "--name", f"{ref}_{cid}", "--out", dbc, "--no-plots")
            check(f"build_dbc {cid} scale", f"= {scale:g} * raw + 0 " in bout,
                  [l for l in bout.splitlines() if "final:" in l][0].strip())
            # verify on the OTHER log (identify on one recording, verify on another)
            vout = run("verify.py", "--trace", "b.csv", "--dbc", dbc, "--sidecar",
                       f"temp-output/sidecar_{ref}_b.csv", ok=(0, 2))
            check(f"verify {cid} on second log", "RESULT: PASS" in vout)

        # wrong field must NOT pass
        run("build_dbc.py", "--trace", "a.csv", "--sidecar", "temp-output/sidecar_speed_a.csv", "--id", "0x1A0",
            "--order", "big", "--start-bit", "7", "--length-bits", "16", "--name", "wrong", "--no-round",
            "--no-anchor", "--out", "decoding-output/synth/wrong/wrong.dbc", "--no-plots")
        vout = run("verify.py", "--trace", "b.csv", "--dbc", "decoding-output/synth/wrong/wrong.dbc",
                   "--sidecar", "temp-output/sidecar_speed_b.csv", ok=(0, 2))
        check("verify rejects a byte-swapped field", "UNCONFIRMED" in vout)

        # discrete state with a holds-style reference (anchors + window), as a human would log it
        import numpy as np
        import canlib as cl
        g = cl.group_by_id(cl.load_trace("a.csv"))[0x420]
        state = cl.extract(g, "little", 3, 1)
        rows = []
        rng = np.random.default_rng(0)
        for t0 in np.arange(g.t[0] + 5, g.t[-1] - 5, 9.0):
            k = np.searchsorted(g.t, t0 + rng.uniform(0, 1))
            rows.append((g.t[k], "anchor", "door", float(state[k])))
        cl.write_sidecar("temp-output/sidecar_door.csv", rows)
        dec = bitsearch("a.csv", "temp-output/sidecar_door.csv", "0x420", ("--ref-window", "1.5"))
        got = (dec["order"], dec["start"], dec["length"])
        check("bitsearch door lock (holds reference)", got == ("little", 3, 1), f"got {got}")

        out = run("combine_dbc.py", "--app", "synth")
        check("combine_dbc skips the overlapping wrong field", "SKIPPED" in out)
        import shutil
        shutil.rmtree("decoding-output/synth/wrong")
        out = run("combine_dbc.py", "--app", "synth")
        check("combine_dbc merges all signals", out.count("0x") >= 3 and "SKIPPED" not in out)

    print("\nE2E:", "ALL PASS" if not fails else f"{len(fails)} FAILURE(S): {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
