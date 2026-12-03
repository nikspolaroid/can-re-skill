"""Shared core for the CAN reverse-engineering scripts.

Everything else (survey / correlate / bitsearch / build_dbc / verify) builds on
the primitives here:

* trace loading  - webCAN CSV, candump log, or a generic CSV, auto-detected
* per-ID grouping into a bit matrix (works for classic CAN and CAN FD)
* bitfield extraction in both DBC conventions (Intel / Motorola sawtooth)
* reference (sidecar) loading + time alignment with a lag
* scoring helpers (R^2, Spearman, wrap/plausibility), scale rounding
* a tiny DBC writer, so we never depend on cantools' constructor API

Conventions
-----------
Bit k of a payload = byte k // 8, bit k % 8 (bit 0 = LSB of the byte). This is
the "sawtooth" numbering DBC files use. A little-endian (Intel, ``@1``) field
starts at its LSB; a big-endian (Motorola, ``@0``) field starts at its MSB.

Lag convention: ``lag > 0`` means the reference lags the CAN data, i.e. the CAN
frame at time t is compared against the reference at time t + lag.
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

# ---------------------------------------------------------------------------
# Trace loading
# ---------------------------------------------------------------------------

WEBCAN_HEADER = ["TimestampEpoch", "BusChannel", "ID", "IDE", "DLC", "DataLength",
                 "Dir", "EDL", "BRS", "ESI", "RTR", "DataBytes"]

_CANDUMP_RE = re.compile(
    r"^\((?P<t>[\d.]+)\)\s+(?P<ch>\S+)\s+(?P<id>[0-9A-Fa-f]+)#(?P<fd>#\w)?(?P<data>[0-9A-Fa-f]*)")


@dataclass
class Trace:
    t: np.ndarray            # float64 epoch seconds, sorted
    id: np.ndarray           # int64 arbitration id
    ext: np.ndarray          # bool extended id
    data: list               # list[bytes]
    source: str = ""

    def __len__(self) -> int:
        return len(self.t)


def _sniff_format(path: str) -> str:
    with open(path, "r", errors="replace") as fh:
        first = ""
        for line in fh:
            if line.strip():
                first = line.strip()
                break
    if first.startswith("TimestampEpoch;"):
        return "webcan"
    if _CANDUMP_RE.match(first):
        return "candump"
    low = first.lower()
    if ("," in first or ";" in first) and ("id" in low) and ("data" in low):
        return "generic"
    raise ValueError(
        f"{path}: unrecognised trace format. Supported: webCAN CSV "
        "(TimestampEpoch;...), candump -l log '(t) can0 123#DEADBEEF', or a CSV "
        "with timestamp/id/data columns.")


def load_trace(path: str, rx_only: bool = True) -> Trace:
    """Load a CAN trace, auto-detecting the format."""
    fmt = _sniff_format(path)
    ts, ids, exts, datas = [], [], [], []
    if fmt == "webcan":
        with open(path, newline="") as fh:
            rd = csv.DictReader(fh, delimiter=";")
            for r in rd:
                if r.get("RTR") == "1":
                    continue
                if rx_only and r.get("Dir", "0") not in ("0", ""):
                    continue
                ts.append(float(r["TimestampEpoch"]))
                ids.append(int(r["ID"], 16))
                exts.append(r.get("IDE") == "1")
                datas.append(bytes.fromhex(r.get("DataBytes") or ""))
    elif fmt == "candump":
        with open(path) as fh:
            for line in fh:
                m = _CANDUMP_RE.match(line.strip())
                if not m:
                    continue
                ts.append(float(m["t"]))
                ids.append(int(m["id"], 16))
                exts.append(len(m["id"]) > 3)
                datas.append(bytes.fromhex(m["data"]))
    else:  # generic CSV
        with open(path, newline="") as fh:
            sample = fh.read(4096)
            fh.seek(0)
            delim = ";" if sample.count(";") > sample.count(",") else ","
            rd = csv.DictReader(fh, delimiter=delim)
            cols = {c.lower().strip(): c for c in rd.fieldnames or []}
            tcol = next((cols[c] for c in cols if c in ("timestamp", "time", "t", "epoch")), None)
            icol = next((cols[c] for c in cols if c in ("id", "can_id", "arbitration_id", "canid")), None)
            dcol = next((cols[c] for c in cols if c in ("data", "databytes", "payload")), None)
            if not (tcol and icol and dcol):
                raise ValueError(f"{path}: generic CSV needs timestamp, id and data columns")
            for r in rd:
                ts.append(float(r[tcol]))
                s = r[icol].strip()
                ids.append(int(s, 16) if not s.isdigit() or s.lower().startswith("0x") else int(s))
                exts.append(ids[-1] > 0x7FF)
                datas.append(bytes.fromhex(r[dcol].replace(" ", "")))
    t = np.asarray(ts, dtype=np.float64)
    order = np.argsort(t, kind="stable")
    return Trace(t=t[order], id=np.asarray(ids, np.int64)[order],
                 ext=np.asarray(exts, bool)[order], data=[datas[i] for i in order],
                 source=path)


def parse_ids(text: str | None) -> set[int]:
    """'0x7E8,0x7DF, 123' -> {0x7E8, 0x7DF, 0x123}. Bare numbers are hex."""
    if not text:
        return set()
    out = set()
    for tok in re.split(r"[,\s]+", text.strip()):
        if tok:
            out.add(int(tok, 16))
    return out


def fmt_id(i: int) -> str:
    return f"0x{i:03X}" if i <= 0x7FF else f"0x{i:08X}"


# ---------------------------------------------------------------------------
# Per-ID grouping -> bit matrix
# ---------------------------------------------------------------------------

@dataclass
class IdGroup:
    can_id: int
    ext: bool
    t: np.ndarray            # (n,)
    payload: np.ndarray      # (n, L) uint8, zero-padded to the longest frame
    bits: np.ndarray = field(repr=False, default=None)  # (n, 8L) uint8

    @property
    def n(self) -> int:
        return len(self.t)

    @property
    def length(self) -> int:
        return self.payload.shape[1]

    def __post_init__(self):
        if self.bits is None:
            self.bits = np.unpackbits(self.payload, axis=1, bitorder="little")

    def subsample(self, max_frames: int) -> "IdGroup":
        if self.n <= max_frames:
            return self
        idx = np.linspace(0, self.n - 1, max_frames).round().astype(int)
        return IdGroup(self.can_id, self.ext, self.t[idx], self.payload[idx], self.bits[idx])


def group_by_id(tr: Trace, exclude: set[int] | None = None, min_frames: int = 5) -> dict[int, IdGroup]:
    exclude = exclude or set()
    groups: dict[int, IdGroup] = {}
    for cid in np.unique(tr.id):
        cid = int(cid)
        if cid in exclude:
            continue
        idx = np.flatnonzero(tr.id == cid)
        if len(idx) < min_frames:
            continue
        L = max(len(tr.data[i]) for i in idx)
        if L == 0:
            continue
        pay = np.zeros((len(idx), L), np.uint8)
        for r, i in enumerate(idx):
            d = tr.data[i]
            pay[r, :len(d)] = np.frombuffer(d, np.uint8)
        groups[cid] = IdGroup(cid, bool(tr.ext[idx[0]]), tr.t[idx], pay)
    return groups


# ---------------------------------------------------------------------------
# Bitfield geometry + extraction
# ---------------------------------------------------------------------------

def field_bits(order: str, start: int, length: int, nbits: int) -> list[int] | None:
    """Return the sawtooth bit positions of a field, MSB first, or None if it
    does not fit in ``nbits``.

    little: start = LSB position, bits start..start+length-1 (LSB..MSB).
    big:    start = MSB position (DBC Motorola convention); walk down inside a
            byte, then continue at bit 7 of the next byte.
    """
    if length < 1:
        return None
    if order == "little":
        if start < 0 or start + length > nbits:
            return None
        return list(range(start + length - 1, start - 1, -1))
    pos, out = start, []
    for _ in range(length):
        if pos < 0 or pos >= nbits:
            return None
        out.append(pos)
        pos = pos + 15 if pos % 8 == 0 else pos - 1
    return out


def lsb_of(order: str, start: int, length: int) -> int:
    """Sawtooth position of the field's LSB."""
    if order == "little":
        return start
    return field_bits("big", start, length, 10**6)[-1]


def extract(g: IdGroup, order: str, start: int, length: int, signed: bool = False) -> np.ndarray:
    """Raw integer value of a field for every frame of ``g`` (int64)."""
    pos = field_bits(order, start, length, g.bits.shape[1])
    if pos is None:
        raise ValueError(f"field {order} {start}|{length} does not fit {g.length} bytes")
    if length > 62:
        raise ValueError("fields wider than 62 bits are not supported")
    weights = (np.int64(1) << np.arange(length - 1, -1, -1, dtype=np.int64))
    raw = g.bits[:, pos].astype(np.int64) @ weights
    if signed:
        raw = np.where(raw >= (1 << (length - 1)), raw - (1 << length), raw)
    return raw


def bit_flip_rates(g: IdGroup) -> np.ndarray:
    """Fraction of consecutive frames in which each bit changes (len 8L)."""
    if g.n < 2:
        return np.zeros(g.bits.shape[1])
    return (np.diff(g.bits.astype(np.int8), axis=0) != 0).mean(axis=0)


def counter_bits(g: IdGroup, thresh: float = 0.9) -> set[int]:
    """Bit positions that belong to a rolling counter (byte or nibble that
    increments by a constant non-zero step in >= thresh of frames)."""
    out: set[int] = set()
    if g.n < 10:
        return out
    for b in range(g.length):
        col = g.payload[:, b].astype(np.int64)
        for mask, bits in ((0xFF, range(b * 8, b * 8 + 8)),
                           (0x0F, range(b * 8, b * 8 + 4)),
                           (0xF0, range(b * 8 + 4, b * 8 + 8))):
            v = col & mask
            if mask == 0xF0:
                v >>= 4
                mod = 16
            else:
                mod = 256 if mask == 0xFF else 16
            d = np.diff(v) % mod
            if len(d) == 0:
                continue
            vals, cnt = np.unique(d, return_counts=True)
            k = cnt.argmax()
            # a whole-byte counter must use more than one nibble's worth of values
            need = 32 if mod == 256 else 8
            if vals[k] != 0 and cnt[k] / len(d) >= thresh and len(np.unique(v)) >= need:
                out.update(bits)
    return out


# ---------------------------------------------------------------------------
# Reference (sidecar) handling
# ---------------------------------------------------------------------------
# Sidecar format (semicolon CSV):  epoch;kind;label;value
#   kind=value  -> a sample of a continuous reference (OBD2 decode, slider, OCR)
#   kind=anchor -> a held known value (start of a hold window)
#   kind=event  -> a momentary event marker (value ignored)

def load_sidecar(path: str):
    rows = []
    with open(path, newline="") as fh:
        for r in csv.DictReader(fh, delimiter=";"):
            try:
                v = float(r.get("value", "nan"))
            except ValueError:
                v = float("nan")
            rows.append((float(r["epoch"]), r.get("kind", "value"), r.get("label", ""), v))
    rows.sort(key=lambda x: x[0])
    return rows


def write_sidecar(path: str, rows) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["epoch", "kind", "label", "value"])
        for e, k, lab, v in rows:
            w.writerow([f"{e:.6f}", k, lab, "" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:.6g}"])


class Reference:
    """Callable reference: ref(t) -> value (NaN where undefined).

    * continuous rows (kind=value): linear interpolation, NaN across gaps
      larger than ``max_gap`` seconds and outside the recorded span.
    * anchors (kind=anchor) with ``window``: the anchor value inside
      [t_anchor, t_anchor + window], NaN elsewhere (holds model).
    """

    def __init__(self, rows, window: float | None = None, max_gap: float = 3.0):
        vals = [(e, v) for e, k, _, v in rows if k == "value" and not math.isnan(v)]
        anchors = [(e, v) for e, k, _, v in rows if k == "anchor" and not math.isnan(v)]
        self.window = window
        self.max_gap = max_gap
        if window and anchors:
            self.mode = "holds"
            self.at = np.array([a[0] for a in anchors])
            self.av = np.array([a[1] for a in anchors])
        elif vals:
            self.mode = "continuous"
            self.vt = np.array([v[0] for v in vals])
            self.vv = np.array([v[1] for v in vals])
        elif anchors:  # anchors but no window given: treat as step series
            self.mode = "continuous"
            self.vt = np.array([a[0] for a in anchors])
            self.vv = np.array([a[1] for a in anchors])
            self.max_gap = float("inf")
        else:
            raise ValueError("sidecar has no usable value/anchor rows")

    def __call__(self, t: np.ndarray, lag: float = 0.0) -> np.ndarray:
        q = np.asarray(t, np.float64) + lag
        if self.mode == "holds":
            out = np.full(q.shape, np.nan)
            for ti, vi in zip(self.at, self.av):
                out[(q >= ti) & (q <= ti + self.window)] = vi
            return out
        out = np.interp(q, self.vt, self.vv, left=np.nan, right=np.nan)
        if np.isfinite(self.max_gap) and len(self.vt) > 1:
            j = np.clip(np.searchsorted(self.vt, q), 1, len(self.vt) - 1)
            gap = self.vt[j] - self.vt[j - 1]
            out[gap > self.max_gap] = np.nan
        return out

    @property
    def span(self) -> tuple[float, float]:
        if self.mode == "holds":
            return float(self.at.min()), float(self.at.max() + self.window)
        return float(self.vt.min()), float(self.vt.max())


def lag_grid(center: float, half_width: float, step: float | None = None) -> np.ndarray:
    if half_width <= 0:
        return np.array([center])
    step = step or max(0.02, half_width / 40)
    return np.round(np.arange(center - half_width, center + half_width + 1e-9, step), 4)


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def rankdata(a: np.ndarray) -> np.ndarray:
    from scipy.stats import rankdata as _rd
    return _rd(a, axis=0)


def colcorr(X: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Pearson r between every column of X (n x m) and y (n), NaN-free inputs.
    Constant columns -> 0."""
    Xc = X - X.mean(axis=0)
    yc = y - y.mean()
    sx = np.sqrt((Xc ** 2).sum(axis=0))
    sy = math.sqrt(float((yc ** 2).sum()))
    with np.errstate(invalid="ignore", divide="ignore"):
        r = (Xc.T @ yc) / (sx * sy)
    return np.nan_to_num(r)


def fit_line(x: np.ndarray, y: np.ndarray) -> tuple[float, float, float]:
    """Least squares y = a*x + b. Returns (a, b, r2)."""
    m = np.isfinite(x) & np.isfinite(y)
    x, y = x[m].astype(np.float64), y[m]
    if len(x) < 3 or np.ptp(x) == 0:
        return 0.0, float(np.nanmean(y)) if len(y) else 0.0, 0.0
    a, b = np.polyfit(x, y, 1)
    r = np.corrcoef(x, y)[0, 1]
    return float(a), float(b), float(r * r)


def robust_fit(x: np.ndarray, y: np.ndarray, iters: int = 3, k: float = 4.0):
    """Iteratively re-weighted line fit that drops > k*MAD residuals."""
    m = np.isfinite(x) & np.isfinite(y)
    x, y = x[m].astype(np.float64), y[m]
    keep = np.ones(len(x), bool)
    a = b = 0.0
    for _ in range(iters):
        if keep.sum() < 3 or np.ptp(x[keep]) == 0:
            break
        a, b = np.polyfit(x[keep], y[keep], 1)
        res = y - (a * x + b)
        mad = np.median(np.abs(res[keep] - np.median(res[keep]))) * 1.4826
        if mad == 0:
            break
        new = np.abs(res) <= k * mad + 1e-12
        if (new == keep).all():
            break
        keep = new
    r2 = float(np.corrcoef(x[keep], y[keep])[0, 1] ** 2) if keep.sum() > 2 and np.ptp(x[keep]) > 0 else 0.0
    return float(a), float(b), r2, int((~keep).sum())


def spearman(x: np.ndarray, y: np.ndarray) -> float:
    m = np.isfinite(x) & np.isfinite(y)
    if m.sum() < 3:
        return 0.0
    rx, ry = rankdata(x[m]), rankdata(y[m])
    if np.ptp(rx) == 0 or np.ptp(ry) == 0:
        return 0.0
    return float(np.corrcoef(rx, ry)[0, 1])


def wrap_fraction(raw: np.ndarray) -> float:
    """Fraction of frame-to-frame steps that jump more than half the observed
    span: ~0 for a real physical signal, high for a slice that is missing its
    upper bits (it wraps around) or for unrelated noise."""
    if len(raw) < 3:
        return 0.0
    span = float(np.ptp(raw))
    if span == 0:
        return 0.0
    return float((np.abs(np.diff(raw.astype(np.float64))) > 0.5 * span).mean())


def allones_sentinel(raw: np.ndarray, length: int, max_frac: float = 0.15) -> np.ndarray:
    """Mask of frames holding the all-ones code (0xFF.., the classic 'signal not
    available' value) when that code is rare (<= max_frac) and separated from the
    rest of the data by a gap of >= 5% of the field range."""
    raw = np.asarray(raw)
    full = (1 << length) - 1
    m = raw == full
    frac = m.mean() if len(raw) else 0
    if length < 4 or frac == 0 or frac > max_frac or m.all():
        return np.zeros(len(raw), bool)
    if raw[~m].max() > full - 0.05 * (full + 1):
        return np.zeros(len(raw), bool)
    return m


def sentinel_mask(raw: np.ndarray, length: int, signed: bool = False,
                  max_frac: float = 0.15) -> tuple[np.ndarray, dict]:
    """Find "value unavailable" codes. Two rules:
    * high confidence: the rare, gapped all-ones code (see allones_sentinel)
    * medium: values far outside the bulk (5-95% band), separated from it by an
      empty gap, covering <= max_frac of frames.
    Returns (bad_mask, info)."""
    raw = np.asarray(raw, np.float64)
    n = len(raw)
    bad = np.zeros(n, bool)
    info = {"count": 0, "values": [], "confidence": "none"}
    if n < 20:
        return bad, info
    if not signed:
        ao = allones_sentinel(raw.astype(np.int64), length, max_frac)
        if ao.any():
            return ao, {"count": int(ao.sum()), "values": [(1 << length) - 1], "confidence": "high"}
    lo, hi = np.percentile(raw, [5, 95])
    med = np.median(raw)
    mad = np.median(np.abs(raw - med)) * 1.4826
    band = max(hi - lo, mad * 6, 1.0)
    far = (raw > hi + band) | (raw < lo - band)
    if not far.any() or far.mean() > max_frac:
        return bad, info
    # require an empty gap between the bulk and the outlier cluster
    inside = raw[~far]
    if far.any() and inside.size:
        gap_hi = raw[far & (raw > hi)].min() - inside.max() if (far & (raw > hi)).any() else np.inf
        gap_lo = inside.min() - raw[far & (raw < lo)].max() if (far & (raw < lo)).any() else np.inf
        if min(gap_hi, gap_lo) < 0.5 * band:
            return bad, info
    full = (1 << length) - 1
    special = {full, full >> 1, 0} if not signed else {-1, -(1 << (length - 1)), (1 << (length - 1)) - 1}
    vals = np.unique(raw[far]).astype(np.int64).tolist()
    conf = "high" if (len(vals) <= 3 and any(v in special for v in vals)) else "medium"
    info = {"count": int(far.sum()), "values": vals[:5], "confidence": conf}
    return far, info


# ---------------------------------------------------------------------------
# Scale / offset rounding
# ---------------------------------------------------------------------------

def _neat_scales():
    out = set()
    for k in range(-6, 5):
        for m in (1, 2, 2.5, 4, 5):
            out.add(round(m * 10.0 ** k, 12))
    for k in range(-12, 8):
        out.add(2.0 ** k)
    return sorted(out)


NEAT_SCALES = _neat_scales()


def round_calibration(scale: float, offset: float, raw: np.ndarray, ref: np.ndarray,
                      tol_frac: float = 0.01) -> dict:
    """Snap scale to a 'neat' OEM-style constant and offset to a tidy number,
    but only when the snap moves the decode by <= tol_frac of the physical range.
    Returns dict(scale, offset, applied, note, bias_frac)."""
    m = np.isfinite(raw) & np.isfinite(ref)
    raw, ref = raw[m].astype(np.float64), ref[m]
    rng = max(float(np.ptp(ref)), 1e-9)
    res = {"scale": scale, "offset": offset, "applied": False, "note": "", "bias_frac": 0.0}
    if scale == 0 or len(raw) < 3:
        return res
    sgn = 1 if scale > 0 else -1
    cand = min(NEAT_SCALES, key=lambda s: abs(math.log(abs(scale) / s)))
    cand *= sgn
    # refit offset for the candidate scale, then tidy it
    off = float(np.median(ref - cand * raw))
    off_r = off
    for q in (100, 10, 1, 0.5, 0.1, 0.01, 0.001):
        o = round(off / q) * q
        if abs(o - off) <= 0.002 * rng:
            off_r = o
            break
    if abs(off_r) <= 0.005 * rng:
        off_r = 0.0
    lo, hi = raw.min(), raw.max()
    worst = max(abs((cand * x + off_r) - (scale * x + offset)) for x in (lo, hi))
    bias = worst / rng
    res["bias_frac"] = bias
    if bias <= tol_frac:
        res.update(scale=cand, offset=off_r, applied=True,
                   note=f"rounded scale {scale:.6g} -> {cand:g}, offset {offset:.4g} -> {off_r:g} "
                        f"(max shift {bias*100:.2f}% of range)")
    else:
        res["note"] = (f"[!] round candidate scale={cand:g} offset={off_r:g} NOT applied: it would shift "
                       f"the decode by up to {bias*100:.1f}% of range. Keeping the precise fit.")
    return res


def tidy_decimals(value: float, budget: float) -> float:
    """Fewest decimals that keep |rounded - value| <= budget."""
    if value == 0:
        return 0.0
    for dp in range(0, 12):
        r = round(value, dp)
        if abs(r - value) <= budget:
            return r
    return value


def theoretical_range(length: int, signed: bool, scale: float, offset: float) -> tuple[float, float]:
    lo, hi = ((-(1 << (length - 1)), (1 << (length - 1)) - 1) if signed else (0, (1 << length) - 1))
    a, b = offset + scale * lo, offset + scale * hi
    return (min(a, b), max(a, b))


# ---------------------------------------------------------------------------
# DBC writing (plain text) and reading (cantools)
# ---------------------------------------------------------------------------

@dataclass
class SigDef:
    name: str
    start: int
    length: int
    order: str          # "little" | "big"
    signed: bool
    scale: float
    offset: float
    minimum: float
    maximum: float
    unit: str = ""
    comment: str = ""


@dataclass
class MsgDef:
    can_id: int
    ext: bool
    name: str
    length: int
    signals: list = field(default_factory=list)


def _num(x: float) -> str:
    return f"{x:.10g}"


def write_dbc(path: str, messages: list[MsgDef]) -> None:
    lines = ['VERSION ""', "", "NS_ :", "", "BS_:", "", "BU_:", ""]
    comments = []
    for m in sorted(messages, key=lambda m: m.can_id):
        fid = m.can_id | (0x80000000 if m.ext else 0)
        lines.append(f"BO_ {fid} {m.name}: {m.length} Vector__XXX")
        for s in m.signals:
            bo = "1" if s.order == "little" else "0"
            sg = "-" if s.signed else "+"
            lines.append(f' SG_ {s.name} : {s.start}|{s.length}@{bo}{sg} ({_num(s.scale)},{_num(s.offset)}) '
                         f'[{_num(s.minimum)}|{_num(s.maximum)}] "{s.unit}" Vector__XXX')
            if s.comment:
                comments.append(f'CM_ SG_ {fid} {s.name} "{s.comment.replace(chr(34), chr(39))}";')
        lines.append("")
    lines.extend(comments)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("\n".join(lines) + "\n")


def dbc_from_cantools(db) -> list[MsgDef]:
    out = []
    for m in db.messages:
        md = MsgDef(m.frame_id, m.is_extended_frame, m.name, m.length)
        for s in m.signals:
            md.signals.append(SigDef(
                s.name, s.start, s.length,
                "little" if s.byte_order == "little_endian" else "big",
                s.is_signed, float(s.scale), float(s.offset),
                float(s.minimum if s.minimum is not None else 0),
                float(s.maximum if s.maximum is not None else 0),
                s.unit or "", s.comment or ""))
        out.append(md)
    return out


def safe_ident(name: str) -> str:
    s = re.sub(r"[^0-9A-Za-z_]", "_", name).strip("_") or "sig"
    return s if not s[0].isdigit() else "s_" + s


# ---------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------

def plots_dir(arg: str | None) -> Path:
    p = Path(arg or "temp-output/analysis-plots")
    p.mkdir(parents=True, exist_ok=True)
    return p


def save_json(path: str | Path, obj) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(obj, indent=2, default=lambda o: o.item() if hasattr(o, "item") else str(o)))


def mpl():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"figure.dpi": 110, "axes.grid": True, "grid.alpha": 0.3,
                         "axes.spines.top": False, "axes.spines.right": False})
    return plt


def die(msg: str, code: int = 1):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


# ---------------------------------------------------------------------------
# Self-test: extraction must agree with cantools bit-for-bit
# ---------------------------------------------------------------------------

def _selftest() -> int:
    import random
    import tempfile
    import cantools

    rnd = random.Random(1)
    fails = 0
    L = 8
    payloads = [bytes(rnd.randrange(256) for _ in range(L)) for _ in range(200)]
    g = IdGroup(0x123, False, np.arange(200.0), np.frombuffer(b"".join(payloads), np.uint8).reshape(200, L))
    cases = []
    for _ in range(300):
        order = rnd.choice(["little", "big"])
        length = rnd.randint(1, 24)
        start = rnd.randrange(64)
        if field_bits(order, start, length, 64) is None:
            continue
        cases.append((order, start, length, rnd.random() < 0.3))
    with tempfile.TemporaryDirectory() as d:
        for i, (order, start, length, signed) in enumerate(cases):
            p = os.path.join(d, f"t{i}.dbc")
            write_dbc(p, [MsgDef(0x123, False, "M", 8, [SigDef("S", start, length, order, signed, 1, 0,
                                                                  *theoretical_range(length, signed, 1, 0))])])
            db = cantools.database.load_file(p)
            msg = db.get_message_by_frame_id(0x123)
            ours = extract(g, order, start, length, signed)
            ref = np.array([msg.decode(pl, decode_choices=False, scaling=False)["S"] for pl in payloads])
            if not np.array_equal(ours, ref):
                fails += 1
                print(f"  MISMATCH {order} {start}|{length} signed={signed}")
    # round-trip of rounding helpers
    raw = np.arange(0, 12000, 7.0)
    ref = raw * 0.0100003 + 0.0002
    rc = round_calibration(0.0100003, 0.0002, raw, ref)
    if not (rc["applied"] and rc["scale"] == 0.01 and rc["offset"] == 0.0):
        fails += 1
        print("  round_calibration failed", rc)
    rc2 = round_calibration(0.0103, 0.0, raw, raw * 0.0103)
    if rc2["applied"]:
        fails += 1
        print("  round_calibration should have refused a 3% snap", rc2)
    print(f"canlib selftest: {len(cases)} extraction cases vs cantools, {fails} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    print(__doc__)
