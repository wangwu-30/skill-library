"""A host-authored workflow and the revisions of the material it draws on."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from refresh_tracked_repos import STATUS_READY, inspect_repo, read_lock, read_tracked_repos, run_git
from skill_library_utils import read_json, resolve_relative_path, skill_content_sha256

Line = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=600, pattern=r"^[^\r\n]+$"),
]
Steps = Annotated[list[Line], Field(min_length=1, max_length=12)]


class Derivation(BaseModel):
    """The host distills an observed task into a small, reusable procedure."""

    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=63)]
    description: Line = Field(description="Specific trigger for future retrieval")
    inputs: Steps
    workflow: Steps = Field(description="Concrete steps learned while completing the task")
    output: Line
    validation: Steps = Field(description="Observable checks on the resulting artifact")
    observation: Line = Field(description="What happened that justifies preserving this procedure")
    sources: list[Line] = Field(
        default_factory=list,
        max_length=5,
        description="Library-relative SKILL.md files actually adapted",
    )


def collect_sources(root: Path, paths: list[str]) -> list[dict]:
    repos = read_tracked_repos(root)
    pins = read_lock(root)
    result = []
    for value in dict.fromkeys(paths):
        path = resolve_relative_path(root, value, label="derivation source")
        rel = path.relative_to(root)
        if path.name != "SKILL.md" or not path.is_file():
            raise ValueError(f"source is not a present SKILL.md: {value}")
        repo = next((r for r in repos if rel.is_relative_to(r["local_dir"])), None)
        if repo is None:
            raise ValueError(f"source is outside the tracked collection: {value}")
        item = {"path": rel.as_posix(), "repo_url": repo["repo_url"]}
        if repo["repo_url"].startswith("local://"):
            item["payload_sha256"] = skill_content_sha256(path.parent)
            item["version"] = read_json(path.parent / "metadata.json").get("version")
        else:
            state = inspect_repo(root, repo, pins.get(repo["id"]))
            if state["status"] != STATUS_READY:
                raise ValueError(f"source is not at its clean reviewed pin: {value}")
            repo_dir = root / repo["local_dir"]
            tracked = run_git(
                "--literal-pathspecs",
                "ls-files",
                "--error-unmatch",
                "--",
                str(path.relative_to(repo_dir)),
                cwd=repo_dir,
            )
            if tracked.returncode:
                raise ValueError(f"source is not a tracked file: {value}")
            item["commit"] = state["head_after"]
        result.append(item)
    return result


def render_body(recipe: Derivation) -> str:
    sections = [
        ("When To Use", recipe.description),
        ("Inputs", "\n".join(f"- {value}" for value in recipe.inputs)),
        ("Workflow", "\n".join(f"{n}. {step}" for n, step in enumerate(recipe.workflow, 1))),
        ("Output Contract", recipe.output),
        ("Validation", "\n".join(f"- {check}" for check in recipe.validation)),
        ("Sources", "[Observation and source revisions](references/source-notes.md)"),
    ]
    return "\n\n".join(f"## {title}\n\n{body}" for title, body in sections) + "\n"
