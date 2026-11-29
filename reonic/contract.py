"""Shared JSON stage contract for the Reonic Site Visit Copilot pipeline."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class EvidenceItem:
    type: str  # "photo" | "transcript" | "voice_note" | "rule" | "user_edit"
    file: Optional[str] = None
    box_2d: Optional[List[int]] = None  # [ymin, xmin, ymax, xmax] scaled 0..1000
    label: Optional[str] = None
    timeSeconds: Optional[float] = None
    speaker: Optional[str] = None
    role: Optional[str] = None
    quote: Optional[str] = None
    url: Optional[str] = None


@dataclass
class PhotoTriage:
    file: str
    category: str
    primary_slot_part_id: str  # ImagePart UUID or "none"
    secondary_slot_part_ids: List[str] = field(default_factory=list)
    quality: str = "good"  # "good" | "minor_issue" | "retake_required"
    quality_issues: List[str] = field(default_factory=list)
    retake_instruction: Optional[str] = None
    hazards: List[str] = field(default_factory=list)
    visual_facts: Dict[str, Any] = field(default_factory=dict)
    cabinet_inspection: Dict[str, Any] = field(default_factory=dict)
    bounding_boxes: List[Dict[str, Any]] = field(default_factory=list)
    confidence: float = 0.85
    one_line_reason: str = ""
    object_label: str = "primary"
    component_scope: str = "whole_asset"  # "whole_asset" | "boiler_body" | "burner_unit" | "hot_water_tank" | "sub_distribution_panel"
    capture_medium: str = "installed_physical_hardware"  # "installed_physical_hardware" | "printed_manual_or_brochure" | "customer_invoice_or_protocol" | "digital_screen_recapture" | "cannot_tell"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ChecklistAnswer:
    item_id: str
    title: str
    type: str
    status: str  # "filled" | "unknown" | "missing" | "conflict" | "needs_human" | "signature_human_only"
    value: Any = None
    part_ids: List[str] = field(default_factory=list)
    confidence: float = 0.0
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FlagItem:
    type: str  # "missing" | "conflict" | "overlooked" | "photo_quality" | "engineering_constraint"
    severity: str  # "high" | "medium" | "low"
    code: str
    text: str
    target_item_id: Optional[str] = None
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    retake_action: Optional[str] = None
    eur_impact: Optional[str] = None
    rule_citation: Optional[str] = None
    disposition: str = "unresolved"  # "retake" | "unresolved" | "specialist_review"
    entity_id: Optional[str] = None
    issue_codes: Optional[List[str]] = None

    def to_dict(self) -> Dict[str, Any]:
        out = asdict(self)
        if out.get("issue_codes") is None:
            out.pop("issue_codes", None)
        return out
