import uuid
import threading
import traceback
from collections import Counter

try:
    import fitz
except ImportError:
    fitz = None

from plan_engine import (
    pre_extract_plan_data,
    sanitize_plan_data,
    analyze_pdf_text_with_ai,
    analyze_image_with_ai,
    merge_plan_data,
    render_pdf_page_to_png,
)

PLAN_JOBS = {}
MAX_MVP_PAGES = 100
BATCH_SIZE = 5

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

        trusted = is_trusted_for_global_facts(page_type, page_tags)

        if not trusted:
            continue

        for field in GLOBAL_FACT_VOTE_FIELDS:
            value = normalize_vote_value(parsed.get(field))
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
    job_id = str(uuid.uuid4())

    PLAN_JOBS[job_id] = {
        "job_id": job_id,
        "filename": filename,
        "status": "queued",
        "progress": 0,
        "pages_processed": 0,
        "total_pages": 0,
        "result": None,
        "error": None,
        "current_page": None,
        "current_step": "queued",
        "pages_target": 0,
        
    }

    return job_id


def get_plan_job(job_id):
    return PLAN_JOBS.get(job_id)


def get_pdf_page_count(file_bytes):
    if not fitz:
        return 0

    try:
        doc = fitz.open(stream=file_bytes, filetype="pdf")
        return len(doc)
    except Exception:
        return 0


def extract_page_text(file_bytes, page_index):
    if not fitz:
        return ""

    try:
        doc = fitz.open(stream=file_bytes, filetype="pdf")

        if page_index >= len(doc):
            return ""

        page = doc[page_index]
        return page.get_text() or ""

    except Exception:
        return ""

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

    if parsed.get("stories") and page_type in ["cover_sheet", "floor_plan", "site_civil"]:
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
        return f"{page_type} page analyzed, but no strong structured clues were detected."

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
    "project_type": ["cover_sheet", "floor_plan"],

    "estimated_size_sqft": ["cover_sheet", "floor_plan"],

    "stories": ["cover_sheet", "floor_plan"],

    "bedrooms": ["cover_sheet", "floor_plan"],

    "bathrooms": ["cover_sheet", "floor_plan"],

    "foundation_type": ["cover_sheet", "floor_plan", "foundation"],

    "roof_type": ["cover_sheet", "floor_plan", "roof_plan"],

    "materials_hint": [
        "cover_sheet",
        "foundation",
        "structural",
        "roof_plan"
    ],
}


def apply_field_page_type_gate(parsed, page_type):
    if not isinstance(parsed, dict):
        return {}

    # Unknown pages should not contribute structured facts
    if page_type == "unknown":
        return {
            "notes": parsed.get("notes") or "Unknown page type; structured facts ignored."
        }

    cleaned = dict(parsed)

    for field, allowed_types in FIELD_ALLOWED_PAGE_TYPES.items():
        if field in cleaned and page_type not in allowed_types:
            cleaned.pop(field, None)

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
    
def merge_page_results(page_results):
    from evidence_engine import apply_area_evidence, collect_page_evidence

    merged = {}
    drawing_index = []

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
        drawing_index.extend(extract_drawing_index_from_text(source_text) or [])

    # Reconcile once after all pages, rather than once per page.
    voted_facts, global_fact_confidence = vote_global_facts(page_results)
    merged.update(voted_facts)
    merged["global_fact_confidence"] = global_fact_confidence
    merged = sanitize_plan_data(merged)

    readings, raw_pages = collect_page_evidence(page_results)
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

    merged["pages_analyzed"] = len(page_results)
    merged["contractor_summary"] = build_contractor_plan_summary(merged)
    merged["plan_scores"] = build_plan_scores(merged)

    sheet_types = {}
    page_insights = []
    for page in page_results:
        page_type = page.get("page_type", "unknown")
        sheet_types[page_type] = sheet_types.get(page_type, 0) + 1
        pre = page.get("pre_extracted") or page.get("parsed") or {}
        quantity = pre.get("quantity_data") or {}
        page_insights.append({
            "page": page.get("page"), "page_type": page_type,
            "page_tags": page.get("page_tags", []),
            "page_importance": page.get("page_importance", 1), "mode": page.get("mode"),
            "raw_measurement_count": len(quantity.get("raw_measurements") or []),
            "insight": build_page_insight(
                page_type, apply_field_page_type_gate(page.get("parsed") or {}, page_type)
            ),
        })
    merged["sheet_type_summary"] = sheet_types
    merged["page_insights"] = page_insights
    if drawing_index:
        seen, clean_index = set(), []
        for item in drawing_index:
            key = item.get("sheet")
            if key and key not in seen:
                seen.add(key)
                clean_index.append(item)
        merged["drawing_index"] = clean_index
        merged["contractor_priority_sheets"] = rank_contractor_relevant_sheets(clean_index)[:12]
    merged["notes"] = (
        f"Background processing analyzed {len(page_results)} pages. "
        "Raw measurements and unverified parser results are retained separately from resolved areas."
    )
    return merged

def classify_plan_page(text):
    t = (text or "").lower()

    scores = {
        "cover_sheet": 0,
        "site_civil": 0,
        "floor_plan": 0,
        "foundation": 0,
        "structural": 0,
        "roof_plan": 0,
        "mechanical": 0,
        "electrical": 0,
        "plumbing": 0,
        "details": 0
    }

    rules = {
        "cover_sheet": {
            "cover sheet": 6,
            "title sheet": 6,
            "project information": 5,
            "drawing index": 5,
            "sheet index": 5,
            "project data": 4,
            "general notes": 1
        },

        "site_civil": {
            "site plan": 6,
            "grading plan": 6,
            "drainage plan": 6,
            "erosion control": 4,
            "lot area": 3,
            "setback": 2
        },

        "floor_plan": {
            "floor plan": 7,
            "upper level plan": 7,
            "lower level plan": 7,
            "first floor plan": 7,
            "second floor plan": 7,
            "bedroom": 1,
            "kitchen": 1,
            "living room": 1
        },

        "foundation": {
            "foundation plan": 7,
            "footing plan": 6,
            "crawlspace plan": 6,
            "slab plan": 5,
            "footing": 1
        },

        "structural": {
            "structural plan": 7,
            "framing plan": 7,
            "shear wall": 3,
            "holdown": 3,
            "beam schedule": 4,
            "joist": 1
        },

        "roof_plan": {
            "roof plan": 7,
            "roof framing plan": 7,
            "roof layout": 5,
            "ridge": 1,
            "standing seam": 1
        },

        "mechanical": {
            "mechanical plan": 7,
            "hvac plan": 7,
            "mechanical schedule": 5,
            "duct plan": 5,
            "air handler": 2,
            "heat pump": 2
        },

        "electrical": {
            "electrical plan": 7,
            "lighting plan": 6,
            "power plan": 6,
            "panel schedule": 6,
            "receptacle": 2
        },

        "plumbing": {
            "plumbing plan": 7,
            "plumbing riser": 6,
            "fixture schedule": 5,
            "sanitary plan": 5,
            "water service": 2,
            "sewer lateral": 2
        },

        "details": {
            "detail sheet": 6,
            "wall section": 5,
            "building section": 5,
            "typical detail": 4,
            "schedule": 1,
            "section": 1
        }
    }

    for page_type, keywords in rules.items():
        for keyword, weight in keywords.items():
            if keyword in t:
                scores[page_type] += weight

    best_type = max(scores, key=scores.get)
    best_score = scores[best_type]

    if best_score < 3:
        return "unknown"

    return best_type

def classify_plan_page_tags(text):
    primary = classify_plan_page(text)

    tags = [primary]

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

    high_value = ["cover_sheet", "site_civil", "floor_plan", "foundation"]
    medium_value = ["structural", "roof_plan", "mechanical", "electrical", "plumbing"]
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

def process_plan_job(job_id, client, file_bytes, filename):
    job = PLAN_JOBS[job_id]

    try:
        job["status"] = "processing"
        job["progress"] = 5

        if not filename.lower().endswith(".pdf"):
            job["status"] = "failed"
            job["progress"] = 100
            job["error"] = "Background plan jobs currently support PDF files only."
            return

        total_pages = get_pdf_page_count(file_bytes)
        job["total_pages"] = total_pages

        if total_pages <= 0:
            job["status"] = "failed"
            job["progress"] = 100
            job["error"] = "Could not read PDF page count."
            return

        pages_to_process = min(total_pages, MAX_MVP_PAGES)
        job["pages_target"] = pages_to_process
        page_results = []

        for page_index in range(pages_to_process):
            page_number = page_index + 1

            job["current_page"] = page_number
            job["current_step"] = "extracting page text"

            page_text = extract_page_text(file_bytes, page_index)
            page_type = classify_plan_page(page_text)
            page_tags = classify_plan_page_tags(page_text)
            page_importance = score_page_importance(page_type, page_tags)

            job["current_step"] = f"classified page as {page_type}"

            # Preserve even a short native-text fragment on a scanned page.
            pre_data = pre_extract_plan_data(
                page_text or "", page_number=page_number, page_type=page_type
            )
            pre_data = sanitize_plan_data(pre_data)

            if page_text and len(page_text.strip()) > 50:
                job["current_step"] = "pre-extracting page data"

                try:
                    job["current_step"] = "running AI text analysis"
                    
                    raw, ai_parsed = analyze_pdf_text_with_ai(
                        client=client,
                        extracted_text=page_text[:12000],
                        pre_data=pre_data
                    )

                    merged = merge_plan_data(pre_data, ai_parsed)
                    merged = sanitize_plan_data(merged)

                    page_results.append({
                        "page": page_number,
                        "page_type": page_type,
                        "page_tags": page_tags,
                        "page_importance": page_importance,
                        "mode": "page_text_hybrid",
                        "raw": raw,
                        "parsed": merged,
                        "pre_extracted": pre_data
                    })

                except Exception as e:
                    page_results.append({
                        "page": page_number,
                        "page_type": page_type,
                        "page_tags": page_tags,
                        "page_importance": page_importance,
                        "mode": "page_text_preextract_only",
                        "raw": str(e),
                        "parsed": pre_data,
                        "pre_extracted": pre_data
                    })

            else:
                try:
                    job["current_step"] = "rendering scanned PDF page"

                    png_bytes = render_pdf_page_to_png(
                        file_bytes=file_bytes,
                        page_number=page_index,
                        zoom=2
                    )

                    if not png_bytes:
                        page_results.append({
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
                        })

                    else:
                        job["current_step"] = "running AI image analysis"
                        
                        raw, parsed = analyze_image_with_ai(client, png_bytes)
                        parsed = sanitize_plan_data(parsed or {})

                        page_results.append({
                            "page": page_number,
                            "page_type": page_type,
                            "page_tags": page_tags,
                            "page_importance": page_importance,
                            "mode": "page_image",
                            "raw": raw,
                            "parsed": parsed,
                            "pre_extracted": {}
                        })

                except Exception as e:
                    page_results.append({
                        "page": page_number,
                        "page_type": page_type,
                        "page_tags": page_tags,
                        "page_importance": page_importance,
                        "mode": "page_image_error",
                        "raw": str(e),
                        "parsed": {
                            "notes": "Image analysis failed for this page."
                        },
                        "pre_extracted": {}
                    })

            page_results[-1]["source_text"] = page_text or ""
            if not page_results[-1].get("pre_extracted"):
                page_results[-1]["pre_extracted"] = pre_data
                page_results[-1]["parsed"] = merge_plan_data(
                    pre_data, page_results[-1].get("parsed") or {}
                )

            job["pages_processed"] = page_number
            job["progress"] = int((page_number / pages_to_process) * 90)

        final_result = merge_page_results(page_results)
        from evidence_engine import compact_page_evidence
        page_results = compact_page_evidence(page_results)

        job["status"] = "complete"
        job["progress"] = 100
        job["current_step"] = "complete"
        job["current_page"] = None
        job["result"] = {
            "mode": "background_pdf_mvp",
            "pages_requested": total_pages,
            "pages_analyzed": pages_to_process,
            "parsed": final_result,
            "page_results": page_results
        }

    except Exception as e:
        print("Background plan job error:", e)
        traceback.print_exc()

        job["status"] = "failed"
        job["progress"] = 100
        job["error"] = str(e)


def start_plan_job(job_id, client, file_bytes, filename):
    thread = threading.Thread(
        target=process_plan_job,
        args=(job_id, client, file_bytes, filename),
        daemon=True
    )
    thread.start()
