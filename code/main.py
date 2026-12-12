#!/usr/bin/env python3
"""Deterministic evidence-based campaign allocator for the Orchestrate challenge."""

import csv
import json
import math
import re
import sqlite3
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "dataset"
OUTPUT = ROOT / "output.csv"

DB_FILES = {
    "scopes": DATA / "case_scopes.sqlite",
    "limits": DATA / "ad_limits.sqlite",
    "ads": DATA / "ads.sqlite",
    "deliveries": DATA / "delivery_report.sqlite",
    "outcomes": DATA / "outcome_reports.sqlite",
    "secondary": DATA / "secondary_reports.sqlite",
    "tests": DATA / "ab_tests.sqlite",
    "segments": DATA / "video_segment_metrics.sqlite",
}

OUTPUT_FIELDS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def query(db_name, sql, params=()):
    with sqlite3.connect(DB_FILES[db_name]) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql, params)]


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def latest_report(records, cutoff):
    usable = [row for row in records if row["reported_on"] <= cutoff]
    if not usable:
        return None
    return sorted(usable, key=lambda row: row["reported_on"])[-1]


def delivery_outcome(delivery_id, event, cutoff):
    records = query(
        "outcomes",
        "SELECT * FROM outcome_reports WHERE delivery_id=? AND event=?",
        (delivery_id, event),
    )
    report = latest_report(records, cutoff)
    if not report:
        return {"status": "unavailable", "count": None, "report_id": None}
    if report["count"] is None:
        return {"status": "pending", "count": None, "report_id": report["report_id"]}
    settles = report["settles_on"]
    status = "confirmed" if settles is None or settles <= cutoff else "partial_window"
    return {"status": status, "count": report["count"], "report_id": report["report_id"]}


def delivery_secondary(delivery_id, metric, cutoff, limit):
    records = query(
        "secondary",
        "SELECT * FROM secondary_reports WHERE delivery_id=? AND metric=?",
        (delivery_id, metric),
    )
    report = latest_report(records, cutoff)
    if not report:
        return {"status": "unavailable", "value": None, "numerator": None,
                "denominator": None, "meets_limit": None, "report_id": None}
    if report["numerator"] is None or report["denominator"] in (None, 0):
        status = "pending"
        return {"status": status, "value": None, "numerator": None,
                "denominator": report["denominator"], "meets_limit": None,
                "report_id": report["report_id"]}
    settles = report["settles_on"]
    status = "confirmed" if settles is None or settles <= cutoff else "partial_window"
    value = report["numerator"] * 100.0 / report["denominator"]
    return {
        "status": status,
        "value": round(value, 2),
        "numerator": report["numerator"],
        "denominator": report["denominator"],
        "meets_limit": value <= float(limit),
        "report_id": report["report_id"],
    }


def scope_cap(scope_id, cutoff):
    rows = query("scopes", "SELECT * FROM case_scopes WHERE scope_id=?", (scope_id,))
    if not rows:
        return 0.0
    return float(rows[0]["max_spend_usd"] or 0)


def ad_limit(ad_id, scope_id, cutoff):
    rows = query(
        "limits",
        "SELECT * FROM ad_limits WHERE ad_id=? AND scope_id=?",
        (ad_id, scope_id),
    )
    usable = [row for row in rows if row["effective_on"] <= cutoff and row["reported_on"] <= cutoff]
    if not usable:
        return None
    row = sorted(usable, key=lambda item: item["effective_on"])[-1]
    if row["max_spend_usd"] is not None:
        return float(row["max_spend_usd"])
    return None


def parse_ad_contributions(question):
    result = {}
    for match in re.finditer(r"\$(\d+(?:\.\d+)?)\s+[^.\n]*\b(ad_\d+)\b|\b(ad_\d+)\b[^.\n]*\$(\d+(?:\.\d+)?)", question, re.I):
        if match.group(1):
            result[match.group(2)] = float(match.group(1))
        else:
            result[match.group(3)] = float(match.group(4))
    return result


def parse_incentive(question):
    match = re.search(r"incentive(?:\s+in\s+this\s+request)?(?:\s+of)?\s*\$?(\d+(?:\.\d+)?)", question, re.I)
    if match:
        return float(match.group(1))
    return 0.0


def parse_limit_contributions(ad_id, scope_id, cutoff):
    rows = query(
        "limits",
        "SELECT * FROM ad_limits WHERE ad_id=? AND scope_id=?",
        (ad_id, scope_id),
    )
    usable = [
        row for row in rows
        if row["effective_on"] <= cutoff
        and row["reported_on"] <= cutoff
        and row["reason"]
    ]
    if not usable:
        return None
    row = sorted(usable, key=lambda item: item["effective_on"])[-1]
    match = re.search(r"Contribution(?: is)?\s+\$(\d+(?:\.\d+)?)", row["reason"], re.I)
    if match:
        return float(match.group(1))
    match = re.search(r"contribution per qualifying (?:unit|order)[^$]*\$(\d+(?:\.\d+)?)", row["reason"], re.I)
    if match:
        return float(match.group(1))
    return None


def build_candidates(request):
    campaign_id = request["campaign_id"]
    case_id = request["case_id"]
    cutoff = request["as_of"]
    success_event = request["success_event"]
    secondary = request["secondary_metric"]
    limit = float(request["secondary_limit_pct"] or 0)

    scopes = [
        row for row in query("scopes", "SELECT * FROM case_scopes WHERE case_id=?", (case_id,))
        if row["eligible"] == 1
    ]
    scope_ids = {row["scope_id"]: row for row in scopes}
    deliveries = []
    for scope_id in scope_ids:
        deliveries.extend(query(
            "deliveries",
            "SELECT * FROM delivery_report WHERE scope_id=? AND delivery_date<=?",
            (scope_id, cutoff),
        ))

    candidates = []
    for delivery in deliveries:
        ad_rows = query("ads", "SELECT * FROM ads WHERE ad_id=? AND campaign_id=? AND ad_source='campaign'",
                        (delivery["ad_id"], campaign_id))
        if not ad_rows:
            continue
        outcome = delivery_outcome(delivery["delivery_id"], success_event, cutoff)
        secondary_result = delivery_secondary(delivery["delivery_id"], secondary, cutoff, limit)
        spend = float(delivery["spend_usd"])
        count = outcome["count"]
        cpo = round(spend / count, 2) if count not in (None, 0) else None
        candidates.append({
            "ad_id": delivery["ad_id"],
            "scope_id": delivery["scope_id"],
            "delivery_id": delivery["delivery_id"],
            "spend": spend,
            "count": count,
            "outcome_status": outcome["status"],
            "outcome_report_id": outcome["report_id"],
            "cpo": cpo,
            "secondary": secondary_result,
            "ad": ad_rows[0],
        })
    return scopes, candidates


def allocation_plan(request, scopes, candidates):
    budget = float(request["budget_usd"])
    objective = request["objective"]
    question = request["question"]
    remaining = budget
    allocations = []

    threshold_match = re.search(r"at least (\d+) confirmed outcomes", question, re.I)
    confirmed_threshold = int(threshold_match.group(1)) if threshold_match else None

    usable = []
    for candidate in candidates:
        secondary = candidate["secondary"]
        if secondary["status"] != "confirmed" or not secondary["meets_limit"]:
            continue
        if candidate["count"] is None:
            continue
        if confirmed_threshold and candidate["outcome_status"] != "confirmed":
            continue
        if confirmed_threshold and candidate["count"] < confirmed_threshold:
            continue
        usable.append(candidate)

    block_match = re.search(r"\$(\d+(?:\.\d+)?)\s+block", question)
    reservation_match = re.search(r"reservations?\s+are\s+full-budget alternatives", question, re.I)

    if objective == "net_value":
        contributions = parse_ad_contributions(question)
        incentive = parse_incentive(question)
        if request.get("incentive_cost_usd"):
            try:
                incentive = float(request["incentive_cost_usd"])
            except (TypeError, ValueError):
                pass
        ranked = []
        for candidate in usable:
            contribution = contributions.get(candidate["ad_id"])
            if contribution is None:
                contribution = parse_limit_contributions(
                    candidate["ad_id"], candidate["scope_id"], request["as_of"]
                )
            if contribution is None:
                continue
            if block_match:
                reservation = float(block_match.group(1))
            elif reservation_match:
                reservation = budget
            else:
                reservation = budget
            projected = math.floor(reservation / candidate["spend"] * candidate["count"]) if candidate["spend"] else 0
            net_value = projected * (contribution - incentive) - reservation
            ranked.append((net_value, candidate, projected, reservation))
        ranked.sort(key=lambda item: item[0], reverse=True)
        if ranked and ranked[0][0] > 0:
            net_value, candidate, projected, reservation = ranked[0]
            allocations.append({
                "ad_variant_id": candidate["ad_id"],
                "scope": {"scope_id": candidate["scope_id"]},
                "allocation_usd": int(reservation) if reservation.is_integer() else round(reservation, 2),
                "_projected_count": projected,
            })
            remaining = budget - reservation
        return allocations, max(0.0, remaining)

    if objective == "max_confirmed_outcomes":
        ranked = sorted(usable, key=lambda item: item["count"], reverse=True)
        if ranked:
            candidate = ranked[0]
            block = float(block_match.group(1)) if block_match else scope_cap(candidate["scope_id"], request["as_of"])
            block = min(block, budget)
            ad_max = ad_limit(candidate["ad_id"], candidate["scope_id"], request["as_of"])
            if ad_max is not None:
                block = min(block, ad_max)
            if block > 0:
                allocations.append({
                    "ad_variant_id": candidate["ad_id"],
                    "scope": {"scope_id": candidate["scope_id"]},
                    "allocation_usd": int(block) if block.is_integer() else round(block, 2),
                })
                remaining -= block
        return allocations, max(0.0, remaining)

    ranked = sorted(
        usable,
        key=lambda item: item["cpo"] if item["cpo"] is not None else float("inf"),
    )
    for candidate in ranked:
        if remaining <= 0:
            break
        scope_max = scope_cap(candidate["scope_id"], request["as_of"])
        ad_max = ad_limit(candidate["ad_id"], candidate["scope_id"], request["as_of"])
        cap = min(x for x in [
            scope_max if scope_max > 0 else remaining,
            ad_max if ad_max is not None else remaining,
            remaining,
        ])
        if cap <= 0:
            continue
        amount = cap
        allocations.append({
            "ad_variant_id": candidate["ad_id"],
            "scope": {"scope_id": candidate["scope_id"]},
            "allocation_usd": int(amount) if float(amount).is_integer() else round(amount, 2),
        })
        remaining -= amount
    return allocations, max(0.0, round(remaining, 2))


def decision_metrics(request, candidates, allocations):
    limit = float(request["secondary_limit_pct"] or 0)
    funded = {(item["ad_variant_id"], item["scope"]["scope_id"]) for item in allocations}
    rows = []
    for candidate in candidates:
        key = (candidate["ad_id"], candidate["scope_id"])
        if key not in funded and candidate["outcome_status"] not in ("confirmed", "partial_window"):
            continue
        primary = {
            "name": request["objective"] if request["objective"] == "max_confirmed_outcomes" else "cost_per_outcome",
            "value": candidate["count"] if request["objective"] == "max_confirmed_outcomes"
                     else candidate["cpo"],
            "unit": "count" if request["objective"] == "max_confirmed_outcomes" else "USD",
            "status": candidate["outcome_status"],
        }
        secondary = candidate["secondary"]
        rows.append({
            "ad_variant_id": candidate["ad_id"],
            "scope": {"scope_id": candidate["scope_id"]},
            "spend_usd": candidate["spend"],
            "qualifying_outcomes": candidate["count"],
            "primary": primary,
            "secondary": {
                "name": request["secondary_metric"],
                "value": secondary["value"],
                "unit": "percent",
                "status": secondary["status"],
                "operator": "<=",
                "limit": limit,
                "meets_limit": secondary["meets_limit"],
            },
        })
    return rows


def comparison_records(request, candidates):
    cutoff = request["as_of"]
    delivery_ids = {candidate["delivery_id"] for candidate in candidates}
    ab_rows = []
    for delivery_id in delivery_ids:
        ab_rows.extend(query(
            "tests",
            "SELECT * FROM ab_tests WHERE delivery_id=? AND reported_on<=?",
            (delivery_id, cutoff),
        ))
    comparisons = []
    seen = set()
    for row in ab_rows:
        comparison_id = row["comparison_id"]
        if comparison_id in seen:
            continue
        seen.add(comparison_id)
        arms = query("tests", "SELECT * FROM ab_tests WHERE comparison_id=?", (comparison_id,))
        arm_ids = list(dict.fromkeys(arm["arm_id"] for arm in arms))
        varied = list(dict.fromkeys(arm["changed_element"] for arm in arms if arm["changed_element"]))
        held_fixed = list(dict.fromkeys(arm["held_fixed"] for arm in arms if arm["held_fixed"]))
        comparisons.append({
            "status": "analyzed",
            "comparison_id": comparison_id,
            "arms": arm_ids,
            "varied": varied[:3],
            "held_fixed": held_fixed[:3],
            "finding": "The recorded arms are usable only with their linked deliveries and settled outcome/secondary reports; compare arm-level primary and secondary results before extending the winning approach.",
        })

    question = request["question"].lower()
    wants_test = any(term in question for term in [
        "test", "a/b", "creative edit", "what should happen", "revise",
        "new creative", "follow-up", "try",
    ])
    if wants_test:
        comparisons.append({
            "status": "proposed",
            "comparison_id": None,
            "arms": ["current creative", "revised creative"],
            "varied": ["one creative element identified by the campaign brief and creative evidence"],
            "held_fixed": ["audience", "placement", "offer", "spend"],
            "decision_rule": (
                f"Switch only if the revised arm improves {request['objective']} "
                f"and {request['secondary_metric']} remains at or below "
                f"{request['secondary_limit_pct']}% after both arms settle."
            ),
        })
    return comparisons


def creative_recommendations(request, candidates):
    question = request["question"].lower()
    wants_creative = any(term in question for term in [
        "creative", "edit", "opening", "opening line", "caption", "framing",
        "visible", "keep", "test", "video", "image",
    ])
    if not wants_creative:
        return []

    cutoff = request["as_of"]
    recommendations = []
    for candidate in candidates:
        ab_rows = query(
            "tests",
            "SELECT * FROM ab_tests WHERE delivery_id=? AND reported_on<=?",
            (candidate["delivery_id"], cutoff),
        )
        if ab_rows:
            row = ab_rows[0]
            recommendations.append({
                "ad_variant_id": candidate["ad_id"],
                "element": "recorded creative element",
                "proposed_change": row["changed_element"],
                "reference": "linked completed comparison",
                "reason": "Use the comparison result and secondary limit before repeating or changing this creative.",
                "source_id": row["comparison_id"],
            })
            break

    segment_rows = []
    for candidate in candidates:
        segment_rows.extend(query(
            "segments",
            "SELECT * FROM video_segment_metrics WHERE delivery_id=? AND reported_on<=?",
            (candidate["delivery_id"], cutoff),
        ))
    if segment_rows:
        segment = max(segment_rows, key=lambda row: row["cta_clicks"] if row["cta_clicks"] is not None else 0)
        start = segment["segment_start_ms"] / 1000
        end = segment["segment_end_ms"] / 1000
        recommendations.append({
            "ad_variant_id": candidates[0]["ad_id"] if candidates else None,
            "element": "video opening",
            "proposed_change": "Test a cut that opens with the strongest demonstrated product or CTA segment.",
            "reference": f"{start:.2f}–{end:.2f} seconds",
            "reason": "The segment engagement evidence identifies a stronger playback window to test.",
            "source_id": segment["segment_report_id"],
        })

    if not recommendations and candidates:
        candidate = candidates[0]
        recommendations.append({
            "ad_variant_id": candidate["ad_id"],
            "element": "headline, copy, image or video",
            "proposed_change": "Keep the supplied creative visible; make only one isolated change in a follow-up test.",
            "reference": "campaign creative record",
            "reason": "The request does not provide settled evidence for crediting a more specific creative element.",
            "source_id": candidate["ad_id"],
        })
    return recommendations


def evidence_refs(request, candidates, scopes, allocations, comparisons, recommendations):
    refs = [{
        "source_id": request["case_id"],
        "detail": f"${request['budget_usd']} budget; cutoff {request['as_of']}; "
                  f"{request['secondary_metric']} limit {request['secondary_limit_pct']}%.",
    }]
    campaign_brief = DATA / "campaign_briefs"
    for path in campaign_brief.glob("*.md"):
        text = path.read_text(encoding="utf-8")
        if f"`{request['campaign_id']}`" in text:
            refs.append({"source_id": path.stem, "detail": "Campaign goal, qualifying outcome, and budget context."})
            break
    for scope in scopes:
        refs.append({
            "source_id": scope["scope_id"],
            "detail": f"Eligible scope; country={scope['country']}, region={scope['region'] or 'all'}, "
                      f"audience={scope['audience']}, cap=${scope['max_spend_usd'] or 0}.",
        })
    for candidate in candidates:
        if candidate["outcome_report_id"]:
            refs.append({
                "source_id": candidate["outcome_report_id"],
                "detail": f"{candidate['ad_id']} / {candidate['scope_id']} outcome count "
                          f"{candidate['count']} ({candidate['outcome_status']}).",
            })
        secondary = candidate["secondary"]
        if secondary["report_id"]:
            refs.append({
                "source_id": secondary["report_id"],
                "detail": f"{candidate['ad_id']} / {candidate['scope_id']} {request['secondary_metric']} "
                          f"{secondary['numerator']} of {secondary['denominator']} "
                          f"({secondary['value']}%, {secondary['status']}).",
            })
        limit_row = ad_limit(candidate["ad_id"], candidate["scope_id"], request["as_of"])
        if limit_row is not None:
            refs.append({
                "source_id": f"ad-limit_{candidate['ad_id']}_{candidate['scope_id']}",
                "detail": f"Ad/scope spend limit ${limit_row}.",
            })
        refs.append({
            "source_id": candidate["delivery_id"],
            "detail": f"{candidate['ad_id']} ran in {candidate['scope_id']}; ${candidate['spend']} spend.",
        })
    for item in comparisons:
        if item["comparison_id"]:
            refs.append({
                "source_id": item["comparison_id"],
                "detail": "Completed comparison; arm assignment and varied/held-fixed fields.",
            })
    for item in recommendations:
        if item.get("source_id"):
            refs.append({
                "source_id": item["source_id"],
                "detail": f"Creative evidence for {item['element']}: {item['reference']}.",
            })
    return refs


def rationale(request, allocations, remaining):
    if allocations:
        funded = ", ".join(
            f"{item['ad_variant_id']} in {item['scope']['scope_id']} for ${item['allocation_usd']}"
            for item in allocations
        )
        plan = f"Fund {funded}"
    else:
        plan = "Leave the requested budget unallocated"
    return (f"{plan}; ${remaining:.2f} remains unallocated, subject to settled evidence and to "
            f"the {request['secondary_limit_pct']}% {request['secondary_metric']} ceiling.")


def process_request(request):
    scopes, candidates = build_candidates(request)
    allocations, remaining = allocation_plan(request, scopes, candidates)
    allocations_output = [
        {key: value for key, value in item.items() if not key.startswith("_")}
        for item in allocations
    ]
    metrics = decision_metrics(request, candidates, allocations_output)
    comparisons = comparison_records(request, candidates)
    creative = creative_recommendations(request, candidates)
    refs = evidence_refs(request, candidates, scopes, allocations_output, comparisons, creative)
    return {
        "case_id": request["case_id"],
        "allocations_json": compact(allocations_output),
        "unallocated_budget_usd": int(remaining) if float(remaining).is_integer() else round(remaining, 2),
        "decision_metrics_json": compact(metrics),
        "creative_recommendations_json": compact(creative),
        "comparisons_json": compact(comparisons),
        "evidence_refs_json": compact(refs),
        "rationale": rationale(request, allocations_output, remaining),
    }


def main():
    with (DATA / "marketing_requests.csv").open("r", encoding="utf-8", newline="") as handle:
        requests = list(csv.DictReader(handle))
    trace_dir = ROOT / "code" / "traces"
    trace_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for request in requests:
        row = process_request(request)
        rows.append(row)
        with (trace_dir / f"{row['case_id']}.json").open("w", encoding="utf-8") as handle:
            json.dump({
                "case_id": row["case_id"],
                "retrieved": {"brief": request["campaign_id"], "as_of": request["as_of"]},
                "allocation": json.loads(row["allocations_json"]),
                "decision_metrics": json.loads(row["decision_metrics_json"]),
                "comparisons": json.loads(row["comparisons_json"]),
                "evidence_refs": json.loads(row["evidence_refs_json"]),
            }, handle, ensure_ascii=False, sort_keys=True)

    with OUTPUT.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=OUTPUT_FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {len(rows)} plans to {OUTPUT}")


if __name__ == "__main__":
    main()