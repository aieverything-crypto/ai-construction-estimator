"""Evidence from printed schedules and foundation callouts. No AI text or prices are inputs."""
import re
from collections import Counter, defaultdict


_EXCLUDED = re.compile(r"\b(existing|demolition|demo|alternate|example|typical unit|as[ -]built)\b", re.I)
_MARK = re.compile(r"(?:[A-Z]{0,3}[-.]?)?\d{1,5}(?:[.-]\d+)?[A-Z]?", re.I)
_WINDOW = re.compile(r"(?:W|GL|WIN)-?\d+[A-Z]?", re.I)
_OPERATION = re.compile(r"swing|bypass|pocket|overhead|sliding|slider|bi[- ]?fold|opening|cased opening|pivot|roll[- ]?up", re.I)
_FEET = re.compile(r"""^\d+\s*['’]\s*[- ]?\s*[\d /.-]+\s*["”]$""")
_IN = r"""(\d{1,2}(?:\.\d+)?(?:[ -]\d+/\d+)?|\d+/\d+)\s*(?:"|”|inches\b|in\.?\b)"""
_FIXTURES = {
    "WC": "Water closets", "WATER CLOSET": "Water closets", "LAV": "Lavatories",
    "LAVATORY": "Lavatories", "SHOWER": "Showers", "BTH": "Tub / combination fixtures",
    "BATHTUB": "Tub / combination fixtures", "KS": "Kitchen sinks",
    "KITCHEN SINK": "Kitchen sinks", "WASHER": "Clothes washers", "LAUNDRY": "Laundry sinks",
}


def _ref(p):
    return ((p.get("sheet") or "") + " p. " + str(p["page"])).strip()


def _rows(layout):
    """Only join text at the same baseline. The drawing also contains details beside the table."""
    cells = sorted((c for c in layout if c.get("horizontal", True) and c["text"]),
                   key=lambda c: c["bbox"][1])
    row = []
    for cell in cells:
        if row and cell["bbox"][1] - row[0]["bbox"][1] > .45 * min(cell["size"], row[0]["size"]):
            yield sorted(row, key=lambda c: c["bbox"][0])
            row = []
        row.append(cell)
    if row:
        yield sorted(row, key=lambda c: c["bbox"][0])


def _door_rows(layout):
    """One row per uniquely marked opening. Never infer number of leaves from a type number."""
    result = []
    for row in _rows(layout):
        cells = [c["text"].strip().upper() for c in row]
        for i, operation in enumerate(cells):
            if not _OPERATION.fullmatch(operation):
                continue
            previous = "  ".join(cells[max(0, i-4):i])
            group = re.search(r"\b(INTERIOR|EXTERIOR)\s*$", previous)
            if not group:
                continue
            before = re.split(r"\s{2,}", previous[:group.start()].rstrip())
            marks = [word for word in before[-3:] if _MARK.fullmatch(word)]
            if not marks or any(re.search(r"\b(EXISTING|REMOVE|DEMO|SALVAGE)\b", v) for v in cells[max(0,i-4):i]):
                continue
            dims = [s for s in cells[i+1:i+6] if _FEET.fullmatch(s)]
            if len(dims) < 2:
                continue
            result.append({"mark": marks[-1], "group": group[1].lower(),
                           "operation": "opening" if "OPENING" in operation else operation.lower(),
                           "size": " × ".join(dims[:2]),
                           "rated": any(re.search(r"\b\d+[- ]?(?:MINUTE|MIN|HR)\b.*FIRE", v) for v in cells[i:])})
    return result


def _fixture_counts(text, title):
    if not re.search(r"\b(?:isometric|riser)\b", title, re.I):
        return {}
    lines = [s.strip().upper() for s in text.splitlines() if s.strip()]
    counts = {"water": Counter(), "drain": Counter()}
    for i, line in enumerate(lines):
        label = _FIXTURES.get(line.replace(".", ""))
        if not label:
            continue
        # The SFU/DFU value is a load, never the number of fixtures.
        for value in lines[i+1:i+4]:
            if value.replace(".", "") in _FIXTURES:
                break
            units = re.fullmatch(r"\d+(?:\.\d+)?\s*(DFU|(?:[CH]W|W)?SFU)", value)
            if units:
                counts["drain" if units[1] == "DFU" else "water"][label] += 1
                break
    return {k: dict(c) for k, c in counts.items() if c}


def page_evidence(text, info, layout):
    """Keep small, native-text facts for reconciliation after PDF coordinates are released."""
    kind, title = info["page_type"], info.get("sheet_title") or ""
    if _EXCLUDED.search(title):
        return {}
    evidence = {}
    if kind == "door_schedule":
        evidence["doors"] = _door_rows(layout)
    if kind == "floor_plan":
        evidence["tags"] = [c["text"].upper() for c in layout if _WINDOW.fullmatch(c["text"])]
    if kind == "plumbing":
        evidence["fixtures"] = _fixture_counts(text, title)
        mains = []
        for line in text.splitlines():
            if re.search(r"\b(existing|minimum|maximum|typical|min|max|unless|disconnect|remove)\b", line, re.I):
                continue
            for pattern in (_IN + r"\s+(?:DCW|domestic (?:cold )?water)\s+(?:incoming )?main\b",
                            r"\b(?:incoming|domestic)\s+(?:cold )?water\s+(?:main|service)\s*[:=-]?\s*" + _IN):
                match = re.search(r"(?<![\d./])" + pattern, line, re.I)
                if match:
                    mains.append(match[1])
        evidence["mains"] = sorted(set(mains))
        evidence["outfall"] = re.findall(r"\b(?:connect(?:ed)? to (?:the )?(?:existing )?|new )(public sewer|municipal sewer|septic (?:system|tank))\b", text, re.I)
        evidence["sanitary"] = bool(re.search(r"\bsanitary\s+connection\s+to\s+site\b", text, re.I))
    if kind == "foundation":
        # A callout identifies a section, never a run length or an actual pour area.
        concrete = []
        for line in re.finditer(r'(?im)^[ \t]*(\d+(?:\.\d+)?)\s*["”]\s*(?:thick\s+)?(?:concrete\s+)?slab[ -]on[ -]grade\b', text):
            thickness = float(line[1])
            if thickness > 0:
                note = " ".join(text[line.start():line.end()+100].split())
                bar = re.search(r'(?:with|w/)\s*(#\d+\s*@\s*\d+\s*["”]\s*O\.?C\.?(?:\s+(?:EA(?:CH)?\.?\s+WAY|EW))?)', note, re.I)
                concrete.append(("slab", thickness, 0, bar[1] if bar else ""))
        for line in re.finditer(r'(?im)^[ \t]*(\d+(?:\.\d+)?)\s*["”]\s*wide\s*[x×]\s*(\d+(?:\.\d+)?)\s*["”]\s*(?:deep|thick)\s+(?:continuous|strip)\s+footing\b', text):
            if min(float(line[1]), float(line[2])) > 0:
                concrete.append(("strip", float(line[1]), float(line[2]), ""))
        evidence["concrete"] = list(dict.fromkeys(concrete))
        evidence["stem"] = sorted(set(re.findall(r'(?im)^[ \t]*(\d+(?:\.\d+)?)\s*["”]\s*(?:concrete\s+)?stem\s+wall\b', text)))
    if re.search(r"\bretaining\s+walls?\b", text, re.I):
        evidence["retention"] = "note"
        for line in text.splitlines():
            if re.search(r"\bretaining walls?\b", line, re.I) and not re.search(r"shall|unless|where required|if required|existing|typical detail", line, re.I):
                if kind in {"site_civil", "foundation", "landscape", "floor_plan", "project_data"} or re.search(r"\b(new|proposed|construct|install)\b", line, re.I):
                    evidence["retention"] = "plan"
    return evidence


def collect_takeoff(parsed, pages):
    """Group compatible quantities once. Ambiguous candidates remain available in the report only."""
    notes, facts, items = [], [], []
    tagged = [(p, p.get("native_takeoff") or {}) for p in pages]
    utility = dict(parsed["utilities"]) if isinstance(parsed.get("utilities"), dict) else {}

    def add(key, trade, label, qty, unit, source, **details):
        items.append(dict(key=key, trade=trade, label=label, quantity=qty, unit=unit,
                          source=source, **details))

    areas = (parsed.get("reconciled_quantities") or {}).get("areas") or {}
    for field, label in (("garage_area", "Garage floor"), ("deck_area", "Deck"), ("entry_area", "Entry"),
                         ("patio_area", "Patio"), ("porch_area", "Porch")):
        a = areas.get(field) or {}
        if a.get("value") and not a.get("requires_review") and a.get("phase") in ("proposed", "new") and (a.get("source") or {}).get("page"):
            add(field, "Building areas", label, round(a["value"], 4), "SF", _ref(a["source"]))

    door_groups, totals, glazing, heads = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    fixtures = defaultdict(dict)
    mains, sections = defaultdict(list), defaultdict(list)
    floor_tags = Counter()
    for p, ev in tagged:
        ref = _ref(p)
        if _EXCLUDED.search(p.get("sheet_title") or ""):
            continue
        floor_tags.update(ev.get("tags", []))
        for row in ev.get("doors", []):
            door_groups[row["group"]].append((ref, row))
        for s in p.get("schedule_readings") or []:
            total = re.fullmatch(r"Door schedule \((interior|exterior)\) · (\d+) listed", s)
            if total:
                totals[total[1]].append((ref, int(total[2])))
            if s.startswith("Glazing schedule · "):
                for mark in s.split(" · ")[-1].split(", "):
                    if _WINDOW.fullmatch(mark):
                        glazing[mark.upper()].append(ref)
            if s.startswith("Sprinklers · project total "):
                heads[int(s.split()[-1])].append(ref)
        for system, counts in ev.get("fixtures", {}).items():
            for label, count in counts.items():
                fixtures[label].setdefault(system, []).append((ref, count))
        for size in ev.get("mains", []):
            mains[size].append(ref)
        if ev.get("sanitary"):
            facts.append(f"Sanitary connection to site · {ref}. Check the invert and civil continuation.")
            utility["sanitary_connection"] = "site connection"
        for spec in ev.get("concrete", []):
            sections[tuple(spec)].append(ref)
        for width in ev.get("stem", []):
            facts.append(f'{width}" stem wall · {ref}. Measure wall height and length separately.')

    details = []
    for group in ("interior", "exterior"):
        entries, printed = door_groups[group], totals[group]
        if not entries and not printed:
            continue
        marks = [r["mark"] for _, r in entries]
        refs = set(ref for ref, _ in entries)
        if (len(printed) != 1 or len(entries) != printed[0][1] or len(marks) != len(set(marks))
                or refs != {printed[0][0]}):
            notes.append(f"Check {group} door rows against the printed total before pricing.")
            continue
        counts = Counter(r["operation"] for _, r in entries)
        openings = counts.get("opening", 0)
        ref = printed[0][0]
        facts.append(f"{group.title()} schedule · {len(entries)} listed, {len(entries)-openings} door assemblies, {openings} openings without panels · {ref}")
        for op in sorted(counts):
            label = group.title() + " " + ({"opening": "opening only", "overhead": "overhead door"}.get(op, op + " door"))
            selected = [r for _, r in entries if r["operation"] == op]
            add("door_" + group + "_" + op.replace("-", "_").replace(" ", "_"), "Openings", label,
                counts[op], "EA", ref, marks=[r["mark"] for r in selected])
            details.extend(dict(r, source=ref) for r in selected)
    if glazing:
        matched = [m for m in glazing if floor_tags[m] == 1 and len(glazing[m]) == 1]
        refs = ", ".join(sorted({s for sources in glazing.values() for s in sources}))
        facts.append(f"Glazing · {len(matched)} of {len(glazing)} marks match one floor-plan tag each · {refs}")
        if len(matched) == len(glazing):
            add("glazing", "Openings", "Glazing marks", len(matched), "mark", refs, marks=matched)
        else:
            notes.append("Glazing marks are missing or repeated across sheets. Verify the opening count.")
    if len(heads) == 1:
        count, refs = next(iter(heads.items()))
        if count:
            add("sprinklers", "Fire protection", "Sprinklers", count, "EA", ", ".join(refs))
    elif len(heads) > 1:
        notes.append("Conflicting sprinkler project totals. Check the latest revision.")

    for label, counts in sorted(fixtures.items()):
        cold, drain = counts.get("water", []), counts.get("drain", [])
        if len(cold) == len(drain) == 1 and cold[0][1] == drain[0][1]:
            refs = f"{drain[0][0]} and {cold[0][0]}"
            add("plumbing_" + re.sub("[^a-z]+", "_", label.lower()), "Plumbing", label, cold[0][1], "EA", refs)
            facts.append(f"{label} · {cold[0][1]} · matched on {refs}")
        elif cold and drain:
            notes.append(f"Reconcile {label.lower()} on the water and drain diagrams before pricing.")
    if len(mains) == 1:
        size, refs = next(iter(mains.items()))
        utility["water_service"] = f'{size}" domestic main'
        utility["domestic_main"] = f'{size}"'
        facts.append(f'{size}" incoming domestic water main · {", ".join(refs)}. Confirm meter and fire service independently.')
    elif mains:
        utility["water_service"] = None
        notes.append("Multiple incoming domestic main sizes. Confirm their connections and revisions.")
    if utility.get("sanitary_connection"):
        destinations = {value.lower() for _, ev in tagged for value in ev.get("outfall", [])}
        utility["sewer_service"] = next(iter(destinations)) if len(destinations) == 1 else None
    parsed["utilities"] = utility

    for (kind, first, second, rebar), refs in sections.items():
        ref = ", ".join(refs)
        if kind == "slab":
            label = f'{first:g}" slab on grade'
            unit, factor = "SF", first / 12 / 27
        else:
            label = f'{first:g}" × {second:g}" strip footing'
            unit, factor = "LF", first * second / 144 / 27
        facts.append(f"{label}" + (f" · {rebar}" if rebar else "") + f" · {ref}. Enter measured {unit} for net volume.")
        key = re.sub("[^a-z0-9]+", "_", f"{kind}_{first}_{second}_{rebar}".lower())
        add(key, "Concrete", label, None, "CY", ref, measure_unit=unit, cy_per_unit=factor, reinforcement=rebar,
            width_in=first if second else None, depth_in=second or first)
    note_only = [p for p, e in tagged if e.get("retention") == "note"]
    if note_only and not any(e.get("retention") == "plan" for _, e in tagged):
        for key, phrase in (("structural_flags","retaining wall"), ("scope_of_work","retaining walls"),
                            ("outdoor_features","retaining wall"), ("complexity_factors","retaining structure"),
                            ("risk_flags","earth retention coordination")):
            if isinstance(parsed.get(key), list):
                parsed[key] = [s for s in parsed[key] if str(s).lower() != phrase]
        notes.append("Retaining wall reference in notes only · " + ", ".join(_ref(p) for p in note_only[:3]) +
                     ". Confirm on site drawings before including this work.")
    parsed["takeoff"] = {"items": items, "facts": facts, "door_rows": details}
    parsed["quantity_review_notes"] = list(dict.fromkeys((parsed.get("quantity_review_notes") or []) + notes))

