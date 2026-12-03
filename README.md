# can-re-skill — CAN bus reverse engineering as a Claude Code skill

Our own, hardware-agnostic take on the idea behind
[CSS Electronics' can-bus-reverse-engineering-skills](https://github.com/CSS-Electronics/can-bus-reverse-engineering-skills)
(MIT). We rewrote it from scratch rather than copying it. It works with any python-can adapter, any
log format we could find (webCAN CSV, candump, generic CSV), and it ships a
synthetic vehicle generator plus an end-to-end test, so you can try it without a car.

```
reference -> survey -> correlate -> bitsearch -> build_dbc -> verify -> combine_dbc
(truth)      (map)     (which ID)   (which bits)  (scale/off) (GATE)    (one DBC)
```

## Layout

```
can-re-skill/
  skill/can-reverse-engineering/     <- the skill (symlinked into ~/.claude/skills/)
    SKILL.md                          workflow + rules Claude follows
    references/methodology.md         the manual method, conventions, why each heuristic exists
    assets/obd2-mode01.dbc            OBD2 mode 01 PIDs (speed, RPM, coolant, ...) as a reference DBC
    scripts/
      run.sh                          launcher (finds .venv through the symlink)
      canlib.py                       core: loaders, bit extraction, scoring, DBC writer (--selftest)
      decode_reference.py             decode a reference signal from the log with a trusted DBC
      survey.py                       per-ID stats, counters, checksums, bit-activity heatmap
      correlate.py                    coarse ID shortlist with lag search
      bitsearch.py                    exhaustive field search (start x len x order x sign)
      build_dbc.py                    scale/offset fit, rest anchor, OEM rounding, DBC writer
      verify.py                       PASS / UNCONFIRMED gate with overlay plot
      combine_dbc.py                  merge per-signal DBCs into one application DBC
      capture.py                      live capture with any python-can interface (+ bit-rate probe)
      annotate.py                     terminal reference logger (sweep / holds)
  tools/
    make_synthetic.py                 synthetic car log with known ground truth + OBD2
    e2e_test.py                       runs the whole pipeline and asserts the truth is recovered
```

## Setup

```bash
cd can-re-skill
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
ln -s "$PWD/skill/can-reverse-engineering" ~/.claude/skills/can-reverse-engineering
.venv/bin/python tools/e2e_test.py        # should end with: E2E: ALL PASS
```

## Try it

```bash
.venv/bin/python tools/make_synthetic.py --out samples/synthetic-car.csv
```
Then in Claude Code (any folder that contains the log):

> Reverse engineer vehicle speed and engine RPM from samples/synthetic-car.csv (it has OBD2 reference data).

> I've got a PCAN-USB on can0 of my bench ECU. Help me find the coolant temperature signal.

> Combine the decoded DBCs for synthetic-car into one DBC.

Outputs: `temp-output/` (scratch) and `decoding-output/<app>/<signal>/` with the
DBC, verify plot and `analysis-plots/` (reference, heatmap, correlation, bit
grid, fit diagnostic).

## What's the same as the original, and what's different

The same: the overall pipeline idea, the sidecar format (`epoch;kind;label;value`),
the webCAN CSV format, and the output folder structure.

Different:
- **Any adapter, any log format.** Capture goes through python-can instead of only
  the CANsub. The loader also reads candump and generic CSV.
- **Motorola fields can start anywhere.** Bitsearch handles big-endian fields at any
  start bit, not just byte-aligned ones.
- **Simpler LSB growth.** It is driven by decode smoothness, with the flip-rate cascade
  as a fallback for noisy signals.
- **Its own OBD2 DBC and a synthetic data generator, plus an e2e test.**
- **Left out (yet): the Flask reference app and the OCR video workflow.** As an
  external reference you can use any time series converted to a sidecar CSV.

## License

MIT, see [LICENSE](LICENSE).
