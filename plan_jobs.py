import io
import gc
import subprocess
from pathlib import Path
import os
import sys
import threading
import traceback
from collections import Counter

import job_store as store
from plan_engine import (
    analyze_schedule, apply_sheet_facts, classify_plan_page, iter_pdf_sheets, sheet_title_type,
    pre_extract_plan_data,
    sanitize_plan_data,
    analyze_pdf_text_with_ai,
    analyze_image_with_ai,
    merge_plan_data,
    render_pdf_page_to_png,  # Compatibility for tools that imported this helper.
    render_vision_page, check_memory_error,
    get_pdf_page_count,
    extract_page_text,  # Re-export the existing helper for older callers.
    release_pdf_cache,
)

JOB_VERSION = store.VERSION
MAX_MVP_PAGES = 100
BATCH_SIZE = 5
_ISOLATED = object()
_MIB = 1024 * 1024
_MAX_CHILD_MIB = 260
_MAX_COMBINED_MIB = 390  # Leave room for the host, Gunicorn and unrelated requests.
_MEMORY_EXIT = 75

GLOBAL_FACT_VOTE_FIELDS = [
    "project_type",
    "estimated_size_sqft",
    "stories",
    "bedrooms",
    "bathrooms",
    "foundation_type",
    "roof_type",
    "materials_hint"
]


def normalize_vote_value(value):
    if value in (None, "", [], {}):
        return None

    if isinstance(value, float):
        return round(value)

    if isinstance(value, int):
        return value

    return str(value).strip()

PAGE_TYPE_VOTE_WEIGHTS = {
    "cover_sheet": 5,
    "project_data": 5,
    "floor_plan": 4,
    "foundation": 3,
    "roof_plan": 3,
    "site_civil": 2,
    "structural": 2,
    "mechanical": 1,
    "electrical": 1,
    "plumbing": 1,
    "details": 1,
    "unknown": 0
}


def get_page_vote_weight(page_type):
    return PAGE_TYPE_VOTE_WEIGHTS.get(page_type, 1)

def vote_global_facts(page_results):
    votes = {field: Counter() for field in GLOBAL_FACT_VOTE_FIELDS}
    source_pages = {field: {} for field in GLOBAL_FACT_VOTE_FIELDS}

    for page in page_results:
        parsed = page.get("parsed") or {}
        page_type = page.get("page_type", "unknown")
        page_tags = page.get("page_tags", [])
        page_number = page.get("page")

        parsed = apply_field_page_type_gate(parsed, page_type)

        for field in GLOBAL_FACT_VOTE_FIELDS:
            if not is_trusted_for_global_facts(page_type, page_tags) and field not in {
                "foundation_type", "roof_type", "materials_hint"
            }:
                continue
            raw_value = parsed.get(field)
            value = (raw_value if field == "bathrooms" and isinstance(raw_value, float)
                     else normalize_vote_value(raw_value))
            if field == "estimated_size_sqft" and value is not None:
                try:
                    if float(value) < 500:
                        continue
                except Exception:
                    continue

            if value is None:
                continue

            weight = get_page_vote_weight(page_type)

            if weight <= 0:
                continue

            # Field-specific trust boosts
            if field in ["project_type", "estimated_size_sqft", "stories"] and page_type == "cover_sheet":
                weight += 2

            if field in ["bedrooms", "bathrooms"] and page_type == "floor_plan":
                weight += 2

            if field == "foundation_type" and page_type == "foundation":
                weight += 2

            if field == "roof_type" and page_type == "roof_plan":
                weight += 2

            votes[field][value] += weight

            if value not in source_pages[field]:
                source_pages[field][value] = []

            source_pages[field][value].append(page_number)

    final_facts = {}
    confidence = {}

    for field, counter in votes.items():
        if not counter:
            continue

        winner, winner_votes = counter.most_common(1)[0]
        total_votes = sum(counter.values())

        final_facts[field] = winner

        confidence[field] = {
            "value": winner,
            "confidence_percent": round((winner_votes / total_votes) * 100),
            "votes": winner_votes,
            "total_votes": total_votes,
            "source_pages": source_pages[field].get(winner, [])
        }

    return final_facts, confidence


def create_plan_job(filename):
    return store.create(filename)


def report_view(result):
    """Only the dashboard opts into this projection. Keep the original evidence intact."""
    parsed = dict(result.get("parsed") or {})
    if isinstance(parsed.get("quantity_data"), dict):
        quantity = dict(parsed["quantity_data"])
        records = quantity.pop("raw_measurements", None)
        if isinstance(records, list):
            quantity["raw_measurement_count"] = len(records)
            quantity["area_measurements"] = [
                row for row in records if isinstance(row, dict) and row.get("category") == "area"
            ]
        quantity.pop("raw_extraction_pages", None)
        quantity.pop("raw_extractions", None)
        parsed["quantity_data"] = quantity
    report = {key: result[key] for key in ("mode", "pages_requested", "pages_analyzed") if key in result}
    return {**report, "parsed": parsed, "view": "report"}


def _finish_job(job, result=None, error=None):
    store.finish(job, result=result, report=report_view(result) if result is not None else None, error=error)
    _log(job, job["status"])


def _log(job, message):
    # Only a short reference in application logs. Never log plans, API keys or raw model responses.
    memory = ""
    try:
        import resource
        # Linux reports maximum resident set size in KiB.
        units = 1024 ** 2 if sys.platform == 'darwin' else 1024
        memory = "peak_worker_mib=" + str(round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / units))
    except (ImportError, OSError, AttributeError):
        pass
    print("AIas plan", job["job_id"][:8], "pid", os.getpid(), message,
          "page", job.get("current_page") or job["pages_processed"], "of", job["pages_target"], memory, flush=True)


def get_plan_job(job_id, view="full"):
    return store.snapshot(job_id, view)


def build_contractor_plan_summary(parsed):
    summary = []

    project_type = parsed.get("project_type")
    size = parsed.get("estimated_size_sqft")
    stories = parsed.get("stories")
    materials = parsed.get("materials_hint")
    foundation = parsed.get("foundation_type")
    roof = parsed.get("roof_type")

    if project_type:
        summary.append(f"Detected project type appears to be {project_type}.")

    if size:
        summary.append(f"Detected approximate project size is {int(round(size)):,} sqft.")

    if stories:
        summary.append(f"The plan appears to show a {stories}-story structure.")

    if materials:
        summary.append(f"Material clues include: {materials}.")

    if foundation:
        summary.append(f"Foundation condition appears to involve {foundation}.")

    if roof:
        summary.append(f"Roof type appears to be {roof}.")

    scope = parsed.get("scope_of_work") or []
    if scope:
        summary.append("Detected scope items include " + ", ".join(scope[:8]) + ".")

    risks = parsed.get("risk_flags") or []
    site = parsed.get("site_constraints") or []
    structural = parsed.get("structural_flags") or []

    all_risks = risks + site + structural

    if all_risks:
        summary.append(
            "Contractor should review these risk items closely: "
            + ", ".join(all_risks[:8])
            + "."
        )

    systems = parsed.get("mechanical_systems") or []
    if systems:
        summary.append(
            "MEP/system coordination may be needed for: "
            + ", ".join(systems[:8])
            + "."
        )

    if not summary:
        return "The uploaded plan was analyzed, but not enough reliable construction detail was detected to generate a strong contractor summary."

    return " ".join(summary)

def is_valid_project_type(value):
    if not value:
        return False

    value = str(value).lower().strip()

    invalid = [
        "structural",
        "mechanical",
        "electrical",
        "plumbing",
        "foundation",
        "roofing",
        "roof",
        "civil",
        "details",
        "modular construction"
    ]

    return value not in invalid

def build_page_insight(page_type, parsed):
    clues = []

    if (
        parsed.get("project_type")
        and page_type == "cover_sheet"
        and is_valid_project_type(parsed.get("project_type"))
    ):
        clues.append(f"project type: {parsed.get('project_type')}")

    if parsed.get("estimated_size_sqft") and page_type in ["cover_sheet", "floor_plan", "site_civil"]:
        clues.append(f"size: {int(round(parsed.get('estimated_size_sqft'))):,} sqft")

    if parsed.get("stories") and page_type in ["cover_sheet", "floor_plan", "site_civil", "project_data"]:
        clues.append(f"stories: {parsed.get('stories')}")

    if parsed.get("bedrooms") and page_type in ["cover_sheet", "floor_plan"]:
        clues.append(f"bedrooms: {parsed.get('bedrooms')}")

    if parsed.get("bathrooms") and page_type in ["cover_sheet", "floor_plan"]:
        clues.append(f"bathrooms: {parsed.get('bathrooms')}")

    if parsed.get("foundation_type"):
        clues.append(f"foundation: {parsed.get('foundation_type')}")

    if parsed.get("roof_type"):
        clues.append(f"roof: {parsed.get('roof_type')}")

    if parsed.get("materials_hint") and page_type in ["cover_sheet", "floor_plan", "foundation", "roof_plan"]:
        clues.append(f"materials: {parsed.get('materials_hint')}")

    scope = parsed.get("scope_of_work") or []
    if scope:
        clues.append("scope: " + ", ".join(scope[:5]))

    risks = parsed.get("risk_flags") or []
    if risks:
        clues.append("risks: " + ", ".join(risks[:5]))

    systems = parsed.get("mechanical_systems") or []
    if systems:
        clues.append("systems: " + ", ".join(systems[:5]))

    if not clues:
        if page_type == "unknown":
            return "Check the title block. The available evidence could not identify the sheet."
        return "Classified as " + page_type.replace("_", " ") + "."

    return f"{page_type} page contributed " + "; ".join(clues) + "."

def build_plan_scores(parsed):
    complexity = 3
    site_risk = 2
    mep_coordination = 2
    confidence = 3

    structural_flags = parsed.get("structural_flags") or []
    site_constraints = parsed.get("site_constraints") or []
    mechanical_systems = parsed.get("mechanical_systems") or []
    risk_flags = parsed.get("risk_flags") or []
    scope = parsed.get("scope_of_work") or []

    if parsed.get("estimated_size_sqft"):
        confidence += 2

        if parsed["estimated_size_sqft"] > 3000:
            complexity += 1
        if parsed["estimated_size_sqft"] > 6000:
            complexity += 2

    if parsed.get("stories") and parsed["stories"] >= 2:
        complexity += 1

    if structural_flags:
        complexity += min(len(structural_flags), 3)

    if site_constraints:
        site_risk += min(len(site_constraints), 4)

    if risk_flags:
        site_risk += min(len(risk_flags), 3)

    if mechanical_systems:
        mep_coordination += min(len(mechanical_systems), 4)

    if len(scope) >= 5:
        complexity += 1
        confidence += 1

    if parsed.get("materials_hint"):
        confidence += 1

    if parsed.get("foundation_type"):
        confidence += 1

    if parsed.get("roof_type"):
        confidence += 1

    complexity = max(1, min(10, complexity))
    site_risk = max(1, min(10, site_risk))
    mep_coordination = max(1, min(10, mep_coordination))
    confidence_num = max(1, min(10, confidence))

    if confidence_num >= 8:
        confidence_label = "High"
    elif confidence_num >= 5:
        confidence_label = "Medium"
    else:
        confidence_label = "Low"

    return {
        "complexity_score": complexity,
        "site_risk_score": site_risk,
        "mep_coordination_score": mep_coordination,
        "estimate_confidence_score": confidence_num,
        "estimate_confidence": confidence_label
    }

import re

def extract_drawing_index_from_text(text):
    """
    Attempts to extract drawing/sheet index rows from plan text.
    Returns a list of sheets like:
    [{"sheet": "A1.0", "title": "Floor Plan", "discipline": "architectural"}]
    """
    if not text:
        return []

    lines = text.splitlines()
    sheets = []

    sheet_pattern = re.compile(
        r"\b([A-Z]{1,3}\d+(?:\.\d+)?(?:[A-Z])?)\b[\s\-:]+(.{3,80})",
        re.IGNORECASE
    )

    for line in lines:
        clean = " ".join(line.strip().split())

        if not clean:
            continue

        match = sheet_pattern.search(clean)

        if not match:
            continue

        sheet = match.group(1).upper()
        title = match.group(2).strip()

        # avoid junk matches
        if len(title) < 3:
            continue

        discipline = classify_sheet_discipline(sheet, title)

        sheets.append({
            "sheet": sheet,
            "title": title,
            "discipline": discipline
        })

    # de-dupe
    deduped = []
    seen = set()

    for item in sheets:
        key = item["sheet"]
        if key not in seen:
            seen.add(key)
            deduped.append(item)

    return deduped


def classify_sheet_discipline(sheet, title):
    text = f"{sheet} {title}".lower()

    if "survey" in text:
        return "civil"

    if sheet.startswith("A") or any(x in text for x in ["floor plan", "elevation", "section", "architectural"]):
        return "architectural"

    if sheet.startswith("S") or any(x in text for x in ["structural", "foundation", "framing", "shear", "beam"]):
        return "structural"

    if sheet.startswith("M") or any(x in text for x in ["mechanical", "hvac", "duct", "heat pump"]):
        return "mechanical"

    if sheet.startswith("E") or any(x in text for x in ["electrical", "lighting", "power", "panel"]):
        return "electrical"

    if sheet.startswith("P") or any(x in text for x in ["plumbing", "water", "sewer", "gas"]):
        return "plumbing"

    if sheet.startswith("C") or any(x in text for x in ["civil", "grading", "drainage", "erosion", "site"]):
        return "civil"

    if sheet.startswith("T") or any(x in text for x in ["title", "cover", "index", "general notes"]):
        return "title"

    return "unknown"

def rank_contractor_relevant_sheets(sheet_index):
    """
    Ranks sheets by usefulness for early contractor estimating/review.
    """
    ranked = []

    priority_keywords = {
        "floor plan": 10,
        "site plan": 9,
        "foundation": 9,
        "structural": 8,
        "framing": 8,
        "roof": 7,
        "mechanical": 7,
        "electrical": 7,
        "plumbing": 7,
        "elevation": 5,
        "section": 5,
        "schedule": 4,
        "detail": 3,
        "notes": 2,
        "cover": 2,
        "index": 2
    }

    discipline_bonus = {
        "architectural": 8,
        "structural": 8,
        "civil": 7,
        "mechanical": 6,
        "electrical": 6,
        "plumbing": 6,
        "title": 2,
        "unknown": 1
    }

    for sheet in sheet_index:
        title = (sheet.get("title") or "").lower()
        discipline = sheet.get("discipline", "unknown")

        score = discipline_bonus.get(discipline, 1)

        for keyword, value in priority_keywords.items():
            if keyword in title:
                score += value

        ranked.append({
            **sheet,
            "contractor_priority_score": min(score, 20)
        })

    ranked.sort(key=lambda x: x["contractor_priority_score"], reverse=True)
    return ranked
    
GLOBAL_FACT_FIELDS = [
    "project_type",
    "estimated_size_sqft",
    "stories",
    "bedrooms",
    "bathrooms",
    "location_data",
    "construction_type",
    "occupancy_class"
]

GLOBAL_TRUSTED_PAGE_TYPES = [
    "project_data",
    "cover_sheet",
    "floor_plan",
    "site_civil"
]

LOCAL_DETAIL_PAGE_TYPES = [
    "structural",
    "mechanical",
    "electrical",
    "plumbing",
    "details",
    "foundation",
    "roof_plan",
    "unknown"
]


def is_trusted_for_global_facts(page_type, page_tags):
    return page_type in GLOBAL_TRUSTED_PAGE_TYPES

def is_legend_or_reference_page(page_text):
    t = (page_text or "").lower()

    legend_signals = [
        "symbols legend",
        "materials legend",
        "abbreviations",
        "room reference",
        "door reference",
        "window / skylight reference",
        "general notes"
    ]

    return any(signal in t for signal in legend_signals)
    
FIELD_ALLOWED_PAGE_TYPES = {
    "project_type": ["cover_sheet", "project_data", "floor_plan"],

    "estimated_size_sqft": ["cover_sheet", "project_data", "floor_plan"],

    "stories": ["cover_sheet", "project_data", "floor_plan"],

    "bedrooms": ["cover_sheet", "project_data", "floor_plan"],

    "bathrooms": ["cover_sheet", "project_data", "floor_plan"],

    "foundation_type": ["cover_sheet", "project_data", "floor_plan", "foundation"],

    "roof_type": ["cover_sheet", "project_data", "floor_plan", "roof_plan"],

    "materials_hint": [
        "cover_sheet", "project_data",
        "foundation",
        "structural",
        "roof_plan"
    ],
}


def apply_field_page_type_gate(parsed, page_type):
    if not isinstance(parsed, dict):
        return {}

    # Unknown pages should not contribute structured facts
    if page_type in {"unknown", "approvals", "green_building", "energy_calculations", "general_notes"}:
        return {
            "notes": parsed.get("notes") or "Reference or unclassified sheet. Measurements retained for review."
        }

    cleaned = dict(parsed)

    for field, allowed_types in FIELD_ALLOWED_PAGE_TYPES.items():
        if field in cleaned and page_type not in allowed_types:
            cleaned.pop(field, None)

    if page_type not in {"cover_sheet", "project_data", "site_civil", "survey"}:
        cleaned.pop("site_constraints", None)

    # Discipline-specific cleanup
    if page_type in ["mechanical", "electrical", "plumbing"]:
        cleaned.pop("foundation_type", None)
        cleaned.pop("roof_type", None)
        cleaned.pop("materials_hint", None)
        cleaned.pop("structural_flags", None)

    if page_type == "structural":
        cleaned.pop("mechanical_systems", None)
        cleaned.pop("requirements", None)
        cleaned.pop("location_data", None)

    if page_type == "site_civil":
        cleaned.pop("bedrooms", None)
        cleaned.pop("bathrooms", None)
        cleaned.pop("stories", None)
        cleaned.pop("estimated_size_sqft", None)
        cleaned.pop("project_type", None)
        cleaned.pop("roof_type", None)

    if page_type == "details":
        cleaned.pop("project_type", None)
        cleaned.pop("estimated_size_sqft", None)
        cleaned.pop("stories", None)
        cleaned.pop("bedrooms", None)
        cleaned.pop("bathrooms", None)

    if "scope_of_work" in cleaned:
        cleaned["scope_of_work"] = filter_scope_by_page_type(
        cleaned.get("scope_of_work") or [],
        page_type
    )

    return cleaned

def filter_scope_by_page_type(scope_items, page_type):
    if not scope_items:
        return []

    allowed = {
        "structural": {
            "foundation work",
            "crawlspace",
            "garage slab",
            "framing",
            "retaining walls",
            "stairs"
        },
        "foundation": {
            "foundation work",
            "crawlspace",
            "garage slab",
            "retaining walls"
        },
        "mechanical": {
            "hvac"
        },
        "electrical": {
            "electrical service",
            "solar",
            "fire sprinklers"
        },
        "plumbing": {
            "plumbing fixtures"
        },
        "roof_plan": {
            "roofing",
            "solar"
        }
    }

    if page_type not in allowed:
        return scope_items

    allowed_set = allowed[page_type]
    return [item for item in scope_items if item in allowed_set]

def strip_global_facts_from_local_page(parsed, page_type, page_tags, page_text=""):
    """
    Prevents detail, legend, notes, and reference sheets from overriding whole-project facts.
    Example: room reference 'Garage 320 SF' should not become total project size.
    """
    if not isinstance(parsed, dict):
        return {}

    cleaned = dict(parsed)

    # Never trust legend/reference sheets for global project facts
    if is_legend_or_reference_page(page_text):
        for field in GLOBAL_FACT_FIELDS:
            cleaned.pop(field, None)
        return cleaned

    # Only trusted sheets can keep global facts
    if is_trusted_for_global_facts(page_type, page_tags):
        return cleaned

    for field in GLOBAL_FACT_FIELDS:
        cleaned.pop(field, None)

    return cleaned

AREA_PAGE_WEIGHTS = {
    "cover_sheet": 6,
    "floor_plan": 5,
    "site_civil": 2,
    "roof_plan": 1,
    "foundation": 1,
    "structural": 0,
    "mechanical": 0,
    "electrical": 0,
    "plumbing": 0,
    "details": 0,
    "unknown": 0
}

def score_area_candidate(candidate):
    score = 0

    page_type = candidate.get("page_type", "unknown")
    quantity_type = candidate.get("quantity_type", "unknown")
    label = str(candidate.get("label") or "").upper()

    score += AREA_PAGE_WEIGHTS.get(page_type, 0)

    # Strong project-level labels
    if "PROPOSED GROSS FLOOR AREA" in label:
        score += 6
    elif "GROSS FLOOR AREA" in label:
        score += 4

    if "CONDITIONED FLOOR AREA" in label:
        score += 5

    if "GARAGE FLOOR AREA" in label:
        score += 5

    if "FIRST FLOOR GROSS AREA" in label or "1ST FLOOR GROSS AREA" in label:
        score += 5

    if "SECOND FLOOR GROSS AREA" in label or "2ND FLOOR GROSS AREA" in label:
        score += 5

    # Combined exterior areas are useful, but not the same
    # thing as a dedicated deck quantity.
    if (
        quantity_type == "deck_area"
        and ("PATIO" in label or "PORCH" in label)
    ):
        score -= 2

    # Descriptive statements are weaker than true field labels.
    if "NOT INCLUDED" in label:
        score -= 5

    if candidate.get("scope") == "project":
        score += 2

    return score

def reconcile_area_candidates(page_results):
    """Resolve area evidence without modifying the page extraction records."""
    from math import isfinite

    grouped = {}

    for page in page_results or []:
        if not isinstance(page, dict):
            continue

        parsed = page.get("parsed") or {}
        if not isinstance(parsed, dict):
            continue

        quantity_data = parsed.get("quantity_data") or {}
        if not isinstance(quantity_data, dict):
            continue

        # These are independent collections. A floor value must still be
        # processed when there are no general area candidates on the page.
        for collection, explicit_bonus in (("candidates", 0), ("floor_areas", 8)):
            for item in quantity_data.get(collection) or []:
                if not isinstance(item, dict):
                    continue

                candidate = dict(item)

                if collection == "floor_areas":
                    candidate["category"] = "area"
                    candidate["scope"] = "floor"
                elif candidate.get("category") != "area":
                    continue

                quantity_type = candidate.get("quantity_type")
                if not quantity_type or quantity_type == "unknown":
                    continue

                raw_value = candidate.get("value")
                if isinstance(raw_value, bool):
                    continue

                try:
                    value = float(str(raw_value).replace(",", "").strip())
                except (TypeError, ValueError, OverflowError):
                    continue

                if not isfinite(value) or value <= 0:
                    continue

                # This resolver handles square feet. Keep other units in
                # their original records until a unit conversion is defined.
                unit = str(candidate.get("unit") or "sqft").strip().lower()
                if unit != "sqft":
                    continue

                source_page = candidate.get("page")
                if source_page is None:
                    source_page = candidate.get("source_page")
                if source_page is None:
                    source_page = page.get("page")

                candidate["value"] = value
                candidate["unit"] = unit
                candidate["page"] = source_page
                candidate["page_type"] = (
                    candidate.get("page_type")
                    or page.get("page_type")
                    or "unknown"
                )
                candidate["source_collection"] = collection
                candidate["score"] = score_area_candidate(candidate) + explicit_bonus

                grouped.setdefault(quantity_type, []).append(candidate)

    resolved = {}

    for quantity_type, group in grouped.items():
        pages_by_value = {}

        for candidate in group:
            pages = pages_by_value.setdefault(candidate["value"], set())
            if candidate.get("page") is not None:
                pages.add(str(candidate["page"]))

        # Multiple parser hits on one page do not count as corroboration.
        # Evidence without a page number cannot earn a repetition bonus.
        for candidate in group:
            page_count = len(pages_by_value[candidate["value"]])
            candidate["score"] += min(max(page_count - 1, 0) * 2, 6)

        scored = sorted(group, key=lambda item: item["score"], reverse=True)
        winner = scored[0]
        winner_value = winner["value"]

        supporting_sources = [
            dict(candidate)
            for candidate in scored
            if candidate["value"] == winner_value
        ]
        conflicts = [
            dict(candidate)
            for candidate in scored
            if candidate["value"] != winner_value
        ]

        # Preserve the winning candidate's context and any existing source
        # metadata. Keep every supporting record and conflicting value.
        resolved_area = dict(winner)
        resolved_area.update({
            "source_page": winner.get("page"),
            "supporting_occurrences": max(1, len(pages_by_value[winner_value])),
            "supporting_sources": supporting_sources,
            "conflicts": conflicts,
        })
        resolved[quantity_type] = resolved_area

    return resolved
    
def validate_area_relationships(reconciled_quantities):
    areas = dict(reconciled_quantities or {})

    conditioned = areas.get("conditioned_area")
    first_floor = areas.get("first_floor_area")
    second_floor = areas.get("second_floor_area")
    upper_level = areas.get("upper_level_conditioned_area")
    lower_level = areas.get("lower_level_conditioned_area")

    conditioned_value = conditioned.get("value") if conditioned else None

    # If explicit upper/lower level values exist, prefer them.
    if upper_level:
        areas["second_floor_area"] = upper_level

    if lower_level:
        areas["first_floor_area"] = lower_level

    # Infer missing first floor from conditioned - second floor
    if conditioned_value and areas.get("second_floor_area"):
        second_value = areas["second_floor_area"].get("value")

        if second_value:
            inferred_first = conditioned_value - second_value

            if inferred_first > 300:
                current_first = areas.get("first_floor_area")

                if (
                    not current_first
                    or current_first.get("value", 0) < 300
                ):
                    areas["first_floor_area"] = {
                        "value": round(inferred_first),
                        "unit": "sqft",
                        "label": "INFERRED FROM CONDITIONED AREA - SECOND FLOOR",
                        "source_page": None,
                        "page_type": "derived",
                        "score": 0,
                        "supporting_occurrences": 1,
                        "conflicts": [],
                        "derived": True
                    }

    # Infer missing second floor from conditioned - first floor
    if conditioned_value and areas.get("first_floor_area"):
        first_value = areas["first_floor_area"].get("value")

        if first_value:
            inferred_second = conditioned_value - first_value

            if inferred_second > 300:
                current_second = areas.get("second_floor_area")

                if (
                    not current_second
                    or current_second.get("value", 0) < 300
                ):
                    areas["second_floor_area"] = {
                        "value": round(inferred_second),
                        "unit": "sqft",
                        "label": "INFERRED FROM CONDITIONED AREA - FIRST FLOOR",
                        "source_page": None,
                        "page_type": "derived",
                        "score": 0,
                        "supporting_occurrences": 1,
                        "conflicts": [],
                        "derived": True
                    }

    return areas
    
def merge_page_results(page_results, *, evidence=None):
    from evidence_engine import apply_area_evidence, collect_page_evidence

    merged = {}
    drawing_index = []
    index_fallback = []

    for page_result in page_results:
        parsed = page_result.get("parsed") or {}
        page_type = page_result.get("page_type", "unknown")
        page_tags = page_result.get("page_tags", [])
        # "raw" is the AI response. It is not the original drawing text.
        source_text = page_result.get("source_text") or ""
        cleaned_parsed = strip_global_facts_from_local_page(
            parsed=parsed, page_type=page_type, page_tags=page_tags,
            page_text=source_text,
        )
        cleaned_parsed = apply_field_page_type_gate(cleaned_parsed, page_type)
        merged = merge_plan_data(merged, cleaned_parsed)
        code, title = page_result.get("sheet"), page_result.get("sheet_title")
        if code and title:
            discipline = page_type if page_type in {"structural", "mechanical", "electrical", "plumbing", "fire_protection"} else classify_sheet_discipline(code, title)
            drawing_index.append({"sheet": code, "title": title, "discipline": discipline,
                                  "page": page_result.get("page")})
        elif page_type == "cover_sheet":
            index_fallback.extend(extract_drawing_index_from_text(source_text))

    # Reconcile once after all pages, rather than once per page.
    voted_facts, global_fact_confidence = vote_global_facts(page_results)
    merged.update(voted_facts)
    merged["global_fact_confidence"] = global_fact_confidence
    merged = sanitize_plan_data(merged)

    readings, raw_pages = evidence if evidence is not None else collect_page_evidence(page_results)
    if evidence is not None:
        # These are page-level references. They must never describe the whole plan.
        for key in ("evidence_store", "evidence_ids", "raw_extractions_source_page"):
            (merged.get("quantity_data") or {}).pop(key, None)
    if raw_pages:
        merged = apply_area_evidence(merged, readings)
        merged["quantity_data"].pop("raw_extractions", None)
        merged["quantity_data"]["raw_extraction_pages"] = raw_pages
    else:
        # Compatibility for callers/fixtures that predate the evidence layer.
        areas = validate_area_relationships(reconcile_area_candidates(page_results))
        merged["reconciled_quantities"] = {"areas": areas}
        area_breakdown = dict(merged.get("area_breakdown") or {})
        for field, kind in {
            "total_sqft": "gross_floor_area", "conditioned_sqft": "conditioned_area",
            "first_floor_sqft": "first_floor_area", "second_floor_sqft": "second_floor_area",
            "garage_sqft": "garage_area", "deck_sqft": "deck_area",
        }.items():
            if kind in areas:
                area_breakdown[field] = areas[kind]["value"]
        merged["area_breakdown"] = area_breakdown
        if "garage_area" in areas:
            merged["garage"] = {"present": True, "sqft": areas["garage_area"]["value"]}

    if raw_pages:
        apply_sheet_facts(merged, page_results)
    merged["analysis_modes"] = dict(Counter(p.get("mode", "unknown") for p in page_results))
    merged["pages_analyzed"] = len(page_results)
    merged["contractor_summary"] = build_contractor_plan_summary(merged)
    merged["plan_scores"] = build_plan_scores(merged)
    if any(p.get("visual_schedule") and not p.get("schedule_transcripts") for p in page_results):
        merged["plan_scores"]["estimate_confidence"] = "Incomplete schedule review"
        merged["plan_scores"]["estimate_confidence_score"] = None

    elif (merged.get("quantity_review_notes") or any(p.get("visual_schedule") or
            p.get("mode") in {"page_no_text", "page_image_error", "page_text_preextract_only"}
            for p in page_results)):
        merged["plan_scores"]["estimate_confidence"] = "Preliminary · verify exceptions and quantities"
        merged["plan_scores"]["estimate_confidence_score"] = None

    sheet_types = {}
    page_insights = []
    for page in page_results:
        page_type = page.get("page_type", "unknown")
        sheet_types[page_type] = sheet_types.get(page_type, 0) + 1
        pre = page.get("pre_extracted") or page.get("parsed") or {}
        quantity = pre.get("quantity_data") or {}
        page_insights.append({
            "page": page.get("page"), "page_type": page_type,
            "sheet": page.get("sheet"), "sheet_title": page.get("sheet_title"),
            "sheet_facts": page.get("sheet_facts"), "classification_source": page.get("classification_source"),
            "page_tags": page.get("page_tags", []),
            "page_importance": page.get("page_importance", 1), "mode": page.get("mode"),
            "raw_measurement_count": len(quantity.get("raw_measurements") or quantity.get("evidence_ids") or []),
            "insight": build_page_insight(
                page_type, apply_field_page_type_gate(page.get("parsed") or {}, page_type)
            ),
        })
    merged["sheet_type_summary"] = sheet_types
    merged["page_insights"] = page_insights
    if drawing_index or index_fallback:
        # A repeated drawing ID may be valid in a different submittal.
        merged["drawing_index"] = drawing_index or index_fallback
        merged["contractor_priority_sheets"] = rank_contractor_relevant_sheets(merged["drawing_index"])[:12]
    merged["notes"] = (
        f"Background processing analyzed {len(page_results)} pages. "
        "Raw measurements and unverified parser results are retained separately from resolved areas."
    )
    return merged

def classify_plan_page_tags(text, primary=None):
    primary = primary or classify_plan_page(text)

    tags = [primary]
    if primary in {"cover_sheet", "general_notes", "energy_calculations", "approvals", "green_building"}:
        return tags

    t = (text or "").lower()

    secondary_rules = {
        "site_civil": [
            "grading plan",
            "drainage plan",
            "site plan"
        ],
        "foundation": [
            "foundation plan",
            "footing plan"
        ],
        "roof_plan": [
            "roof plan",
            "roof framing plan"
        ],
        "mechanical": [
            "mechanical plan",
            "hvac plan"
        ],
        "electrical": [
            "electrical plan",
            "lighting plan",
            "panel schedule"
        ],
        "plumbing": [
            "plumbing plan",
            "plumbing riser"
        ]
    }

    for tag, strong_phrases in secondary_rules.items():
        if tag == primary:
            continue

        if any(phrase in t for phrase in strong_phrases):
            tags.append(tag)

    return tags

def score_page_importance(page_type, page_tags):
    score = 3

    high_value = ["cover_sheet", "project_data", "survey", "site_civil", "floor_plan", "foundation"]
    medium_value = ["structural", "energy_calculations", "fire_protection", "roof_plan", "mechanical", "electrical", "plumbing"]
    low_value = ["details", "unknown"]

    if page_type in high_value:
        score += 3
    elif page_type in medium_value:
        score += 2
    elif page_type in low_value:
        score -= 1

    for tag in page_tags or []:
        if tag in high_value:
            score += 1
        elif tag in medium_value:
            score += 1

    return max(1, min(10, score))


def add_image_evidence(parsed, pre_data, sheet_info, page_number):
    """Tag transcribed measurements separately from native PDF readings."""
    from evidence_engine import capture_measurements, EVIDENCE_VERSION
    title = parsed.get("sheet_title")
    code = parsed.get("sheet_number")
    code = code[:24] if isinstance(code, str) else None
    if isinstance(title, str) and title.strip() and not sheet_info.get("sheet_title"):
        title = title.strip()[:160]
        kind = sheet_title_type(title, code)
        if kind:
            sheet_info.update(sheet=code, sheet_title=title, page_type=kind,
                              classification_source="image transcription, verify")
    rows = parsed.get("area_rows")
    if not isinstance(rows, list):
        return
    quantity = pre_data.setdefault("quantity_data", {})
    quantity["evidence_version"] = EVIDENCE_VERSION
    records = quantity.setdefault("raw_measurements", [])
    for row_index, row in enumerate(rows[:100]):
        if not isinstance(row, str) or not row.strip():
            continue
        readings = capture_measurements(row[:300], page_number, sheet_info["page_type"],
                                        sheet_info.get("sheet"), sheet_info.get("sheet_title"))
        for item in readings:
            if item["category"] != "area":
                continue
            item["id"] = f"image{row_index}:" + item["id"]
            item["source"].update(extraction_mode="image_transcription", line=None,
                                  char_start=None, char_end=None)
            item["review_reasons"].append("verify image transcription")
            records.append(item)


def _read_one(job, client, file_bytes, page_number, sheet, reduced):
    """Release the extracted layout, scan and provider response after each checkpoint."""
    page_text, sheet_info, layout = sheet
    page_index = page_number - 1
    page_type = sheet_info["page_type"]
    page_tags = classify_plan_page_tags(page_text, page_type)
    page_importance = score_page_importance(page_type, page_tags)

    job["current_step"] = f"classified page as {page_type}"

    # Preserve even a short native-text fragment on a scanned page.
    pre_data = pre_extract_plan_data(
        page_text or "", page_number=page_number, page_type=page_type,
        sheet_info=sheet_info, layout=layout,
    )
    pre_data = sanitize_plan_data(pre_data)

    if sheet_info["visual_schedule"] and page_type != "unknown":
        store.publish(job, current_step="reading embedded schedule images")
        mode, raw = "schedule_fallback", ""
        if client is not None:
            try:
                raw, response = analyze_schedule(client, file_bytes, page_index, page_text, reduced)
                rows = response.get("schedule_rows")
                if isinstance(rows, list):
                    sheet_info["schedule_transcripts"] = list(dict.fromkeys(
                        row.strip()[:300] for row in rows[:30]
                        if isinstance(row, str) and any(ch.isdigit() for ch in row)))
                    if sheet_info["schedule_transcripts"]:
                        mode = "schedule_image"
            except Exception as error:
                check_memory_error(error)
                raw = type(error).__name__
        result = {"page": page_number, "page_tags": page_tags,
            "page_importance": page_importance, "mode": mode, "raw": raw,
            "parsed": pre_data, "pre_extracted": pre_data}
    elif not sheet_info["visual_schedule"] and page_text and (len(page_text.strip()) > 50 or
                      any(x["category"] == "area" for x in pre_data.get("quantity_data", {}).get("raw_measurements", []))):
        job["current_step"] = "pre-extracting page data"

        try:
            store.publish(job, current_step="running AI text analysis")

            raw, ai_parsed = analyze_pdf_text_with_ai(
                client=client,
                extracted_text=page_text[:12000],
                pre_data=pre_data
            )

            merged = merge_plan_data(pre_data, ai_parsed)
            merged = sanitize_plan_data(merged)

            result = {
                "page": page_number,
                "page_type": page_type,
                "page_tags": page_tags,
                "page_importance": page_importance,
                "mode": "page_text_hybrid",
                "raw": raw,
                "parsed": merged,
                "pre_extracted": pre_data
            }

        except Exception as e:
            check_memory_error(e)
            result = {
                "page": page_number,
                "page_type": page_type,
                "page_tags": page_tags,
                "page_importance": page_importance,
                "mode": "page_text_preextract_only",
                "raw": type(e).__name__,
                "parsed": pre_data,
                "pre_extracted": pre_data
            }

    else:
        try:
            store.publish(job, current_step="rendering scanned PDF page")

            image_bytes = render_vision_page(
                file_bytes=file_bytes,
                page_number=page_index,
                reduced=reduced
            )

            if not image_bytes:
                result = {
                    "page": page_number,
                    "page_type": page_type,
                    "page_tags": page_tags,
                    "page_importance": page_importance,
                    "mode": "page_no_text",
                    "raw": "No readable text and page image render failed.",
                    "parsed": {
                        "notes": "Page could not be analyzed."
                    },
                    "pre_extracted": {}
                }

            else:
                store.publish(job, current_step="running AI image analysis")

                raw, parsed = analyze_image_with_ai(client, image_bytes)
                parsed = sanitize_plan_data(parsed or {})
                add_image_evidence(parsed, pre_data, sheet_info, page_number)
                page_type = sheet_info["page_type"]
                page_tags = classify_plan_page_tags(page_text, page_type)
                page_importance = score_page_importance(page_type, page_tags)

                result = {
                    "page": page_number,
                    "page_type": page_type,
                    "page_tags": page_tags,
                    "page_importance": page_importance,
                    "mode": "page_image",
                    "raw": raw,
                    "parsed": parsed,
                    "pre_extracted": {}
                }

        except Exception as e:
            check_memory_error(e)
            result = {
                "page": page_number,
                "page_type": page_type,
                "page_tags": page_tags,
                "page_importance": page_importance,
                "mode": "page_image_error",
                "raw": type(e).__name__,
                "parsed": {
                    "notes": "Image analysis failed for this page."
                },
                "pre_extracted": {}
            }

    if reduced and result.get("mode") in {"page_image", "schedule_image", "schedule_fallback"}:
        result["reduced_image"] = True
    result.update(sheet_info)
    result["source_text"] = page_text or ""
    if not result.get("pre_extracted"):
        result["pre_extracted"] = pre_data
        result["parsed"] = merge_plan_data(
            pre_data, result.get("parsed") or {}
        )

    return result


def _build_report(job):
    from evidence_engine import collect_page_evidence, compact_page_evidence
    target = job["pages_target"]
    store.publish(job, progress=92, current_page=None, current_step="checking measurements across sheets")
    _log(job, "merging")
    pages = []

    def records():
        for page in store.iter_pages(job["job_id"], target):
            # Only one uncompressed checkpoint at a time. Each observation is
            # archived once, with references from the compact sheet records.
            pages.extend(compact_page_evidence([page]))
            yield page

    evidence = collect_page_evidence(records())
    if len(pages) != target:
        raise ValueError("Missing pages in plan archive")
    final = merge_page_results(pages, evidence=evidence)
    reduced = [str(p["page"]) for p in pages if p.get("reduced_image")]
    if reduced:
        final.setdefault("quantity_review_notes", []).append(
            "Verify small print against the PDF. Reduced scan detail was used on page(s) " + ", ".join(reduced) + ".")
        final["plan_scores"].update(estimate_confidence="Verify reduced scans", estimate_confidence_score=None)
    if job["total_pages"] > target:
        final["plan_scores"].update(estimate_confidence="Partial set", estimate_confidence_score=None)
    store.publish(job, progress=97, current_step="preparing report")
    _finish_job(job, result={
        "mode": "background_pdf_mvp", "pages_requested": job["total_pages"],
        "pages_analyzed": target, "parsed": final, "page_results": pages
    })


def _batch(job, client, source):
    job_id = job["job_id"]
    if not job["pages_target"]:
        store.publish(job, status="processing", current_step="checking PDF")
        if not job["filename"].lower().endswith(".pdf"):
            _finish_job(job, error="Background plan jobs currently support PDF files only.")
            return
        total = get_pdf_page_count(source) or 0
        if total <= 0:
            _finish_job(job, error="Could not read PDF page count.")
            return
        job.update(total_pages=total, pages_target=min(total, MAX_MVP_PAGES))

    target = job["pages_target"]
    start = store.saved_count(job_id, target)
    store.publish(job, status="processing", pages_processed=start, current_page=None,
                  progress=int(90 * start / target), current_step="opening saved pages")
    if start == target:
        # This invocation needs neither the PDF nor a model client.
        _build_report(job)
        return
    stop = min(target, start + BATCH_SIZE)
    sheets = iter_pdf_sheets(source, stop, start=start)
    try:
        for number in range(start + 1, stop + 1):
            reduced = job.get("reduce_page") == number
            store.publish(job, current_step="extracting page text", current_page=number)
            _log(job, "reading with smaller scans" if reduced else "reading")
            record = _read_one(job, client, source, number, next(sheets), reduced)
            store.save_page(job_id, record)
            del record
            job.pop("reduce_page", None)
            store.publish(job, pages_processed=number, progress=int(90 * number / target),
                          current_step="page saved")
            release_pdf_cache()
            gc.collect()
    finally:
        sheets.close()
        release_pdf_cache()
    _log(job, "batch saved")


def _memory(pid="self"):
    try:
        stats = Path(f"/proc/{pid}/statm").read_text().split()
        page = os.sysconf("SC_PAGE_SIZE")
        return int(stats[0]) * page, int(stats[1]) * page
    except (OSError, IndexError, ValueError, AttributeError):
        return 0, 0


def _host_anon_mib():
    # Use only a small container's own memory controller. A host-wide reading
    # would make unrelated jobs on a development machine block this application.
    for name, key, limit in (("/sys/fs/cgroup/memory.stat", "anon", "memory.max"),
                             ("/sys/fs/cgroup/memory/memory.stat", "total_rss", "memory.limit_in_bytes")):
        try:
            path = Path(name)
            if not 0 < int(path.with_name(limit).read_text()) <= 640 * _MIB:
                continue
            stats = dict(line.split() for line in path.read_text().splitlines())
            return (int(stats[key]) + int(stats.get("shmem", 0))) // _MIB
        except (OSError, KeyError, ValueError):
            pass
    return 0


def _guard_child(budget):
    # Restrict only the standalone child on Linux. This catches sudden native
    # allocation spikes between supervisor samples, e.g. a giant source bitmap.
    if not sys.platform.startswith("linux"):
        return
    import resource
    virtual, resident = _memory()
    if not virtual or not resident:
        return
    headroom = budget * _MIB - resident
    if headroom < 20 * _MIB:
        raise MemoryError()
    current, hard = resource.getrlimit(resource.RLIMIT_AS)
    target = virtual + headroom
    if current != resource.RLIM_INFINITY:
        target = min(target, current)
    resource.setrlimit(resource.RLIMIT_AS, (target, hard))


def _child_main():
    # The parent owns both locks. No API keys, PDF paths or job tokens on argv.
    job_id, budget = sys.stdin.readline().split()
    job = store.status(job_id)
    client = None
    if not job["pages_target"] or store.saved_count(job_id, job["pages_target"]) < job["pages_target"]:
        from openai import OpenAI
        client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    _guard_child(int(budget))
    _batch(job, client, store.directory(job_id) / "source.pdf")


def _run_child(job, lease, slot):
    base = max(_memory()[1] // _MIB, _host_anon_mib())
    budget = min(_MAX_CHILD_MIB, _MAX_COMBINED_MIB - base)
    if budget < 110:
        return _MEMORY_EXIT
    # Inherited advisory locks prevent two workers from processing the same
    # sheets if a Gunicorn worker is replaced while its last batch is running.
    locks = {"pass_fds": (lease.fileno(), slot.fileno())} if os.name == "posix" else {}
    command = [sys.executable, str(Path(__file__).resolve()), "--pdf-batch"]
    peak = 0
    with subprocess.Popen(command, stdin=subprocess.PIPE, **locks) as process:
        process.stdin.write((job["job_id"] + " " + str(budget) + "\n").encode("ascii"))
        process.stdin.close()
        while True:
            try:
                code = process.wait(timeout=.2)
                break
            except subprocess.TimeoutExpired:
                child = _memory(process.pid)[1] // _MIB
                combined = max(child + _memory()[1] // _MIB, _host_anon_mib())
                peak = max(peak, combined)
                if child > budget or combined > _MAX_COMBINED_MIB:
                    process.kill()
                    process.wait()
                    code = _MEMORY_EXIT
                    break
    _log(store.status(job["job_id"]),
         f"batch exit={code} sampled_combined_mib={peak} child_budget_mib={budget}")
    return code


def _pause(job_id, memory=False):
    job = store.status(job_id)
    if job["status"] in ("complete", "failed"):
        return
    target = job["pages_target"]
    saved = store.saved_count(job_id, target)
    where = "before opening the PDF" if not target else (
        "on page " + str(saved + 1) if saved < target else "while building the report")
    if memory:
        error = "The memory safeguard stopped processing " + where + "."
        if saved < target:
            job["reduce_page"] = saved + 1
            error += " The next attempt will use smaller images for that page."
    else:
        error = "The PDF worker stopped " + where + "."
    _log(job, error)
    store.publish(job, status="paused", current_step="interrupted", error=error,
                  pages_processed=saved, progress=int(90 * saved / max(target, 1)))


def _run_locked(lease, job, client, source):
    job_id = job["job_id"]
    with lease:
        try:
            with store.processing_slot() as slot:
                while job["status"] not in ("complete", "failed", "paused"):
                    prior = store.saved_count(job_id, job["pages_target"])
                    if client is _ISOLATED:
                        code = _run_child(job, lease, slot)
                        if code != 0:
                            _pause(job_id, memory=(code == _MEMORY_EXIT))
                            return
                    else:
                        # Synchronous/offline tools can inject their own client.
                        _batch(job, client, source)
                    job = store.status(job_id)
                    if job["status"] == "processing" and job["pages_processed"] <= prior:
                        _pause(job_id)
                        return
        except MemoryError:
            _pause(job_id, memory=True)
        except Exception as exc:
            _log(job, "processing interrupted " + type(exc).__name__)
            traceback.print_tb(exc.__traceback__)
            # An interrupted owner lock also lets the dashboard detect a pause
            # even when a storage failure makes publishing impossible.
            try:
                _pause(job_id)
            except OSError:
                pass



def _launch(job_id, client, stream, background):
    """Claim before spawning. Resume only existing work and never replace a job's PDF."""
    lease = store.claim(job_id)
    if lease is None:
        # A completion is visible before the last child exits and drops its lock.
        state = store.status(job_id)["status"]
        return state if state in ("complete", "failed") else "active"
    handed_off = False
    try:
        job = store.status(job_id)
        if stream is None and store.expired(job_id):
            raise FileNotFoundError("Saved work has expired")
        if job["status"] in ("complete", "failed"):
            return job["status"]
        folder = store.directory(job_id)
        source = folder / "source.pdf"
        if stream is not None and not source.exists():
            store.save_pdf(job_id, stream)
        if not source.is_file():
            raise FileNotFoundError("Plan input is unavailable")
        store.publish(job, current_step="waiting for PDF processing", status="queued", error=None)
        _log(job, "queued")
        if background:
            thread = threading.Thread(target=_run_locked, args=(lease, job, client, source),
                                      name="plan-" + job_id[:8], daemon=True)
            thread.start()
            handed_off = True
        else:
            _run_locked(lease, job, client, source)
        return "queued"
    finally:
        if not handed_off:
            lease.close()


def start_plan_job(job_id, client=_ISOLATED, file_bytes=None, filename=None):
    stream = io.BytesIO(file_bytes) if isinstance(file_bytes, (bytes, bytearray)) else file_bytes
    return _launch(job_id, client, stream, background=True)


def resume_plan_job(job_id, client=_ISOLATED):
    return _launch(job_id, client, None, background=True)


def process_plan_job(job_id, client, file_bytes, filename):
    """Synchronous entry for the existing offline analyzer and integration tests."""
    return _launch(job_id, client, io.BytesIO(file_bytes), background=False)


if __name__ == "__main__" and sys.argv[1:] == ["--pdf-batch"]:
    try:
        _child_main()
    except MemoryError:
        os._exit(_MEMORY_EXIT)
    except Exception as exc:
        print("AIas batch interrupted", type(exc).__name__, flush=True)
        traceback.print_tb(exc.__traceback__)
        sys.exit(1)
