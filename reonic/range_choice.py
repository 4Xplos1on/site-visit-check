"""Deterministic post-processing for numeric range choice (Radio / Select) items.

Runs after transcript extraction (no prompt rewrite) so a spoken number picks its
range option in code rather than relying on model sampling:
1. One number with a matching unit (or no unit when the field unit is clear) picks
   the matching option deterministically in code.
2. A number strictly inside one range gets that option with confirmation unchanged.
3. A number on a shared boundary uses one fixed constant (`SHARED_BOUNDARY_RULE`),
   marks `needs_planner_confirm=True`, and writes a short planner note (no euro
   figures, no em dashes).
4. A spoken range ("between 8 and 12") spanning >= 2 options clears any forced
   pick and sets `needs_planner_confirm=True`.
5. No matching number in the quote leaves the model's value unchanged.
6. A question ("Is 10 kW enough?") is never a claim and fills nothing; unknowns
   stay unknown.
"""
from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Fixed shared-boundary rule written once as a constant:
# When a spoken number lies on the shared boundary of two adjacent ranges
# (e.g. 10 on `7-10` and `10-15`), always pick the range where it is the lower bound.
SHARED_BOUNDARY_RULE: str = "lower_bound"

_CHOICE_TYPES = frozenset({"radio", "select"})

_EUR_TOKEN_RE = re.compile(
    r"(?:\u20ac\s*\d[\d.,]*|\d[\d.,]*\s*(?:\u20ac|\bEUR\b|\beuros?\b)|\b(?:EUR|euros?)\s*\d[\d.,]*)",
    re.IGNORECASE,
)

# Canonical unit table: (regex_pattern, display_unit, unit_family, factor_to_family_base)
# Ordered longest-first so multi-word and compound units (e.g. kWh, kWp, m², months) match before shorter prefixes (kW, m).
_UNIT_DEFS: Tuple[Tuple[str, str, str, float], ...] = (
    (r"kilowatt[\s-]*peak", "kWp", "power_kw", 1.0),
    (r"kw[\s-]*peak", "kWp", "power_kw", 1.0),
    (r"kwp", "kWp", "power_kw", 1.0),
    (r"kilowatt[\s-]*hours?", "kWh", "energy_kwh", 1.0),
    (r"kilowattstunden?", "kWh", "energy_kwh", 1.0),
    (r"kwh", "kWh", "energy_kwh", 1.0),
    (r"mwh", "MWh", "energy_kwh", 1000.0),
    (r"wh", "Wh", "energy_kwh", 0.001),
    (r"kilowatts?", "kW", "power_kw", 1.0),
    (r"kw", "kW", "power_kw", 1.0),
    (r"mw", "MW", "power_kw", 1000.0),
    (r"watts?", "W", "power_kw", 0.001),
    (r"w", "W", "power_kw", 0.001),
    (r"square\s+met(?:er|re)s?", "m\u00b2", "area_m2", 1.0),
    (r"sq\.?\s*m", "m\u00b2", "area_m2", 1.0),
    (r"quadratmetern?", "m\u00b2", "area_m2", 1.0),
    (r"sqm", "m\u00b2", "area_m2", 1.0),
    (r"qm", "m\u00b2", "area_m2", 1.0),
    (r"m\u00b2", "m\u00b2", "area_m2", 1.0),
    (r"m2", "m\u00b2", "area_m2", 1.0),
    (r"centimet(?:er|re)s?", "cm", "length_m", 0.01),
    (r"zentimetern?", "cm", "length_m", 0.01),
    (r"cm", "cm", "length_m", 0.01),
    (r"mm", "mm", "length_m", 0.001),
    (r"km", "km", "length_m", 1000.0),
    (r"met(?:er|re)s?", "m", "length_m", 1.0),
    (r"metern", "m", "length_m", 1.0),
    (r"m", "m", "length_m", 1.0),
    (r"months?", "months", "time_month", 1.0),
    (r"monaten?", "Monate", "time_month", 1.0),
    (r"monat", "Monat", "time_month", 1.0),
    (r"years?", "years", "time_month", 12.0),
    (r"jahren?", "Jahre", "time_month", 12.0),
    (r"jahr", "Jahr", "time_month", 12.0),
    (r"weeks?", "weeks", "time_month", 0.25),
    (r"wochen?", "Wochen", "time_month", 0.25),
    (r"lit(?:er|re)s?", "l", "volume_l", 1.0),
    (r"litern?", "l", "volume_l", 1.0),
    (r"l", "l", "volume_l", 1.0),
    (r"degrees?", "\u00b0", "angle_deg", 1.0),
    (r"deg", "\u00b0", "angle_deg", 1.0),
    (r"grad", "\u00b0", "angle_deg", 1.0),
    (r"\u00b0", "\u00b0", "angle_deg", 1.0),
    (r"percent", "%", "percent", 1.0),
    (r"prozent", "%", "percent", 1.0),
    (r"%", "%", "percent", 1.0),
)

_UNIT_ALT = "|".join(f"(?:{pat})" for pat, _, _, _ in _UNIT_DEFS)
_UNIT_EXACT_COMPILED: Tuple[Tuple[re.Pattern[str], str, str, float], ...] = tuple(
    (re.compile(rf"^(?:{pat})$", re.IGNORECASE), disp, fam, fac)
    for pat, disp, fam, fac in _UNIT_DEFS
)
_UNIT_IN_TEXT_RE = re.compile(
    rf"(?<![A-Za-z0-9\u00e4\u00f6\u00fc\u00df])({_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3])",
    re.IGNORECASE,
)

# Numeric literal supporting English/German decimals & thousands (e.g. 10, 10,5, 10.5, 5.000, 1.250,5)
_NUM_PAT = r"\d+(?:[.,]\d+)*"

# Option patterns
_OPT_RANGE_RE = re.compile(
    rf"(?<![A-Za-z0-9\u00e4\u00f6\u00fc\u00df.,])"
    rf"(?P<a>{_NUM_PAT})"
    rf"(?:\s*(?P<ua>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?"
    rf"\s*(?:-|\u2013|\u2014|\bto\b|\bbis\b)\s*"
    rf"(?P<b>{_NUM_PAT})"
    rf"(?:\s*(?P<ub>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?",
    re.IGNORECASE,
)

_OPT_UPPER_STRICT_RE = re.compile(
    rf"(?:<|\bunder\b|\bbelow\b|\bless\s+than\b|\bunter\b|\bweniger\s+als\b)\s*"
    rf"(?P<n>{_NUM_PAT})"
    rf"(?:\s*(?P<u>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?",
    re.IGNORECASE,
)

_OPT_UPPER_INCL_RE = re.compile(
    rf"(?:<=|\u2264|\bup\s+to\b|\bat\s+most\b|\bmax\.?\b|\bmaximal\b|\bbis\b|\bh\u00f6chstens\b|\bhoechstens\b)\s*"
    rf"(?P<n>{_NUM_PAT})"
    rf"(?:\s*(?P<u>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?",
    re.IGNORECASE,
)

_OPT_LOWER_STRICT_RE = re.compile(
    rf"(?:>|\bmore\s+than\b|\bover\b|\babove\b|\bgreater\s+than\b|\b\u00fcber\b|\bueber\b|\bmehr\s+als\b|\bgr\u00f6\u00dfer\b|\bgroesser\b)\s*"
    rf"(?P<n>{_NUM_PAT})"
    rf"(?:\s*(?P<u>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?",
    re.IGNORECASE,
)

_OPT_LOWER_INCL_RE = re.compile(
    rf"(?:(?:>=|\u2265|\bat\s+least\b|\bfrom\b|\bmin\.?\b|\bab\b|\bmindestens\b|\bmind\.?\b)\s*"
    rf"(?P<n1>{_NUM_PAT})"
    rf"(?:\s*(?P<u1>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?"
    rf"|(?<![A-Za-z0-9\u00e4\u00f6\u00fc\u00df.,])(?P<n2>{_NUM_PAT})\+"
    rf"(?:\s*(?P<u2>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?)",
    re.IGNORECASE,
)

# Spoken range patterns in quotes
_QUOTE_RANGE_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"\b(?:between|zwischen)\s+"
        rf"(?P<a>{_NUM_PAT})"
        rf"(?:(?:\s*-\s*|\s*)(?P<ua>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?"
        rf"\s+(?:and|und)\s+"
        rf"(?P<b>{_NUM_PAT})"
        rf"(?:(?:\s*-\s*|\s*)(?P<ub>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:from|von)\s+"
        rf"(?P<a>{_NUM_PAT})"
        rf"(?:(?:\s*-\s*|\s*)(?P<ua>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?"
        rf"\s+(?:to|bis)\s+"
        rf"(?P<b>{_NUM_PAT})"
        rf"(?:(?:\s*-\s*|\s*)(?P<ub>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<![A-Za-z0-9\u00e4\u00f6\u00fc\u00df.,])"
        rf"(?P<a>{_NUM_PAT})"
        rf"(?:(?:\s*-\s*|\s*)(?P<ua>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?"
        rf"\s*(?:-|\u2013|\u2014|\bto\b|\bbis\b|\bor\b|\boder\b)\s*"
        rf"(?P<b>{_NUM_PAT})"
        rf"(?:(?:\s*-\s*|\s*)(?P<ub>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?",
        re.IGNORECASE,
    ),
)

_QUOTE_SINGLE_NUM_RE = re.compile(
    rf"(?<![A-Za-z0-9\u00e4\u00f6\u00fc\u00df.,])"
    rf"(?P<n>{_NUM_PAT})"
    rf"(?:(?:\s*-\s*|\s*)(?P<u>{_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3]))?",
    re.IGNORECASE,
)

_BARE_QUESTION_START_RE = re.compile(
    r"^\s*(?:is|are|would|could|should|can|do|does|did|will|"
    r"reicht|reichen|gen\u00fcgt|gen\u00fcgen|w\u00e4re|waere|sollten|k\u00f6nnen|koennen)\s+"
    r"(?:\d|a\b|an\b|the\b|that\b|this\b|it\b|we\b|you\b|ein\b|eine\b|das\b|es\b|wir\b|man\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RangeOption:
    text: str
    low: Optional[float]
    high: Optional[float]
    low_inclusive: bool
    high_inclusive: bool
    unit_display: Optional[str]
    unit_family: Optional[str]
    unit_factor: float = 1.0

    def contains(self, val: float) -> bool:
        eps = 1e-9
        if self.low is not None:
            if self.low_inclusive:
                if val < self.low - eps:
                    return False
            else:
                if val <= self.low + eps:
                    return False
        if self.high is not None:
            if self.high_inclusive:
                if val > self.high + eps:
                    return False
            else:
                if val >= self.high - eps:
                    return False
        return True

    def overlaps_open(self, lo: float, hi: float) -> bool:
        opt_lo = -math.inf if self.low is None else self.low
        opt_hi = math.inf if self.high is None else self.high
        return max(lo, opt_lo) < min(hi, opt_hi) - 1e-9


@dataclass(frozen=True)
class ParsedRangeField:
    options: Tuple[RangeOption, ...]
    unit_family: Optional[str]
    unit_display: Optional[str]
    unit_factor: float
    scale_hint: float


@dataclass(frozen=True)
class RangeResolution:
    # "pick" | "spanning_range" | "keep" | "drop_question"
    action: str
    value: Optional[str] = None
    needs_planner_confirm: bool = False
    confirm_reason: Optional[str] = None
    note: Optional[str] = None


def _classify_unit(raw_unit: Optional[str]) -> Tuple[Optional[str], Optional[str], float]:
    if not raw_unit:
        return None, None, 1.0
    u = raw_unit.strip()
    if not u:
        return None, None, 1.0
    for pat, disp, fam, fac in _UNIT_EXACT_COMPILED:
        if pat.match(u):
            return disp, fam, fac
    return None, None, 1.0


def _parse_number(raw: str, *, scale_hint: float = 0.0) -> Optional[float]:
    s = (raw or "").strip()
    if not s:
        return None
    has_dot = "." in s
    has_comma = "," in s
    try:
        if has_dot and has_comma:
            if s.rfind(",") > s.rfind("."):
                # 1.234,5 -> 1234.5
                return float(s.replace(".", "").replace(",", "."))
            # 1,234.5 -> 1234.5
            return float(s.replace(",", ""))
        if has_comma:
            parts = s.split(",")
            if len(parts) > 2 and all(len(p) == 3 for p in parts[1:]):
                return float("".join(parts))
            if len(parts) == 2:
                if len(parts[1]) == 3 and scale_hint >= 500.0 and parts[0] != "0":
                    return float(parts[0] + parts[1])
                return float(parts[0] + "." + parts[1])
            return None
        if has_dot:
            parts = s.split(".")
            if len(parts) > 2 and all(len(p) == 3 for p in parts[1:]):
                return float("".join(parts))
            if len(parts) == 2 and len(parts[1]) == 3 and scale_hint >= 500.0 and parts[0] != "0":
                return float(parts[0] + parts[1])
            return float(s)
        return float(s)
    except ValueError:
        return None


def _format_num(val: float) -> str:
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.4f}".rstrip("0").rstrip(".")


def _short_option_label(option_text: str, field_unit_display: Optional[str]) -> str:
    s = (option_text or "").strip().replace("\u2014", "-").replace("\u2013", "-")
    if field_unit_display:
        # Strip trailing shared unit (e.g. "7-10 kWp" -> "7-10", "5-10 m" -> "5-10", "bis 10 kWp" -> "bis 10")
        stripped = re.sub(
            rf"\s+{re.escape(field_unit_display)}\s*$",
            "",
            s,
            flags=re.IGNORECASE,
        ).strip()
        if stripped:
            s = stripped
    return s


def _clean_note_text(note: str) -> str:
    cleaned = _EUR_TOKEN_RE.sub("", note or "")
    cleaned = cleaned.replace("\u2014", "-").replace("\u2013", "-")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _estimate_scale_hint(option_texts: Sequence[str]) -> float:
    max_v = 0.0
    for txt in option_texts:
        for m in re.finditer(_NUM_PAT, str(txt or "")):
            tok = m.group(0)
            # Detect likely thousands grouping like 3.000 or 5,000
            if re.match(r"^\d{1,3}(?:[.,]\d{3})+$", tok):
                try:
                    v = float(re.sub(r"[.,]", "", tok))
                    if v > max_v:
                        max_v = v
                except ValueError:
                    pass
            else:
                v = _parse_number(tok, scale_hint=0.0)
                if v is not None and v > max_v:
                    max_v = v
    return max_v


def parse_numeric_range_option(option_text: str, *, scale_hint: float = 0.0) -> Optional[RangeOption]:
    """Parse a single choice option text into a numeric range/bound, or None if non-range."""
    txt = (option_text or "").strip()
    if not txt:
        return None

    # 1. Two-sided range FIRST (so "7 bis 10" is never mistaken for upper-bound "bis 10")
    m = _OPT_RANGE_RE.search(txt)
    if m:
        a = _parse_number(m.group("a"), scale_hint=scale_hint)
        b = _parse_number(m.group("b"), scale_hint=scale_hint)
        if a is not None and b is not None and a <= b:
            u_raw = m.group("ub") or m.group("ua")
            u_disp, u_fam, u_fac = _classify_unit(u_raw)
            return RangeOption(
                text=txt,
                low=a,
                high=b,
                low_inclusive=True,
                high_inclusive=True,
                unit_display=u_disp,
                unit_family=u_fam,
                unit_factor=u_fac,
            )

    # 2. Upper-bounded inclusive (<=, bis, up to, at most, max, höchstens)
    m = _OPT_UPPER_INCL_RE.search(txt)
    if m:
        n = _parse_number(m.group("n"), scale_hint=scale_hint)
        if n is not None:
            u_disp, u_fam, u_fac = _classify_unit(m.group("u"))
            return RangeOption(
                text=txt,
                low=None,
                high=n,
                low_inclusive=False,
                high_inclusive=True,
                unit_display=u_disp,
                unit_family=u_fam,
                unit_factor=u_fac,
            )

    # 3. Upper-bounded strict (<, under, below, less than, unter, weniger als)
    m = _OPT_UPPER_STRICT_RE.search(txt)
    if m:
        n = _parse_number(m.group("n"), scale_hint=scale_hint)
        if n is not None:
            u_disp, u_fam, u_fac = _classify_unit(m.group("u"))
            return RangeOption(
                text=txt,
                low=None,
                high=n,
                low_inclusive=False,
                high_inclusive=False,
                unit_display=u_disp,
                unit_family=u_fam,
                unit_factor=u_fac,
            )

    # 4. Lower-bounded inclusive (>=, ab, at least, from, min, mindestens, 20+)
    m = _OPT_LOWER_INCL_RE.search(txt)
    if m:
        raw_n = m.group("n1") or m.group("n2")
        raw_u = m.group("u1") or m.group("u2")
        n = _parse_number(raw_n, scale_hint=scale_hint)
        if n is not None:
            u_disp, u_fam, u_fac = _classify_unit(raw_u)
            return RangeOption(
                text=txt,
                low=n,
                high=None,
                low_inclusive=True,
                high_inclusive=False,
                unit_display=u_disp,
                unit_family=u_fam,
                unit_factor=u_fac,
            )

    # 5. Lower-bounded strict (>, more than, over, above, greater than, über, mehr als, größer)
    m = _OPT_LOWER_STRICT_RE.search(txt)
    if m:
        n = _parse_number(m.group("n"), scale_hint=scale_hint)
        if n is not None:
            u_disp, u_fam, u_fac = _classify_unit(m.group("u"))
            return RangeOption(
                text=txt,
                low=n,
                high=None,
                low_inclusive=False,
                high_inclusive=False,
                unit_display=u_disp,
                unit_family=u_fam,
                unit_factor=u_fac,
            )

    return None


def _infer_unit_from_title(title: str) -> Tuple[Optional[str], Optional[str], float]:
    """Infer unit display/family from field title like 'Desired PV size in kWp' or 'Anlagenleistung (kWp)'."""
    t = (title or "").strip()
    if not t:
        return None, None, 1.0
    # Prefer explicit unit cues: "in <unit>" or "(<unit>)"
    for pat in (
        rf"\bin\s+({_UNIT_ALT})(?![A-Za-z0-9\u00e4\u00f6\u00fc\u00df\u00b2\u00b3])",
        rf"\(\s*({_UNIT_ALT})\s*\)",
    ):
        m = re.search(pat, t, flags=re.IGNORECASE)
        if m:
            disp, fam, fac = _classify_unit(m.group(1))
            if fam:
                return disp, fam, fac
    # Fallback: unambiguous multi-character technical units anywhere in title (avoid single-letter 'm'/'w'/'l')
    for m in _UNIT_IN_TEXT_RE.finditer(t):
        tok = m.group(1)
        if len(tok) <= 1 and tok not in ("%", "\u00b0"):
            continue
        disp, fam, fac = _classify_unit(tok)
        if fam:
            return disp, fam, fac
    return None, None, 1.0


def parse_choice_range_options(option_texts: Sequence[str], title: str = "") -> Optional[ParsedRangeField]:
    """Return a ParsedRangeField when at least 2 options parse as numeric ranges/bounds."""
    scale_hint = _estimate_scale_hint(option_texts)
    parsed: List[RangeOption] = []
    for opt in option_texts or ():
        ro = parse_numeric_range_option(str(opt or ""), scale_hint=scale_hint)
        if ro is not None:
            parsed.append(ro)
    if len(parsed) < 2:
        return None

    # Determine dominant option unit; fall back to title unit
    unit_counts: Dict[Tuple[str, str, float], int] = {}
    for ro in parsed:
        if ro.unit_family and ro.unit_display:
            key = (ro.unit_display, ro.unit_family, ro.unit_factor)
            unit_counts[key] = unit_counts.get(key, 0) + 1

    if unit_counts:
        (u_disp, u_fam, u_fac), _ = max(unit_counts.items(), key=lambda kv: kv[1])
    else:
        u_disp, u_fam, u_fac = _infer_unit_from_title(title)

    # Normalize options into the dominant unit factor when an option uses a scaled sibling unit
    norm_opts: List[RangeOption] = []
    for ro in parsed:
        if u_fam and ro.unit_family == u_fam and abs(ro.unit_factor - u_fac) > 1e-12:
            ratio = ro.unit_factor / u_fac
            norm_opts.append(
                RangeOption(
                    text=ro.text,
                    low=ro.low * ratio if ro.low is not None else None,
                    high=ro.high * ratio if ro.high is not None else None,
                    low_inclusive=ro.low_inclusive,
                    high_inclusive=ro.high_inclusive,
                    unit_display=u_disp,
                    unit_family=u_fam,
                    unit_factor=u_fac,
                )
            )
        else:
            norm_opts.append(ro)

    return ParsedRangeField(
        options=tuple(norm_opts),
        unit_family=u_fam,
        unit_display=u_disp,
        unit_factor=u_fac,
        scale_hint=scale_hint,
    )


def _find_matching_segments(
    quote: str,
    transcript_segments: Optional[Sequence[Dict[str, Any]]],
    *,
    time_seconds: Any = None,
) -> List[str]:
    if not transcript_segments:
        return []
    q = (quote or "").strip()
    if not q:
        return []
    pat = re.compile(r"(?<!\w)" + re.escape(q) + r"(?!\w)", flags=re.IGNORECASE)
    timed_matches: List[str] = []
    any_matches: List[str] = []
    for seg in transcript_segments:
        if not isinstance(seg, dict):
            continue
        txt = str(seg.get("text") or "").strip()
        if not txt:
            continue
        if pat.search(txt) or q.lower() in txt.lower():
            any_matches.append(txt)
            if time_seconds is not None and seg.get("timeSeconds") is not None:
                try:
                    if abs(float(seg["timeSeconds"]) - float(time_seconds)) <= 1.0:
                        timed_matches.append(txt)
                except (TypeError, ValueError):
                    pass
    return timed_matches or any_matches


def _quote_is_question_in_segment(quote: str, seg_text: str) -> bool:
    seg = (seg_text or "").strip()
    q = (quote or "").strip()
    if not seg or "?" not in seg:
        return False
    sentences = [s.strip() for s in re.findall(r"[^.!?\n]+[.!?]?", seg) if s.strip()]
    if not sentences:
        return "?" in seg
    q_low = q.lower()
    matching_sents = [s for s in sentences if q_low in s.lower()]
    if matching_sents:
        return all("?" in s for s in matching_sents)
    return seg.endswith("?")


def is_question_quote(
    quote: str,
    *,
    segment_text: Optional[str] = None,
    transcript_segments: Optional[Sequence[Dict[str, Any]]] = None,
    time_seconds: Any = None,
) -> bool:
    """Return True when the verbatim quote (or the sentence it comes from) is a question."""
    q = (quote or "").strip()
    if not q:
        return False
    if "?" in q:
        return True
    if _BARE_QUESTION_START_RE.match(q):
        return True
    if segment_text and _quote_is_question_in_segment(q, segment_text):
        return True
    matched_segs = _find_matching_segments(q, transcript_segments, time_seconds=time_seconds)
    if matched_segs and all(_quote_is_question_in_segment(q, s) for s in matched_segs):
        return True
    return False


def _extract_quote_quantities(
    quote: str,
    *,
    scale_hint: float = 0.0,
    field_unit_family: Optional[str] = None,
    field_unit_factor: float = 1.0,
) -> Tuple[List[Tuple[float, float, Optional[str], Optional[str]]], List[Tuple[float, Optional[str], Optional[str]]]]:
    """Extract spoken ranges and single numbers from a quote, masking euro amounts first."""
    masked = _EUR_TOKEN_RE.sub(lambda m: " " * len(m.group(0)), quote or "")
    occupied: List[Tuple[int, int]] = []
    ranges: List[Tuple[float, float, Optional[str], Optional[str]]] = []

    def _overlaps_occupied(start: int, end: int) -> bool:
        return any(not (end <= s or start >= e) for s, e in occupied)

    for rx in _QUOTE_RANGE_PATTERNS:
        for m in rx.finditer(masked):
            if _overlaps_occupied(m.start(), m.end()):
                continue
            a = _parse_number(m.group("a"), scale_hint=scale_hint)
            b = _parse_number(m.group("b"), scale_hint=scale_hint)
            if a is None or b is None:
                continue
            ua_disp, ua_fam, ua_fac = _classify_unit(m.group("ua"))
            ub_disp, ub_fam, ub_fac = _classify_unit(m.group("ub"))
            # If both endpoints carry explicit units of different families, not a single range
            if ua_fam and ub_fam and ua_fam != ub_fam:
                continue
            u_fam = ub_fam or ua_fam
            u_disp = ub_disp or ua_disp
            u_fac = ub_fac if ub_fam else (ua_fac if ua_fam else 1.0)
            if field_unit_family and u_fam == field_unit_family and abs(u_fac - field_unit_factor) > 1e-12:
                ratio = u_fac / field_unit_factor
                a *= ratio
                b *= ratio
            lo, hi = (a, b) if a <= b else (b, a)
            occupied.append((m.start(), m.end()))
            ranges.append((lo, hi, u_disp, u_fam))

    singles: List[Tuple[float, Optional[str], Optional[str]]] = []
    for m in _QUOTE_SINGLE_NUM_RE.finditer(masked):
        if _overlaps_occupied(m.start(), m.end()):
            continue
        val = _parse_number(m.group("n"), scale_hint=scale_hint)
        if val is None:
            continue
        u_disp, u_fam, u_fac = _classify_unit(m.group("u"))
        # Skip bare 4-digit calendar years (e.g. 1978, 2025) when unitless on non-year fields
        if u_fam is None and 1900.0 <= val <= 2099.0 and abs(val - round(val)) < 1e-9:
            continue
        if field_unit_family and u_fam == field_unit_family and abs(u_fac - field_unit_factor) > 1e-12:
            val *= u_fac / field_unit_factor
        singles.append((val, u_disp, u_fam))

    return ranges, singles


def _select_matching_quantities(
    ranges: List[Tuple[float, float, Optional[str], Optional[str]]],
    singles: List[Tuple[float, Optional[str], Optional[str]]],
    field: ParsedRangeField,
) -> Tuple[List[Tuple[float, float, Optional[str]]], List[Tuple[float, Optional[str]]]]:
    """Filter extracted quantities to those matching the field's unit (or unitless when field unit is clear)."""
    if field.unit_family is None:
        return (
            [(lo, hi, ud) for lo, hi, ud, _ in ranges],
            [(v, ud) for v, ud, _ in singles],
        )

    matched_ranges = [(lo, hi, ud) for lo, hi, ud, uf in ranges if uf == field.unit_family]
    matched_singles = [(v, ud) for v, ud, uf in singles if uf == field.unit_family]
    if matched_ranges or matched_singles:
        return matched_ranges, matched_singles

    # No explicit matching-unit token in quote: allow unitless numbers/ranges only (reject mismatched units like m² on kWp)
    unitless_ranges = [(lo, hi, ud) for lo, hi, ud, uf in ranges if uf is None]
    unitless_singles = [(v, ud) for v, ud, uf in singles if uf is None]
    return unitless_ranges, unitless_singles


def _resolve_single_number(val: float, spoken_unit: Optional[str], field: ParsedRangeField) -> RangeResolution:
    matches = [opt for opt in field.options if opt.contains(val)]
    if not matches:
        return RangeResolution(action="keep")

    if len(matches) == 1:
        return RangeResolution(action="pick", value=matches[0].text, needs_planner_confirm=False)

    # Shared boundary (2+ matching options): sort ascending by (low, high) and apply SHARED_BOUNDARY_RULE
    matches_sorted = sorted(
        matches,
        key=lambda o: (-math.inf if o.low is None else o.low, math.inf if o.high is None else o.high),
    )
    chosen: Optional[RangeOption] = None
    if SHARED_BOUNDARY_RULE == "lower_bound":
        for opt in matches_sorted:
            if opt.low is not None and math.isclose(opt.low, val, abs_tol=1e-9):
                chosen = opt
                break
    elif SHARED_BOUNDARY_RULE == "upper_bound":
        for opt in matches_sorted:
            if opt.high is not None and math.isclose(opt.high, val, abs_tol=1e-9):
                chosen = opt
                break

    unit_lbl = field.unit_display or spoken_unit or ""
    val_part = f"{_format_num(val)} {unit_lbl}".strip() if unit_lbl else _format_num(val)
    short_labels = [_short_option_label(opt.text, field.unit_display) for opt in matches_sorted]

    if chosen is not None:
        if len(short_labels) == 2:
            boundary_desc = f"{short_labels[0]} and {short_labels[1]}"
        else:
            boundary_desc = ", ".join(short_labels[:-1]) + f" and {short_labels[-1]}"
        note = _clean_note_text(f"{val_part} said, on the boundary of {boundary_desc}")
        return RangeResolution(
            action="pick",
            value=chosen.text,
            needs_planner_confirm=True,
            confirm_reason="range_boundary",
            note=note,
        )

    # Non-boundary overlap between custom options -> do not force a pick
    span_desc = " and ".join(short_labels[:2])
    note = _clean_note_text(f"{val_part} said, matches {span_desc}; planner to confirm")
    return RangeResolution(
        action="spanning_range",
        value=None,
        needs_planner_confirm=True,
        confirm_reason="range_spans_multiple_options",
        note=note,
    )


def resolve_range_choice_for_quote(
    quote: str,
    option_texts: Sequence[str],
    *,
    title: str = "",
    model_value: Optional[str] = None,
    segment_text: Optional[str] = None,
    transcript_segments: Optional[Sequence[Dict[str, Any]]] = None,
    time_seconds: Any = None,
) -> RangeResolution:
    """Resolve a numeric range choice option deterministically from a verbatim quote."""
    _ = model_value
    if is_question_quote(
        quote,
        segment_text=segment_text,
        transcript_segments=transcript_segments,
        time_seconds=time_seconds,
    ):
        return RangeResolution(action="drop_question")

    field = parse_choice_range_options(option_texts, title=title)
    if field is None:
        return RangeResolution(action="keep")

    q = (quote or "").strip()
    if not q:
        return RangeResolution(action="keep")

    raw_ranges, raw_singles = _extract_quote_quantities(
        q,
        scale_hint=field.scale_hint,
        field_unit_family=field.unit_family,
        field_unit_factor=field.unit_factor,
    )
    ranges, singles = _select_matching_quantities(raw_ranges, raw_singles, field)

    # Case A: Spoken range present (e.g. "between 8 and 12", "8-12 kW")
    if ranges:
        if len(ranges) == 1 and not singles:
            lo, hi, spoken_u = ranges[0]
            if math.isclose(lo, hi, abs_tol=1e-9):
                return _resolve_single_number(lo, spoken_u, field)
            overlaps = [opt for opt in field.options if opt.overlaps_open(lo, hi)]
            if len(overlaps) >= 2:
                overlaps_sorted = sorted(
                    overlaps,
                    key=lambda o: (-math.inf if o.low is None else o.low, math.inf if o.high is None else o.high),
                )
                unit_lbl = field.unit_display or spoken_u or ""
                span_val = f"{_format_num(lo)}-{_format_num(hi)} {unit_lbl}".strip() if unit_lbl else f"{_format_num(lo)}-{_format_num(hi)}"
                short_labels = [_short_option_label(o.text, field.unit_display) for o in overlaps_sorted]
                if len(short_labels) == 2:
                    opts_desc = f"{short_labels[0]} and {short_labels[1]}"
                else:
                    opts_desc = ", ".join(short_labels[:-1]) + f" and {short_labels[-1]}"
                note = _clean_note_text(f"{span_val} said, spans {opts_desc}; planner to confirm")
                return RangeResolution(
                    action="spanning_range",
                    value=None,
                    needs_planner_confirm=True,
                    confirm_reason="range_spans_multiple_options",
                    note=note,
                )
            if len(overlaps) == 1:
                return RangeResolution(action="pick", value=overlaps[0].text, needs_planner_confirm=False)
            return RangeResolution(action="keep")

        # Multiple ranges or range + extra matching numbers -> check union of covered options
        covered: List[RangeOption] = []
        seen_texts: set[str] = set()
        for lo, hi, _ in ranges:
            for opt in field.options:
                if (opt.overlaps_open(lo, hi) if hi > lo + 1e-9 else opt.contains(lo)) and opt.text not in seen_texts:
                    seen_texts.add(opt.text)
                    covered.append(opt)
        for v, _ in singles:
            for opt in field.options:
                if opt.contains(v) and opt.text not in seen_texts:
                    seen_texts.add(opt.text)
                    covered.append(opt)
        if len(covered) >= 2:
            short_labels = [_short_option_label(o.text, field.unit_display) for o in covered[:2]]
            note = _clean_note_text(f"Multiple values said across {short_labels[0]} and {short_labels[1]}; planner to confirm")
            return RangeResolution(
                action="spanning_range",
                value=None,
                needs_planner_confirm=True,
                confirm_reason="range_spans_multiple_options",
                note=note,
            )
        if len(covered) == 1:
            return RangeResolution(action="pick", value=covered[0].text, needs_planner_confirm=False)
        return RangeResolution(action="keep")

    # Case B: Single matching number
    if len(singles) == 1:
        val, spoken_u = singles[0]
        return _resolve_single_number(val, spoken_u, field)

    # Case C: Multiple distinct matching numbers (e.g. "8 kW or maybe 12 kW")
    if len(singles) >= 2:
        unique_vals = sorted({round(v, 6) for v, _ in singles})
        if len(unique_vals) == 1:
            return _resolve_single_number(singles[0][0], singles[0][1], field)
        covered_opts: List[RangeOption] = []
        seen_t: set[str] = set()
        for v in unique_vals:
            for opt in field.options:
                if opt.contains(v) and opt.text not in seen_t:
                    seen_t.add(opt.text)
                    covered_opts.append(opt)
        if len(covered_opts) >= 2:
            lo_v, hi_v = unique_vals[0], unique_vals[-1]
            unit_lbl = field.unit_display or singles[0][1] or ""
            span_val = f"{_format_num(lo_v)}-{_format_num(hi_v)} {unit_lbl}".strip() if unit_lbl else f"{_format_num(lo_v)}-{_format_num(hi_v)}"
            short_labels = [_short_option_label(o.text, field.unit_display) for o in covered_opts[:2]]
            note = _clean_note_text(f"{span_val} said, spans {short_labels[0]} and {short_labels[1]}; planner to confirm")
            return RangeResolution(
                action="spanning_range",
                value=None,
                needs_planner_confirm=True,
                confirm_reason="range_spans_multiple_options",
                note=note,
            )
        if len(covered_opts) == 1:
            return RangeResolution(action="pick", value=covered_opts[0].text, needs_planner_confirm=False)

    # Rule 5: No matching number -> keep model's value unchanged
    return RangeResolution(action="keep")


def _extract_transcript_evidences(claim: Dict[str, Any]) -> List[Dict[str, Any]]:
    evs = claim.get("evidence")
    if not isinstance(evs, list):
        return []
    out: List[Dict[str, Any]] = []
    for ev in evs:
        if not isinstance(ev, dict):
            continue
        et = str(ev.get("type") or "").strip().lower()
        if et in ("transcript", "voice_note") or (not et and ev.get("quote")):
            if str(ev.get("quote") or "").strip():
                out.append(ev)
    return out


_BOUNDARY_FLAG_RE = re.compile(
    r"\b(?:boundary|range|enum|ambiguit\w*|ambiguous|between|span\w*|option|bucket|tier|limit|border)\b",
    re.IGNORECASE,
)


def normalize_range_choice_claims(
    schema: Any,
    claims: Dict[str, Dict[str, Any]],
    transcript_segments: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    transcript_flags: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Deterministically normalize transcript claims for numeric range choice (Radio/Select) items.

    Safe and idempotent: calling it multiple times on the same claims yields identical output.
    Never modifies unknown/missing items without a matching numeric boundary/span quote, and never
    modifies user_edit overrides. When extraction reports a boundary or spanning-range enum conflict
    only as a targeted `transcript_flags` entry (omitting `claims[item_id]`), recovers the
    deterministic boundary choice or spanning-range confirmation state from its verbatim quote.
    """
    items_by_id = getattr(schema, "items_by_id", None) or {}
    out: Dict[str, Dict[str, Any]] = {}

    for item_id, raw_claim in (claims or {}).items():
        if not isinstance(raw_claim, dict):
            continue
        claim = copy.deepcopy(raw_claim)
        spec = items_by_id.get(item_id)
        if spec is None:
            out[item_id] = claim
            continue

        # Preserve explicit human planner overrides untouched
        raw_evs = claim.get("evidence") if isinstance(claim.get("evidence"), list) else []
        if any(isinstance(e, dict) and str(e.get("type") or "").strip().lower() == "user_edit" for e in raw_evs):
            out[item_id] = claim
            continue

        status = str(claim.get("status") or "unknown").strip().lower()
        tr_evs = _extract_transcript_evidences(claim)
        spec_type = str(getattr(spec, "type", "") or "").strip().lower()
        option_texts = list(getattr(spec, "option_texts", []) or [])

        # Already-resolved spanning-range planner-confirm claim (idempotency)
        if status != "filled" and claim.get("needs_planner_confirm") is True and claim.get("range_confirm_reason"):
            out[item_id] = claim
            continue

        # Non-filled claim on a numeric range choice item carrying a verbatim quote (e.g. model emitted
        # status='conflict'/'needs_human'/'unknown' because the number sat on a boundary or spanned ranges)
        if status != "filled":
            if tr_evs and spec_type in _CHOICE_TYPES and option_texts:
                non_q = [
                    ev
                    for ev in tr_evs
                    if not is_question_quote(
                        str(ev.get("quote") or ""),
                        transcript_segments=transcript_segments,
                        time_seconds=ev.get("timeSeconds"),
                    )
                ]
                if non_q:
                    active_ev = non_q[-1]
                    res_nf = resolve_range_choice_for_quote(
                        str(active_ev.get("quote") or ""),
                        option_texts,
                        title=str(getattr(spec, "title", "") or ""),
                        transcript_segments=transcript_segments,
                        time_seconds=active_ev.get("timeSeconds"),
                    )
                    if res_nf.action == "pick" and res_nf.value is not None and res_nf.confirm_reason == "range_boundary":
                        claim["status"] = "filled"
                        claim["value"] = res_nf.value
                        claim["needs_planner_confirm"] = True
                        claim["range_confirm_reason"] = res_nf.confirm_reason
                        if res_nf.note:
                            claim["note"] = res_nf.note
                        out[item_id] = claim
                        continue
                    if res_nf.action == "spanning_range":
                        claim["status"] = "unknown"
                        claim["value"] = None
                        claim["needs_planner_confirm"] = True
                        claim["range_confirm_reason"] = res_nf.confirm_reason or "range_spans_multiple_options"
                        if res_nf.note:
                            claim["note"] = res_nf.note
                        out[item_id] = claim
                        continue
            out[item_id] = claim
            continue

        if not tr_evs:
            out[item_id] = claim
            continue

        # Rule 6: A question is never a claim (drop if every transcript quote is a question)
        non_question_evs = [
            ev
            for ev in tr_evs
            if not is_question_quote(
                str(ev.get("quote") or ""),
                transcript_segments=transcript_segments,
                time_seconds=ev.get("timeSeconds"),
            )
        ]
        if not non_question_evs:
            # Drop the claim completely so the item stays unknown and fills nothing
            continue

        # Only apply range-choice resolution to Radio / Select choice items
        if spec_type not in _CHOICE_TYPES or not option_texts:
            out[item_id] = claim
            continue

        # Latest confirmed transcript quote wins
        active_ev = non_question_evs[-1]
        res = resolve_range_choice_for_quote(
            str(active_ev.get("quote") or ""),
            option_texts,
            title=str(getattr(spec, "title", "") or ""),
            model_value=str(claim.get("value") or "") if isinstance(claim.get("value"), str) else None,
            transcript_segments=transcript_segments,
            time_seconds=active_ev.get("timeSeconds"),
        )

        if res.action == "drop_question":
            continue

        if res.action == "pick" and res.value is not None:
            claim["value"] = res.value
            if res.needs_planner_confirm:
                claim["needs_planner_confirm"] = True
                if res.confirm_reason:
                    claim["range_confirm_reason"] = res.confirm_reason
                if res.note:
                    claim["note"] = res.note
            else:
                claim.pop("range_confirm_reason", None)
                if claim.get("needs_planner_confirm") is not True:
                    claim.pop("needs_planner_confirm", None)
            out[item_id] = claim
            continue

        if res.action == "spanning_range":
            claim["status"] = "unknown"
            claim["value"] = None
            claim["needs_planner_confirm"] = True
            claim["range_confirm_reason"] = res.confirm_reason or "range_spans_multiple_options"
            if res.note:
                claim["note"] = res.note
            out[item_id] = claim
            continue

        out[item_id] = claim

    # Recover boundary / spanning-range items when extraction emitted a targeted enum/boundary conflict
    # flag instead of a filled claim (keeps missing/overlooked flags and questions strictly untouched).
    for fl in transcript_flags or ():
        if not isinstance(fl, dict):
            continue
        if str(fl.get("type") or "").strip().lower() != "conflict":
            continue
        target_id = str(fl.get("target_item_id") or "").strip()
        if not target_id or target_id not in items_by_id:
            continue
        existing = out.get(target_id)
        if existing is not None and (
            str(existing.get("status") or "").strip().lower() == "filled"
            or existing.get("needs_planner_confirm") is True
        ):
            continue
        flag_desc = f"{fl.get('code') or ''} {fl.get('text') or ''}"
        if not _BOUNDARY_FLAG_RE.search(flag_desc):
            continue
        spec = items_by_id[target_id]
        spec_type = str(getattr(spec, "type", "") or "").strip().lower()
        option_texts = list(getattr(spec, "option_texts", []) or [])
        if spec_type not in _CHOICE_TYPES or not option_texts:
            continue
        if parse_choice_range_options(option_texts, title=str(getattr(spec, "title", "") or "")) is None:
            continue
        fl_evs = _extract_transcript_evidences(fl)
        if not fl_evs:
            continue
        non_q_evs = [
            ev
            for ev in fl_evs
            if not is_question_quote(
                str(ev.get("quote") or ""),
                transcript_segments=transcript_segments,
                time_seconds=ev.get("timeSeconds"),
            )
        ]
        if not non_q_evs:
            continue
        active_ev = non_q_evs[-1]
        res_fl = resolve_range_choice_for_quote(
            str(active_ev.get("quote") or ""),
            option_texts,
            title=str(getattr(spec, "title", "") or ""),
            transcript_segments=transcript_segments,
            time_seconds=active_ev.get("timeSeconds"),
        )
        if res_fl.action == "pick" and res_fl.value is not None and res_fl.confirm_reason == "range_boundary":
            out[target_id] = {
                "status": "filled",
                "value": res_fl.value,
                "confidence": 0.85,
                "evidence": copy.deepcopy(non_q_evs),
                "note": res_fl.note or "",
                "needs_planner_confirm": True,
                "range_confirm_reason": res_fl.confirm_reason,
            }
        elif res_fl.action == "spanning_range":
            out[target_id] = {
                "status": "unknown",
                "value": None,
                "confidence": 0.0,
                "evidence": copy.deepcopy(non_q_evs),
                "note": res_fl.note or "",
                "needs_planner_confirm": True,
                "range_confirm_reason": res_fl.confirm_reason or "range_spans_multiple_options",
            }

    return out
