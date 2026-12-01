from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import skill_mcp_server as server
from build_skill_catalog import build_catalog, read_tracked_repos, write_catalog
from conftest import LIBRARIAN_SCRIPTS
from evaluate_house_skill import evaluate
from gc_young_skills import review_young_skills
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from skill_derivation import Derivation, collect_sources
from skill_library_utils import read_json, skill_content_sha256, write_json
from skill_lifecycle_action import promote_skill

INTENT = "warehouse recount"
RECIPE = Derivation(
    name="warehouse-recount",
    description="Reconcile warehouse recount exports.",
    inputs=["Timestamped counts per location and SKU."],
    workflow=["Take the latest count for each location/SKU pair.", "Subtract expected stock."],
    output="One signed discrepancy per pair.",
    validation=["Ignore superseded count rows."],
    observation="Adding a previous count doubled stock.",
)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def upstream(library_root):
    root = library_root
    repo = root / "stock"
    repo.mkdir()
    git(repo, "init", "-q")
    url = "https://github.com/example/stock"
    git(repo, "remote", "add", "origin", url)
    (repo / "SKILL.md").write_text(
        "---\nname: stock\ndescription: Warehouse recounts.\n---\nSECRET_UPSTREAM_BODY\n"
    )
    git(repo, "add", "SKILL.md")
    git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "source",
    )
    pin = git(repo, "rev-parse", "HEAD")
    write_json(
        root / "catalog/tracked_repos.json",
        {
            "repos": [
                {
                    "id": "stock",
                    "local_dir": "stock",
                    "repo_url": url,
                    "kind": "community-library",
                    "priority": "medium",
                    "tags": [],
                    "notes": "",
                }
            ]
        },
    )
    write_json(
        root / "catalog/tracked_repos.lock.json",
        {"repos": [{"id": "stock", "repo_url": url, "commit": pin}]},
    )
    write_catalog(root, build_catalog(root, read_tracked_repos(root)))
    return root, pin


@pytest.mark.anyio
async def test_collect_derive_and_reuse_through_stdio(upstream):
    root, pin = upstream
    recipe = RECIPE.model_dump() | {"sources": ["stock/SKILL.md"]}
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(LIBRARIAN_SCRIPTS / "skill_mcp_server.py"),
            "--root",
            str(root),
            "--allow-writes",
        ],
    )
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()

        async def request(**extra):
            response = await session.call_tool("skill_request", {"intent": INTENT, **extra})
            assert not response.isError, response.content
            return response.content[0].text

        gap = await request()
        assert "decision: no-fit" in gap and "stock/SKILL.md" in gap
        draft = await request(allow_temporary=True, derivation=recipe)
        assert "temporary-skill-created" in draft and RECIPE.workflow[0] in draft
        again = await request(allow_temporary=True, derivation=recipe)
        assert "reuse-young-reference" in again and "REFERENCE ONLY" in again
        assert "SECRET_UPSTREAM_BODY" not in gap + draft + again
    skill = root / "house-skills/young" / RECIPE.name
    assert read_json(skill / "metadata.json")["derives_from"]["sources"][0]["commit"] == pin
    assert len(list(skill.parent.iterdir())) == 1
    assert "SECRET_UPSTREAM_BODY" not in (skill / "references/source-notes.md").read_text()


def test_refuse_dirty_untracked_and_linked_sources(upstream):
    root, _ = upstream
    source = root / "stock/SKILL.md"
    original = source.read_bytes()
    source.write_text("dirty")
    with pytest.raises(ValueError, match="clean reviewed pin"):
        collect_sources(root, ["stock/SKILL.md"])
    source.write_bytes(original)
    (root / "stock/.git/info/exclude").write_text("private/\n")
    untracked = source.parent / "private/SKILL.md"
    untracked.parent.mkdir()
    untracked.write_text("untracked")
    with pytest.raises(ValueError, match="tracked file"):
        collect_sources(root, ["stock/private/SKILL.md"])
    link = root / "linked"
    link.symlink_to(source.parent, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        collect_sources(root, ["linked/SKILL.md"])


@pytest.fixture
def derived(library_root, monkeypatch):
    root = library_root
    write_json(root / "catalog/skill_catalog.json", {"skills": []})
    monkeypatch.setattr(server, "ROOT", root)
    monkeypatch.setattr(server, "ALLOW_WRITES", False)
    assert "no-fit" in server.skill_request(INTENT, allow_temporary=True, derivation=RECIPE)
    assert not (root / "house-skills/young").exists()
    monkeypatch.setattr(server, "ALLOW_WRITES", True)
    invalid = RECIPE.model_copy(update={"sources": ["../private/SKILL.md"]})
    assert "error:" in server.skill_request(INTENT, allow_temporary=True, derivation=invalid)
    assert not (root / "house-skills/young" / RECIPE.name).exists()
    assert "temporary-skill-created" in server.skill_request(
        INTENT, allow_temporary=True, derivation=RECIPE
    )
    return root, root / "house-skills/young" / RECIPE.name


def install_cases(root: Path, skill: Path):
    queries = root / "eval/trigger" / skill.name / "validation_queries.json"
    queries.parent.mkdir(parents=True)
    queries.write_text(
        json.dumps(
            [
                {"id": "hit", "query": "warehouse recount exports", "should_trigger": True},
                {"id": "miss", "query": "barcode labels", "should_trigger": False},
            ]
        )
    )
    case = root / "eval/output" / skill.name / "case-001"
    case.mkdir(parents=True)
    # Controlled fixture outputs for exercising the comparison, not live quality evidence.
    (case / "input.md").write_text("Expected 10. Observed 10 yesterday, 8 today.")
    (case / "baseline.md").write_text("Discrepancy: +8")
    (case / "skill-assisted.md").write_text("Discrepancy: -2")
    checks = {
        "mode": "manual-seeded",
        "payload_sha256": skill_content_sha256(skill),
        "contains": ["Discrepancy: -2"],
        "excludes": ["+8"],
    }
    write_json(case / "checks.json", checks)
    return queries, case, checks


def test_evaluation_controls_management_without_granting_trust(derived):
    root, skill = derived
    assert evaluate(root, skill)["status"] == "insufficient"
    queries, case, checks = install_cases(root, skill)
    assert evaluate(root, skill)["status"] == "insufficient"
    with pytest.raises(ValueError, match="insufficient"):
        promote_skill(root, skill.name, "unchecked")
    write_json(case / "checks.json", checks | {"mode": "automated"})
    report = evaluate(root, skill)
    assert report["status"] == "passed" and report["triggers"][0]["selected"].endswith(skill.name)
    write_json(root / f"eval/results/{skill.name}.json", report)
    meta_path = skill / "metadata.json"
    meta = read_json(meta_path)
    meta.update(use_count=4, last_used_at=report["evaluated_at"], usage_tracking={"mode": "hub"})
    write_json(meta_path, meta)
    rows, summary = review_young_skills(root, apply=True)
    assert rows[0]["action"] == "review-promotion" and summary["promoted"] == 0
    with (skill / "SKILL.md").open("a") as f:
        f.write("\nChanged behavior.\n")
    assert review_young_skills(root)[0][0]["evaluation"] == "stale"
    assert evaluate(root, skill)["outputs"][0]["status"] == "stale"
    write_json(
        case / "checks.json",
        checks | {"mode": "automated", "payload_sha256": skill_content_sha256(skill)},
    )
    (case / "skill-assisted.md").write_text("Wrong quantity")
    with pytest.raises(ValueError, match="failed"):
        promote_skill(root, skill.name, "regression")
    (case / "skill-assisted.md").write_text("Discrepancy: -2")
    original = queries.read_text()
    data = json.loads(original)
    data[1]["query"] = INTENT
    queries.write_text(json.dumps(data))
    assert evaluate(root, skill)["status"] == "failed"
    queries.write_text(original)
    approved = (root / "catalog/reviewed_core.lock.json").read_bytes()
    promoted = promote_skill(root, skill.name, "reviewed fixture")
    assert promoted.parent.name == "core" and not skill.exists()
    assert (root / "catalog/reviewed_core.lock.json").read_bytes() == approved
    assert "no-fit" in server.skill_request(INTENT)


def test_deliberate_specialization_tracks_matched_parent(derived):
    root, parent = derived
    write_json(
        root / "catalog/tracked_repos.json",
        {
            "repos": [
                {
                    "id": "young",
                    "local_dir": "house-skills/young",
                    "repo_url": "local://house-skills/young",
                }
            ]
        },
    )
    recipe = RECIPE.model_copy(
        update={
            "name": "weekly-recount",
            "description": "Weekly warehouse recount exports.",
            "sources": [(parent / "SKILL.md").relative_to(root).as_posix()],
        }
    )
    result = server.skill_request(INTENT, allow_temporary=True, derivation=recipe)
    assert "temporary-skill-created" in result and "weekly-recount" in result
    child = parent.parent / recipe.name
    sources = read_json(child / "metadata.json")["derives_from"]["sources"]
    assert sources == [
        {
            "path": recipe.sources[0],
            "repo_url": "local://house-skills/young",
            "version": read_json(parent / "metadata.json")["version"],
            "payload_sha256": skill_content_sha256(parent),
        }
    ]
    assert "reuse-young-reference" in server.skill_request(
        INTENT, allow_temporary=True, derivation=recipe
    )


def test_human_scorecard_and_neutral_control(derived):
    from evaluate_house_skill import DIMENSIONS

    root, skill = derived
    _, case, checks = install_cases(root, skill)
    write_json(case / "checks.json", checks | {"mode": "client-observed"})
    (case / "baseline.md").write_text("Discrepancy: -2 (see attachment)")
    report = evaluate(root, skill)
    assert report["status"] == "insufficient" and report["outputs"][0]["status"] == "no-lift"
    ratings = {key: {"baseline": 3, "assisted": 3, "reason": "Comparable."} for key in DIMENSIONS}
    ratings["intent_fit"].update(assisted=4, reason="Includes the signed variance.")
    ratings["actionability"].update(assisted=5, reason="Identifies the superseded count.")
    review = {
        "payload_sha256": checks["payload_sha256"],
        "mode": "manual-reviewed",
        "materially_noisier": False,
        "ratings": ratings,
    }
    write_json(case / "review.json", review)
    assert evaluate(root, skill)["status"] == "passed"
    write_json(case / "review.json", review | {"materially_noisier": True})
    assert evaluate(root, skill)["status"] == "failed"


def test_selective_collection_only_visits_named_mirror(upstream):
    from refresh_tracked_repos import refresh_repositories

    root, _ = upstream
    path = root / "catalog/tracked_repos.json"
    catalog = read_json(path)
    catalog["repos"].append(
        {"id": "unrelated", "local_dir": "absent", "repo_url": "https://github.com/example/absent"}
    )
    write_json(path, catalog)
    results = refresh_repositories(root, sync=True, repo_id="stock")
    assert [row["status"] for row in results] == ["ok"]
    assert not (root / "absent").exists()
    with pytest.raises(ValueError, match="unknown tracked repository"):
        refresh_repositories(root, sync=True, repo_id="unknown")
