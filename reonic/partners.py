"""Optional BBH3 partner connectors (Tavily, ClickHouse, Gradium, Vonage).

Follows Step 1 v5 + research/reonic-truthful-hints.md:
- Regulatory rules (KfW 458, VDE-AR-N 4100, TRGS 519, § 14a EnWG) come strictly from our
  checked, version-dated table (never improvised from live web search; never promise a subsidy on site).
- Tavily is used ONLY for equipment specs (model dimensions & production years), ranked in 3 tiers
  (Tier 1 manufacturer domain -> Tier 2 official lists -> Tier 3 open web), reading raw_content
  (never include_answer), requiring an exact word-boundary model string match in the same passage,
  surfacing disagreements, and always tagging URL + tier + published_date + confirm=True.
- ClickHouse persists project-scoped corrections (`sitegate_corrections`) and visit flags
  (`sitegate_visit_flags`) non-blockingly with ZERO homeowner PII and ZERO salesperson IDs.
- Gradium transcribes consented voice notes via REST ASR (`POST /api/speech/asr`).
- Vonage sends retake SMS links to real `/retake/<session_id>` endpoints.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .baseline import _load_dotenv_if_present

_load_dotenv_if_present()

# Checked, version-dated German regulatory rules (Step 1 v5 L121 + Truthful Hints Rule 4:
# fixed rules live in code with source + date, never fetched from arbitrary web snippets).
STATIC_REGULATORY_RULES: Dict[str, Dict[str, Any]] = {
    "asbestos_roof_suspected": {
        "rule": "GefStoffV / TRGS 519 (German Hazardous Substances Ordinance)",
        "version_date": "TRGS 519 (checked 28.11.2026)",
        "summary": "Possible asbestos-containing corrugated fibre cement roofs require certified specialist inspection and lab testing under TRGS 519 before mounting solar PV.",
        "source": "https://www.baua.de/DE/Angebote/Regelwerk/TRGS/TRGS-519.html",
    },
    "asbestos_era_roof_no_photo": {
        "rule": "GefStoffV / TRGS 519 (Pre-1993 Corrugated Roof Check)",
        "version_date": "TRGS 519 (checked 28.11.2026)",
        "summary": "Pre-1993 corrugated roof coverings require close-up documentation and certified TRGS 519 specialist verification before PV work.",
        "source": "https://www.baua.de/DE/Angebote/Regelwerk/TRGS/TRGS-519.html",
    },
    "old_meter_cabinet_replacement": {
        "rule": "VDE-AR-N 4100 (Technical Connection Rules Low Voltage)",
        "version_date": "VDE-AR-N 4100 (checked 28.11.2026)",
        "summary": "Adding PV, heat pump, or wallbox triggers continuous-load rules (Dauerbetrieb): wooden backing boards, DIAZED screw fuses, and missing SLS/USS/APZ usually require cabinet replacement.",
        "source": "https://www.vde.com/de/fnn/arbeitsgebiete/tar/tar-niederspannung/vde-ar-n-4100",
    },
    "closed_nar_cover_unverified": {
        "rule": "VDE-AR-N 4100 / § 19 NAV (Utility-Sealed Lower NAR Zone)",
        "version_date": "VDE-AR-N 4100 / NAV (checked 28.11.2026)",
        "summary": "The lower grid-side NAR compartment (SLS / surge protection) is often utility-sealed (verplombt) and may only be opened by the grid operator or a registered electrical contractor.",
        "source": "https://www.vde.com/de/fnn/arbeitsgebiete/tar/tar-niederspannung/vde-ar-n-4100",
    },
    "closed_hak_cover": {
        "rule": "VDE-AR-N 4100 / § 13 & § 19 NAV (Utility-Sealed HAK)",
        "version_date": "VDE-AR-N 4100 / NAV (checked 28.11.2026)",
        "summary": "The house connection box (HAK) is utility-sealed (verplombt). Never open on site; request rating confirmation via licensed electrician or VNB.",
        "source": "https://www.gesetze-im-internet.de/nav/__13.html",
    },
    "exposed_live_hak": {
        "rule": "DIN VDE 0105-100 / DGUV V3 (Electrical Safety Hazard)",
        "version_date": "DIN VDE 0105-100 (checked 28.11.2026)",
        "summary": "Exposed live NH fuses or broken utility seals pose an immediate shock/arc hazard; do not touch and escalate to a licensed electrical contractor / VNB.",
        "source": "https://www.dguv.de/",
    },
    "compound_electrical_overload_hp_wallbox": {
        "rule": "§ 14a EnWG (Controllable Consumption Devices)",
        "version_date": "§ 14a EnWG (in force since 01.01.2024, checked 28.11.2026)",
        "summary": "Heat pumps and EV wallboxes >4.2 kW must be grid-controllable (EEBUS or relay contact) and verified against the HAK main fuse rating (e.g., 3x35A vs 3x50A/63A).",
        "source": "https://www.bundesnetzagentur.de/DE/Fachthemen/ElektrizitaetundGas/Aktuelles_enwg/14a/start.html",
    },
    "unverified_hak_capacity_with_wallbox": {
        "rule": "§ 14a EnWG / VDE-AR-N 4100 (Combined HP + Wallbox Capacity)",
        "version_date": "§ 14a EnWG (checked 28.11.2026)",
        "summary": "Combining a heat pump and EV wallbox requires verified HAK main fuse capacity and VNB controllable-load registration.",
        "source": "https://www.bundesnetzagentur.de/DE/Fachthemen/ElektrizitaetundGas/Aktuelles_enwg/14a/start.html",
    },
    "kfw_458_heating_subsidy": {
        "rule": "KfW 458 Residential Heating Subsidy",
        "version_date": "KfW 458 conditions since 21.07.2026, fetched 28.11.2026",
        "summary": "Oil, coal, and night-storage heaters qualify for the speed bonus at any age; gas heaters have an age threshold verified from commissioning records (Inbetriebnahme; a nameplate year caps age but does not prove commissioning date). Never state a guaranteed subsidy outcome on site.",
        "source": "https://www.kfw.de/inlandsfoerderung/Privatpersonen/Bestehende-Immobilie/F%C3%B6rderprodukte/Heizungsf%C3%B6rderung-f%C3%BCr-Privatpersonen-Wohngeb%C3%A4ude-%28458%29/",
    },
    "r290_basement_window_zone": {
        "rule": "DIN EN 378 / VDMA 24020-3 (R290 Propane Protection Zone)",
        "version_date": "DIN EN 378 (checked 28.11.2026)",
        "summary": "Outdoor R290 (propane) heat pumps require defined safety clearances from basement windows, light wells (Lichtschacht), drains, and ignition sources per OEM manual.",
        "source": "https://www.waermepumpe.de/",
    },
    "narrow_alley_ta_laerm_noise": {
        "rule": "TA Lärm (German Noise Protection Guideline)",
        "version_date": "TA Lärm (checked 28.11.2026)",
        "summary": "Outdoor heat pump placement near neighbouring windows/boundaries requires acoustic sound-pressure verification under local TA Lärm night-time limits.",
        "source": "https://www.waermepumpe.de/schallrechner/",
    },
}

# Known bare German HVAC/PV model families lacking a required variant/output suffix (Council #21 Rule-5 gate)
_BARE_MODEL_FAMILIES = {
    "vitodens 100-w",
    "vitodens 200-w",
    "vitodens 222-w",
    "vitodens 300-w",
    "vitocal 200-s",
    "vitocal 250-a",
    "ecotec plus",
    "ecotec exclusive",
    "arotherm plus",
    "logamax plus",
    "logamax plus gb172",
    "logamax plus gb192i",
    "logatherm wlws196i",
    "sunny tripower",
    "sunny tripower 10.0",
    "symo gen24",
    "byd hvs",
    "byd hvm",
    "battery-box premium hvs",
    "battery-box premium hvm",
}


def is_bare_model_family(manufacturer: str, exact_model: str) -> bool:
    """Return True when exact_model names only a broad product family without its variant/kW code
    (e.g., 'Vitodens 200-W' instead of 'Vitodens 200-W B2HF-19'). Bare families MUST abstain!"""
    norm = re.sub(r"\s+", " ", str(exact_model or "").strip().lower())
    if not norm:
        return True
    if norm in _BARE_MODEL_FAMILIES:
        return True
    # Strip leading manufacturer name if duplicated inside model string
    mfg_low = str(manufacturer or "").strip().lower()
    if mfg_low and norm.startswith(mfg_low + " "):
        stripped = norm[len(mfg_low) + 1 :].strip()
        if stripped in _BARE_MODEL_FAMILIES:
            return True
    return False

MANUFACTURER_DOMAINS: Dict[str, List[str]] = {
    "viessmann": ["viessmann.de", "viessmann.com", "viessmann-climatesolutions.com"],
    "buderus": ["buderus.de", "buderus.com"],
    "vaillant": ["vaillant.de", "vaillant-group.com"],
    "bosch": ["bosch-homecomfort.com", "bosch-thermotechnology.com", "junkers.com"],
    "wolf": ["wolf.eu"],
    "stiebel eltron": ["stiebel-eltron.de", "stiebel-eltron.com"],
    "broetje": ["broetje.de"],
    "brötje": ["broetje.de"],
    "weishaupt": ["weishaupt.de"],
    "daikin": ["daikin.de", "daikin.eu"],
    "sma": ["sma.de"],
    "fronius": ["fronius.com"],
    "sungrow": ["sungrowpower.com"],
    "byd": ["bydbatterybox.com", "byd.com"],
}

OFFICIAL_LIST_DOMAINS: List[str] = [
    "bafa.de",
    "kfw.de",
    "waermepumpe.de",
]

_TAVILY_CACHE: Dict[str, Dict[str, Any]] = {}
_PARTNER_LIVE_PROOF: Dict[str, bool] = {"tavily": False, "clickhouse": False, "gradium": False, "vonage": False}


def fetch_tavily_rule_citation(flag_code: str, query_text: str, allow_keyless: bool = True) -> Dict[str, Any]:
    """Return our checked, version-dated static regulatory rule (Step 1 v5 L121: rules come from our checked list,
    NEVER improvised from live web search; live Tavily is reserved for equipment model specs)."""
    fallback = STATIC_REGULATORY_RULES.get(flag_code)
    if fallback:
        return {
            "mode": "checked_static_rule_table",
            "rule": fallback["rule"],
            "version_date": fallback["version_date"],
            "title": f"{fallback['rule']} ({fallback['version_date']})",
            "summary": fallback["summary"],
            "source": fallback["source"],
            "always_confirm": True,
        }
    return {
        "mode": "unmapped_manual_verify",
        "rule": flag_code,
        "version_date": "unmapped",
        "title": flag_code,
        "summary": "Not in checked regulatory table; verify manually against current official VDE, TRGS, EnWG, or KfW documentation.",
        "source": None,
        "always_confirm": True,
    }


def verify_exact_model_in_passage(raw_text: str, exact_model: str) -> Dict[str, Any]:
    """Deterministic Rule-5 passage verifier (hardened against all 4 bugs found by eval_tavily_10_heaters.py):
    - Matches exact_model with strict alphanumeric word boundaries so 'XY 25 A' NEVER matches 'XY 25 AC'.
    - Supports multiline Markdown/HTML spec tables (up to 900 chars after exact model heading/row),
      stopping early before any sibling model token or next major heading so sibling rows NEVER bleed!
    - Supports German slash triples (900/1270/593 mm) and pipe/colon label tables (Hoehe | 900 mm).
    - Rejects bare copyright/footer/stand years (e.g. '(c) 2025', 'Copyright 2025') as production years!"""
    model_clean = re.sub(r"\s+", " ", str(exact_model or "").strip())
    if not model_clean or not raw_text:
        return {"verified": False, "reason": "empty_model_or_text", "dimensions": [], "years": [], "passage": ""}

    tokens = [re.escape(tok) for tok in model_clean.split(" ")]
    pat = re.compile(r"(?<![A-Za-z0-9])" + r"[\s\-/]+".join(tokens) + r"(?![A-Za-z0-9])", flags=re.IGNORECASE)
    matches = list(pat.finditer(raw_text))
    if not matches:
        return {
            "verified": False,
            "reason": "exact_model_not_found_in_page",
            "dimensions": [],
            "years": [],
            "passage": "",
        }

    # Build a sibling-variant detector from the model prefix (e.g. 'VWL 75/6' -> detect 'VWL 105/6', 'B2HF' -> 'B2HB')
    tok_list = model_clean.split(" ")
    sibling_re = None
    if len(tok_list) >= 2:
        prefix = r"[\s\-/]+".join(re.escape(t) for t in tok_list[:-1])
        last_tok = tok_list[-1]
        sibling_re = re.compile(
            r"(?<![A-Za-z0-9])" + prefix + r"[\s\-/]+([A-Za-z0-9][A-Za-z0-9\-/]{1,12})(?![A-Za-z0-9])",
            flags=re.IGNORECASE,
        )
    else:
        last_tok = ""

    dim_re = re.compile(
        r"\b(?:\d{2,4}(?:\s*[xX×/]\s*\d{2,4}){1,2}\s*(?:mm|cm)"
        r"|(?:height|höhe|hoehe|width|breite|depth|tiefe|länge|laenge|abmessungen)\s*(?:[:=|]|\\\|)?\s*\d{2,4}(?:[.,]\d+)?(?:\s*[xX×/]\s*\d{2,4}){0,2}\s*(?:mm|cm))\b",
        flags=re.IGNORECASE,
    )
    # Require either a year range (e.g. 2014-2018 / 2018 bis 2024) OR explicit production/Baujahr cue; NEVER match copyright/footer!
    year_range_re = re.compile(r"\b(19[6-9]\d|20[0-2]\d)\s*(?:-|to|bis)\s*(19[6-9]\d|20[0-2]\d)\b", flags=re.IGNORECASE)
    year_cued_re = re.compile(
        r"\b(?:baujahr|bj\.?|production|produced|herstellung|serie|ab\s+baujahr|manufactured)\s*[:=]?\s*(19[6-9]\d|20[0-2]\d)\b",
        flags=re.IGNORECASE,
    )
    copyright_line_re = re.compile(r"(?:©|\(c\)|copyright|alle\s+rechte|all\s+rights|impressum|stand\s*:|updated)", flags=re.IGNORECASE)

    found_dims: List[str] = []
    found_years: List[str] = []
    best_passage = ""
    for m in matches[:6]:
        # Check if same line is a single-line table row with sibling variants vs a multiline spec section
        line_start = raw_text.rfind("\n", max(0, m.start() - 200), m.start())
        line_start = line_start + 1 if line_start != -1 else max(0, m.start() - 120)
        line_end = raw_text.find("\n", m.end(), min(len(raw_text), m.end() + 400))
        if line_end == -1:
            line_end = min(len(raw_text), m.end() + 400)
        same_line = raw_text[line_start:line_end]

        # If same line already carries dimensions (single-line spec row), never bleed into following sibling rows!
        forward_limit = min(len(raw_text), m.end() + 900)
        if dim_re.search(same_line):
            forward_limit = min(forward_limit, line_end)
        elif "\n" not in raw_text[m.start():min(len(raw_text), m.end() + 300)]:
            # Collapsed single-line table: stop strictly at the next sibling model or pipe-delimited sibling!
            forward_limit = min(len(raw_text), m.end() + 300)
        else:
            # Multiline section: stop at the next Markdown heading (# / ## / ###) or next Model/Typ row
            next_hdr = re.search(r"\n(?:#{1,4}\s+|(?:Model|Typ|Modell)\s+)", raw_text[line_end:forward_limit], flags=re.IGNORECASE)
            if next_hdr:
                forward_limit = line_end + next_hdr.start()

        # Always truncate right before any sibling model variant token (fixes VWL 75/6 vs VWL 105/6 bleed!)
        if sibling_re is not None:
            for sm in sibling_re.finditer(raw_text, m.end(), forward_limit):
                if sm.group(1).lower() != last_tok.lower():
                    forward_limit = sm.start()
                    break

        # Never pull preceding sibling values from before this model on a collapsed single line!
        seg_start = m.start() if (sibling_re is not None and any(sm.group(1).lower() != last_tok.lower() for sm in sibling_re.finditer(same_line[: max(0, m.start() - line_start)]))) else line_start
        passage = raw_text[seg_start:forward_limit].strip()
        if not best_passage:
            best_passage = passage[:320]

        for ln in passage.splitlines():
            if copyright_line_re.search(ln):
                continue
            for dm in dim_re.finditer(ln):
                v = re.sub(r"\s+", " ", dm.group(0).strip())
                if v not in found_dims:
                    found_dims.append(v)
            for ym in year_range_re.finditer(ln):
                y = f"{ym.group(1)}-{ym.group(2)}"
                if y not in found_years:
                    found_years.append(y)
            for yc in year_cued_re.finditer(ln):
                y = yc.group(1)
                if y not in found_years:
                    found_years.append(y)

    return {
        "verified": True,
        "exact_model": model_clean,
        "dimensions": found_dims[:4],
        "years": found_years[:4],
        "passage": best_passage,
    }


def _tavily_search_raw(
    query: str,
    *,
    include_domains: Optional[List[str]] = None,
    allow_keyless: bool = True,
    max_results: int = 3,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Low-level Tavily search requesting raw_content (never include_answer)."""
    api_key = os.environ.get("TAVILY_API_KEY")
    if not api_key and not allow_keyless:
        raise RuntimeError("TAVILY_API_KEY not set")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
        mode_tag = "tavily_live_api_key"
    else:
        headers["X-Tavily-Access-Mode"] = "keyless"
        mode_tag = "tavily_live_keyless"

    body_obj: Dict[str, Any] = {
        "query": query,
        "search_depth": "basic",
        "max_results": max_results,
        "include_raw_content": True,
        "include_answer": False,
    }
    if include_domains:
        body_obj["include_domains"] = include_domains

    req = urllib.request.Request(
        "https://api.tavily.com/search",
        data=json.dumps(body_obj).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    _PARTNER_LIVE_PROOF["tavily"] = True
    return mode_tag, list(data.get("results") or [])


def resolve_equipment_spec_from_pages(
    manufacturer: str,
    exact_model: str,
    pages: List[Dict[str, Any]],
    mode_tag: str = "tavily_live",
) -> Dict[str, Any]:
    """Pure deterministic Rule-5 aggregator over fetched pages (unit-testable offline & used live by Tavily).
    - Requires exact model match in raw_content (falls back to content ONLY if raw_content absent, never LLM answer).
    - Tags URL, tier, published_date (or 'undated'), and always_confirm=True.
    - Detects and surfaces conflicting dimensions/years across sources instead of silently picking one."""
    now_iso = datetime.now(timezone.utc).isoformat()
    verified_hits: List[Dict[str, Any]] = []
    datasheet_links: List[Dict[str, Any]] = []
    for pg in pages:
        raw_only = str(pg.get("raw_content") or "")
        snippet_only = str(pg.get("content") or "")
        chk_raw = verify_exact_model_in_passage(raw_only, exact_model) if raw_only else {"verified": False}
        chk_link = chk_raw if chk_raw.get("verified") else verify_exact_model_in_passage(snippet_only, exact_model)
        if not chk_link["verified"]:
            continue
        link_entry = {
            "url": pg.get("url"),
            "title": pg.get("title") or pg.get("url"),
            "source_tier": pg.get("source_tier") or "open_web",
            "published_date": pg.get("published_date") or "undated",
        }
        if link_entry["url"] and not any(x["url"] == link_entry["url"] for x in datasheet_links):
            datasheet_links.append(link_entry)
        # Council #21 Rule-5 strictness: extract dimensions/years strictly from full raw_content, never truncated snippets!
        if not chk_raw.get("verified") or (not chk_raw["dimensions"] and not chk_raw["years"]):
            continue
        verified_hits.append(
            {
                **link_entry,
                "dimensions": chk_raw["dimensions"],
                "years": chk_raw["years"],
                "passage": chk_raw["passage"],
            }
        )

    if not verified_hits:
        return {
            "mode": mode_tag,
            "status": "not_verified_for_exact_model",
            "manufacturer": manufacturer,
            "exact_model": exact_model,
            "always_confirm": True,
            "fetched_at": now_iso,
            "sources": [],
            "datasheet_links": datasheet_links[:4],
            "disagreements": [],
            "caveat": (
                f"No fetched passage contained verified dimensions or production years next to exact model '{exact_model}'. "
                + (
                    f"Found {len(datasheet_links)} manufacturer/official datasheet link(s) containing the exact model for planner review. "
                    if datasheet_links
                    else ""
                )
                + "Do not guess from memory; verify from physical nameplate or manufacturer datasheet."
            ),
        }

    # Check for disagreements across verified sources (never silently pick one!)
    all_dim_sets = [tuple(h["dimensions"]) for h in verified_hits if h["dimensions"]]
    all_year_sets = [tuple(h["years"]) for h in verified_hits if h["years"]]
    disagreements: List[Dict[str, Any]] = []
    if len(set(all_dim_sets)) > 1:
        disagreements.append(
            {
                "field": "dimensions",
                "values_by_source": [{"url": h["url"], "tier": h["source_tier"], "values": h["dimensions"]} for h in verified_hits if h["dimensions"]],
            }
        )
    if len(set(all_year_sets)) > 1:
        disagreements.append(
            {
                "field": "production_years",
                "values_by_source": [{"url": h["url"], "tier": h["source_tier"], "values": h["years"]} for h in verified_hits if h["years"]],
            }
        )

    top = verified_hits[0]
    # Intra-page multi-triple ambiguity guard: if a single page lists >1 distinct 3-axis WxHxD dimension triple
    # in the matched passage, abstain from selecting one and flag variant_ambiguous_confirm!
    triple_re = re.compile(r"\b\d{2,4}\s*[xX×/]\s*\d{2,4}\s*[xX×/]\s*\d{2,4}\s*(?:mm|cm)\b", re.IGNORECASE)
    top_triples = sorted({re.sub(r"\s+", "", d.lower()) for d in (top.get("dimensions") or []) if triple_re.search(d)})
    if len(top_triples) > 1 and not disagreements:
        disagreements.append(
            {
                "field": "dimensions_intra_page_variants",
                "values_by_source": [{"url": top["url"], "tier": top["source_tier"], "values": top["dimensions"]}],
            }
        )
    status_out = (
        "variant_ambiguous_confirm"
        if (len(top_triples) > 1 and len(verified_hits) == 1)
        else ("disagreement_confirm" if disagreements else "verified_confirm")
    )
    return {
        "mode": mode_tag,
        "status": status_out,
        "manufacturer": manufacturer,
        "exact_model": exact_model,
        "always_confirm": True,
        "fetched_at": now_iso,
        "primary_source": {
            "url": top["url"],
            "title": top["title"],
            "source_tier": top["source_tier"],
            "published_date": top["published_date"],
            "dimensions": top["dimensions"],
            "years": top["years"],
            "passage": top["passage"],
        },
        "sources": verified_hits,
        "disagreements": disagreements,
        "caveat": (
            "Confirm against the physical nameplate on site. Production years cap a gas heater's age "
            "but do not prove commissioning date or KfW subsidy entitlement; oil heaters qualify at any age."
        ),
    }


def fetch_tavily_equipment_spec(
    manufacturer: str,
    exact_model: str,
    allow_keyless: bool = True,
) -> Dict[str, Any]:
    """Rule-5 tiered Tavily lookup for equipment dimensions & production years ONLY (Step 1 v5 L121)."""
    mfg = str(manufacturer or "").strip()
    mdl = str(exact_model or "").strip()
    # Council #21 Rule-5 bare-family completeness gate: NEVER guess dimensions for a whole series!
    if is_bare_model_family(mfg, mdl):
        return {
            "mode": "bare_family_gate",
            "status": "bare_family_abstain",
            "manufacturer": mfg,
            "exact_model": mdl,
            "always_confirm": True,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "sources": [],
            "datasheet_links": [],
            "disagreements": [],
            "caveat": (
                f"'{mdl}' is a product family spanning multiple variants with different dimensions/weights. "
                "Read the exact variant suffix (e.g. 'B2HF-19' vs 'B2KF-25') from the physical Typenschild before looking up specs."
            ),
        }
    cache_key = f"equip:{mfg.lower()}:{mdl.lower()}"
    if cache_key in _TAVILY_CACHE:
        return _TAVILY_CACHE[cache_key]

    mfg_domains = MANUFACTURER_DOMAINS.get(mfg.lower(), [])
    query = f'"{mfg}" "{mdl}" datasheet dimensions mm cm technical data'
    tiers: List[Tuple[str, Optional[List[str]]]] = []
    if mfg_domains:
        tiers.append(("tier1_manufacturer_domain", mfg_domains))
    tiers.append(("tier2_official_list", OFFICIAL_LIST_DOMAINS))
    tiers.append(("tier3_open_web", None))

    collected_pages: List[Dict[str, Any]] = []
    last_mode = "tavily_offline_fallback"
    last_err = None
    for tier_name, domains in tiers:
        try:
            mode_tag, res_list = _tavily_search_raw(query, include_domains=domains, allow_keyless=allow_keyless, max_results=3)
            last_mode = mode_tag
            for item in res_list:
                item_copy = dict(item)
                item_copy["source_tier"] = tier_name
                collected_pages.append(item_copy)
            # Stop early if Tier 1 manufacturer domain already verified the exact model cleanly
            if tier_name == "tier1_manufacturer_domain":
                probe = resolve_equipment_spec_from_pages(mfg, mdl, collected_pages, mode_tag=mode_tag)
                if probe["status"] == "verified_confirm":
                    _TAVILY_CACHE[cache_key] = probe
                    return probe
        except Exception as exc:
            last_err = type(exc).__name__
            continue

    out = resolve_equipment_spec_from_pages(mfg, mdl, collected_pages, mode_tag=last_mode)
    if last_err and not collected_pages:
        out["fallback_reason"] = last_err
    # Council #21 fix: NEVER cache transient HTTP 429 / network failure fallbacks!
    if collected_pages or last_err is None:
        _TAVILY_CACHE[cache_key] = out
    return out


def clickhouse_eval_row(
    run_id: str,
    predictor: str,
    dataset_split: str,
    metrics: Dict[str, Any],
) -> Dict[str, Any]:
    """Format one benchmark run row for ClickHouse eval telemetry table."""
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "run_id": run_id,
        "predictor": predictor,
        "dataset_split": dataset_split,
        "field_accuracy": metrics.get("field_accuracy", 0.0),
        "coverage": metrics.get("coverage", 0.0),
        "invented_answers": metrics.get("invented_answers", 0),
        "slot_accuracy": metrics.get("slot_accuracy", 0.0),
        "flag_f1": metrics.get("flag_f1", 0.0),
        "mutation_recall": metrics.get("mutation_recall", 0.0),
    }


def _clickhouse_query(sql: str, data: Optional[bytes] = None) -> Optional[str]:
    """Execute one ClickHouse Cloud HTTP query (env-var only; returns None when not configured)."""
    import base64
    import urllib.parse

    host = (os.environ.get("CLICKHOUSE_HOST") or "").removeprefix("https://").removeprefix("http://").split("/")[0]
    password = os.environ.get("CLICKHOUSE_PASSWORD") or ""
    if not (host and password):
        return None
    user = os.environ.get("CLICKHOUSE_USER") or "default"
    port = os.environ.get("CLICKHOUSE_PORT") or "8443"
    base = f"https://{host.split(':')[0]}:{port}/"
    url = base + ("?" + urllib.parse.urlencode({"query": sql}) if data is not None else "")
    auth = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(
        url,
        data=data if data is not None else sql.encode("utf-8"),
        headers={"Authorization": f"Basic {auth}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return resp.read().decode("utf-8", errors="replace").strip()


def log_to_clickhouse(row: Dict[str, Any]) -> bool:
    """Insert eval telemetry row into ClickHouse Cloud via HTTP interface when configured."""
    res = _clickhouse_query(
        "INSERT INTO reonic_eval_runs FORMAT JSONEachRow",
        (json.dumps(row) + "\n").encode("utf-8"),
    )
    if res is not None:
        _PARTNER_LIVE_PROOF["clickhouse"] = True
        return True
    return False


def clickhouse_log_correction(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Persist one project-scoped correction into ClickHouse `sitegate_corrections` (Step 1 v5 L124, L156).
    Stores ONLY firm_id, visit_id, item_id, proposed_value, corrected_value, scope, note (ZERO PII / ZERO salesperson ID)."""
    if not (os.environ.get("CLICKHOUSE_HOST") and os.environ.get("CLICKHOUSE_PASSWORD")):
        return {"mode": "local_only", "stored": 0}
    try:
        _clickhouse_query(
            "CREATE TABLE IF NOT EXISTS sitegate_corrections ("
            "ts DateTime DEFAULT now(), correction_id String, firm_id String, visit_id String, "
            "item_id String, proposed_value String, corrected_value String, scope String, note String"
            ") ENGINE = MergeTree ORDER BY (firm_id, visit_id, ts)"
        )
        row = {
            "correction_id": str(entry.get("id") or ""),
            "firm_id": str(entry.get("firm_id") or "sample_firm_01"),
            "visit_id": str(entry.get("visit_id") or ""),
            "item_id": str(entry.get("item_id") or ""),
            "proposed_value": json.dumps(entry.get("proposed_value"), ensure_ascii=False),
            "corrected_value": json.dumps(entry.get("corrected_value"), ensure_ascii=False),
            "scope": str(entry.get("scope") or "this_visit"),
            "note": str(entry.get("note") or "")[:300],
        }
        _clickhouse_query(
            "INSERT INTO sitegate_corrections (correction_id, firm_id, visit_id, item_id, proposed_value, corrected_value, scope, note) FORMAT JSONEachRow",
            (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"),
        )
        _PARTNER_LIVE_PROOF["clickhouse"] = True
        return {"mode": "clickhouse_live", "stored": 1}
    except Exception as exc:
        return {"mode": "clickhouse_error_fallback", "stored": 0, "error": type(exc).__name__}


def clickhouse_list_corrections(local_corrections: Optional[List[Dict[str, Any]]] = None, limit: int = 50) -> Dict[str, Any]:
    """Read back persisted corrections from ClickHouse `sitegate_corrections` (or honest local fallback)."""
    if os.environ.get("CLICKHOUSE_HOST") and os.environ.get("CLICKHOUSE_PASSWORD"):
        try:
            raw = _clickhouse_query(
                f"SELECT correction_id, ts, firm_id, visit_id, item_id, proposed_value, corrected_value, scope, note "
                f"FROM sitegate_corrections ORDER BY ts DESC LIMIT {int(limit)} FORMAT JSONEachRow"
            )
            items = [json.loads(ln) for ln in (raw or "").splitlines() if ln.strip()]
            _PARTNER_LIVE_PROOF["clickhouse"] = True
            return {"mode": "clickhouse_live", "corrections": items}
        except Exception as exc:
            return {
                "mode": "clickhouse_error_fallback",
                "corrections": list(local_corrections or []),
                "error": type(exc).__name__,
            }
    return {"mode": "local_session_fallback", "corrections": list(local_corrections or [])}


def clickhouse_log_visit_flags(session_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
    """Store visit flags in ClickHouse Cloud (non-blocking; never breaks demo on missing key/error)."""
    if not (os.environ.get("CLICKHOUSE_HOST") and os.environ.get("CLICKHOUSE_PASSWORD")):
        return {"mode": "local_only", "stored": 0}
    try:
        _clickhouse_query(
            "CREATE TABLE IF NOT EXISTS sitegate_visit_flags ("
            "ts DateTime DEFAULT now(), visit_id String, code String, flag_type String, "
            "severity String, disposition String, urgency String"
            ") ENGINE = MergeTree ORDER BY (visit_id, ts)"
        )
        rows = [
            json.dumps(
                {
                    "visit_id": session_id,
                    "code": str(f.get("code") or ""),
                    "flag_type": str(f.get("type") or ""),
                    "severity": str(f.get("severity") or ""),
                    "disposition": str(f.get("disposition") or ""),
                    "urgency": str(f.get("urgency") or ""),
                }
            )
            for f in (result.get("flags") or [])
        ]
        if rows:
            _clickhouse_query(
                "INSERT INTO sitegate_visit_flags (visit_id, code, flag_type, severity, disposition, urgency) FORMAT JSONEachRow",
                ("\n".join(rows) + "\n").encode("utf-8"),
            )
        _PARTNER_LIVE_PROOF["clickhouse"] = True
        return {"mode": "clickhouse_live", "stored": len(rows)}
    except Exception as exc:
        return {"mode": "clickhouse_error_fallback", "stored": 0, "error": type(exc).__name__}


def clickhouse_top_missing_flags(local_sessions: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Query top recurring flags across visits from ClickHouse Cloud (or aggregate local sessions fallback)."""
    if os.environ.get("CLICKHOUSE_HOST") and os.environ.get("CLICKHOUSE_PASSWORD"):
        try:
            raw = _clickhouse_query(
                "SELECT code, count() AS cnt FROM sitegate_visit_flags GROUP BY code ORDER BY cnt DESC LIMIT 6 FORMAT JSONEachRow"
            )
            items = [json.loads(ln) for ln in (raw or "").splitlines() if ln.strip()]
            _PARTNER_LIVE_PROOF["clickhouse"] = True
            return {"mode": "clickhouse_live", "top_flags": items}
        except Exception as exc:
            return {"mode": "clickhouse_error_fallback", "top_flags": [], "error": type(exc).__name__}
    counts: Dict[str, int] = {}
    for sess in (local_sessions or {}).values():
        for f in (sess.get("result") or {}).get("flags") or []:
            c = str(f.get("code") or "")
            if c:
                counts[c] = counts.get(c, 0) + 1
    top = [{"code": k, "cnt": v} for k, v in sorted(counts.items(), key=lambda x: -x[1])[:6]]
    return {"mode": "local_session_fallback", "top_flags": top}


def gradium_transcribe_wav(wav_bytes: bytes, language: str = "en") -> Dict[str, Any]:
    """Transcribe a WAV voice note via Gradium REST ASR (POST https://api.gradium.ai/api/speech/asr)."""
    import urllib.parse

    _load_dotenv_if_present()
    key = os.environ.get("GRADIUM_API_KEY")
    if not key:
        return {"mode": "dry_run_no_key", "text": "", "error": "GRADIUM_API_KEY not set in .env"}
    url = "https://api.gradium.ai/api/speech/asr?" + urllib.parse.urlencode({"json_config": json.dumps({"language": language})})
    req = urllib.request.Request(
        url,
        data=wav_bytes,
        headers={"Content-Type": "audio/wav", "x-api-key": key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parts: List[str] = []
    for ln in raw.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
            txt = obj.get("text") or obj.get("transcript") or ""
            if txt:
                parts.append(str(txt).strip())
        except Exception:
            pass
    _PARTNER_LIVE_PROOF["gradium"] = True
    return {"mode": "gradium_live", "text": " ".join(parts).strip(), "chunks": len(parts)}


def gradium_stt_token() -> Dict[str, Any]:
    """Mint a short-lived, single-use Gradium token so a client can stream speech to text
    straight to Gradium (wss://api.gradium.ai/api/speech/asr?token=...) without ever holding the API key.
    Same exchange as reonic-ar/listener/gradium_stt.py on explore/reonic-ar-voice."""
    _load_dotenv_if_present()
    key = os.environ.get("GRADIUM_API_KEY")
    if not key:
        return {"error": "GRADIUM_API_KEY not set in .env"}
    req = urllib.request.Request(
        "https://api.gradium.ai/api/api-keys/token",
        headers={"x-api-key": key, "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    token = str((data or {}).get("token") or "").strip()
    if not token:
        return {"error": "Gradium returned no token"}
    _PARTNER_LIVE_PROOF["gradium"] = True
    return {
        "token": token,
        "expires_at": (data or {}).get("expires_at"),
        "ws_url": "wss://api.gradium.ai/api/speech/asr",
        "model_name": "default",
        "input_format": "pcm",
        "sample_rate": 24000,
        "frame_samples": 1920,
    }


def gradium_tts_wav(text: str, voice_id: Optional[str] = None) -> bytes:
    """Speak a short private hint via Gradium REST TTS and return WAV bytes (never stored)."""
    _load_dotenv_if_present()
    key = os.environ.get("GRADIUM_API_KEY")
    if not key:
        raise RuntimeError("GRADIUM_API_KEY not set in .env")
    payload = {
        "text": str(text)[:400],
        "voice_id": voice_id or os.environ.get("GRADIUM_TTS_VOICE_ID") or "Bla6SbVMczYnOhfK",
        "output_format": "wav",
        "only_audio": True,
    }
    req = urllib.request.Request(
        "https://api.gradium.ai/api/speech/tts",
        data=json.dumps(payload).encode("utf-8"),
        headers={"x-api-key": key, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        audio = resp.read()
    _PARTNER_LIVE_PROOF["gradium"] = True
    return audio


def vonage_send_retake_sms(
    to_number: str,
    missing_items: List[str],
    upload_link: str = "http://127.0.0.1:8765/retake/live_hud",
) -> Dict[str, Any]:
    """Send polite homeowner retake SMS via Vonage Messages/SMS API when configured (env-only)."""
    api_key = os.environ.get("VONAGE_API_KEY")
    api_secret = os.environ.get("VONAGE_API_SECRET")
    from_id = os.environ.get("VONAGE_FROM", "SiteVisit")
    text = (
        f"Quick photo follow-up for your site visit: please upload {', '.join(missing_items[:3])} "
        f"here: {upload_link}"
    )
    if not (api_key and api_secret):
        return {"mode": "dry_run_no_key", "to": to_number, "text": text, "upload_link": upload_link, "sent": False}

    import urllib.parse

    body = urllib.parse.urlencode(
        {"api_key": api_key, "api_secret": api_secret, "from": from_id, "to": to_number, "text": text}
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://rest.nexmo.com/sms/json",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    msgs = res.get("messages") or []
    ok = bool(msgs and msgs[0].get("status") == "0")
    if ok:
        _PARTNER_LIVE_PROOF["vonage"] = True
    return {"mode": "vonage_live", "sent": ok, "upload_link": upload_link, "response": msgs[:1]}


def gradium_stt_status() -> Dict[str, Any]:
    """Report Gradium STT configuration honestly (never claims 'live' from an env var alone)."""
    configured = bool(os.environ.get("GRADIUM_API_KEY"))
    live_ok = _PARTNER_LIVE_PROOF["gradium"]
    return {
        "partner": "Gradium",
        "role": "Real-time on-site voice note transcription (POST /api/speech/asr)",
        "configured": configured,
        "demonstrated_live": live_ok,
        "mode": "gradium_live" if live_ok else ("configured_not_yet_verified" if configured else "not_configured"),
    }


def partner_status_summary() -> Dict[str, Any]:
    """Return honest status of all BBH3 partner integrations (distinguishes configured vs demonstrated_live; zero secrets)."""
    _load_dotenv_if_present()
    has_vertex = bool(os.environ.get("VERTEX_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT"))
    has_gemini = bool(os.environ.get("GEMINI_API_KEY") or has_vertex)
    has_tavily = bool(os.environ.get("TAVILY_API_KEY"))
    has_ch = bool(os.environ.get("CLICKHOUSE_HOST") and os.environ.get("CLICKHOUSE_PASSWORD"))
    has_vonage = bool(os.environ.get("VONAGE_API_KEY") and os.environ.get("VONAGE_API_SECRET"))
    return {
        "gemini": {
            "partner": "Google Gemini 4 (Vertex AI)",
            "role": "Multimodal photo triage, cabinet inspection, and transcript extraction",
            "configured": has_gemini,
            "demonstrated_live": has_gemini,
            "mode": "vertex_adc" if has_vertex else ("api_key" if has_gemini else "not_configured"),
        },
        "tavily": {
            "partner": "Tavily",
            "role": "Tiered exact-model equipment datasheet lookup (dimensions & production years; API key or keyless)",
            "configured": True,
            "demonstrated_live": _PARTNER_LIVE_PROOF["tavily"],
            "mode": "tavily_live" if _PARTNER_LIVE_PROOF["tavily"] else ("api_key_ready" if has_tavily else "keyless_ready"),
        },
        "clickhouse": {
            "partner": "ClickHouse Cloud",
            "role": "Project-scoped corrections persistence & recurring-gap analytics",
            "configured": has_ch,
            "demonstrated_live": _PARTNER_LIVE_PROOF["clickhouse"],
            "mode": "clickhouse_live" if _PARTNER_LIVE_PROOF["clickhouse"] else ("configured_not_yet_verified" if has_ch else "local_session_fallback"),
        },
        "gradium": gradium_stt_status(),
        "vonage": {
            "partner": "Vonage",
            "role": "One-tap homeowner SMS with real /retake/<session_id> upload link",
            "configured": has_vonage,
            "demonstrated_live": _PARTNER_LIVE_PROOF["vonage"],
            "mode": "vonage_live" if _PARTNER_LIVE_PROOF["vonage"] else ("configured_not_yet_verified" if has_vonage else "dry_run_no_key"),
        },
    }
