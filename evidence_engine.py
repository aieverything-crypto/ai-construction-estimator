"""Source-preserving measurements and conservative area reconciliation.

Raw measurements are evidence, not takeoff totals. Text order cannot reliably
reconstruct every PDF table: ambiguous rows stay in the archive for review.
This module makes no API calls and contains no project-specific quantities.
"""

from collections import defaultdict
from copy import deepcopy
from fractions import Fraction
from hashlib import sha256
import math
import re


EVIDENCE_VERSION = 1
_MEASUREMENT = re.compile(
    r"(?<![\w./])(?P<number>\d[\d,]*(?:\.\d+)?(?:\s+\d+/\d+)?|\d+/\d+|\.\d+)"
    r"\s*(?P<unit>sq\.?\s*ft\.?|square\s+feet|sqft|sf|ft²|"
    r"sq\.?\s*m\.?|square\s+met(?:er|re)s|sqm|m²|"
    r"linear\s+feet|l\.?f\.?|feet|foot|ft|inches|inch|in|"
    r"cu\.?\s*yd\.?|cubic\s+yards|cy|amps?|amperes?|tons?|kw|[\"′″'])"
    r"(?![A-Za-z0-9_])", re.IGNORECASE,
)
_ROOM = re.compile(
    r"\b(?:bed(?:room)?|bath(?:room)?|closet|laundry|hall(?:way)?|kitchen|"
    r"dining|office|pantry|powder|living\s+room|stair(?:well)?)\b", re.I,
)
_REGULATORY = re.compile(r"\b(?:permissible|allowable|allowed|maximum|minimum|limit(?:ation)?)\b", re.I)
_NARRATIVE = re.compile(r"\b(?:not\s+included|excluded|definition|shall|must|example|legend|typical)\b", re.I)
_ENTITY = re.compile(r"\b(?:building|bldg|unit|module)\s+([A-Z0-9][A-Z0-9-]*)\b", re.I)
_LEVELS = (
    ("first", r"\b(?:first|1st)\s+(?:floor|level)\b"),
    ("second", r"\b(?:second|2nd)\s+(?:floor|level)\b"),
    ("main", r"\bmain\s+(?:floor|level)\b"),
    ("lower", r"\blower\s+(?:floor|level)\b"),
    ("upper", r"\bupper\s+(?:floor|level)\b"),
    ("basement", r"\bbasement\b"),
    ("third", r"\b(?:third|3rd)\s+(?:floor|level)\b"),
)
_PAGE_WEIGHTS = {"cover_sheet": 5, "floor_plan": 4, "site_civil": 3, "roof_plan": 3,
                 "details": 1, "foundation": 1, "structural": 1}


def _number(text):
    text = text.replace(",", "").strip()
    try:
        value = sum(float(Fraction(part)) for part in text.split())
        return value if math.isfinite(value) else None
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def _unit(text):
    unit = re.sub(r"[\s.]", "", text.lower())
    if unit in {"sf", "sqft", "squarefeet", "ft²"}:
        return "area", "sqft", 1.0
    if unit in {"sqm", "squaremeters", "squaremetres", "m²"}:
        return "area", "sqft", 10.76391041671
    if unit in {"lf", "linearfeet", "feet", "foot", "ft", "'", "′"}:
        return "length", "ft", 1.0
    if unit in {"in", "inch", "inches", '"', "″"}:
        return "length", "in", 1.0
    if unit in {"cy", "cuyd", "cubicyards"}:
        return "volume", "cuyd", 1.0
    if unit in {"amp", "amps", "ampere", "amperes"}:
        return "electrical", "amp", 1.0
    if unit in {"ton", "tons"}:
        return "capacity_or_mass", "ton", 1.0
    return "power", "kW", 1.0


def classify_phase(label):
    """Phase and work action are separate: existing work may be demolished."""
    text = label or ""
    existing = bool(re.search(r"\bexisting\b|\bex\.|\(\s*e\s*\)", text, re.I))
    proposed = bool(re.search(r"\bproposed\b|\bprop\.", text, re.I))
    new = bool(re.search(r"\bnew\b|\(\s*n\s*\)", text, re.I))
    removed = bool(re.search(r"\b(?:demoli\w*|demo|remov\w*)\b", text, re.I))
    remain = bool(re.search(r"\b(?:remain|unchanged|retain(?:ed)?)\b", text, re.I))
    if existing and (proposed or new):
        phase = "unknown"
    elif existing:
        phase = "existing"
    elif proposed:
        phase = "proposed"
    elif new:
        phase = "new"
    elif removed:
        phase = "demolition"
    elif remain:
        phase = "existing"
    else:
        phase = "unknown"
    action = "demolition" if removed else "retain" if remain else "unknown"
    return phase, action


def _meaning(label):
    text = re.sub(r"\s+", " ", label or "").strip()
    low = text.lower()
    role = "regulatory_limit" if _REGULATORY.search(text) else "measurement"
    if _NARRATIVE.search(text):
        role = "reference_note"
    level = next((name for name, pattern in _LEVELS if re.search(pattern, low)), None)
    entity_match = _ENTITY.search(text)
    entity = entity_match.group(0).lower() if entity_match else None
    # "Building area" / "unit area" are labels, not named buildings or units.
    if entity_match and entity_match.group(1).lower() in {"area", "gross", "conditioned", "total"}:
        entity = None
    if re.search(r"\b(?:adu|accessory dwelling|module)\b", low) and not entity:
        entity = "accessory_or_module"
    basis = "unspecified"
    if re.search(r"\b(?:non[-\s]?conditioned|unconditioned)\b", low):
        basis = "unconditioned"
    elif re.search(r"\bconditioned\b", low):
        basis = "conditioned"
    elif re.search(r"\bliving area\b", low):
        basis = "living"
    elif re.search(r"\bgross\b", low):
        basis = "gross"

    quantity_type, scope = "unknown_area", "unknown"
    if _ROOM.search(text) and "living area" not in low:
        quantity_type, scope = "room_area", "room"
    elif re.search(r"\bgarage\b", low) and role != "reference_note":
        quantity_type, scope = "garage_area", "garage"
    elif re.search(r"\blot\s+area\b", low):
        quantity_type, scope = "lot_area", "site"
    elif "area" in low and level:
        quantity_type, scope = f"{level}_level_{basis}_area", "floor"
    elif re.search(r"\b(?:porch|patio|deck)\b", low):
        kinds = [kind for kind in ("porch", "patio", "deck") if re.search(r"\b" + kind + r"\b", low)]
        quantity_type = f"{kinds[0]}_area" if len(kinds) == 1 else "exterior_combined_area"
        scope = "exterior"
    elif re.search(r"\broof\s+area\b", low):
        quantity_type, scope = "roof_area", "roof"
    elif basis == "conditioned" and "area" in low:
        quantity_type, scope = "conditioned_area", "project"
    elif basis == "living" and "area" in low:
        quantity_type, scope = "living_area", "project"
    elif re.search(r"\bgross\s+floor\s+area\b", low):
        quantity_type, scope = "gross_floor_area", "project"
    elif re.search(r"\btotal\s+building\s+area\b", low):
        quantity_type, scope = "total_building_area", "project"
    elif role == "regulatory_limit" and "floor area" in low:
        quantity_type, scope = "floor_area_limit", "project"
    if entity and scope in {"project", "floor"}:
        scope = "building_or_module"
    return {"quantity_type": quantity_type, "scope": scope, "basis": basis,
            "level": level, "entity": entity, "role": role}


def _bare_measurement(line):
    return bool(_MEASUREMENT.search(line)) and not re.sub(
        r"[\s:=*+\-><().]", "", _MEASUREMENT.sub("", line)
    )


def _area_label(lines, index, before, after, match_count):
    """Associate a local label without crossing arbitrary prose or tables."""
    direct = before.strip(" :=-*\t")
    if _meaning(direct)["quantity_type"] != "unknown_area":
        return direct, "same_line", [index]
    # Value-first labels are safe only on a single-measurement row.
    if match_count == 1 and _meaning(after)["quantity_type"] != "unknown_area":
        return after.strip(" :=-*\t"), "same_line", [index]
    if match_count != 1:
        return direct, "ambiguous_row", [index]

    # Several bare numbers after a heading may be a flattened table column.
    # Preserve them, but do not assign the heading to the first/smallest value.
    nearby = [lines[j]["text"] for j in (index - 1, index + 1) if 0 <= j < len(lines)]
    if _bare_measurement(lines[index]["text"]) and any(_bare_measurement(line) for line in nearby):
        return direct, "ambiguous_column", [index]

    row_parts = [direct] if direct else []
    used = [index]
    for prior in range(index - 1, max(-1, index - 7), -1):
        line = lines[prior]["text"].strip()
        if not line:
            break  # an actual blank line ends a local block
        if _MEASUREMENT.search(line):
            # A previous row can be crossed only for an explicit phase table.
            if not any(classify_phase(part)[0] != "unknown" for part in row_parts):
                break
            if not _bare_measurement(line) and classify_phase(line)[0] == "unknown":
                break
            continue
        meaning = _meaning(line)
        if meaning["quantity_type"] != "unknown_area":
            if meaning["role"] == "reference_note" or len(line) > 150:
                break
            # Heading phase applies only when the row has no phase of its own.
            row_phase = classify_phase(" ".join(row_parts))[0]
            heading = line
            # A short phase prefix may be wrapped onto its own line, as in
            # "EXISTING SINGLE / STORY GARAGE / 480 SF".
            if prior > 0 and row_phase == "unknown" and classify_phase(heading)[0] == "unknown":
                prefix = lines[prior - 1]["text"].strip()
                if (classify_phase(prefix)[0] != "unknown"
                        and len(prefix) <= 60 and not _MEASUREMENT.search(prefix)
                        and re.fullmatch(r"(?:existing|proposed|new|single|two|three|story|storey|\(e\)|\(n\)|\s)+", prefix, re.I)):
                    heading = prefix + " " + heading
                    used.append(prior - 1)
            if row_phase != "unknown":
                heading = re.sub(r"\b(?:existing|proposed|new)\b|\([EN]\)", "", heading, flags=re.I)
            return " ".join([heading] + list(reversed(row_parts))).strip(), "local_heading", [prior] + used
        phase, action = classify_phase(line)
        if phase != "unknown" or action != "unknown" or _REGULATORY.search(line):
            # Once the current row phase is found, do not import another row's phase.
            if classify_phase(" ".join(row_parts))[0] == "unknown":
                row_parts.append(line)
                used.append(prior)
            continue
        if re.fullmatch(r"\([^)]{1,100}\)\s*[:=]?", line):
            row_parts.append(line)
            used.append(prior)
            continue
        break
    return direct, "unclassified", [index]


def capture_measurements(text, page_number=None, page_type="unknown", sheet=None, sheet_title=None):
    """Keep all supported explicit-unit readings, even without a usable label."""
    text = text or ""
    lines, offset = [], 0
    for number, raw_line in enumerate(text.splitlines(keepends=True), 1):
        lines.append({"text": raw_line.rstrip("\r\n"), "offset": offset, "number": number})
        offset += len(raw_line)
    digest = sha256(text.encode("utf-8")).hexdigest()[:16]
    measurements = []
    for index, line in enumerate(lines):
        matches = list(_MEASUREMENT.finditer(line["text"]))
        for position, match in enumerate(matches):
            original_value = _number(match.group("number"))
            if original_value is None:
                continue
            category, unit, factor = _unit(match.group("unit"))
            previous_end = matches[position - 1].end() if position else 0
            following_start = matches[position + 1].start() if position + 1 < len(matches) else len(line["text"])
            before = line["text"][max(previous_end, match.start() - 240):match.start()].split(";")[-1].split("|")[-1]
            after = line["text"][match.end():min(following_start, match.end() + 240)].split(";")[0].split("|")[0]
            if category == "area":
                label, association, label_lines = _area_label(lines, index, before, after, len(matches))
                meaning = _meaning(label)
                if re.search(r"\d[\d,.]*\s*(?:-|to|through|/)\s*$", before, re.I):
                    association = "ambiguous_range"
            else:
                label, association, label_lines = before.strip(" :=-"), "unclassified", [index]
                meaning = {"quantity_type": "unclassified_measurement", "scope": "unknown",
                           "basis": "unspecified", "level": None, "entity": None, "role": "measurement"}
            phase, action = classify_phase(label)
            if phase == "unknown" and len(matches) == 1:
                # An explicit suffix belongs to this single reading, not its neighbours.
                phase, action = classify_phase(after)
            start = line["offset"] + match.start()
            end = line["offset"] + match.end()
            context_start = max(0, min(label_lines) - 1)
            context_end = min(len(lines), index + 3)
            full_context_start = lines[context_start]["offset"]
            full_context_end = lines[context_end - 1]["offset"] + len(lines[context_end - 1]["text"])
            context_char_start = max(full_context_start, start - 512)
            context_char_end = min(full_context_end, end + 512)
            reasons = []
            if category != "area":
                reasons.append("measurement retained; trade classification pending")
            if association not in {"same_line", "local_heading"}:
                reasons.append(association.replace("_", " "))
            if meaning["role"] != "measurement":
                reasons.append(meaning["role"].replace("_", " "))
            if original_value <= 0:
                reasons.append("non-positive value")
            if phase == "unknown":
                reasons.append("phase not stated")
            eligible = (category == "area" and original_value > 0
                        and association in {"same_line", "local_heading"}
                        and meaning["quantity_type"] != "unknown_area"
                        and meaning["role"] == "measurement")
            if match.start() > 0 and line["text"][match.start() - 1] == "-":
                eligible = False
                reasons.append("signed or attached-dash value needs review")
            measurements.append({
                "id": f"p{page_number}:{digest}:{start}:{end}",
                "category": category, "value": round(original_value * factor, 8), "unit": unit,
                "raw_value": match.group("number"), "raw_unit": match.group("unit"),
                "raw_text": match.group(0), "label": label, **meaning,
                "phase": phase, "work_action": action, "derived": False,
                "eligible_for_resolution": eligible, "evidence_status": "found",
                "confidence": {"label_association": association, "phase_explicit": phase != "unknown"},
                "review_reasons": reasons,
                "source": {"page": page_number, "page_type": page_type or "unknown",
                           "sheet": sheet, "sheet_title": sheet_title, "bounding_box": None,
                           "extraction_mode": "text", "line": line["number"],
                           "char_start": start, "char_end": end},
                "context": {"text": text[context_char_start:context_char_end],
                            "char_start": context_char_start, "char_end": context_char_end,
                            "truncated": context_char_start > full_context_start or context_char_end < full_context_end,
                            "line_start": lines[context_start]["number"],
                            "line_end": lines[context_end - 1]["number"],
                            "label_lines": [lines[j]["number"] for j in sorted(set(label_lines))]},
            })
    return measurements


def _phase_group(candidate):
    if candidate.get("work_action") == "demolition":
        return "existing" if candidate["phase"] == "existing" else "demolition"
    return "planned" if candidate["phase"] in {"proposed", "new"} else candidate["phase"]


def _score(candidate):
    association = candidate["confidence"]["label_association"]
    return (10 if association == "same_line" else 7) + _PAGE_WEIGHTS.get(candidate["source"]["page_type"], 0)


def resolve_area_evidence(measurements):
    """Resolve like-for-like evidence; do not infer missing floors by subtraction."""
    groups = defaultdict(list)
    for item in measurements:
        if item.get("category") != "area" or not item.get("eligible_for_resolution"):
            continue
        key = (item["quantity_type"], item["scope"], item["basis"], item["level"], item["entity"], _phase_group(item))
        groups[key].append(item)
    resolved_groups = []
    for key, group in sorted(groups.items(), key=lambda pair: str(pair[0])):
        pages = defaultdict(set)
        for item in group:
            if item["source"]["page"] is not None:
                pages[item["value"]].add(item["source"]["page"])
        def rank(item):
            return _score(item) + min(6, 2 * max(0, len(pages[item["value"]]) - 1))
        ordered = sorted(group, key=lambda item: (-rank(item), str(item["source"]["page"]), item["id"]))
        winner = ordered[0]
        conflicts = [item for item in ordered if item["value"] != winner["value"]]
        resolved_groups.append({
            "quantity_type": key[0], "scope": key[1], "basis": key[2], "level": key[3],
            "entity": key[4], "phase_group": key[5], "value": winner["value"], "unit": "sqft",
            "winner": winner["id"], "evidence_ids": [item["id"] for item in ordered],
            "supporting_pages": sorted(pages[winner["value"]]),
            "conflict_ids": [item["id"] for item in conflicts],
            "evidence_status": "conflicting" if conflicts else "found", "score": rank(winner),
        })

    selected, notes = {}, []
    index = {item["id"]: item for item in measurements}
    target_types = {"gross_floor_area", "conditioned_area", "living_area", "total_building_area", "garage_area",
                    "deck_area", "patio_area", "porch_area", "exterior_combined_area", "lot_area", "roof_area"}
    target_types.update(group["quantity_type"] for group in resolved_groups if group["scope"] == "floor")
    for quantity_type in sorted(target_types):
        choices = [group for group in resolved_groups if group["quantity_type"] == quantity_type
                   and not group["entity"] and group["scope"] != "room"]
        planned = [group for group in choices if group["phase_group"] == "planned"]
        unknown = [group for group in choices if group["phase_group"] == "unknown"]
        pool = planned or unknown
        if quantity_type == "lot_area" and not pool:
            pool = [group for group in choices if group["phase_group"] == "existing"]
        if not pool:
            if choices:
                notes.append(f"{quantity_type.replace('_', ' ').capitalize()}: existing/demolition evidence only; select the work phase before pricing.")
            continue
        best = max(pool, key=lambda group: group["score"])
        winner = deepcopy(index[best["winner"]])
        # An unphased garage/floor reading may describe the proposed work. Keep
        # its disagreement visible, without relabelling it as proposed.
        comparable = planned + unknown
        all_ids = [eid for group in comparable for eid in group["evidence_ids"]]
        conflicts = [index[eid] for eid in all_ids if index[eid]["value"] != winner["value"]]
        phase_unknown = winner["phase"] == "unknown" and quantity_type != "lot_area"
        requires_review = bool(conflicts) or phase_unknown or winner["source"]["page"] is None
        winner.update({
            "source_page": winner["source"]["page"], "page_type": winner["source"]["page_type"],
            "supporting_occurrences": max(1, len(best["supporting_pages"])),
            "supporting_sources": [index[eid] for eid in all_ids if index[eid]["value"] == winner["value"]],
            "conflicts": conflicts, "score": best["score"],
            "requires_review": requires_review, "trusted_for_bid": not requires_review,
            "evidence_status": "conflicting" if conflicts else "found" if requires_review else "trusted",
        })
        selected[quantity_type] = winner
        if conflicts:
            readings = [winner] + conflicts
            summary = "; ".join(dict.fromkeys(
                f"{item['value']:g} SF ({item['phase']}, page {item['source']['page'] if item['source']['page'] is not None else 'unknown'})"
                for item in readings
            ))
            notes.append(f"{quantity_type.replace('_', ' ').capitalize()} needs review: {summary}. Check measurement basis and revision before pricing.")
        elif phase_unknown:
            notes.append(f"{quantity_type.replace('_', ' ').capitalize()}: {winner['value']:g} SF on page {winner['source_page']}; existing/proposed status is not explicit.")

    # Compatibility aliases preserve the measurement basis. A gross floor
    # cannot fill a conditioned-floor field when conditioned evidence exists.
    for alias, levels in (("first_floor_area", ("first", "main", "lower")),
                          ("second_floor_area", ("second", "upper"))):
        for basis in ("conditioned", "gross", "unspecified"):
            candidates = [selected.get(f"{level}_level_{basis}_area") for level in levels]
            candidates = [item for item in candidates if item]
            if candidates:
                # Different level names can indicate different floors. Never
                # combine two distinct named levels into one output slot.
                selected[alias] = deepcopy(candidates[0])
                selected[alias]["alias_of"] = candidates[0]["quantity_type"]
                break
    return {"areas": selected, "area_groups": resolved_groups,
            "review_notes": list(dict.fromkeys(notes)), "version": EVIDENCE_VERSION}


def collect_page_evidence(page_results):
    """Read deterministic archives directly, independently of global fact gates."""
    readings, raw_pages, seen = [], [], set()
    for page in page_results or []:
        pre = page.get("pre_extracted") or {}
        parsed = page.get("parsed") or {}
        quantity = pre.get("quantity_data") if isinstance(pre, dict) else None
        if not isinstance(quantity, dict) or quantity.get("evidence_version") != EVIDENCE_VERSION:
            quantity = parsed.get("quantity_data") if isinstance(parsed, dict) else None
        if not isinstance(quantity, dict) or quantity.get("evidence_version") != EVIDENCE_VERSION:
            continue
        for item in quantity.get("raw_measurements") or []:
            if item["id"] not in seen:
                seen.add(item["id"])
                readings.append(deepcopy(item))
        raw_pages.append({"page": page.get("page"), "page_type": page.get("page_type", "unknown"),
                          "extractions": deepcopy(quantity.get("raw_extractions") or {})})
    return readings, raw_pages


def compact_page_evidence(page_results):
    """Reference the final shared archive instead of serializing it twice/page.

    Call only after merge_page_results has built parsed.quantity_data. Original
    records are not mutated. All ordinary per-page facts remain available.
    """
    compact = []
    for page in page_results:
        output = dict(page)
        for field in ("parsed", "pre_extracted"):
            parsed = dict(page.get(field) or {})
            quantity = dict(parsed.get("quantity_data") or {})
            if quantity.get("evidence_version"):
                records = quantity.pop("raw_measurements", [])
                quantity.pop("raw_extractions", None)
                quantity["evidence_ids"] = [item["id"] for item in records]
                quantity["evidence_store"] = "result.parsed.quantity_data"
                quantity["raw_extractions_source_page"] = page.get("page")
                parsed["quantity_data"] = quantity
            output[field] = parsed
        compact.append(output)
    return compact


def apply_area_evidence(parsed, measurements):
    """Project resolved evidence into legacy report fields, retaining the archive."""
    result = deepcopy(parsed)
    resolved = resolve_area_evidence(measurements)
    result["reconciled_quantities"] = resolved
    result["quantity_review_notes"] = resolved["review_notes"]
    areas = resolved["areas"]
    area = dict(result.get("area_breakdown") or {})
    mapping = {"total_sqft": "gross_floor_area", "conditioned_sqft": "conditioned_area",
               "first_floor_sqft": "first_floor_area", "second_floor_sqft": "second_floor_area",
               "garage_sqft": "garage_area", "deck_sqft": "deck_area", "patio_sqft": "patio_area",
               "porch_sqft": "porch_area", "living_sqft": "living_area"}
    # Legacy regex/AI scalars have no phase or hierarchy. Do not allow them to
    # silently overwrite this evidence model, including when no winner exists.
    for field, quantity_type in mapping.items():
        candidate = areas.get(quantity_type)
        area[field] = candidate["value"] if candidate else None
    result["area_breakdown"] = area
    garage = areas.get("garage_area")
    result["garage"] = {"present": bool(garage) or any(item.get("quantity_type") == "garage_area" for item in measurements),
                        "sqft": garage["value"] if garage else None}
    size = (areas.get("gross_floor_area") or areas.get("conditioned_area")
            or areas.get("living_area") or areas.get("total_building_area"))
    result["estimated_size_sqft"] = size["value"] if size else None
    if areas.get("lot_area"):
        location = dict(result.get("location_data") or {})
        location["lot_area_sqft"] = areas["lot_area"]["value"]
        result["location_data"] = location
    quantity = dict(result.get("quantity_data") or {})
    quantity["evidence_version"] = EVIDENCE_VERSION
    quantity["raw_measurements"] = measurements
    quantity["areas"] = [{"label": f"{item['label']} [{item['phase']}; {'needs review' if item['requires_review'] else 'explicit'}]",
                           "value": item["value"], "unit": item["unit"], "source_page": item["source_page"],
                           "page_type": item["page_type"], "evidence_id": item["id"]}
                          for key, item in areas.items() if key not in {"first_floor_area", "second_floor_area"}]
    quantity["area_summary"] = {field: value for field, value in area.items() if value is not None}
    result["quantity_data"] = quantity
    return result
