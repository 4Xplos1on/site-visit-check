"""DONE 5: Risk-Ranked Failure Map Generator (`python -m reonic.failure_map`).

Reads a benchmark report JSON (e.g., baseline_gemini vs. pipeline_gemini) and ranks
failure modes by relative installer impact class (high / medium / low; no unverified EUR figures).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List

RISK_WEIGHTS = [
    ("asbestos", 100, "High: possible asbestos roof (specialist confirmation required)"),
    ("meter_cabinet", 80, "High: likely VDE-AR-N 4100 meter cabinet replacement"),
    ("wood_board", 80, "High: likely VDE-AR-N 4100 wooden-board cabinet replacement"),
    ("kitchen_combi", 80, "High: indoor HP unit relocation & plumbing reroute"),
    ("cracked", 75, "High: damaged beaver-tail roof repair before PV mount"),
    ("scaffolding", 70, "High: special scaffolding / access equipment"),
    ("overload", 70, "High: HAK capacity check + § 14a EnWG control setup"),
    ("hak", 65, "High: HAK / VNB grid capacity check"),
    ("nar", 55, "Medium: closed NAR cover (electrician check required)"),
    ("passage", 50, "Medium: tight passage / low-profile buffer tank clearance"),
    ("hot_water", 50, "Medium: DHW storage tank scoping conflict"),
    ("solar_thermal", 45, "Medium: roof solar thermal layout conflict"),
    ("neighbor", 55, "Medium: outdoor unit close to neighbour (planner acoustic check)"),
    ("missing", 30, "Low: missing required photo (second-trip driver)"),
    ("retake", 30, "Low: unusable photo retake (second-trip driver)"),
]


def _estimate_impact(code_or_text: str) -> tuple[int, str]:
    low = code_or_text.lower()
    for kw, score, label in RISK_WEIGHTS:
        if kw in low:
            return score, label
    return 25, "Low: revisit or offer rework risk"


def build_failure_map(report_path: Path, out_md: Path) -> str:
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    failures: List[Dict[str, Any]] = []

    # 1. Missed adversarial mutations
    mut_details = rep.get("splits", {}).get("mutations", {}).get("details", [])
    for d in mut_details:
        if not d.get("detected"):
            exp = ", ".join(d.get("expected_codes") or [])
            rank_pts, desc = _estimate_impact(exp + " " + str(d.get("id")))
            failures.append(
                {
                    "rank_pts": rank_pts,
                    "source": f"mutation:{d['id']}",
                    "failure_type": d.get("mutation_type", "mutation_miss"),
                    "example": f"Missed expected flag(s) [{exp}]",
                    "impact": desc,
                }
            )

    # 2. Per-visit invented answers or low flag F1 on gold / holdout
    for split in ("holdout", "gold"):
        for v in rep.get("splits", {}).get(split, {}).get("per_visit", []):
            if v.get("invented_answers", 0) > 0:
                failures.append(
                    {
                        "rank_pts": 60,
                        "source": f"{split}:{v['visit_id']}",
                        "failure_type": "invented_hallucination",
                        "example": f"Invented {v['invented_answers']}/{v['unknown_total']} answers on unknown fields",
                        "impact": "High: silent assumption risking wrong offer or install rework",
                    }
                )
            if v.get("signature_violations", 0) > 0:
                failures.append(
                    {
                        "rank_pts": 95,
                        "source": f"{split}:{v['visit_id']}",
                        "failure_type": "signature_violation",
                        "example": f"AI illegally filled {v['signature_violations']} human-only Signature item(s)",
                        "impact": "High: compliance / contract invalidation",
                    }
                )
            if v.get("flag_recall", 1.0) < 0.9:
                failures.append(
                    {
                        "rank_pts": 55,
                        "source": f"{split}:{v['visit_id']}",
                        "failure_type": "missed_visit_flags",
                        "example": f"Flag recall {v['flag_recall']*100:.1f}% ({v['matched_gt_flags']}/{v['gt_flags']} flags caught)",
                        "impact": "Medium: unflagged issue or missing photo (second-trip driver)",
                    }
                )

    failures.sort(key=lambda x: x["rank_pts"], reverse=True)
    lines = [
        f"# Risk-Ranked Failure Map (`{rep.get('predictor')}` · run `{rep.get('run_id')}`)",
        "",
        "Top failures ranked by relative installer impact class (`High / Medium / Low`; no unverified EUR figures).",
        "",
        "| Rank | Source | Failure Mode | Example | Impact Class |",
        "|---:|---|---|---|---|",
    ]
    if not failures:
        lines.append("| - | all splits | None detected | 0 missed mutations, 0 invented answers, 0 signature violations | None |")
    else:
        for idx, f in enumerate(failures[:10], 1):
            lines.append(
                f"| {idx} | `{f['source']}` | `{f['failure_type']}` | {f['example']} | {f['impact']} |"
            )

    md = "\n".join(lines) + "\n"
    out_md.write_text(md, encoding="utf-8")
    return md


def main() -> None:
    ap = argparse.ArgumentParser(description="Generate cost-ranked top-10 failure map from a bench JSON report.")
    ap.add_argument("--report", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    print(build_failure_map(Path(args.report), Path(args.out)))


if __name__ == "__main__":
    main()
