from flask import Flask, request, jsonify, render_template
from flask_cors import CORS
from openai import OpenAI
from plan_jobs import resume_plan_job, create_plan_job, get_plan_job, report_view, start_plan_job, JOB_VERSION
import math
import re
import os

from cost_engine import (
    cost_per_sqft,
    detect_project_type,
    adjustments,
    normalize_scope,
    apply_scope_cost,
    estimate_rooms
)

from decision_engine import (
    lead_score,
    decision,
    risk_score,
    deal_score,
    build_flags,
    get_decision_color
)

from parsers import parse_budget, parse_size, extract_timeline_months
from bid_review import build_review, price_lines
import job_store
from plan_engine import analyze_uploaded_plan

def estimate_contingency(scope, timeline_months, materials, description):
    contingency = 0.05  # base 5%

    materials_text = (materials or "").lower()
    description_text = (description or "").lower()

    if scope in ["ground_up", "foundation", "remodel"]:
        contingency += 0.03

    if timeline_months and timeline_months < 6:
        contingency += 0.03

    if "luxury" in materials_text or "premium" in materials_text or "high end" in materials_text:
        contingency += 0.02

    if any(x in description_text for x in ["slope", "steep", "hillside", "limited access", "remote"]):
        contingency += 0.04

    return min(contingency, 0.18)


def pricing_project_type(project, description):
    """Use the project type before searching free text. Never classify by auto-filled risk notes."""
    def category(text):
        text = " ".join((text or "").lower().replace("_", " ").replace("-", " ").split())
        # Keep multifamily and mixed-use in the estimator's existing commercial group.
        if re.search(r"\b(multi ?family|apartments?|mixed use)\b", text):
            return "commercial"
        if re.search(r"\b(remodel|renovation|addition|tenant improvement)\b", text):
            return "remodel"
        if re.search(r"\b(residential|residence|houses?|single family|sfr|duplex|adu|dwelling|home)\b", text):
            return "residential"
        if re.search(r"\b(industrial|warehouse|manufacturing plant|factory)\b", text):
            return "industrial"
        if re.search(r"\b(commercial|office|retail|store|restaurant)\b", text):
            return "commercial"
        return None

    explicit = category(project)
    if explicit:
        return explicit
    # Keep the full notes available for site adjustments and the bid summary.
    plain = re.sub(r"(?im)^[ \t]*(?:complexity|risks?)[ \t]*:.*$", "", description or "")
    plain = re.sub(r"\bfactory(?:\s*/\s*site|[- ]built)\b|\bcomplexity\b", "", plain, flags=re.I)
    return category(plain) or detect_project_type(project, plain)

def optional_budget(raw):
    """Preserve the difference between a blank field, a typed zero and invalid input."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool) or not isinstance(raw, (str, float, int)):
        raise ValueError("Invalid budget")
    text = str(raw).strip()
    if re.fullmatch(r"\$?\s*(?:0+(?:\.0+)?|\.0+)(?:\s*[kmb])?", text, re.I):
        return 0
    if "-" in text or "(" in text or ")" in text:
        raise ValueError("Check budget sign")
    amount = parse_budget(text)
    if not amount or not math.isfinite(amount) or amount <= 0:
        raise ValueError("Invalid budget")
    return amount


def estimate_inputs(data):
    """Reject a missing basis before a legacy size parser can substitute its sample size."""
    value = data.get("size")
    raw = str(value or "").strip()
    if (not isinstance(value, (str, int, float)) or not re.search(r"[1-9]", raw)
            or raw.startswith(("-", "−")) or len(raw) > 160):
        raise ValueError("Enter a positive project size or measured dimensions before pricing.")
    try:
        sqft = parse_size(raw)
        if not sqft or not math.isfinite(sqft) or sqft <= 0 or not math.isfinite(sqft * 10000):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Check the project size and units.") from None
    try:
        budget = optional_budget(data.get("budget"))
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Check the client budget. Enter an amount or leave it blank.") from None
    return sqft, budget, price_lines(data.get("takeoff", []))


def schedule_for_adjustments(text):
    # Avoid matching '2 month' inside '12 months' in older cost engines.
    return re.sub(r"(?i)\b(?:\d{2,}|\d+\.\d+)\s*months?\b", "specified duration", text)


app = Flask(__name__)
CORS(app)

# An unavailable plan directory must not take the manual cost estimator offline.
try:
    job_store.initialize()
except OSError:
    app.logger.warning("Plan storage unavailable. Check the private job directory.")

client = None
api_key = os.getenv("OPENAI_API_KEY")
if api_key:
    client = OpenAI(api_key=api_key)


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/plan-ping", methods=["GET", "POST"])
def plan_ping():
    from plan_jobs import memory_limits
    response = jsonify({"ok": True, "route": "plan-ping works", "version": JOB_VERSION,
                        **memory_limits()})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/analyze-plan", methods=["POST"])
def analyze_plan():
    try:
        if not client:
            return jsonify({"error": "OpenAI not configured"}), 500

        file = request.files.get("file")
        if not file:
            return jsonify({"error": "No file uploaded"}), 400

        result = analyze_uploaded_plan(client, file)
        if request.args.get("view") == "report":
            result = report_view(result)
        return jsonify(result)

    except Exception:
        app.logger.exception("Plan analysis failed")
        return jsonify({"error": "Plan analysis failed. Check the server log."}), 500


@app.route("/plan-jobs", methods=["POST"])
def create_plan_job_route():
    try:
        if not client:
            return jsonify({"error": "OpenAI not configured"}), 500

        file = request.files.get("file")

        if not file:
            return jsonify({"error": "No file uploaded"}), 400

        filename = getattr(file, "filename", "uploaded_plan.pdf")
        if not filename.lower().endswith(".pdf"):
            return jsonify({"error": "Choose a PDF for background analysis."}), 400

        job_id = create_plan_job(filename)

        start_plan_job(
            job_id=job_id,
            file_bytes=file.stream,
            filename=filename
        )

        return jsonify({
            "job_id": job_id,
            "status": "queued",
            "message": "Plan job created."
        }), 202

    except OSError:
        app.logger.exception("Could not save the plan upload")
        return jsonify({"error": "Plan storage is unavailable. Check free disk space and folder permissions."}), 503
    except Exception:
        app.logger.exception("Plan job creation failed")
        return jsonify({"error": "The plan job could not start. Check the server log."}), 500


@app.route("/plan-jobs/<job_id>/resume", methods=["POST"])
def resume_plan_job_route(job_id):
    if not client:
        return jsonify({"error": "OpenAI not configured"}), 500
    try:
        state = resume_plan_job(job_id)
        return jsonify({"job_id": job_id, "status": state}), 202
    except FileNotFoundError:
        return jsonify({"error": "Saved pages or the source PDF are no longer available here."}), 404
    except OSError:
        app.logger.exception("Plan storage unavailable")
        return jsonify({"error": "Could not open saved work. Check storage and retry status."}), 503


@app.route("/plan-jobs/<job_id>", methods=["GET"])
def get_plan_job_route(job_id):
    # Existing integrations get the complete evidence archive by default.
    try:
        job = get_plan_job(job_id, view=request.args.get("view", "full"))
        if not job:
            response = jsonify({"error": "This server cannot find that plan job.", "code": "job_missing"})
            response.status_code = 404
        else:
            response = jsonify(job)
    except (OSError, ValueError):
        app.logger.exception("Could not read shared plan job")
        response = jsonify({"error": "Plan storage is temporarily unavailable."})
        response.status_code = 503
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/analyze", methods=["POST"])
def analyze():
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Send project details as JSON."}), 400
        for field in ("project", "scope", "city", "description", "materials", "timeline"):
            if not isinstance(data.get(field, ""), str):
                return jsonify({"error": "Check the " + field + " field."}), 400

        project = data.get("project", "")
        scope_input = data.get("scope", "")
        materials = data.get("materials", "")
        timeline_raw = data.get("timeline", "")
        city = data.get("city", "")
        description = data.get("description", "")

        # -----------------------------
        # PARSING
        # -----------------------------
        try:
            size_sqft, budget, takeoff = estimate_inputs(data)
        except ValueError as err:
            return jsonify({"error": str(err)}), 400
        timeline_months = extract_timeline_months(timeline_raw)

        # -----------------------------
        # SCOPE (CLEAN + SAFE)
        # -----------------------------
        scope = normalize_scope(scope_input)
        scope = str(scope).lower().strip()

        if not scope or scope == "ground_up":
            if scope_input and scope_input.strip():
                text = scope_input.lower()

                if "fram" in text:
                    scope = "framing"
                elif "elect" in text:
                    scope = "electrical"
                elif "plumb" in text:
                    scope = "plumbing"
                elif "hvac" in text:
                    scope = "hvac"
                elif "roof" in text:
                    scope = "roofing"
                elif "found" in text:
                    scope = "foundation"
                elif "interior" in text:
                    scope = "interior"
                elif "remodel" in text:
                    scope = "remodel"

        # -----------------------------
        # PROJECT TYPE
        # -----------------------------
        project_type = (pricing_project_type(project, description)
                        if scope == "ground_up" else f"{scope}_project")

        # -----------------------------
        # BASE COST
        # -----------------------------
        if scope == "ground_up":
            low, high = cost_per_sqft.get(project_type, (200, 400))
            base_cost_per_sqft = (low + high) / 2
        else:
            base_cost_per_sqft = apply_scope_cost(None, scope, city, size_sqft)
            low = base_cost_per_sqft * 0.8
            high = base_cost_per_sqft * 1.2

        base_cost = base_cost_per_sqft * size_sqft

        # -----------------------------
        # ADJUSTMENTS
        # -----------------------------
        material_factor, labor_factor, timeline_factor, site_factor = adjustments(
            materials=materials,
            city=city,
            timeline=schedule_for_adjustments(timeline_raw),
            description=description
        )

        total_cost = base_cost * material_factor * labor_factor * timeline_factor * site_factor

        contingency_factor = estimate_contingency(
            scope=scope,
            timeline_months=timeline_months,
            materials=materials,
            description=description
        )

        adjusted = total_cost
        contingency = adjusted * contingency_factor
        total_cost = adjusted + contingency

        # -----------------------------
        # COST STABILITY LIMITS
        # -----------------------------
        min_cost = size_sqft * 8
        total_cost = max(total_cost, min_cost)

        max_cost = size_sqft * 600
        total_cost = min(total_cost, max_cost)
        bounded = total_cost

        # -----------------------------
        # ROOM BREAKDOWN
        # -----------------------------
        rooms = []
        if data.get("rooms") is not None:
            rooms = data.get("rooms")
            if not isinstance(rooms, list):
                return jsonify({"error": "Supply rooms as a list."}), 400
            for room in rooms:
                if not isinstance(room, dict) or not isinstance(room.get("type"), str):
                    return jsonify({"error": "Check the room type."}), 400
                for value in (room.get("count", 1), room.get("avg_size", 150)):
                    if type(value) not in (float, int) or not 0 <= value <= 1e9:
                        return jsonify({"error": "Check room quantities and sizes."}), 400

        room_breakdown, room_total = estimate_rooms(rooms, 1.0)

        if room_total > 0:
            total_cost = (total_cost * 0.7) + (room_total * 0.3)

        # -----------------------------
        # COST SPLITS
        # -----------------------------
        material_cost = total_cost * 0.45
        labor_cost = total_cost * 0.55
        model = {
            "base": base_cost,
            "factors": {"material": material_factor, "location": labor_factor,
                        "timeline": timeline_factor, "site": site_factor},
            "adjusted": adjusted, "contingency": contingency,
            "limit_delta": bounded - (adjusted + contingency), "room_delta": total_cost - bounded,
            "modeled_cost": total_cost,
        }
        # Extra rows are explicit all-in direct costs. Comparisons do not affect the bid.
        total_cost += takeoff["extra"]

        # -----------------------------
        # BIDS
        # -----------------------------
        recommended_bid = total_cost * 1.25
        aggressive_bid = total_cost * 1.18
        min_bid = total_cost * 1.10

        # -----------------------------
        # FINANCIALS
        # -----------------------------
        budget_gap = budget - total_cost if budget is not None else None
        budget_ratio = budget / total_cost if budget is not None and total_cost else None
        budget_status = "not_provided" if budget is None else ("zero" if budget == 0 else "provided")

        min_profit = min_bid - total_cost
        expected_profit = recommended_bid - total_cost
        bid_options = [
            {"label": label, "bid": price, "profit": price - total_cost,
             "margin": 100 * (price - total_cost) / price}
            for label, price in (("Minimum", min_bid), ("Aggressive", aggressive_bid), ("Recommended", recommended_bid))
        ]
        max_profit = max(option["profit"] for option in bid_options)
        margin_percent = (expected_profit / recommended_bid * 100) if recommended_bid else 0

        # -----------------------------
        # DECISION ENGINE
        # -----------------------------
        if budget_status != "provided":
            # Financial scores stay pending. The full scope review runs for every project.
            lead = risk = deal = None
            decision_label, decision_color = "NEEDS BUDGET", "yellow"
            decision_reason = (
                "No client budget was entered." if budget is None
                else "The client budget was entered as $0. Confirm that amount."
            )
            flags = [decision_reason]
        else:
            lead = lead_score(size_sqft, budget, total_cost)
            decision_label, decision_reason = decision(total_cost, budget)
            decision_color = get_decision_color(decision_label)

            risk = risk_score(
                budget=budget,
                cost=total_cost,
                timeline_months=timeline_months,
                materials=materials,
                description=description
            )

            deal = deal_score(
                budget=budget,
                cost=total_cost,
                risk=risk,
                margin=margin_percent
            )

            flags = build_flags(
                budget=budget,
                cost=total_cost,
                timeline_months=timeline_months,
                materials=materials,
                description=description,
                size=size_sqft
            )

        result = {
            "model": model, "takeoff": takeoff, "bid_options": bid_options,
            "budget_to_bid": budget - recommended_bid if budget is not None else None,
            "project_type": project_type,
            "scope": scope,
            "size_sqft": size_sqft,
            "base_cost_per_sqft": base_cost_per_sqft,
            "budget": budget,
            "budget_status": budget_status,
            "timeline_months": timeline_months,
            "total_cost": total_cost,
            "contingency_percent": round(contingency_factor * 100, 1),
            "material_cost": material_cost,
            "labor_cost": labor_cost,
            "recommended_bid": recommended_bid,
            "aggressive_bid": aggressive_bid,
            "min_bid": min_bid,
            "budget_gap": budget_gap,
            "budget_ratio": budget_ratio,
            "lead_score": lead,
            "decision": decision_label,
            "decision_reason": decision_reason,
            "decision_color": decision_color,
            "risk_score": risk,
            "deal_score": deal,
            "rooms": room_breakdown,
            "profit": {
                "min_profit": min_profit,
                "expected_profit": expected_profit,
                "max_profit": max_profit,
                "margin_percent": margin_percent
            },
            "flags": flags or []
        }
        reviews = data.get("review_notes")
        notes = [" ".join(x.split())[:240] for x in reviews[:20] if isinstance(x, str) and x.strip()] if isinstance(reviews, list) else []
        analysis = build_review(client, result, {
            "materials": materials, "description": description, "city": city,
            "review_notes": notes, "partial": data.get("partial") is True,
        })
        return jsonify({"analysis": analysis, "data": result})

    except Exception:
        app.logger.exception("Estimate failed")
        return jsonify({"error": "Could not calculate the estimate. Check the server log."}), 500


if __name__ == "__main__":
    app.run()
