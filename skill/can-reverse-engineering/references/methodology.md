# Method notes

## 1. The manual method this automates

1. Decide the target and classify it (continuous vs discrete, parked vs driving).
2. Connect (OBD2-DB9, J1939, or direct to the harness) and find the bit-rate.
3. Record CAN while the signal changes, together with a *reference*: the true
   value over time.
4. Find which ID/bits move with the reference ("needle in a haystack").
5. Work out the exact field: start bit, length, byte order, sign.
6. Work out scale first, then offset.
7. Write it into a DBC, then confirm on fresh data.

Steps 4-6 are what humans are slow at; the scripts do them exhaustively.

## 2. Encoding conventions

`physical = offset + scale * raw`, `raw` = the integer in the bitfield
(two's complement if signed).

Bit k of a payload = byte `k // 8`, bit `k % 8` (bit 0 = LSB). DBC uses this
"sawtooth" numbering for the start bit:

- **Intel / little-endian (`@1`)** - start = LSB position. The field is
  `(int.from_bytes(payload, "little") >> start) & mask`. Bytes go low-to-high.
- **Motorola / big-endian (`@0`)** - start = MSB position. Walking from MSB to
  LSB you go down inside a byte, then continue at bit 7 of the *next* byte. A
  16-bit Motorola value in bytes 1 (high) and 2 (low) has start bit 15.

`canlib.field_bits()` implements both and `canlib.py --selftest` checks it
bit-for-bit against cantools.

DBC min/max should be the *theoretical* range of the field (`0 .. 2^n-1`
mapped through scale/offset), not what one log happened to show.

## 3. Why each heuristic exists

| Problem | Symptom | Countermeasure |
|---|---|---|
| Reference self-match | the "winner" is the OBD2 response frame | `--exclude-ids` from decode_reference |
| Rolling counters | rank-correlate with any monotone ramp | counters detected and skipped |
| Slice missing its top bits | wraps from max to 0 | wrap-fraction penalty in the score |
| Over-wide read (neighbour above the MSB, e.g. a wheel-speed pair) | fits just as well, tiny scale | parsimony: shortest near-tie wins |
| Coarse high-bit slice | fits nearly as well (quantised) | LSB growth: extend while the decode gets finer (2nd-difference jitter drops) or the flip-rate cascade continues |
| Foreign bit below the LSB (flag, counter) | adds jitter, flip rate breaks the cascade | growth stops there |
| Field in one byte, continues Motorola-style | Intel growth hits a constant bit | growth tries both continuations at byte boundaries |
| Range not fully exercised | MSB bits constant 0 | absorbed up to the byte boundary (decode unchanged) |
| "Not available" code (0xFFFF...) | wrecks R² of the true field | rare, gapped all-ones codes are masked/dropped |
| Free fit offset | decode reads -0.4 km/h while parked | rest anchor: refit through the reference's 0 cluster |
| Fit noise in the scale | 0.0099964 instead of 0.01 | snap to neat value only if it moves the decode <= 1% of range |
| Biased reference | dashboard speed reads 2-4% high | snap refused, user told; verify's `abs. agreement` line |
| Wrong field that matches at a few points | fits held values, diverges in motion | verify scores moving and parked segments separately |
| Overfitting one log | | identify on one recording, verify on another |

## 4. Reference quality

- Machine-decoded (OBD2, GPS, sensor DBC): ~0 lag, R² close to 1. OBD2 values
  are integers / coarse, so expect a small residual; the rest anchor fixes the
  half-LSB offset this causes.
- Human sweep: laggy and noisy, R² 0.5-0.9 is normal for the *correlate* step.
  It only needs to pick the field. Calibrate on holds.
- Human holds: only the held windows are trustworthy (`--ref-window`).
  Few distinct levels -> many fields tie in correlate; that's why you identify
  on a sweep.
- Video/OCR or a phone app: clocks differ by seconds; widen the lag window
  (`correlate --max-lag 3`, `bitsearch --max-lag 3`, `verify --max-lag 3`).

## 5. Safety

Passive by design: nothing here transmits. Prefer listen-only on a running
vehicle. Bench setups with one ECU need the adapter to ACK or the node will
retransmit the same frame endlessly. Do not interact with a laptop while
driving; record and annotate as a passenger or use a decodable reference.
