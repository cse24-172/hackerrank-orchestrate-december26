#!/usr/bin/env python3
"""Deterministic evaluator for the complete scored campaign run."""

import csv
import json
import sqlite3
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "dataset"
OUTPUT = ROOT / "output.csv"
REPORT = ROOT / "code" / "evaluation" / "evaluation.md"

JSON_FIELDS = [
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
]


def rows(db, sql, params=()):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql, params)]


def evaluate():
    with (DATA / "marketing_requests.csv").open("r", encoding="utf-8", newline="") as handle:
        requests = {row["case_id"]: row for row in csv.DictReader(handle)}
    with OUTPUT.open("r", encoding="utf-8", newline="") as handle:
        plans = list(csv.DictReader(handle))

    verdicts = []
    counts = {"PASS": 0, "FAIL": 0}
    plans_by_id = {row["case_id"]: row for row in plans}

    for case_id, request in requests.items():
        issues = []
        plan = plans_by_id.get(case_id)
        if plan is None:
            issues.append("missing allocation record")
        else:
            for field in JSON_FIELDS:
                try:
                    value = json.loads(plan[field])
                    if not isinstance(value, list):
                        issues.append(f"{field} is not a JSON array")
                except Exception as exc:
                    issues.append(f"{field} invalid JSON: {exc}")

            if plan["case_id"] != case_id:
                issues.append("case_id mismatch")

            try:
                unallocated = float(plan["unallocated_budget_usd"])
            except Exception:
                unallocated = -1
                issues.append("unallocated_budget_usd is not numeric")

            allocations = json.loads(plan["allocations_json"]) if plan["allocations_json"] else []
            allocation_sum = sum(float(item["allocation_usd"]) for item in allocations)
            budget = float(request["budget_usd"])
            if abs((allocation_sum + unallocated) - budget) > 0.011:
                issues.append(
                    f"budget reconciliation failed: {allocation_sum + unallocated:.2f} != {budget:.2f}"
                )
            if unallocated < -0.001:
                issues.append("negative unallocated budget")

            eligible_scopes = {
                row["scope_id"]: row
                for row in rows(
                    DATA / "case_scopes.sqlite",
                    "SELECT * FROM case_scopes WHERE case_id=? AND eligible=1",
                    (case_id,),
                )
            }
            scoped_ads = set()
            for item in allocations:
                scope_id = item["scope"]["scope_id"]
                if scope_id not in eligible_scopes:
                    issues.append(f"ineligible scope {scope_id}")
                    continue
                scope = eligible_scopes[scope_id]
                amount = float(item["allocation_usd"])
                scope_cap = float(scope["max_spend_usd"] or 0)
                if scope_cap > 0 and amount > scope_cap + 0.011:
                    issues.append(f"allocation exceeds scope cap for {scope_id}")

                ad_id = item["ad_variant_id"]
                ads = rows(
                    DATA / "ads.sqlite",
                    "SELECT ad_id,campaign_id,ad_source FROM ads WHERE ad_id=?",
                    (ad_id,),
                )
                if not ads:
                    issues.append(f"unknown ad {ad_id}")
                else:
                    ad = ads[0]
                    if ad["ad_source"] != "campaign":
                        issues.append(f"peer ad funded: {ad_id}")
                    if ad["campaign_id"] != request["campaign_id"]:
                        issues.append(f"ad campaign mismatch: {ad_id}")

                limits = rows(
                    DATA / "ad_limits.sqlite",
                    "SELECT max_spend_usd,effective_on,reported_on FROM ad_limits "
                    "WHERE ad_id=? AND scope_id=?",
                    (ad_id, scope_id),
                )
                usable = [
                    row for row in limits
                    if row["effective_on"] <= request["as_of"]
                    and row["reported_on"] <= request["as_of"]
                ]
                if usable:
                    latest = sorted(usable, key=lambda row: row["effective_on"])[-1]
                    if latest["max_spend_usd"] is not None:
                        if amount > float(latest["max_spend_usd"]) + 0.011:
                            issues.append(f"allocation exceeds ad limit for {ad_id}/{scope_id}")

            try:
                evidence = json.loads(plan["evidence_refs_json"])
                source_ids = {str(item["source_id"]) for item in evidence if "source_id" in item}
                if not evidence:
                    issues.append("missing evidence_refs")
            except Exception:
                issues.append("unreadable evidence refs")

        verdict = "PASS" if not issues else "FAIL"
        counts[verdict] += 1
        reason = "; ".join(issues) if issues else "Valid JSON, case coverage, budget reconciliation, eligible scope/ad, and evidence structure."
        verdicts.append((case_id, verdict, reason))

    if len(plans) != len(requests):
        extra = "FAIL"
    else:
        extra = "PASS"

    REPORT.parent.mkdir(parents=True, exist_ok=True)
    with REPORT.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("# Campaign Agent Evaluation\n\n")
        handle.write(
            f"- Scored requests: **{len(requests)}**\n"
            f"- Output records: **{len(plans)}**\n"
            f"- Passed: **{counts['PASS']}**\n"
            f"- Failed: **{counts['FAIL']}**\n"
            f"- Run coverage: **{extra}**\n\n"
        )
        handle.write("| case_id | verdict | reason |\n")
        handle.write("|---|---|---|\n")
        for case_id, verdict, reason in verdicts:
            safe_reason = reason.replace("|", "\\|").replace("\n", " ")
            handle.write(f"| {case_id} | {verdict} | {safe_reason} |\n")

    print(
        f"Evaluated {len(requests)} cases: "
        f"{counts['PASS']} passed, {counts['FAIL']} failed"
    )


if __name__ == "__main__":
    evaluate()
