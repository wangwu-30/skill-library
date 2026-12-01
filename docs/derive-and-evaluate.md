# Derive a skill from work and evaluate it

Start the stdio server with `--allow-writes` in a trusted local session. The host agent supplies the task reasoning. The server handles retrieval, provenance, validation and publication. No model credentials are required by the library.

## Collect and derive

Call `skill_request` with the task intent. A hit returns a reviewed core skill or a labeled young reference. On a miss the server can suggest up to three indexed upstream file paths. Inspect relevant source material and its license as data. To collect from a tracked mirror, run `refresh_tracked_repos.py --root . --repo <id> --sync` and rebuild the catalog first. See [pinned upstream bootstrap](upstream-bootstrap.md).

For a recurring gap, extract a reusable decision or procedure from the completed task. Here is a sample second call after discovering that a stock-count export contains historical recount rows.

```json
{
  "intent": "reconcile warehouse recount exports",
  "allow_temporary": true,
  "derivation": {
    "name": "warehouse-recount",
    "description": "Reconcile warehouse recount exports with multiple observations per location and SKU.",
    "inputs": ["Expected quantities and observed recount rows with timestamps, locations and SKUs."],
    "workflow": ["Group by location and SKU. Select the most recent observation in each group.", "Report tied timestamps with conflicting quantities for review.", "Subtract the expected quantity from the selected observed quantity."],
    "output": "One signed discrepancy per location and SKU, plus unresolved ties.",
    "validation": ["A repeated historical count must not increase the observed quantity."],
    "observation": "Summing historical recount rows counted the same bin twice."
  }
}
```

Supply `derivation.sources` when adapting material, for example `["house-skills/core/skill-converter/SKILL.md"]` if that procedure contributed to the workflow. Each selected local source gets a payload hash and version. Each upstream file must belong to a clean tracked checkout at the reviewed URL and full commit. Source coordinates go into metadata and source notes. The caller writes the adapted instructions and preserves any required attribution. The library does not import upstream scripts.

For deliberate specialization, cite the matching parent in `sources` and give the child a distinct name and narrower trigger. A cited parent can contribute its method even when its own trigger matches; another fitting child can still be reused. The server rechecks for reuse before publishing. New results appear under `house-skills/young/<name>/` and are immediately discoverable as references. A name conflict requires reviewing the existing skill. Older clients can still request a temporary scaffold by omitting `derivation`.

## Run a comparison

From the repository root, set `scripts=house-skills/core/skill-librarian/scripts`. Run once to obtain the current `payload_sha256`. Missing evidence yields `insufficient` and exit code 1.

```bash
uv run --frozen python "$scripts/evaluate_house_skill.py" --root . warehouse-recount
```

Put held-out requests in `eval/trigger/warehouse-recount/validation_queries.json`. The runner compares the target with the actual winning path using the same candidate ranking, threshold and live trust checks as MCP. Replay creates no usage events.

```json
[
  {"id":"recount","query":"warehouse recount discrepancies","should_trigger":true},
  {"id":"labels","query":"print barcode labels","should_trigger":false}
]
```

Use one input for two independent runs, once without the skill and once with the specific candidate under evaluation. Keep the input and actual outputs in `eval/output/warehouse-recount/case-001/{input.md,baseline.md,skill-assisted.md}`. If the candidate changes between runs, repeat the assisted run before binding the new digest. In the same directory add `checks.json` with the tested digest. This example expects an input where the reported shortage is two units.

```json
{
  "mode": "client-observed",
  "payload_sha256": "<64 hex characters from the tested revision>",
  "contains": ["A1,SKU-7,-2"],
  "excludes": ["A1,SKU-7,+8"]
}
```

Checks are case-sensitive literal acceptance criteria. Use stable output fields or an exact fixture result that matters for this task. For qualitative work, a reviewer can score both real outputs with the [human scorecard](../eval/rubrics/house-skill-output-scorecard.md). In place of `checks.json`, save `review.json` with `mode: "manual-reviewed"`, the tested `payload_sha256`, a boolean `materially_noisier`, and a `ratings` object. Supply `{"baseline": 2, "assisted": 4, "reason": "…"}` for each dimension: `intent_fit`, `behavioral_lift`, `technical_grounding`, `boundary_accuracy`, `actionability`, `noise_control`. The runner applies the rubric's two-category improvement and regression criteria. Use `manual-seeded` for illustrative pairs. They can exercise the runner but supply no promotion evidence.

```bash
uv run --frozen python "$scripts/evaluate_house_skill.py" --root . warehouse-recount --record
uv run --frozen python "$scripts/gc_young_skills.py" --root .
```

The recorded report is `eval/results/warehouse-recount.json`. Passing requires a clean structural audit, correct routes for both positive and negative cases, and at least one current observed win with no failing observed cases. Literal checks report `no-lift` when both arms pass, and a win when only the assisted arm passes. An incomplete or failing evaluation exits 1. Invalid inputs exit 2. Inspect the individual misses. Fix the description for routing errors, revise the steps for output errors, or keep the baseline if it already solves the case. Supplement exact checks with human judgment for free-form work.

## Manage the result

GC shows the recorded evaluation status. Older configurations with `auto_promote_eligible=true` now produce review recommendations; use the explicit promotion command below. A changed payload makes that snapshot stale. Passing quality and recent repeated usage make a draft eligible for a promotion review. After reviewing the runs, permissions, provenance and license, explicitly run the lifecycle action.

```bash
uv run --frozen python "$scripts/skill_lifecycle_action.py" --root . promote warehouse-recount --reason "Reviewed repeated stock-count reconciliations"
```

Promotion of a host-derived skill reruns evaluation against current files. Runtime access still requires code-owner review of the core payload hash and a catalog rebuild. The existing archive action retains the skill and its lineage when retiring it. The trigger and output cases remain in `eval/` for later comparisons.
