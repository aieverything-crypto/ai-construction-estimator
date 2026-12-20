from flask import Flask, request, jsonify, render_template
from flask_cors import CORS
from openai import OpenAI
from plan_jobs import create_plan_job, get_plan_job, report_view, start_plan_job, JOB_VERSION
import math
import re
import os

from cost_engine import (
    cost_per_sqft,
    detect_project_type,
    adjustments,
    build_cost_summary,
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
from ai_engine import build_fallback_analysis, build_ai_analysis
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


def estimate_only_summary(reason, materials, labor, contingency, minimum, aggressive,
                          recommended, profit, margin):
    return (
        f"{reason} Enter a positive budget to assess affordability and score the lead.\n\n"
        "## Cost breakdown\n"
        f"Materials  ${materials:,.0f}\nLabor  ${labor:,.0f}\n"
        f"Contingency applied  {contingency:.1%}\n\n"
        "## Bid options\n"
        f"Minimum  ${minimum:,.0f}\nAggressive  ${aggressive:,.0f}\n"
        f"Recommended  ${recommended:,.0f}\n\n"
        "## Projected profit\n"
        f"At the recommended bid, projected profit is ${profit:,.0f} "
        f"with a {margin:.1f}% margin. This assumes the estimated costs hold."
    )


app = Flask(__name__)
CORS(app)

client = None
api_key = os.getenv("OPENAI_API_KEY")
if api_key:
    client = OpenAI(api_key=api_key)


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/plan-ping", methods=["GET", "POST"])
def plan_ping():
    return jsonify({"ok": True, "route": "plan-ping works", "version": JOB_VERSION})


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
        file_bytes = file.read()

        job_id = create_plan_job(filename)

        start_plan_job(
            job_id=job_id,
            client=client,
            file_bytes=file_bytes,
            filename=filename
        )

        return jsonify({
            "job_id": job_id,
            "status": "queued",
            "message": "Plan job created."
        }), 202

    except Exception:
        app.logger.exception("Plan job creation failed")
        return jsonify({"error": "The plan job could not start. Check the server log."}), 500


@app.route("/plan-jobs/<job_id>", methods=["GET"])
def get_plan_job_route(job_id):
    # Existing integrations get the complete evidence archive by default.
    job = get_plan_job(job_id, view=request.args.get("view", "full"))
    if not job:
        response = jsonify({"error": "This plan job is unavailable. It may have expired or the server restarted."})
        response.status_code = 404
    else:
        response = jsonify(job)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/analyze", methods=["POST"])
def analyze():
    try:
        data = request.get_json(force=True) or {}

        project = data.get("project", "")
        scope_input = data.get("scope", "")
        size_raw = data.get("size", "")
        materials = data.get("materials", "")
        budget_raw = data.get("budget", "")
        timeline_raw = data.get("timeline", "")
        city = data.get("city", "")
        description = data.get("description", "")

        # -----------------------------
        # PARSING
        # -----------------------------
        size_sqft = parse_size(size_raw)
        try:
            budget = optional_budget(budget_raw)
        except (ValueError, TypeError, OverflowError):
            return jsonify({"error": "Check the client budget. Enter an amount or leave it blank."}), 400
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
            timeline=timeline_raw,
            description=description
        )

        total_cost = base_cost * material_factor * labor_factor * timeline_factor * site_factor

        contingency_factor = estimate_contingency(
            scope=scope,
            timeline_months=timeline_months,
            materials=materials,
            description=description
        )

        total_cost = total_cost * (1 + contingency_factor)

        # -----------------------------
        # COST STABILITY LIMITS
        # -----------------------------
        min_cost = size_sqft * 8
        total_cost = max(total_cost, min_cost)

        max_cost = size_sqft * 600
        total_cost = min(total_cost, max_cost)

        # -----------------------------
        # ROOM BREAKDOWN
        # -----------------------------
        rooms = []
        if isinstance(data.get("rooms"), list):
            rooms = data.get("rooms")

        room_breakdown, room_total = estimate_rooms(rooms, 1.0)

        if room_total > 0:
            total_cost = (total_cost * 0.7) + (room_total * 0.3)

        # -----------------------------
        # COST SPLITS
        # -----------------------------
        material_cost = total_cost * 0.45
        labor_cost = total_cost * 0.55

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
        max_profit = aggressive_bid - total_cost
        margin_percent = (expected_profit / recommended_bid * 100) if recommended_bid else 0

        # -----------------------------
        # DECISION ENGINE
        # -----------------------------
        if budget_status != "provided":
            # Scores and generated advice depend on the client's budget. Leave
            # them pending and keep all independent pricing outputs available.
            lead = risk = deal = None
            decision_label, decision_color = "NEEDS BUDGET", "yellow"
            decision_reason = (
                "No client budget was entered." if budget is None
                else "The client budget was entered as $0. Confirm that amount."
            )
            flags = [decision_reason]
            analysis = estimate_only_summary(
                decision_reason, material_cost, labor_cost, contingency_factor, min_bid,
                aggressive_bid, recommended_bid, expected_profit, margin_percent
            )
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

            # -----------------------------
            # SUMMARY
            # -----------------------------
            summary = build_cost_summary(
                project_type=project_type,
                size_sqft=size_sqft,
                city=city,
                low=low,
                high=high,
                base_cost=base_cost,
                total_cost=total_cost,
                material_factor=material_factor,
                labor_factor=labor_factor,
                timeline_factor=timeline_factor,
                site_factor=site_factor
            )

            # -----------------------------
            # ANALYSIS
            # -----------------------------
            analysis = build_fallback_analysis(
                project=project,
                city=city,
                project_type=project_type,
                size_sqft=size_sqft,
                total_cost=total_cost,
                timeline_months=timeline_months,
                decision_label=decision_label,
                decision_reason=decision_reason,
                expected_profit=expected_profit,
                margin_percent=margin_percent,
                risk=risk,
                deal=deal,
                flags=flags,
                contingency_percent=contingency_factor * 100,
                budget=budget,
                budget_gap=budget_gap,
                recommended_bid=recommended_bid,
                aggressive_bid=aggressive_bid,
                min_bid=min_bid
            )

            if client:
                ai_text = build_ai_analysis(
                    client=client,
                    project=project,
                    project_type=project_type,
                    size_sqft=size_sqft,
                    city=city,
                    materials=materials,
                    budget=budget,
                    timeline_months=timeline_months,
                    description=description,
                    total_cost=total_cost,
                    material_cost=material_cost,
                    labor_cost=labor_cost,
                    recommended_bid=recommended_bid,
                    aggressive_bid=aggressive_bid,
                    min_bid=min_bid,
                    budget_gap=budget_gap,
                    budget_ratio=budget_ratio,
                    lead_score_value=lead,
                    decision_label=decision_label,
                    risk=risk,
                    deal=deal,
                    expected_profit=expected_profit,
                    margin_percent=margin_percent,
                    flags=flags,
                    summary=summary
                )
                if ai_text:
                    analysis = ai_text

        return jsonify({
            "analysis": analysis,
            "data": {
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
                "flags": flags
            }
        })

    except Exception:
        app.logger.exception("Estimate failed")
        return jsonify({"error": "Could not calculate the estimate. Check the server log."}), 500


if __name__ == "__main__":
    app.run()
