"""Astra M-0331 #1 Killer-Feature Prototype: "The Sofa Test: Does it fit through the door?"

Standalone, pluggable, deterministic access-clearance checker for Reonic site visits.

Design & safety invariants:
1. Deterministic EN + DE measurement extractor (`parse_access_measurements`) over transcript
   or voice-note segments, producing verbatim single-segment grounded `AccessMeasurement` objects.
2. STRICT GUARDRAIL (Reonic brief L193 & Council #21): NEVER infer or guess physical dimensions
   from a photo alone. Photos supply visual context (`photo_id` / `file`) only; clearance checks
   require an explicit measured value. When an access/passage photo exists without a measurement,
   returns `"measure_needed"` with a quiet `"measure_request"` cue (`vibrate=False`).
3. Revision chains: later explicit measurements supersede earlier guesses or prior readings
   (e.g. "about 80 cm... wait measured it, 58 cm" -> authoritative `58 cm` with exact verbatim quote).
4. Live booth crate-width override (`custom_crate_width_cm`) on top of `sample_firm_sheet.json`
   bounds (`min_doorway_width_cm`, `buffer_tank_min_ceiling_cm` / `min_cellar_height_cm`),
   plus explicit `< 170 cm` vaulted/low-ceiling hard blocker (`cellar_height_too_low`).
5. Consent-gated Gradium WAV helper (`run_sofa_test_with_gradium_wav`): refuses audio transcription
   unless `consent_audio is True` (section 201 StGB + EU AI Act Art. 50), never fabricates
   timestamps, and works both offline (mockable) and live via `partners.gradium_transcribe_wav`.
6. Zero unverified EUR figures, zero em-dashes, private non-accusatory phrasing (`speak_aloud=False`).
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import partners

FIRM_SHEET_PATH = Path(__file__).resolve().parent / "sample_firm_sheet.json"

DEFAULT_MIN_DOORWAY_WIDTH_CM = 74.0
DEFAULT_MIN_CELLAR_HEIGHT_CM = 196.0
VAULTED_CEILING_HARD_MIN_CM = 170.0
TIGHT_MARGIN_UPPER_CM = 5.0

METRIC_DOORWAY_WIDTH = "doorway_width_cm"
METRIC_CEILING_HEIGHT = "ceiling_height_cm"
METRIC_STAIR_TURN = "stair_turn_cm"

VALID_METRICS = (
    METRIC_DOORWAY_WIDTH,
    METRIC_CEILING_HEIGHT,
    METRIC_STAIR_TURN,
)

METRIC_BOUNDS_CM: Dict[str, Tuple[float, float]] = {
    METRIC_DOORWAY_WIDTH: (25.0, 250.0),
    METRIC_CEILING_HEIGHT: (100.0, 450.0),
    METRIC_STAIR_TURN: (30.0, 300.0),
}

_STATUS_SEVERITY: Dict[str, int] = {
    "no_data": 0,
    "clearance_ok": 1,
    "measure_needed": 2,
    "tight_confirm": 3,
    "clearance_blocked": 4,
}


@dataclass
class AccessMeasurement:
    """Single verbatim-grounded physical access measurement extracted from one segment."""

    metric: str  # "doorway_width_cm" | "ceiling_height_cm" | "stair_turn_cm"
    value_cm: float
    tolerance_cm: float
    quote: str
    turn_id: Optional[str] = None
    speaker: Optional[str] = None
    timeSeconds: Optional[float] = None
    is_estimate: bool = False
    is_measured: bool = True
    segment_index: int = 0
    raw_unit: str = "cm"
    raw_value_text: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _fmt_cm(val: float) -> str:
    """Format centimetre values cleanly without trailing '.0' on integers."""
    rounded = round(float(val), 1)
    if abs(rounded - round(rounded)) < 1e-6:
        return str(int(round(rounded)))
    return f"{rounded:.1f}"


def _clean_quote_span(text: str, start: int, end: int) -> str:
    """Slice exact verbatim substring from `text`, trimming outer punctuation for word-boundary matching."""
    n = len(text)
    s = max(0, min(start, n))
    e = max(s, min(end, n))
    while s < e and (text[s].isspace() or text[s] in ".,;:!?\"'()[]{}-/\\~"):
        s += 1
    while e > s and (text[e - 1].isspace() or text[e - 1] in ".,;:!?\"'()[]{}-/\\"):
        e -= 1
    return text[s:e]


# ---------------------------------------------------------------------------
# Deterministic EN + DE access measurement regex patterns
# ---------------------------------------------------------------------------

_STAIR_RE = re.compile(
    r"\b(?:stair\s*turn|staircase\s*turn|stairwell(?:\s+width)?|staircase|stairs?|landing|"
    r"turn(?:ing)?\s*radius|treppenwendung|treppenkurve|treppenbreite|treppenhaus|"
    r"treppenabsatz|treppe|podest|um\s+die\s+ecke|kurve)\b",
    re.IGNORECASE,
)

_CEILING_RE = re.compile(
    r"\b(?:ceiling\s*height|cellar\s*(?:ceiling|height)|basement\s*(?:ceiling|height)|"
    r"room\s*height|ceiling|headroom|vaulted\s*ceiling|vaulted|vault|"
    r"deckenhöhe|deckenhoehe|decke|kellerhöhe|kellerhoehe|raumhöhe|raumhoehe|"
    r"lichte\s*höhe|lichte\s*hoehe|kippmaß|kippmass|"
    r"gewölbekeller|gewoelbekeller|gewölbe|gewoelbe)\b",
    re.IGNORECASE,
)

_DOORWAY_RE = re.compile(
    r"\b(?:doorway(?:\s+width)?|door\s*width|door\s*frame|doorframe|door\s*opening|door|"
    r"narrowest(?:\s+passage)?|narrow\s*passage|passage(?:\s+width)?|corridor(?:\s+width)?|"
    r"hallway(?:\s+width)?|opening\s*width|clear\s*width|clearance\s*width|"
    r"türbreite|tuerbreite|kellertür|kellertuer|türöffnung|tueroeffnung|"
    r"türrahmen|tuerrahmen|tür|tuer|durchgangsbreite|durchgang|"
    r"lichte\s*breite|flur|engstelle|engste\s*stelle|schmalste\s*stelle)\b",
    re.IGNORECASE,
)

_HEDGE_RE = re.compile(
    r"(?:\b(?:about|around|roughly|approx(?:imately)?|maybe|probably|looks?\s+like|"
    r"seems?\s+like|guess(?:ing)?|estimat(?:e|ed)|circa|ca\.?|etwa|ungefähr|ungefaehr|"
    r"geschätzt|geschaetzt|schätze|schaetze|so\s+um\s+die|knapp)\b|~)",
    re.IGNORECASE,
)

_MEASURED_CUE_RE = re.compile(
    r"\b(?:measured|measure|tape(?:\s+measure)?|laser(?:\s+meter)?|actually|wait|"
    r"exact(?:ly)?|reads?|reading|shows?|confirmed|correction|"
    r"gemessen|maßband|massband|zollstock|lasermessgerät|lasermesser|"
    r"tatsächlich|tatsaechlich|genau|korrektur|warte|moment|doch)\b",
    re.IGNORECASE,
)

_REVERSAL_SPLIT_RE = re.compile(
    r"(?:(?<=\s)|^)(?:no\s*,?\s*wait|wait|actually|sorry|hold\s+on|correction|"
    r"warte|moment|nein\s*,?\s*doch|nein|doch|eigentlich|korrektur)\b",
    re.IGNORECASE,
)

_QUESTION_START_RE = re.compile(
    r"^\s*(?:is\s+the|are\s+the|was\s+the|how\s+wide|how\s+high|how\s+tall|"
    r"what\s+is\s+the|does\s+(?:a|the)|will\s+(?:a|the)|can\s+(?:a|the)|"
    r"wie\s+breit|wie\s+hoch|ist\s+die|passt\s+(?:die|der|das))\b",
    re.IGNORECASE,
)

# Product/spec or neighbour-distance phrases that must NOT be misread as measured house passage width
_NON_ACCESS_BEFORE_RE = re.compile(
    r"\b(?:crate|buffer\s*tank|tank(?:\s+height)?|cylinder|indoor\s*unit|outdoor\s*unit|"
    r"heat\s*pump|wärmepumpe|waermepumpe|pufferspeicher|speicher|battery|batterie|"
    r"kiste|palette|pallet|packaging|verpackung|neighbour|neighbor|nachbar|"
    r"property\s*line|grundstücksgrenze|fence|zaun|minimum(?:\s+is|\s+width|\s+height)?|"
    r"min\.?(?:\s+is|\s+width|\s+height)?|requires?|needs?\s+at\s+least|benötigt)\b"
    r"\s*(?:is|are|of|at|width|height|measures|sind|ist|beträgt|:|=)?\s*$",
    re.IGNORECASE,
)

_NON_ACCESS_AFTER_RE = re.compile(
    r"^\s*(?:crate|buffer\s*tank|tank|cylinder|unit|kiste|palette|pallet|"
    r"to\s+the\s+neighbou?r|zum\s+nachbar|away\s+from\s+the\s+neighbou?r|minimum|min\b)",
    re.IGNORECASE,
)

_EXPLICIT_TOLERANCE_RE = re.compile(
    r"^\s*(?:±|\+/-|\+-|plus\s*/\s*minus|plus\s+(?:or\s+)?minus)\s*(\d+(?:[.,]\d+)?)\s*"
    r"(cm|centimet(?:er|re)s?|zentimetern?|mm|millimet(?:er|re)s?|m|met(?:er|re)s?|metern?)\b",
    re.IGNORECASE,
)

# Matches compound metres ("1 m 98", "1 Meter 95") OR single numeric measurement with length unit
# Optional trailing "x 195 cm" / "by 195 cm" width-by-height pair is captured so the second number
# is not misread as a separate doorway width.
_LEN_MATCH_RE = re.compile(
    r"(?:"
    r"(?P<comp_m>[1-4])\s*(?:m|met(?:er|re)s?|metern?)\s*(?P<comp_cm>\d{2})(?!\d|\s*(?:cm|mm|m\b|k|w|a|v|l))"
    r"|"
    r"(?P<num>\d+(?:[.,]\d{1,2})?)\s*"
    r"(?P<unit>centimet(?:er|re)s?|zentimetern?|cm|millimet(?:er|re)s?|mm|met(?:er|re)s?|metern?|m)"
    r"(?!\s*[²³23^/])(?![A-Za-z0-9äöüßÄÖÜ])"
    r")"
    r"(?:\s*(?:[xX×]|by|mal)\s*\d+(?:[.,]\d{1,2})?\s*(?:cm|mm|m\b|centimet(?:er|re)s?|met(?:er|re)s?)?)?",
    re.IGNORECASE,
)

# Optional width x height form where unit appears only at the end: "68 x 195 cm"
_DIM_PAIR_UNIT_END_RE = re.compile(
    r"(?P<w>\d+(?:[.,]\d{1,2})?)\s*(?:[xX×]|by|mal)\s*(?P<h>\d+(?:[.,]\d{1,2})?)\s*"
    r"(?P<unit>centimet(?:er|re)s?|zentimetern?|cm|millimet(?:er|re)s?|mm|met(?:er|re)s?|metern?|m)"
    r"(?!\s*[²³23^/])(?![A-Za-z0-9äöüßÄÖÜ])",
    re.IGNORECASE,
)

_EN_UNITS: Dict[str, int] = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4,
    "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_EN_TENS: Dict[str, int] = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}

_WORD_LEN_RE = re.compile(
    r"\b(?P<words>(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[\s-]+(?:one|two|three|four|five|six|seven|eight|nine))?|"
    r"one\s+hundred(?:\s+and)?\s+(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[\s-]+(?:one|two|three|four|five|six|seven|eight|nine))?|"
    r"ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|one|two|three|four|five|six|seven|eight|nine)|"
    r"(?:zero|one|two|three)\s+point\s+(?:zero|one|two|three|four|five|six|seven|eight|nine)(?:\s+(?:zero|one|two|three|four|five|six|seven|eight|nine))?))\s+"
    r"(?P<unit>centimet(?:er|re)s?|cm|met(?:er|re)s?|m)\b(?!\s*[²³23^/])",
    re.IGNORECASE,
)


def _parse_en_word_number(words: str) -> Optional[float]:
    w = re.sub(r"[\s-]+", " ", words.strip().lower())
    if " point " in w:
        lhs, rhs = w.split(" point ", 1)
        if lhs not in _EN_UNITS:
            return None
        digits: List[str] = []
        for tok in rhs.split():
            if tok not in _EN_UNITS or _EN_UNITS[tok] >= 10:
                return None
            digits.append(str(_EN_UNITS[tok]))
        if not digits:
            return None
        return float(f"{_EN_UNITS[lhs]}.{''.join(digits)}")
    total = 0
    rest = w
    if rest.startswith("one hundred"):
        total += 100
        rest = rest[len("one hundred") :].strip()
        if rest.startswith("and "):
            rest = rest[4:].strip()
    if not rest:
        return float(total) if total else None
    parts = rest.split()
    if len(parts) == 1:
        if parts[0] in _EN_TENS:
            return float(total + _EN_TENS[parts[0]])
        if parts[0] in _EN_UNITS:
            return float(total + _EN_UNITS[parts[0]])
        return None
    if len(parts) == 2 and parts[0] in _EN_TENS and parts[1] in _EN_UNITS and _EN_UNITS[parts[1]] < 10:
        return float(total + _EN_TENS[parts[0]] + _EN_UNITS[parts[1]])
    return None


def _to_cm(raw_num: float, unit_str: str) -> Tuple[float, str]:
    u = unit_str.strip().lower()
    if u in ("mm", "millimeter", "millimeters", "millimetre", "millimetres"):
        return round(raw_num / 10.0, 1), "mm"
    if u in ("m", "meter", "meters", "metre", "metres", "metern"):
        return round(raw_num * 100.0, 1), "m"
    return round(raw_num, 1), "cm"


def _iter_length_hits(clause: str) -> List[Dict[str, Any]]:
    """Return ordered, non-overlapping length hits within a single clause."""
    hits: List[Dict[str, Any]] = []
    occupied: List[Tuple[int, int]] = []

    def _overlaps(s: int, e: int) -> bool:
        return any(not (e <= os_ or s >= oe) for os_, oe in occupied)

    # 1. Dimension pairs where unit sits at end: "68 x 195 cm" -> first number is width
    for m in _DIM_PAIR_UNIT_END_RE.finditer(clause):
        s, e = m.start(), m.end()
        if _overlaps(s, e):
            continue
        w_val = float(m.group("w").replace(",", "."))
        val_cm, canon_u = _to_cm(w_val, m.group("unit"))
        occupied.append((s, e))
        hits.append(
            {
                "start": s,
                "end": e,
                "value_cm": val_cm,
                "raw_unit": canon_u,
                "raw_value_text": m.group(0),
                "is_dim_pair": True,
            }
        )

    # 2. Standard numeric measurements & compound metres ("1 m 98")
    for m in _LEN_MATCH_RE.finditer(clause):
        s, e = m.start(), m.end()
        if _overlaps(s, e):
            continue
        if m.group("comp_m") is not None:
            val_cm = round(int(m.group("comp_m")) * 100.0 + int(m.group("comp_cm")), 1)
            canon_u = "m"
        else:
            raw_num = float(m.group("num").replace(",", "."))
            val_cm, canon_u = _to_cm(raw_num, m.group("unit"))
        occupied.append((s, e))
        hits.append(
            {
                "start": s,
                "end": e,
                "value_cm": val_cm,
                "raw_unit": canon_u,
                "raw_value_text": m.group(0),
                "is_dim_pair": False,
            }
        )

    # 3. Spelled-out English number + explicit unit ("fifty-eight centimetres")
    for m in _WORD_LEN_RE.finditer(clause):
        s, e = m.start(), m.end()
        if _overlaps(s, e):
            continue
        parsed = _parse_en_word_number(m.group("words"))
        if parsed is None:
            continue
        val_cm, canon_u = _to_cm(parsed, m.group("unit"))
        occupied.append((s, e))
        hits.append(
            {
                "start": s,
                "end": e,
                "value_cm": val_cm,
                "raw_unit": canon_u,
                "raw_value_text": m.group(0),
                "is_dim_pair": False,
            }
        )

    hits.sort(key=lambda h: h["start"])
    return hits


def _split_segment_into_clauses(text: str) -> List[Tuple[int, int]]:
    """Split ONE segment into verbatim `(start, end)` clause spans without altering characters."""
    if not text or not text.strip():
        return []
    # Step 1: Split on sentence boundaries, ellipsis, semicolons, newlines, question/exclamation marks
    raw_spans: List[Tuple[int, int]] = []
    cur = 0
    for m in re.finditer(r"(?:\.\.\.|[;!\n]+|\?(?:\s+|$)|(?<!\d)\.(?:\s+|$))", text):
        end_idx = m.end()
        # Keep '?' attached to the preceding clause so question filtering sees it!
        if text[m.start()] == "?":
            raw_spans.append((cur, m.start() + 1))
        else:
            raw_spans.append((cur, m.start()))
        cur = end_idx
    if cur < len(text):
        raw_spans.append((cur, len(text)))

    # Step 2: Within each sentence, split at reversal cues (when preceded by a measurement)
    # and at comma/conjunction boundaries when BOTH sides carry length measurements.
    refined: List[Tuple[int, int]] = []
    for s, e in raw_spans:
        chunk = text[s:e]
        if not chunk.strip():
            continue
        hits = _iter_length_hits(chunk)
        if len(hits) <= 1:
            refined.append((s, e))
            continue

        # Find split points between consecutive hits
        cut_offsets: List[int] = [0]
        for i in range(len(hits) - 1):
            prev_end = hits[i]["end"]
            next_start = hits[i + 1]["start"]
            next_end = hits[i + 1]["end"]
            # Do NOT split when the next hit is an explicit +/- tolerance belonging to hits[i]!
            tol_m = _EXPLICIT_TOLERANCE_RE.match(chunk[prev_end:])
            if tol_m and (prev_end + tol_m.end()) >= next_end:
                continue
            between = chunk[prev_end:next_start]
            rev_m = _REVERSAL_SPLIT_RE.search(between)
            if rev_m:
                cut_offsets.append(prev_end + rev_m.start())
                continue
            sep_m = re.search(r"(?:(?<!\d),\s*|\s+(?:and|und|but|aber)\s+)", between, re.IGNORECASE)
            if sep_m:
                # Start next clause after the separator
                cut_offsets.append(prev_end + sep_m.end())
                continue
            # Adjacent measurements separated by whitespace (e.g. "Türbreite 68 cm Deckenhöhe 1,98 m")
            if between.strip():
                cut_offsets.append(prev_end)
        cut_offsets.append(len(chunk))

        for j in range(len(cut_offsets) - 1):
            cs = s + cut_offsets[j]
            ce = s + cut_offsets[j + 1]
            if text[cs:ce].strip():
                refined.append((cs, ce))

    return refined


def _classify_metric(
    clause: str,
    hit: Dict[str, Any],
    last_metric: Optional[str],
) -> Optional[str]:
    """Classify a matched measurement into doorway_width_cm, ceiling_height_cm, or stair_turn_cm."""
    val_cm = float(hit["value_cm"])
    hs = hit["start"]

    # Find closest explicit access keyword in this clause
    candidates: List[Tuple[int, str]] = []
    for metric, pat in (
        (METRIC_STAIR_TURN, _STAIR_RE),
        (METRIC_CEILING_HEIGHT, _CEILING_RE),
        (METRIC_DOORWAY_WIDTH, _DOORWAY_RE),
    ):
        for m in pat.finditer(clause):
            dist = min(abs(hs - m.end()), abs(m.start() - hs))
            candidates.append((dist, metric))

    if candidates:
        candidates.sort(key=lambda x: x[0])
        chosen = candidates[0][1]
        lo, hi = METRIC_BOUNDS_CM[chosen]
        return chosen if (lo <= val_cm <= hi) else None

    # No explicit keyword in this clause:
    # 1) Carry over metric from an earlier guess/measurement in the conversation (e.g. late reversal)
    if last_metric in METRIC_BOUNDS_CM:
        lo, hi = METRIC_BOUNDS_CM[last_metric]
        if last_metric == METRIC_DOORWAY_WIDTH and 25.0 <= val_cm <= 140.0:
            return METRIC_DOORWAY_WIDTH
        if last_metric == METRIC_STAIR_TURN and 30.0 <= val_cm <= 160.0:
            return METRIC_STAIR_TURN
        if last_metric == METRIC_CEILING_HEIGHT and 140.0 <= val_cm <= 380.0:
            return METRIC_CEILING_HEIGHT
        if lo <= val_cm <= hi and _MEASURED_CUE_RE.search(clause):
            return last_metric

    # 2) Bare measurement fallback by physical range (e.g. Astra M-0331 rep says "58 centimetres")
    if 25.0 <= val_cm <= 135.0:
        return METRIC_DOORWAY_WIDTH
    if hit.get("is_dim_pair"):
        # Unlabelled "2.40 x 3.00 m" is likely room floor footprint, not ceiling height
        return None
    if 140.0 <= val_cm <= 350.0:
        return METRIC_CEILING_HEIGHT
    return None


def _is_non_access_measurement(clause: str, hit: Dict[str, Any]) -> bool:
    """Reject equipment/crate/tank/neighbour-distance numbers that are not house passage measurements."""
    before = clause[: hit["start"]]
    after = clause[hit["end"] :]
    # If an explicit access keyword appears in the clause AND is closer than a non-access keyword, keep it.
    has_access_kw = bool(_DOORWAY_RE.search(clause) or _CEILING_RE.search(clause) or _STAIR_RE.search(clause))
    if _NON_ACCESS_AFTER_RE.search(after):
        return True
    if _NON_ACCESS_BEFORE_RE.search(before):
        # Allow "Doorway for the heat pump is 58 cm" where an access subject precedes "for the <equipment>"
        if has_access_kw and re.search(r"\b(?:for|für|fuer)\s+(?:the|die|den|das|a|ein(?:e|en)?)\b", before, re.IGNORECASE):
            return False
        return True
    return False


def _normalize_segments_input(segments: Any) -> List[Dict[str, Any]]:
    if segments is None:
        return []
    if isinstance(segments, dict) and isinstance(segments.get("segments"), list):
        raw_list = segments["segments"]
    elif isinstance(segments, (list, tuple)):
        raw_list = list(segments)
    else:
        return []
    out: List[Dict[str, Any]] = []
    for item in raw_list:
        if isinstance(item, dict):
            out.append(item)
        elif isinstance(item, str):
            out.append({"text": item})
    return out


def parse_access_measurements(segments: Sequence[Dict[str, Any]] | Dict[str, Any]) -> List[AccessMeasurement]:
    """Deterministically extract EN + DE access measurements with single-segment verbatim quotes.

    Rules:
    - Extracts `doorway_width_cm`, `ceiling_height_cm`, and `stair_turn_cm`.
    - Supports EN + DE phrasing ("58 centimetres", "58 cm", "0.58 m", "0,58 m", "doorway is 62 cm",
      "Türbreite 68 cm", "ceiling height 1.98 m", "Deckenhöhe 195 cm", "Deckenhöhe 1,98 m",
      "stair turn 82 cm", "Treppenwendung 82 cm").
    - Never extracts from unanswered questions.
    - Every `quote` is an exact verbatim substring of ONE segment (never joined across segments).
    - Preserves full chronological list so `evaluate_sofa_test` can resolve revision chains.
    """
    norm_segs = _normalize_segments_input(segments)
    results: List[AccessMeasurement] = []
    last_metric: Optional[str] = None

    for seg_idx, seg in enumerate(norm_segs):
        text = str(seg.get("text") or "")
        if not text.strip():
            continue
        turn_id = seg.get("turn_id") or seg.get("line_id")
        if turn_id is not None:
            turn_id = str(turn_id)
        speaker = seg.get("speaker") or seg.get("speaker_raw")
        if speaker is not None:
            speaker = str(speaker)
        raw_ts = seg.get("timeSeconds")
        if raw_ts is None:
            raw_ts = seg.get("ts_sec")
        if raw_ts is None:
            raw_ts = seg.get("time_seconds")
        time_sec: Optional[float] = None
        if raw_ts is not None and not isinstance(raw_ts, bool):
            try:
                time_sec = float(raw_ts)
            except (TypeError, ValueError):
                time_sec = None

        clauses = _split_segment_into_clauses(text)
        for cs, ce in clauses:
            clause = text[cs:ce]
            stripped_clause = clause.strip()
            if not stripped_clause:
                continue
            # Hard guard: questions never produce physical measurements
            if "?" in stripped_clause:
                continue
            if _QUESTION_START_RE.search(stripped_clause) and not _MEASURED_CUE_RE.search(stripped_clause):
                continue

            hits = _iter_length_hits(clause)
            if not hits:
                # Update carried metric if a standalone clause names the topic (e.g. "Let me check the cellar doorway.")
                if _STAIR_RE.search(clause):
                    last_metric = METRIC_STAIR_TURN
                elif _CEILING_RE.search(clause):
                    last_metric = METRIC_CEILING_HEIGHT
                elif _DOORWAY_RE.search(clause):
                    last_metric = METRIC_DOORWAY_WIDTH
                continue

            # Track tolerance matches so "+/- 2 cm" is not re-emitted as a separate measurement
            skip_until = -1
            for hit in hits:
                if hit["start"] < skip_until:
                    continue
                if _is_non_access_measurement(clause, hit):
                    continue
                metric = _classify_metric(clause, hit, last_metric)
                if metric is None:
                    continue

                # Check for explicit tolerance right after the value ("+/- 2 cm")
                after_hit = clause[hit["end"] :]
                tol_m = _EXPLICIT_TOLERANCE_RE.search(after_hit)
                explicit_tol_cm: Optional[float] = None
                if tol_m:
                    tol_num = float(tol_m.group(1).replace(",", "."))
                    explicit_tol_cm, _ = _to_cm(tol_num, tol_m.group(2))
                    skip_until = hit["end"] + tol_m.end()

                has_hedge = bool(_HEDGE_RE.search(clause))
                has_measured_cue = bool(_MEASURED_CUE_RE.search(clause))
                is_estimate = has_hedge and not has_measured_cue
                is_measured = not is_estimate
                if explicit_tol_cm is not None:
                    tolerance_cm = explicit_tol_cm
                elif is_estimate:
                    tolerance_cm = 5.0
                else:
                    tolerance_cm = 0.0

                quote = _clean_quote_span(text, cs, ce)
                if not quote:
                    quote = hit["raw_value_text"].strip()
                # Final safety check: guarantee quote is strictly verbatim in this ONE segment
                if quote not in text:
                    quote = hit["raw_value_text"].strip()

                results.append(
                    AccessMeasurement(
                        metric=metric,
                        value_cm=float(hit["value_cm"]),
                        tolerance_cm=float(tolerance_cm),
                        quote=quote,
                        turn_id=turn_id,
                        speaker=speaker,
                        timeSeconds=time_sec,
                        is_estimate=is_estimate,
                        is_measured=is_measured,
                        segment_index=seg_idx,
                        raw_unit=str(hit["raw_unit"]),
                        raw_value_text=str(hit["raw_value_text"]),
                    )
                )
                last_metric = metric

    return results


# ---------------------------------------------------------------------------
# Firm product sheet & active photo normalization
# ---------------------------------------------------------------------------

def load_default_firm_specs() -> Dict[str, Any]:
    """Load default installer bounds from `sample_firm_sheet.json` without mutating disk."""
    if FIRM_SHEET_PATH.exists():
        return json.loads(FIRM_SHEET_PATH.read_text(encoding="utf-8"))
    return {
        "firm_id": "sample_firm_01",
        "firm_label": "Sample Installer Firm (Demo Product Sheet)",
        "is_sample_demo_data": True,
        "specs": {
            "min_doorway_width_cm": {
                "label": "Minimum clear doorway width for indoor HP / tank delivery (cm)",
                "value": DEFAULT_MIN_DOORWAY_WIDTH_CM,
                "unit": "cm",
                "product": "Sample Heat Pump Indoor Unit + Tank",
                "editable_by_firm": True,
            },
            "buffer_tank_min_ceiling_cm": {
                "label": "Minimum cellar ceiling height to tilt standard tank upright (cm)",
                "value": DEFAULT_MIN_CELLAR_HEIGHT_CM,
                "unit": "cm",
                "product": "Sample 300L Heat Pump Buffer Cylinder",
                "editable_by_firm": True,
            },
        },
    }


def _extract_spec_float(source: Dict[str, Any], keys: Sequence[str], default: float) -> Tuple[float, Optional[str], str]:
    """Read numeric spec value from either flat dict or `sample_firm_sheet.json` nested `specs`."""
    specs = source.get("specs") if isinstance(source.get("specs"), dict) else {}
    for k in keys:
        if k in source and source[k] is not None and not isinstance(source[k], (dict, bool)):
            try:
                return float(source[k]), k, ""
            except (TypeError, ValueError):
                pass
        if k in specs:
            entry = specs[k]
            if isinstance(entry, dict) and entry.get("value") is not None:
                try:
                    return float(entry["value"]), k, str(entry.get("product") or "")
                except (TypeError, ValueError):
                    pass
            elif entry is not None and not isinstance(entry, bool):
                try:
                    return float(entry), k, ""
                except (TypeError, ValueError):
                    pass
    return float(default), None, ""


def _resolve_specs(
    firm_specs: Optional[Dict[str, Any]],
    custom_crate_width_cm: Optional[float],
) -> Dict[str, Any]:
    default_sheet = load_default_firm_specs()
    src = firm_specs if isinstance(firm_specs, dict) else default_sheet

    door_default, _, door_prod_def = _extract_spec_float(
        default_sheet, ("min_doorway_width_cm",), DEFAULT_MIN_DOORWAY_WIDTH_CM
    )
    ceil_default, _, ceil_prod_def = _extract_spec_float(
        default_sheet, ("min_cellar_height_cm", "buffer_tank_min_ceiling_cm"), DEFAULT_MIN_CELLAR_HEIGHT_CM
    )

    door_req, door_key, door_prod = _extract_spec_float(src, ("min_doorway_width_cm",), door_default)
    ceil_req, ceil_key, ceil_prod = _extract_spec_float(
        src, ("min_cellar_height_cm", "buffer_tank_min_ceiling_cm"), ceil_default
    )
    is_custom_crate = custom_crate_width_cm is not None
    if is_custom_crate:
        door_req = float(custom_crate_width_cm)
        if door_req <= 0:
            raise ValueError("custom_crate_width_cm must be > 0")
        door_key = "custom_crate_width_cm"
        door_prod = f"Custom crate width ({_fmt_cm(door_req)} cm)"
    else:
        door_key = door_key or "min_doorway_width_cm"
        door_prod = door_prod or door_prod_def or "Sample Heat Pump Indoor Unit + Tank"

    stair_req, stair_key, _ = _extract_spec_float(src, ("min_stair_turn_cm",), door_req)
    firm_label = str(src.get("firm_label") or default_sheet.get("firm_label") or "Sample Installer Firm")

    return {
        "firm_id": str(src.get("firm_id") or default_sheet.get("firm_id") or "sample_firm_01"),
        "firm_label": firm_label,
        "min_doorway_width_cm": round(door_req, 1),
        "min_cellar_height_cm": round(ceil_req, 1),
        "min_stair_turn_cm": round(stair_req, 1),
        "vaulted_ceiling_hard_min_cm": VAULTED_CEILING_HARD_MIN_CM,
        "doorway_spec_key": door_key,
        "ceiling_spec_key": ceil_key or "buffer_tank_min_ceiling_cm",
        "stair_spec_key": stair_key or door_key,
        "doorway_product": door_prod,
        "ceiling_product": ceil_prod or ceil_prod_def or "Sample 300L Heat Pump Buffer Cylinder",
        "is_custom_crate_override": is_custom_crate,
        "spec_source": "custom_crate_width_override" if is_custom_crate else firm_label,
    }


_ACCESS_PHOTO_KW_RE = re.compile(
    r"(?:narrow[_\s-]?passage|passage|doorway|door|tuer|tür|cellar|basement|keller|"
    r"stair|treppe|corridor|hallway|flur|indoor[_\s-]?hp|heating[_\s-]?room|"
    r"boiler[_\s-]?room|access|clearance|ceiling|decke|vault|gewölbe|gewoelbe|engstelle)",
    re.IGNORECASE,
)

_NON_ACCESS_CATS = {
    "roof_tile",
    "roof_surface",
    "solar_thermal",
    "meter_cabinet",
    "hak_connection_box",
    "scaffolding",
    "outdoor_hp_location",
    "existing_wallbox",
    "heating_nameplate",
    "unusable",
}


def _normalize_active_photos(active_photos: Optional[Sequence[Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Normalize active photos to visual-context metadata ONLY (never reads any guessed dimensions!).

    Returns `(access_photos, all_usable_active_photos)`.
    Superseded photos (`status == "superseded"`) are strictly excluded.
    """
    if not active_photos:
        return [], []

    access_photos: List[Dict[str, Any]] = []
    usable_photos: List[Dict[str, Any]] = []

    for idx, raw in enumerate(active_photos):
        if raw is None:
            continue
        if isinstance(raw, str):
            item: Dict[str, Any] = {"photo_id": "", "file": raw, "status": "active", "object_label": ""}
        elif hasattr(raw, "to_dict") and callable(raw.to_dict):
            item = dict(raw.to_dict())
        elif isinstance(raw, dict):
            item = dict(raw)
        else:
            continue

        status = str(item.get("status") or "active").strip().lower()
        if status == "superseded":
            continue

        triage = item.get("triage") if isinstance(item.get("triage"), dict) else {}
        photo_id = str(item.get("photo_id") or "").strip()
        file_name = str(item.get("file") or item.get("filename") or "").strip()
        if not photo_id and not file_name:
            continue

        object_label = str(item.get("object_label") or "").strip()
        category = str(item.get("category") or triage.get("category") or item.get("scene") or "").strip().lower()
        receipt_text = str(item.get("receipt_text") or item.get("one_line_reason") or "").strip()
        hazards = list(item.get("hazards") or []) + list(triage.get("hazards") or [])
        label = str(item.get("label") or "").strip()

        blob = " ".join(
            part
            for part in (file_name, object_label, category, receipt_text, label, " ".join(str(h) for h in hazards))
            if part
        )
        is_access = bool(_ACCESS_PHOTO_KW_RE.search(blob))
        is_clearly_non_access = (category in _NON_ACCESS_CATS) and not is_access

        # STRICT GUARDRAIL: copy ONLY visual context fields (NEVER copy any photo-guessed width/height!)
        clean_photo = {
            "photo_id": photo_id or None,
            "file": file_name or None,
            "object_label": object_label or "primary",
            "category": category or ("access_context" if is_access else "unclassified"),
            "role": "visual_context_only",
            "dimensions_inferred_from_photo": False,
        }
        if is_access:
            access_photos.append(clean_photo)
        if not is_clearly_non_access:
            usable_photos.append(clean_photo)

    return access_photos, usable_photos


def _coerce_measurements(measurements: Any) -> List[AccessMeasurement]:
    """Accept `AccessMeasurement` objects, measurement dicts, or raw transcript segments."""
    if not measurements:
        return []
    if isinstance(measurements, dict) and isinstance(measurements.get("segments"), list):
        return parse_access_measurements(measurements["segments"])
    if not isinstance(measurements, (list, tuple)):
        return []

    raw_items = list(measurements)
    if raw_items and all(isinstance(x, dict) and "text" in x and "metric" not in x for x in raw_items):
        return parse_access_measurements(raw_items)

    out: List[AccessMeasurement] = []
    for idx, item in enumerate(raw_items):
        if isinstance(item, AccessMeasurement):
            out.append(item)
        elif isinstance(item, dict) and item.get("metric") in VALID_METRICS and item.get("value_cm") is not None:
            out.append(
                AccessMeasurement(
                    metric=str(item["metric"]),
                    value_cm=float(item["value_cm"]),
                    tolerance_cm=float(item.get("tolerance_cm", 0.0)),
                    quote=str(item.get("quote") or ""),
                    turn_id=item.get("turn_id"),
                    speaker=item.get("speaker"),
                    timeSeconds=item.get("timeSeconds"),
                    is_estimate=bool(item.get("is_estimate", False)),
                    is_measured=bool(item.get("is_measured", not bool(item.get("is_estimate", False)))),
                    segment_index=int(item.get("segment_index", idx)),
                    raw_unit=str(item.get("raw_unit") or "cm"),
                    raw_value_text=str(item.get("raw_value_text") or ""),
                )
            )
    return out


def _resolve_revision_chain(items: List[AccessMeasurement]) -> Tuple[AccessMeasurement, List[Dict[str, Any]]]:
    """Select authoritative measurement per metric:
    - Explicit measurements beat rough guesses.
    - Among measurements of equal certainty, the chronologically latest reading wins.
    - Returns `(winner, revision_history)`.
    """
    ordered = sorted(
        enumerate(items),
        key=lambda pair: (
            pair[1].segment_index,
            pair[1].timeSeconds if pair[1].timeSeconds is not None else float(pair[0]),
            pair[0],
        ),
    )
    winner_pos = 0
    for pos, (_, meas) in enumerate(ordered):
        _, cur_win = ordered[winner_pos]
        if meas.is_measured and not cur_win.is_measured:
            winner_pos = pos
        elif meas.is_measured == cur_win.is_measured:
            winner_pos = pos

    winner = ordered[winner_pos][1]
    history: List[Dict[str, Any]] = []
    for pos, (_, meas) in enumerate(ordered):
        entry = meas.to_dict()
        entry["superseded"] = pos != winner_pos
        history.append(entry)
    return winner, history


def _make_evidence_sig(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Core Sofa Test evaluator
# ---------------------------------------------------------------------------

def evaluate_sofa_test(
    measurements: Sequence[AccessMeasurement | Dict[str, Any]] | None,
    firm_specs: Optional[Dict[str, Any]] = None,
    active_photos: Optional[Sequence[Any]] = None,
    custom_crate_width_cm: Optional[float] = None,
) -> Dict[str, Any]:
    """Evaluate physical delivery clearance ("The Sofa Test: Does it fit through the door?").

    STRICT GUARDRAIL: Never infers dimensions from photos alone. If an access/narrow-passage
    photo exists without any measurement, returns `status="measure_needed"` with a quiet
    `"measure_request"` cue (`vibrate=False`).
    """
    resolved_specs = _resolve_specs(firm_specs, custom_crate_width_cm)
    access_photos, usable_photos = _normalize_active_photos(active_photos)
    linked_photos = access_photos if access_photos else usable_photos
    parsed = _coerce_measurements(measurements)

    # Case 1: No measurements yet -> NEVER guess from photo pixels!
    if not parsed:
        if access_photos:
            photo_refs = [
                {
                    "type": "photo",
                    **({"photo_id": p["photo_id"]} if p.get("photo_id") else {}),
                    **({"file": p["file"]} if p.get("file") else {}),
                    "object_label": p["object_label"],
                }
                for p in access_photos
            ]
            cue_text = (
                "Narrow passage or access photo captured without a measurement. "
                "Measure clear width or ceiling height with tape or laser and speak the reading "
                "(dimensions are never guessed from photos)."
            )
            ev_sig = _make_evidence_sig({"cue": "measure_request", "photos": photo_refs, "specs": resolved_specs})
            quiet_cue = {
                "hint_key": "sofa_test:measure_request",
                "evidence_sig": ev_sig,
                "type": "measure_request",
                "cue": "measure_request",
                "status": "measure_needed",
                "tier": "quiet_cue",
                "vibrate": False,
                "priority": "medium",
                "urgency": "now",
                "private_to_rep": True,
                "speak_aloud": False,
                "silent_text": cue_text,
                "why_it_matters": "A photo shows access context only; a tape or laser reading is required to check equipment clearance.",
                "remediation_action": "Measure clear doorway width or cellar ceiling height and speak the value aloud.",
                "evidence_refs": photo_refs,
            }
            return {
                "status": "measure_needed",
                "blocker_codes": [],
                "checks": {},
                "private_phone_hint": cue_text,
                "private_phone_hints": [cue_text],
                "on_site_hints": [quiet_cue],
                "quiet_cues": [quiet_cue],
                "planner_notes": [
                    "Access photo present without a spoken or entered measurement: confirm clear passage dimensions before ordering."
                ],
                "flags": [],
                "photo_dimension_inference_blocked": True,
                "specs_used": resolved_specs,
                "planner_evidence": {
                    "feature": "sofa_test_access_clearance",
                    "status": "measure_needed",
                    "blocker_codes": [],
                    "crate_spec": {
                        "spec_key": resolved_specs["doorway_spec_key"],
                        "required_doorway_width_cm": resolved_specs["min_doorway_width_cm"],
                        "required_cellar_height_cm": resolved_specs["min_cellar_height_cm"],
                        "vaulted_ceiling_hard_min_cm": resolved_specs["vaulted_ceiling_hard_min_cm"],
                        "required_stair_turn_cm": resolved_specs["min_stair_turn_cm"],
                        "product": resolved_specs["doorway_product"],
                        "source": resolved_specs["spec_source"],
                        "is_custom_override": resolved_specs["is_custom_crate_override"],
                    },
                    "measurements": [],
                    "linked_photos": access_photos,
                    "photo_dimensions_inferred": False,
                },
            }

        return {
            "status": "no_data",
            "blocker_codes": [],
            "checks": {},
            "private_phone_hint": None,
            "private_phone_hints": [],
            "on_site_hints": [],
            "quiet_cues": [],
            "planner_notes": [],
            "flags": [],
            "photo_dimension_inference_blocked": True,
            "specs_used": resolved_specs,
            "planner_evidence": {
                "feature": "sofa_test_access_clearance",
                "status": "no_data",
                "blocker_codes": [],
                "crate_spec": {
                    "spec_key": resolved_specs["doorway_spec_key"],
                    "required_doorway_width_cm": resolved_specs["min_doorway_width_cm"],
                    "required_cellar_height_cm": resolved_specs["min_cellar_height_cm"],
                    "vaulted_ceiling_hard_min_cm": resolved_specs["vaulted_ceiling_hard_min_cm"],
                    "required_stair_turn_cm": resolved_specs["min_stair_turn_cm"],
                    "product": resolved_specs["doorway_product"],
                    "source": resolved_specs["spec_source"],
                    "is_custom_override": resolved_specs["is_custom_crate_override"],
                },
                "measurements": [],
                "linked_photos": [],
                "photo_dimensions_inferred": False,
            },
        }

    # Case 2: Evaluate each measured metric with revision-chain resolution
    by_metric: Dict[str, List[AccessMeasurement]] = {}
    for m in parsed:
        if m.metric in VALID_METRICS:
            by_metric.setdefault(m.metric, []).append(m)

    checks: Dict[str, Dict[str, Any]] = {}
    blocker_codes: List[str] = []
    private_phone_hints: List[str] = []
    on_site_hints: List[Dict[str, Any]] = []
    planner_notes: List[str] = []
    flags: List[Dict[str, Any]] = []
    evidence_measurements: List[Dict[str, Any]] = []
    overall_status = "no_data"

    photo_ev_refs = [
        {
            "type": "photo",
            **({"photo_id": p["photo_id"]} if p.get("photo_id") else {}),
            **({"file": p["file"]} if p.get("file") else {}),
            "object_label": p["object_label"],
        }
        for p in linked_photos
    ]

    for metric in VALID_METRICS:
        group = by_metric.get(metric)
        if not group:
            continue
        winner, rev_history = _resolve_revision_chain(group)
        measured_cm = round(float(winner.value_cm), 1)

        if metric == METRIC_DOORWAY_WIDTH:
            required_cm = resolved_specs["min_doorway_width_cm"]
            spec_key = resolved_specs["doorway_spec_key"]
            product_label = resolved_specs["doorway_product"]
            label_title = "Doorway"
        elif metric == METRIC_CEILING_HEIGHT:
            required_cm = resolved_specs["min_cellar_height_cm"]
            spec_key = resolved_specs["ceiling_spec_key"]
            product_label = resolved_specs["ceiling_product"]
            label_title = "Ceiling height"
        else:
            required_cm = resolved_specs["min_stair_turn_cm"]
            spec_key = resolved_specs["stair_spec_key"]
            product_label = resolved_specs["doorway_product"]
            label_title = "Stair turn"

        margin_cm = round(measured_cm - required_cm, 1)
        vaulted_blocker = (
            metric == METRIC_CEILING_HEIGHT and measured_cm < VAULTED_CEILING_HARD_MIN_CM
        )

        metric_codes: List[str] = []
        hint_text: Optional[str] = None
        planner_note: Optional[str] = None
        remediation_action: Optional[str] = None

        if vaulted_blocker:
            m_status = "clearance_blocked"
            metric_codes.append("cellar_height_too_low")
            deficit_req = abs(margin_cm) if margin_cm < 0 else round(VAULTED_CEILING_HARD_MIN_CM - measured_cm, 1)
            hint_text = (
                f"Ceiling height is {_fmt_cm(deficit_req)} cm below minimum "
                f"({_fmt_cm(measured_cm)} cm vs {_fmt_cm(max(required_cm, VAULTED_CEILING_HARD_MIN_CM))} cm) "
                f"and under 170 cm vaulted-cellar limit. Confirm alternate room or low-height equipment."
            )
            remediation_action = "Confirm alternate indoor installation room or low-height equipment before quoting."
            planner_note = (
                f"BLOCKER (cellar_height_too_low): Measured ceiling height {_fmt_cm(measured_cm)} cm is under "
                f"170 cm vaulted-cellar floor (firm tank spec: {_fmt_cm(required_cm)} cm; quote: '{winner.quote}')."
            )
        elif margin_cm < 0:
            m_status = "clearance_blocked"
            deficit = abs(margin_cm)
            if metric == METRIC_DOORWAY_WIDTH:
                metric_codes.append("doorway_clearance_blocked")
                hint_text = (
                    f"Doorway is {_fmt_cm(deficit)} cm below minimum "
                    f"({_fmt_cm(measured_cm)} cm vs {_fmt_cm(required_cm)} cm). Confirm alternate route."
                )
                remediation_action = "Confirm alternate delivery route, door-frame removal, or narrower indoor unit."
            elif metric == METRIC_CEILING_HEIGHT:
                metric_codes.append("ceiling_height_below_tank_min")
                hint_text = (
                    f"Ceiling height is {_fmt_cm(deficit)} cm below minimum "
                    f"({_fmt_cm(measured_cm)} cm vs {_fmt_cm(required_cm)} cm). Confirm low-profile tank or alternate room."
                )
                remediation_action = "Confirm low-profile buffer tank or alternate installation room."
            else:
                metric_codes.append("stair_turn_clearance_blocked")
                hint_text = (
                    f"Stair turn is {_fmt_cm(deficit)} cm below minimum "
                    f"({_fmt_cm(measured_cm)} cm vs {_fmt_cm(required_cm)} cm). Confirm alternate route."
                )
                remediation_action = "Confirm alternate delivery route or split-crate handling."
            planner_note = (
                f"BLOCKER ({metric_codes[0]}): {label_title} measured {_fmt_cm(measured_cm)} cm vs "
                f"{_fmt_cm(required_cm)} cm required ({_fmt_cm(deficit)} cm deficit; quote: '{winner.quote}')."
            )
        elif margin_cm < TIGHT_MARGIN_UPPER_CM:
            m_status = "tight_confirm"
            planner_note = (
                f"Tight clearance on {label_title.lower()}: {_fmt_cm(measured_cm)} cm vs "
                f"{_fmt_cm(required_cm)} cm required (+{_fmt_cm(margin_cm)} cm margin, under 5 cm buffer; "
                f"quote: '{winner.quote}'). Planner to verify packaging width and door-frame trim before delivery."
            )
            remediation_action = f"Confirm exact clear {label_title.lower()} including door stop and trim before delivery."
        else:
            m_status = "clearance_ok"
            planner_note = (
                f"Clearance OK on {label_title.lower()}: {_fmt_cm(measured_cm)} cm vs "
                f"{_fmt_cm(required_cm)} cm required (+{_fmt_cm(margin_cm)} cm margin; quote: '{winner.quote}')."
            )

        if _STATUS_SEVERITY[m_status] > _STATUS_SEVERITY[overall_status]:
            overall_status = m_status
        for code in metric_codes:
            if code not in blocker_codes:
                blocker_codes.append(code)

        transcript_ev = {
            "type": "transcript",
            "quote": winner.quote,
            "turn_id": winner.turn_id,
            "speaker": winner.speaker,
            "timeSeconds": winner.timeSeconds,
            "metric": metric,
            "measured_cm": measured_cm,
            "tolerance_cm": winner.tolerance_cm,
        }
        spec_ev = {
            "type": "firm_spec",
            "spec_key": spec_key,
            "required_cm": required_cm,
            "product": product_label,
            "source": resolved_specs["spec_source"],
        }
        all_ev_refs: List[Dict[str, Any]] = [transcript_ev, *photo_ev_refs, spec_ev]
        ev_sig = _make_evidence_sig(
            {
                "metric": metric,
                "measured_cm": measured_cm,
                "required_cm": required_cm,
                "quote": winner.quote,
                "photos": [p.get("photo_id") or p.get("file") for p in linked_photos],
            }
        )

        if hint_text:
            private_phone_hints.append(hint_text)
            on_site_hints.append(
                {
                    "hint_key": f"sofa_test:{metric}",
                    "evidence_sig": ev_sig,
                    "tier": "blocker_vibrate",
                    "vibrate": True,
                    "priority": "high",
                    "type": "clearance_blocked",
                    "urgency": "now",
                    "private_to_rep": True,
                    "speak_aloud": False,
                    "silent_text": hint_text,
                    "why_it_matters": (
                        f"Measured {label_title.lower()} ({_fmt_cm(measured_cm)} cm) does not clear "
                        f"{product_label} requirement ({_fmt_cm(required_cm)} cm)."
                    ),
                    "remediation_action": remediation_action,
                    "evidence_refs": all_ev_refs,
                }
            )
        elif m_status == "tight_confirm":
            on_site_hints.append(
                {
                    "hint_key": f"sofa_test:{metric}",
                    "evidence_sig": ev_sig,
                    "tier": "planner_note",
                    "vibrate": False,
                    "priority": "medium",
                    "type": "tight_confirm",
                    "urgency": "needs_review",
                    "private_to_rep": True,
                    "speak_aloud": False,
                    "silent_text": (
                        f"Tight {label_title.lower()} margin: +{_fmt_cm(margin_cm)} cm "
                        f"({_fmt_cm(measured_cm)} cm vs {_fmt_cm(required_cm)} cm). Confirm frame clearance."
                    ),
                    "why_it_matters": "Margin under 5 cm requires planner confirmation (never auto-cleared).",
                    "remediation_action": remediation_action,
                    "evidence_refs": all_ev_refs,
                }
            )

        if planner_note:
            planner_notes.append(planner_note)

        if m_status in ("clearance_blocked", "tight_confirm"):
            f_code = metric_codes[0] if metric_codes else f"{metric}_tight_confirm"
            flags.append(
                {
                    "type": "engineering_constraint",
                    "severity": "high" if m_status == "clearance_blocked" else "medium",
                    "code": f_code,
                    "text": hint_text or planner_note or "",
                    "evidence": all_ev_refs,
                    "retake_action": remediation_action,
                    "disposition": "unresolved",
                }
            )

        meas_summary = {
            "metric": metric,
            "status": m_status,
            "measured_cm": measured_cm,
            "required_cm": required_cm,
            "margin_cm": margin_cm,
            "tolerance_cm": winner.tolerance_cm,
            "quote": winner.quote,
            "turn_id": winner.turn_id,
            "speaker": winner.speaker,
            "timeSeconds": winner.timeSeconds,
            "is_estimate": winner.is_estimate,
            "is_measured": winner.is_measured,
            "blocker_codes": metric_codes,
            "private_phone_hint": hint_text,
            "planner_note": planner_note,
            "spec_key": spec_key,
            "product": product_label,
            "superseded_count": sum(1 for r in rev_history if r["superseded"]),
            "revision_history": rev_history,
            "linked_photos": linked_photos,
            "evidence_refs": all_ev_refs,
        }
        checks[metric] = meas_summary
        evidence_measurements.append(
            {
                "metric": metric,
                "measured_cm": measured_cm,
                "required_cm": required_cm,
                "margin_cm": margin_cm,
                "tolerance_cm": winner.tolerance_cm,
                "status": m_status,
                "quote": winner.quote,
                "turn_id": winner.turn_id,
                "speaker": winner.speaker,
                "timeSeconds": winner.timeSeconds,
                "superseded_count": meas_summary["superseded_count"],
                "revision_history": rev_history,
            }
        )

    return {
        "status": overall_status,
        "blocker_codes": blocker_codes,
        "checks": checks,
        "private_phone_hint": private_phone_hints[0] if private_phone_hints else None,
        "private_phone_hints": private_phone_hints,
        "on_site_hints": on_site_hints,
        "quiet_cues": [],
        "planner_notes": planner_notes,
        "flags": flags,
        "photo_dimension_inference_blocked": True,
        "specs_used": resolved_specs,
        "planner_evidence": {
            "feature": "sofa_test_access_clearance",
            "status": overall_status,
            "blocker_codes": blocker_codes,
            "crate_spec": {
                "spec_key": resolved_specs["doorway_spec_key"],
                "required_doorway_width_cm": resolved_specs["min_doorway_width_cm"],
                "required_cellar_height_cm": resolved_specs["min_cellar_height_cm"],
                "vaulted_ceiling_hard_min_cm": resolved_specs["vaulted_ceiling_hard_min_cm"],
                "required_stair_turn_cm": resolved_specs["min_stair_turn_cm"],
                "product": resolved_specs["doorway_product"],
                "source": resolved_specs["spec_source"],
                "is_custom_override": resolved_specs["is_custom_crate_override"],
            },
            "measurements": evidence_measurements,
            "linked_photos": linked_photos,
            "photo_dimensions_inferred": False,
        },
    }


# ---------------------------------------------------------------------------
# Consent-gated Gradium WAV helper (offline-mockable & live-runnable)
# ---------------------------------------------------------------------------

def run_sofa_test_with_gradium_wav(
    wav_bytes: bytes,
    *,
    consent_audio: bool = False,
    language: str = "en",
    firm_specs: Optional[Dict[str, Any]] = None,
    active_photos: Optional[Sequence[Any]] = None,
    custom_crate_width_cm: Optional[float] = None,
    prior_segments: Optional[Sequence[Dict[str, Any]]] = None,
    speaker: str = "Voice note",
    turn_id: Optional[str] = None,
    time_seconds: Optional[float] = None,
    visit_session: Optional[Any] = None,
    transcriber: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Transcribe a consented WAV voice note via `partners.gradium_transcribe_wav` and run The Sofa Test.

    Guardrails:
    - Requires strict boolean `consent_audio is True` before touching audio or calling Gradium.
    - Never fabricates timestamps (`timeSeconds` stays `None` when untimed).
    - Cleanly mockable offline (via `transcriber=` or patching `reonic.partners.gradium_transcribe_wav`)
      and runnable live when `GRADIUM_API_KEY` is configured.
    """
    resolved_photos: Optional[Sequence[Any]] = active_photos
    if resolved_photos is None and visit_session is not None and hasattr(visit_session, "active_records"):
        resolved_photos = visit_session.active_records()

    base_segments: List[Dict[str, Any]] = list(prior_segments or [])
    if not base_segments and visit_session is not None and isinstance(getattr(visit_session, "transcript", None), dict):
        base_segments = list(visit_session.transcript.get("segments") or [])

    if consent_audio is not True:
        prior_meas = parse_access_measurements(base_segments)
        return {
            "ok": False,
            "consent_required": True,
            "error": "Explicit audio consent (consent_audio=True) is required before transcribing voice notes.",
            "asr": {"mode": "blocked_no_consent", "text": ""},
            "transcript_segment": None,
            "measurements": [m.to_dict() for m in prior_meas],
            "evaluation": evaluate_sofa_test(
                prior_meas,
                firm_specs=firm_specs,
                active_photos=resolved_photos,
                custom_crate_width_cm=custom_crate_width_cm,
            ),
        }

    if not isinstance(wav_bytes, (bytes, bytearray)) or len(wav_bytes) == 0:
        prior_meas = parse_access_measurements(base_segments)
        return {
            "ok": False,
            "consent_required": False,
            "error": "wav_bytes must be non-empty WAV audio bytes.",
            "asr": {"mode": "invalid_audio", "text": ""},
            "transcript_segment": None,
            "measurements": [m.to_dict() for m in prior_meas],
            "evaluation": evaluate_sofa_test(
                prior_meas,
                firm_specs=firm_specs,
                active_photos=resolved_photos,
                custom_crate_width_cm=custom_crate_width_cm,
            ),
        }

    asr_fn = transcriber if transcriber is not None else partners.gradium_transcribe_wav
    asr_result = asr_fn(bytes(wav_bytes), language=language)
    asr_dict = dict(asr_result) if isinstance(asr_result, dict) else {"mode": "unknown", "text": str(asr_result or "")}
    text = str(asr_dict.get("text") or "").strip()

    new_segment: Optional[Dict[str, Any]] = None
    all_segments = list(base_segments)
    if text:
        if visit_session is not None and hasattr(visit_session, "append_turn"):
            new_segment = visit_session.append_turn(
                text,
                source="voice_note",
                speaker=speaker,
                time_seconds=time_seconds,
            )
            all_segments = list(visit_session.transcript.get("segments") or [])
        else:
            new_segment = {
                "turn_id": turn_id or f"vn_{uuid.uuid4().hex[:8]}",
                "source": "voice_note",
                "speaker": speaker,
                "timeSeconds": time_seconds,
                "text": text,
            }
            all_segments.append(new_segment)

    measurements = parse_access_measurements(all_segments)
    evaluation = evaluate_sofa_test(
        measurements,
        firm_specs=firm_specs,
        active_photos=resolved_photos,
        custom_crate_width_cm=custom_crate_width_cm,
    )
    ok = bool(text) and asr_dict.get("mode") not in ("dry_run_no_key", "error", "blocked_no_consent")
    return {
        "ok": ok,
        "consent_required": False,
        "asr": asr_dict,
        "transcript_segment": new_segment,
        "measurements": [m.to_dict() for m in measurements],
        "evaluation": evaluation,
    }
