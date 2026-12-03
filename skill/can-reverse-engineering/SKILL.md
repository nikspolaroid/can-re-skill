---
name: can-reverse-engineering
description: >
  Reverse engineer an unknown CAN bus signal into a DBC: find which CAN ID and
  bits carry a real-world value (vehicle speed, RPM, coolant temp, SoC, door
  lock, gear, a sensor reading...), work out start bit, length, Intel/Motorola
  byte order, sign, scale and offset, and verify the result. Hardware-agnostic
  (any python-can adapter: socketcan, PCAN, Kvaser, slcan/CANable, candleLight,
  CSS CANsub, ...). Works OFFLINE on an existing log (webCAN CSV, candump log, or
  generic CSV) using a decodable reference such as OBD2 PIDs or any signal you
  already have a DBC for, or LIVE with a human-entered reference. Use when the
  user asks to "reverse engineer / decode / find the CAN ID for <signal>",
  "which message carries RPM in this log", "build a DBC from this log", or to
  merge decoded signals into one DBC. Plain (non-multiplexed) target signals.
---

# CAN reverse engineering

A deterministic chain of scripts replaces "stare at a CAN sniffer until a byte
moves with the speedometer":

```
reference -> survey -> correlate -> bitsearch -> build_dbc -> verify -> combine_dbc
(truth)      (map)     (which ID)   (which bits)  (scale/off) (GATE)    (one DBC)
```

## How to run the scripts

All scripts live in `scripts/` next to this file. Run them through the
launcher, which uses the project's virtualenv:

```
<skill-dir>/scripts/run.sh <script>.py [args]
```

`<skill-dir>` is the directory containing this SKILL.md (use the absolute
path). Run every command **from the user's working directory**: inputs are
read relative to it and outputs go to `./temp-output/` (scratch) and
`./decoding-output/` (deliverables) there - never inside the skill folder.
If `run.sh` reports a missing venv, show the user the one-time setup command it
prints and stop. Every script has `--help`.

## Step 0 - set up the exercise

1. **Find the input.** If the user names a log, glob for it in the working
   directory (then subfolders) before asking. Never paste a log into the
   conversation - only pass its path to the scripts.
2. **Names.** Agree `<app>` (system under test, e.g. `golf-mk7`) and `<signal>`
   (e.g. `vehicle-speed`) in kebab-case. Deliverables go to
   `decoding-output/<app>/<signal>/`; pass
   `--plots-dir decoding-output/<app>/<signal>/analysis-plots` to each step.
3. **Classify the signal** (drives the reference you need):
   - *continuous* (speed, RPM, temp, SoC) - usually 8-16 bits, needs scale+offset
   - *discrete* (lock, gear, wiper) - usually 1-4 bits, scale 1 offset 0
4. **Pick the reference source** - the "truth" to correlate against:
   - **A. Offline / decodable (best).** The log already contains something you
     can decode with a trusted DBC: OBD2 responses (bundled
     `assets/obd2-mode01.dbc`: speed, RPM, coolant, throttle, load, MAF...), a
     GPS-to-CAN module, any sensor whose DBC the user has. Machine-precise, ~0 lag.
   - **B. Live / human.** No decodable reference: record with `capture.py` while
     the user logs what they see with `annotate.py` (sweep = find the field,
     holds = calibrate). Needs hardware.
   - **C. External.** Any time series the user can export (dashboard video OCR,
     a GPS app, a data logger): convert it to a sidecar CSV `epoch;kind;label;value`
     with `kind=value` and epoch timestamps on the same clock as the CAN log.

## Offline workflow (reference decoded from the log)

```
run.sh decode_reference.py --trace LOG --dbc <skill-dir>/assets/obd2-mode01.dbc
run.sh decode_reference.py --trace LOG --dbc <dbc> --signal speed --label speed_ref \
    --png decoding-output/<app>/<signal>/analysis-plots/0-decode-reference.png
```
The first call lists decodable signals; the second writes
`temp-output/sidecar_speed_ref.csv` and prints `--exclude-ids ...`. **Pass those
exclude-ids to survey and correlate** so the search can't rediscover the
reference frame itself. Show the user the reference plot to confirm it looks sane.

```
run.sh survey.py    --trace LOG --exclude-ids <ids> --plots-dir <plots>
run.sh correlate.py --trace LOG --sidecar temp-output/sidecar_speed_ref.csv --exclude-ids <ids> --plots-dir <plots>
run.sh bitsearch.py --trace LOG --sidecar temp-output/sidecar_speed_ref.csv --id <ID> --lag <lag> \
    --name <signal_snake> --unit km/h --plots-dir <plots>
run.sh build_dbc.py <the command bitsearch prints> --out decoding-output/<app>/<signal>/<signal>.dbc
run.sh verify.py    --trace LOG --dbc decoding-output/<app>/<signal>/<signal>.dbc \
    --sidecar temp-output/sidecar_speed_ref.csv --png decoding-output/<app>/<signal>/<signal>.png
```

## Live workflow (adapter + human reference)

Safety first: on a vehicle, keep the adapter **listen-only** where the driver
supports it (`--opt listen_only=true` or the adapter's equivalent) - other ECUs
ACK the frames. Only a single node on a bench needs the adapter to ACK. These
scripts never transmit. Never ask the user to operate a moving vehicle while
interacting with the laptop - a passenger types, or use offline workflow A.

1. Bit-rate: `run.sh capture.py --interface <if> --channel <ch> --probe`
2. Baseline (signal NOT exercised): `capture.py ... --duration 15 --label baseline`,
   then `survey.py --trace temp-output/trace_baseline.csv --suffix steady`.
   This maps bus structure (IDs, rates, counters). The target looks static here
   - do not draw conclusions about it from this scan.
3. **Sweep run** (find the field): start `capture.py ... --duration 90 --label sweep`
   and, in a second terminal, `annotate.py --mode sweep --label sweep`. The user
   moves the signal through its whole range and keeps typing the current value.
   Then `survey.py --trace temp-output/trace_sweep.csv --suffix sweep --baseline
   temp-output/survey_trace_baseline.json` - the delta shows what woke up.
4. correlate + bitsearch on the **sweep** run, *without* `--ref-window`.
5. **Holds run** (calibrate): `capture.py ... --label holds` + `annotate.py --mode
   holds --label holds`. The user settles at a known value, THEN types it, and
   holds it for ~2 s; repeat for 3+ values. Run `build_dbc.py` and `verify.py` on
   this run **with** `--ref-window 2` (only the held windows are scored).
   Discrete states need only a holds run (bitsearch with `--ref-window`).

## Reading the results (what each step decides)

- **survey** - per-ID period/length/active bits, rolling counters, checksum-like
  bytes, static IDs. Read the ID count from the final `== N unique IDs ==` line or
  the JSON, never from a truncated tail.
- **correlate** - shortlist of IDs. Ranks byte-aligned fields by |Spearman|, then
  R². A tie across several IDs is normal for speed (four wheel speeds + a
  dashboard value + OBD echo): compare R² and bitsearch the top IDs. Its byte guess
  is a hint only.
- **bitsearch** - the field of record. Scores every start x length x order x sign,
  masks rare all-ones "not available" codes, penalises wrap-arounds, keeps the
  shortest near-tie (parsimony), grows the LSB while the decode gets finer, and
  absorbs constant-zero bits above the MSB to a byte boundary. Show the user the
  printed `Decision` line and why-list, and the `3-bitsearch-grid.png`.
- **build_dbc** - robust fit, rest anchor (decode must read 0 when the reference is
  0), rounding to a neat OEM scale only if it shifts the decode <= 1% of range.
  A `[!] round candidate NOT applied` or `[!] non-round scale` means either a
  biased reference (indicated dashboard speed reads a few % high - legit, tell the
  user) or the wrong field. DBC min/max are the theoretical range, by design.
- **verify** - the gate. PASS (exit 0) needs R² >= 0.95, |rho| >= 0.95, no wraps,
  moving-segment R² >= 0.9 and a small parked error. **UNCONFIRMED (exit 2) means
  do not ship it**: try the next bitsearch candidate or the other byte order,
  record another run, or check the reference timing (`--max-lag`). Never explain
  a failure away as "noisy reference". Always show the overlay PNG; report the
  `abs. agreement` line if it is flagged.
- Strongest evidence: **identify on one recording, verify on another**.

## Sentinels and outliers

A rare all-ones raw code (e.g. `0xFFFF`, `0x1FFF`) separated from the data is
treated as "signal not available": masked in bitsearch, dropped in build_dbc and
excluded from verify's verdict automatically. Report it to the user (which code,
how many frames). Other far outliers are only *flagged*: ask the user before
re-running build_dbc with `--drop-extreme`.

## Finishing

Combine every confirmed signal of an application into one DBC (re-runnable;
same-name signals are replaced, overlapping ones skipped with a warning):
```
run.sh combine_dbc.py --app <app>     # -> decoding-output/<app>/<app>.dbc
```
Summarise for the user: ID, start|length, byte order, sign, scale, offset,
unit, verify verdict and R², any sentinel/bias notes, and the plot paths.
Point out other IDs that lit up in the heatmaps as candidates to decode next.

## Limits

Plain signals only (no multiplexed targets, no ISO-TP / J1939 transport
reassembly). Fields up to 62 bits, payloads up to 64 bytes (CAN FD).
Reference material: `references/methodology.md` (the manual method, encoding
conventions, why each heuristic exists).
