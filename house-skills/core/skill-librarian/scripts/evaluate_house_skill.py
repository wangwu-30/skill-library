"""Replay production retrieval and compare captured outputs against case-specific checks."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Annotated, Literal

from audit_house_skills import audit_skill
from build_skill_catalog import build_catalog, read_tracked_repos
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, TypeAdapter
from skill_consult import resolve_skill
from skill_library_utils import (
    MAX_JSON_BYTES,
    iso_now,
    library_lock,
    locate_library_root,
    read_json,
    resolve_relative_path,
    skill_content_sha256,
    write_json,
)
from skill_mcp_server import find_reusable, rank_catalog
from skill_retrieval import SCORER_VERSION

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class Trigger(BaseModel):
    id: Text
    query: Text
    should_trigger: StrictBool
    context: str = Field(default="", max_length=8000)


class CaseEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["manual-seeded", "client-observed", "manual-reviewed", "automated"]
    payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class OutputChecks(CaseEvidence):
    contains: list[Text] = Field(default_factory=list, max_length=100)
    excludes: list[Text] = Field(default_factory=list, max_length=100)


Score = Annotated[int, Field(strict=True, ge=0, le=5)]
DIMENSIONS = {
    "intent_fit",
    "behavioral_lift",
    "technical_grounding",
    "boundary_accuracy",
    "actionability",
    "noise_control",
}


class Rating(BaseModel):
    baseline: Score
    assisted: Score
    reason: Text


class OutputReview(CaseEvidence):
    mode: Literal["manual-seeded", "manual-reviewed"]
    ratings: dict[str, Rating]
    materially_noisier: StrictBool


def artifact(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_JSON_BYTES:
        raise ValueError(f"missing, linked or oversized evidence: {path.name}")
    value = path.read_text(encoding="utf-8")
    if not value.strip():
        raise ValueError(f"empty evidence: {path.name}")
    return value


def compare_outputs(spec: Path, digest: str) -> dict:
    case = spec.parent
    evidence = (OutputReview if spec.name == "review.json" else OutputChecks).model_validate(
        read_json(spec)
    )
    row = {"case": case.name, "method": spec.stem, "mode": evidence.mode}
    if evidence.payload_sha256 != digest:
        return {**row, "status": "stale"}
    artifact(case / "input.md")
    baseline = artifact(case / "baseline.md")
    assisted = artifact(case / "skill-assisted.md")
    if isinstance(evidence, OutputReview):
        if set(evidence.ratings) != DIMENSIONS:
            raise ValueError(f"{case.name}: rate all six scorecard dimensions")
        deltas = {key: r.assisted - r.baseline for key, r in evidence.ratings.items()}
        if min(deltas.values()) < -1 or evidence.materially_noisier:
            status = "failed"
        elif baseline.strip() != assisted.strip() and sum(d >= 1 for d in deltas.values()) >= 2:
            status = "passed"
        else:
            status = "no-lift"
        return {**row, "status": status, "score_deltas": deltas}
    checks = evidence
    if not checks.contains and not checks.excludes:
        raise ValueError(f"{case.name}: supply at least one observable output check")
    failed = {}
    for arm, output in (("baseline", baseline), ("skill-assisted", assisted)):
        failed[arm] = [f"missing: {text}" for text in checks.contains if text not in output]
        failed[arm] += [f"unexpected: {text}" for text in checks.excludes if text in output]
    status = "no-lift"
    if failed["skill-assisted"]:
        status = "failed"
    elif failed["baseline"]:
        status = "passed"
    return {**row, "status": status, "failed_checks": failed}


def evaluate(root: Path, skill: Path) -> dict:
    digest = skill_content_sha256(skill)
    issues = audit_skill(skill, root, check_freshness=False)
    trigger_path = resolve_relative_path(root, f"eval/trigger/{skill.name}/validation_queries.json")
    triggers = []
    if trigger_path.exists():
        cases = TypeAdapter(list[Trigger]).validate_json(artifact(trigger_path))
        if len({case.id for case in cases}) != len(cases):
            raise ValueError("trigger case IDs must be unique")
        catalog_path = root / "catalog/skill_catalog.json"
        catalog = (
            read_json(catalog_path)
            if catalog_path.exists()
            else build_catalog(root, read_tracked_repos(root))
        )
        for case in cases:
            match = find_reusable(rank_catalog(root, catalog, case.query, case.context), root)
            selected = match[2] if match else None
            triggers.append(
                {
                    "id": case.id,
                    "expected": case.should_trigger,
                    "selected": selected.relative_to(root).as_posix() if selected else None,
                    "passed": (selected == skill) == case.should_trigger,
                }
            )
    outputs = []
    output_root = resolve_relative_path(root, f"eval/output/{skill.name}")
    for checks in sorted([*output_root.glob("*/checks.json"), *output_root.glob("*/review.json")]):
        resolve_relative_path(root, checks.relative_to(root))
        outputs.append(compare_outputs(checks, digest))
    observed = [
        row for row in outputs if row["mode"] != "manual-seeded" and row["status"] != "stale"
    ]
    if (
        issues
        or any(not row["passed"] for row in triggers)
        or any(row["status"] == "failed" for row in observed)
    ):
        status = "failed"
    elif {row["expected"] for row in triggers} == {True, False} and any(
        row["status"] == "passed" for row in observed
    ):
        status = "passed"
    else:
        status = "insufficient"
    return {
        "skill": skill.name,
        "payload_sha256": digest,
        "evaluated_at": iso_now(),
        "status": status,
        "structure_issues": issues,
        "scorer_version": SCORER_VERSION,
        "triggers": triggers,
        "outputs": outputs,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("identifier", help="House skill name or path")
    parser.add_argument(
        "--record", action="store_true", help="Save a reviewable snapshot under eval/results"
    )
    args = parser.parse_args()
    root = locate_library_root(args.root, Path(__file__))
    try:
        with library_lock(root):
            skill = resolve_skill(root, args.identifier)
            if skill is None:
                raise ValueError("unknown house skill")
            report = evaluate(root, skill)
            if args.record:
                write_json(resolve_relative_path(root, f"eval/results/{skill.name}.json"), report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["status"] == "passed" else 1
    except (ValueError, OSError) as exc:
        parser.exit(2, f"evaluation error: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
