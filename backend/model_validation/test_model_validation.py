"""ML model validation: profile extractor + eligibility ranking, against golden data.

Fully offline: the extractor gets a stub LLM that returns None (rule-based path only)
and the eligibility agent ranks every scheme in data/seed_schemes.json.

Writes backend/model-validation-report.json (metrics, thresholds, misses, top-3 per
persona) BEFORE any assertion runs, so CI can always upload it.

Run from backend/:  pytest model_validation -v -s
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from backend.agents.eligibility import EligibilityAgent
from backend.agents.profile_extractor import ProfileExtractorAgent
from backend.models.schemas import Scheme, UserProfile

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
REPORT_PATH = BACKEND / "model-validation-report.json"

SCORED_FIELDS = (
    "age", "gender", "state", "income_annual", "occupation", "caste_category", "business_intent"
)
TOP_K = 3


class _StubLLM:
    """Stand-in for LLMService: no network, forces the deterministic extractor."""

    def generate_json(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _load(name: str) -> Any:
    return json.loads((HERE / name).read_text(encoding="utf-8"))


def _same(expected: Any, actual: Any) -> bool:
    if isinstance(expected, str) and isinstance(actual, str):
        return expected.strip().lower() == actual.strip().lower()
    return expected == actual


def _age_bounds(scheme: Scheme) -> tuple[int | None, int | None]:
    # Same precedence as EligibilityAgent: eligibility_rules first, then flat fields.
    rules = scheme.eligibility_rules
    return rules.get("min_age") or scheme.min_age, rules.get("max_age") or scheme.max_age


def _evaluate_extractor() -> dict[str, Any]:
    agent = ProfileExtractorAgent(llm_service=_StubLLM())
    per_field = {f: {"correct": 0, "total": 0} for f in SCORED_FIELDS}
    misses: list[dict[str, Any]] = []
    spurious: list[dict[str, Any]] = []

    for case in _load("golden_profiles.json"):
        profile = agent.run(case["message"])
        expected: dict[str, Any] = case["expected"]
        for field, want in expected.items():
            got = getattr(profile, field)
            per_field[field]["total"] += 1
            if _same(want, got):
                per_field[field]["correct"] += 1
            else:
                misses.append({"id": case["id"], "lang": case["lang"], "field": field,
                               "expected": want, "got": got})
        # Reported only (not scored): values extracted for fields the message never stated.
        for field in SCORED_FIELDS:
            if field not in expected and getattr(profile, field) is not None:
                spurious.append({"id": case["id"], "field": field, "got": getattr(profile, field)})

    correct = sum(v["correct"] for v in per_field.values())
    total = sum(v["total"] for v in per_field.values())

    def acc(field: str) -> float:
        v = per_field[field]
        return v["correct"] / v["total"] if v["total"] else 1.0

    return {
        "metrics": {
            "extractor_field_accuracy": correct / total,
            "extractor_age_accuracy": acc("age"),
            "extractor_state_accuracy": acc("state"),
        },
        "per_field_accuracy": {f: round(acc(f), 4) for f in SCORED_FIELDS if per_field[f]["total"]},
        "cases": len(_load("golden_profiles.json")),
        "misses": misses,
        "spurious_fields": spurious,
    }


def _evaluate_eligibility() -> dict[str, Any]:
    schemes = [Scheme(**s) for s in json.loads(
        (BACKEND / "data" / "seed_schemes.json").read_text(encoding="utf-8"))]
    agent = EligibilityAgent()
    by_id = {s.scheme_id: s for s in schemes}

    hits = 0
    precisions: list[float] = []
    personas: list[dict[str, Any]] = []
    age_violations: list[dict[str, Any]] = []

    for persona in _load("golden_eligibility.json"):
        profile = UserProfile(**persona["profile"])
        relevant = set(persona["relevant_categories"])
        ranked = agent.run(profile, schemes)
        top = ranked[:TOP_K]
        relevant_in_top = [r for r in top if relevant & set(r.category)]
        hits += bool(relevant_in_top)
        precisions.append(len(relevant_in_top) / TOP_K)

        # Safety: a "yes" must never be given when the persona's age is out of range.
        for r in ranked:
            if r.eligibility != "yes" or profile.age is None:
                continue
            lo, hi = _age_bounds(by_id[r.scheme_id])
            if (lo is not None and profile.age < lo) or (hi is not None and profile.age > hi):
                age_violations.append({"persona": persona["id"], "age": profile.age,
                                       "scheme_id": r.scheme_id, "min_age": lo, "max_age": hi,
                                       "confidence": r.confidence})

        personas.append({
            "id": persona["id"],
            "hit": bool(relevant_in_top),
            "precision_at_3": round(len(relevant_in_top) / TOP_K, 4),
            "top3": [{"scheme_id": r.scheme_id, "confidence": r.confidence,
                      "eligibility": r.eligibility, "category": r.category,
                      "relevant": bool(relevant & set(r.category))} for r in top],
        })

    n = len(personas)
    return {
        "metrics": {
            "eligibility_top3_hit_rate": hits / n,
            "eligibility_precision_at_3": sum(precisions) / n,
        },
        "personas": personas,
        "schemes_ranked": len(schemes),
        "age_violations": age_violations,
    }


@pytest.fixture(scope="module")
def results() -> dict[str, Any]:
    extractor = _evaluate_extractor()
    eligibility = _evaluate_eligibility()
    thresholds: dict[str, float] = _load("thresholds.json")
    metrics = {**extractor["metrics"], **eligibility["metrics"]}

    report = {
        "metrics": {k: round(v, 4) for k, v in metrics.items()},
        "thresholds": thresholds,
        "passed": {k: metrics[k] >= thresholds[k] for k in thresholds},
        "safety": {"age_violations": len(eligibility["age_violations"]),
                   "details": eligibility["age_violations"]},
        "extractor": {k: v for k, v in extractor.items() if k != "metrics"},
        "eligibility": {k: v for k, v in eligibility.items() if k not in ("metrics", "age_violations")},
    }
    REPORT_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\n== ML model validation ==")  # ASCII only: Windows consoles are cp1252
    for name, value in metrics.items():
        mark = "PASS" if value >= thresholds[name] else "FAIL"
        print(f"  {mark}  {name:<30} {value:.4f}  (threshold {thresholds[name]:.2f})")
    print(f"  {'PASS' if not eligibility['age_violations'] else 'FAIL'}  "
          f"{'safety_age_violations':<30} {len(eligibility['age_violations'])}  (must be 0)")
    print(f"  report: {REPORT_PATH}")
    return {"metrics": metrics, "thresholds": thresholds, "report": report}


@pytest.mark.parametrize("metric", [
    "extractor_field_accuracy",
    "extractor_age_accuracy",
    "extractor_state_accuracy",
    "eligibility_top3_hit_rate",
    "eligibility_precision_at_3",
])
def test_metric_meets_threshold(results: dict[str, Any], metric: str) -> None:
    value, threshold = results["metrics"][metric], results["thresholds"][metric]
    assert value >= threshold, f"{metric} = {value:.4f} fell below threshold {threshold:.2f}"


def test_no_yes_eligibility_outside_age_limits(results: dict[str, Any]) -> None:
    violations = results["report"]["safety"]["details"]
    assert not violations, f"'yes' given outside age limits: {violations}"


def test_every_threshold_has_a_metric(results: dict[str, Any]) -> None:
    assert set(results["thresholds"]) == set(results["metrics"])
