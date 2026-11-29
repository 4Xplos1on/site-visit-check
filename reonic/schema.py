"""Deterministic loader and validator for Reonic checklist templates (checklist.types.ts).

Supports ANY checklist built from Reonic's block/segment/item schema, including
conditional visibility (`ConditionalAction` on `partFilled`).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

DEFAULT_DATA_CANDIDATES = [
    Path(__file__).resolve().parents[1] / "kb" / "sources" / "raw" / "reonic-data" / "data_reonic_big_hack",
    Path(__file__).resolve().parents[2] / "bbh3" / "kb" / "sources" / "raw" / "reonic-data" / "data_reonic_big_hack",
    Path(__file__).resolve().parents[3] / "bbh3" / "kb" / "sources" / "raw" / "reonic-data" / "data_reonic_big_hack",
]

DEFAULT_IMAGES_CANDIDATES = [
    Path(__file__).resolve().parents[1] / "kb" / "sources" / "raw" / "reonic-images" / "Hackathon Images",
    Path(__file__).resolve().parents[1] / "kb" / "sources" / "raw" / "reonic-data" / "data_reonic_big_hack" / "images" / "Hackathon Images",
    Path(__file__).resolve().parents[2] / "bbh3" / "kb" / "sources" / "raw" / "reonic-images" / "Hackathon Images",
    Path(__file__).resolve().parents[3] / "bbh3" / "kb" / "sources" / "raw" / "reonic-images" / "Hackathon Images",
    Path(__file__).resolve().parents[3] / "bbh3" / "kb" / "sources" / "raw" / "reonic-data" / "data_reonic_big_hack" / "images" / "Hackathon Images",
]

FILLABLE_TYPES = {"Radio", "Checkbox", "Freetext"}
DISPLAY_ONLY_TYPES = {
    "Title",
    "Description",
    "PlannedLayout",
    "Datasheets",
    "ComponentList",
    "CircuitPlan",
}


SYNTHETIC_CHECKLIST_PATH = Path(__file__).resolve().parent / "holdout" / "conditional_checklist_sample.json"


def resolve_data_dir(allow_missing: bool = False) -> Optional[Path]:
    env_dir = os.environ.get("REONIC_DATA_DIR")
    if env_dir and Path(env_dir).exists():
        return Path(env_dir)
    for c in DEFAULT_DATA_CANDIDATES:
        if c.exists():
            return c
    if allow_missing:
        return None
    raise FileNotFoundError(
        "Reonic data dir not found. Set REONIC_DATA_DIR or unpack data_reonic_big_hack.zip "
        "per kb/sources/raw/reonic-data/README.md."
    )


def resolve_images_dir(allow_missing: bool = False) -> Optional[Path]:
    env_dir = os.environ.get("REONIC_IMAGES_DIR")
    if env_dir and Path(env_dir).exists():
        return Path(env_dir)
    for c in DEFAULT_IMAGES_CANDIDATES:
        if c.exists():
            return c
    if allow_missing:
        return None
    raise FileNotFoundError("Reonic images dir not found. Set REONIC_IMAGES_DIR.")


@dataclass
class ChecklistItemSpec:
    id: str
    type: str
    title: str
    description: str
    block_name: str
    segment_name: str
    required: bool
    parts: List[Dict[str, Any]] = field(default_factory=list)
    conditional_action: Optional[Dict[str, Any]] = None
    block_conditional: Optional[Dict[str, Any]] = None
    segment_conditional: Optional[Dict[str, Any]] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def part_ids(self) -> Set[str]:
        return {p["id"] for p in self.parts if "id" in p}

    @property
    def option_texts(self) -> List[str]:
        return [p.get("text", p.get("title", "")) for p in self.parts]

    def text_for_part_id(self, part_id: str) -> Optional[str]:
        for p in self.parts:
            if p.get("id") == part_id:
                return p.get("text") or p.get("title")
        return None

    def part_id_for_text(self, text: str) -> Optional[str]:
        norm = text.strip().lower()
        for p in self.parts:
            cand = (p.get("text") or p.get("title") or "").strip().lower()
            if cand == norm:
                return p.get("id")
        return None


@dataclass
class ImageSlotSpec:
    item_id: str
    part_id: str
    item_title: str
    part_title: str
    description: str
    block_name: str
    segment_name: str
    required: bool
    max_attachments: int
    allowed_attachment_type: str


class ReonicChecklistSchema:
    """Loaded representation of a Reonic checklist template."""

    def __init__(self, raw: Dict[str, Any]):
        self.raw = raw
        self.name: Optional[str] = raw.get("name")
        self.type: str = raw["type"]
        self.blocks: List[Dict[str, Any]] = raw.get("blocks", [])
        self.items_by_id: Dict[str, ChecklistItemSpec] = {}
        self.items_in_order: List[ChecklistItemSpec] = []
        self.image_slots_by_part_id: Dict[str, ImageSlotSpec] = {}
        self.image_slots_in_order: List[ImageSlotSpec] = []
        self._index()

    @classmethod
    def from_file(cls, path: Optional[Path] = None, allow_synthetic_fallback: bool = False) -> "ReonicChecklistSchema":
        if path is None:
            data_dir = resolve_data_dir(allow_missing=allow_synthetic_fallback)
            if data_dir is not None and (data_dir / "checklist.example.en.json").exists():
                path = data_dir / "checklist.example.en.json"
            elif allow_synthetic_fallback and SYNTHETIC_CHECKLIST_PATH.exists():
                path = SYNTHETIC_CHECKLIST_PATH
            else:
                raise FileNotFoundError("checklist.example.en.json not found; set REONIC_DATA_DIR.")
        with open(path, "r", encoding="utf-8") as f:
            return cls(json.load(f))

    def _index(self) -> None:
        for block in self.blocks:
            b_name = block["name"]
            b_cond = block.get("conditionalAction")
            for seg in block.get("segments", []):
                s_name = seg["name"]
                s_cond = seg.get("conditionalAction")
                for item in seg.get("items", []):
                    it_type = item["type"]
                    parts = item.get("parts", [])
                    if it_type in ("Checkbox", "Image"):
                        req = any(bool(p.get("required")) for p in parts)
                    else:
                        req = bool(item.get("required", False))
                    spec = ChecklistItemSpec(
                        id=item["id"],
                        type=it_type,
                        title=item.get("title", ""),
                        description=item.get("description", ""),
                        block_name=b_name,
                        segment_name=s_name,
                        required=req,
                        parts=parts,
                        conditional_action=item.get("conditionalAction"),
                        block_conditional=b_cond,
                        segment_conditional=s_cond,
                        raw=item,
                    )
                    self.items_by_id[spec.id] = spec
                    self.items_in_order.append(spec)
                    if it_type == "Image":
                        for p in parts:
                            slot = ImageSlotSpec(
                                item_id=spec.id,
                                part_id=p["id"],
                                item_title=spec.title,
                                part_title=p.get("title", ""),
                                description=p.get("description", "") or spec.description,
                                block_name=b_name,
                                segment_name=s_name,
                                required=bool(p.get("required", False)),
                                max_attachments=int(p.get("maxAttachments", 10)),
                                allowed_attachment_type=p.get("allowedAttachmentType", "Image"),
                            )
                            self.image_slots_by_part_id[slot.part_id] = slot
                            self.image_slots_in_order.append(slot)

    @property
    def fillable_items(self) -> List[ChecklistItemSpec]:
        return [it for it in self.items_in_order if it.type in FILLABLE_TYPES]

    @property
    def signature_items(self) -> List[ChecklistItemSpec]:
        return [it for it in self.items_in_order if it.type == "Signature"]

    @property
    def image_items(self) -> List[ChecklistItemSpec]:
        return [it for it in self.items_in_order if it.type == "Image"]

    def _eval_condition(
        self,
        cond_action: Optional[Dict[str, Any]],
        filled_parts: Set[Tuple[str, str]],
        visible_items: Set[str],
    ) -> bool:
        """Returns True if visible under checklist.types.ts rules."""
        if not cond_action:
            return True
        action = cond_action.get("action")
        cond = cond_action.get("condition", {})
        if cond.get("type") != "partFilled":
            return True
        target_item = cond.get("itemId", "")
        target_part = cond.get("partId", "")
        expected_filled = bool(cond.get("filled", True))
        # Per checklist.types.ts: parts of a hidden item count as not filled
        actual_filled = (target_item in visible_items) and ((target_item, target_part) in filled_parts)
        holds = actual_filled == expected_filled
        if action == "show":
            return holds
        if action == "hide":
            return not holds
        return True

    def visible_item_ids(
        self,
        filled_items: Dict[str, Dict[str, Any]],
        image_slots: Optional[Dict[str, List[str]]] = None,
    ) -> Set[str]:
        """Deterministically evaluate ConditionalAction across blocks, segments, and items."""
        image_slots = image_slots or {}
        filled_parts: Set[Tuple[str, str]] = set()
        for item_id, ans in filled_items.items():
            # Council #21 fix: ConditionalAction partFilled requires confirmed 'filled' status
            # (unconfirmed 'conflict' or 'needs_human' must NEVER silently hide downstream blocks;
            # bare dict fixtures without a 'status' key remain supported for unit tests).
            st = ans.get("status")
            if st is not None and st != "filled":
                continue
            for pid in ans.get("part_ids") or []:
                filled_parts.add((item_id, pid))
        for part_id, files in image_slots.items():
            if files and part_id in self.image_slots_by_part_id:
                slot = self.image_slots_by_part_id[part_id]
                filled_parts.add((slot.item_id, part_id))

        visible: Set[str] = set()
        for block in self.blocks:
            if not self._eval_condition(block.get("conditionalAction"), filled_parts, visible):
                continue
            for seg in block.get("segments", []):
                if not self._eval_condition(seg.get("conditionalAction"), filled_parts, visible):
                    continue
                for item in seg.get("items", []):
                    if self._eval_condition(item.get("conditionalAction"), filled_parts, visible):
                        visible.add(item["id"])
        return visible

    def validate_checklist_output(self, doc: Dict[str, Any]) -> List[str]:
        """Deterministic schema check on a gold/holdout/predicted checklist document."""
        errors: List[str] = []
        items = doc.get("items", {})
        if not isinstance(items, dict):
            return ["'items' must be a dict keyed by item UUID."]

        for item_id, entry in items.items():
            if item_id not in self.items_by_id:
                errors.append(f"Unknown item UUID: {item_id}")
                continue
            spec = self.items_by_id[item_id]
            status = entry.get("status")
            val = entry.get("value")
            part_ids = entry.get("part_ids") or []

            if spec.type == "Signature":
                if status not in ("signature_human_only", "missing", "unknown", None) or val not in (None, ""):
                    errors.append(f"Signature item {item_id} ({spec.title}) MUST NOT be filled by AI.")
            elif spec.type == "Radio":
                if part_ids:
                    if len(part_ids) > 1:
                        errors.append(f"Radio item {item_id} selected >1 part_ids: {part_ids}")
                    for pid in part_ids:
                        if pid not in spec.part_ids:
                            errors.append(f"Radio item {item_id} invalid part_id: {pid}")
                if status == "filled" and isinstance(val, str):
                    if spec.part_id_for_text(val) is None:
                        errors.append(
                            f"Radio item {item_id} ({spec.title}) value '{val}' not in allowed options {spec.option_texts}"
                        )
            elif spec.type == "Checkbox":
                for pid in part_ids:
                    if pid not in spec.part_ids:
                        errors.append(f"Checkbox item {item_id} invalid part_id: {pid}")
                if status == "filled" and isinstance(val, list):
                    for v in val:
                        if spec.part_id_for_text(str(v)) is None:
                            errors.append(
                                f"Checkbox item {item_id} ({spec.title}) value '{v}' not in {spec.option_texts}"
                            )

        slots = doc.get("image_slots", {})
        if isinstance(slots, dict):
            for k, v in slots.items():
                # Could be either part_id -> [files] or filename -> part_id (ground truth photo map)
                if isinstance(v, list):
                    if k != "none" and k not in self.image_slots_by_part_id:
                        errors.append(f"Unknown image slot part_id: {k}")
                elif isinstance(v, str):
                    if v != "none" and v not in self.image_slots_by_part_id:
                        errors.append(f"Photo '{k}' mapped to unknown image slot part_id: {v}")
        return errors

    def compact_prompt_summary(self) -> str:
        """Compact schema listing for LLM prompts (all fillable items + 18 image slots)."""
        lines = [f"Checklist type: {self.type}", "=== FILLABLE ITEMS (Radio / Checkbox / Freetext) ==="]
        for it in self.fillable_items:
            opts = f" | options={it.option_texts}" if it.parts else ""
            req = "REQUIRED" if it.required else "optional"
            lines.append(f"- [{it.id}] ({it.block_name} > {it.segment_name}) {it.type} [{req}]: {it.title}{opts}")
        lines.append("\n=== IMAGE SLOTS (ImagePart UUIDs) ===")
        for sl in self.image_slots_in_order:
            req = "REQUIRED" if sl.required else "optional"
            lines.append(f"- [{sl.part_id}] ({sl.block_name} > {sl.segment_name}) [{req}]: {sl.part_title} ({sl.description})")
        lines.append("\n=== SIGNATURE ITEMS (NEVER FILL - LEAVE HUMAN ONLY) ===")
        for sg in self.signature_items:
            lines.append(f"- [{sg.id}] ({sg.block_name} > {sg.segment_name}): {sg.title}")
        return "\n".join(lines)
